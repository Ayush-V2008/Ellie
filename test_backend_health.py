import threading
import time
import unittest

from audio import AudioListener


class _FakeThread:
    def __init__(self, alive: bool) -> None:
        self.alive = alive

    def is_alive(self) -> bool:
        return self.alive


class AudioListenerHealthTests(unittest.TestCase):
    def make_listener(self) -> AudioListener:
        listener = object.__new__(AudioListener)
        listener._health_lock = threading.Lock()
        listener._ready = True
        listener._startup_complete = True
        listener._startup_failed = False
        listener._last_loop_heartbeat = time.monotonic()
        listener._last_audio_callback = time.monotonic()
        listener._thread = _FakeThread(True)
        return listener

    def test_listener_reports_fresh_running_audio_loop_as_healthy(self) -> None:
        self.assertTrue(self.make_listener().is_healthy)

    def test_listener_is_unhealthy_when_audio_callbacks_stop(self) -> None:
        listener = self.make_listener()
        listener._last_audio_callback -= 6
        self.assertFalse(listener.is_healthy)

    def test_listener_is_unhealthy_when_loop_heartbeat_stops(self) -> None:
        listener = self.make_listener()
        listener._last_loop_heartbeat -= 6
        self.assertFalse(listener.is_healthy)

    def test_listener_is_unhealthy_when_thread_exits(self) -> None:
        listener = self.make_listener()
        listener._thread.alive = False
        self.assertFalse(listener.is_healthy)

    def test_startup_error_is_reported_as_failed(self) -> None:
        listener = self.make_listener()
        listener._ready = False
        listener._startup_complete = False
        listener._on_error = lambda _message: None
        listener._notify_error("microphone unavailable")
        self.assertTrue(listener.startup_complete)
        self.assertTrue(listener.startup_failed)

    def test_runtime_warning_does_not_mark_a_ready_listener_as_startup_failed(self) -> None:
        listener = self.make_listener()
        listener._on_error = lambda _message: None
        listener._notify_error("wake detector disabled")
        self.assertTrue(listener.startup_complete)
        self.assertFalse(listener.startup_failed)


if __name__ == "__main__":
    unittest.main()
