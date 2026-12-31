import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import art_generator
import ascii_art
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

    def test_draw_me_something_uses_the_mood_scene_registry(self):
        instance = self.make_assistant()
        instance._recent_user_lines = Mock(return_value=[])
        with (
            patch.object(assistant.art_registry, "choose_scene", return_value="galaxy") as choose,
            patch.object(assistant.art_registry, "params_for", return_value={}),
            patch.object(assistant.art_registry, "line_for", return_value="Here's a galaxy."),
            self.assertLogs("assistant", level="INFO") as logs,
        ):
            reply = instance._maybe_handle_local_content_intent("draw me something")

        self.assertEqual(reply, "Here's a galaxy.")
        choose.assert_called_once()
        instance.hud.show_content_scene.assert_called_once_with("galaxy")
        self.assertTrue(any("SCENE_PICK" in line and "scene=galaxy" in line for line in logs.output))

    def test_mood_numbers_followup_uses_local_feeling_reply(self):
        instance = self.make_assistant()
        instance._mood_engine = Mock()
        instance._mood_engine.feeling_sentence.return_value = (
            "I'm feeling happy. Numbers: valence 0.50."
        )

        instance._maybe_handle_local_content_intent("how are you feeling")
        instance._mood_engine.feeling_sentence.reset_mock()
        reply = instance._maybe_handle_local_content_intent("in numbers")

        self.assertIn("Numbers:", reply)
        instance._mood_engine.feeling_sentence.assert_called_once_with(include_numbers=True)

    def test_mood_numbers_without_a_feeling_question_is_not_contextual(self):
        instance = self.make_assistant()
        instance._recent_user_lines = Mock(return_value=["tell me a joke"])
        self.assertIsNone(instance._maybe_handle_local_content_intent("in numbers"))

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

    def test_particle_face_trigger_shows_and_hides_with_dissolve_command(self):
        instance = self.make_assistant()
        reply = instance._maybe_handle_local_content_intent("show your face")
        self.assertIsNotNone(reply)
        instance.hud.show_content_face.assert_called_once()
        self.assertTrue(instance._art_visible)
        self.assertTrue(instance._art_face_visible)
        reply = instance._maybe_handle_local_content_intent("hide your face")
        self.assertIsNotNone(reply)
        instance.hud.hide_content_face.assert_called_once()
        instance.hud.clear_content.assert_not_called()
        self.assertFalse(instance._art_visible)
        self.assertFalse(instance._art_face_visible)

    def test_pinned_particle_face_is_not_replaced_or_hidden(self):
        instance = self.make_assistant()
        instance._art_pinned = True
        message, ok = instance._local_show_face()
        self.assertTrue(ok)
        self.assertIn("pinned", message.lower())
        instance.hud.show_content_face.assert_not_called()
        instance._art_face_visible = True
        message, ok = instance._local_close_content()
        self.assertTrue(ok)
        instance.hud.clear_content.assert_called_once()
        instance.hud.hide_content_face.assert_not_called()


