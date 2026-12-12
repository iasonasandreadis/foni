"""AI in the cloud, with your own account: Claude, or any OpenAI-style service."""
import getpass
import json
import queue
import re
import subprocess
import threading
import time
from datetime import date
from .ai_local import AIEditor
from .config import SPEND_PATH
from .prompts import accent_for


CLAUDE_KEY = "Foni Claude API key"          # Keychain entries holding your keys
OPENAI_KEY = "Foni OpenAI-style API key"
OLD_CLAUDE_KEY = "LocalFlow Claude API key"  # Foni's name during development


def keychain_get(service=CLAUDE_KEY):
    """A key from the macOS Keychain (None if you haven't set one)."""
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", service,
                            "-a", getpass.getuser(), "-w"], capture_output=True, text=True, timeout=5)
        key = r.stdout.strip()
        return key if r.returncode == 0 and key else None
    except Exception:
        return None


def keychain_set(key, service=CLAUDE_KEY):
    r = subprocess.run(["security", "add-generic-password", "-U", "-s", service,
                        "-a", getpass.getuser(), "-w", key], capture_output=True, text=True, timeout=5)
    return r.returncode == 0


def migrate_old_key():
    """Carry a Claude key saved under Foni's development name over to Foni."""
    if keychain_get(CLAUDE_KEY) is None:
        old = keychain_get(OLD_CLAUDE_KEY)
        if old:
            keychain_set(old, CLAUDE_KEY)


# Claude's prices in $ per million tokens: (input, output, cache read). Writing to the prompt
# cache costs 1.25x input. (Haiku 5.5's rate is for prompts under 100K tokens; a dictation is ~700.)
CLAUDE_PRICES = {
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-opus-5-5": (4.00, 20.00, 0.20),
}


def fmt_usd(v):
    if v <= 0:
        return "$0.00"
    if v < 0.0001:
        return "under $0.0001"
    return f"${v:.4f}" if v < 0.01 else f"${v:.2f}"


class ClaudeSpend:
    """What Claude has actually charged, added up from the token counts on every reply
    (the same numbers the bill is made from). Kept per day in ~/.foni/claude_spend.json."""

    def __init__(self, path=None):
        self.path = path or SPEND_PATH
        self.lock = threading.Lock()
        self.days = {}             # "2026-11-10" -> {"calls", "input", "output", "usd"}
        self.before = None         # optional estimate for use before tracking existed
        self.changes = 0           # bumps on every update, so the menu knows to redraw
        try:
            data = json.loads(self.path.read_text())
            self.days = data.get("days", {})
            self.before = data.get("before_tracking")
        except FileNotFoundError:
            pass
        except Exception as e:
            print(f"[spend] could not read {self.path}: {e}")

    def add(self, model, usage, edit=True):
        """Record one reply. `edit` is False for the key test, which costs but isn't an edit."""
        n = lambda name: int(getattr(usage, name, 0) or 0)
        inp, out = n("input_tokens"), n("output_tokens")
        c_write, c_read = n("cache_creation_input_tokens"), n("cache_read_input_tokens")
        price = CLAUDE_PRICES.get(model)
        if price is None:  # unknown model: count it at the priciest known rate, never under
            price = max(CLAUDE_PRICES.values())
        p_in, p_out, p_read = price
        usd = (inp * p_in + c_write * p_in * 1.25 + c_read * p_read + out * p_out) / 1e6
        with self.lock:
            d = self.days.setdefault(date.today().isoformat(),
                                     {"calls": 0, "input": 0, "output": 0, "usd": 0.0})
            d["calls"] += int(edit)
            d["input"] += inp + c_write + c_read
            d["output"] += out
            d["usd"] += usd
            self.changes += 1
            self._save()
        return usd

    def _save(self):
        try:
            data = {"days": self.days}
            if self.before:
                data["before_tracking"] = self.before
            self.path.write_text(json.dumps(data, indent=2))
        except Exception as e:
            print(f"[spend] could not save: {e}")

    def reset(self):
        with self.lock:
            self.days, self.before = {}, None
            self.changes += 1
            self._save()

    def summary(self):
        """Totals for the menu: today, this month, all time, and a monthly pace."""
        today = date.today()
        with self.lock:
            days = {k: dict(v) for k, v in self.days.items()}
            before = dict(self.before) if self.before else None
        pick = lambda keep: (sum(v["usd"] for k, v in days.items() if keep(k)),
                             sum(v["calls"] for k, v in days.items() if keep(k)))
        s = {"today": pick(lambda k: k == today.isoformat()),
             "month": pick(lambda k: k.startswith(today.isoformat()[:7])),
             "total": pick(lambda k: True), "before": before}
        usd, calls = s["total"]
        first = min(days) if days else None
        if before:
            usd, calls = usd + before.get("usd", 0.0), calls + before.get("calls", 0)
            if (before.get("since") or "").startswith(today.isoformat()[:7]):
                m_usd, m_calls = s["month"]
                s["month"] = (m_usd + before.get("usd", 0.0), m_calls + before.get("calls", 0))
            starts = [d for d in (first, before.get("since")) if d]
            first = min(starts) if starts else None
        s["all"] = (usd, calls)
        s["since"] = first
        if first:
            elapsed = (today - date.fromisoformat(first)).days + 1
            s["per_month"] = usd / elapsed * 30
        else:
            s["per_month"] = 0.0
        return s


