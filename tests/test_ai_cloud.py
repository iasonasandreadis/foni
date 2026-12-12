"""Claude and OpenAI-style services: requests, fallbacks to the Mac model, and spend tracking."""
import http.server
import json
import threading
import types

import anthropic
import pytest

from foni.ai_cloud import ClaudeSpend, CloudEditor, OpenAIEditor, fmt_usd


class FakeLocal:
    def __init__(self):
        self.used = 0

    def clean(self, text, *a, **k):
        self.used += 1
        return "LOCAL: " + text

    def command(self, *a):
        self.used += 1
        return "LOCAL command"


def _err(cls):  # an SDK error without a real HTTP response
    e = cls.__new__(cls)
    Exception.__init__(e, cls.__name__)
    return e


class FakeMessages:
    def __init__(self):
        self.calls, self.mode = [], "ok"

    def create(self, **kw):
        self.calls.append(kw)
        if self.mode == "auth":
            raise _err(anthropic.AuthenticationError)
        if self.mode == "offline":
            raise _err(anthropic.APIConnectionError)
        usage = types.SimpleNamespace(input_tokens=700, output_tokens=60,
                                      cache_creation_input_tokens=0, cache_read_input_tokens=None)
        return types.SimpleNamespace(stop_reason="refusal" if self.mode == "refuse" else "end_turn",
                                     content=[types.SimpleNamespace(type="text", text="OK")], usage=usage)


@pytest.fixture
def claude(tmp_path):
    local, fake = FakeLocal(), FakeMessages()
    ed = CloudEditor("not-a-real-key", "claude-haiku-5-5", lambda: local, meter=ClaudeSpend(tmp_path / "s.json"))
    ed.client = types.SimpleNamespace(messages=fake, options=[])
    ed.client.with_options = lambda **kw: (ed.client.options.append(kw), ed.client)[1]
    return ed, fake, local


def test_claude_request(claude):
    ed, fake, _ = claude
    assert ed.clean("hello there friend", "general", []) == "OK"
    kw = fake.calls[-1]
    assert kw["model"] == "claude-haiku-5-5" and kw["thinking"] == {"type": "disabled"}
    assert "<transcript>" in kw["messages"][-1]["content"]


def test_claude_falls_back_to_mac_model(claude):
    ed, fake, local = claude
    fake.mode = "offline"
    assert ed.clean("hello there", "general", []).startswith("LOCAL") and not ed.broken
    fake.mode = "refuse"
    assert ed.clean("hello there", "general", []).startswith("LOCAL")
    fake.mode = "auth"
    assert ed.clean("hello there", "general", []).startswith("LOCAL") and ed.broken
    n = len(fake.calls)
    ed.clean("again", "general", [])
    assert len(fake.calls) == n  # stops using a rejected key


def test_claude_spend(claude):
    ed, _, _ = claude
    ed.clean("hello there friend", "general", [])
    s = ed.meter.summary()
    assert abs(s["today"][0] - (700 * 0.10 + 60 * 0.50) / 1e6) < 1e-12 and s["today"][1] == 1
    assert fmt_usd(0.0007) == "$0.0007" and fmt_usd(1.5) == "$1.50"


# ---- OpenAI-style service, against a tiny local server
class Server:
    def __init__(self):
        self.requests, self.reject_temperature, self.status = [], False, 200
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append((self.path, dict(self.headers), body))
                if outer.status != 200:
                    self.send_response(outer.status)
                    self.end_headers()
                    self.wfile.write(b'{"error": "nope"}')
                    return
                if outer.reject_temperature and "temperature" in body:
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b'{"error": "temperature is not supported with this model"}')
                    return
                reply = {"choices": [{"message": {"role": "assistant", "content": " Cleaned. "}}]}
                data = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_port}/v1"


@pytest.fixture
def server():
    s = Server()
    yield s
    s.httpd.shutdown()


