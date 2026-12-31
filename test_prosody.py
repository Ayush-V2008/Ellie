from pathlib import Path
import threading
import unittest
from unittest.mock import patch

import config
import prosody
import tts
from prosody import (
    FRAGMENT_GAP_MS,
    MAX_FRAGMENT_WORDS,
    QUESTION_EXCLAMATION_GAP_MS,
    SENTENCE_GAP_MS,
    ProsodyTTSPlayer,
    _LockedSecrets,
    gap_ms_after,
    split_fragments,
)


class ProsodySplitterTests(unittest.TestCase):
    def test_splitter_breaks_at_commas_and_conjunctions_with_word_cap(self):
        text = (
            "Hey Ayush, listen to me. I'm Ellie, and I'm really glad "
            "you're here today. I'm tired and I want to go home because it's late."
        )
        fragments = split_fragments(text)
        self.assertEqual(
            " ".join(fragment.text for fragment in fragments),
            " ".join(text.split()),
        )
        self.assertLessEqual(
            max(len(fragment.text.split()) for fragment in fragments),
            MAX_FRAGMENT_WORDS,
        )
        texts = [fragment.text for fragment in fragments]
        self.assertIn("Hey Ayush,", texts)
        self.assertIn("listen to me.", texts)
        self.assertIn("I'm tired", texts)
        self.assertIn("and I want to go home", texts)
        self.assertIn("because it's late.", texts)

    def test_long_unpunctuated_sentence_is_capped(self):
        text = "one two three four five six seven eight nine ten eleven twelve."
        fragments = split_fragments(text)
        self.assertEqual(
            [fragment.text for fragment in fragments],
            ["one two three four five six seven eight", "nine ten eleven twelve."],
        )
        self.assertTrue(all(len(f.text.split()) <= MAX_FRAGMENT_WORDS for f in fragments))

    def test_gaps_are_short_for_fragments_and_longer_for_question_exclamation(self):
        self.assertGreaterEqual(FRAGMENT_GAP_MS, 120)
        self.assertLessEqual(FRAGMENT_GAP_MS, 200)
        self.assertEqual(gap_ms_after("Hey Ayush,"), FRAGMENT_GAP_MS)
        self.assertEqual(gap_ms_after("I am tired"), FRAGMENT_GAP_MS)
        self.assertEqual(gap_ms_after("That was close."), SENTENCE_GAP_MS)
        self.assertEqual(gap_ms_after("Are you ready?"), QUESTION_EXCLAMATION_GAP_MS)
        self.assertEqual(gap_ms_after("Pinky promise!"), QUESTION_EXCLAMATION_GAP_MS)
        self.assertGreater(QUESTION_EXCLAMATION_GAP_MS, FRAGMENT_GAP_MS)
        self.assertGreater(QUESTION_EXCLAMATION_GAP_MS, SENTENCE_GAP_MS)

    def test_plan_uses_longer_gap_after_question_and_no_trailing_gap(self):
        fragments = split_fragments("Are you ready? Let's go!")
        self.assertEqual(fragments[0].text, "Are you ready?")
        self.assertEqual(fragments[0].gap_ms_after, QUESTION_EXCLAMATION_GAP_MS)
        self.assertEqual(fragments[-1].text, "Let's go!")
        self.assertEqual(fragments[-1].gap_ms_after, 0)

    def test_locked_h1_voice_parameters_are_unchanged(self):
        self.assertEqual(prosody.XTTS_LOCKED_SEED, 20261227)
        self.assertEqual(prosody.XTTS_LOCKED_TEMPERATURE, 0.55)
        self.assertEqual(config.XTTS_REFERENCE_IDS, list(prosody.XTTS_LOCKED_REFS))
        self.assertEqual(config.XTTS_TEMPERATURE, 0.55)
        # TTSPlayer adds 1 to randbelow(...), so the proxy must yield seed - 1.
        self.assertEqual(_LockedSecrets().randbelow(2**31 - 1) + 1, 20261227)


