import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import assistant
import kali_bridge
from local_commands import CommandResult


class KaliBridgeBase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.log_path = Path(self.temp_dir.name) / "action_log.jsonl"
        self.prev_log = kali_bridge.ACTION_LOG_PATH
        kali_bridge.ACTION_LOG_PATH = self.log_path

    def tearDown(self):
        kali_bridge.ACTION_LOG_PATH = self.prev_log
        self.temp_dir.cleanup()

    def log_entries(self):
        if not self.log_path.exists():
            return []
        return [
            json.loads(line)
            for line in self.log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]


class DetectKaliTests(KaliBridgeBase):
    def test_detects_kali_listing_and_echo_ok(self):
        listing = "  NAME            STATE           VERSION\r\n* kali-linux      Running         2\r\n".encode(
            "utf-16-le"
        )
        calls = [
            SimpleNamespace(returncode=0, stdout=listing, stderr=b""),
            SimpleNamespace(returncode=0, stdout=b"ok\n", stderr=b""),
        ]
        with patch.object(kali_bridge.subprocess, "run", side_effect=calls) as run:
            self.assertTrue(kali_bridge.detect_kali())
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[0].args[0], ["wsl", "-l", "-v"])
        self.assertIn("kali-linux", run.call_args_list[1].args[0])
        self.assertEqual(
            run.call_args_list[1].args[0][-3:], ["--", "echo", "ok"]
        )

    def test_missing_kali_distro_returns_false(self):
        listing = b"  NAME STATE VERSION\r\n  Ubuntu Stopped 2\r\n"
        with patch.object(
            kali_bridge.subprocess,
            "run",
            return_value=SimpleNamespace(returncode=0, stdout=listing, stderr=b""),
        ) as run:
            self.assertFalse(kali_bridge.detect_kali())
        self.assertEqual(run.call_count, 1)

    def test_failed_probe_returns_false(self):
        listing = b"  NAME STATE VERSION\r\n* kali-linux Running 2\r\n"
        calls = [
            SimpleNamespace(returncode=0, stdout=listing, stderr=b""),
            SimpleNamespace(returncode=1, stdout=b"", stderr=b"error"),
        ]
        with patch.object(kali_bridge.subprocess, "run", side_effect=calls):
            self.assertFalse(kali_bridge.detect_kali())

    def test_wsl_not_installed_returns_false(self):
        with patch.object(
            kali_bridge.subprocess, "run", side_effect=FileNotFoundError("wsl")
        ):
            self.assertFalse(kali_bridge.detect_kali())

    def test_listing_timeout_returns_false(self):
        with patch.object(
            kali_bridge.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(["wsl"], 5),
        ):
            self.assertFalse(kali_bridge.detect_kali())

    def test_listing_bad_returncode_returns_false(self):
        with patch.object(
            kali_bridge.subprocess,
            "run",
            return_value=SimpleNamespace(returncode=1, stdout=b"", stderr=b"nope"),
        ):
            self.assertFalse(kali_bridge.detect_kali())