def test_openai_request(server):
    ed = OpenAIEditor(server.url, "some-model", "sk-test", lambda: FakeLocal())
    assert ed.clean("um hello there friend", "general", []) == "Cleaned."
    path, headers, body = server.requests[-1]
    assert path == "/v1/chat/completions"
    assert headers["Authorization"] == "Bearer sk-test"
    assert body["model"] == "some-model" and body["messages"][0]["role"] == "system"
    assert body["temperature"] == 0


def test_openai_without_key_for_local_servers(server):
    ed = OpenAIEditor(server.url, "llama", None, lambda: FakeLocal())
    assert ed.ping() is None
    assert "Authorization" not in server.requests[-1][1]


def test_openai_adapts_to_models_without_temperature(server):
    server.reject_temperature = True
    ed = OpenAIEditor(server.url, "reasoning-model", "k", lambda: FakeLocal())
    assert ed.clean("um hello there friend", "general", []) == "Cleaned."
    assert "temperature" not in server.requests[-1][2]


def test_openai_bad_key_falls_back_and_stops(server):
    server.status = 401
    local = FakeLocal()
    ed = OpenAIEditor(server.url, "m", "bad", lambda: local)
    assert ed.ping() == "the key was rejected"
    assert ed.clean("hello there", "general", []).startswith("LOCAL") and ed.broken


def test_openai_unreachable_falls_back():
    local = FakeLocal()
    ed = OpenAIEditor("http://127.0.0.1:9/v1", "m", None, lambda: local)
    assert ed.command("make it formal", "hi") == "LOCAL command" and not ed.broken


# ---- long dictations: a 7-minute one lost its last minute when Claude's reply hit the length limit
LONG = " ".join(f"This is sentence number {i} of a long dictation about studying abroad." for i in range(90))


def test_a_long_dictation_is_cut_into_parts_at_sentence_ends_and_put_back_together():
    from foni.ai_cloud import join_parts, split_into_parts
    parts, gaps = split_into_parts(LONG)
    assert len(parts) == 5 and all(p.endswith("abroad.") for p in parts)
    assert all(len(p.split()) <= 330 for p in parts)
    assert join_parts(parts, gaps) == LONG                       # every word, in order
    assert split_into_parts("short one.") == (["short one."], [])
    run_on = " ".join(["word"] * 900)                            # no full stops at all
    parts, gaps = split_into_parts(run_on)
    assert max(len(p.split()) for p in parts) <= 375 and join_parts(parts, gaps) == run_on


def test_parts_are_cleaned_at_once_and_a_failed_or_cut_off_part_is_kept_as_said(claude):
    import time as t
    ed, fake, local = claude
    seen = []

    def create(**kw):
        said = kw["messages"][-1]["content"].split("<transcript>\n")[1].split("\n</transcript>")[0]
        seen.append(t.monotonic())
        t.sleep(0.2)
        n = said.split()[4]                                      # "This is sentence number N"
        if n == "20":                                            # this part comes back cut off
            stop = "max_tokens"
        elif n == "40":
            raise _err(anthropic.APIConnectionError)
        else:
            stop = "end_turn"
        usage = types.SimpleNamespace(input_tokens=1, output_tokens=1,
                                      cache_creation_input_tokens=0, cache_read_input_tokens=None)
        return types.SimpleNamespace(stop_reason=stop, usage=usage,
                                     content=[types.SimpleNamespace(type="text", text=said.upper())])
    fake.create = create
    out = ed.clean(LONG, "general", [])
    first = sorted(seen)[:5]                                     # (the failed part is asked twice)
    assert max(first) - min(first) < 0.15                        # all sent at the same time
    assert out.startswith("THIS IS SENTENCE NUMBER 0 ")          # cleaned
    assert "This is sentence number 20 of" in out                # cut off: kept as said
    assert "This is sentence number 40 of" in out                # failed: kept as said
    assert "THIS IS SENTENCE NUMBER 60 OF" in out
    assert out.lower() == LONG.lower() and local.used == 0       # nothing lost; Mac model not needed


