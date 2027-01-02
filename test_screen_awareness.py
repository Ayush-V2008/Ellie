import io
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

import assistant
import model_control
import screen_awareness
from gemini_client import GeminiRequestError
from screen_awareness import (
    DIFF_THRESHOLD,
    ForegroundWindow,
    ScreenAwarenessWatcher,
    compute_frame_diff,
    detect_fullscreen,
    parse_awareness_command,
    to_thumbnail,
)


class ScreenAwarenessTestBase(unittest.TestCase):
    def setUp(self):
        self.previous_path = model_control.CONFIG_PATH
        self.temp_dir = tempfile.TemporaryDirectory()
        model_control.CONFIG_PATH = Path(self.temp_dir.name) / "config.json"

    def tearDown(self):
        model_control.CONFIG_PATH = self.previous_path
        self.temp_dir.cleanup()


class ScreenAwarenessSettingsTests(ScreenAwarenessTestBase):
    def test_awareness_defaults_on_and_persists_toggle(self):
        self.assertTrue(model_control.get_screen_awareness_enabled())
        self.assertFalse(model_control.set_screen_awareness_enabled(False))
        self.assertFalse(model_control.get_screen_awareness_enabled())
        self.assertIs(
            json.loads(model_control.CONFIG_PATH.read_text(encoding="utf-8"))[
                "screen_awareness_enabled"
            ],
            False,
        )
        self.assertTrue(model_control.set_screen_awareness_enabled(True))
        self.assertTrue(model_control.get_screen_awareness_enabled())

    def test_blocklist_is_configurable_and_normalized(self):
        model_control.CONFIG_PATH.write_text(
            json.dumps({"screen_awareness_blocklist": ["BankApp.EXE", " vault.exe "]}),
            encoding="utf-8",
        )
        self.assertEqual(
            model_control.get_screen_awareness_blocklist(),
            frozenset({"bankapp.exe", "vault.exe"}),
        )

    def test_voice_commands_only_match_explicit_toggle_phrases(self):
        self.assertIs(parse_awareness_command("Hey Ellie, start watching"), True)
        self.assertIs(parse_awareness_command("stop watching please"), False)
        self.assertIs(parse_awareness_command("watch again"), True)
        self.assertIsNone(parse_awareness_command("watch this video"))
        self.assertTrue(assistant.is_screen_vision_query("What am I doing?"))


def _base_frame():
    return Image.new("RGB", (160, 90), color="black")


def _frame_with_rect(box, color="white"):
    image = _base_frame()
    ImageDraw.Draw(image).rectangle(box, fill=color)
    return image


