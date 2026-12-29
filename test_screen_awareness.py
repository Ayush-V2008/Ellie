import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

import assistant
import model_control
from gemini_client import GeminiRequestError
from screen_awareness import (
    ForegroundWindow,
    ScreenAwarenessWatcher,
    detect_fullscreen,
    parse_awareness_command,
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
    def test_awareness_defaults_off_and_persists_toggle(self):
        self.assertFalse(model_control.get_screen_awareness_enabled())
        self.assertTrue(model_control.set_screen_awareness_enabled(True))
        self.assertTrue(model_control.get_screen_awareness_enabled())
        self.assertTrue(
            json.loads(model_control.CONFIG_PATH.read_text(encoding="utf-8"))[
                "screen_awareness_enabled"
            ]
        )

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
        self.assertIsNone(parse_awareness_command("watch this video"))
        self.assertTrue(assistant.is_screen_vision_query("What am I doing?"))


class ScreenAwarenessCaptureTests(ScreenAwarenessTestBase):
    def test_disabled_awareness_never_captures_or_reads_foreground(self):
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

    def test_own_window_without_previous_non_own_is_no_active_window(self):
        model_control.set_screen_awareness_enabled(True)
        watcher = ScreenAwarenessWatcher(
            capture=Mock(return_value=b"image"),
            observe=Mock(),
            on_observation=Mock(),
            on_idle_nag=Mock(),
            on_error=Mock(),
            poll=lambda: ForegroundWindow("ellie.exe", "Ellie orb", is_own=True),
        )
        window, image, message = watcher.capture_for_user()
        self.assertIsNone(window)
        self.assertIsNone(image)
        self.assertIn("no active window", message.lower())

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

    def test_screenshot_and_comment_cooldowns_are_independent(self):
        model_control.set_screen_awareness_enabled(True)
        capture = Mock(return_value=b"jpeg bytes")
        observe = Mock(return_value="A suspicious number of tabs.")
        on_observation = Mock()
        watcher = ScreenAwarenessWatcher(
            capture=capture,
            observe=observe,
            on_observation=on_observation,
            on_idle_nag=Mock(),
            on_error=Mock(),
            poll=Mock(return_value=ForegroundWindow("browser.exe", "Browser")),
        )
        now = time.monotonic()
        window = ForegroundWindow("browser.exe", "Browser")

        watcher._handle_change(window, now)
        watcher._handle_change(window, now + 59)
        watcher._handle_change(window, now + 61)
        watcher._handle_change(window, now + 181)

        self.assertEqual(capture.call_count, 3)
        self.assertEqual(observe.call_count, 3)
        self.assertEqual(on_observation.call_count, 2)


if __name__ == "__main__":
    unittest.main()
