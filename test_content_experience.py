import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import art_generator
import assistant
import mood_art


class ArtTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_collection = art_generator.ART_COLLECTION_PATH
        art_generator.ART_COLLECTION_PATH = Path(self._tmp.name) / "ellie_art_collection.json"
        super().setUp()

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
        super().tearDown()


class MoodContextAndPraiseTests(ArtTestCase):

    def test_context_line_carries_current_mood_art_and_capability(self):
        mood_art.set_current_art("proud", mood_art.MOOD_ART["proud"], visible=True)
        line = mood_art.current_art_context_line()
        self.assertIn("Current mood: proud", line)
        self.assertIn(mood_art.MOOD_ART["proud"], line)
        self.assertIn("never say you have no hands", line.lower())

    def test_praise_detector_matches_nice_cute_good(self):
        for text in (
            "nice",
            "so cute",
            "good",
            "that's cute",
            "good job",
            "wow",
            "beautiful",
            "achha",
            "badhiya",
            "sundar",
            "Ah, Cute Artily!",
            "accha",
            "badiya",
            "sundara",
        ):
            with self.subTest(text=text):
                self.assertTrue(mood_art.is_praise_for_art(text))

    def test_praise_detector_ignores_greetings_and_negatives(self):
        for text in (
            "good morning",
            "good night",
            "not nice",
            "I'm good",
            "I fixed the bug",
            "pretty tired",
        ):
            with self.subTest(text=text):
                self.assertFalse(mood_art.is_praise_for_art(text))

    def test_show_mood_art_updates_context_window(self):
        instance = object.__new__(assistant.EllieAssistant)
        instance.hud = Mock()
        instance._show_mood_art("I fixed the bug", "I'm proud of you.")
        args, kwargs = instance.hud.show_content_text.call_args
        art = args[0]
        self.assertIn(art, mood_art.MOOD_VARIANTS["proud"])
        self.assertEqual(
            kwargs["frames"], mood_art.display_frames_for_mood("proud", art)
        )
        self.assertEqual(kwargs["interval_ms"], 900)
        self.assertIn("Current mood: proud", mood_art.current_art_context_line())

    def test_praise_closes_art_locally_with_proud_line(self):
        instance = object.__new__(assistant.EllieAssistant)
        instance.hud = Mock()
        instance._art_visible = True
        mood_art.set_current_art("playful", mood_art.MOOD_ART["playful"], visible=True)
        reply = instance._maybe_handle_art_praise("so cute")
        self.assertEqual(reply, assistant._ART_PRAISE_REPLY)
        instance.hud.dismiss_content.assert_called_once()
        self.assertFalse(instance._art_visible)

    def test_praise_without_art_is_untouched(self):
        instance = object.__new__(assistant.EllieAssistant)
        instance.hud = Mock()
        instance._art_visible = False
        self.assertIsNone(instance._maybe_handle_art_praise("nice"))
        instance.hud.dismiss_content.assert_not_called()

    def test_pinned_art_ignores_praise_replacement_and_draw(self):
        instance = object.__new__(assistant.EllieAssistant)
        instance.hud = Mock()
        instance._art_visible = True
        instance._art_pinned = True
        mood_art.set_current_art("proud", mood_art.MOOD_ART["proud"], visible=True)
        self.addCleanup(
            mood_art.set_current_art,
            "playful",
            mood_art.MOOD_ART["playful"],
            visible=False,
        )
        self.assertIsNone(instance._maybe_handle_art_praise("so cute"))
        instance.hud.dismiss_content.assert_not_called()
        instance._show_mood_art("I feel exhausted", "Rest.")
        instance.hud.show_content_text.assert_not_called()
        self.assertIn("Current mood: proud", mood_art.current_art_context_line())
        message, ok = instance._local_draw_art("draw something")
        self.assertTrue(ok)
        self.assertIn("pinned", message.lower())
        instance.hud.show_content_text.assert_not_called()

    def test_content_state_events_sync_pin_and_manual_close(self):
        instance = object.__new__(assistant.EllieAssistant)
        instance.hud = Mock()
        instance._art_visible = True
        instance._art_pinned = False
        mood_art.set_current_art("playful", mood_art.MOOD_ART["playful"], visible=True)
        self.addCleanup(
            mood_art.set_current_art,
            "playful",
            mood_art.MOOD_ART["playful"],
            visible=False,
        )
        instance.handle_content_state_event("content_pin", True)
        self.assertTrue(instance._art_pinned)
        instance.handle_content_state_event("content_closed", "")
        self.assertFalse(instance._art_pinned)
        self.assertFalse(instance._art_visible)
        self.assertIn("Current content window: hidden", mood_art.current_art_context_line())
        instance.handle_content_state_event("content_shown", "")
        self.assertTrue(instance._art_visible)
        self.assertIn("Current content window: visible", mood_art.current_art_context_line())

    def test_expanded_praise_dismisses_unpinned_art(self):
        for phrase in ("wow", "beautiful", "achha", "badhiya", "sundar"):
            with self.subTest(phrase=phrase):
                instance = object.__new__(assistant.EllieAssistant)
                instance.hud = Mock()
                instance._art_visible = True
                instance._art_pinned = False
                mood_art.set_current_art("playful", mood_art.MOOD_ART["playful"], visible=True)
                reply = instance._maybe_handle_art_praise(phrase)
                self.assertEqual(reply, assistant._ART_PRAISE_REPLY)
                instance.hud.dismiss_content.assert_called_once()
                self.assertFalse(instance._art_visible)
        self.addCleanup(
            mood_art.set_current_art,
            "playful",
            mood_art.MOOD_ART["playful"],
            visible=False,
        )


