import queue
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from assistant import EllieAssistant


class TranscriptReviewTests(unittest.TestCase):
    def make_assistant(self, generation=7):
        assistant = object.__new__(EllieAssistant)
        assistant._gen_lock = threading.Lock()
        assistant._generation = generation
        assistant._shutdown = threading.Event()
        assistant._events = queue.Queue()
        assistant.hud = Mock()
        assistant.stt = Mock()
        return assistant

    def test_stt_transcript_is_reviewed_before_command_processing(self):
        assistant = self.make_assistant()
        assistant.stt.transcribe.return_value = SimpleNamespace(
            text="Hey Ellie, open notepda"
        )

        with (
            patch("assistant.popup_debug.set_context"),
            patch("assistant.popup_debug.event"),
        ):
            assistant._process_utterance(7, object())

        assistant.hud.review_transcript.assert_called_once_with(
            "open notepda", 7, 2.0
        )
        assistant.hud.set_transcript.assert_not_called()
        assistant.hud.set_reply.assert_not_called()

if __name__ == "__main__":
    unittest.main()
