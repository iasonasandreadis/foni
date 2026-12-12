"""Pasting: your clipboard is put back only after the app has taken the dictation. A fixed
0.4 s wait made a busy app paste what you had copied before (a web address) instead."""
import subprocess
import threading
import time

import pytest
from AppKit import NSApplication, NSPasteboard, NSPasteboardTypeString
from Foundation import NSDate, NSRunLoop

import foni.system as system


@pytest.fixture
def clipboard(monkeypatch):
    """The real clipboard (put back afterwards), with ⌘V replaced by a pretend app that reads
    the clipboard after `app["delay"]` seconds (None: never)."""
    pb = NSPasteboard.generalPasteboard()
    saved = system.snapshot_clipboard()
    app = {"delay": 0.0, "got": None}

    def press(key):
        if app["delay"] is None:
            return

        def read():
            time.sleep(app["delay"])
            app["got"] = subprocess.run(["pbpaste"], capture_output=True, text=True).stdout
        threading.Thread(target=read, daemon=True).start()
    monkeypatch.setattr(system, "press_cmd", press)
    monkeypatch.setattr(system, "PASTE_WAIT", 1.5)
    NSApplication.sharedApplication()
    yield pb, app
    system.restore_clipboard(saved)


def run_on_worker(fn):
    """Like Foni: pasting on a worker thread while the main thread runs the menu's run loop."""
    done = threading.Event()
    threading.Thread(target=lambda: (fn(), done.set()), daemon=True).start()
    while not done.is_set():
        NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.02))


def _copy(pb, text):
    pb.clearContents()
    pb.setString_forType_(text, NSPasteboardTypeString)


@pytest.mark.parametrize("delay", [0.0, 0.8])
def test_the_app_gets_the_dictation_even_when_it_reads_late(clipboard, delay):
    pb, app = clipboard
    _copy(pb, "https://example.com/what-you-copied")
    app["delay"] = delay
    run_on_worker(lambda: system.type_text("Hello from Foni"))
    assert app["got"] == "Hello from Foni"
    assert pb.stringForType_(NSPasteboardTypeString) == "https://example.com/what-you-copied"


def test_your_clipboard_comes_back_when_nothing_reads_it(clipboard):
    pb, app = clipboard
    _copy(pb, "what you copied")
    app["delay"] = None
    start = time.time()
    run_on_worker(lambda: system.type_text("Hello"))
    assert pb.stringForType_(NSPasteboardTypeString) == "what you copied"
    assert time.time() - start < 2.5


def test_a_clipboard_manager_reading_first_doesnt_cut_the_paste_short(clipboard, monkeypatch):
    pb, app = clipboard
    _copy(pb, "what you copied")
    app["delay"] = 0.7                                  # the app, busy, reads at 0.7 s
    real = system.press_cmd

    def press(key):                                     # a clipboard manager reads at once
        subprocess.run(["pbpaste"], capture_output=True)
        real(key)
    monkeypatch.setattr(system, "press_cmd", press)
    run_on_worker(lambda: system.type_text("Hello from Foni"))
    assert app["got"] == "Hello from Foni"
    assert pb.stringForType_(NSPasteboardTypeString) == "what you copied"


def test_something_you_copy_meanwhile_is_not_overwritten(clipboard):
    pb, app = clipboard
    _copy(pb, "old")
    app["delay"] = None

    def you_copy():
        time.sleep(0.3)
        _copy(pb, "new thing you copied")
    threading.Thread(target=you_copy, daemon=True).start()
    run_on_worker(lambda: system.type_text("Hello"))
    assert pb.stringForType_(NSPasteboardTypeString) == "new thing you copied"
