"""The hold before a reply starts (Player._hold): after another reply, and while the user types or
talks, with typing and the microphone faked.
venv\\Scripts\\python -m unittest discover tests"""
import os
import sys
import threading
import time
import unittest
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".agents", "skills", "speak", "scripts"))
import activity  # noqa: E402
import player  # noqa: E402

SECONDS = 0.3


class Next:
    """A queued reply, as far as the hold looks at it."""
    def __init__(self, immediate=False):
        self.immediate = immediate


class Handoff(unittest.TestCase):
    handoff = True  # the hold after another reply

    def setUp(self):
        self.typed, self.mic, self.seconds = 0.0, False, SECONDS
        self.patches = [(activity, "last_typed", lambda: self.typed),
                        (activity, "microphone_in_use", lambda: self.mic),
                        (player.speak, "load_state", lambda: {"handoff": self.seconds}),
                        (player, "TYPING_GAP", SECONDS)]
        self.saved = [(mod, name, getattr(mod, name)) for mod, name, _ in self.patches]
        for mod, name, fake in self.patches:
            setattr(mod, name, fake)
        p = self.player = player.Player.__new__(player.Player)  # no audio stream or threads
        p.cond, p.queue, p.running, p.paused = threading.Condition(), deque([Next()]), True, False
        p.waiting, p.wait_until, p.held_by, p.start_now, p.current = None, 0.0, None, False, None
        self.held = set()

    def tearDown(self):
        for mod, name, original in self.saved:
            setattr(mod, name, original)

    def run_handoff(self, during=None):
        """Seconds the hold took and its result; `during(t)` runs every 20 ms meanwhile."""
        result, start = [], time.monotonic()
        def go():
            with self.player.cond:
                result.append(self.player._hold(self.handoff))
        thread = threading.Thread(target=go)
        thread.start()
        while thread.is_alive():
            if during:
                during(time.monotonic() - start)
            thread.join(0.02)
        return time.monotonic() - start, result[0]

    def test_waits_its_time(self):
        took, go = self.run_handoff()
        self.assertTrue(go)
        self.assertAlmostEqual(took, SECONDS, delta=0.12)

    def test_typing_holds_until_a_pause_after_the_last_key(self):
        def typing(t):
            if t < 0.6:
                self.typed = time.monotonic()
        took, go = self.run_handoff(typing)
        self.assertTrue(go)
        self.assertAlmostEqual(took, 0.6 + SECONDS, delta=0.15)

    def test_microphone_holds_while_on(self):
        def talking(t):
            self.mic = t < 0.5
            self.held.add(self.player.held_by)
        took, go = self.run_handoff(talking)
        self.assertTrue(go)
        self.assertIn("talking", self.held)
        self.assertGreater(took, 0.5 + SECONDS - 0.15)

    def test_play_starts_a_held_reply_now(self):
        def typing_then_play(t):
            self.typed = time.monotonic()
            if t > 0.2:
                self.player.next_reply()
        took, go = self.run_handoff(typing_then_play)
        self.assertTrue(go)
        self.assertLess(took, 0.35)

    def test_pause_keeps_it_waiting(self):
        def pause(t):
            if t > 0.1 and not self.player.paused:
                with self.player.cond:
                    self.player.paused = True  # what toggle_pause does, without the audio stream
                    self.player.cond.notify_all()
        took, go = self.run_handoff(pause)
        self.assertFalse(go)
        self.assertLess(took, 0.25)


class FirstReply(Handoff):
    """A reply that arrives with nothing playing: held only while the user types or talks."""
    handoff = False

    def test_waits_its_time(self):
        took, go = self.run_handoff()  # nobody typing: no pause, no panel
        self.assertTrue(go)
        self.assertLess(took, 0.06)
        self.assertIsNone(self.player.waiting)

    def test_typing_holds_until_a_pause_after_the_last_key(self):
        self.typed = time.monotonic()  # typing when it arrives
        def typing(t):
            if t < 0.5:
                self.typed = time.monotonic()
            self.held.add(self.player.held_by)
        took, go = self.run_handoff(typing)
        self.assertTrue(go)
        self.assertIn("typing", self.held)  # what the panel shows: "after you type"
        self.assertAlmostEqual(took, 0.5 + SECONDS, delta=0.15)

    def test_microphone_holds_while_on(self):
        self.mic = True
        super().test_microphone_holds_while_on()

    def test_play_starts_a_held_reply_now(self):
        self.typed = time.monotonic()
        super().test_play_starts_a_held_reply_now()

    def test_pause_keeps_it_waiting(self):
        self.typed = time.monotonic()
        super().test_pause_keeps_it_waiting()

    def test_a_reply_asked_for_now_isnt_held(self):
        self.player.queue = deque([Next(immediate=True)])  # the clipboard, /speak test
        self.typed = time.monotonic()
        took, go = self.run_handoff(lambda t: setattr(self, "typed", time.monotonic()))
        self.assertTrue(go)
        self.assertLess(took, 0.06)

    def test_handoff_zero_turns_holds_off(self):
        self.seconds = 0
        self.typed = time.monotonic()
        took, go = self.run_handoff(lambda t: setattr(self, "typed", time.monotonic()))
        self.assertTrue(go)
        self.assertLess(took, 0.06)


if __name__ == "__main__":
    unittest.main()
