import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import assistant
import browser_control
import control_state
import input_control
import pc_capabilities
import terminal_control
from local_commands import CommandResult, StartMenuIndex
from pc_actions import PCActionCommandHandler


class TerminalModuleTests(unittest.TestCase):
    def test_benign_command_types_visible_text_without_enter(self):
        with patch.object(terminal_control, "_launch_and_focus", return_value=(True, "")) as launch, \
             patch.object(input_control, "type_text", return_value=("Typed 3 characters.", True)) as typed:
            msg, ok = terminal_control.type_in_terminal("dir", "cmd")
        self.assertTrue(ok)
        launch.assert_called_once_with("cmd")
        typed.assert_called_once_with("dir")
        self.assertIn("without pressing Enter", msg)

    def test_powershell_alias_and_validation(self):
        self.assertEqual(terminal_control.normalize_target("Power Shell"), "powershell")
        self.assertEqual(terminal_control.normalize_target("command prompt"), "cmd")
        self.assertIsNone(terminal_control.normalize_target("bash"))
        with patch.object(terminal_control, "_launch_and_focus") as launch, \
             patch.object(input_control, "type_text") as typed:
            self.assertFalse(terminal_control.type_in_terminal("dir", "bash")[1])
            self.assertFalse(terminal_control.type_in_terminal("", "cmd")[1])
            self.assertFalse(terminal_control.type_in_terminal("dir\ncalc", "cmd")[1])
            self.assertFalse(terminal_control.type_in_terminal("x" * 501, "cmd")[1])
        launch.assert_not_called()
        typed.assert_not_called()

    def test_dangerous_commands_refused_without_launch_or_typing(self):
        dangerous = [
            "del /q notes.txt",
            "del notes.txt",
            "rd /s /q C:\\temp",
            "format C:",
            "shutdown /s /t 0",
            "taskkill /f /im chrome.exe",
            "reg delete HKCU\\Software\\Test",
            "Remove-Item -Recurse -Force C:\\temp",
            "rm -rf /",
            "bcdedit /set testsigning on",
            "net user ayush password",
            "powershell -enc abc",
            "Invoke-Expression calc",
        ]
        with patch.object(terminal_control, "_launch_and_focus") as launch, \
             patch.object(input_control, "type_text") as typed:
            for command in dangerous:
                with self.subTest(command=command):
                    self.assertTrue(terminal_control.is_dangerous_command(command))
                    msg, ok = terminal_control.type_in_terminal(command, "cmd")
                    self.assertFalse(ok)
                    self.assertIn("blocklist", msg)
        launch.assert_not_called()
        typed.assert_not_called()

    def test_launch_failure_reported_and_not_typed(self):
        with patch.object(terminal_control, "_launch_and_focus", return_value=(False, "no terminal")), \
             patch.object(input_control, "type_text") as typed:
            msg, ok = terminal_control.type_in_terminal("dir", "cmd")
        self.assertFalse(ok)
        self.assertIn("no terminal", msg)
        typed.assert_not_called()


class Stage2IntegrationBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.log_path = tmp / "action_log.jsonl"
        self._patches = [
            patch.object(control_state, "STATE_PATH", tmp / "control_state.json"),
            patch.object(pc_capabilities, "ACTION_LOG_PATH", self.log_path),
        ]
        for patcher in self._patches:
            patcher.start()
        control_state.set_enabled(False, "test")
        input_control.reset_rate_limit()
        self.handler = PCActionCommandHandler(start_menu=StartMenuIndex(roots=[]))

    def tearDown(self):
        for patcher in reversed(self._patches):
            patcher.stop()
        self._tmp.cleanup()

    def enable(self):
        control_state.set_enabled(True, "test")

    def entries(self):
        if not self.log_path.exists():
            return []
        return [
            json.loads(line)
            for line in self.log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]