class VoiceModeTests(unittest.TestCase):
    def test_voice_mode_api_and_locked_edge_selection(self):
        player = ProsodyTTSPlayer()
        player._xtts_enabled = True
        try:
            self.assertEqual(player.voice_mode, "xtts")
            self.assertFalse(player.voice_locked)
            self.assertEqual(player.xtts_state, "idle")
            self.assertTrue(player._should_use_xtts())

            player.set_voice_mode("edge", locked=True)
            self.assertEqual(player.voice_mode, "edge")
            self.assertTrue(player.voice_locked)
            self.assertFalse(player._should_use_xtts())

            player.set_voice_mode("xtts", locked=False)
            self.assertTrue(player._should_use_xtts())
            with self.assertRaises(ValueError):
                player.set_voice_mode("unknown", locked=False)
        finally:
            player.shutdown()


class TTSTempDirTests(unittest.TestCase):
    def test_temp_dir_is_under_project_data_and_writable(self):
        player = ProsodyTTSPlayer()
        try:
            temp_dir = Path(player._temp_dir).resolve()
            data_root = (Path(config.BASE_DIR) / "data").resolve()
            self.assertTrue(str(temp_dir).startswith(str(data_root)))
            self.assertNotIn(".venv_xtts", str(temp_dir).lower())
            probe = temp_dir / "probe.wav"
            probe.write_bytes(b"RIFF")
            self.assertTrue(probe.is_file())
            probe.unlink()
        finally:
            player.shutdown()


class ProsodyGapInsertionTests(unittest.TestCase):
    def make_player(self):
        player = object.__new__(ProsodyTTSPlayer)
        player._prosody_gap_lock = threading.Lock()
        player._prosody_gap_active = True
        player._prosody_pending_gap_ms = 0
        player._prosody_gap_by_path = {
            Path("a.wav"): FRAGMENT_GAP_MS,
            Path("b.wav"): QUESTION_EXCLAMATION_GAP_MS,
            Path("c.wav"): 0,
        }
        return player

    def test_playback_waits_for_gap_between_fragments_in_order(self):
        player = self.make_player()
        events = []

        class FakeStop:
            def __init__(self, interrupt_on=None):
                self.interrupt_on = interrupt_on
                self.calls = []

            def is_set(self):
                return False

            def wait(self, seconds):
                self.calls.append(seconds)
                events.append(("wait", seconds))
                return self.interrupt_on == len(self.calls)

        def fake_play(self_player, path, stop_event, on_start=None):
            events.append(("play", Path(path).name))
            if on_start is not None:
                on_start()
            return True

        stop = FakeStop()
        with patch.object(tts.TTSPlayer, "_play_file", fake_play):
            self.assertTrue(player._play_file(Path("a.wav"), stop, None))
            self.assertTrue(player._play_file(Path("b.wav"), stop, None))
            self.assertTrue(player._play_file(Path("c.wav"), stop, None))

        self.assertEqual(
            events,
            [
                ("play", "a.wav"),
                ("wait", FRAGMENT_GAP_MS / 1000.0),
                ("play", "b.wav"),
                ("wait", QUESTION_EXCLAMATION_GAP_MS / 1000.0),
                ("play", "c.wav"),
            ],
        )
        self.assertEqual(
            stop.calls,
            [FRAGMENT_GAP_MS / 1000.0, QUESTION_EXCLAMATION_GAP_MS / 1000.0],
        )

    def test_gap_wait_is_interruptible_before_next_fragment(self):
        player = self.make_player()
        events = []

        class FakeStop:
            def __init__(self):
                self.calls = 0

            def is_set(self):
                return False

            def wait(self, seconds):
                self.calls += 1
                events.append(("wait", seconds))
                return self.calls == 1

        def fake_play(self_player, path, stop_event, on_start=None):
            events.append(("play", Path(path).name))
            return True

        stop = FakeStop()
        with patch.object(tts.TTSPlayer, "_play_file", fake_play):
            self.assertTrue(player._play_file(Path("a.wav"), stop, None))
            self.assertFalse(player._play_file(Path("b.wav"), stop, None))
        self.assertEqual(
            events,
            [("play", "a.wav"), ("wait", FRAGMENT_GAP_MS / 1000.0)],
        )


if __name__ == "__main__":
    unittest.main()
