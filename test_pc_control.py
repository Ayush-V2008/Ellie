import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import assistant
import control_state
import pc_capabilities
from local_commands import CONTROL_BLOCKED_REPLY, LocalCommandHandler, StartMenuIndex


class PCControlBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.state_path = Path(self._tmp.name) / "control_state.json"
        self._patch = patch.object(control_state, "STATE_PATH", self.state_path)
        self._patch.start()
        self._log_patch = patch.object(
            pc_capabilities, "ACTION_LOG_PATH", Path(self._tmp.name) / "action_log.jsonl"
        )
        self._log_patch.start()
        self.handler = LocalCommandHandler(start_menu=StartMenuIndex(roots=[]))

    def tearDown(self):
        self._log_patch.stop()
        self._patch.stop()
        self._tmp.cleanup()

    def enable(self, source="voice"):
        result = self.handler.handle("take control", source=source)
        self.assertTrue(result.success)
        self.assertTrue(control_state.is_enabled())


class ControlSwitchTests(PCControlBase):
    def test_default_off_without_state_file(self):
        self.assertFalse(self.state_path.exists())
        self.assertFalse(control_state.is_enabled())
        self.assertEqual(control_state.get_state()["enabled"], False)

    def test_voice_on_and_off_phrases(self):
        for phrase in ("take control", "control on", "pc control on"):
            with self.subTest(phrase=phrase):
                control_state.set_enabled(False, "test")
                result = self.handler.handle(phrase)
                self.assertTrue(result.handled)
                self.assertTrue(result.success)
                self.assertEqual(result.action, "control_on")
                self.assertIn("control is on", result.message.lower())
                self.assertTrue(control_state.is_enabled())
                state = json.loads(self.state_path.read_text(encoding="utf-8"))
                self.assertEqual(set(state), {"enabled", "changed_by", "ts"})
                self.assertEqual(state["enabled"], True)
                self.assertEqual(state["changed_by"], "voice")
                self.assertTrue(state["ts"])

        for phrase in ("stop control", "control off", "haath hatao"):
            with self.subTest(phrase=phrase):
                control_state.set_enabled(True, "test")
                result = self.handler.handle(phrase)
                self.assertTrue(result.handled)
                self.assertTrue(result.success)
                self.assertEqual(result.action, "control_off")
                self.assertIn("control is off", result.message.lower())
                self.assertFalse(control_state.is_enabled())

    def test_typed_switch_records_source(self):
        result = self.handler.handle("pc control on", source="typed")
        self.assertEqual(result.action, "control_on")
        self.assertEqual(control_state.get_state()["changed_by"], "ui")
        result = self.handler.handle("stop control", source="typed")
        self.assertEqual(result.action, "control_off")
        self.assertEqual(control_state.get_state()["changed_by"], "ui")

    def test_switch_works_even_when_off_and_cancels_pending_danger(self):
        control_state.set_enabled(True, "test")
        self.handler.handle("shut down the pc")
        self.assertTrue(self.handler._pending_shutdown_confirm)
        result = self.handler.handle("stop control")
        self.assertEqual(result.action, "control_off")
        self.assertFalse(self.handler._pending_shutdown_confirm)
        with patch.object(self.handler, "_shutdown_pc") as action:
            follow = self.handler.handle("yes")
        action.assert_not_called()
        self.assertFalse(follow.action == "shutdown_pc")


