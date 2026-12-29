import importlib
import sys
import unittest
from datetime import datetime
from unittest.mock import patch

import mood_art
from mood_art import MOOD_ART, classify_mood, mood_art_for


class MoodArtTests(unittest.TestCase):
    def test_supportive_context_selects_caring_art(self):
        self.assertEqual(classify_mood("I've had a rough day and feel anxious", "I'm here."), "caring")

    def test_earned_win_selects_proud_art(self):
        self.assertEqual(classify_mood("I fixed the bug", "I'm proud of you."), "proud")

    def test_sleep_cues_select_sleepy_art(self):
        self.assertEqual(classify_mood("I am exhausted", "Go get some rest."), "sleepy")

    def test_teasing_procrastination_selects_annoyed_art(self):
        self.assertEqual(classify_mood("Still procrastinating", "You forgot again?"), "annoyed")

    def test_late_night_defaults_to_sleepy(self):
        late_night = datetime(2026, 12, 29, 23, 30)
        self.assertEqual(classify_mood("What are you doing?", "Nothing much.", now=late_night), "sleepy")

    def test_normal_exchange_defaults_to_playful_and_returns_ascii(self):
        art = mood_art_for(
            "What's up?",
            "Not much.",
            now=datetime(2026, 12, 29, 14, 0),
        )
        self.assertIn(art, mood_art.MOOD_VARIANTS["playful"])
        self.assertTrue(art.isascii())

    def test_pick_mood_art_random_variant_without_immediate_repeat(self):
        variants = mood_art.MOOD_VARIANTS["playful"]
        self.assertGreater(len(variants), 1)
        previous = None
        seen = set()
        for _ in range(60):
            art = mood_art.pick_mood_art("playful")
            self.assertIn(art, variants)
            self.assertNotEqual(art, previous)
            seen.add(art)
            previous = art
        self.assertGreater(len(seen), 1)

    def test_animation_frames_cycle_for_each_mood(self):
        for mood in ("playful", "proud", "caring", "sleepy", "annoyed"):
            with self.subTest(mood=mood):
                frames = mood_art.animation_frames_for_mood(mood)
                self.assertGreaterEqual(len(frames), 2)
                art = mood_art.pick_mood_art(mood)
                display = mood_art.display_frames_for_mood(mood, art)
                self.assertEqual(display[0], art)
                self.assertEqual(display[1:], frames)

    def test_fallback_to_old_art_when_library_import_fails(self):
        try:
            with patch.dict(sys.modules, {"ascii_library": None}):
                importlib.reload(mood_art)
                self.assertEqual(
                    mood_art.MOOD_VARIANTS["playful"],
                    [mood_art._FALLBACK_MOOD_ART["playful"]],
                )
                self.assertEqual(
                    mood_art.MOOD_ART["proud"], mood_art._FALLBACK_MOOD_ART["proud"]
                )
                self.assertEqual(mood_art.animation_frames_for_mood("sleepy"), [])
                self.assertEqual(
                    mood_art.pick_mood_art("sleepy"),
                    mood_art._FALLBACK_MOOD_ART["sleepy"],
                )
        finally:
            importlib.reload(mood_art)

    def test_mood_art_default_matches_first_library_variant(self):
        self.assertEqual(MOOD_ART["proud"], mood_art.MOOD_VARIANTS["proud"][0])


if __name__ == "__main__":
    unittest.main()