def test_a_cut_off_reply_is_never_typed(claude):
    from foni.text import plausible_edit
    ed, fake, local = claude
    real = fake.create
    fake.create = lambda **kw: types.SimpleNamespace(**{**vars(real(**kw)), "stop_reason": "max_tokens"})
    assert ed.clean("hello there friend", "general", []).startswith("LOCAL")  # not the cut-off "OK"
    said = LONG + " If you are in a sticky situation, shoot me a comment and I'll try my best to reply."
    assert not plausible_edit(said, LONG)                        # the ending is missing
    assert plausible_edit(said + " Um, you know.", said)         # a filler dropped at the end is fine


def test_a_part_that_fails_the_safety_checks_is_kept_as_said_and_the_rest_cleaned(claude):
    ed, fake, _ = claude

    def create(**kw):
        said = kw["messages"][-1]["content"].split("<transcript>\n")[1].split("\n</transcript>")[0]
        reply = "Here's the answer: 42." if said.split()[4] == "20" else said.upper()  # answered
        usage = types.SimpleNamespace(input_tokens=1, output_tokens=1,
                                      cache_creation_input_tokens=0, cache_read_input_tokens=None)
        return types.SimpleNamespace(stop_reason="end_turn", usage=usage,
                                     content=[types.SimpleNamespace(type="text", text=reply)])
    fake.create = create
    out = ed.clean(LONG, "general", [])
    assert "This is sentence number 20 of" in out and "answer" not in out.lower()
    assert out.startswith("THIS IS SENTENCE NUMBER 0 ") and out.endswith("STUDYING ABROAD.")


# ---- a hung connection: Claude took 7-15 s on bad days; now a second request goes out
def _reply(text="OK"):
    usage = types.SimpleNamespace(input_tokens=1, output_tokens=1,
                                  cache_creation_input_tokens=0, cache_read_input_tokens=None)
    return types.SimpleNamespace(stop_reason="end_turn", usage=usage,
                                 content=[types.SimpleNamespace(type="text", text=text)])


def test_a_hung_request_is_asked_again_and_the_first_answer_used(claude):
    import time as t
    ed, fake, _ = claude
    ed.HEDGE = 0.2
    calls = []

    def create(**kw):
        calls.append(t.monotonic())
        if len(calls) == 1:
            t.sleep(3)                    # hangs
            return _reply("late")
        return _reply("Hello there friend.")
    fake.create = create
    start = t.monotonic()
    assert ed.clean("hello there friend", "general", []) == "Hello there friend."
    assert t.monotonic() - start < 1 and len(calls) == 2
    assert all(o["max_retries"] == 0 for o in ed.client.options)  # no hidden waits


def test_asks_again_after_a_network_error_but_not_after_a_rejected_key(claude):
    ed, fake, local = claude
    calls = []

    def flaky(**kw):
        calls.append(1)
        if len(calls) == 1:
            raise _err(anthropic.APIConnectionError)
        return _reply("Hi.")
    fake.create = flaky
    assert ed.clean("hi", "general", []) == "Hi." and len(calls) == 2 and local.used == 0
    calls.clear()

    def bad_key(**kw):
        calls.append(1)
        raise _err(anthropic.AuthenticationError)
    fake.create = bad_key
    ed.clean("hi", "general", [])
    assert len(calls) == 1 and ed.broken


def test_claude_is_set_up_with_a_free_request(claude):
    ed, _, _ = claude
    asked = []
    ed.client.models = types.SimpleNamespace(retrieve=lambda m: asked.append(m))
    ed.warm()
    assert asked == ["claude-haiku-5-5"]


def test_a_greek_dictation_has_room_for_the_whole_reply(claude):
    # 12 Dec: a 20-word Greek dictation needed 135 tokens; the limit was 3 a word + 60 = 120
    from foni.ai_cloud import reply_budget
    greek = "Η αλήθεια είναι ότι το εργαλείο δεν δουλεύει πάρα πολύ καλά, μου φαίνεται ότι πρέπει να το φτιάξουμε σήμερα"
    assert reply_budget(greek) >= 0.7 * len(greek) * 1.3        # Greek: about 0.7 tokens a letter
    ed, fake, _ = claude
    ed.clean(greek, "general", [])
    assert fake.calls[-1]["max_tokens"] == reply_budget(greek)
