import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import control_state
import pc_capabilities
import pc_actions
from local_commands import CONTROL_BLOCKED_REPLY, StartMenuIndex
from pc_actions import PCActionCommandHandler


class PCActionBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.state_path = Path(self._tmp.name) / "control_state.json"
        self._patch = patch.object(control_state, "STATE_PATH", self.state_path)
        self._patch.start()
        self._log_patch = patch.object(
            pc_capabilities, "ACTION_LOG_PATH", Path(self._tmp.name) / "action_log.jsonl"
        )
        self._log_patch.start()
        self.handler = PCActionCommandHandler(start_menu=StartMenuIndex(roots=[]))

    def tearDown(self):
        self._log_patch.stop()
        self._patch.stop()
        self._tmp.cleanup()

    def enable(self):
        control_state.set_enabled(True, "test")


class ParseTests(unittest.TestCase):
    def test_scroll_amount_words(self):
        self.assertEqual(pc_actions.parse_scroll("scroll up"), ("up", 5))
        self.assertEqual(pc_actions.parse_scroll("scroll down thoda"), ("down", 3))
        self.assertEqual(pc_actions.parse_scroll("scroll zyada up"), ("up", 10))
        self.assertEqual(pc_actions.parse_scroll("scroll down a lot"), ("down", 10))
        self.assertIsNone(pc_actions.parse_scroll("scroll sideways"))

    def test_website_known_domain_and_unknown(self):
        self.assertEqual(pc_actions.parse_website("open website youtube"),
                         "https://www.youtube.com")
        self.assertEqual(pc_actions.parse_website("visit example.com"),
                         "https://example.com")
        self.assertEqual(pc_actions.parse_website("open https://example.org/a"),
                         "https://example.org/a")
        self.assertIsNone(pc_actions.parse_website("open website madeupnonsense"))
        self.assertIsNone(pc_actions.parse_website("open website random junk words"))

    def test_switch_target_parsing(self):
        self.assertEqual(pc_actions.parse_switch("switch to notepad"), "notepad")
        self.assertEqual(pc_actions.parse_switch("switch window to chrome"), "chrome")
        self.assertEqual(pc_actions.parse_switch("alt tab to spotify"), "spotify")
        self.assertEqual(pc_actions.parse_switch("alt tab"), "__next__")
        self.assertEqual(pc_actions.parse_switch("switch window"), "__next__")


class Tier1AllowedTests(PCActionBase):
    def setUp(self):
        super().setUp()
        self.enable()

    def test_open_app_by_name(self):
        with patch.object(self.handler, "_open_app", return_value=("Opening Notepad.", True)) as fn:
            result = self.handler.handle("open notepad")
        fn.assert_called_once_with("notepad")
        self.assertTrue(result.handled and result.success)
        self.assertEqual(result.action, "open_app")

    def test_unknown_app_is_not_found_and_not_launched(self):
        with patch.object(self.handler, "resolve_app", return_value=None), \
             patch.object(self.handler, "_launch_common") as launch_common, \
             patch.object(self.handler, "_launch_shortcut") as launch_shortcut:
            result = self.handler.handle("open definitelynotanappxyz")
        launch_common.assert_not_called()
        launch_shortcut.assert_not_called()
        self.assertTrue(result.handled)
        self.assertFalse(result.success)
        self.assertIn("couldn't find", result.message.lower())

    def test_open_website(self):
        with patch.object(pc_actions.webbrowser, "open", return_value=True) as open_url:
            result = self.handler.handle("open website youtube")
        open_url.assert_called_once_with("https://www.youtube.com", new=2)
        self.assertTrue(result.success)
        self.assertEqual(result.action, "open_website")

    def test_unknown_website_not_found_and_no_browser(self):
        with patch.object(pc_actions.webbrowser, "open") as open_url:
            result = self.handler.handle("open website notarealsitezzz")
        open_url.assert_not_called()
        self.assertTrue(result.handled)
        self.assertFalse(result.success)
        self.assertIn("couldn't find", result.message.lower())

    def test_search_query_opens_default_browser(self):
        with patch.object(self.handler, "_search", return_value=("Searching Google for test query.", True)) as fn:
            result = self.handler.handle("search test query")
        fn.assert_called_once_with("google", "test query")
        self.assertEqual(result.action, "search_google")
        with patch.object(self.handler, "_search", return_value=("Searching Google for cats.", True)) as fn:
            result = self.handler.handle("google cats")
        fn.assert_called_once_with("google", "cats")

    def test_scroll_up_down(self):
        with patch.object(pc_actions, "_scroll", return_value=("Scrolled down by 3 notches.", True)) as fn:
            result = self.handler.handle("scroll down thoda")
        fn.assert_called_once_with("down", 3)
        self.assertTrue(result.success)
        self.assertEqual(result.action, "scroll")
        with patch.object(pc_actions, "_scroll", return_value=("Scrolled up by 10 notches.", True)) as fn:
            result = self.handler.handle("scroll zyada up")
        fn.assert_called_once_with("up", 10)

    def test_scroll_executes_mouse_wheel(self):
        with patch.object(pc_actions.os, "name", "nt"), \
             patch.object(pc_actions.ctypes, "windll", create=True) as windll, \
             patch.object(pc_actions.time, "sleep"):
            msg, ok = pc_actions._scroll("down", 3)
        self.assertTrue(ok)
        self.assertEqual(windll.user32.mouse_event.call_count, 3)

    def test_volume_and_brightness_stay_gated_and_active(self):
        with patch.object(self.handler, "_volume", return_value=("Volume up.", True)) as fn:
            self.assertTrue(self.handler.handle("volume up").success)
        fn.assert_called_once()
        with patch.object(self.handler, "_brightness", return_value=("Brightness is now 70%.", True)) as fn:
            self.assertTrue(self.handler.handle("brightness up").success)
        fn.assert_called_once()

    def test_press_keys(self):
        with patch.object(self.handler, "_press_keys", return_value=("Pressed enter.", True)) as fn:
            result = self.handler.handle("press enter")
        fn.assert_called_once()
        self.assertEqual(result.action, "keys")

    def test_type_text(self):
        with patch.object(self.handler, "_type_text", return_value=("Typed 5 characters.", True)) as fn:
            result = self.handler.handle("type hello")
        fn.assert_called_once_with("hello")
        self.assertEqual(result.action, "type")

    def test_switch_window_named_and_alt_tab(self):
        with patch.object(pc_actions, "_switch_window", return_value=("Switched to Notepad.", True)) as fn:
            result = self.handler.handle("switch to notepad")
        fn.assert_called_once_with("notepad")
        self.assertTrue(result.success)
        self.assertEqual(result.action, "switch_window")
        with patch.object(pc_actions, "_switch_window", return_value=("Switched.", True)) as fn:
            self.handler.handle("alt tab")
        fn.assert_called_once_with("__next__")

    def test_switch_window_matches_open_window(self):
        windows = [(101, "Untitled - Notepad", "notepad.exe"), (202, "Chrome", "chrome.exe")]
        with patch.object(pc_actions, "_list_windows", return_value=windows), \
             patch.object(pc_actions, "_focus_window", return_value=True) as focus:
            msg, ok = pc_actions._switch_window("chrome")
        self.assertTrue(ok)
        focus.assert_called_once_with(202)
        with patch.object(pc_actions, "_list_windows", return_value=windows), \
             patch.object(pc_actions, "_focus_window") as focus:
            msg, ok = pc_actions._switch_window("nonexistentapp")
        self.assertFalse(ok)
        focus.assert_not_called()
        self.assertIn("couldn't find", msg.lower())

    def test_action_log_format(self):
        with patch.object(self.handler, "_open_app", return_value=("Opening Notepad.", True)):
            with self.assertLogs("pc_actions", level="INFO") as logs:
                self.handler.handle("open notepad")
        self.assertTrue(
            any("ACTION name=open_app target='notepad' result=ok" in line for line in logs.output),
            logs.output,
        )