class ProceduralBouquetCommandTests(ArtTestCase):
    def make_assistant(self):
        instance = object.__new__(assistant.EllieAssistant)
        instance.hud = Mock()
        instance._art_visible = False
        instance._art_pinned = False
        instance._art_face_visible = False
        instance._art_draw_lock = __import__("threading").Lock()
        instance._art_draw_seq = 0
        instance.chat = Mock()
        return instance

    def test_bouquet_commands_open_procedural_scene_without_gemini(self):
        for text in ("make a bouquet", "draw a bouquet", "show bouquet"):
            with self.subTest(text=text):
                instance = self.make_assistant()
                reply = instance._maybe_handle_local_content_intent(text)
                self.assertIsNotNone(reply)
                self.assertIn("bouquet", reply.lower())
                instance.hud.show_content_scene.assert_called_once_with("bouquet")
                instance.hud.show_content_text.assert_not_called()
                instance.hud.show_content_ascii_frames.assert_not_called()
                instance.chat.generate_art.assert_not_called()
                self.assertTrue(instance._art_visible)
                self.assertFalse(instance._art_face_visible)

    def test_repeating_bouquet_command_restarts_scene(self):
        instance = self.make_assistant()
        instance._maybe_handle_local_content_intent("make a bouquet")
        instance._maybe_handle_local_content_intent("draw a bouquet")
        self.assertEqual(instance.hud.show_content_scene.call_count, 2)
        instance._maybe_handle_local_content_intent("close content window")
        instance.hud.clear_content.assert_called_once()

    def test_pinned_content_is_not_replaced_by_bouquet(self):
        instance = self.make_assistant()
        instance._art_pinned = True
        reply = instance._maybe_handle_local_content_intent("show bouquet")
        self.assertIn("pinned", reply.lower())
        instance.hud.show_content_scene.assert_not_called()

    def test_hud_queues_procedural_scene_event(self):
        import queue
        import hud
        instance = object.__new__(hud.HUD)
        instance._queue = queue.Queue()
        instance.show_content_scene("bouquet")
        self.assertEqual(instance._queue.get_nowait(), ("content_scene", "bouquet", ""))


