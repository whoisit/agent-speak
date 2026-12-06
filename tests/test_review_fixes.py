"""Fixes from the December 2026 council review: text cleaning, chunk boundaries, settings saves,
the panel's play/pause button.  venv\\Scripts\\python -m unittest discover tests"""
import json
import os
import sys
import tempfile
import threading
import unittest
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".agents", "skills", "speak", "scripts"))
import speak  # noqa: E402
from textclean import clean  # noqa: E402


class CleanText(unittest.TestCase):
    def test_slash_joined_words_keep_both(self):
        self.assertEqual(clean("Toggle speech on/off."), "Toggle speech on off.")

    def test_paths_still_shortened(self):
        self.assertEqual(clean(r"Edit scripts/glow.py and D:\Work\x\y.txt now."), "Edit glow.py and y.txt now.")
        self.assertEqual(clean("See .agents/skills/speak for it."), "See speak for it.")

    def test_url_in_inline_code_keeps_the_rest(self):
        text = "Open `http://localhost:3000` in your browser, then check the server logs and verify `state.json`."
        self.assertEqual(clean(text), "Open in your browser, then check the server logs and verify state.json.")

    def test_heading_stays_its_own_paragraph(self):
        self.assertEqual(clean("Intro.\n\n## Heading\n\nBody."), "Intro.\n\nHeading\n\nBody.")

    def test_inline_triple_backticks_dont_open_a_block(self):
        text = "Fixed the ``` handling.\n\nHere:\n\n```python\nx = 1\n```\n\nDone."
        self.assertEqual(clean(text), "Fixed the handling.\n\nHere:\n\nDone.")

    def test_unclosed_and_nested_fences(self):
        self.assertEqual(clean("Start.\n\n```\ncode cut off"), "Start.")
        self.assertEqual(clean("Wrap:\n\n````md\n```py\ninner\n```\n````\n\nAfter."), "Wrap:\n\nAfter.")

    def test_stray_backticks_never_hide_prose(self):
        middle = "This long paragraph in the middle must be read aloud in full, every word of it."
        for text in (f"Wrap the output in ``` fences when you paste it.\n\n{middle}\n\nThen run `foo` again.",
                     f"Use the ` key.\n\n{middle}\n\nThen `foo` and `bar` done."):
            self.assertIn(middle, clean(text))

    def test_fence_opened_mid_line(self):
        text = "Run this: ```bash\nnpm i\n```\n\nThen this.\n\n```\nmore\n```\n\nEnd."
        self.assertEqual(clean(text), "Run this:\n\nThen this.\n\nEnd.")

    def test_windows_line_ends(self):
        self.assertEqual(clean("Intro\r\n```python\r\nx = 1\r\n```\r\nOutro"), "Intro\n\nOutro")

    def test_not_paths_or_list_items(self):
        self.assertEqual(clean("Options:/foo is a flag."), "Options:/foo is a flag.")
        self.assertEqual(clean("It was released in\n2019. It was good."), "It was released in 2019. It was good.")
        self.assertEqual(clean("1. First\n2. Second"), "First\n\nSecond")


class Chunks(unittest.TestCase):
    def test_paragraph_after_a_split_one_starts_a_chunk(self):
        long_para = " ".join(f"Sentence number {n} goes on for a while here." for n in range(12))
        paras = ["Short opening line.", long_para, "Short next paragraph.", "And another."]
        chunks = speak.split_chunks(paras)
        for i, (p, text, _) in enumerate(chunks):
            began_inside = i and chunks[i - 1][0] + chunks[i - 1][1].count("\n") == p
            if began_inside:
                self.assertNotIn("\n", text, "a chunk that began inside a paragraph took another one")
        # skipping from inside the long paragraph lands on the next one, which is not lost
        inside = next(i for i, c in enumerate(chunks) if c[0] == 1)
        landing = speak.next_paragraph(chunks, inside)
        self.assertTrue(chunks[landing][1].startswith("Short next paragraph."))

    def test_long_unpunctuated_text_is_cut(self):
        chunks = speak.split_chunks(["word " * 300])
        self.assertTrue(all(len(text) <= speak.CHUNK_CHARS for _, text, _ in chunks))
        self.assertEqual(" ".join(t for _, t, _ in chunks).split(), ["word"] * 300)