class ScreenAwarenessCaptureTests(ScreenAwarenessTestBase):
    def make_watcher(
        self,
        *,
        frames=None,
        window=None,
        observe=None,
        is_busy=None,
        on_observation=None,
        capture_thumb=None,
        poll=None,
    ):
        model_control.set_screen_awareness_enabled(True)
        frames = frames if frames is not None else [_base_frame()]
        window = window or ForegroundWindow("code.exe", "Project")
        return ScreenAwarenessWatcher(
            capture=Mock(return_value=b"jpeg bytes"),
            observe=observe or Mock(return_value="A suspicious number of tabs."),
            on_observation=on_observation or Mock(),
            on_idle_nag=Mock(),
            on_error=Mock(),
            poll=poll or (lambda: window),
            is_busy=is_busy,
            capture_thumb=capture_thumb or (lambda: frames[0]),
        )

    def test_disabled_awareness_never_captures_or_reads_foreground(self):
        model_control.set_screen_awareness_enabled(False)
        poll = Mock()
        capture = Mock(return_value=b"image")
        watcher = ScreenAwarenessWatcher(
            capture=capture,
            observe=Mock(),
            on_observation=Mock(),
            on_idle_nag=Mock(),
            on_error=Mock(),
            poll=poll,
        )

        window, image, message = watcher.capture_for_user()

        self.assertIsNone(window)
        self.assertIsNone(image)
        self.assertIn("off", message.lower())
        capture.assert_not_called()
        poll.assert_not_called()

    def test_unprompted_awareness_blocks_fullscreen_and_configured_processes(self):
        model_control.set_screen_awareness_enabled(True)
        model_control.CONFIG_PATH.write_text(
            json.dumps(
                {
                    "screen_awareness_enabled": True,
                    "screen_awareness_blocklist": ["bankapp.exe"],
                }
            ),
            encoding="utf-8",
        )
        capture = Mock(return_value=b"image")
        current = [ForegroundWindow("game.exe", "Game", fullscreen=True)]
        watcher = ScreenAwarenessWatcher(
            capture=capture,
            observe=Mock(),
            on_observation=Mock(),
            on_idle_nag=Mock(),
            on_error=Mock(),
            poll=lambda: current[0],
        )

        self.assertIsNone(watcher._allowed_window(for_user=False)[0])
        current[0] = ForegroundWindow("bankapp.exe", "Bank")
        self.assertIsNone(watcher._allowed_window(for_user=False)[0])
        capture.assert_not_called()

    def test_direct_capture_overrides_fullscreen_blocklist_and_cooldown(self):
        model_control.set_screen_awareness_enabled(True)
        model_control.CONFIG_PATH.write_text(
            json.dumps(
                {
                    "screen_awareness_enabled": True,
                    "screen_awareness_blocklist": ["bankapp.exe"],
                }
            ),
            encoding="utf-8",
        )
        capture = Mock(return_value=b"image")
        current = [ForegroundWindow("game.exe", "Game", fullscreen=True)]
        watcher = ScreenAwarenessWatcher(
            capture=capture,
            observe=Mock(),
            on_observation=Mock(),
            on_idle_nag=Mock(),
            on_error=Mock(),
            poll=lambda: current[0],
        )

        window, image, message = watcher.capture_for_user()
        self.assertEqual(window.process_name, "game.exe")
        self.assertEqual(image, b"image")
        self.assertIsNone(message)

        current[0] = ForegroundWindow("bankapp.exe", "Bank")
        window, image, message = watcher.capture_for_user()
        self.assertEqual(window.process_name, "bankapp.exe")
        self.assertEqual(image, b"image")
        self.assertIsNone(message)

        watcher.report_error(RuntimeError("temporary API failure"))
        current[0] = ForegroundWindow("brave.exe", "Brave")
        window, image, message = watcher.capture_for_user()
        self.assertEqual(window.process_name, "brave.exe")
        self.assertEqual(image, b"image")
        self.assertIsNone(message)
        self.assertEqual(capture.call_count, 3)

    def test_fullscreen_detection_with_fake_rects(self):
        monitor = (0, 0, 1920, 1080)
        work = (0, 0, 1920, 1040)

        maximized = detect_fullscreen(
            (-8, -8, 1928, 1048),
            monitor,
            work,
            visible_rect=(0, 0, 1920, 1040),
            is_maximized=True,
        )
        self.assertFalse(maximized.fullscreen)
        self.assertFalse(maximized.taskbar_covered)

        true_fullscreen = detect_fullscreen(
            (0, 0, 1920, 1080),
            monitor,
            work,
            visible_rect=(0, 0, 1920, 1080),
        )
        self.assertTrue(true_fullscreen.fullscreen)
        self.assertTrue(true_fullscreen.taskbar_covered)

        exclusive = detect_fullscreen(
            (0, 0, 1920, 1040),
            monitor,
            work,
            visible_rect=(0, 0, 1920, 1040),
            exclusive_fullscreen=True,
        )
        self.assertTrue(exclusive.fullscreen)

        borderless_auto_hide = detect_fullscreen(
            (0, 0, 1920, 1080),
            monitor,
            monitor,
            visible_rect=(0, 0, 1920, 1080),
        )
        self.assertTrue(borderless_auto_hide.fullscreen)

    def test_own_windows_are_ignored_and_previous_non_own_window_is_used(self):
        model_control.set_screen_awareness_enabled(True)
        capture = Mock(return_value=b"image")
        current = [
            ForegroundWindow("brave.exe", "Brave"),
            ForegroundWindow("ellie.exe", "Ellie control panel", is_own=True),
        ]
        watcher = ScreenAwarenessWatcher(
            capture=capture,
            observe=Mock(),
            on_observation=Mock(),
            on_idle_nag=Mock(),
            on_error=Mock(),
            poll=lambda: current[0],
        )

        window, image, message = watcher.capture_for_user()
        self.assertEqual(window.process_name, "brave.exe")
        self.assertEqual(image, b"image")
        self.assertIsNone(message)

        current[0] = current[1]
        window, image, message = watcher.capture_for_user()
        self.assertEqual(window.process_name, "brave.exe")
        self.assertEqual(window.title, "Brave")
        self.assertEqual(image, b"image")
        self.assertIsNone(message)

    def test_own_window_without_previous_non_own_falls_back_to_full_screen(self):
        model_control.set_screen_awareness_enabled(True)
        capture = Mock(return_value=b"image")
        watcher = ScreenAwarenessWatcher(
            capture=capture,
            observe=Mock(),
            on_observation=Mock(),
            on_idle_nag=Mock(),
            on_error=Mock(),
            poll=lambda: ForegroundWindow("ellie.exe", "Ellie orb", is_own=True),
        )
        window, image, message = watcher.capture_for_user()
        self.assertEqual(window.title, "Full screen")
        self.assertEqual(image, b"image")
        self.assertIsNone(message)
        capture.assert_called_once_with()

    def test_gate_decision_logs_debug_context(self):
        model_control.set_screen_awareness_enabled(True)
        watcher = ScreenAwarenessWatcher(
            capture=Mock(return_value=b"image"),
            observe=Mock(),
            on_observation=Mock(),
            on_idle_nag=Mock(),
            on_error=Mock(),
            poll=lambda: ForegroundWindow(
                "game.exe",
                "Game",
                fullscreen=True,
                window_rect=(0, 0, 1920, 1080),
                monitor_rect=(0, 0, 1920, 1080),
                taskbar_covered=True,
                fullscreen_reason="window covers the full monitor including the taskbar area",
            ),
        )
        with self.assertLogs("screen_awareness", level="INFO") as captured:
            watcher._allowed_window(for_user=False)
        line = next(
            message for message in captured.output if "SCREEN_GATE" in message
        )
        self.assertIn("decision=deny", line)
        self.assertIn("process=game.exe", line)
        self.assertIn("title='Game'", line)
        self.assertIn("rect=(0, 0, 1920, 1080)", line)
        self.assertIn("monitor_rect=(0, 0, 1920, 1080)", line)
        self.assertIn("taskbar_covered=yes", line)

    def test_manual_capture_is_in_memory_and_respects_enabled_gate(self):
        model_control.set_screen_awareness_enabled(True)
        current = [ForegroundWindow("code.exe", "Project - Editor")]
        capture = Mock(return_value=b"jpeg bytes")
        watcher = ScreenAwarenessWatcher(
            capture=capture,
            observe=Mock(),
            on_observation=Mock(),
            on_idle_nag=Mock(),
            on_error=Mock(),
            poll=lambda: current[0],
        )

        window, image, message = watcher.capture_for_user()

        self.assertEqual(window.title, "Project - Editor")
        self.assertEqual(image, b"jpeg bytes")
        self.assertIsNone(message)
        capture.assert_called_once_with()

    def test_capture_screen_jpeg_resizes_and_returns_jpeg_bytes(self):
        image = Image.new("RGB", (2000, 1000), color="green")
        with (
            patch("PIL.ImageGrab.grab", return_value=image),
            patch("tempfile.mkstemp") as make_temp_file,
        ):
            image_bytes = assistant.capture_screen_jpeg(max_width=1280, quality=70)
        make_temp_file.assert_not_called()
        with Image.open(io.BytesIO(image_bytes)) as captured:
            self.assertEqual(captured.format, "JPEG")
            self.assertEqual(captured.size, (1280, 640))

    def test_skip_observation_does_not_queue_a_comment(self):
        model_control.set_screen_awareness_enabled(True)
        capture = Mock(return_value=b"jpeg bytes")
        observe = Mock(return_value="SKIP")
        on_observation = Mock()
        watcher = ScreenAwarenessWatcher(
            capture=capture,
            observe=observe,
            on_observation=on_observation,
            on_idle_nag=Mock(),
            on_error=Mock(),
            poll=Mock(return_value=ForegroundWindow("code.exe", "Project")),
        )
        now = time.monotonic()

        watcher._handle_change(ForegroundWindow("code.exe", "Project"), now)

        observe.assert_called_once_with(b"jpeg bytes", "Project")
        on_observation.assert_not_called()

    def test_api_error_is_shown_but_direct_capture_still_runs(self):
        model_control.set_screen_awareness_enabled(True)
        capture = Mock(return_value=b"jpeg bytes")
        on_error = Mock()
        watcher = ScreenAwarenessWatcher(
            capture=capture,
            observe=Mock(),
            on_observation=Mock(),
            on_idle_nag=Mock(),
            on_error=on_error,
            poll=lambda: ForegroundWindow("code.exe", "Project"),
        )
        error = GeminiRequestError("Gemini API error: quota exhausted")

        watcher.report_error(error)
        window, image, message = watcher.capture_for_user()

        self.assertEqual(window.process_name, "code.exe")
        self.assertEqual(image, b"jpeg bytes")
        self.assertIsNone(message)
        on_error.assert_called_once_with(str(error))
        capture.assert_called_once_with()

    def test_diff_threshold_and_bottom_center_mask(self):
        base = _base_frame()
        small = _frame_with_rect((0, 0, 8, 8))
        big = _frame_with_rect((0, 0, 80, 45))
        masked = _frame_with_rect((45, 55, 115, 90))

        self.assertLess(compute_frame_diff(base, small), DIFF_THRESHOLD)
        self.assertGreater(compute_frame_diff(base, big), DIFF_THRESHOLD)
        self.assertEqual(compute_frame_diff(base, masked), 0.0)
        self.assertEqual(to_thumbnail(base).size, (160, 90))

    def test_debounce_waits_for_three_stable_seconds_after_diff(self):
        frames = [_base_frame()]
        observe = Mock(return_value="Looks like a new page.")
        on_observation = Mock()
        watcher = self.make_watcher(
            frames=frames,
            observe=observe,
            on_observation=on_observation,
            capture_thumb=lambda: frames[0],
        )
        window = ForegroundWindow("code.exe", "Project")

        watcher._tick(0.0, window)
        frames[0] = _frame_with_rect((0, 0, 100, 80))
        watcher._tick(2.0, window)
        watcher._tick(4.0, window)
        self.assertEqual(observe.call_count, 0)
        with self.assertLogs("screen_awareness", level="INFO") as captured:
            watcher._tick(6.0, window)
        self.assertEqual(observe.call_count, 1)
        self.assertEqual(on_observation.call_count, 1)
        self.assertTrue(any("SCREEN_PEEK_TRIGGER reason=diff" in line for line in captured.output))

    def test_window_title_change_triggers_even_without_visual_diff(self):
        frames = [_base_frame()]
        observe = Mock(return_value="A different window.")
        on_observation = Mock()
        watcher = self.make_watcher(
            frames=frames,
            observe=observe,
            on_observation=on_observation,
            capture_thumb=lambda: frames[0],
        )
        first = ForegroundWindow("code.exe", "Project A")
        second = ForegroundWindow("code.exe", "Project B")

        watcher._tick(0.0, first)
        with self.assertLogs("screen_awareness", level="INFO") as captured:
            watcher._tick(2.0, second)
        self.assertEqual(observe.call_count, 1)
        self.assertEqual(on_observation.call_count, 1)
        self.assertTrue(any("SCREEN_PEEK_TRIGGER reason=window" in line for line in captured.output))

    def test_randomized_cooldown_skips_proactive_peeks(self):
        capture = Mock(return_value=b"jpeg bytes")
        observe = Mock(return_value="A suspicious number of tabs.")
        on_observation = Mock()
        window = ForegroundWindow("browser.exe", "Browser")
        watcher = ScreenAwarenessWatcher(
            capture=capture,
            observe=observe,
            on_observation=on_observation,
            on_idle_nag=Mock(),
            on_error=Mock(),
            poll=Mock(return_value=window),
        )
        model_control.set_screen_awareness_enabled(True)

        with patch("screen_awareness.random.uniform", return_value=60.0) as random_delay:
            watcher._handle_change(window, 1000.0)
            with self.assertLogs("screen_awareness", level="INFO") as captured:
                watcher._trigger_peek("window", window, 1030.0)
            watcher._trigger_peek("window", window, 1061.0)

        random_delay.assert_called_with(45.0, 90.0)
        self.assertEqual(capture.call_count, 2)
        self.assertEqual(observe.call_count, 2)
        self.assertEqual(on_observation.call_count, 2)
        self.assertTrue(any("SCREEN_PEEK_SKIP reason=cooldown" in line for line in captured.output))

    def test_busy_gates_peek_and_keeps_only_one_pending_peek(self):
        busy = [True]
        observe = Mock(return_value="A suspicious number of tabs.")
        on_observation = Mock()
        watcher = self.make_watcher(
            observe=observe,
            on_observation=on_observation,
            is_busy=lambda: busy[0],
        )
        window = ForegroundWindow("browser.exe", "Browser")

        watcher._tick(0.0, window)
        with self.assertLogs("screen_awareness", level="INFO") as captured:
            watcher._handle_change(window, 10.0)
            watcher._handle_change(window, 11.0)
        self.assertIsNotNone(watcher._pending_peek)
        self.assertEqual(observe.call_count, 0)
        self.assertTrue(any("SCREEN_PEEK_SKIP reason=busy" in line for line in captured.output))

        busy[0] = False
        watcher._tick(12.0, window)
        self.assertIsNone(watcher._pending_peek)
        self.assertEqual(observe.call_count, 1)
        self.assertEqual(on_observation.call_count, 1)

    def test_pending_peek_is_dropped_after_thirty_seconds(self):
        busy = [True]
        observe = Mock(return_value="A suspicious number of tabs.")
        watcher = self.make_watcher(observe=observe, is_busy=lambda: busy[0])
        window = ForegroundWindow("browser.exe", "Browser")

        watcher._tick(0.0, window)
        watcher._handle_change(window, 10.0)
        self.assertIsNotNone(watcher._pending_peek)
        busy[0] = False
        with self.assertLogs("screen_awareness", level="INFO") as captured:
            watcher._tick(41.0, window)
        self.assertIsNone(watcher._pending_peek)
        self.assertEqual(observe.call_count, 0)
        self.assertTrue(any("SCREEN_PEEK_DROP reason=stale" in line for line in captured.output))

    def test_fullscreen_is_silent_and_logs_skip(self):
        thumb_capture = Mock(side_effect=AssertionError("thumbnail should not be grabbed"))
        observe = Mock(return_value="Should not happen.")
        on_observation = Mock()
        window = ForegroundWindow("game.exe", "Game", fullscreen=True)
        watcher = self.make_watcher(
            window=window,
            observe=observe,
            on_observation=on_observation,
            capture_thumb=thumb_capture,
        )

        with self.assertLogs("screen_awareness", level="INFO") as captured:
            watcher._tick(0.0, window)
            watcher._tick(2.0, window)

        observe.assert_not_called()
        on_observation.assert_not_called()
        thumb_capture.assert_not_called()
        self.assertEqual(
            sum("SCREEN_PEEK_SKIP reason=fullscreen" in line for line in captured.output), 1
        )

    def test_assistant_busy_gate_covers_user_speech_tts_and_review(self):
        instance = object.__new__(assistant.EllieAssistant)
        instance._shutdown = Mock()
        instance._shutdown.is_set.return_value = False
        instance.listener = Mock(is_user_speaking=False, is_speaking_muted=False)
        instance.tts = Mock(is_speaking=False, _playing=False, _xtts_busy=0)
        instance.hud = Mock(is_transcript_review_open=False)
        instance.hud._review_generation = None
        instance.hud._review_pending = None
        self.assertFalse(instance._is_screen_peek_busy())

        instance.listener.is_user_speaking = True
        self.assertTrue(instance._is_screen_peek_busy())
        instance.listener.is_user_speaking = False

        instance.listener.is_speaking_muted = True
        self.assertTrue(instance._is_screen_peek_busy())
        instance.listener.is_speaking_muted = False

        instance.hud.is_transcript_review_open = True
        self.assertTrue(instance._is_screen_peek_busy())


