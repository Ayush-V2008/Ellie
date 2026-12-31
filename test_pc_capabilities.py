import ctypes
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import assistant
import control_state
import local_commands
import pc_capabilities
from local_commands import LocalCommandHandler, ShortcutEntry, StartMenuIndex, normalize_app_name, _compact


class CapabilityBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.state_path = tmp / "control_state.json"
        self.log_path = tmp / "action_log.jsonl"
        self._patches = [
            patch.object(control_state, "STATE_PATH", self.state_path),
            patch.object(pc_capabilities, "ACTION_LOG_PATH", self.log_path),
        ]
        for patcher in self._patches:
            patcher.start()
        control_state.set_enabled(True, "test")
        self.handler = LocalCommandHandler(start_menu=StartMenuIndex(roots=[]))

    def tearDown(self):
        for patcher in reversed(self._patches):
            patcher.stop()
        self._tmp.cleanup()

    def entries(self):
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines() if line]


class RegistryShapeTests(unittest.TestCase):
    def test_registry_declares_name_phrases_tier_handler_and_confirm_text(self):
        keys = [cap.key for cap in pc_capabilities.REGISTRY]
        self.assertEqual(len(keys), len(set(keys)))
        for required in (
            "open_app", "close_app", "delete", "delete_permanent", "lock_pc",
            "shutdown_pc", "restart_pc", "sleep_pc", "hibernate_pc", "volume",
            "brightness", "screenshot", "media", "type", "click", "keys",
            "scroll", "switch_window", "open_website", "search_google",
            "search_youtube", "power_saver", "battery",
        ):
            self.assertIn(required, keys)
        for cap in pc_capabilities.REGISTRY:
            self.assertTrue(cap.name)
            self.assertTrue(cap.phrases)
            self.assertIn(cap.tier, {pc_capabilities.SAFE, pc_capabilities.CONFIRM, pc_capabilities.DANGEROUS})
            self.assertTrue(cap.handler)
            if cap.tier == pc_capabilities.SAFE:
                self.assertEqual(cap.confirm_text, "")
            else:
                self.assertTrue(cap.confirm_text)
            if cap.tier == pc_capabilities.DANGEROUS:
                self.assertTrue(cap.confirm_phrases)


