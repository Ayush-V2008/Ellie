import json
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import art_generator
import assistant
import mood_art


class ArtValidationTests(unittest.TestCase):
    def test_accepts_valid_ascii_art(self):
        art = " /\\_/\\\n( o.o )\n > ^ <"
        valid, cleaned, error = art_generator.validate_art(art)
        self.assertTrue(valid, error)
        self.assertEqual(cleaned, art)

    def test_accepts_max_width_and_max_lines(self):
        wide = "a" * 24
        valid, cleaned, error = art_generator.validate_art(wide)
        self.assertTrue(valid, error)
        self.assertEqual(cleaned, wide)
        tall = "\n".join(f"line {index}" for index in range(10))
        valid, cleaned, error = art_generator.validate_art(tall)
        self.assertTrue(valid, error)
        self.assertEqual(len(cleaned.splitlines()), 10)

    def test_rejects_invalid_width_lines_charset_and_empty(self):
        cases = {
            "too wide": "x" * 25,
            "too many lines": "\n".join(["x"] * 11),
            "non ascii": "  (o\u2022o)",
            "emoji": "cat \U0001f431",
            "tab": "  (o\to)",
            "backtick": "  `cat`",
            "empty": "   \n\n",
        }
        for label, candidate in cases.items():
            with self.subTest(label=label):
                valid, cleaned, error = art_generator.validate_art(candidate)
                self.assertFalse(valid, label)
                self.assertEqual(cleaned, "")
                self.assertTrue(error)

    def test_strips_markdown_fences_and_surrounding_text(self):
        raw = "Here is your cat:\n```ascii\n /\\_/\\\n( o.o )\n > ^ <\n```\nHope you like it!"
        cleaned = art_generator.strip_markdown_fences(raw)
        self.assertEqual(cleaned, " /\\_/\\\n( o.o )\n > ^ <")
        valid, art, error = art_generator.validate_art(raw)
        self.assertTrue(valid, error)
        self.assertEqual(art, " /\\_/\\\n( o.o )\n > ^ <")

    def test_extract_draw_topic(self):
        self.assertEqual(art_generator.extract_draw_topic("draw a cat"), "cat")
        self.assertEqual(
            art_generator.extract_draw_topic("hey ellie, can you sketch me a happy cat?"),
            "happy cat",
        )
        self.assertEqual(
            art_generator.extract_draw_topic("draw something cute"), "cute"
        )
        self.assertEqual(
            art_generator.extract_draw_topic("show me your art"),
            "Ellie's current mood",
        )

    def test_prompt_contains_mood_topic_rules_and_retry_note(self):
        prompt = art_generator.build_art_prompt(
            "playful",
            "cat",
            [" /\\_/\\\n( o.o )\n > ^ <", "(o^.^o)"],
            error="line 1 is too wide",
        )
        self.assertIn("Mood: playful", prompt)
        self.assertIn("cat", prompt)
        self.assertIn("Maximum 24 characters wide", prompt)
        self.assertIn("Maximum 10 lines", prompt)
        self.assertIn("No markdown code fences", prompt)
        self.assertIn("previous attempt was rejected: line 1 is too wide", prompt)
        self.assertIn("(o^.^o)", prompt)

    def test_big_mode_accepts_40x18_and_block_braille_only(self):
        wide = "a" * 40
        tall = "\n".join(f"line {index}" for index in range(18))
        unicode_art = art_generator.BIG_ART_SAMPLES[1]
        for label, candidate in (
            ("wide", wide),
            ("tall", tall),
            ("block-braille", unicode_art),
        ):
            with self.subTest(label=label):
                valid, cleaned, error = art_generator.validate_art(candidate, big=True)
                self.assertTrue(valid, error)
                self.assertEqual(cleaned.strip("\n"), candidate.strip("\n"))
                valid_small, _, _ = art_generator.validate_art(candidate)
                self.assertFalse(valid_small, label)

    def test_big_mode_rejects_over_limits_and_other_unicode(self):
        cases = {
            "too wide": "a" * 41,
            "too many lines": "\n".join(["x"] * 19),
            "emoji": "dragon \U0001f432",
            "other unicode": "dragon \u2500",
            "tab": "dragon\tfire",
            "backtick": "dragon `fire`",
        }
        for label, candidate in cases.items():
            with self.subTest(label=label):
                valid, cleaned, error = art_generator.validate_art(candidate, big=True)
                self.assertFalse(valid, label)
                self.assertEqual(cleaned, "")
                self.assertTrue(error)

    def test_is_big_art_request(self):
        for text in (
            "draw a cat",
            "draw a dragon",
            "draw a flower",
            "draw a big dragon",
            "draw something detailed",
            "sketch a dragon with big wings",
        ):
            with self.subTest(text=text):
                self.assertTrue(art_generator.is_big_art_request(text))
        for text in ("draw something cute", "show me your art", "draw me something"):
            with self.subTest(text=text):
                self.assertFalse(art_generator.is_big_art_request(text))

    def test_big_prompt_includes_two_big_library_samples_and_limits(self):
        samples = art_generator.big_art_examples()
        self.assertEqual(len(samples), 2)
        self.assertEqual(samples, list(art_generator.BIG_ART_SAMPLES))
        for sample in samples:
            valid, _, error = art_generator.validate_art(sample, big=True)
            self.assertTrue(valid, error)
        prompt = art_generator.build_art_prompt(
            "playful", "dragon", samples, big=True
        )
        self.assertIn("Maximum 40 characters wide", prompt)
        self.assertIn("Maximum 18 lines", prompt)
        self.assertIn("block characters", prompt)
        self.assertIn("braille patterns", prompt)
        self.assertIn("No markdown code fences", prompt)
        for sample in samples:
            self.assertIn(sample, prompt)
        self.assertNotIn("Maximum 24 characters wide", prompt)
        self.assertNotIn("Maximum 10 lines", prompt)


class ArtCollectionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "ellie_art_collection.json"

    def tearDown(self):
        self._tmp.cleanup()

    def test_save_pinned_art_to_collection(self):
        art = " /\\_/\\\n( o.o )\n > ^ <"
        self.assertTrue(art_generator.save_art_to_collection("playful", art, path=self.path))
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["mood"], "playful")
        self.assertEqual(saved[0]["art"], art)
        parsed = datetime.fromisoformat(saved[0]["date"])
        self.assertIsNotNone(parsed.tzinfo)

    def test_collection_deduplicates_and_tolerates_malformed_file(self):
        art = "(o^.^o)"
        art_generator.save_art_to_collection("playful", art, path=self.path)
        art_generator.save_art_to_collection("playful", art, path=self.path)
        self.assertEqual(len(art_generator.load_art_collection(self.path)), 1)
        self.path.write_text("{not valid json", encoding="utf-8")
        self.assertEqual(art_generator.load_art_collection(self.path), [])
        self.assertTrue(
            art_generator.save_art_to_collection("proud", "\\o/", path=self.path)
        )
        self.assertEqual(len(art_generator.load_art_collection(self.path)), 1)

    def test_collection_is_capped_at_forty_entries(self):
        for index in range(45):
            art_generator.save_art_to_collection(
                "playful", f"art {index}", path=self.path
            )
        saved = art_generator.load_art_collection(self.path)
        self.assertEqual(len(saved), art_generator.MAX_SAVED_ARTS)
        self.assertEqual(saved[0]["art"], "art 5")
        self.assertEqual(saved[-1]["art"], "art 44")

    def test_examples_use_up_to_two_saved_arts_before_library(self):
        saved_one = "(saved one)"
        saved_two = "(saved two)"
        saved_three = "(saved three)"
        for art in (saved_one, saved_two, saved_three):
            art_generator.save_art_to_collection("playful", art, path=self.path)
        art_generator.save_art_to_collection("proud", "(proud saved)", path=self.path)
        examples = art_generator.examples_for_mood("playful", path=self.path)
        self.assertEqual(examples, [saved_three, saved_two])
        self.assertNotIn("(proud saved)", examples)

    def test_examples_fill_with_library_when_fewer_saved(self):
        saved = "(only saved)"
        art_generator.save_art_to_collection("playful", saved, path=self.path)
        examples = art_generator.examples_for_mood("playful", path=self.path)
        self.assertEqual(len(examples), 2)
        self.assertEqual(examples[0], saved)
        self.assertIn(examples[1], mood_art.MOOD_VARIANTS["playful"])
        self.assertEqual(
            examples,
            art_generator.examples_for_mood("playful", path=self.path),
        )


class SelfArtGenerationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_collection = art_generator.ART_COLLECTION_PATH
        art_generator.ART_COLLECTION_PATH = Path(self._tmp.name) / "ellie_art_collection.json"
        self.instance = object.__new__(assistant.EllieAssistant)
        self.instance.hud = Mock()
        self.instance.chat = Mock()
        self.instance.local_chat = Mock()
        self.instance.tts = None
        self.instance._art_visible = False
        self.instance._art_pinned = False
        self.instance._art_draw_lock = __import__("threading").Lock()
        self.instance._art_draw_seq = 0

    def tearDown(self):
        art_generator.ART_COLLECTION_PATH = self._old_collection
        self._tmp.cleanup()
        mood_art.set_current_art(
            "playful",
            mood_art.MOOD_ART["playful"],
            visible=False,
            generated=False,
            saveable=True,
        )

    def test_invalid_then_valid_retries_once_with_error_note(self):
        self.instance._ask_art_model = Mock(
            side_effect=["x" * 30, "```\n  /\\_/\\\n ( o.o )\n```"]
        )
        with patch.object(assistant.model_control, "get_mode", return_value="gemini"):
            art, source = self.instance._generate_self_art_sync("playful", "cat")
        self.assertEqual(source, "gemini_generated")
        self.assertEqual(art, "  /\\_/\\\n ( o.o )")
        self.assertEqual(self.instance._ask_art_model.call_count, 2)
        retry_prompt = self.instance._ask_art_model.call_args_list[1].args[1]
        self.assertIn("previous attempt was rejected", retry_prompt)

    def test_invalid_twice_falls_back_to_library(self):
        self.instance._ask_art_model = Mock(return_value="x" * 30)
        with patch.object(assistant.model_control, "get_mode", return_value="gemini"):
            art, source = self.instance._generate_self_art_sync("playful", "cat")
        self.assertIsNone(art)
        self.assertEqual(source, "library_fallback")
        self.assertEqual(self.instance._ask_art_model.call_count, 2)

    def test_gemini_error_uses_qwen_fallback(self):
        self.instance._ask_art_model = Mock(side_effect=[RuntimeError("gemini down"), "(o^.^o)"])
        with patch.object(assistant.model_control, "get_mode", return_value="gemini"):
            art, source = self.instance._generate_self_art_sync("playful", "cat")
        self.assertEqual(art, "(o^.^o)")
        self.assertEqual(source, "qwen_generated")
        self.assertEqual(self.instance._ask_art_model.call_args_list[1].args[0], "qwen")

    def test_timeout_falls_back_to_library(self):
        def slow_art(*args, **kwargs):
            time.sleep(0.4)
            return "(o^.^o)"

        self.instance.chat.generate_art = slow_art
        with patch.object(assistant, "_ART_TIMEOUT_SECONDS", 0.05), patch.object(
            assistant.model_control, "get_mode", return_value="gemini"
        ):
            art, source = self.instance._generate_self_art_sync("playful", "cat")
        self.assertIsNone(art)
        self.assertEqual(source, "library_fallback")

    def test_worker_fallback_shows_library_art_not_generated(self):
        self.instance._art_draw_seq = 1
        self.instance._art_visible = True
        self.instance._generate_self_art_sync = Mock(
            return_value=(None, "library_fallback")
        )
        self.instance._self_art_worker(1, "sleepy", "cat")
        self.instance.hud.show_content_text.assert_called_once()
        args, kwargs = self.instance.hud.show_content_text.call_args
        self.assertIn(args[0], mood_art.MOOD_VARIANTS["sleepy"])
        self.assertEqual(
            kwargs["frames"], mood_art.display_frames_for_mood("sleepy", args[0])
        )
        self.assertEqual(kwargs["interval_ms"], 900)
        self.assertFalse(mood_art.current_art_snapshot()["generated"])

    def test_big_generation_uses_big_limits_and_samples(self):
        self.instance._ask_art_model = Mock(
            side_effect=["x" * 41, art_generator.BIG_ART_SAMPLES[1]]
        )
        with patch.object(assistant.model_control, "get_mode", return_value="gemini"):
            art, source = self.instance._generate_self_art_sync(
                "playful", "dragon", big=True
            )
        self.assertEqual(source, "gemini_generated")
        self.assertEqual(art, art_generator.BIG_ART_SAMPLES[1])
        self.assertEqual(self.instance._ask_art_model.call_count, 2)
        first_prompt = self.instance._ask_art_model.call_args_list[0].args[1]
        self.assertIn("Maximum 40 characters wide", first_prompt)
        self.assertIn(art_generator.BIG_ART_SAMPLES[0], first_prompt)
        retry_prompt = self.instance._ask_art_model.call_args_list[1].args[1]
        self.assertIn("previous attempt was rejected", retry_prompt)

    def test_big_worker_fallback_shows_big_library_sample(self):
        self.instance._art_draw_seq = 1
        self.instance._art_visible = True
        self.instance._generate_self_art_sync = Mock(
            return_value=(None, "library_fallback")
        )
        self.instance._self_art_worker(1, "playful", "dragon", True)
        self.instance._generate_self_art_sync.assert_called_once_with(
            "playful", "dragon", big=True
        )
        self.instance.hud.show_content_text.assert_called_once_with(
            art_generator.BIG_ART_SAMPLES[0], big=True
        )
        self.assertFalse(mood_art.current_art_snapshot()["generated"])

    def test_big_worker_success_shows_art_with_big_flag(self):
        self.instance._art_draw_seq = 1
        self.instance._art_visible = True
        big_art = "  ░▒▓██████▓▒░\n  ░▒▓█ ⣿ ⣿ █▓▒░"
        self.instance._generate_self_art_sync = Mock(
            return_value=(big_art, "gemini_generated")
        )
        self.instance._self_art_worker(1, "playful", "dragon", True)
        self.instance.hud.show_content_text.assert_called_once_with(
            big_art, big=True
        )
        snapshot = mood_art.current_art_snapshot()
        self.assertTrue(snapshot["generated"])
        self.assertEqual(snapshot["art"], big_art)

    def test_praise_saves_generated_art_to_collection(self):
        generated = " /\\_/\\\n( o.o )"
        self.instance._art_visible = True
        self.instance._art_draw_seq = 1
        mood_art.set_current_art(
            "playful", generated, visible=True, generated=True, saveable=True
        )
        reply = self.instance._maybe_handle_art_praise("so cute")
        self.assertEqual(reply, assistant._ART_PRAISE_REPLY)
        saved = art_generator.load_art_collection()
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["mood"], "playful")
        self.assertEqual(saved[0]["art"], generated)


if __name__ == "__main__":
    unittest.main()