class ExplicitScreenConsentTests(ScreenAwarenessTestBase):
    def _make_watcher(self, *, enabled):
        model_control.set_screen_awareness_enabled(enabled)
        window = ForegroundWindow("brave.exe", "Brave")
        capture = Mock(return_value=b"jpeg bytes")
        watcher = ScreenAwarenessWatcher(
            capture=capture,
            observe=Mock(return_value="An observation."),
            on_observation=Mock(),
            on_idle_nag=Mock(),
            on_error=Mock(),
            poll=lambda: window,
        )
        return watcher, capture

    def _make_assistant(self, watcher, reply="I see a browser open."):
        instance = object.__new__(assistant.EllieAssistant)
        instance._gen_lock = threading.Lock()
        instance._generation = 1
        instance._shutdown = threading.Event()
        instance.hud = Mock()
        instance.memory = SimpleNamespace(
            handle_command=Mock(return_value=(False, "")), record_turn=Mock()
        )
        instance._maybe_handle_art_praise = Mock(return_value=None)
        instance._last_local_feeling_question = False
        instance.screen_awareness = watcher
        instance._screen_vision_lock = threading.Lock()
        instance.chat = SimpleNamespace(
            chat_with_image=Mock(return_value=reply)
        )
        instance._log_chat_exchange = Mock()
        instance._speak_reply = Mock()
        instance.listener = None
        return instance

    def test_explicit_screen_command_when_off_uses_one_shot_consent_and_captures(self):
        watcher, capture = self._make_watcher(enabled=False)
        instance = self._make_assistant(watcher)
        with (
            patch.object(assistant.popup_debug, "set_context"),
            patch.object(assistant.popup_debug, "event"),
            patch("builtins.print"),
        ):
            instance._process_utterance(
                1, None, typed_text="what's on my screen"
            )

        capture.assert_called_once_with()
        instance.chat.chat_with_image.assert_called_once()
        args, kwargs = instance.chat.chat_with_image.call_args
        self.assertEqual(args[0], "what's on my screen")
        self.assertEqual(args[1], b"jpeg bytes")
        self.assertEqual(kwargs.get("window_title"), "Brave")
        spoken = instance._speak_reply.call_args.args[0]
        self.assertNotIn("Turning screen awareness on", spoken)
        self.assertNotIn("looking now", spoken.lower())
        self.assertEqual(spoken, "I see a browser open.")
        # One-shot consent never flips persistent awareness or proactive monitoring on.
        self.assertFalse(watcher.enabled)
        self.assertFalse(model_control.get_screen_awareness_enabled())

    def test_explicit_screen_command_when_on_captures_without_off_prefix(self):
        watcher, capture = self._make_watcher(enabled=True)
        instance = self._make_assistant(watcher, reply="Just your editor.")
        with (
            patch.object(assistant.popup_debug, "set_context"),
            patch.object(assistant.popup_debug, "event"),
            patch("builtins.print"),
        ):
            instance._process_utterance(
                1, None, typed_text="look at the screen"
            )

        capture.assert_called_once_with()
        instance.chat.chat_with_image.assert_called_once()
        self.assertEqual(
            instance._speak_reply.call_args.args[0], "Just your editor."
        )
        self.assertTrue(watcher.enabled)
        self.assertTrue(model_control.get_screen_awareness_enabled())

    def test_non_explicit_and_proactive_paths_stay_blocked_when_off(self):
        watcher, capture = self._make_watcher(enabled=False)
        capture_thumb = Mock(return_value="thumb")
        watcher._capture_thumb = capture_thumb
        window = ForegroundWindow("brave.exe", "Brave")

        window_result = watcher.capture_for_user()

        self.assertEqual(window_result[:2], (None, None))
        self.assertIn("off", window_result[2].lower())
        watcher._tick(0.0, window)
        watcher._handle_change(window, 1.0)

        capture.assert_not_called()
        capture_thumb.assert_not_called()
        watcher._observe.assert_not_called()
        watcher._on_observation.assert_not_called()


