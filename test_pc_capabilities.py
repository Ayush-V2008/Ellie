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
        with patch.object(self.handler, "_shutdown_pc") as fn:
            result = self.handler.handle("shut down the pc")
        fn.assert_not_called()
        self.assertEqual(result.message, local_commands.CONTROL_BLOCKED_REPLY)
        self.assertEqual(self.entries()[-1]["result"], "blocked")
        self.assertEqual(self.entries()[-1]["action"], "shutdown_pc")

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
            patch.object(self.handler, "_visible_windows", return_value=[(1, "Code Runner", 101, "X")]),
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