class SaveChanges(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.saved = speak.STATE_FILE
        speak.STATE_FILE = os.path.join(self.dir, "state.json")

    def tearDown(self):
        speak.STATE_FILE = self.saved

    def test_only_the_commands_edits_are_saved(self):
        speak.save_state({**speak.DEFAULT_STATE, "speed": 1.0, "voice_overrides": {"a": {"enabled": True}}})
        before = speak.load_state()
        after = json.loads(json.dumps(before))
        after["speed"] = 1.3
        after["voice_overrides"]["b"] = {"enabled": False}
        # meanwhile another process changed something else
        speak.update_state(lambda s: s.update(glow=False) or s["voice_overrides"].update(c={"enabled": True}))
        speak.save_changes(before, after)
        state = speak.load_state()
        self.assertEqual(state["speed"], 1.3)
        self.assertFalse(state["glow"])
        self.assertEqual(set(state["voice_overrides"]), {"a", "b", "c"})

    def test_first_overrides_from_two_sessions_both_kept(self):
        speak.save_state({k: v for k, v in speak.DEFAULT_STATE.items() if k != "voice_overrides"})
        before = speak.load_state()
        mine = json.loads(json.dumps(before))
        mine["voice_overrides"]["session:a"] = {"enabled": True}
        speak.update_state(lambda s: s["voice_overrides"].update({"session:b": {"enabled": False}}))
        speak.save_changes(before, mine)
        self.assertEqual(set(speak.load_state()["voice_overrides"]), {"session:a", "session:b"})

    def test_two_fields_of_one_scope_both_kept(self):
        speak.save_state({**speak.DEFAULT_STATE, "voice_overrides": {"project:x": {"enabled": True}}})
        before = speak.load_state()
        mine = json.loads(json.dumps(before))
        mine["voice_overrides"]["project:x"]["kokoro_voice"] = "bf_emma"
        speak.update_state(lambda s: s["voice_overrides"]["project:x"].update(enabled=False))
        speak.save_changes(before, mine)
        self.assertEqual(speak.load_state()["voice_overrides"]["project:x"], {"enabled": False, "kokoro_voice": "bf_emma"})

    def test_google_usage_alone_is_saved(self):
        speak.save_state({**speak.DEFAULT_STATE, "enabled": False})
        speak.add_google_usage("Chirp3", 120)
        state = speak.load_state()
        self.assertFalse(state["enabled"])
        self.assertEqual(state["usage"]["Chirp3"], 120)

    def test_wrong_type_falls_back_to_default(self):
        with open(speak.STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({"usage": None, "voice_overrides": [], "speed": 1.4}, f)
        state = speak.load_state()
        self.assertEqual(state["usage"], speak.DEFAULT_STATE["usage"])
        self.assertEqual(state["voice_overrides"], {})
        self.assertEqual(state["speed"], 1.4)

    def test_google_key_forms(self):
        saved_env, saved_var = speak.ENV_FILE, os.environ.pop("GOOGLE_TTS_API_KEY", None)
        speak.ENV_FILE = os.path.join(self.dir, ".env")
        try:
            for line, encoding in [('GOOGLE_TTS_API_KEY="abc" # my key', "utf-8"),
                                   ("GOOGLE_TTS_API_KEY='abc'", "utf-8"),
                                   ("GOOGLE_TTS_API_KEY=abc#note", "utf-8"),
                                   ("GOOGLE_TTS_API_KEY=abc", "utf-8-sig")]:
                with open(speak.ENV_FILE, "w", encoding=encoding) as f:
                    f.write(line + "\n")
                self.assertEqual(speak.google_key(), "abc", line)
        finally:
            speak.ENV_FILE = saved_env
            if saved_var is not None:
                os.environ["GOOGLE_TTS_API_KEY"] = saved_var

    def test_defaults_are_not_shared(self):
        speak.load_state()["usage"]["X"] = 1
        self.assertNotIn("X", speak.DEFAULT_STATE["usage"])


class PlayButton(unittest.TestCase):
    def setUp(self):
        import player
        p = self.player = player.Player.__new__(player.Player)
        p.cond, p.queue, p.running, p.paused = threading.Condition(), deque(), True, False
        p.waiting, p.start_now, p.current = None, False, None
        self.toggles = []
        p.toggle_pause = lambda: (self.toggles.append(1), setattr(p, "paused", not p.paused))

    def test_play_on_a_held_reply_starts_it(self):
        self.player.waiting = object()
        self.player.press("play")
        self.assertTrue(self.player.start_now)
        self.assertEqual(self.toggles, [])

    def test_late_play_click_doesnt_pause_a_started_reply(self):
        self.player.press("play")  # the reply started just before the click: nothing to do
        self.assertFalse(self.player.paused)

    def test_stop_ends_a_pause(self):
        self.player._cancel_current = lambda: None
        self.player.paused = True
        self.player.stop()
        self.assertFalse(self.player.paused)  # later replies aren't held until someone presses Resume

    def test_pause_then_play(self):
        self.player.press("pause")
        self.assertTrue(self.player.paused)
        self.player.press("play")
        self.assertFalse(self.player.paused)


if __name__ == "__main__":
    unittest.main()
