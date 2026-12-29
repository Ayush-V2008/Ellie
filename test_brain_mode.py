import json
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import assistant
import model_control
from gemini_client import GeminiRequestError


class ModelModeTests(unittest.TestCase):
    def test_missing_config_defaults_to_gemini_and_persists_across_reload(self):
        previous_mode = model_control._mode
        try:
            with TemporaryDirectory() as temp_dir:
                config_path = Path(temp_dir) / "config.json"
                with patch.object(model_control, "CONFIG_PATH", config_path):
                    model_control._mode = None
                    self.assertEqual(model_control.get_mode(), "gemini")
                    model_control.set_mode("gemini")
                    model_control._mode = None
                    self.assertEqual(model_control.get_mode(), "gemini")
                    self.assertEqual(json.loads(config_path.read_text(encoding="utf-8"))["mode"], "gemini")
        finally:
            model_control._mode = previous_mode


class GeminiFallbackTests(unittest.TestCase):
    def test_gemini_error_is_reported_then_uses_qwen(self):
        instance = object.__new__(assistant.EllieAssistant)
        instance._gen_lock = threading.Lock()
        instance._generation = 1
        instance._shutdown = threading.Event()
        instance.stt = SimpleNamespace(
            transcribe=Mock(return_value=SimpleNamespace(text="Tell me something interesting."))
        )
        instance.hud = Mock()
        instance.command_handler = SimpleNamespace(handle=Mock(return_value=SimpleNamespace(handled=False)))
        instance.chat = SimpleNamespace(
            chat=Mock(side_effect=GeminiRequestError("Gemini API error: quota exhausted")),
            history_messages=Mock(return_value=[]),
            add_turn=Mock(),
        )
        instance.local_chat = SimpleNamespace(chat=Mock(return_value="Qwen's fallback reply."))
        instance.memory = SimpleNamespace(
            handle_command=Mock(return_value=(False, "")), record_turn=Mock()
        )
        instance._speak_reply = Mock()

        with (
            patch.object(assistant.model_control, "get_mode", return_value="gemini"),
            patch.object(assistant.model_control, "is_online") as is_online,
            patch.object(assistant.popup_debug, "set_context"),
            patch.object(assistant.popup_debug, "event"),
            self.assertLogs("assistant", level="WARNING") as captured,
        ):
            instance._process_utterance(
                1, None, typed_text="Tell me something interesting."
            )

        is_online.assert_not_called()
        instance.chat.chat.assert_called_once()
        instance.local_chat.chat.assert_called_once()
        instance.hud.set_reply.assert_called_once_with(
            "Gemini error: Gemini API error: quota exhausted; using Qwen.\n\nQwen's fallback reply."
        )
        instance.hud.set_status.assert_any_call(
            "Thinking",
            "Gemini error: Gemini API error: quota exhausted; using Qwen.",
        )
        self.assertIn(
            "Gemini error: Gemini API error: quota exhausted; using Qwen.",
            captured.output[0],
        )
        instance._speak_reply.assert_called_once_with("Qwen's fallback reply.", 1)


if __name__ == "__main__":
    unittest.main()
