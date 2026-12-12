"""Speech to text, on this Mac (Parakeet, or Whisper) with MLX on the Apple GPU."""
import difflib
import math
import re
import numpy as np
import time
from .audio import SAMPLE_RATE
from .models import model_path


# ---------------------------------------------------------------- speech -> text

def split_at_pauses(audio, longest=90, shortest=45):
    """Cut a long recording into pieces of `shortest`-`longest` seconds, each cut at the
    quietest moment (where you paused), so no word is split and nothing has to be stitched."""
    frame = SAMPLE_RATE // 50  # 20 ms
    pieces, start = [], 0
    while len(audio) - start > longest * SAMPLE_RATE:
        lo = start + shortest * SAMPLE_RATE
        seg = audio[lo:start + longest * SAMPLE_RATE]
        n = len(seg) // frame
        energy = np.sqrt(np.mean(seg[:n * frame].reshape(n, frame) ** 2, axis=1))
        quiet = np.convolve(energy, np.ones(15), "valid")  # 0.3 s stretches
        cut = lo + (int(np.argmin(quiet)) + 7) * frame
        pieces.append(audio[start:cut])
        start = cut
    pieces.append(audio[start:])
    return pieces


# ---------------------------------------------------------------- your words

NUMBERS = ("zero one two three four five six seven eight nine ten eleven twelve thirteen "
           "fourteen fifteen sixteen seventeen eighteen nineteen twenty").split()


def _spelled_as_heard(s):
    """Spelling evened out by sound: "phony" and "Foni" both become "foni", "base 10" and
    "Baseten" both "baseten"."""
    s = re.sub(r"\d+", lambda m: NUMBERS[int(m.group(0))] if int(m.group(0)) <= 20 else m.group(0),
               s.lower())
    for a, b in (("ph", "f"), ("gh", ""), ("ck", "k"), ("qu", "kw"), ("x", "ks"), ("c", "k"),
                 ("q", "k"), ("z", "s"), ("y", "i")):
        s = s.replace(a, b)
    return re.sub(r"(.)\1+", r"\1", re.sub(r"[^a-z]", "", s))


def _consonants(s):
    s = _spelled_as_heard(s)
    return s[:1] + re.sub(r"[aeiouhw]", "", s[1:])


def _one_apart(a, b):
    """At most one letter added, dropped or changed."""
    if abs(len(a) - len(b)) > 1:
        return False
    row = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        prev, row[0] = row[0], i
        for j, cb in enumerate(b, 1):
            prev, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, prev + (ca != cb))
    return row[-1] <= 1


def sounds_like_your_words(text, vocab):
    """[(what was typed, your word)] where the text sounds like one of your words but isn't
    written like it: "phony" for Foni, "test flight" for TestFlight, "cap cut" for CapCut."""
    for v in sorted(vocab, key=len, reverse=True):  # already written right: leave it out
        text = re.sub(rf"(?<![\w-]){re.escape(v)}(?![\w-])", " | ", text)
    words = re.findall(r"[\w'-]+|\|", text)
    found = []
    for v in vocab:
        heard, skeleton, n = _spelled_as_heard(v), _consonants(v), len(v.split())
        if len(heard) < 4:
            continue  # AI, RAM: too short to judge by sound
        for size in range(max(1, n - 1), n + 2):
            for i in range(len(words) - size + 1):
                chunk = " ".join(words[i:i + size])
                if "|" in chunk or chunk.strip("'-").lower() in {"a", "the", "and"}:
                    continue
                if (difflib.SequenceMatcher(None, _spelled_as_heard(chunk), heard).ratio() >= 0.85
                        or (len(skeleton) >= 4 and _one_apart(_consonants(chunk), skeleton))):
                    found.append((chunk, v))
    return found


def _text(tokens):
    return "".join(t.text for t in tokens).strip()