class Stage2SafeActionTests(Stage2IntegrationBase):
    def test_move_mouse_runs_safe_even_when_gate_off(self):
        with patch.object(input_control, "move_mouse", return_value=("Moved mouse to 100, 200.", True)) as fn:
            result = self.handler.handle("move mouse to 100 200")
        fn.assert_called_once_with(100, 200)
        self.assertTrue(result.handled and result.success)
        self.assertEqual(result.action, "move_mouse")
        self.assertEqual(self.entries()[-1]["result"], "ok")

    def test_scroll_number_runs_via_input_control(self):
        with patch.object(input_control, "scroll", return_value=("Scrolled down by 3 notches.", True)) as fn:
            result = self.handler.handle("scroll down 3")
        fn.assert_called_once_with(-3)
        self.assertEqual(result.action, "input_scroll")
        with patch.object(input_control, "scroll", return_value=("Scrolled up by 5 notches.", True)) as fn:
            result = self.handler.handle("scroll 5")
        fn.assert_called_once_with(5)
        self.assertEqual(result.action, "input_scroll")

    def test_search_brave_routes_to_browser_control(self):
        with patch.object(browser_control, "search_site", return_value=("Searching Brave for cats.", True)) as fn:
            result = self.handler.handle("search brave for cats")
        fn.assert_called_once_with("cats", "brave")
        self.assertEqual(result.action, "search_engine")
        self.assertTrue(result.success)

    def test_open_site_http_routes_to_browser_control(self):
        with patch.object(browser_control, "open_url", return_value=("Opened", True)) as fn:
            result = self.handler.handle("open site https://example.com/a")
        fn.assert_called_once_with("https://example.com/a")
        self.assertEqual(result.action, "open_site")
        self.assertTrue(result.success)

    def test_open_site_javascript_is_rejected_and_never_opened(self):
        with patch.object(browser_control.webbrowser, "open") as open_fn:
            result = self.handler.handle("open site javascript:alert(1)")
        open_fn.assert_not_called()
        self.assertTrue(result.handled)
        self.assertFalse(result.success)
        self.assertEqual(result.action, "open_site")
        self.assertIn("Blocked URL scheme", result.message)
        self.assertEqual(self.entries()[-1]["result"], "failed")

    def test_search_brave_with_bad_query_fails_safely(self):
        with patch.object(browser_control, "search_site", return_value=("What should I search for?", False)):
            result = self.handler.handle("search brave for cats")
        self.assertFalse(result.success)
        self.assertEqual(result.action, "search_engine")

    def test_search_phrasings_route_to_correct_engine(self):
        cases = (
            ("search whatsapp on brave", "whatsapp", "brave"),
            ("search for whatsapp on brave", "whatsapp", "brave"),
            ("brave search whatsapp", "whatsapp", "brave"),
            ("search whatsapp on duckduckgo", "whatsapp", "duckduckgo"),
            ("search whatsapp on google", "whatsapp", "google"),
            ("search on brave for cats", "cats", "brave"),
            ("search for cats using ddg", "cats", "duckduckgo"),
        )
        for phrase, expected_query, expected_engine in cases:
            with self.subTest(phrase=phrase):
                with patch.object(
                    browser_control,
                    "search_site",
                    return_value=("Searching.", True),
                ) as fn:
                    result = self.handler.handle(phrase)
                fn.assert_called_once_with(expected_query, expected_engine)
                self.assertTrue(result.success)
                self.assertEqual(result.action, "search_engine")

    def test_search_whatsapp_on_brave_uses_brave_url_not_google(self):
        with patch.object(browser_control.webbrowser, "open", return_value=True) as open_fn:
            result = self.handler.handle("search whatsapp on brave")
        self.assertTrue(result.success)
        open_fn.assert_called_once_with(
            "https://search.brave.com/search?q=whatsapp", new=2
        )

    def test_plain_search_query_keeps_legacy_google_route(self):
        with patch.object(self.handler, "_search", return_value=("Searching Google for whatsapp.", True)) as fn:
            result = self.handler.handle("search whatsapp")
        fn.assert_called_once_with("google", "whatsapp")
        self.assertEqual(result.action, "search_google")

    def test_plain_search_uses_env_default_engine(self):
        for engine, expected_url in (
            ("brave", "https://search.brave.com/search?q=whatsapp"),
            ("duckduckgo", "https://duckduckgo.com/?q=whatsapp"),
            ("google", "https://www.google.com/search?q=whatsapp"),
        ):
            with self.subTest(engine=engine):
                with patch.dict("os.environ", {"ELLIE_DEFAULT_SEARCH_ENGINE": engine}):
                    with patch.object(browser_control.webbrowser, "open", return_value=True) as open_fn:
                        result = self.handler.handle("search whatsapp")
                self.assertTrue(result.success)
                self.assertEqual(result.action, "search_google")
                open_fn.assert_called_once_with(expected_url, new=2)

    def test_explicit_engine_search_ignores_env_default(self):
        with patch.dict("os.environ", {"ELLIE_DEFAULT_SEARCH_ENGINE": "brave"}):
            with patch.object(browser_control.webbrowser, "open", return_value=True) as open_fn:
                result = self.handler.handle("search whatsapp on google")
        self.assertTrue(result.success)
        self.assertEqual(result.action, "search_engine")
        open_fn.assert_called_once_with(
            "https://www.google.com/search?q=whatsapp", new=2
        )