class Tier1GateOffTests(PCActionBase):
    def test_safe_tier_bypasses_control_gate(self):
        cases = [
            ("open notepad", "_open_app", "open_app"),
            ("open website youtube", "_open_url", "open_website"),
            ("search test query", "_search", "search_google"),
            ("google cats", "_search", "search_google"),
            ("scroll down thoda", "_scroll", "scroll"),
            ("volume up", "_volume", "volume"),
            ("brightness up", "_brightness", "brightness"),
            ("press enter", "_press_keys", "keys"),
            ("type hello", "_type_text", "type"),
            ("switch to notepad", "_switch_window", "switch_window"),
            ("alt tab", "_switch_window", "switch_window"),
        ]
        for phrase, attr, action in cases:
            with self.subTest(phrase=phrase):
                if attr == "_open_url":
                    target_patch = patch.object(pc_actions, "_open_url", return_value=("ok", True))
                    log_name = "pc_actions"
                elif attr == "_scroll" or attr == "_switch_window":
                    target_patch = patch.object(pc_actions, attr, return_value=("ok", True))
                    log_name = "pc_actions"
                else:
                    target_patch = patch.object(self.handler, attr, return_value=("ok", True))
                with target_patch as fn:
                    result = self.handler.handle(phrase)
                fn.assert_called()
                self.assertTrue(result.handled and result.success, phrase)
                self.assertEqual(result.action, action, phrase)

    def test_confirm_and_dangerous_blocked_when_off(self):
        for phrase, action in (
            ("delete notes.txt", "delete"),
            ("kill notepad", "kill_app"),
            ("shut down the pc", "shutdown_pc"),
        ):
            with self.subTest(phrase=phrase):
                with self.assertLogs(level="WARNING") as logs:
                    result = self.handler.handle(phrase)
                self.assertTrue(result.handled, phrase)
                self.assertFalse(result.success, phrase)
                self.assertEqual(result.message, CONTROL_BLOCKED_REPLY, phrase)
                self.assertEqual(result.action, action, phrase)
                self.assertTrue(any("CONTROL_BLOCKED action=" in line for line in logs.output))

    def test_blocked_action_logs_action_entry(self):
        with self.assertLogs("pc_actions", level="INFO") as logs:
            self.handler.handle("shut down the pc")
        self.assertTrue(
            any("ACTION name=shutdown_pc" in line and "result=blocked" in line for line in logs.output),
            logs.output,
        )


if __name__ == "__main__":
    unittest.main()