PIECE = 30  # seconds: longer dictations are transcribed in pieces cut where you paused
AHEAD = 10  # seconds: while you talk, what you've said so far is transcribed in pieces of 5-10 s


def join_pieces(texts):
    """Join pieces cut at pauses. A pause isn't always a full stop, so "and" after a piece
    that didn't end a sentence stays "and", not "And"."""
    from .learning import COMMON
    out = ""
    for t in (t.strip() for t in texts):
        if not t:
            continue
        first = t.split()[0]
        if out and out[-1] not in ".?!:" and first.lower() in COMMON and first != "I" \
                and first[:1].isupper() and first[1:].islower():
            t = first.lower() + t[len(first):]
        out = f"{out} {t}" if out else t
    return out


RELISTEN_PAD = 1.0  # seconds either side of a doubtful word that are listened to again with it


def _words(tokens):
    """[[word as written, start, end]] from the speech model's tokens (pieces of words; a new
    word starts with a space). Times are in seconds."""
    words = []
    for t in tokens:
        if t.text.startswith(" ") or not words:
            words.append([t.text.strip(), t.start, t.end])
        else:
            words[-1][0] += t.text
            words[-1][2] = max(words[-1][2], t.end)
    return [w for w in words if w[0]]


def _find(words, chunk):
    """[(first, last)] word indexes of each place `chunk` (as sounds_like_your_words wrote it,
    without punctuation) appears."""
    flat = [(part, i) for i, w in enumerate(words) for part in re.findall(r"[\w'-]+", w[0])]
    want, found = chunk.split(), []
    for k in range(len(flat) - len(want) + 1):
        if [p for p, _ in flat[k:k + len(want)]] == want:
            found.append((flat[k][1], flat[k + len(want) - 1][1]))
    return found


def _windows(words, spans, pad=RELISTEN_PAD):
    """The doubtful spans widened by `pad` seconds to whole words, overlapping ones merged."""
    out = []
    for first, last in sorted(set(spans)):
        lo, hi = first, last
        while lo > 0 and words[lo - 1][1] >= words[first][1] - pad:
            lo -= 1
        while hi + 1 < len(words) and words[hi + 1][2] <= words[last][2] + pad:
            hi += 1
        if out and lo <= out[-1][1] + 1:
            out[-1] = (out[-1][0], max(out[-1][1], hi))
        else:
            out.append((lo, hi))
    return out


def _core(w):
    return re.sub(r"^[^\w'-]+|[^\w'-]+$", "", w)


def _with_ending(word, like):
    """`word` with the punctuation `like` ended with ("Foni" like "phony." → "Foni.")."""
    return _core(word) + re.search(r"[^\w'-]*$", like).group(0)


def _merge(old, new, vocab):
    """`old` words, with only the changes from listening again that bring in one of your words
    ("phony." → "Foni.", "B-roll" → "b-roll"): the rest stays exactly as first heard."""
    spelled = {w for v in vocab for w in v.split()}  # "Claude Code" → "Claude", "Code"
    heard = [_core(w).lower() for w in new]
    yours_at = set()  # where your words are in what was heard again
    for v in vocab:
        vw = v.lower().split()
        for k in range(len(heard) - len(vw) + 1):
            if heard[k:k + len(vw)] == vw:
                yours_at.update(range(k, k + len(vw)))
    out = []
    ops = difflib.SequenceMatcher(None, [_core(w).lower() for w in old], heard,
                                  autojunk=False).get_opcodes()
    for op, a0, a1, b0, b1 in ops:
        if op == "equal":  # the same word, perhaps written your way now
            out += [_with_ending(n, o) if _core(n) in spelled and _core(o) not in spelled else o
                    for o, n in zip(old[a0:a1], new[b0:b1])]
            continue
        took = new[b0:b1]
        if (a0 == a1 or abs((a1 - a0) - (b1 - b0)) > 2
                or not yours_at.intersection(range(b0, b1))):
            out += old[a0:a1]  # not about your words, or words went missing: keep what was heard
            continue
        out += took[:-1] + [_with_ending(took[-1], old[a1 - 1])] if took else []
    return out


