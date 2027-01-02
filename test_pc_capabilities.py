import ctypes
import json
import tempfile
import threading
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
    def test_refresh_apps_command_rebuilds_caches_and_reports_counts(self):
        control_state.set_enabled(False, "ui")
        counts = {
            "start_apps": {"packaged": 2},
            "start_menu_shortcuts": {"win32_exe": 3},
            "app_paths": {"win32_exe": 4},
            "path": {"win32_exe": 5},
            "shell_folders": {"shell_folder": 6},
        }
        with (
            patch.object(local_commands.app_resolver, "classify_counts", return_value=counts),
            patch.object(local_commands.app_resolver, "clear_cache") as clear,
            patch.object(self.handler.start_menu, "refresh") as refresh,
        ):
            result = self.handler.handle("refresh apps")
        clear.assert_called_once()
        refresh.assert_called_once()
        self.assertTrue(result.handled and result.success)
        self.assertEqual(result.action, "refresh_apps")
        self.assertIn("2 StartApps", result.message)
        self.assertIn("5 PATH", result.message)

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
        with patch.object(self.handler, "_kill_app", return_value=("Force-killed Notepad.", True)) as fn:
          with patch.object(
              self.handler,
              "_kill_candidates",
              return_value=("ok", "", [123], "Notepad.exe (PIDs 123)"),
          ):
            first = self.handler.handle("kill notepad")
            fn.assert_not_called()
            self.assertEqual(first.action, "kill_app_confirm")
            self.assertIn("yes", first.message.lower())
            self.assertIn("Notepad.exe", first.message)
            second = self.handler.handle("yes")
        fn.assert_called_once_with("notepad")
        self.assertTrue(second.success)
        self.assertEqual(second.action, "kill_app")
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
        with patch.object(self.handler, "_sleep_pc") as fn:
            result = self.handler.handle("hibernate pc")
        fn.assert_not_called()
        self.assertEqual(result.message, local_commands.CONTROL_BLOCKED_REPLY)
        self.assertEqual(self.entries()[-1]["result"], "blocked")
        self.assertEqual(self.entries()[-1]["action"], "hibernate_pc")

    def test_power_action_runs_gate_off_after_exact_confirm(self):
        control_state.set_enabled(False, "ui")
        with patch.object(self.handler, "_shutdown_pc", return_value=("Shutting down.", True)) as fn:
            first = self.handler.handle("shut down the pc")
            fn.assert_not_called()
            rejected = self.handler.handle("yes")
            fn.assert_not_called()
            done = self.handler.handle("confirm shutdown")
        self.assertEqual(first.action, "shutdown_pc_confirm")
        self.assertEqual(rejected.action, "shutdown_pc_confirm")
        self.assertEqual(done.action, "shutdown_pc")
        fn.assert_called_once()
        self.assertEqual(
            [e["result"] for e in self.entries()[-3:]],
            ["confirm_prompt", "confirm_rejected", "ok"],
        )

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
    def test_shell_folders_and_voice_aliases_resolve(self):
        import app_resolver

        for query, target in (
            ("recycle bin", "shell:RecycleBinFolder"),
            ("bin", "shell:RecycleBinFolder"),
            ("this pc", "shell:MyComputerFolder"),
            ("downloads", "shell:Downloads"),
            ("control panel", "shell:ControlPanelFolder"),
        ):
            resolved = app_resolver.resolve_shell_folder(query)
            self.assertIsNotNone(resolved, query)
            self.assertEqual(resolved.kind, app_resolver.SHELL, query)
            self.assertEqual(resolved.launch_target, target, query)

    def test_startapps_voice_aliases(self):
        import app_resolver

        index = StartMenuIndex(
            roots=[],
            start_apps_provider=lambda: [
                ("WhatsApp", "5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App"),
                ("Settings", "windows.immersivecontrolpanel_cw5n1h2txyewy!microsoft.windows.immersivecontrolpanel"),
            ],
        )
        for query in ("whatsapp", "whats app"):
            hit = app_resolver.resolve(query, index, include_system=False)
            self.assertIsNotNone(hit, query)
            self.assertEqual(hit.kind, app_resolver.PACKAGED)
            self.assertEqual(hit.launch_target, "shell:AppsFolder\\5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App")
        settings = app_resolver.resolve("settings", index, include_system=False)
        self.assertEqual(settings.kind, app_resolver.PACKAGED)

    def test_resolver_order_exact_startapps_wins_over_shell_map(self):
        import app_resolver

        index = StartMenuIndex(
            roots=[],
            start_apps_provider=lambda: [("Settings", "Microsoft.Windows.Settings_8wekyb3d8bbwe!App")],
        )
        hit = app_resolver.resolve("settings", index, include_system=False)
        self.assertEqual(hit.source, "start_apps")
        self.assertEqual(hit.kind, app_resolver.PACKAGED)

    def test_batch_every_startapps_entry_resolves(self):
        import app_resolver

        index = StartMenuIndex()
        total, unresolved = app_resolver.batch_test_start_apps(index)
        self.assertGreater(total, 100)
        self.assertEqual(unresolved, [])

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

    def test_open_verification_ignores_preexisting_window(self):
        resolved = self.handler.resolve_app("notepad")
        with (
            patch.object(self.handler, "_visible_windows", return_value=[(1, "Notepad", 99, "Notepad")]),
            patch.object(self.handler, "_matching_app_pids", return_value=set()),
            patch.object(local_commands.time, "monotonic", side_effect=[0.0, 0.1, 9.0]),
            patch.object(local_commands.time, "sleep"),
        ):
            message, ok = self.handler._open_verification(
                resolved, "notepad", local_commands._LAUNCH_REQUESTED, set(), before_hwnds={1}
            )
        self.assertFalse(ok)

    def test_open_app_reports_already_running_instead_of_false_success(self):
        resolved = local_commands.ResolvedApp(
            "Settings", kind="packaged", launch_target="shell:AppsFolder\\settings"
        )
        with (
            patch.object(self.handler, "resolve_app", return_value=resolved),
            patch.object(self.handler, "_matching_app_pids", return_value=set()),
            patch.object(self.handler, "_matching_windows_for", return_value=[55]),
            patch.object(self.handler, "_focus_window", return_value=False),
            patch.object(self.handler, "_launch_resolved") as launch,
        ):
            message, ok = self.handler._open_app("settings")
        launch.assert_not_called()
        self.assertTrue(ok)
        self.assertIn("already running", message.lower())

    def test_resolver_cache_expires_after_ttl(self):
        import app_resolver

        app_resolver.clear_cache()
        try:
            with patch.object(app_resolver.time, "monotonic", return_value=100.0):
                app_resolver._cache_set("demo", [1, 2])
            with patch.object(app_resolver.time, "monotonic", return_value=100.0 + app_resolver.CACHE_TTL_SECONDS + 1):
                self.assertIsNone(app_resolver._cache_get("demo"))
        finally:
            app_resolver.clear_cache()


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
    def __init__(self, pid, name, alive=True, exe=""):
        self.pid = pid
        self.info = {"name": name}
        self.alive = alive
        self.exe_path = exe
        self.children_list = []
        self.terminated = 0
        self.killed = 0

    def name(self):
        return self.info.get("name") or ""

    def exe(self):
        return self.exe_path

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

    def test_close_is_graceful_only_and_never_forces(self):
        root = _FakeProc(100, "notepad.exe", alive=True)
        child = _FakeProc(101, "notepad.exe", alive=True)
        root.children_list.append(child)
        with (
            patch.object(self.handler, "_iter_processes", return_value=[root]),
            patch.object(self.handler, "_visible_windows", return_value=[(1, "Untitled - Notepad", 100, "Notepad")]),
            patch.object(self.handler, "_post_close", return_value=True),
            patch.object(self.handler, "_is_hwnd_visible", return_value=True),
            patch.object(local_commands.time, "monotonic", side_effect=[0.0, 0.1, 0.2, 5.0]),
            patch.object(local_commands.time, "sleep"),
            patch.object(self.handler, "_force_terminate_tree") as force,
        ):
            message, ok = self.handler._close_app("notepad")
        force.assert_not_called()
        self.assertFalse(ok)
        self.assertIn("gracefully", message.lower())
        self.assertEqual(child.terminated, 0)
        self.assertEqual(root.terminated, 0)

    def test_kill_app_forces_process_tree(self):
        root = _FakeProc(100, "notepad.exe", alive=True)
        child = _FakeProc(101, "notepad.exe", alive=True)
        root.children_list.append(child)
        with (
            patch.object(self.handler, "_iter_processes", return_value=[root]),
            patch.object(self.handler, "_visible_windows", return_value=[]),
            patch.object(local_commands.psutil, "Process", return_value=root),
        ):
            message, ok = self.handler._kill_app("notepad")
        self.assertTrue(ok)
        self.assertIn("force-killed", message.lower())
        self.assertEqual(child.terminated, 1)
        self.assertEqual(root.terminated, 1)

    def test_kill_candidates_ambiguous_refuses_multiple_names(self):
        root = _FakeProc(100, "code.exe", alive=True)
        names = {100: "code.exe", 101: "runner.exe"}
        with (
            patch.object(self.handler, "_iter_processes", return_value=[root]),
            patch.object(
                self.handler,
                "_visible_windows",
                return_value=[(1, "Visual Studio Code - Runner", 101, "X")],
            ),
            patch.object(
                local_commands.psutil,
                "Process",
                side_effect=lambda pid: SimpleNamespace(
                    name=lambda: names.get(pid, "x.exe"),
                    parents=lambda: [],
                ),
            ),
        ):
            status, message, pids, summary = self.handler._kill_candidates("code")
        self.assertEqual(status, "ambiguous")
        self.assertEqual(pids, [])
        self.assertIn("code.exe", summary.lower())
        self.assertIn("runner.exe", summary.lower())
        self.assertIn("multiple", message.lower())


