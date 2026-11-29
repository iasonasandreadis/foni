"""Hearing your words (names, brands, jargon) right, and transcribing dictations while you talk.
Measured separately on 72 recordings in the Mac's six English-accent voices: 5.7% word errors
heard once, 2.4% listening again only around the doubtful words (the same as listening again to
everything, in half the time); transcribing while you talk in 5-10 s pieces kept 2.1-2.4%."""
import time
import types

import numpy as np
import pytest

from foni.app import Foni
from foni.speech import SAMPLE_RATE, Transcriber, _merge, boostable, join_pieces, sounds_like_your_words

VOCAB = ("Foni", "Claude Code", "Claude", "UGC", "TestFlight", "Creator Studio", "CapCut", "b-roll")


@pytest.mark.parametrize("text, near", [
    ("I want to make phony smarter", [("phony", "Foni")]),
    ("Open clog code now", [("clog code", "Claude Code")]),
    ("Upload it to test flight", [("test flight", "TestFlight")]),
    ("add captions in cap cut", [("cap cut", "CapCut")]),
    ("types into create a studio", [("create a studio", "Creator Studio")]),
])
def test_hears_what_sounds_like_your_words(text, near):
    assert sounds_like_your_words(text, VOCAB) == near


@pytest.mark.parametrize("text", [
    "Open Claude Code and Foni", "files in the cloud", "that is funny", "call my phone",
    "it is fine", "the cut was clean", "the creator of the studio", "Ask Claude to write it",
])
def test_leaves_ordinary_words_alone(text):
    assert sounds_like_your_words(text, VOCAB) == []


def test_pieces_join_without_a_capital_mid_sentence():
    assert join_pieces(["I went home", "And then I slept.", "Then Claude woke me"]) == \
        "I went home and then I slept. Then Claude woke me"
    assert join_pieces(["Ask", "I think so", "", "Sam knows"]) == "Ask I think so Sam knows"


def test_numbers_sound_like_words():
    assert sounds_like_your_words("the base 10 deployment", ("Baseten",)) == [("base 10", "Baseten")]


def _tokens(words, start=0.0, step=0.5):
    return [types.SimpleNamespace(id=i, text=" " + w, start=start + i * step,
                                  end=start + i * step + 0.4) for i, w in enumerate(words)]


@pytest.fixture
def transcriber():
    """The real Transcriber with a pretend speech model (a frame is 0.5 s, one word per frame):
    the fast pass hears `fast`, a re-listen favouring your words hears `boosted`, for the frames
    it's given."""
    import mlx.core as mx
    t = Transcriber.__new__(Transcriber)
    t.engine, t.mx, t.boosters, t.calls = "parakeet", mx, {}, []
    t.said = {"fast": "phony works".split(), "boosted": "Foni works".split()}
    t.get_logmel = lambda x, cfg: mx.zeros((1, 10, 4))
    t.model = types.SimpleNamespace(
        preprocessor_config=None, time_ratio=0.5,
        encoder=lambda mel: (mx.arange(len(t.said["fast"]), dtype=mx.float32).reshape(1, -1, 1),
                             mx.array([len(t.said["fast"])])),
        decoder=lambda token, state: (None, (state or ()) + ((None if token is None else int(token.item())),)))
    t._booster = lambda vocab: "boosted"

    def decode(features, lengths, config, last_token=None, state=None):
        first = int(features[0, 0, 0].item())  # which frame the slice starts at
        t.calls.append((config, first, int(lengths[0].item()), last_token))
        words = t.said["boosted" if config == "boosted" else "fast"]
        return _tokens(words[first:first + int(lengths[0].item())])
    t._decode = decode
    return t


def test_listens_again_only_when_something_sounds_like_your_words(transcriber):
    assert transcriber.piece(np.zeros(16000), VOCAB) == "Foni works"
    assert transcriber.calls[-1][0] == "boosted"
    transcriber.calls.clear()
    assert transcriber.piece(np.zeros(16000), ("TikTok",)) == "phony works"   # nothing near: fast only
    assert all(c[0] != "boosted" for c in transcriber.calls)


def test_listens_again_only_around_the_word(transcriber):
    # 30 words (15 s); only "test flight" sounded like one of yours
    words = ("so this morning I tried to upload the new build to test flight but it failed twice "
             "and then I gave up and went to the gym with my friends after school").split()
    transcriber.said = {"fast": words, "boosted": [w.replace("test", "TestFlight") for w in words]}
    transcriber.said["boosted"].remove("flight")
    got = transcriber.piece(np.zeros(16000), VOCAB)
    assert got == " ".join(words).replace("test flight", "TestFlight")
    config, first, frames, last_token = transcriber.calls[-1]
    assert config == "boosted" and frames <= 8                   # a few seconds, not all 15
    assert words[last_token] == "new"    # re-heard from "build": told the word just before it