def boostable(vocab):
    """Your words worth favouring when listening again. Not short ones: favouring "AI" turned
    "I want" into "AI want" (those are left to the learned-words list, which matches whole words)."""
    return [w for w in vocab if len(_spelled_as_heard(w)) >= 4]


def louder_if_quiet(audio, target=0.05, most=30.0):
    """Quiet speech (whispering, or far from the microphone) turned up before the speech model
    hears it: a quiet whisper had 20-32% of its words wrong as recorded, 8-12% turned up.
    Speech at a normal level is left as it is."""
    n = len(audio) // 320  # 20 ms frames
    if n < 5:
        return audio
    level = float(np.percentile(np.sqrt(np.mean(audio[:n * 320].reshape(n, 320) ** 2, axis=1)), 95))
    if level <= 0 or level >= target * 0.4:
        return audio
    louder = audio * min(most, target / level)
    peak = float(np.max(np.abs(louder)))
    return louder * (0.99 / peak) if peak > 0.99 else louder


class Transcriber:
    BOOST = 4.0  # how strongly a re-listen favours your words (tested: 7.4% -> 1.4% word errors)
    BEAM = 3     # guesses kept at once while re-listening

    def __init__(self, cfg, on_progress=None):
        self.cfg = cfg
        self.engine = cfg["engine"]
        t = time.time()
        if self.engine == "parakeet":
            import mlx.core as mx
            from parakeet_mlx import from_pretrained
            from parakeet_mlx.audio import get_logmel
            self.mx, self.get_logmel = mx, get_logmel
            self.model = from_pretrained(model_path(cfg["parakeet_model"], on_progress))
            self.boosters = {}
        else:
            import mlx_whisper
            self.mlx_whisper = mlx_whisper
            self.whisper_path = model_path(cfg["whisper_model"], on_progress)
        # warm-up: loads the weights and compiles the GPU kernels before your first dictation
        self.transcribe(np.random.default_rng(0).normal(0, 0.01, SAMPLE_RATE * 2).astype(np.float32))
        print(f"[model] {self.engine} ready in {time.time() - t:.1f}s")

    def transcribe(self, audio, vocab=()):
        """`vocab`: your words (names, brands, jargon). When the text sounds like one of them
        but isn't written like it, Foni listens again, favouring your words."""
        pad = np.zeros(int(SAMPLE_RATE * 0.15), dtype=np.float32)  # clean edges help the model
        audio = np.concatenate([pad, louder_if_quiet(audio.astype(np.float32)), pad])
        if self.engine == "parakeet":
            return self._parakeet(audio, tuple(vocab))
        return self._whisper(audio)["text"].strip()

    def _parakeet(self, audio, vocab=()):
        if len(audio) > SAMPLE_RATE * PIECE:  # long: in pieces, each cut where you paused
            return join_pieces(self.piece(p, vocab) for p in split_at_pauses(audio, PIECE, PIECE // 2))
        return self.piece(audio, vocab)

    def piece(self, audio, vocab=()):
        """Up to PIECE seconds of speech -> text. The fast way first; if something sounds like one
        of your words but isn't written like it, listen to that part again favouring your words
        (the audio analysis is reused, so only the last step is repeated)."""
        from parakeet_mlx.parakeet import DecodingConfig
        mx = self.mx
        mel = self.get_logmel(mx.array(audio, dtype=mx.float32), self.model.preprocessor_config)
        features, lengths = self.model.encoder(mel if mel.ndim == 3 else mx.expand_dims(mel, 0))
        mx.eval(features, lengths)
        # Word by word on the main processor: thousands of tiny steps, each of which waited
        # its turn when another app kept the graphics chip busy (16 s of speech took 6.7 s
        # instead of 0.4 s; 2.0 s this way). Just as fast when the graphics chip is free.
        with mx.stream(mx.cpu):
            tokens = self._decode(features, lengths, DecodingConfig())
            text = _text(tokens)
            near = sounds_like_your_words(text, vocab)
            if near:
                t = time.time()
                again, seconds = self._listen_again(features, tokens, near, vocab)
                print(f"[asr] sounded like your words ({', '.join(f'{a} ~ {b}' for a, b in near)}); "
                      f"listened again to {seconds:.1f}s of it in {time.time() - t:.2f}s: "
                      f"{'changed' if again != text else 'kept as heard'}")
                text = again
        return text

    def _listen_again(self, features, tokens, near, vocab):
        """Listen again to just the few seconds around each word that sounded like one of yours,
        favouring your words. (Listening again to a whole 30 s piece took 1.5-5 s; 4 s of it take
        about 0.2 s.) Only changes that bring in one of your words are kept, so nothing else that
        was heard changes. Returns the text and how many seconds were listened to again."""
        mx, ratio, frames = self.mx, self.model.time_ratio, features.shape[1]
        words = _words(tokens)
        spans = [span for chunk, _ in near for span in _find(words, chunk)]
        windows = _windows(words, spans) if spans else []
        if not windows or sum(words[hi][2] - words[lo][1] for lo, hi in windows) > 0.6 * frames * ratio:
            windows = [(0, len(words) - 1)]  # most of it anyway: once, all of it
        texts = [w[0] for w in words]
        out, at, seconds = [], 0, 0.0
        for lo, hi in windows:
            # cut halfway between words, so no word is cut in two
            t0 = (words[lo - 1][2] + words[lo][1]) / 2 if lo > 0 else 0.0
            t1 = (words[hi][2] + words[hi + 1][1]) / 2 if hi + 1 < len(words) else frames * ratio
            f0, f1 = max(0, int(t0 / ratio)), min(frames, math.ceil(t1 / ratio))
            heard = self._decode(features[:, f0:f1], mx.array([f1 - f0]), self._booster(vocab),
                                 *self._state_before([t for t in tokens if t.start < t0]))
            out += texts[at:lo] + _merge(texts[lo:hi + 1], [w[0] for w in _words(heard)], vocab)
            at, seconds = hi + 1, seconds + (f1 - f0) * ratio
        return " ".join(out + texts[at:]), seconds

    def _state_before(self, tokens, recent=24):
        """What the speech model remembers of the words just before a slice (`tokens`: those heard
        before it). Started fresh in the middle of a sentence, it skipped the first few words as
        if waiting for a new sentence; given the words before, it hears the whole slice."""
        if not tokens:
            return None, None
        _, state = self.model.decoder(None, None)
        for t in tokens[-recent:-1]:
            _, state = self.model.decoder(self.mx.array([[t.id]]), state)
        return tokens[-1].id, state

    def _decode(self, features, lengths, config, last_token=None, state=None):
        if last_token is None:
            result, _ = self.model.decode(features, lengths, config=config)
        else:
            result, _ = self.model.decode(features, lengths, [last_token], [(*state, None)],
                                          config=config)
        return result[0]

    def _booster(self, vocab):
        if vocab not in self.boosters:
            from parakeet_mlx import boost
            from parakeet_mlx.parakeet import Beam, DecodingConfig
            words = boost.words({w: self.BOOST for w in boostable(vocab)})
            self.boosters[vocab] = DecodingConfig(decoding=Beam(
                beam_size=self.BEAM, booster=boost.lift(words, self.model.vocabulary)))
        return self.boosters[vocab]

    def _whisper(self, audio):
        vocab = self.cfg.get("vocabulary") or []
        return self.mlx_whisper.transcribe(
            audio,
            path_or_hf_repo=self.whisper_path,
            language=self.cfg.get("language"),
            initial_prompt=(", ".join(vocab) + ".") if vocab else None,
            condition_on_previous_text=False,
            temperature=0.0,
            verbose=None,
        )