class MatchingWindowsTests(CapabilityBase):
    def test_partial_token_title_does_not_match_unrelated_window(self):
        resolved = local_commands.ResolvedApp(
            "Visual Studio Code", common=local_commands.COMMON_APPS["vscode"]
        )
        proc = _FakeProc(101, "runner.exe")
        with (
            patch.object(self.handler, "_iter_processes", return_value=[proc]),
            patch.object(self.handler, "_visible_windows", return_value=[(1, "Code Runner", 101, "X")]),
        ):
            self.assertEqual(self.handler._matching_windows_for(resolved, "code"), [])

    def test_exact_process_name_matches_window(self):
        resolved = local_commands.ResolvedApp(
            "Visual Studio Code", common=local_commands.COMMON_APPS["vscode"]
        )
        proc = _FakeProc(100, "code.exe")
        with (
            patch.object(self.handler, "_iter_processes", return_value=[proc]),
            patch.object(self.handler, "_visible_windows", return_value=[(1, "some title", 100, "X")]),
        ):
            self.assertEqual(self.handler._matching_windows_for(resolved, "code"), [1])

    def test_application_frame_host_window_is_ignored(self):
        resolved = local_commands.ResolvedApp("WhatsApp", kind="packaged", launch_target="shell:AppsFolder\\wa")
        proc = _FakeProc(300, "ApplicationFrameHost.exe")
        with (
            patch.object(self.handler, "_iter_processes", return_value=[proc]),
            patch.object(self.handler, "_matching_app_pids", return_value={300}),
            patch.object(self.handler, "_visible_windows", return_value=[(1, "WhatsApp", 300, "ApplicationFrameHost")]),
        ):
            self.assertEqual(self.handler._matching_windows_for(resolved, "whatsapp"), [])

    def test_generic_app_name_requires_full_token_or_known_spec(self):
        resolved = local_commands.ResolvedApp("Windows Media Player", kind="win32_exe")
        proc = _FakeProc(101, "editor.exe")
        with (
            patch.object(self.handler, "_iter_processes", return_value=[proc]),
            patch.object(self.handler, "_matching_app_pids", return_value=set()),
            patch.object(self.handler, "_visible_windows", return_value=[(1, "Media Editor", 101, "X")]),
        ):
            self.assertEqual(self.handler._matching_windows_for(resolved, "windows media player"), [])

    def test_full_phrase_title_still_matches(self):
        resolved = local_commands.ResolvedApp("Notepad", common=local_commands.COMMON_APPS["notepad"])
        proc = _FakeProc(101, "other.exe")
        with (
            patch.object(self.handler, "_iter_processes", return_value=[proc]),
            patch.object(self.handler, "_matching_app_pids", return_value=set()),
            patch.object(self.handler, "_visible_windows", return_value=[(1, "Untitled - Notepad", 101, "X")]),
        ):
            self.assertEqual(self.handler._matching_windows_for(resolved, "notepad"), [1])