def reply_budget(text):
    """How long the AI's reply may be, in tokens: the letters in the dictation plus 100. Greek
    takes about 0.7 tokens a letter, English 0.3; a limit of 3 tokens a word cut a 20-word Greek
    dictation off, and Foni then loaded the 4 GB Mac model to clean it instead."""
    return len(text) + 100


PART_WORDS = 250  # a long dictation is cleaned in parts of about this many words, all at once


def split_into_parts(text, size=PART_WORDS):
    """(parts, gaps): a long dictation cut at sentence ends into parts of about `size` words,
    and what separated them. Sent as one request, a 7-minute dictation (about 1,100 words) hit
    the reply-length limit and its end was never typed; in parts sent all at once, each is short
    and the whole takes about as long as one part."""
    if len(text.split()) <= size * 1.2:
        return [text], []
    bits = re.split(r"(?<=[.!?])(\s+)", text)  # sentence, gap, sentence, gap, ...
    pairs = []
    for i in range(0, len(bits), 2):
        sentence, gap = bits[i], bits[i + 1] if i + 1 < len(bits) else ""
        words = sentence.split()
        while len(words) > size * 1.5:  # no full stops for a long while: cut between words
            pairs.append((" ".join(words[:size]), " "))
            words = words[size:]
        pairs.append((" ".join(words) if len(words) != len(sentence.split()) else sentence, gap))
    parts, gaps, cur, n = [], [], [], 0

    def close():
        return "".join(s + g for s, g in cur[:-1]) + cur[-1][0], cur[-1][1]
    for sentence, gap in pairs:
        w = len(sentence.split())
        if cur and n + w > size:
            part, end = close()
            parts.append(part)
            gaps.append(end)
            cur, n = [], 0
        cur.append((sentence, gap))
        n += w
    if cur:
        part, _ = close()
        if parts and n < size // 3:  # a short last bit goes with the part before it
            parts[-1] += gaps.pop() + part
        else:
            parts.append(part)
    return parts, gaps


def join_parts(parts, gaps):
    """The cleaned parts back together: a paragraph break where the AI wrote in paragraphs, a
    new line where you said one, otherwise a space."""
    out = parts[0]
    for gap, part in zip(gaps, parts[1:]):
        sep = "\n\n" if "\n\n" in out or "\n\n" in part else (gap if "\n" in gap else " ")
        out = out.rstrip() + sep + part.lstrip()
    return out