class Stage2ConfirmActionTests(Stage2IntegrationBase):
    def setUp(self):
        super().setUp()
        self.enable()

    def test_click_requires_confirmation_then_clicks(self):
        with patch.object(input_control, "click", return_value=("Left clicked.", True)) as fn:
            first = self.handler.handle("click left button")
            fn.assert_not_called()
            self.assertEqual(first.action, "mouse_click_confirm")
            self.assertIn("yes", first.message.lower())
            done = self.handler.handle("yes")
        fn.assert_called_once_with("left")
        self.assertEqual(done.action, "mouse_click")
        self.assertTrue(done.success)
        self.assertEqual([e["result"] for e in self.entries()], ["confirm_prompt", "ok"])

    def test_click_confirm_blocked_when_gate_off(self):
        control_state.set_enabled(False, "test")
        with patch.object(input_control, "click") as fn:
            result = self.handler.handle("click left button")
        fn.assert_not_called()
        self.assertEqual(result.action, "mouse_click")
        self.assertIn("pc control is off", result.message.lower())
        self.assertEqual(self.entries()[-1]["result"], "blocked")
        self.assertIsNone(self.handler._pending_action)

    def test_hotkey_requires_confirmation_and_presses_valid_combo(self):
        with patch.object(input_control, "press_hotkey", return_value=("Pressed ctrl+s.", True)) as fn:
            first = self.handler.handle("hotkey ctrl s")
            fn.assert_not_called()
            self.assertEqual(first.action, "hotkey_confirm")
            done = self.handler.handle("yes")
        fn.assert_called_once_with("ctrl s")
        self.assertEqual(done.action, "hotkey")
        self.assertTrue(done.success)

    def test_blocked_hotkey_refused_without_prompt(self):
        with patch.object(input_control, "press_hotkey") as fn:
            result = self.handler.handle("hotkey alt f4")
        fn.assert_not_called()
        self.assertEqual(result.action, "hotkey_refused")
        self.assertFalse(result.success)
        self.assertIn("blocked", result.message.lower())
        self.assertIsNone(self.handler._pending_action)
        self.assertEqual(self.entries()[-1]["tier"], "dangerous")
        self.assertEqual(self.entries()[-1]["result"], "refused")

    def test_terminal_type_requires_confirmation_and_never_presses_enter(self):
        with patch.object(terminal_control, "_launch_and_focus", return_value=(True, "")) as launch, \
             patch.object(input_control, "type_text", return_value=("Typed 3 characters.", True)) as typed:
            first = self.handler.handle("type dir in cmd")
            self.assertEqual(first.action, "terminal_type_confirm")
            launch.assert_not_called()
            typed.assert_not_called()
            done = self.handler.handle("yes")
        launch.assert_called_once_with("cmd")
        typed.assert_called_once_with("dir")
        self.assertEqual(done.action, "terminal_type")
        self.assertTrue(done.success)
        self.assertIn("without pressing Enter", done.message)
        self.assertEqual([e["result"] for e in self.entries()], ["confirm_prompt", "ok"])

    def test_terminal_powershell_target(self):
        with patch.object(terminal_control, "_launch_and_focus", return_value=(True, "")) as launch, \
             patch.object(input_control, "type_text", return_value=("Typed.", True)) as typed:
            self.handler.handle("type Get-Process in powershell")
            done = self.handler.handle("yes")
        launch.assert_called_once_with("powershell")
        typed.assert_called_once_with("Get-Process")
        self.assertTrue(done.success)

    def test_dangerous_terminal_command_refused_and_never_typed(self):
        with patch.object(terminal_control, "_launch_and_focus") as launch, \
             patch.object(input_control, "type_text") as typed:
            result = self.handler.handle("type del /q notes.txt in cmd")
            follow = self.handler.handle("yes")
        launch.assert_not_called()
        typed.assert_not_called()
        self.assertEqual(result.action, "terminal_type_refused")
        self.assertFalse(result.success)
        self.assertIn("dangerous blocklist", result.message)
        self.assertIsNone(self.handler._pending_action)
        self.assertFalse(follow.handled)
        entry = self.entries()[-1]
        self.assertEqual(entry["action"], "terminal_type")
        self.assertEqual(entry["tier"], "dangerous")
        self.assertEqual(entry["result"], "refused")

    def test_terminal_confirm_blocked_when_gate_off(self):
        control_state.set_enabled(False, "test")
        with patch.object(terminal_control, "_launch_and_focus") as launch, \
             patch.object(input_control, "type_text") as typed:
            result = self.handler.handle("type dir in cmd")
        launch.assert_not_called()
        typed.assert_not_called()
        self.assertEqual(result.action, "terminal_type")
        self.assertIn("pc control is off", result.message.lower())
        self.assertIsNone(self.handler._pending_action)
        self.assertEqual(self.entries()[-1]["result"], "blocked")

    def test_legacy_type_and_click_still_work_unchanged(self):
        with patch.object(self.handler, "_type_text", return_value=("Typed 5 characters.", True)) as fn:
            result = self.handler.handle("type hello")
        fn.assert_called_once_with("hello")
        self.assertEqual(result.action, "type")
        with patch.object(self.handler, "_click", return_value=("Left clicked.", True)) as fn:
            result = self.handler.handle("click")
        fn.assert_called_once_with("left")
        self.assertEqual(result.action, "click")


