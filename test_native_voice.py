import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import assistant
import capabilities
import config
import model_control
import tts
from prosody import ProsodyTTSPlayer
from tts import EllieVoiceUnavailable, TTSPlayer


class EllieVoiceCommandTests(unittest.TestCase):
    def test_explicit_ellie_aliases_parse_without_stealing_existing_modes(self):
        for phrase in (
            "switch to ellie voice",
            "use ellie voice",
            "ellie voice",
            "use your own voice",
            "switch to gpt sovits",
            "talk in your own voice",
        ):
            self.assertEqual(
                model_control.parse_voice_switch_command(phrase),
                "ellie_voice",
                phrase,
            )

        self.assertEqual(model_control.parse_voice_switch_command("switch to xtts"), "xtts")
        self.assertEqual(model_control.parse_voice_switch_command("switch to edge tts"), "edge")
        self.assertEqual(model_control.parse_voice_switch_command("use your real voice"), "xtts")
        self.assertIsNone(model_control.parse_voice_switch_command("tell me a story"))

    def test_capability_registry_exposes_voice_ellie(self):
        capabilities.clear_cache()
        try:
            caps = {cap.key: cap for cap in capabilities.get_capabilities(force=True)}
            self.assertIn("voice_ellie", caps)
            self.assertIsNone(caps["voice_ellie"].gate)
            self.assertEqual(caps["voice_ellie"].action, "ellie_voice")
            self.assertEqual(caps["voice_ellie"].trigger, "ellie voice")
        finally:
            capabilities.clear_cache()


class EllieVoiceSelectionTests(unittest.TestCase):
    def test_ellie_mode_selects_native_voice_and_disables_xtts_prosody(self):
        player = ProsodyTTSPlayer()
        try:
            player._xtts_enabled = True
            player._ellie_enabled = True
            self.assertEqual(player.voice_mode, "xtts")
            self.assertTrue(player._should_use_xtts())
            self.assertFalse(player._should_use_ellie_voice())

            player.set_voice_mode("ellie_voice", locked=True)
            self.assertEqual(player.voice_mode, "ellie_voice")
            self.assertTrue(player.voice_locked)
            self.assertEqual(player._ellie_previous_mode, "xtts")
            self.assertTrue(player._should_use_ellie_voice())
            self.assertFalse(player._should_use_xtts())
            self.assertFalse(player._uses_prosody())

            player.set_voice_mode("edge", locked=True)
            self.assertFalse(player._should_use_ellie_voice())
            self.assertFalse(player._should_use_xtts())

            player.set_voice_mode("ellie_voice", locked=True)
            self.assertEqual(player._ellie_previous_mode, "edge")
            self.assertTrue(player._should_use_ellie_voice())

            player.set_voice_mode("xtts", locked=False)
            self.assertTrue(player._should_use_xtts())
            self.assertFalse(player._should_use_ellie_voice())
        finally:
            player.shutdown()

    def test_failed_ellie_load_is_not_silently_retried_on_every_reply(self):
        player = object.__new__(TTSPlayer)
        player._lock = threading.RLock()
        player._closed = False
        player._vram_holders = set()
        player._ellie_enabled = True
        player._ellie_state = "failed"
        player._ellie_error = "model missing"
        player.preload_ellie_voice = Mock()

        with self.assertRaises(EllieVoiceUnavailable) as ctx:
            player._ensure_ellie_ready()
        self.assertIn("model missing", str(ctx.exception))
        player.preload_ellie_voice.assert_not_called()

    def test_missing_worker_files_leave_player_failed_without_crashing(self):
        player = TTSPlayer()
        try:
            missing = Path(tempfile.gettempdir()) / "ellie_missing_python_12345.exe"
            with patch.object(config, "ELLIE_VOICE_PYTHON", missing):
                loaded = player.load_ellie_voice_and_wait(timeout=2.0)
            self.assertFalse(loaded)
            self.assertEqual(player.ellie_voice_state, "failed")
            self.assertIn("not found", player.ellie_voice_error or "")
        finally:
            player.shutdown()

    def test_speak_falls_back_to_edge_when_ellie_is_unavailable(self):
        player = TTSPlayer()
        try:
            player._xtts_enabled = False
            player.set_voice_mode("ellie_voice", locked=True)
            player._ellie_state = "failed"
            player._ellie_error = "inference broke"

            def fake_make_audio(text, voice, path, stop_event):
                path.write_bytes(b"RIFF")
                return True

            with (
                patch.object(player, "_make_audio", side_effect=fake_make_audio) as make_audio,
                patch.object(player, "_play_file", return_value=True) as play_file,
            ):
                completed = player.speak("Hello there.")

            self.assertTrue(completed)
            self.assertEqual(player.last_stats["engine"], "edge")
            self.assertEqual(player.last_stats["ellie_error"], "inference broke")
            make_audio.assert_called_once()
            play_file.assert_called_once()
        finally:
            player.shutdown()