class FocusExistingWindowTests(CapabilityBase):
    def test_already_running_focuses_existing_window_and_reports_it(self):
        resolved = local_commands.ResolvedApp("Settings", kind="packaged", launch_target="shell:AppsFolder\\settings")
        with (
            patch.object(self.handler, "resolve_app", return_value=resolved),
            patch.object(self.handler, "_matching_app_pids", return_value=set()),
            patch.object(self.handler, "_matching_windows_for", return_value=[55]),
            patch.object(self.handler, "_focus_window", return_value=True) as focus,
            patch.object(self.handler, "_launch_resolved") as launch,
        ):
            message, ok = self.handler._open_app("settings")
        focus.assert_called_once_with(55)
        launch.assert_not_called()
        self.assertTrue(ok)
        self.assertIn("already running", message.lower())
        self.assertIn("focused", message.lower())

    def test_focus_failure_is_reported_honestly(self):
        resolved = local_commands.ResolvedApp("Settings", kind="packaged", launch_target="shell:AppsFolder\\settings")
        with (
            patch.object(self.handler, "resolve_app", return_value=resolved),
            patch.object(self.handler, "_matching_app_pids", return_value=set()),
            patch.object(self.handler, "_matching_windows_for", return_value=[55]),
            patch.object(self.handler, "_focus_window", return_value=False),
            patch.object(self.handler, "_launch_resolved") as launch,
        ):
            message, ok = self.handler._open_app("settings")
        launch.assert_not_called()
        self.assertTrue(ok)
        self.assertIn("couldn't bring", message.lower())

    def test_multiple_windows_focus_most_recent_pid(self):
        windows = [(1, "App", 100, "X"), (2, "App", 200, "X")]
        times = {100: 10.0, 200: 50.0}
        with (
            patch.object(self.handler, "_visible_windows", return_value=windows),
            patch.object(
                local_commands.psutil,
                "Process",
                side_effect=lambda pid: SimpleNamespace(create_time=lambda: times[pid]),
            ),
        ):
            self.assertEqual(self.handler._pick_focus_hwnd([1, 2]), 2)
        resolved = local_commands.ResolvedApp("Settings", kind="packaged", launch_target="shell:AppsFolder\\settings")
        with (
            patch.object(self.handler, "resolve_app", return_value=resolved),
            patch.object(self.handler, "_matching_app_pids", return_value=set()),
            patch.object(self.handler, "_matching_windows_for", return_value=[1, 2]),
            patch.object(self.handler, "_visible_windows", return_value=windows),
            patch.object(
                local_commands.psutil,
                "Process",
                side_effect=lambda pid: SimpleNamespace(create_time=lambda: times[pid]),
            ),
            patch.object(self.handler, "_focus_window", return_value=True) as focus,
            patch.object(self.handler, "_launch_resolved") as launch,
        ):
            message, ok = self.handler._open_app("settings")
        focus.assert_called_once_with(2)
        launch.assert_not_called()
        self.assertTrue(ok)


class KillPidSnapshotTests(CapabilityBase):
    def test_kill_plan_prompt_includes_tree_and_exact_phrase(self):
        with (
            patch.object(
                self.handler,
                "_kill_candidates",
                return_value=("ok", "", [123], "Notepad.exe (PIDs 123)"),
            ),
            patch.object(self.handler, "_kill_tree_snapshot", return_value=("notepad.exe (PID 123)",)),
        ):
            first = self.handler.handle("kill notepad")
        self.assertEqual(first.action, "kill_app_confirm")
        self.assertIn("confirm kill notepad", first.message.lower())
        self.assertIn("notepad.exe (pid 123)", first.message.lower())
        self.assertEqual(self.handler._pending_kill_snapshot["pids"], (123,))

    def test_exact_confirm_kill_phrase_acts_after_unchanged_pids(self):
        with (
            patch.object(
                self.handler,
                "_kill_candidates",
                return_value=("ok", "", [123], "Notepad.exe (PIDs 123)"),
            ),
            patch.object(self.handler, "_kill_tree_snapshot", return_value=("notepad.exe (PID 123)",)),
            patch.object(self.handler, "_kill_app", return_value=("Force-killed Notepad.", True)) as fn,
        ):
            self.handler.handle("kill notepad")
            result = self.handler.handle("confirm kill notepad")
        fn.assert_called_once_with("notepad")
        self.assertTrue(result.success)

    def test_changed_pids_abort_and_reprompt_without_killing(self):
        candidates = iter(
            [
                ("ok", "", [100], "Notepad.exe (PIDs 100)"),
                ("ok", "", [100, 200], "Notepad.exe (PIDs 100, 200)"),
                ("ok", "", [100, 200], "Notepad.exe (PIDs 100, 200)"),
            ]
        )
        with (
            patch.object(self.handler, "_kill_candidates", side_effect=lambda _t: next(candidates)),
            patch.object(self.handler, "_kill_tree_snapshot", return_value=("notepad.exe (PID 100)",)),
            patch.object(self.handler, "_kill_app", return_value=("Force-killed Notepad.", True)) as fn,
        ):
            self.handler.handle("kill notepad")
            second = self.handler.handle("yes")
            fn.assert_not_called()
            self.assertEqual(second.action, "kill_app_confirm")
            self.assertIn("changed", second.message.lower())
            self.assertIn("nothing was killed", second.message.lower())
            self.assertIn("confirm kill notepad", second.message.lower())
            self.assertEqual(self.handler._pending_kill_snapshot["pids"], (100, 200))
            third = self.handler.handle("confirm kill notepad")
        fn.assert_called_once_with("notepad")
        self.assertTrue(third.success)


class StartAppsDedupTests(unittest.TestCase):
    def test_local_start_apps_uses_resolver_cache(self):
        with patch.object(
            local_commands.app_resolver,
            "query_start_apps",
            return_value=[("Notepad", "notepad.exe")],
        ) as provider:
            result = local_commands._query_start_apps()
        provider.assert_called_once_with()
        self.assertEqual(result, [("Notepad", "notepad.exe")])


