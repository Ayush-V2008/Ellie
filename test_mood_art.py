import unittest
from datetime import datetime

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
        self.assertEqual(art, MOOD_ART["playful"])
        self.assertTrue(art.isascii())


if __name__ == "__main__":
    unittest.main()