class EllieVoiceSwitchTests(unittest.TestCase):
    def _assistant(self, *, mode="xtts", previous="xtts"):
        instance = object.__new__(assistant.EllieAssistant)
        instance.hud = Mock()
        instance._shutdown = threading.Event()
        instance._gen_lock = threading.Lock()
        instance._generation = 1
        instance._log_chat_exchange = Mock()
        instance._speak_voice_transition_line = Mock()
        instance._start_followup = Mock()
        tts_mock = SimpleNamespace(
            voice_mode=mode,
            voice_locked=mode == "edge",
            xtts_state="ready",
            ellie_voice_state="idle",
            ellie_voice_error=None,
            epoch=0,
            stop=Mock(),
            get_vram_mib=Mock(return_value=100.0),
            unload_xtts=Mock(),
            unload_ellie_voice=Mock(),
            load_ellie_voice_and_wait=Mock(return_value=True),
            set_voice_mode=Mock(),
            _ellie_previous_mode=previous,
        )
        instance.tts = tts_mock
        return instance

    def test_already_active_ellie_reply_is_logged(self):
        instance = self._assistant(mode="ellie_voice")
        instance.tts.ellie_voice_state = "ready"
        instance._speak_reply = Mock()
        instance._handle_voice_switch_command(
            "ellie_voice", 1, user_text="use ellie voice", source="typed"
        )
        self.assertEqual(
            instance.hud.set_reply.call_args.args[0],
            "I'm already using my own voice.",
        )
        instance._log_chat_exchange.assert_called_once()
        instance._speak_reply.assert_called_once()

    def test_switch_to_ellie_success_locks_native_mode(self):
        instance = self._assistant(mode="xtts")
        instance._voice_switch_to_ellie_voice(
            1, user_text="use ellie voice", source="typed"
        )
        instance.tts.unload_xtts.assert_called_once()
        instance.tts.load_ellie_voice_and_wait.assert_called_once()
        instance.tts.set_voice_mode.assert_called_once_with("ellie_voice", locked=True)
        self.assertIn(
            "This is my own voice now",
            instance._speak_voice_transition_line.call_args.args[0],
        )
        instance._log_chat_exchange.assert_called_once()
        instance._start_followup.assert_called_once_with(1)

    def test_switch_to_ellie_failure_stays_on_previous_xtts(self):
        instance = self._assistant(mode="xtts")
        instance.tts.load_ellie_voice_and_wait.return_value = False
        instance.tts.ellie_voice_error = "checkpoint missing"
        with self.assertLogs("assistant", level="ERROR"):
            instance._voice_switch_to_ellie_voice(
                1, user_text="use ellie voice", source="typed"
            )
        instance.tts.set_voice_mode.assert_not_called()
        reply = instance._speak_voice_transition_line.call_args.args[0]
        self.assertIn("Staying on XTTS", reply)
        instance._log_chat_exchange.assert_called_once()
        instance._start_followup.assert_called_once_with(1)

    def test_failed_retry_from_ellie_restores_previous_edge_mode(self):
        instance = self._assistant(mode="ellie_voice", previous="edge")
        instance.tts.ellie_voice_state = "failed"
        instance.tts.load_ellie_voice_and_wait.return_value = False
        instance.tts.ellie_voice_error = "worker died"
        with self.assertLogs("assistant", level="ERROR"):
            instance._voice_switch_to_ellie_voice(
                1, user_text="ellie voice", source="typed"
            )
        instance.tts.set_voice_mode.assert_called_once_with("edge", locked=True)
        reply = instance._speak_voice_transition_line.call_args.args[0]
        self.assertIn("Staying on Edge", reply)

    def test_switch_to_edge_unloads_ellie_worker(self):
        instance = self._assistant(mode="ellie_voice")
        instance._sync_voice_hud = Mock()
        instance._voice_switch_to_edge(1, user_text="use edge", source="typed")
        instance.tts.unload_xtts.assert_called_once()
        instance.tts.unload_ellie_voice.assert_called_once()
        instance.tts.set_voice_mode.assert_called_once_with("edge", locked=True)

    def test_switch_to_xtts_from_ellie_unloads_ellie_before_loading(self):
        instance = self._assistant(mode="ellie_voice")
        instance._sync_voice_hud = Mock()
        instance.tts.load_xtts_and_wait = Mock(return_value=True)
        instance._voice_switch_to_xtts(1, user_text="use xtts", source="typed")
        instance.tts.unload_ellie_voice.assert_called_once()
        instance.tts.load_xtts_and_wait.assert_called_once()
        calls = instance.tts.set_voice_mode.call_args_list
        self.assertEqual(calls[0].args, ("edge",))
        self.assertEqual(calls[-1].args, ("xtts",))
        self.assertFalse(calls[-1].kwargs["locked"])

    def test_typed_voice_switches_route_through_shared_check_not_brain(self):
        for typed, expected in (
            ("ellie voice", "ellie_voice"),
            ("use xtts voice", "xtts"),
            ("switch to edge voice", "edge"),
        ):
            with self.subTest(typed=typed):
                instance = self._assistant(mode="xtts")
                instance._handle_voice_switch_command = Mock()
                instance._speak_reply = Mock()
                instance.memory = SimpleNamespace(
                    handle_command=Mock(return_value=(False, ""))
                )
                instance._maybe_handle_art_praise = Mock(return_value=None)
                instance._maybe_handle_kali_command = Mock(return_value=None)
                instance._last_local_feeling_question = False
                instance.listener = None
                with (
                    patch.object(assistant.popup_debug, "set_context"),
                    patch.object(assistant.popup_debug, "event"),
                    patch("builtins.print"),
                ):
                    instance._process_utterance(1, None, typed_text=typed)
                instance._handle_voice_switch_command.assert_called_once_with(
                    expected, 1, user_text=typed, source="typed"
                )
                instance._speak_reply.assert_not_called()


if __name__ == "__main__":
    unittest.main()
