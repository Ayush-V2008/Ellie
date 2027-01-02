import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

import assistant
from speech_to_text import Transcript


class WakeVerifyBackendTests(unittest.TestCase):
    def test_tinyasr_main_stt_gets_dedicated_whisper_verifier(self):
        main_stt = SimpleNamespace(backend_name="tinyasr")
        verifier = object()
        with patch.object(assistant, "SpeechToText", return_value=verifier) as ctor:
            selected = assistant._make_wake_verify_stt(main_stt)
        ctor.assert_called_once_with(backend="whisper")
        self.assertIs(selected, verifier)

    def test_whisper_main_stt_is_reused_for_verification(self):
        main_stt = SimpleNamespace(backend_name="whisper")
        with patch.object(assistant, "SpeechToText") as ctor:
            selected = assistant._make_wake_verify_stt(main_stt)
        self.assertIs(selected, main_stt)
        ctor.assert_not_called()

    def _instance(self, *, verify_backend="whisper"):
        instance = object.__new__(assistant.EllieAssistant)
        instance._shutdown = threading.Event()
        instance._verify_backend = verify_backend
        instance.sense_voice = None
        instance.listener = Mock()
        # Main chat STT is TinyASR in .env; it must not be used for wake verify.
        instance.stt = Mock()
        instance.stt.backend_name = "tinyasr"
        instance._verify_stt = Mock()
        instance._verify_stt.backend_name = "whisper"
        instance._verify_stt.transcribe.return_value = Transcript(
            "Hey Ellie", language="en", no_speech_prob=0.0
        )
        return instance

    def _verify(self, instance, *, seq=1, audio=None):
        if audio is None:
            audio = np.zeros(16000, dtype=np.float32)
        with (
            patch.object(assistant, "_save_verify_clip", return_value=Path("seq1.wav")),
            patch.object(assistant, "_append_verify_history"),
            patch.object(assistant.popup_debug, "set_context"),
            patch.object(assistant.popup_debug, "event"),
            self.assertLogs("assistant", level="INFO") as logs,
        ):
            instance._handle_wake_verify(seq, audio, custom_score=0.9)
        return "\n".join(logs.output)

    def test_verify_uses_dedicated_whisper_not_configured_main_stt(self):
        instance = self._instance()
        log_text = self._verify(instance, seq=64)

        instance._verify_stt.transcribe.assert_called_once()
        kwargs = instance._verify_stt.transcribe.call_args.kwargs
        self.assertEqual(kwargs["prompt"], "Hey Ellie")
        self.assertEqual(kwargs["language"], "en")
        self.assertEqual(kwargs["no_speech_threshold"], 0.2)
        instance.stt.transcribe.assert_not_called()
        instance.listener.submit_wake_verification.assert_called_once_with(64, True)
        self.assertIn("backend=whisper", log_text)
        self.assertIn("text='Hey Ellie'", log_text)
        self.assertIn("accepted=True", log_text)

    def test_sensevoice_failure_falls_back_to_dedicated_whisper(self):
        instance = self._instance(verify_backend="sensevoice")
        instance.sense_voice = SimpleNamespace(
            transcribe=Mock(side_effect=RuntimeError("sensevoice down"))
        )
        log_text = self._verify(instance, seq=7)

        instance.sense_voice.transcribe.assert_called_once()
        instance._verify_stt.transcribe.assert_called_once()
        instance.stt.transcribe.assert_not_called()
        instance.listener.submit_wake_verification.assert_called_once_with(7, True)
        self.assertIn("SENSEVOICE_VERIFY_FAILED", log_text)
        self.assertIn("backend=whisper_fallback", log_text)

    def test_empty_whisper_transcript_still_rejects(self):
        instance = self._instance()
        instance._verify_stt.transcribe.return_value = Transcript("", language="en")
        self._verify(instance, seq=8)

        instance.stt.transcribe.assert_not_called()
        instance.listener.submit_wake_verification.assert_called_once_with(8, False)


if __name__ == "__main__":
    unittest.main()