class AppIdProcessMappingTests(CapabilityBase):
    def test_win32_app_id_maps_to_exact_process(self):
        resolved = local_commands.ResolvedApp(
            "Some Alias",
            shortcut=ShortcutEntry(
                "Some Alias", "some alias", "somealias", None, "start_apps", "notepad.exe"
            ),
            kind="win32_exe",
        )
        proc = _FakeProc(100, "notepad.exe")
        with patch.object(self.handler, "_iter_processes", return_value=[proc]):
            pids = self.handler._matching_app_pids(resolved, "some alias")
        self.assertEqual(pids, {100})
        self.assertFalse(self.handler._last_pid_match_heuristic)

    def test_known_aumid_maps_to_real_process_name(self):
        resolved = local_commands.ResolvedApp(
            "Calculator",
            shortcut=ShortcutEntry(
                "Calculator", "calculator", "calculator", None, "start_apps",
                "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App",
            ),
            kind="packaged",
        )
        proc = _FakeProc(101, "CalculatorApp.exe")
        with patch.object(self.handler, "_iter_processes", return_value=[proc]):
            pids = self.handler._matching_app_pids(resolved, "calculator")
            self.assertTrue(self.handler._process_mapping_available(resolved))
        self.assertEqual(pids, {101})

    def test_packaged_aumid_matches_process_by_exe_path(self):
        resolved = local_commands.ResolvedApp(
            "Sample",
            shortcut=ShortcutEntry(
                "Sample", "sample", "sample", None, "start_apps",
                "Contoso.Sample_cv1g1gvanyjgm!App",
            ),
            kind="packaged",
        )
        proc = _FakeProc(
            102,
            "Sample.exe",
            exe=r"C:\Program Files\WindowsApps\Contoso.Sample_1.0.0.0_x64__cv1g1gvanyjgm\Sample.exe",
        )
        with patch.object(self.handler, "_iter_processes", return_value=[proc]):
            pids = self.handler._matching_app_pids(resolved, "sample")
        self.assertEqual(pids, {102})

    def test_unmapped_app_falls_back_to_exact_stem_heuristic(self):
        resolved = local_commands.ResolvedApp("Widget", kind="win32_exe")
        proc = _FakeProc(103, "widget.exe")
        with patch.object(self.handler, "_iter_processes", return_value=[proc]):
            pids = self.handler._matching_app_pids(resolved, "widget")
        self.assertEqual(pids, {103})
        self.assertTrue(self.handler._last_pid_match_heuristic)
        self.assertIn("heuristic", self.handler._heuristic_note(resolved).lower())

    def test_verification_reports_heuristic_fallback(self):
        resolved = local_commands.ResolvedApp("Widget", kind="win32_exe")
        with (
            patch.object(self.handler, "_matching_app_pids", return_value={123}),
            patch.object(self.handler, "_visible_windows", return_value=[(10, "Widget", 123, "X")]),
        ):
            message, ok = self.handler._open_verification(
                resolved, "widget", local_commands._LAUNCH_REQUESTED, set()
            )
        self.assertTrue(ok)
        self.assertIn("Opened Widget.", message)
        self.assertIn("heuristic", message.lower())

    def test_open_reply_strips_heuristic_note_but_log_keeps_it(self):
        raw_reply = (
            "Opened Widget. Process match used the exact-name heuristic "
            "(no AppID mapping)."
        )
        with patch.object(self.handler, "_open_app", return_value=(raw_reply, True)):
            result = self.handler.handle("open widget")
        self.assertTrue(result.success)
        self.assertEqual(result.message, "Opened Widget.")
        self.assertNotIn("heuristic", result.message.lower())
        entry = self.entries()[-1]
        self.assertEqual(entry["result"], "ok")
        self.assertIn("exact-name heuristic", entry["detail"])

    def test_open_failure_and_ambiguity_replies_unchanged(self):
        for message in (
            "I tried to open Widget, but no window appeared.",
            "I found more than one running Widget. Say the full name.",
        ):
            with self.subTest(message=message):
                with patch.object(self.handler, "_open_app", return_value=(message, False)):
                    result = self.handler.handle("open widget")
                self.assertFalse(result.success)
                self.assertEqual(result.message, message)
                self.assertEqual(self.entries()[-1]["result"], "failed")

    def test_assistant_tts_reply_strips_heuristic_note_but_action_log_keeps_it(self):
        raw_reply = (
            "Opened GitHub Copilot. Process match used the exact-name heuristic "
            "(no AppID mapping)."
        )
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
        with (
            patch.object(self.handler, "_open_app", return_value=(raw_reply, True)),
            patch.object(assistant.popup_debug, "set_context"),
            patch.object(assistant.popup_debug, "event"),
            patch("builtins.print"),
        ):
            instance._process_utterance(1, None, typed_text="open GitHub Copilot")
        instance._speak_reply.assert_called_once_with("Opened GitHub Copilot.", 1)
        instance.hud.set_reply.assert_called_once_with("Opened GitHub Copilot.")
        instance._log_chat_exchange.assert_called_once_with(
            "open GitHub Copilot", "Opened GitHub Copilot.", "typed"
        )
        entry = self.entries()[-1]
        self.assertEqual(entry["result"], "ok")
        self.assertIn("exact-name heuristic", entry["detail"])


class FocusFallbackTests(CapabilityBase):
    class _FakeUser32:
        def __init__(self, *, succeed: bool):
            self.succeed = succeed
            self.IsWindow = Mock(return_value=True)
            self.ShowWindow = Mock(return_value=True)
            self.GetForegroundWindow = Mock(return_value=999)
            self.GetWindowThreadProcessId = Mock(return_value=77)
            self.AttachThreadInput = Mock(return_value=True)
            self.AllowSetForegroundWindow = Mock(return_value=True)
            self.BringWindowToTop = Mock(return_value=True)
            self.SetForegroundWindow = Mock(
                side_effect=(lambda hwnd: self.succeed) if not succeed else (lambda hwnd: True)
            )

    def test_focus_fallback_uses_attach_thread_and_restore(self):
        user32 = SimpleNamespace(
            IsWindow=Mock(return_value=True),
            ShowWindow=Mock(return_value=True),
            GetForegroundWindow=Mock(return_value=999),
            GetWindowThreadProcessId=Mock(return_value=77),
            AttachThreadInput=Mock(return_value=True),
            AllowSetForegroundWindow=Mock(return_value=True),
            BringWindowToTop=Mock(return_value=True),
            SetForegroundWindow=Mock(side_effect=[False, True]),
        )
        kernel32 = SimpleNamespace(GetCurrentThreadId=Mock(return_value=55))
        with patch.object(
            local_commands.ctypes, "windll", SimpleNamespace(user32=user32, kernel32=kernel32)
        ):
            ok = self.handler._focus_window(123)
        self.assertTrue(ok)
        user32.AllowSetForegroundWindow.assert_called_with(0xFFFFFFFF)
        self.assertTrue(user32.AttachThreadInput.called)
        self.assertIn(((55, 77, True)), [call.args for call in user32.AttachThreadInput.call_args_list])
        self.assertIn(((55, 77, False)), [call.args for call in user32.AttachThreadInput.call_args_list])
        show_calls = [call.args for call in user32.ShowWindow.call_args_list]
        self.assertIn((123, 9), show_calls)
        self.assertIn((123, 6), show_calls)

    def test_focus_fallback_is_bounded_and_reports_failure(self):
        user32 = SimpleNamespace(
            IsWindow=Mock(return_value=True),
            ShowWindow=Mock(return_value=True),
            GetForegroundWindow=Mock(return_value=999),
            GetWindowThreadProcessId=Mock(return_value=77),
            AttachThreadInput=Mock(return_value=True),
            AllowSetForegroundWindow=Mock(return_value=True),
            BringWindowToTop=Mock(return_value=True),
            SetForegroundWindow=Mock(return_value=False),
        )
        kernel32 = SimpleNamespace(GetCurrentThreadId=Mock(return_value=55))
        with patch.object(
            local_commands.ctypes, "windll", SimpleNamespace(user32=user32, kernel32=kernel32)
        ):
            ok = self.handler._focus_window(123)
        self.assertFalse(ok)
        self.assertEqual(user32.SetForegroundWindow.call_count, 3)