class ControlGateTests(PCControlBase):
    def test_all_pc_actions_blocked_when_off(self):
        cases = [
            ("delete notes.txt", "delete", "_delete_target"),
            ("kill brave", "kill_app", "_kill_app"),
            ("hibernate pc", "hibernate_pc", "_sleep_pc"),
        ]
        for phrase, action, attr in cases:
            with self.subTest(phrase=phrase):
                with patch.object(self.handler, attr, return_value=("ok", True)) as fn:
                    with self.assertLogs("local_commands", level="WARNING") as logs:
                        result = self.handler.handle(phrase)
                fn.assert_not_called()
                self.assertTrue(result.handled)
                self.assertFalse(result.success)
                self.assertEqual(result.message, CONTROL_BLOCKED_REPLY)
                self.assertTrue(
                    any(f"CONTROL_BLOCKED action={action}" in line for line in logs.output),
                    logs.output,
                )

    def test_power_actions_work_gate_off_with_exact_confirm(self):
        control_state.set_enabled(False, "test")
        cases = [
            ("shut down the pc", "shutdown_pc", "_shutdown_pc", "confirm shutdown"),
            ("restart the pc", "restart_pc", "_restart_pc", "confirm restart"),
            ("lock the pc", "lock_pc", "_lock_pc", "confirm lock"),
            ("sleep pc", "sleep_pc", "_sleep_pc", "confirm sleep"),
        ]
        for phrase, action, attr, confirm in cases:
            with self.subTest(action=action):
                control_state.set_enabled(False, "test")
                with patch.object(self.handler, attr, return_value=("ok", True)) as fn:
                    first = self.handler.handle(phrase)
                    self.assertFalse(control_state.is_enabled())
                    self.assertEqual(first.action, f"{action}_confirm")
                    self.assertIn(confirm, first.message.lower())
                    fn.assert_not_called()

                    rejected = self.handler.handle("yes")
                    self.assertEqual(rejected.action, f"{action}_confirm")
                    self.assertIn(confirm, rejected.message.lower())
                    fn.assert_not_called()

                    done = self.handler.handle(confirm)
                    fn.assert_called_once()
                    self.assertEqual(done.action, action)
                    self.assertTrue(done.success)

    def test_gate_off_power_confirms_log_ok_for_lock_restart_sleep(self):
        cases = [
            ("lock the pc", "lock_pc", "_lock_pc", "confirm lock"),
            ("restart the pc", "restart_pc", "_restart_pc", "confirm restart"),
            ("sleep pc", "sleep_pc", "_sleep_pc", "confirm sleep"),
        ]
        for phrase, action, attr, confirm in cases:
            with self.subTest(action=action):
                control_state.set_enabled(False, "test")
                with patch.object(self.handler, attr, return_value=("ok", True)) as fn:
                    self.handler.handle(phrase)
                    done = self.handler.handle(confirm)
                self.assertEqual(done.action, action)
                self.assertTrue(done.success)
                fn.assert_called_once()
                entries = [
                    json.loads(line)
                    for line in pc_capabilities.ACTION_LOG_PATH.read_text(
                        encoding="utf-8"
                    ).splitlines()
                    if line.strip()
                ]
                latest = [entry for entry in entries if entry["action"] == action]
                self.assertTrue(latest)
                self.assertEqual(latest[-1]["result"], "ok")

    def test_hibernate_pc_remains_gated_when_off(self):
        control_state.set_enabled(False, "test")
        self.assertFalse(pc_capabilities.gate_exempt("hibernate_pc"))
        with patch.object(self.handler, "_sleep_pc") as fn:
            first = self.handler.handle("hibernate pc")
            confirm = self.handler.handle("confirm hibernate")
        fn.assert_not_called()
        self.assertEqual(first.action, "hibernate_pc")
        self.assertFalse(first.success)
        self.assertEqual(first.message, CONTROL_BLOCKED_REPLY)
        self.assertFalse(confirm.handled)
        self.assertNotEqual(confirm.action, "hibernate_pc")

    def test_unrelated_dangerous_action_stays_blocked_gate_off(self):
        control_state.set_enabled(False, "test")
        with patch.object(self.handler, "_kill_candidates") as candidates:
            result = self.handler.handle("kill notepad")
        candidates.assert_not_called()
        self.assertFalse(result.success)
        self.assertEqual(result.message, CONTROL_BLOCKED_REPLY)

    def test_actions_allowed_when_on(self):
        self.enable()
        with patch.object(self.handler, "_volume", return_value=("Volume up.", True)) as fn:
            result = self.handler.handle("volume up")
        fn.assert_called_once()
        self.assertTrue(result.success)
        self.assertEqual(result.action, "volume")

        with patch.object(self.handler, "_brightness", return_value=("Brightness is now 60%.", True)) as fn:
            result = self.handler.handle("set brightness to 60")
        fn.assert_called_once()
        self.assertTrue(result.success)

        with patch.object(self.handler, "_open_app", return_value=("Opening Brave.", True)) as fn:
            result = self.handler.handle("open brave")
        fn.assert_called_once()
        self.assertEqual(result.action, "open_app")

        with patch.object(self.handler, "_type_text", return_value=("Typed 5 characters.", True)) as fn:
            result = self.handler.handle("type hello")
        fn.assert_called_once_with("hello")
        self.assertEqual(result.action, "type")

        with patch.object(self.handler, "_click", return_value=("Left clicked.", True)) as fn:
            result = self.handler.handle("click")
        fn.assert_called_once_with("left")
        self.assertEqual(result.action, "click")

        with patch.object(self.handler, "_press_keys", return_value=("Pressed enter.", True)) as fn:
            result = self.handler.handle("press enter")
        fn.assert_called_once()
        self.assertEqual(result.action, "keys")

        with patch.object(self.handler, "_screenshot", return_value=("Screenshot saved.", True)) as fn:
            result = self.handler.handle("take a screenshot")
        fn.assert_called_once()
        self.assertEqual(result.action, "screenshot")