class Stage2HudAndAssistantTests(Stage2IntegrationBase):
    def test_hud_last_action_is_appended_to_status_detail(self):
        import hud

        instance = object.__new__(hud.HUD)
        instance._status_detail = "Idle"
        instance._voice_status = "Voice: XTTS"
        instance._last_action = ""
        instance._queue = __import__("queue").Queue()
        instance.set_last_action("move_mouse: Moved mouse to 1, 2.")
        self.assertEqual(instance._last_action, "move_mouse: Moved mouse to 1, 2.")
        detail = instance._format_status_detail()
        self.assertIn("Last action: move_mouse: Moved mouse to 1, 2.", detail)

    def test_assistant_records_last_action_in_hud(self):
        self.enable()
        instance = object.__new__(assistant.EllieAssistant)
        instance._gen_lock = threading.Lock()
        instance._generation = 1
        instance._shutdown = threading.Event()
        instance.stt = SimpleNamespace(transcribe=Mock(return_value=SimpleNamespace(text="")))
        instance.hud = Mock()
        instance.memory = SimpleNamespace(
            handle_command=Mock(return_value=(False, "")), record_turn=Mock()
        )
        instance.command_handler = self.handler
        instance._log_chat_exchange = Mock()
        instance._speak_reply = Mock()
        instance._maybe_handle_art_praise = Mock(return_value=None)
        instance._last_local_feeling_question = False
        instance.listener = None
        instance._pending_kali_command = None
        with patch.object(self.handler, "_volume", return_value=("Volume up.", True)), \
             patch.object(assistant.popup_debug, "set_context"), \
             patch.object(assistant.popup_debug, "event"), \
             patch("builtins.print"):
            instance._process_utterance(1, None, typed_text="volume up")
        instance.hud.set_last_action.assert_called_once_with("volume: Volume up.")
        instance.hud.set_reply.assert_called_once_with("Volume up.")


if __name__ == "__main__":
    unittest.main()