class KillCandidateTighteningTests(CapabilityBase):
    def test_generic_title_tokens_do_not_pull_unrelated_process(self):
        resolved = local_commands.ResolvedApp("Media Player", kind="win32_exe")
        proc = _FakeProc(200, "other.exe")
        with (
            patch.object(self.handler, "resolve_app", return_value=resolved),
            patch.object(self.handler, "_iter_processes", return_value=[proc]),
            patch.object(self.handler, "_visible_windows", return_value=[(1, "Media Center", 200, "X")]),
        ):
            status, message, pids, summary = self.handler._kill_candidates("media")
        self.assertEqual(status, "none")
        self.assertEqual(pids, [])

    def test_single_token_title_requires_process_confirmation(self):
        resolved = local_commands.ResolvedApp("Zoom", kind="win32_exe")
        proc = _FakeProc(201, "other.exe")
        with (
            patch.object(self.handler, "resolve_app", return_value=resolved),
            patch.object(self.handler, "_iter_processes", return_value=[proc]),
            patch.object(self.handler, "_visible_windows", return_value=[(2, "Zoom Meeting", 201, "X")]),
        ):
            status, message, pids, _summary = self.handler._kill_candidates("zoom")
        self.assertEqual(status, "none")
        self.assertEqual(pids, [])

    def test_application_frame_host_window_is_ignored(self):
        resolved = local_commands.ResolvedApp("WhatsApp", kind="packaged")
        proc = _FakeProc(300, "ApplicationFrameHost.exe")
        with (
            patch.object(self.handler, "resolve_app", return_value=resolved),
            patch.object(self.handler, "_iter_processes", return_value=[proc]),
            patch.object(self.handler, "_visible_windows", return_value=[(3, "WhatsApp", 300, "ApplicationFrameHost")]),
        ):
            status, message, pids, _summary = self.handler._kill_candidates("whatsapp")
        self.assertEqual(status, "none")
        self.assertEqual(pids, [])

    def test_changed_pid_in_kill_app_rearms_pending_prompt(self):
        snapshot = {
            "target": "notepad",
            "pids": (100, 200),
            "tree": ("notepad.exe (PID 100)", "notepad.exe (PID 200)"),
        }
        self.handler._active_kill_pids = (100,)
        self.handler._active_kill_phrase = "kill notepad"
        with (
            patch.object(
                self.handler,
                "_kill_candidates",
                return_value=("ok", "", [100, 200], "Notepad.exe (PIDs 100, 200)"),
            ),
            patch.object(self.handler, "_make_kill_snapshot", return_value=snapshot),
        ):
            message, ok = self.handler._kill_app("notepad")
        self.assertFalse(ok)
        self.assertIn("confirm kill notepad", message.lower())
        self.assertIn("notepad.exe (pid 100)", message.lower())
        self.assertEqual(self.handler._pending_kill_snapshot["pids"], (100, 200))
        self.assertIsNotNone(self.handler._pending_action)


class SingleTokenTitleGuardTests(CapabilityBase):
    def test_single_token_title_only_match_is_ambiguous_not_confirmed(self):
        resolved = local_commands.ResolvedApp("Zoom", kind="win32_exe")
        proc = _FakeProc(101, "other.exe")
        with (
            patch.object(self.handler, "_iter_processes", return_value=[proc]),
            patch.object(self.handler, "_visible_windows", return_value=[(1, "Zoom Meeting", 101, "X")]),
        ):
            matches = self.handler._matching_windows_for(resolved, "zoom")
        self.assertEqual(matches, [])
        self.assertEqual(self.handler._last_window_match_ambiguous, [1])

    def test_single_token_with_process_confirmation_matches(self):
        resolved = local_commands.ResolvedApp("Zoom", kind="win32_exe")
        proc = _FakeProc(101, "zoom.exe")
        with (
            patch.object(self.handler, "_iter_processes", return_value=[proc]),
            patch.object(self.handler, "_visible_windows", return_value=[(1, "Zoom Meeting", 101, "X")]),
        ):
            matches = self.handler._matching_windows_for(resolved, "zoom")
        self.assertEqual(matches, [1])
        self.assertEqual(self.handler._last_window_match_ambiguous, [])

    def test_open_app_reports_ambiguity_without_launching(self):
        resolved = local_commands.ResolvedApp("Zoom", kind="win32_exe")

        def fake_windows(_resolved, _target):
            self.handler._last_window_match_ambiguous = [55]
            return []

        with (
            patch.object(self.handler, "resolve_app", return_value=resolved),
            patch.object(self.handler, "_matching_app_pids", return_value=set()),
            patch.object(self.handler, "_matching_windows_for", side_effect=fake_windows),
            patch.object(self.handler, "_launch_resolved") as launch,
        ):
            message, ok = self.handler._open_app("zoom")
        launch.assert_not_called()
        self.assertFalse(ok)
        self.assertIn("duplicate", message.lower())


class StartAppsRefreshCacheTests(unittest.TestCase):
    def test_clear_start_apps_cache_only_clears_startapps_keys(self):
        import app_resolver

        app_resolver.clear_cache()
        try:
            app_resolver._cache_set("_start_apps", [("Stale", "id")])
            app_resolver._cache_set("_raw_start_apps", [("Stale", "id")])
            app_resolver._cache_set("_path_apps", ["keep"])
            app_resolver.clear_start_apps_cache()
            self.assertIsNone(app_resolver._cache_get("_start_apps"))
            self.assertIsNone(app_resolver._cache_get("_raw_start_apps"))
            self.assertEqual(app_resolver._cache_get("_path_apps"), ["keep"])
        finally:
            app_resolver.clear_cache()

    def test_start_menu_refresh_clears_resolver_startapps_cache(self):
        index = StartMenuIndex(roots=[])
        index._custom_roots = False
        index._roots = []
        index._start_apps_provider = None
        with (
            patch.object(local_commands.app_resolver, "clear_start_apps_cache") as clear,
            patch.object(local_commands, "_query_start_apps", return_value=[]),
        ):
            index.refresh()
        clear.assert_called_once()


class KillFlowIntegrationTests(CapabilityBase):
    def test_process_utterance_plan_then_confirm_kill_without_mocking_kill_app(self):
        root = _FakeProc(100, "notepad.exe")

        def fake_force(_tree, _protected):
            root.alive = False
            return True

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
        replies: list[str] = []
        instance._speak_reply = Mock(side_effect=lambda msg, _gen: replies.append(msg))
        instance._maybe_handle_art_praise = Mock(return_value=None)
        instance._last_local_feeling_question = False
        instance.listener = None
        with (
            patch.object(assistant.popup_debug, "set_context"),
            patch.object(assistant.popup_debug, "event"),
            patch.object(self.handler, "_iter_processes", return_value=[root]),
            patch.object(self.handler, "_visible_windows", return_value=[]),
            patch.object(local_commands.psutil, "Process", return_value=root),
            patch.object(self.handler, "_force_terminate_tree", side_effect=fake_force) as force,
        ):
            instance._process_utterance(1, None, typed_text="kill notepad")
            self.assertIn("confirm kill notepad", replies[-1].lower())
            force.assert_not_called()
            instance._process_utterance(1, None, typed_text="confirm kill notepad")
        force.assert_called_once()
        self.assertIn("force-killed notepad", replies[-1].lower())