class RegistryFlowTests(CapabilityBase):
    def test_safe_action_runs_immediately_and_logs_jsonl(self):
        with patch.object(self.handler, "_volume", return_value=("Volume up.", True)) as fn:
            result = self.handler.handle("volume up", source="typed")
        fn.assert_called_once()
        self.assertTrue(result.handled and result.success)
        self.assertEqual(result.action, "volume")
        entries = self.entries()
        self.assertTrue(entries)
        record = entries[-1]
        self.assertEqual(record["phrase"], "volume up")
        self.assertEqual(record["action"], "volume")
        self.assertEqual(record["tier"], "safe")
        self.assertEqual(record["result"], "ok")
        self.assertTrue(record["time"])

    def test_confirm_tier_asks_once_then_acts_on_yes(self):
        with patch.object(self.handler, "_close_app", return_value=("Closed Notepad.", True)) as fn:
            first = self.handler.handle("close notepad")
            fn.assert_not_called()
            self.assertEqual(first.action, "close_app_confirm")
            self.assertIn("yes", first.message.lower())
            second = self.handler.handle("yes")
        fn.assert_called_once_with("notepad")
        self.assertTrue(second.success)
        self.assertEqual(second.action, "close_app")
        self.assertEqual([e["result"] for e in self.entries()], ["confirm_prompt", "ok"])

    def test_dangerous_tier_rejects_generic_yes_and_requires_explicit_phrase(self):
        with patch.object(self.handler, "_shutdown_pc", return_value=("Shutting down the PC.", True)) as fn:
            first = self.handler.handle("shut down the pc")
            self.assertEqual(first.action, "shutdown_pc_confirm")
            self.assertIn("confirm shutdown", first.message.lower())
            rejected = self.handler.handle("yes")
            fn.assert_not_called()
            self.assertEqual(rejected.action, "shutdown_pc_confirm")
            done = self.handler.handle("confirm shutdown")
        fn.assert_called_once()
        self.assertEqual(done.action, "shutdown_pc")
        self.assertTrue(done.success)

    def test_dangerous_tier_also_handles_restart_and_sleep(self):
        for phrase, confirm, method in (
            ("restart the pc", "confirm restart", "_restart_pc"),
            ("restart the pc", "confirm reboot", "_restart_pc"),
            ("sleep pc", "confirm sleep", "_sleep_pc"),
        ):
            with self.subTest(phrase=phrase, confirm=confirm):
                handler = LocalCommandHandler(start_menu=StartMenuIndex(roots=[]))
                with patch.object(handler, method, return_value=("Done.", True)) as fn:
                    handler.handle(phrase)
                    handler.handle("confirm")
                    fn.assert_not_called()
                    result = handler.handle(confirm)
                fn.assert_called_once()
                self.assertTrue(result.success)

    def test_stt_near_miss_power_phrases_route_to_registry(self):
        with patch.object(self.handler, "_shutdown_pc", return_value=("Shutting down the PC.", True)) as fn:
            first = self.handler.handle("set down pc")
            self.assertEqual(first.action, "shutdown_pc_confirm")
            self.assertIn("confirm shutdown", first.message.lower())
            fn.assert_not_called()
            done = self.handler.handle("and form set down")
        fn.assert_called_once()
        self.assertEqual(done.action, "shutdown_pc")

    def test_pending_confirmation_survives_unrelated_utterance(self):
        with patch.object(self.handler, "_delete_target", return_value=("Moved.", True)) as fn:
            first = self.handler.handle("delete notes.txt")
            self.assertEqual(first.action, "delete_confirm")
            unrelated = self.handler.handle("what time is it")
            self.assertTrue(unrelated.handled)
            fn.assert_not_called()
            done = self.handler.handle("yes")
        fn.assert_called_once_with("notes.txt")
        self.assertEqual(done.action, "delete")

    def test_cancel_leaves_action_unexecuted(self):
        with patch.object(self.handler, "_delete_target") as fn:
            self.handler.handle("delete notes.txt")
            result = self.handler.handle("no")
        fn.assert_not_called()
        self.assertEqual(result.action, "delete_cancelled")
        self.assertEqual(self.entries()[-1]["result"], "cancelled")

    def test_gate_off_blocks_and_logs_blocked(self):
        control_state.set_enabled(False, "ui")
        with patch.object(self.handler, "_open_app") as fn:
            result = self.handler.handle("open notepad")
        fn.assert_not_called()
        self.assertEqual(result.message, local_commands.CONTROL_BLOCKED_REPLY)
        self.assertEqual(self.entries()[-1]["result"], "blocked")
        self.assertEqual(self.entries()[-1]["action"], "open_app")

    def test_typed_and_voice_sources_reach_same_registry_path(self):
        with patch.object(self.handler, "_volume", return_value=("Volume up.", True)) as fn:
            voice = self.handler.handle("volume up", source="voice")
            typed = self.handler.handle("volume up", source="typed")
        self.assertEqual(fn.call_count, 2)
        self.assertEqual(voice.action, typed.action)
        self.assertEqual([e["result"] for e in self.entries()], ["ok", "ok"])