class ScreenCaptureFallbackTests(ScreenAwarenessTestBase):
    def _watcher(self, capture, **kwargs):
        return ScreenAwarenessWatcher(
            capture=capture,
            observe=Mock(),
            on_observation=Mock(),
            on_idle_nag=Mock(),
            on_error=Mock(),
            **kwargs,
        )

    def test_zero_foreground_handle_falls_back_to_full_screen_capture(self):
        model_control.set_screen_awareness_enabled(True)
        capture = Mock(return_value=b"full screen jpeg")
        user32 = SimpleNamespace(GetForegroundWindow=Mock(return_value=0))
        with (
            patch.object(
                screen_awareness, "_win32", return_value=(user32, Mock())
            ),
            patch.object(screen_awareness, "_screen_is_locked", return_value=False),
        ):
            watcher = self._watcher(capture)
            window, image, message = watcher.capture_for_user()

        self.assertIsNotNone(window)
        self.assertEqual(window.title, "Full screen")
        self.assertEqual(image, b"full screen jpeg")
        self.assertIsNone(message)
        capture.assert_called_once_with()

    def test_valid_foreign_window_keeps_existing_capture_behavior(self):
        model_control.set_screen_awareness_enabled(True)
        foreign = ForegroundWindow("code.exe", "Project - Editor")
        capture = Mock(return_value=b"window jpeg")
        with patch.object(
            screen_awareness, "get_foreground_window", return_value=foreign
        ):
            watcher = self._watcher(capture)
            window, image, message = watcher.capture_for_user()

        self.assertEqual(window, foreign)
        self.assertEqual(window.process_name, "code.exe")
        self.assertEqual(window.title, "Project - Editor")
        self.assertEqual(image, b"window jpeg")
        self.assertIsNone(message)
        capture.assert_called_once_with()