class OpenVerificationTighteningTests(CapabilityBase):
    def test_generic_substring_only_window_does_not_fake_success(self):
        resolved = local_commands.ResolvedApp("Media Player", kind="win32_exe")
        with (
            patch.object(self.handler, "_matching_app_pids", return_value=set()),
            patch.object(self.handler, "_aumid_pids_for", return_value=set()),
            patch.object(
                self.handler,
                "_visible_windows",
                return_value=[(10, "Multimedia Player", 900, "X")],
            ),
            patch.object(
                self.handler,
                "_resolve_window_owner",
                return_value=(900, "other.exe", False),
            ),
            patch.object(self.handler, "_process_aumid_matches", return_value=False),
            patch.object(
                local_commands.time, "monotonic", side_effect=[0.0, 9.0]
            ),
            patch.object(local_commands.time, "sleep"),
        ):
            message, ok = self.handler._open_verification(
                resolved, "media player", local_commands._LAUNCH_REQUESTED, set()
            )
        self.assertFalse(ok)
        self.assertIn("no process or window appeared", message)

    def test_single_token_unrelated_window_requires_process_confirmation(self):
        resolved = local_commands.ResolvedApp("Widget", kind="win32_exe")
        with (
            patch.object(self.handler, "_matching_app_pids", return_value=set()),
            patch.object(self.handler, "_aumid_pids_for", return_value=set()),
            patch.object(
                self.handler,
                "_visible_windows",
                return_value=[(11, "Widget Tools", 901, "X")],
            ),
            patch.object(
                self.handler,
                "_resolve_window_owner",
                return_value=(901, "other.exe", False),
            ),
            patch.object(self.handler, "_process_aumid_matches", return_value=False),
            patch.object(
                local_commands.time, "monotonic", side_effect=[0.0, 9.0]
            ),
            patch.object(local_commands.time, "sleep"),
        ):
            message, ok = self.handler._open_verification(
                resolved, "widget", local_commands._LAUNCH_REQUESTED, set()
            )
        self.assertFalse(ok)
        self.assertIn("no process or window appeared", message)

    def test_multi_token_conservative_title_fallback_still_accepted(self):
        resolved = local_commands.ResolvedApp("Note Keeper", kind="win32_exe")
        with (
            patch.object(self.handler, "_matching_app_pids", return_value=set()),
            patch.object(self.handler, "_aumid_pids_for", return_value=set()),
            patch.object(
                self.handler,
                "_visible_windows",
                return_value=[(12, "Untitled - Note Keeper", 902, "X")],
            ),
            patch.object(
                self.handler,
                "_resolve_window_owner",
                return_value=(902, "other.exe", False),
            ),
            patch.object(self.handler, "_process_aumid_matches", return_value=False),
        ):
            message, ok = self.handler._open_verification(
                resolved, "note keeper", local_commands._LAUNCH_REQUESTED, set()
            )
        self.assertTrue(ok)
        self.assertIn("Opened Note Keeper.", message)

    def test_shell_generic_substring_only_window_rejected(self):
        resolved = local_commands.ResolvedApp(
            "Media Player", kind="shell_folder", launch_target="shell:x"
        )
        with (
            patch.object(
                self.handler,
                "_visible_windows",
                return_value=[(13, "Multimedia Player", 903, "X")],
            ),
            patch.object(
                local_commands.time, "monotonic", side_effect=[0.0, 9.0]
            ),
            patch.object(local_commands.time, "sleep"),
        ):
            message, ok = self.handler._open_verification(
                resolved, "media player", local_commands._LAUNCH_REQUESTED, set()
            )
        self.assertFalse(ok)
        self.assertIn("no window appeared", message)


class Win32PrototypeTests(CapabilityBase):
    def test_focus_window_sets_explicit_prototypes_for_all_focus_calls(self):
        user32 = SimpleNamespace(
            IsWindow=Mock(return_value=True),
            ShowWindow=Mock(return_value=True),
            SetForegroundWindow=Mock(return_value=True),
            GetForegroundWindow=Mock(return_value=999),
            GetWindowThreadProcessId=Mock(return_value=77),
            AttachThreadInput=Mock(return_value=True),
            AllowSetForegroundWindow=Mock(return_value=True),
            BringWindowToTop=Mock(return_value=True),
        )
        kernel32 = SimpleNamespace(
            GetCurrentThreadId=Mock(return_value=55),
            OpenProcess=Mock(return_value=0),
            CloseHandle=Mock(return_value=True),
            GetApplicationUserModelId=Mock(return_value=5),
        )
        with patch.object(
            local_commands.ctypes,
            "windll",
            SimpleNamespace(user32=user32, kernel32=kernel32),
        ):
            self.assertTrue(self.handler._focus_window(123))
        self.assertEqual(user32.IsWindow.argtypes, [ctypes.c_void_p])
        self.assertEqual(user32.IsWindow.restype, ctypes.c_int)
        self.assertEqual(
            user32.ShowWindow.argtypes, [ctypes.c_void_p, ctypes.c_int]
        )
        self.assertEqual(
            user32.SetForegroundWindow.argtypes, [ctypes.c_void_p]
        )
        self.assertEqual(user32.GetForegroundWindow.restype, ctypes.c_void_p)
        self.assertEqual(
            user32.GetWindowThreadProcessId.argtypes,
            [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)],
        )
        self.assertEqual(user32.GetWindowThreadProcessId.restype, ctypes.c_ulong)
        self.assertEqual(
            user32.AttachThreadInput.argtypes,
            [ctypes.c_ulong, ctypes.c_ulong, ctypes.c_int],
        )
        self.assertEqual(
            user32.AllowSetForegroundWindow.argtypes, [ctypes.c_ulong]
        )
        self.assertEqual(user32.BringWindowToTop.argtypes, [ctypes.c_void_p])
        self.assertEqual(kernel32.GetCurrentThreadId.restype, ctypes.c_ulong)
        self.assertEqual(kernel32.OpenProcess.restype, ctypes.c_void_p)
        self.assertEqual(kernel32.CloseHandle.argtypes, [ctypes.c_void_p])

    def test_process_aumid_sets_kernel_prototypes_and_handles_open_failure(self):
        kernel32 = SimpleNamespace(
            OpenProcess=Mock(return_value=0),
            CloseHandle=Mock(return_value=True),
            GetApplicationUserModelId=Mock(return_value=5),
        )
        with patch.object(
            local_commands.ctypes,
            "windll",
            SimpleNamespace(kernel32=kernel32),
        ):
            self.assertEqual(self.handler._process_aumid(1234), "")
        self.assertEqual(kernel32.OpenProcess.argtypes[0], ctypes.c_ulong)
        self.assertEqual(kernel32.OpenProcess.restype, ctypes.c_void_p)
        self.assertEqual(kernel32.GetApplicationUserModelId.restype, ctypes.c_long)