class DeleteSafetyTests(CapabilityBase):
    def test_permanent_delete_is_refused_and_offers_recycle_bin(self):
        with patch.object(self.handler, "_delete_target") as fn:
            result = self.handler.handle("permanently delete notes.txt")
        fn.assert_not_called()
        self.assertFalse(result.success)
        self.assertIn("permanent", result.message.lower())
        self.assertIn("recycle bin", result.message.lower())
        self.assertEqual(result.action, "delete_permanent")

    def test_delete_confirms_then_uses_recycle_bin_only(self):
        fake_path = Mock()
        fake_path.name = "notes.txt"
        fake_path.exists.return_value = False
        with (
            patch.object(self.handler, "_resolve_user_path", return_value=fake_path),
            patch.object(self.handler, "_send_to_recycle_bin") as recycle,
        ):
            prompt = self.handler.handle("delete notes.txt")
            self.assertEqual(prompt.action, "delete_confirm")
            self.assertIn("recycle bin", prompt.message.lower())
            recycle.assert_not_called()
            result = self.handler.handle("yes")
        recycle.assert_called_once_with(fake_path)
        self.assertTrue(result.success)
        self.assertEqual(result.action, "delete")

    def test_recycle_bin_operation_sets_allowundo_flag(self):
        captured = {}

        def fake_operation(pointer):
            captured["flags"] = pointer._obj.fFlags
            return 0

        shell = Mock()
        shell.SHFileOperationW.side_effect = fake_operation
        windll = SimpleNamespace(
            kernel32=SimpleNamespace(GetDriveTypeW=Mock(return_value=3)),
            shell32=shell,
        )
        with patch.object(local_commands.ctypes, "windll", windll, create=True), \
             patch.object(local_commands.os, "name", "nt"):
            with tempfile.TemporaryDirectory() as tmp:
                target = Path(tmp) / "notes.txt"
                target.write_text("x", encoding="utf-8")
                local_commands.LocalCommandHandler._send_to_recycle_bin(target)
        self.assertTrue(captured["flags"] & 0x0040)  # FOF_ALLOWUNDO

    def test_no_permanent_delete_helpers_in_delete_path(self):
        import inspect

        source = inspect.getsource(local_commands.LocalCommandHandler._delete_target)
        source += inspect.getsource(local_commands.LocalCommandHandler._send_to_recycle_bin)
        self.assertNotIn("os.remove", source)
        self.assertNotIn("unlink", source)
        self.assertNotIn("rmtree", source)

    def test_delete_target_parses_from_desktop_suffix(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            desktop = home / "Desktop"
            target_dir = desktop / "Test Folder"
            target_dir.mkdir(parents=True)
            with patch.object(local_commands.Path, "home", return_value=home):
                resolved = self.handler._resolve_user_path("Test Folder from Desktop")
        self.assertEqual(resolved, target_dir.resolve())


class AppResolutionTests(CapabilityBase):
    def test_registry_app_entry_resolves_and_launches(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "mytool.exe"
            exe.write_bytes(b"MZ")
            entry = ShortcutEntry(
                "mytool", normalize_app_name("mytool"), _compact("mytool"),
                path=exe, source="registry",
            )
            self.handler._registry_entries_cache = [entry]
            resolved = self.handler.resolve_app("mytool")
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.source, "registry")
        self.assertEqual(resolved.shortcut.path, exe)

    def test_path_entry_resolves(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "pathtool.exe"
            exe.write_bytes(b"MZ")
            self.handler._registry_entries_cache = []
            with patch.object(local_commands.shutil, "which", return_value=str(exe)), \
                 patch.object(local_commands.os, "name", "nt"):
                resolved = self.handler.resolve_app("pathtool")
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.source, "path")

    def test_open_requires_visible_window_not_just_process(self):
        resolved = self.handler.resolve_app("notepad")
        with (
            patch.object(self.handler, "_matching_app_pids", side_effect=[{123}, {123}, set()]),
            patch.object(self.handler, "_visible_windows", return_value=[]),
            patch.object(local_commands.time, "sleep"),
        ):
            message, ok = self.handler._open_verification(
                resolved, "notepad", local_commands._LAUNCH_REQUESTED, set()
            )
        self.assertFalse(ok)
        self.assertIn("exited before opening a window", message)

        with (
            patch.object(self.handler, "_matching_app_pids", return_value={123}),
            patch.object(
                self.handler,
                "_visible_windows",
                return_value=[(10, "Untitled - Notepad", 123, "Notepad")],
            ),
        ):
            message, ok = self.handler._open_verification(
                resolved, "notepad", local_commands._LAUNCH_REQUESTED, set()
            )
        self.assertTrue(ok)
        self.assertEqual(message, "Opened Notepad.")


class ShutdownErrorTests(unittest.TestCase):
    def test_shutdown_failure_reports_exact_error_and_exit_code(self):
        failed = SimpleNamespace(returncode=5, stdout="", stderr="Access is denied.")
        with patch.object(local_commands.subprocess, "run", return_value=failed):
            message, ok = local_commands.LocalCommandHandler._shutdown_pc()
        self.assertFalse(ok)
        self.assertIn("Access is denied", message)
        self.assertIn("exit code 5", message)
        with patch.object(local_commands.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout="", stderr="")):
            message, ok = local_commands.LocalCommandHandler._shutdown_pc()
        self.assertTrue(ok)