def clean_in_parts(editor, parts, gaps, style, vocab, corrections, screen):
    """Each part cleaned by `editor` at the same time, and checked on its own: a part that
    fails, comes back cut off or doesn't pass the safety checks is typed as you said it, and
    the rest keeps the AI's clean-up (one doubtful question mark used to throw away the
    clean-up of a whole 7-minute dictation). Nothing is ever lost."""
    from concurrent.futures import ThreadPoolExecutor
    from .text import faithful_edit, plausible_edit
    kind = AIEditor.clean_kind(corrections, screen)

    def one(part):
        out = editor._run(kind, AIEditor._clean_input(style, vocab, part, corrections, screen),
                          reply_budget(part), None)
        if out and plausible_edit(part, out) and faithful_edit(part, out, vocab, screen or ""):
            return out
        if out:
            print(f"[ai] one part of a long dictation kept as said: {out[:60]!r}…")
        return part
    t = time.time()
    with ThreadPoolExecutor(max_workers=len(parts)) as pool:
        cleaned = list(pool.map(one, parts))
    print(f"[cloud] long dictation: {len(parts)} parts cleaned at once in {time.time() - t:.2f}s")
    return join_parts(cleaned, gaps)


def first_answer(call, hedge, worth_retrying=lambda e: True):
    """call() in the background. If it hasn't answered after `hedge` seconds (a hung
    connection), call() again and use whichever answers first; if it fails in a way worth
    retrying, call() again at once. At most two calls; the slower one is left to finish."""
    answers = queue.Queue()

    def run():
        try:
            answers.put((True, call()))
        except Exception as e:
            answers.put((False, e))
    threading.Thread(target=run, daemon=True).start()
    try:
        ok, got = answers.get(timeout=hedge)
        if ok:
            return got
        if not worth_retrying(got):
            raise got
        waiting = 1
        print(f"[cloud] {type(got).__name__}; asking again")
    except queue.Empty:
        waiting = 2
        print(f"[cloud] no answer after {hedge:.1f}s; asking again")
    threading.Thread(target=run, daemon=True).start()
    last = None
    while waiting:
        ok, got = answers.get()  # every call has its own time limit, so this ends
        if ok:
            return got
        last, waiting = got, waiting - 1
    raise last


def mac_accent():
    """Which sounds speech recognition mishears from you, going by this Mac's languages
    (Greek on the list: "sh" heard as "s"); see prompts.ACCENT_RULES. None if it can't tell."""
    try:
        from Foundation import NSLocale
        return accent_for(NSLocale.preferredLanguages())
    except Exception:
        return None