class UwpApplicationFrameMappingTests(CapabilityBase):
    def test_afh_window_maps_to_child_process(self):
        resolved = local_commands.ResolvedApp(
            "WhatsApp",
            kind="packaged",
            shortcut=ShortcutEntry(
                "WhatsApp",
                "whatsapp",
                "whatsapp",
                None,
                "start_apps",
                "5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App",
            ),
        )
        afh = _FakeProc(300, "ApplicationFrameHost.exe")
        child = _FakeProc(500, "WhatsApp.exe")
        with (
            patch.object(self.handler, "_iter_processes", return_value=[afh, child]),
            patch.object(self.handler, "_matching_app_pids", return_value={500}),
            patch.object(
                self.handler,
                "_visible_windows",
                return_value=[(7, "WhatsApp", 300, "ApplicationFrameHost")],
            ),
            patch.object(
                self.handler, "_application_frame_child_pid", return_value=500
            ),
            patch.object(self.handler, "_process_aumid_matches", return_value=False),
        ):
            matches = self.handler._matching_windows_for(resolved, "whatsapp")
        self.assertEqual(matches, [7])
        self.assertEqual(self.handler._last_window_match_ambiguous, [])

    def test_afh_unresolved_child_is_ambiguous_not_matched(self):
        resolved = local_commands.ResolvedApp("SampleApp", kind="packaged")
        afh = _FakeProc(300, "ApplicationFrameHost.exe")
        with (
            patch.object(self.handler, "_iter_processes", return_value=[afh]),
            patch.object(self.handler, "_matching_app_pids", return_value=set()),
            patch.object(
                self.handler,
                "_visible_windows",
                return_value=[(8, "SampleApp", 300, "ApplicationFrameHost")],
            ),
            patch.object(
                self.handler, "_application_frame_child_pid", return_value=None
            ),
            patch.object(self.handler, "_process_aumid_matches", return_value=False),
        ):
            matches = self.handler._matching_windows_for(resolved, "sampleapp")
        self.assertEqual(matches, [])
        self.assertEqual(self.handler._last_window_match_ambiguous, [8])

    def test_afh_child_aumid_lookup_matches_real_app(self):
        resolved = local_commands.ResolvedApp(
            "Sample App",
            kind="packaged",
            shortcut=ShortcutEntry(
                "Sample App",
                "sample app",
                "sampleapp",
                None,
                "start_apps",
                "Contoso.Sample_cv1g1gvanyjgm!App",
            ),
        )
        afh = _FakeProc(300, "ApplicationFrameHost.exe")
        child = _FakeProc(501, "weird.exe")
        with (
            patch.object(self.handler, "_iter_processes", return_value=[afh, child]),
            patch.object(self.handler, "_matching_app_pids", return_value=set()),
            patch.object(
                self.handler,
                "_visible_windows",
                return_value=[(9, "Sample App", 300, "ApplicationFrameHost")],
            ),
            patch.object(
                self.handler, "_application_frame_child_pid", return_value=501
            ),
            patch.object(
                self.handler,
                "_process_aumid_matches",
                side_effect=lambda pid, _r: pid == 501,
            ),
        ):
            matches = self.handler._matching_windows_for(resolved, "sample app")
        self.assertEqual(matches, [9])

    def test_process_aumid_matches_package_family(self):
        resolved = local_commands.ResolvedApp(
            "Sample",
            kind="packaged",
            shortcut=ShortcutEntry(
                "Sample",
                "sample",
                "sample",
                None,
                "start_apps",
                "Contoso.Sample_cv1g1gvanyjgm!App",
            ),
        )
        with patch.object(
            self.handler,
            "_process_aumid",
            return_value="contoso.sample_cv1g1gvanyjgm!other",
        ):
            self.assertTrue(self.handler._process_aumid_matches(501, resolved))
        with patch.object(
            self.handler, "_process_aumid", return_value="other.package_x!App"
        ):
            self.assertFalse(self.handler._process_aumid_matches(501, resolved))

    def test_kill_candidates_uses_afh_child_process_not_host(self):
        resolved = local_commands.ResolvedApp(
            "Notepad",
            kind="packaged",
            shortcut=ShortcutEntry(
                "Notepad",
                "notepad",
                "notepad",
                None,
                "start_apps",
                "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App",
            ),
        )
        afh = _FakeProc(300, "ApplicationFrameHost.exe")
        child_proc = SimpleNamespace(
            name=lambda: "notepad.exe",
            parents=lambda: [],
            children=lambda recursive=True: [],
        )

        def fake_process(pid):
            if int(pid) == 500:
                return child_proc
            raise RuntimeError("not found")

        with (
            patch.object(self.handler, "resolve_app", return_value=resolved),
            patch.object(self.handler, "_iter_processes", return_value=[afh]),
            patch.object(
                self.handler,
                "_visible_windows",
                return_value=[(9, "Untitled - Notepad", 300, "ApplicationFrameHost")],
            ),
            patch.object(
                self.handler, "_application_frame_child_pid", return_value=500
            ),
            patch.object(local_commands.psutil, "Process", side_effect=fake_process),
        ):
            status, _message, pids, summary = self.handler._kill_candidates("notepad")
        self.assertEqual(status, "ok")
        self.assertEqual(pids, [500])
        self.assertNotIn(300, pids)
        self.assertIn("notepad.exe", summary.lower())


class AumidMetadataTests(CapabilityBase):
    def test_package_manifest_metadata_fills_aumid_process_mapping(self):
        self.handler._appid_process_cache.clear()
        with patch.object(
            self.handler,
            "_package_manifest_process_names",
            return_value=("contoso.exe",),
        ) as manifest:
            names = self.handler._app_id_process_names("Contoso.Sample_abc!App")
        manifest.assert_called_once_with("Contoso.Sample_abc!App")
        self.assertEqual(names, ("contoso.exe",))

    def test_hardcoded_aumid_table_remains_fallback(self):
        self.handler._appid_process_cache.clear()
        with patch.object(
            self.handler, "_package_manifest_process_names", return_value=()
        ):
            names = self.handler._app_id_process_names(
                "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"
            )
        self.assertIn("calculatorapp.exe", names)

    def test_real_manifest_lookup_is_safe_for_unknown_package(self):
        names = self.handler._package_manifest_process_names(
            "Nonexistent.Package_0000000000000!App"
        )
        self.assertIsInstance(names, tuple)