class DangerousConfirmTests(PCControlBase):
    def setUp(self):
        super().setUp()
        self.enable()

    def test_shutdown_requires_confirmation_and_runs_only_on_yes(self):
        first = self.handler.handle("shut down the pc")
        self.assertEqual(first.action, "shutdown_pc_confirm")
        with patch.object(self.handler, "_shutdown_pc", return_value=("Shutting down the PC.", True)) as action:
            cancelled = self.handler.handle("no")
            action.assert_not_called()
        self.assertEqual(cancelled.action, "shutdown_pc_cancelled")

        self.handler.handle("shut down the pc")
        with patch.object(self.handler, "_shutdown_pc", return_value=("Shutting down the PC.", True)) as action:
            result = self.handler.handle("confirm shutdown")
        action.assert_called_once()
        self.assertEqual(result.action, "shutdown_pc")
        self.assertTrue(result.success)

    def test_restart_requires_confirmation(self):
        first = self.handler.handle("restart the pc")
        self.assertEqual(first.action, "restart_pc_confirm")
        with patch.object(self.handler, "_restart_pc", return_value=("Restarting the PC.", True)) as action:
            self.handler.handle("no")
            action.assert_not_called()
        self.handler.handle("restart the pc")
        with patch.object(self.handler, "_restart_pc", return_value=("Restarting the PC.", True)) as action:
            result = self.handler.handle("confirm restart")
        action.assert_called_once()
        self.assertEqual(result.action, "restart_pc")

    def test_close_app_is_safe_and_runs_without_confirmation(self):
        with patch.object(self.handler, "_close_app", return_value=("Closed Brave.", True)) as action:
            result = self.handler.handle("close brave")
        action.assert_called_once_with("brave")
        self.assertEqual(result.action, "close_app")
        self.assertTrue(result.success)

    def test_delete_requires_confirmation(self):
        first = self.handler.handle("delete notes.txt")
        self.assertEqual(first.action, "delete_confirm")
        with patch.object(self.handler, "_delete_target", return_value=("deleted", True)) as action:
            cancelled = self.handler.handle("cancel")
            action.assert_not_called()
        self.assertEqual(cancelled.action, "delete_cancelled")
        self.handler.handle("delete notes.txt")
        with patch.object(self.handler, "_delete_target", return_value=("ok", True)) as action:
            result = self.handler.handle("yes")
        action.assert_called_once_with("notes.txt")
        self.assertEqual(result.action, "delete")

    def test_turning_control_off_after_prompt_blocks_confirmed_action(self):
        self.handler.handle("hibernate pc")
        control_state.set_enabled(False, "test")
        with patch.object(self.handler, "_sleep_pc") as action:
            blocked = self.handler.handle("confirm hibernate")
        action.assert_not_called()
        self.assertEqual(blocked.message, CONTROL_BLOCKED_REPLY)

    def test_confirmed_action_blocked_if_control_switched_off_externally(self):
        self.handler.handle("delete notes.txt")
        control_state.set_enabled(False, "gui")
        with patch.object(self.handler, "_delete_target") as action:
            with self.assertLogs("local_commands", level="WARNING") as logs:
                result = self.handler.handle("yes")
        action.assert_not_called()
        self.assertEqual(result.message, CONTROL_BLOCKED_REPLY)
        self.assertTrue(any("CONTROL_BLOCKED action=delete" in line for line in logs.output))


class StartupAndScreenPeekTests(PCControlBase):
    def test_startup_resets_enabled_state_to_off(self):
        control_state.set_enabled(True, "voice")
        self.assertTrue(control_state.is_enabled())
        state = control_state.reset_on_startup()
        self.assertFalse(state["enabled"])
        self.assertEqual(state["changed_by"], "ui")
        self.assertFalse(control_state.is_enabled())
        disk = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(disk["enabled"], False)
        self.assertEqual(disk["changed_by"], "ui")

    def test_assistant_startup_calls_reset(self):
        instance = object.__new__(assistant.EllieAssistant)
        instance._sync_voice_hud = Mock(side_effect=RuntimeError("stop after reset"))
        with patch.object(control_state, "reset_on_startup") as reset:
            with self.assertRaises(RuntimeError):
                instance._startup()
        reset.assert_called_once()

    def test_screen_peek_comment_never_triggers_actions(self):
        instance = object.__new__(assistant.EllieAssistant)
        instance._shutdown = threading.Event()
        instance._gen_lock = threading.Lock()
        instance._generation = 1
        instance.screen_awareness = SimpleNamespace(enabled=True, report_error=Mock())
        instance._is_screen_peek_busy = lambda: False
        instance.hud = Mock()
        instance.chat = SimpleNamespace(
            chat=Mock(return_value="Shutting down the PC now. Close brave. Say yes.")
        )
        instance._log_chat_exchange = Mock()
        instance._show_mood_art = Mock()
        instance._speak_reply = Mock()
        instance.command_handler = Mock()

        with patch("builtins.print"):
            instance._handle_screen_observation(1, "screen mentions shutdown", "Desktop", False)

        instance.command_handler.handle.assert_not_called()
        instance._speak_reply.assert_called_once()


if __name__ == "__main__":
    unittest.main()