def test_a_re_listen_changes_only_your_words_and_never_loses_any():
    assert _merge(["upload", "to", "test", "flight."], ["upload", "to", "TestFlight."], VOCAB) == \
        ["upload", "to", "TestFlight."]
    assert _merge(["some", "B-roll", "and"], ["some", "b-roll", "and"], VOCAB) == ["some", "b-roll", "and"]
    assert _merge(["Create", "a", "Studio", "page"], ["Creator", "Studio", "page"], VOCAB) == \
        ["Creator", "Studio", "page"]
    assert _merge(["can", "wait."], ["can", "wa"], VOCAB) == ["can", "wait."]   # not one of yours
    # started mid-sentence, the speech model once skipped words: they're kept as first heard
    old = "the new build to test flight but".split()
    assert _merge(old, ["TestFlight", "but"], VOCAB) == old


@pytest.fixture
def worker():
    """Foni's worker with a pretend microphone holding 70 s of talking, and a pretend
    transcriber that says how many seconds it was given."""
    rate = SAMPLE_RATE
    audio = np.random.default_rng(0).normal(0, 0.1, rate * 70).astype(np.float32)
    audio[rate * 8:rate * 9] = 0  # a pause at 8 s
    heard = []
    app = types.SimpleNamespace(
        press_id=5, ahead={"press": None, "done": 0, "texts": []}, cfg={"vocabulary": ["Foni"]},
        dictionary=types.SimpleNamespace(entries={}), last_heard=0.0, warmed=0.0, talked=70,
        transcriber=types.SimpleNamespace(engine="parakeet", transcribe=lambda a, vocab=(): (
            heard.append(round(len(a) / rate)) or f"{round(len(a) / rate)}s")))
    app.recorder = types.SimpleNamespace(seconds=lambda: app.talked,
                                         audio_so_far=lambda: audio[:int(app.talked * rate)])
    for m in ("_transcribe_ahead", "_hear", "_your_words", "_keep_warm"):
        setattr(app, m, getattr(Foni, m).__get__(app))
    return app, audio, heard


def test_transcribes_while_you_talk_and_only_the_rest_at_the_end(worker):
    app, audio, heard = worker
    app.talked = 11
    app._transcribe_ahead()
    assert app.ahead["done"] == 0                          # under 12 s: nothing yet
    app.talked = 12
    app._transcribe_ahead()
    assert 8 <= app.ahead["done"] / SAMPLE_RATE <= 9       # cut at the pause
    for app.talked in range(13, 71):                       # once a second, as Foni does
        app._transcribe_ahead()
    assert all(5 <= h <= 10 for h in heard)                # pieces of 5-10 s
    left = (len(audio) - app.ahead["done"]) / SAMPLE_RATE
    assert 2 <= left <= 13                                 # when you stop, only this is left
    assert app._hear(audio, app.ahead) == " ".join(app.ahead["texts"] + [f"{round(left)}s"])
    assert heard[-1] == round(left)


def test_a_new_recording_starts_fresh(worker):
    app, audio, _ = worker
    app._transcribe_ahead()
    app.press_id += 1
    app._transcribe_ahead()
    assert app.ahead["press"] == 6 and len(app.ahead["texts"]) == 1


def test_keeps_the_speech_model_warm_when_idle(worker):
    app, _, heard = worker
    app.last_heard = app.warmed = time.time()
    app._keep_warm()
    assert heard == []                       # just used: nothing to do
    app.last_heard = app.warmed = time.time() - 300
    app._keep_warm()
    assert heard == [1]                      # a one-second practice run


def test_your_words_include_learned_names(worker):
    app, _, _ = worker
    app.dictionary.entries = {"rabbits": {"to": "RAM", "count": 1}, "martown": {"to": "markdown", "count": 1},
                              "cloth": {"to": "Claude", "count": 2}}
    assert app._your_words() == ("Foni", "RAM", "Claude")


def test_short_words_are_not_favoured():
    # favouring "AI" turned "I want to" into "AI want to" in a real dictation
    assert boostable(("AI", "RAM", "UGC", "Foni", "Creator Studio")) == ["Foni", "Creator Studio"]