class GenericKillPhraseOnlyTests(CapabilityBase):
    def test_known_generic_spec_full_token_title_does_not_qualify_for_kill(self):
        spec = local_commands.AppSpec(
            key="media",
            display_name="Media Player",
            aliases=("media player",),
            process_patterns=("mediaplayer.exe",),
        )
        resolved = local_commands.ResolvedApp("Media Player", common=spec)
        proc = _FakeProc(210, "other.exe")
        with (
            patch.object(self.handler, "resolve_app", return_value=resolved),
            patch.object(self.handler, "_iter_processes", return_value=[proc]),
            patch.object(
                self.handler,
                "_visible_windows",
                return_value=[(4, "Player of Media Center", 210, "X")],
            ),
        ):
            status, _message, pids, _summary = self.handler._kill_candidates(
                "media player"
            )
        self.assertEqual(status, "none")
        self.assertEqual(pids, [])

    def test_known_generic_spec_phrase_title_qualifies_for_kill(self):
        spec = local_commands.AppSpec(
            key="media",
            display_name="Media Player",
            aliases=("media player",),
            process_patterns=("mediaplayer.exe",),
        )
        resolved = local_commands.ResolvedApp("Media Player", common=spec)
        proc = _FakeProc(211, "other.exe")
        with (
            patch.object(self.handler, "resolve_app", return_value=resolved),
            patch.object(self.handler, "_iter_processes", return_value=[proc]),
            patch.object(
                self.handler,
                "_visible_windows",
                return_value=[(5, "Media Player", 211, "X")],
            ),
        ):
            status, _message, pids, _summary = self.handler._kill_candidates(
                "media player"
            )
        self.assertEqual(status, "ok")
        self.assertEqual(pids, [211])


class AmbiguousCandidateListingTests(CapabilityBase):
    def test_ambiguity_response_lists_truncated_titles_max_three(self):
        resolved = local_commands.ResolvedApp("Zoom", kind="win32_exe")

        def fake_windows(_resolved, _target):
            self.handler._last_window_match_ambiguous = [55, 56, 57, 58]
            return []

        long_title = "A" * 90
        with (
            patch.object(self.handler, "resolve_app", return_value=resolved),
            patch.object(self.handler, "_matching_app_pids", return_value=set()),
            patch.object(
                self.handler, "_matching_windows_for", side_effect=fake_windows
            ),
            patch.object(
                self.handler,
                "_visible_windows",
                return_value=[
                    (55, "Zoom One", 1, "X"),
                    (56, long_title, 2, "X"),
                    (57, "Zoom Three", 3, "X"),
                    (58, "Zoom Four", 4, "X"),
                ],
            ),
            patch.object(self.handler, "_launch_resolved") as launch,
        ):
            message, ok = self.handler._open_app("zoom")
        launch.assert_not_called()
        self.assertFalse(ok)
        self.assertIn("duplicate", message.lower())
        self.assertIn("Zoom One", message)
        self.assertIn("...", message)
        self.assertIn("Zoom Three", message)
        self.assertNotIn("Zoom Four", message)


class ScopedStartAppsCacheTests(unittest.TestCase):
    def test_start_menu_refresh_can_skip_resolver_startapps_cache_clear(self):
        index = StartMenuIndex(roots=[])
        index._custom_roots = False
        index._roots = []
        index._start_apps_provider = None
        with (
            patch.object(local_commands.app_resolver, "clear_start_apps_cache") as clear,
            patch.object(local_commands, "_query_start_apps", return_value=[]),
        ):
            index.refresh(clear_start_apps_cache=False)
        clear.assert_not_called()

    def test_refresh_apps_delegates_clear_flag_to_start_menu(self):
        handler = LocalCommandHandler(start_menu=StartMenuIndex(roots=[]))
        with (
            patch.object(local_commands.app_resolver, "clear_cache") as clear_all,
            patch.object(local_commands.app_resolver, "classify_counts", return_value={}),
            patch.object(handler.start_menu, "refresh") as refresh,
        ):
            message, ok = handler._refresh_apps()
        self.assertTrue(ok)
        self.assertIn("App list refreshed", message)
        clear_all.assert_called_once()
        refresh.assert_called_once_with(clear_start_apps_cache=False)


class KillReArmIntegrationTests(CapabilityBase):
    def test_child_tree_rearm_then_confirm_without_mocking_kill_app(self):
        root = _FakeProc(100, "notepad.exe")
        child = _FakeProc(200, "notepad.exe")
        root.children_list = [child]

        def fake_process(pid):
            if int(pid) == 100:
                return root
            if int(pid) == 200:
                return child
            raise RuntimeError("not found")

        def fake_force(tree, _protected):
            for proc in tree:
                proc.alive = False
            return True

        candidates = iter(
            [
                ("ok", "", [100], "notepad.exe (PIDs 100)"),
                ("ok", "", [100], "notepad.exe (PIDs 100)"),
                ("ok", "", [100, 200], "notepad.exe (PIDs 100, 200)"),
                ("ok", "", [100, 200], "notepad.exe (PIDs 100, 200)"),
                ("ok", "", [100, 200], "notepad.exe (PIDs 100, 200)"),
            ]
        )

        def fake_candidates(_target):
            try:
                return next(candidates)
            except StopIteration:
                raise AssertionError("unexpected extra _kill_candidates call")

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
        replies: list[str] = []
        instance._speak_reply = Mock(side_effect=lambda msg, _gen: replies.append(msg))
        instance._maybe_handle_art_praise = Mock(return_value=None)
        instance._last_local_feeling_question = False
        instance.listener = None
        with (
            patch.object(assistant.popup_debug, "set_context"),
            patch.object(assistant.popup_debug, "event"),
            patch.object(
                self.handler,
                "resolve_app",
                return_value=local_commands.ResolvedApp(
                    "Notepad", common=local_commands.COMMON_APPS["notepad"]
                ),
            ),
            patch.object(
                self.handler, "_kill_candidates", side_effect=fake_candidates
            ),
            patch.object(local_commands.psutil, "Process", side_effect=fake_process),
            patch.object(
                self.handler, "_force_terminate_tree", side_effect=fake_force
            ) as force,
        ):
            instance._process_utterance(1, None, typed_text="kill notepad")
            self.assertIn("confirm kill notepad", replies[-1].lower())
            force.assert_not_called()
            instance._process_utterance(1, None, typed_text="confirm kill notepad")
            self.assertIn("processes for notepad changed", replies[-1].lower())
            self.assertIn("confirm kill notepad", replies[-1].lower())
            force.assert_not_called()
            self.assertIsNotNone(self.handler._pending_kill_snapshot)
            instance._process_utterance(1, None, typed_text="confirm kill notepad")
        force.assert_called_once()
        killed_pids = {proc.pid for proc in force.call_args.args[0]}
        self.assertEqual(killed_pids, {100, 200})
        self.assertIn("force-killed notepad", replies[-1].lower())
        self.assertFalse(root.alive)
        self.assertFalse(child.alive)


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