class RunCommandTests(KaliBridgeBase):
    def test_confirm_tier_previews_without_executing(self):
        with (
            patch.object(kali_bridge, "detect_kali") as detect,
            patch.object(kali_bridge.subprocess, "run") as run,
        ):
            result = kali_bridge.run_command(
                "nmap -sV 127.0.0.1", "confirm", "127.0.0.1"
            )
        detect.assert_not_called()
        run.assert_not_called()
        self.assertFalse(result["executed"])
        self.assertTrue(result["requires_confirmation"])
        self.assertEqual(
            result["preview"],
            "I can run: nmap -sV 127.0.0.1. Say yes or 'confirm run' to execute, "
            "or no to cancel.",
        )
        entries = self.log_entries()
        self.assertEqual(entries[-1]["result"], "confirm_pending")
        self.assertEqual(entries[-1]["command"], "nmap -sV 127.0.0.1")

    def test_confirm_tier_executes_when_confirmed(self):
        with (
            patch.object(kali_bridge, "detect_kali", return_value=True),
            patch.object(
                kali_bridge.subprocess,
                "run",
                return_value=SimpleNamespace(returncode=0, stdout=b"22/tcp open\n", stderr=b""),
            ) as run,
        ):
            result = kali_bridge.run_command(
                "nmap -sV 127.0.0.1", "confirm", "127.0.0.1", confirmed=True
            )
        run.assert_called_once()
        self.assertTrue(result["executed"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["stdout"], "22/tcp open\n")
        self.assertEqual(
            run.call_args.args[0],
            ["wsl", "-d", "kali-linux", "--", "bash", "-lc", "nmap -sV 127.0.0.1"],
        )
        self.assertEqual(run.call_args.kwargs["timeout"], 30)

    def test_safe_tier_runs_via_wsl_kali_bash(self):
        with (
            patch.object(kali_bridge, "detect_kali", return_value=True),
            patch.object(
                kali_bridge.subprocess,
                "run",
                return_value=SimpleNamespace(returncode=0, stdout=b"1: lo\n", stderr=b""),
            ) as run,
        ):
            result = kali_bridge.run_command("ip addr", "safe", "", timeout=12)
        run.assert_called_once_with(
            ["wsl", "-d", "kali-linux", "--", "bash", "-lc", "ip addr"],
            capture_output=True,
            timeout=12,
        )
        self.assertTrue(result["executed"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["returncode"], 0)
        self.assertEqual(result["stdout"], "1: lo\n")
        self.assertEqual(result["stderr"], "")
        entries = self.log_entries()
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry["action"], "kali_command")
        self.assertEqual(entry["command"], "ip addr")
        self.assertEqual(entry["tier"], "safe")
        self.assertEqual(entry["result"], "ok")
        self.assertEqual(entry["returncode"], 0)
        self.assertEqual(entry["stdout"], "1: lo\n")

    def test_nonzero_exit_captures_stderr_and_logs_failure(self):
        with (
            patch.object(kali_bridge, "detect_kali", return_value=True),
            patch.object(
                kali_bridge.subprocess,
                "run",
                return_value=SimpleNamespace(returncode=2, stdout=b"", stderr=b"boom\n"),
            ),
        ):
            result = kali_bridge.run_command("ip route", "safe", "")
        self.assertTrue(result["executed"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["returncode"], 2)
        self.assertEqual(result["stderr"], "boom\n")
        entry = self.log_entries()[-1]
        self.assertEqual(entry["result"], "failed")
        self.assertEqual(entry["returncode"], 2)
        self.assertEqual(entry["stderr"], "boom\n")

    def test_dangerous_command_blocked_even_when_confirmed(self):
        with (
            patch.object(kali_bridge, "detect_kali") as detect,
            patch.object(kali_bridge.subprocess, "run") as run,
        ):
            result = kali_bridge.run_command("rm -rf /", "safe", "", confirmed=True)
            tier_result = kali_bridge.run_command("ip addr", "dangerous", confirmed=True)
        detect.assert_not_called()
        run.assert_not_called()
        self.assertFalse(result["executed"])
        self.assertFalse(result["allowed"])
        self.assertIn("blocked", result["reason"])
        self.assertFalse(tier_result["executed"])
        self.assertFalse(tier_result["allowed"])
        self.assertEqual(self.log_entries()[-1]["result"], "blocked")

    def test_unknown_tier_is_refused(self):
        with patch.object(kali_bridge.subprocess, "run") as run:
            result = kali_bridge.run_command("ip addr", "yolo")
        run.assert_not_called()
        self.assertFalse(result["executed"])
        self.assertFalse(result["allowed"])
        self.assertIn("unknown tier", result["reason"])

    def test_empty_command_is_refused(self):
        with patch.object(kali_bridge.subprocess, "run") as run:
            result = kali_bridge.run_command("", "safe")
        run.assert_not_called()
        self.assertFalse(result["executed"])
        self.assertFalse(result["allowed"])
        self.assertEqual(result["reason"], "no command given")

    def test_unavailable_kali_reports_reason(self):
        with (
            patch.object(kali_bridge, "detect_kali", return_value=False),
            patch.object(kali_bridge.subprocess, "run") as run,
        ):
            result = kali_bridge.run_command("ip addr", "safe")
        run.assert_not_called()
        self.assertFalse(result["executed"])
        self.assertFalse(result["ok"])
        self.assertIn("not available", result["reason"])
        self.assertEqual(self.log_entries()[-1]["result"], "unavailable")

    def test_timeout_captures_partial_output(self):
        timeout_exc = subprocess.TimeoutExpired(
            ["wsl"], 5, output=b"partial out", stderr=b"partial err"
        )
        with (
            patch.object(kali_bridge, "detect_kali", return_value=True),
            patch.object(kali_bridge.subprocess, "run", side_effect=timeout_exc),
        ):
            result = kali_bridge.run_command("ping -c 4 10.0.0.1", "safe", timeout=5)
        self.assertTrue(result["executed"])
        self.assertTrue(result["timed_out"])
        self.assertFalse(result["ok"])
        self.assertIsNone(result["returncode"])
        self.assertEqual(result["stdout"], "partial out")
        self.assertEqual(result["stderr"], "partial err")
        entry = self.log_entries()[-1]
        self.assertEqual(entry["result"], "timeout")
        self.assertTrue(entry["timed_out"])

    def test_os_error_starting_wsl_is_reported(self):
        with (
            patch.object(kali_bridge, "detect_kali", return_value=True),
            patch.object(
                kali_bridge.subprocess, "run", side_effect=OSError("wsl exploded")
            ),
        ):
            result = kali_bridge.run_command("ip addr", "safe")
        self.assertFalse(result["executed"])
        self.assertFalse(result["ok"])
        self.assertIn("wsl exploded", result["reason"])
        self.assertEqual(self.log_entries()[-1]["result"], "error")


class AssistantKaliIntegrationTests(KaliBridgeBase):
    def make_instance(self):
        instance = object.__new__(assistant.EllieAssistant)
        instance._gen_lock = threading.Lock()
        instance._generation = 1
        instance._shutdown = threading.Event()
        instance.stt = SimpleNamespace(
            transcribe=Mock(return_value=SimpleNamespace(text=""))
        )
        instance.hud = Mock()
        instance.memory = SimpleNamespace(
            handle_command=Mock(return_value=(False, "")), record_turn=Mock()
        )
        instance.command_handler = SimpleNamespace(
            handle=Mock(return_value=CommandResult(False))
        )
        instance._log_chat_exchange = Mock()
        replies: list[str] = []
        instance._speak_reply = Mock(side_effect=lambda msg, _gen: replies.append(msg))
        instance._maybe_handle_art_praise = Mock(return_value=None)
        instance._last_local_feeling_question = False
        instance.listener = None
        instance._pending_kali_command = None
        return instance, replies

    def run_utterance(self, instance, text):
        with (
            patch.object(assistant.popup_debug, "set_context"),
            patch.object(assistant.popup_debug, "event"),
            patch.object(assistant.pc_capabilities, "log_action"),
            patch("builtins.print"),
        ):
            instance._process_utterance(1, None, typed_text=text)

    def test_safe_command_runs_and_summarizes_output(self):
        instance, replies = self.make_instance()
        fake_result = {
            "executed": True,
            "ok": True,
            "returncode": 0,
            "stdout": "1: lo: <LOOPBACK,UP> 127.0.0.1/8\n2: eth0: 192.168.1.20/24\n",
            "stderr": "",
            "timed_out": False,
            "reason": "",
            "requires_confirmation": False,
            "preview": "",
        }
        with patch.object(
            assistant.kali_bridge, "run_command", return_value=fake_result
        ) as run:
            self.run_utterance(instance, "write a command to check my ip")
        run.assert_called_once_with("ip addr", "safe", "")
        self.assertIn("ip addr", replies[-1])
        self.assertIn("127.0.0.1/8", replies[-1])
        self.assertIsNone(instance._pending_kali_command)

    def test_scan_local_network_prompts_then_confirm_run_executes(self):
        instance, replies = self.make_instance()
        fake_result = {
            "executed": True,
            "ok": True,
            "returncode": 0,
            "stdout": "22/tcp open ssh\n80/tcp open http\n",
            "stderr": "",
            "timed_out": False,
            "reason": "",
            "requires_confirmation": False,
            "preview": "",
        }
        with patch.object(
            assistant.kali_bridge, "run_command", return_value=fake_result
        ) as run:
            self.run_utterance(instance, "scan my local network")
            run.assert_not_called()
            self.assertEqual(
                replies[-1],
                "I can run: nmap -sV 127.0.0.1. Say yes or 'confirm run' to execute, "
                "or no to cancel.",
            )
            self.assertIsNotNone(instance._pending_kali_command)

            self.run_utterance(instance, "confirm run")
        run.assert_called_once_with(
            "nmap -sV 127.0.0.1", "confirm", "127.0.0.1", confirmed=True
        )
        self.assertIn("22/tcp open ssh", replies[-1])
        self.assertIsNone(instance._pending_kali_command)

    def test_yes_confirm_executes_and_no_cancels(self):
        instance, replies = self.make_instance()
        fake_result = {
            "executed": True,
            "ok": True,
            "returncode": 0,
            "stdout": "Host is up",
            "stderr": "",
            "timed_out": False,
            "reason": "",
            "requires_confirmation": False,
            "preview": "",
        }
        with patch.object(
            assistant.kali_bridge, "run_command", return_value=fake_result
        ) as run:
            self.run_utterance(instance, "scan 192.168.1.20")
            run.assert_not_called()
            self.run_utterance(instance, "yes")
        run.assert_called_once_with(
            "nmap -sV 192.168.1.20", "confirm", "192.168.1.20", confirmed=True
        )
        self.assertIn("Host is up", replies[-1])

        with patch.object(assistant.kali_bridge, "run_command") as run:
            self.run_utterance(instance, "scan 192.168.1.21")
            self.run_utterance(instance, "no")
        run.assert_not_called()
        self.assertIn("Cancelled", replies[-1])
        self.assertIsNone(instance._pending_kali_command)

    def test_never_mind_cancels_pending_before_dismiss_phrase(self):
        instance, replies = self.make_instance()
        with patch.object(assistant.kali_bridge, "run_command") as run:
            self.run_utterance(instance, "scan my local network")
            self.run_utterance(instance, "never mind")
        run.assert_not_called()
        self.assertIn("Cancelled", replies[-1])
        self.assertIsNone(instance._pending_kali_command)

    def test_pending_approval_cleared_by_unrelated_utterance(self):
        instance, _replies = self.make_instance()
        with patch.object(
            assistant.kali_bridge, "run_command", return_value={"executed": False}
        ):
            self.run_utterance(instance, "scan my local network")
            self.assertIsNotNone(instance._pending_kali_command)
            instance._maybe_handle_kali_command("what time is it")
        self.assertIsNone(instance._pending_kali_command)

    def test_dangerous_request_refused_without_running(self):
        instance, replies = self.make_instance()
        with patch.object(assistant.kali_bridge, "run_command") as run:
            self.run_utterance(instance, "write a command to run rm -rf /")
        run.assert_not_called()
        self.assertIn("won't run that", replies[-1].lower())
        self.assertIn("blocked", replies[-1].lower())
        self.assertIsNone(instance._pending_kali_command)

    def test_public_scan_target_refused_without_prompt(self):
        instance, replies = self.make_instance()
        with patch.object(assistant.kali_bridge, "run_command") as run:
            self.run_utterance(instance, "write a command to ping 8.8.8.8")
        run.assert_not_called()
        self.assertIn("can't run that", replies[-1].lower())
        self.assertIn("public", replies[-1].lower())
        self.assertIsNone(instance._pending_kali_command)

    def test_unavailable_kali_is_reported_for_safe_command(self):
        instance, replies = self.make_instance()
        with patch.object(
            assistant.kali_bridge,
            "run_command",
            return_value={
                "executed": False,
                "ok": False,
                "requires_confirmation": False,
                "reason": "WSL Kali (kali-linux) is not available",
                "preview": "",
            },
        ):
            self.run_utterance(instance, "show ip route")
        self.assertIn("not available", replies[-1])
        self.assertIn("couldn't run", replies[-1].lower())

    def test_failed_command_summary_includes_exit_code_and_stderr(self):
        instance, replies = self.make_instance()
        with patch.object(
            assistant.kali_bridge,
            "run_command",
            return_value={
                "executed": True,
                "ok": False,
                "returncode": 2,
                "stdout": "",
                "stderr": "dig: command not found",
                "timed_out": False,
                "reason": "dig: command not found",
                "requires_confirmation": False,
                "preview": "",
            },
        ):
            self.run_utterance(instance, "dig example.com")
        self.assertIn("exit code 2", replies[-1])
        self.assertIn("command not found", replies[-1])


if __name__ == "__main__":
    unittest.main()