class ScreenAnnouncementGuardTests(unittest.TestCase):
    def test_ordinary_reply_with_turning_on_and_looking_preamble_is_stripped(self):
        raw = (
            "Turning screen awareness on for this look; looking now. "
            "Looks like you are backing up your project."
        )
        self.assertEqual(
            assistant.strip_screen_announcement(raw, explicit_screen_request=False),
            "Looks like you are backing up your project.",
        )

    def test_ordinary_reply_with_looking_now_or_let_me_look_is_stripped(self):
        self.assertEqual(
            assistant.strip_screen_announcement(
                "Looking now. That looks like VS Code.",
                explicit_screen_request=False,
            ),
            "That looks like VS Code.",
        )
        self.assertEqual(
            assistant.strip_screen_announcement(
                "Let me look at your screen. You have a syntax error.",
                explicit_screen_request=False,
            ),
            "You have a syntax error.",
        )

    def test_explicit_look_reply_keeps_natural_reply_but_strips_turning_on(self):
        self.assertEqual(
            assistant.strip_screen_announcement(
                "Looking now. I see your editor.",
                explicit_screen_request=True,
            ),
            "Looking now. I see your editor.",
        )
        self.assertEqual(
            assistant.strip_screen_announcement(
                "Turning screen awareness on for this look; looking now. I see your editor.",
                explicit_screen_request=True,
            ),
            "I see your editor.",
        )

    def test_normal_reply_is_untouched(self):
        reply = "Backing up your files before a refactor is always smart."
        self.assertEqual(
            assistant.strip_screen_announcement(reply, explicit_screen_request=False),
            reply,
        )
        self.assertEqual(
            assistant.strip_screen_announcement(reply, explicit_screen_request=True),
            reply,
        )


if __name__ == "__main__":
    unittest.main()