class LocalContentCommandTests(ArtTestCase):
    def make_assistant(self):
        instance = object.__new__(assistant.EllieAssistant)
        instance.hud = Mock()
        instance._art_visible = False
        instance._art_pinned = False
        instance._art_draw_lock = __import__("threading").Lock()
        instance._art_draw_seq = 0
        return instance

    def test_draw_intent_shows_placeholder_and_generates_async(self):
        instance = self.make_assistant()
        with patch.object(assistant.threading, "Thread") as thread_cls:
            reply = instance._maybe_handle_local_content_intent("draw something cute")
        self.assertEqual(reply, assistant._ART_DRAW_REPLY)
        self.assertTrue(instance._art_visible)
        instance.hud.show_content_text.assert_called_once_with(
            mood_art.DRAWING_PLACEHOLDER
        )
        thread_cls.return_value.start.assert_called_once()
        seq, mood, topic, big = thread_cls.call_args.kwargs["args"]
        self.assertFalse(big)
        snapshot = mood_art.current_art_snapshot()
        self.assertFalse(snapshot["saveable"])
        self.assertIsNone(instance._maybe_handle_local_content_intent("tell me a joke"))

    def test_worker_shows_generated_art_static_and_pin_saves_collection(self):
        instance = self.make_assistant()
        with patch.object(assistant.threading, "Thread") as thread_cls:
            instance._maybe_handle_local_content_intent("draw a cat")
        seq, mood, topic, big = thread_cls.call_args.kwargs["args"]
        self.assertEqual((mood, topic, big), ("playful", "cat", True))
        generated = " /\\_/\\\n( o.o )\n > ^ <"
        instance._generate_self_art_sync = Mock(
            return_value=(generated, "gemini_generated")
        )
        instance._self_art_worker(seq, mood, topic, big)
        instance._generate_self_art_sync.assert_called_once_with(
            "playful", "cat", big=True
        )
        instance.hud.show_content_text.assert_called_with(generated, big=True)
        snapshot = mood_art.current_art_snapshot()
        self.assertTrue(snapshot["generated"])
        self.assertTrue(snapshot["saveable"])
        instance.handle_content_state_event("content_pin", True)
        saved = art_generator.load_art_collection()
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["mood"], "playful")
        self.assertEqual(saved[0]["art"], generated)
        self.assertTrue(saved[0]["date"])

    def test_close_content_window_is_local_for_expected_phrases(self):
        for phrase in (
            "close your content window",
            "hide your art",
            "close the content window",
            "get rid of your drawing",
        ):
            with self.subTest(phrase=phrase):
                instance = self.make_assistant()
                instance._art_visible = True
                reply = instance._maybe_handle_local_content_intent(phrase)
                self.assertIsNotNone(reply)
                instance.hud.clear_content.assert_called_once()
                self.assertFalse(instance._art_visible)

    def test_assistant_local_draw_uses_mood_art_and_local_close_clears(self):
        instance = self.make_assistant()
        message, ok = instance._local_draw_art("I feel exhausted")
        self.assertTrue(ok)
        self.assertTrue(message)
        instance.hud.show_content_text.assert_called_once()
        args, kwargs = instance.hud.show_content_text.call_args
        self.assertIn(args[0], mood_art.MOOD_VARIANTS["sleepy"])
        self.assertEqual(
            kwargs["frames"], mood_art.display_frames_for_mood("sleepy", args[0])
        )
        self.assertEqual(kwargs["interval_ms"], 900)
        self.assertTrue(instance._art_visible)
        message, ok = instance._local_close_content()
        self.assertTrue(ok)
        instance.hud.clear_content.assert_called_once()
        self.assertFalse(instance._art_visible)


class ChatContextInjectionTests(ArtTestCase):
    def test_gemini_and_local_chat_prompts_include_art_context(self):
        from gemini_client import GeminiChat
        from local_chat import OllamaChat

        mood_art.set_current_art("caring", mood_art.MOOD_ART["caring"], visible=True)
        self.addCleanup(
            mood_art.set_current_art,
            "playful",
            mood_art.MOOD_ART["playful"],
            visible=False,
        )
        gemini = GeminiChat(api_key="test-key")
        self.assertIn("Current mood: caring", gemini._system_instruction())
        local = OllamaChat()
        self.assertIn("Current mood: caring", local._system_prompt())


if __name__ == "__main__":
    unittest.main()
