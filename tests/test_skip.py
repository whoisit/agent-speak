"""Skipping paragraphs (Player._play_reply with its producer, Player._synthesize): a skip that lands
on a chunk not made yet splits the rest of the reply again, so speech resumes with one short
sentence rather than after a whole full-size chunk. A fake engine stands in for Kokoro and a fake
playback for the audio device.
venv\\Scripts\\python -m unittest discover tests"""
import os
import sys
import threading
import time
import unittest

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".agents", "skills", "speak", "scripts"))
import player  # noqa: E402
import speak  # noqa: E402

SECONDS_PER_CHAR = 0.002  # the fake engine's speed: a full 400-character chunk takes 0.8 s


def paragraph(n):
    return " ".join(f"Paragraph {n} sentence {s} goes on{' a bit' * (s % 3)}." for s in range(14))


TEXT = "\n\n".join(paragraph(n) for n in range(6))


class FakeSynth:
    def __init__(self, state, engine, voice, voice_model):
        self.state = dict(state)

    def synth(self, text, path, in_memory=True):
        time.sleep(len(text) * SECONDS_PER_CHAR)
        return np.zeros(10, dtype=np.float32)


class RestartAt(unittest.TestCase):
    def test_the_rest_is_split_as_a_new_reply(self):
        reply = player.Reply(TEXT)
        i = speak.next_paragraph(reply.chunks, 0)
        while reply.chunks[i][0] < 3:
            i = speak.next_paragraph(reply.chunks, i)
        before = list(reply.chunks[:i]), list(reply.ready[:i])
        old_ready = reply.ready
        reply.restart_at(i)
        self.assertEqual(reply.chunks[:i], before[0])
        self.assertTrue(all(a is b for a, b in zip(reply.ready[:i], before[1])))
        fresh = [(3 + p, text, pause) for p, text, pause in speak.split_chunks(reply.paragraphs[3:])]
        self.assertEqual(reply.chunks[i:], fresh)
        self.assertEqual(reply.chunks[i][1], paragraph(3).split(". ")[0] + ".")  # one sentence
        self.assertEqual(len(reply.audio), len(reply.chunks))
        self.assertEqual(len(reply.ready), len(reply.chunks))
        self.assertIsNot(reply.ready, old_ready)  # a producer still on an earlier chunk keeps its own


class SkipMany(unittest.TestCase):
    def setUp(self):
        state = {"speed": 1.0, "engine": "kokoro"}
        self.patches = [(speak, "Synthesizer", FakeSynth),
                        (speak, "load_state", lambda: dict(state)),
                        (speak, "voices_for", lambda st, *a: st)]
        self.saved = [(mod, name, getattr(mod, name)) for mod, name, _ in self.patches]
        for mod, name, fake in self.patches:
            setattr(mod, name, fake)
        p = self.player = player.Player.__new__(player.Player)  # no audio stream or threads
        p.cond, p.paused, p.running = threading.Condition(), False, True
        self.played, self.fast = [], False

        def play(reply, audio):  # "plays" until skipped, or at once after the skips
            with p.cond:
                if reply.cancelled or reply.skip_paragraph:
                    return
                self.played.append((time.monotonic(), reply.chunks[reply.index]))
                p.cond.notify_all()
                p.cond.wait_for(lambda: reply.cancelled or reply.skip_paragraph or self.fast, timeout=10)
        p._play_buffer = play
        p._interrupt = lambda: None

    def tearDown(self):
        for mod, name, original in self.saved:
            setattr(mod, name, original)

    def test_resumes_with_a_short_sentence_after_skipping_five_paragraphs(self):
        p, reply = self.player, player.Reply(TEXT)
        p.current = reply
        thread = threading.Thread(target=p._play_reply, args=(reply,), daemon=True)
        thread.start()
        with p.cond:
            p.cond.wait_for(lambda: self.played, timeout=5)
            p.cond.wait_for(lambda: reply.making is not None, timeout=5)  # the producer is busy ahead
        for _ in range(5):
            p.skip_paragraph()
            with p.cond:  # the player takes each skip before the next press, as a person's would be
                p.cond.wait_for(lambda: not reply.skip_paragraph, timeout=5)
        skipped_at = time.monotonic()
        with p.cond:
            p.cond.wait_for(lambda: self.played[-1][1][0] == 5, timeout=5)
            when, (_, text, _) = self.played[-1]
            self.fast = True
            p.cond.notify_all()
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(text, paragraph(5).split(". ")[0] + ".")  # one short sentence first
        # at most the skipped chunk still being made, then the short one: well under two full chunks
        self.assertLess(when - skipped_at, 2 * speak.CHUNK_CHARS * SECONDS_PER_CHAR)
        # and the whole of paragraph 5 is read, nothing lost or repeated
        rest = [t for _, (para, t, _) in self.played if para == 5]
        self.assertEqual(" ".join(rest), paragraph(5))


if __name__ == "__main__":
    unittest.main()