class CloudEditor:
    """AI editing with Claude Haiku: smarter than the local model, fluent in Greek, and uses no
    RAM on your Mac. Only text is sent (the dictation, and with "Read the conversation" on, the
    text around your cursor), never audio.
    Whenever Claude can't be reached, it quietly uses the local model instead."""

    HEDGE = 2.5  # seconds without an answer (more for long text) before asking a second time

    def __init__(self, api_key, model, fallback, meter=None):
        import anthropic
        self.anthropic = anthropic
        self.client = anthropic.Anthropic(api_key=api_key, timeout=8.0, max_retries=1)
        self.model, self.fallback, self.meter = model, fallback, meter
        self.broken = None  # set when the key itself is rejected, so we stop trying it
        self.accent = mac_accent()

    def warm(self):
        """A free request (which model this is): opens the connection and loads the code that
        reads replies, so the first dictation doesn't wait for that. Nothing is charged."""
        self.client.models.retrieve(self.model)

    def _record(self, r, edit=True):
        if self.meter is not None and getattr(r, "usage", None) is not None:
            usd = self.meter.add(self.model, r.usage, edit)
            u = r.usage
            print(f"[spend] {u.input_tokens} in / {u.output_tokens} out tokens = {fmt_usd(usd)}")

    def _ask(self, kind, user, max_tokens, timeout=None):
        # same instructions and examples as the local model
        msgs = AIEditor._messages(kind, user, self.accent)
        if timeout:  # conversation notes: one long request, patiently
            return self._create(msgs, max_tokens, timeout, retries=1)
        # A reply normally takes about 0.7 s plus 0.015 s a word. On a bad connection one
        # hung for 7-15 s; so if it's well past that, ask again and use whichever answers first.
        words = max(0, (max_tokens - 100) // 6)  # about six letters a word
        hedge = self.HEDGE * max(1.0, 0.7 + 0.015 * words)
        return first_answer(lambda: self._create(msgs, max_tokens, hedge + 8, retries=0),
                            hedge, self._worth_retrying)

    def _create(self, msgs, max_tokens, timeout, retries):
        r = self.client.with_options(timeout=timeout, max_retries=retries).messages.create(
            model=self.model, max_tokens=max_tokens,
            system=msgs[0]["content"], messages=msgs[1:],
            thinking={"type": "disabled"},  # a cleanup needs speed, not deliberation
            cache_control={"type": "ephemeral"})
        self._record(r)  # a declined reply is still billed, so count it first
        if r.stop_reason == "refusal":
            raise RuntimeError("Claude declined this one")
        if r.stop_reason == "max_tokens":  # the end would be missing
            raise RuntimeError("the reply was cut off at the length limit")
        return "".join(b.text for b in r.content if b.type == "text").strip()

    def _worth_retrying(self, e):
        """A network problem or a busy server: asking again may work. A rejected key, a refusal
        or a cut-off reply would only happen again."""
        a = self.anthropic
        return isinstance(e, (a.APIConnectionError, a.RateLimitError, a.InternalServerError)) or (
            isinstance(e, a.APIStatusError) and e.status_code >= 500)

    def _run(self, kind, user, max_tokens, local_call, timeout=None):
        if not self.broken:
            t = time.time()
            try:
                out = self._ask(kind, user, max_tokens, timeout)
                print(f"[cloud] {self.model} edited in {time.time() - t:.2f}s")
                return out
            except (self.anthropic.AuthenticationError, self.anthropic.PermissionDeniedError) as e:
                self.broken = "the API key was rejected"
                print(f"[cloud] {self.broken} ({type(e).__name__}); using the local model")
            except Exception as e:
                why = str(e)[:60] if isinstance(e, RuntimeError) else type(e).__name__
                print(f"[cloud] unavailable ({why}); "
                      f"{'using the local model this time' if local_call else 'kept as said'}")
        if local_call is None:
            return None
        ed = self.fallback()
        return local_call(ed) if ed else None

    def clean(self, text, style, vocab, corrections=(), screen=None):
        parts, gaps = split_into_parts(text)
        if len(parts) > 1:
            return clean_in_parts(self, parts, gaps, style, vocab, corrections, screen)
        kind = AIEditor.clean_kind(corrections, screen)
        out = self._run(kind, AIEditor._clean_input(style, vocab, text, corrections, screen),
                        reply_budget(text),
                        lambda ed: ed.clean(text, style, vocab, corrections))
        return out if out is not None else text

    def command(self, instruction, selected):
        out = self._run("command", AIEditor._command_input(instruction, selected or ""), 1500,
                        lambda ed: ed.command(instruction, selected))
        return out or ""

    def notes(self, transcript):
        """Key points from a whole conversation (menu → Start conversation notes)."""
        return self._run("notes", AIEditor._notes_input(transcript), 1500,
                         lambda ed: ed.notes(transcript), timeout=120)

    def ping(self):
        """A tiny test request. None if the key works, otherwise a short reason."""
        a = self.anthropic
        try:
            r = self.client.messages.create(model=self.model, max_tokens=8,
                                            thinking={"type": "disabled"},
                                            messages=[{"role": "user", "content": "Reply with OK."}])
            self._record(r, edit=False)
            return None
        except a.AuthenticationError:
            return "the key was rejected"
        except a.PermissionDeniedError:
            return "this key isn't allowed to use the API"
        except a.NotFoundError:
            return f"{self.model} isn't available to this key"
        except a.RateLimitError:
            return "rate limited"
        except a.APIConnectionError:
            return "couldn't reach Claude (internet?)"
        except a.APIStatusError as e:
            return f"Claude said: {getattr(e, 'message', str(e))[:80]}"
        except Exception as e:
            return type(e).__name__


class OpenAIEditor:
    """AI editing through any OpenAI-style service: OpenAI, OpenRouter, Groq, or a local
    Ollama / LM Studio server. Same instructions and safety checks as Claude and the Mac model;
    when the service can't be reached, the Mac model steps in."""

    PRESETS = (  # (name, address); shown when you set it up
        ("OpenAI", "https://api.openai.com/v1"),
        ("OpenRouter", "https://openrouter.ai/api/v1"),
        ("Groq", "https://api.groq.com/openai/v1"),
        ("Ollama (on this Mac)", "http://localhost:11434/v1"),
        ("LM Studio (on this Mac)", "http://localhost:1234/v1"),
    )

    def __init__(self, base_url, model, api_key, fallback):
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.model, self.key, self.fallback = model, api_key, fallback
        self.broken = None
        self.accent = mac_accent()
        self.dropped = set()  # parameters this service rejected (some models refuse temperature)

    def warm(self):
        pass  # services differ too much for a free request; the code is loaded already

    def _post(self, body):
        import urllib.request
        headers = {"Content-Type": "application/json"}
        if self.key:
            headers["Authorization"] = f"Bearer {self.key}"
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(), headers=headers)
        with urllib.request.urlopen(req, timeout=getattr(self, "timeout", 8)) as r:
            return json.loads(r.read())

    def _complete(self, messages, max_tokens):
        import urllib.error
        body = {"model": self.model, "messages": messages, "temperature": 0, "max_tokens": max_tokens}
        for _ in range(3):  # adapt once or twice to what this service accepts
            for p in self.dropped:
                body.pop(p, None)
            if "max_tokens" in self.dropped:
                body["max_completion_tokens"] = max_tokens
            try:
                data = self._post(body)
                choice = data["choices"][0]
                if choice.get("finish_reason") == "length":  # the end would be missing
                    raise ValueError("the reply was cut off at the length limit")
                return (choice["message"].get("content") or "").strip()
            except urllib.error.HTTPError as e:
                detail = e.read().decode(errors="ignore")[:300]
                if e.code == 400 and "temperature" in detail and "temperature" not in self.dropped:
                    self.dropped.add("temperature")
                    continue
                if e.code == 400 and "max_completion_tokens" in detail and "max_tokens" not in self.dropped:
                    self.dropped.add("max_tokens")
                    continue
                raise RuntimeError(f"{e.code}: {detail}") from e
        raise RuntimeError("the service rejected the request")

    def _run(self, kind, user, max_tokens, local_call):
        if not self.broken:
            t = time.time()
            try:
                out = self._complete(AIEditor._messages(kind, user, self.accent), max_tokens)
                print(f"[cloud] {self.model} edited in {time.time() - t:.2f}s")
                return out
            except (RuntimeError, ValueError) as e:
                if str(e).startswith(("401", "403")):
                    self.broken = "the API key was rejected"
                print(f"[cloud] {self.model} unavailable ({str(e)[:80]}); "
                      f"{'using the local model' if local_call else 'kept as said'}")
            except Exception as e:
                print(f"[cloud] unavailable ({type(e).__name__}); "
                      f"{'using the local model this time' if local_call else 'kept as said'}")
        if local_call is None:
            return None
        ed = self.fallback()
        return local_call(ed) if ed else None

    def clean(self, text, style, vocab, corrections=(), screen=None):
        parts, gaps = split_into_parts(text)
        if len(parts) > 1:
            return clean_in_parts(self, parts, gaps, style, vocab, corrections, screen)
        kind = AIEditor.clean_kind(corrections, screen)
        out = self._run(kind, AIEditor._clean_input(style, vocab, text, corrections, screen),
                        reply_budget(text),
                        lambda ed: ed.clean(text, style, vocab, corrections))
        return out if out is not None else text

    def command(self, instruction, selected):
        out = self._run("command", AIEditor._command_input(instruction, selected or ""), 1500,
                        lambda ed: ed.command(instruction, selected))
        return out or ""

    def notes(self, transcript):
        """Key points from a whole conversation: it takes longer than a sentence."""
        self.timeout = 120
        try:
            return self._run("notes", AIEditor._notes_input(transcript), 1500,
                             lambda ed: ed.notes(transcript))
        finally:
            self.timeout = 8

    def ping(self):
        """A tiny test request. None if it works, otherwise a short reason."""
        try:
            self._complete([{"role": "user", "content": "Reply with OK."}], 8)
            return None
        except RuntimeError as e:
            code = str(e)[:3]
            return {"401": "the key was rejected", "403": "this key isn't allowed to use it",
                    "404": f"the model \"{self.model}\" or the address wasn't found",
                    "429": "rate limited"}.get(code, f"the service said: {str(e)[:80]}")
        except Exception as e:
            return f"couldn't reach the service ({type(e).__name__})"
