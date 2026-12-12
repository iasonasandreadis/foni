"""Clean-up of what you said, writing styles per app, and the learning dictionary."""
from foni.config import DEFAULT_CONFIG
from foni.learning import find_corrections
from foni.text import (
    apply_style,
    dedupe_repeats,
    faithful_edit,
    needs_ai,
    plausible_edit,
    postprocess,
    style_group,
)

CFG = dict(DEFAULT_CONFIG, ai_editing="smart", ai_engine="local")


class FakeEditor:
    def __init__(self, reply):
        self.reply, self.calls = reply, 0

    def clean(self, text, style, vocab, corrections=()):
        self.calls += 1
        return self.reply


# ---- clean-up without AI
def test_fillers_removed():
    assert postprocess("um so I think uh we should go", CFG)[0] == "So I think we should go"


def test_spoken_new_line():
    assert postprocess("first line new line second line", CFG)[0] == "First line\nSecond line"


def test_snippet():
    cfg = dict(CFG, snippets={"my email": "me@example.com"})
    assert postprocess("send it to my email", cfg)[0] == "Send it to me@example.com"


def test_hallucination_dropped():
    assert postprocess("Thank you.", CFG) == ("", False)


def test_repeats_removed():
    assert dedupe_repeats("I I think the the plan works") == "I think the plan works"


# ---- when the AI is used, and its safety checks
def test_clean_sentence_skips_ai():
    ed = FakeEditor("anything")
    assert postprocess("This sentence is already clean.", CFG, ed)[1] is False
    assert ed.calls == 0


def test_self_correction_uses_ai():
    assert needs_ai("meet on tuesday no wait wednesday")
    ed = FakeEditor("Meet on Wednesday.")
    assert postprocess("meet on tuesday no wait wednesday", CFG, ed) == ("Meet on Wednesday.", True)


def test_i_meant_is_a_correction_too():
    # "iCloud, I meant iCloud." used to be typed as said: "I meant" didn't reach the AI
    for said in ("iCloud, I meant iCloud.", "Have we seen, oh I meant had we seen it?",
                 "Θέλω τρία, εννοώ τέσσερα."):
        assert needs_ai(said, allow_non_latin=True)  # Greek goes to Claude, not the Mac model
    assert not needs_ai("It means a lot.")
    ed = FakeEditor("Had we seen it? Oh, I meant.")  # a leftover correction phrase is dropped
    assert postprocess("have we seen it oh I meant had we seen it", CFG, ed) == ("Had we seen it?", True)


def test_a_restated_correction_keeps_one_copy():
    assert postprocess("iCloud, I meant iCloud.", CFG, None) == ("iCloud.", False)  # was "ICloud, I meant iCloud."
    ed = FakeEditor("The meeting is at 4. I meant 4, so don't be late.")  # the Mac AI kept both
    assert postprocess("the meeting is at three I meant four so don't be late", CFG, ed) == \
        ("The meeting is at 4, so don't be late.", True)
    for kept in ("What I meant for my pointing at the end", "I mean okay we could do that",
                 "it typed have we seen and then oh I meant had we seen"):
        assert postprocess(kept, dict(CFG, ai_editing="off"), None)[0].lower() == kept.lower()


def test_ai_answering_is_rejected():
    assert not plausible_edit("what is the capital of france", "Here is the answer: Paris.")


def test_ai_dropping_a_question_is_rejected():
    assert not plausible_edit("are you coming? I hope so", "You are coming. I hope so.")


def test_ai_rewording_is_rejected():
    src = "send the invoice to mark sorry I mean to sarah by the end of the day"
    assert not faithful_edit(src, "Please forward the bill to Sarah before close of business.")
    assert faithful_edit(src, "Send the invoice to Sarah by the end of the day.")


def test_greek_skips_mac_ai_but_not_cloud_ai():
    text = "Ε λοιπόν θέλω να να πάμε για καφέ"
    ed = FakeEditor("Θέλω να πάμε για καφέ.")
    assert postprocess(text, CFG, ed)[1] is False
    for engine in ("cloud", "openai"):
        assert postprocess(text, dict(CFG, ai_engine=engine), FakeEditor("Λοιπόν, θέλω να πάμε για καφέ."))[1]


# ---- writing style per app
def test_style_groups():
    assert style_group("WhatsApp") == "personal"
    assert style_group("Slack") == "work"
    assert style_group("Mail") == "email"
    assert style_group("Notes") == "other"
    assert style_group("Claude") == "ai" and style_group("Terminal") == "ai"  # Claude Code too
    assert style_group("Cursor") is None and style_group("Xcode") is None   # code: never changed


def test_styles():
    s = "Yeah I'm coming. See you at 8."
    assert apply_style(s, "formal") == s
    assert apply_style(s, "casual") == "Yeah I'm coming. See you at 8"
    assert apply_style(s, "very_casual") == "yeah I'm coming. see you at 8"
    assert apply_style(s, "excited") == "Yeah I'm coming. See you at 8!"


def test_styles_keep_questions_acronyms_and_names():
    assert apply_style("Are you free?", "very_casual") == "are you free?"
    assert apply_style("RAM is fine. MacBook works.", "very_casual") == "RAM is fine. MacBook works"
    assert apply_style("Nikos said hi.", "very_casual", keep={"Nikos"}) == "Nikos said hi"
    assert apply_style("Well...", "casual") == "Well..."