class _FakeProc:
    def __init__(self, pid, name, alive=True):
        self.pid = pid
        self.info = {"name": name}
        self.alive = alive
        self.children_list = []
        self.terminated = 0
        self.killed = 0

    def is_running(self):
        return self.alive

    def status(self):
        return "running" if self.alive else "zombie"

    def terminate(self):
        self.terminated += 1
        self.alive = False

    def kill(self):
        self.killed += 1
        self.alive = False

    def children(self, recursive=True):
        return list(self.children_list)


class CloseAppTests(CapabilityBase):
    def test_graceful_close_returns_when_process_exits(self):
        root = _FakeProc(100, "notepad.exe", alive=True)
        child = _FakeProc(101, "notepad.exe", alive=True)
        root.children_list.append(child)

        def post_close(hwnd):
            root.alive = False
            child.alive = False
            return True

        with (
            patch.object(self.handler, "_iter_processes", return_value=[root]),
            patch.object(self.handler, "_visible_windows", return_value=[(1, "Untitled - Notepad", 100, "Notepad")]),
            patch.object(self.handler, "_post_close", side_effect=post_close) as post,
            patch.object(self.handler, "_force_terminate_tree") as force,
        ):
            message, ok = self.handler._close_app("notepad")
        post.assert_called_once_with(1)
        force.assert_not_called()
        self.assertTrue(ok)
        self.assertEqual(message, "Closed Notepad.")

    def test_force_only_after_timeout_and_targets_process_tree(self):
        root = _FakeProc(100, "notepad.exe", alive=True)
        child = _FakeProc(101, "notepad.exe", alive=True)
        root.children_list.append(child)
        order = []
        original_child_terminate = child.terminate
        original_root_terminate = root.terminate

        def child_term():
            order.append("child")
            original_child_terminate()

        def root_term():
            order.append("root")
            original_root_terminate()

        child.terminate = child_term
        root.terminate = root_term
        with (
            patch.object(self.handler, "_iter_processes", return_value=[root]),
            patch.object(self.handler, "_visible_windows", return_value=[(1, "Untitled - Notepad", 100, "Notepad")]),
            patch.object(self.handler, "_post_close", return_value=True),
            patch.object(local_commands.time, "monotonic", side_effect=[0.0, 0.1, 0.2, 5.0]),
            patch.object(local_commands.time, "sleep"),
        ):
            message, ok = self.handler._close_app("notepad")
        self.assertTrue(ok)
        self.assertIn("forcing", message.lower())
        self.assertEqual(order, ["child", "root"])
        self.assertEqual(child.terminated, 1)
        self.assertEqual(root.terminated, 1)


class VoiceSwitchChatTests(unittest.TestCase):
    def test_voice_switch_reply_is_written_to_chat_history(self):
        instance = object.__new__(assistant.EllieAssistant)
        instance.hud = Mock()
        instance.tts = SimpleNamespace(
            voice_mode="xtts", voice_locked=False, xtts_state="ready", epoch=0
        )
        instance._log_chat_exchange = Mock()
        instance._speak_reply = Mock()
        instance._handle_voice_switch_command(
            "xtts", 1, user_text="switch to xtts", source="typed"
        )
        instance._log_chat_exchange.assert_called_once_with(
            "switch to xtts", "I'm already in my real voice.", "typed"
        )


if __name__ == "__main__":
    unittest.main()