class AsciiArtPipelineTests(ArtTestCase):
    def setUp(self):
        super().setUp()
        self._old_cache_dir = ascii_art.ASCII_CACHE_DIR
        ascii_art.ASCII_CACHE_DIR = Path(self._tmp.name) / "ascii_cache"

    def tearDown(self):
        ascii_art.ASCII_CACHE_DIR = self._old_cache_dir
        super().tearDown()

    def make_assistant(self):
        instance = object.__new__(assistant.EllieAssistant)
        instance.hud = Mock()
        instance._art_visible = False
        instance._art_pinned = False
        instance._art_face_visible = False
        instance._art_draw_lock = __import__("threading").Lock()
        instance._art_draw_seq = 0
        instance.chat = Mock()
        instance.chat.is_configured = True
        return instance

    @staticmethod
    def dense_frame():
        row = " .:-=+*#%@" * 4
        return "\n".join([row] * 20)

    def payload(self, **overrides):
        data = {
            "title": "cat",
            "frames": [self.dense_frame()],
            "fps": 2,
        }
        data.update(overrides)
        return __import__("json").dumps(data)

    def test_detects_draw_make_show_ascii_art_subject(self):
        for text, subject in (
            ("draw ascii art of a cat", "a cat"),
            ("make ascii art of a rocket", "a rocket"),
            ("show ascii art of a tree", "a tree"),
            ("show me ascii art of a dog", "a dog"),
        ):
            with self.subTest(text=text):
                self.assertEqual(
                    assistant.EllieAssistant._extract_ascii_subject(text), subject
                )
        self.assertIsNone(assistant.EllieAssistant._extract_ascii_subject("draw a cat"))
        self.assertEqual(
            ascii_art.ASCII_SYSTEM_INSTRUCTION,
            "Reply ONLY with JSON, no markdown, no code. Format:\n"
            '{"title":"...","frames":["line1\\nline2\\n..."],"fps":2}\n'
            "Rules: max 48 chars wide, max 28 lines per frame, max 8 frames,\n"
            "only printable ASCII characters, no tabs.\n"
            "For static art use exactly ONE frame: frames is an array with ONE string "
            "containing all lines separated by \\n escapes, never one string per line.\n"
            "Draw FILLED, shaded, recognizable ASCII art only using the density characters "
            "\" .:-=+*#%@\" from light to dark. NO outline-only line art, NO stick limbs, "
            "and NO simple circle, blob, or egg shape.\n"
            "Use 36-48 characters per line and 20-28 lines (minimum 18 lines).\n"
            "Show the subject's defining features: a dragon must have a side profile, "
            "wings, a long tail, horns, and claws; a cat must have ears, whiskers, a "
            "tail, and a sitting body.\n"
            "Subject must be recognizable; 1 frame if static, multiple frames only if "
            "animation adds meaning.",
        )
        self.assertIn("FILLED", ascii_art.ASCII_SYSTEM_INSTRUCTION)
        self.assertIn("dragon", ascii_art.ASCII_SYSTEM_INSTRUCTION.lower())
        self.assertIn("whiskers", ascii_art.ASCII_SYSTEM_INSTRUCTION.lower())

    def test_validation_enforces_limits_ascii_and_rejects_code(self):
        valid, art, _ = ascii_art.parse_ascii_art(self.payload(), subject="cat")
        self.assertTrue(valid)
        self.assertEqual(art.title, "cat")
        self.assertEqual(art.fps, 2.0)
        dense = self.dense_frame()
        too_few_lines = "\n".join(dense.split("\n")[:17])
        too_narrow = "\n".join([(" .:-=+*#%@" * 3 + ".....")] * 20)
        sparse = "\n".join([(" .:-=+*#%@" * 4)] + ["  #"] * 19)
        outline_heavy = "\n".join(["/\\|-_" * 8] * 20)
        invalid_cases = [
            "not json",
            "```json\n" + self.payload() + "\n```",
            self.payload(frames=["x" * 49]),
            self.payload(frames=["\n".join(["x"] * 29)]),
            self.payload(frames=[too_few_lines]),
            self.payload(frames=[too_narrow]),
            self.payload(frames=[sparse]),
            self.payload(frames=[outline_heavy]),
            self.payload(frames=["x"] * 9),
            self.payload(frames=["caf\u00e9"]),
            self.payload(frames=["a\tb"]),
            self.payload(frames=["import os"]),
            self.payload(frames=["def hack(): pass"]),
            self.payload(frames=["powershell -c whoami"]),
            self.payload(frames=["open('x.py','w')"]),
            self.payload(fps=0),
            self.payload(frames=[]),
        ]
        for raw in invalid_cases:
            with self.subTest(raw=raw[:60]):
                ok, art, reason = ascii_art.parse_ascii_art(raw)
                self.assertFalse(ok, reason)
                self.assertIsNone(art)

    def test_start_ascii_shows_placeholder_and_spawns_worker(self):
        instance = self.make_assistant()
        with patch.object(assistant.threading, "Thread") as thread_cls:
            reply = instance._maybe_handle_local_content_intent(
                "draw ascii art of a cat"
            )
        self.assertEqual(reply, assistant._ASCII_HOLD_REPLY)
        self.assertTrue(instance._art_visible)
        instance.hud.show_content_text.assert_called_once_with(
            mood_art.DRAWING_PLACEHOLDER
        )
        thread_cls.return_value.start.assert_called_once()

    def test_cache_hit_skips_gemini_and_second_request_uses_cache(self):
        instance = self.make_assistant()
        with patch.object(assistant.threading, "Thread") as thread_cls:
            first = instance._maybe_handle_local_content_intent(
                "draw ascii art of a cat"
            )
            self.assertEqual(first, assistant._ASCII_HOLD_REPLY)
            seq, subject, mood = thread_cls.call_args.kwargs["args"]
        instance.chat.generate_art.return_value = self.payload()
        instance._ascii_worker(seq, subject, mood)
        instance.chat.generate_art.assert_called_once()
        self.assertEqual(
            instance.chat.generate_art.call_args.kwargs["system_instruction"],
            ascii_art.ASCII_SYSTEM_INSTRUCTION,
        )
        cache_file = ascii_art.cache_path("a cat")
        self.assertTrue(cache_file.is_file())
        instance.hud.show_content_ascii_frames.assert_called_once_with(
            "cat", [self.dense_frame()], 2.0
        )

        # Second request must hit cache without touching Gemini.
        second = self.make_assistant()
        with patch.object(assistant.threading, "Thread") as thread_cls:
            reply = second._maybe_handle_local_content_intent(
                "show ascii art of a cat"
            )
        self.assertIn("saved", reply.lower())
        thread_cls.assert_not_called()
        second.chat.generate_art.assert_not_called()
        second.hud.show_content_ascii_frames.assert_called_once_with(
            "cat", [self.dense_frame()], 2.0
        )

    def test_retry_once_with_error_feedback_then_succeeds(self):
        instance = self.make_assistant()
        instance.chat.generate_art.side_effect = ["not json", self.payload()]
        art, source = instance._generate_ascii_sync("a cat")
        self.assertEqual(source, "gemini_generated")
        self.assertEqual(instance.chat.generate_art.call_count, 2)
        second_prompt = instance.chat.generate_art.call_args_list[1].args[0]
        self.assertIn("rejected", second_prompt.lower())
        self.assertIn("invalid JSON", second_prompt)

    def test_quality_rejections_retry_with_exact_feedback(self):
        instance = self.make_assistant()
        outline = "\n".join(["/\\|-_" * 8] * 20)
        sparse = "\n".join([(" .:-=+*#%@" * 4)] + ["  #"] * 19)
        instance.chat.generate_art.side_effect = [
            self.payload(frames=[outline]),
            self.payload(frames=[sparse]),
        ]
        with self.assertRaises(ascii_art.AsciiArtError) as ctx:
            instance._generate_ascii_sync("a dragon")
        self.assertEqual(instance.chat.generate_art.call_count, 2)
        self.assertIn("too sparse", str(ctx.exception))
        self.assertIn("15%", str(ctx.exception))
        second_prompt = instance.chat.generate_art.call_args_list[1].args[0]
        self.assertIn("outline-only", second_prompt)
        self.assertIn("60%", second_prompt)

        instance2 = self.make_assistant()
        instance2.chat.generate_art.return_value = self.payload()
        _, source = instance2._generate_ascii_sync("a dragon")
        self.assertEqual(source, "gemini_generated")

    def test_two_invalid_attempts_fail_gracefully_with_spoken_notice(self):
        instance = self.make_assistant()
        instance._art_visible = True
        instance._art_draw_seq = 1
        instance.chat.generate_art.return_value = self.payload(frames=["import os"])
        with self.assertRaises(ascii_art.AsciiArtError):
            instance._generate_ascii_sync("a cat")
        self.assertEqual(instance.chat.generate_art.call_count, 2)
        self.assertFalse(ascii_art.cache_path("a cat").exists())

        instance.chat.generate_art.side_effect = None
        instance.chat.generate_art.return_value = self.payload(frames=["import os"])
        with patch.object(instance, "_speak_async_notice") as notice:
            instance._ascii_worker(1, "a cat", "playful")
        notice.assert_called_once()
        self.assertIn("clean ASCII", notice.call_args.args[0])

    def test_missing_key_logs_and_tells_user_without_thread(self):
        instance = self.make_assistant()
        instance.chat.is_configured = False
        with patch.object(assistant.threading, "Thread") as thread_cls, self.assertLogs(
            assistant.log, level="WARNING"
        ) as logs:
            reply = instance._maybe_handle_local_content_intent(
                "draw ascii art of a cat"
            )
        self.assertIn("GEMINI_API_KEY", reply)
        thread_cls.assert_not_called()
        self.assertTrue(any("missing Gemini API key" in line for line in logs.output))

    def test_pinned_content_is_never_replaced_by_ascii(self):
        instance = self.make_assistant()
        instance._art_pinned = True
        reply = instance._maybe_handle_local_content_intent("draw ascii art of a cat")
        self.assertIn("pinned", reply.lower())
        instance.hud.show_content_text.assert_not_called()
        instance.hud.show_content_ascii_frames.assert_not_called()

    def test_mood_cue_can_initiate_ascii_art(self):
        instance = self.make_assistant()
        with patch.object(
            assistant.EllieAssistant, "_start_ascii_art", return_value="hold"
        ) as start:
            instance._show_mood_art("surprise me with some ascii", "Here you go!")
        start.assert_called_once()
        self.assertIn("star", start.call_args.args[1])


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