def test_styles_greek():
    assert apply_style("Θα έρθω σε λίγο. Έλα.", "very_casual") == "θα έρθω σε λίγο. έλα"
    assert apply_style("Τι ώρα ξεκινάει;", "casual") == "Τι ώρα ξεκινάει;"


# ---- learning dictionary
def test_learns_a_misheard_word():
    pasted = "My Mac has sixteen gigs of rabbits."
    before = f"Hi. {pasted}"
    after = "Hi. My Mac has sixteen gigs of RAM."
    assert find_corrections(before, after, pasted) == [("rabbits", "RAM")]


def test_ignores_a_rewrite():
    pasted = "Let's meet on Friday."
    assert find_corrections(pasted, "Let's meet on Monday.", pasted) == []


def test_ignores_words_you_add_after_it():
    # you dictate, then keep typing: that's not a mis-heard word
    pasted = "I want to make a video about my new app called."
    for after in ("I want to make a video about my new app called https://jayandreadis.com/foni",
                  "I want to make a video about my new app called Foni.",
                  "I want to make a video about my new app, so called."):
        assert find_corrections(pasted, after, pasted) == [], after
    pasted = "Ask Steven."
    assert find_corrections(pasted, "Ask Steven/Alex.", pasted) == []


def test_ignores_words_you_cut():
    pasted = "It was really very good."
    assert find_corrections(pasted, "It was good.", pasted) == []


def test_still_learns_joined_and_split_words():
    pasted = "Upload it to test flight."
    assert find_corrections(pasted, "Upload it to TestFlight.", pasted) == [("test flight", "TestFlight")]
    pasted = "I paid for the clawed subscription."
    assert find_corrections(pasted, "I paid for the Claude subscription.", pasted) == [("clawed", "Claude")]


def test_ignores_rewrites_of_common_words():
    # these were learned before and then changed in every dictation ("but" typed as "Bet")
    for before, after in (("But I said so.", "Bet I said so."), ("Ask his team.", "Ask their team."),
                          ("Do it in the morning.", "Do it while morning."), ("Ask the mod.", "Ask the bot."),
                          ("I removed it.", "I remove it."), ("I'll go.", "I dont go.")):
        assert find_corrections(before, after, before) == [], after


def test_old_rewrites_are_forgotten_and_one_off_fixes_wait(tmp_path, monkeypatch):
    import json
    import foni.learning as learning
    path = tmp_path / "dictionary.json"
    monkeypatch.setattr(learning, "LEARNED_PATH", path)
    path.write_text(json.dumps({"but": {"to": "Bet", "count": 1}, "his": {"to": "their", "count": 3},
                                "rabbits": {"to": "RAM", "count": 1},
                                "martown": {"to": "markdown", "count": 1}}))
    d = learning.Dictionary()
    assert set(d.entries) == {"rabbits", "martown"}                 # the rewrites are gone
    assert set(json.loads(path.read_text())) == {"rabbits", "martown"}
    assert list(tmp_path.glob("dictionary.before-cleanup-*.json"))  # with a copy kept
    text = "my rabbits use martown"
    assert [h for h, _, _ in d.hints_for(text)] == ["rabbits"]      # RAM: an acronym, used at once
    d.add("martown", "markdown")                                     # fixed a second time
    assert sorted(h for h, _, _ in d.hints_for(text)) == ["martown", "rabbits"]


def test_a_question_asked_with_tell_me_may_lose_its_question_mark():
    # a 71 s dictation's clean-up was thrown away for this, and the raw text typed instead
    src = "then tell me, how does the how do the folders work? can a user put them there himself?"
    assert plausible_edit(src, "Then tell me how the folders work. Can a user put them there himself?")
    assert not plausible_edit("tell me how it works. are you coming?",
                              "Tell me how it works. You are coming.")   # a real question lost


def test_sh_heard_as_s_may_be_fixed():
    # with a Greek accent "she" was heard as "see": Claude fixed it, the safety check threw it away
    assert faithful_edit("see said see would be late so start without her",
                         "She said she would be late, so start without her.")
    assert faithful_edit("you sould check the logs", "You should check the logs.")
    assert not faithful_edit("see you at the shop on monday", "She showed her the shed on Monday.")


def test_good_cleanups_the_safety_check_used_to_throw_away():
    # real dictations from December: Claude was right and the check rejected it
    assert faithful_edit("Give me s a prom.", "Give me a prompt.")          # one misheard word
    assert faithful_edit("Trading View Bitcoin", "TradingView Bitcoin")      # joined words
    assert faithful_edit("Cause on test flight it says one point oh.", "Because on TestFlight it says 1.0.")
    assert plausible_edit("Here's a video where you can find it", "Here's a video where you can find it.")
    assert not plausible_edit("what's the capital of france", "Here's the answer: Paris.")
    src = "So I wanted your help to like find out like what's happening, you know?"
    assert plausible_edit(src, "So I wanted your help to find out what's happening.")
    src = "Did you do the edit yourself? And then tell me exactly how did you find those videos?"
    assert plausible_edit(src, "Did you do the edit yourself? And then tell me exactly how you found those videos.")


def test_look_alike_words_that_change_the_meaning_are_still_rejected():
    for said, wrote in (("we can do it today", "we can't do it today"),
                        ("meet me on tuesday at noon", "meet me on thursday at noon"),
                        ("it costs fifteen euros", "it costs fifty euros"),
                        ("i did send it", "i didn't send it")):
        assert not faithful_edit(said, wrote), wrote
