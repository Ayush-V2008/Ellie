import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import assistant
from local_commands import COMMON_APPS, LocalCommandHandler, ResolvedApp, StartMenuIndex
from tts import TTSPlayer, XTTSUnavailable


class FakeWorker:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class VRAMHandoffTests(unittest.TestCase):
    def setUp(self):
        self.player = object.__new__(TTSPlayer)
        self.player._lock = threading.RLock()
        self.player._closed = False
        self.player._xtts_enabled = True
        self.player._xtts_state = "idle"
        self.player._xtts_error = None
        self.player._xtts_info = {}
        self.player._xtts_worker = None
        self.player._xtts_ready_event = threading.Event()
        self.player._xtts_thread = None
        self.player._error_listener = None
        self.player._xtts_loaded_once = False
        self.player._xtts_reload_pending = False
        self.player._xtts_load_gen = 0
        self.player._xtts_busy = 0
        self.player._playing = False
        self.player._vram_holders = set()
        self.player.get_vram_mib = Mock(return_value=0.0)
        self.player.preload = Mock()

    def _make_ready(self):
        worker = FakeWorker()
        self.player._xtts_state = "ready"
        self.player._xtts_worker = worker
        self.player._xtts_loaded_once = True
        self.player._xtts_ready_event.set()
        return worker

    def test_acquire_unloads_ready_worker_and_release_auto_reloads(self):
        worker = self._make_ready()
        self.assertTrue(self.player.acquire_vram("qwen"))
        self.assertTrue(worker.closed)
        self.assertEqual(self.player._xtts_state, "idle")
        self.assertIsNone(self.player._xtts_worker)
        self.assertTrue(self.player._xtts_reload_pending)
        self.assertEqual(self.player.vram_holders, ("qwen",))

        self.assertTrue(self.player.release_vram("qwen"))
        self.player.preload.assert_called_once_with()
        self.assertEqual(self.player.vram_holders, ())

    def test_multiple_holders_keep_xtts_unloaded_until_last_release(self):
        self._make_ready()
        self.assertTrue(self.player.acquire_vram("qwen"))
        self.assertFalse(self.player.acquire_vram("app:godot"))
        self.assertFalse(self.player.release_vram("qwen"))
        self.player.preload.assert_not_called()
        self.assertTrue(self.player.release_vram("app:godot"))
        self.player.preload.assert_called_once_with()

    def test_release_without_reload_pending_does_not_reload(self):
        self._make_ready()
        self.player._xtts_reload_pending = False
        self.player.acquire_vram("app:godot")
        self.player._xtts_reload_pending = False
        self.assertFalse(self.player.release_vram("app:godot"))
        self.player.preload.assert_not_called()

    def test_speak_falls_back_immediately_while_vram_is_held(self):
        self.player.acquire_vram("app:godot")
        with self.assertRaises(XTTSUnavailable) as ctx:
            self.player._ensure_xtts_ready()
        self.assertIn("VRAM is reserved", str(ctx.exception))

    def test_preload_is_deferred_while_vram_is_held(self):
        self.player._vram_holders.add("app:godot")
        TTSPlayer.preload(self.player)
        self.assertEqual(self.player._xtts_state, "idle")
        self.assertTrue(self.player._xtts_reload_pending)
        self.assertIsNone(self.player._xtts_thread)

    def test_acquire_aborts_in_flight_load_and_wakes_waiters(self):
        worker = FakeWorker()
        self.player._xtts_state = "loading"
        self.player._xtts_worker = worker
        self.player._xtts_ready_event.clear()
        gen_before = self.player._xtts_load_gen
        self.assertTrue(self.player.acquire_vram("qwen"))
        self.assertTrue(worker.closed)
        self.assertEqual(self.player._xtts_state, "idle")
        self.assertGreater(self.player._xtts_load_gen, gen_before)
        self.assertTrue(self.player._xtts_ready_event.is_set())

    def test_manual_unload_does_not_auto_reload_on_release(self):
        worker = self._make_ready()
        self.player.unload_xtts()
        self.assertTrue(worker.closed)
        self.assertFalse(self.player._xtts_reload_pending)
        self.player.acquire_vram("qwen")
        self.assertFalse(self.player.release_vram("qwen"))
        self.player.preload.assert_not_called()


class CommandVRAMHookTests(unittest.TestCase):
    def setUp(self):
        self.needed = []
        self.released = []
        self.handler = LocalCommandHandler(
            start_menu=StartMenuIndex(roots=[]),
            on_vram_needed=self.needed.append,
            on_vram_released=self.released.append,
        )

    def test_vram_reason_matches_godot_and_game_keywords(self):
        godot = ResolvedApp("Godot Engine", common=COMMON_APPS["godot"])
        self.assertEqual(self.handler._vram_reason_for("godot", godot), "app:godot")
        game = ResolvedApp("My Game")
        self.assertEqual(self.handler._vram_reason_for("my game", game), "app:game")
        brave = ResolvedApp("Brave", common=COMMON_APPS["brave"])
        self.assertIsNone(self.handler._vram_reason_for("brave", brave))

    def test_opening_godot_acquires_vram_before_launch_and_watches_exit(self):
        resolved = ResolvedApp("Godot Engine", common=COMMON_APPS["godot"])
        with (
            patch.object(self.handler, "resolve_app", return_value=resolved),
            patch.object(self.handler, "_matching_app_pids", return_value=set()),
            patch.object(self.handler, "_launch_common") as launch,
            patch.object(self.handler, "_watch_vram_app") as watch,
        ):
            message, ok = self.handler._open_app("godot")
        self.assertTrue(ok)
        self.assertEqual(message, "Opening Godot Engine.")
        self.assertEqual(self.needed, ["app:godot"])
        launch.assert_called_once_with(COMMON_APPS["godot"])
        watch.assert_called_once_with("app:godot", resolved, "godot", set())
        self.assertEqual(self.released, [])

    def test_lightweight_app_launch_does_not_touch_vram(self):
        resolved = ResolvedApp("Brave", common=COMMON_APPS["brave"])
        with (
            patch.object(self.handler, "resolve_app", return_value=resolved),
            patch.object(self.handler, "_matching_windows_for", return_value=[]),
            patch.object(self.handler, "_launch_common") as launch,
            patch.object(self.handler, "_watch_vram_app") as watch,
        ):
            self.handler._open_app("brave")
        launch.assert_called_once_with(COMMON_APPS["brave"])
        watch.assert_not_called()
        self.assertEqual(self.needed, [])

    def test_failed_godot_launch_releases_vram_hold(self):
        resolved = ResolvedApp("Godot Engine", common=COMMON_APPS["godot"])
        with (
            patch.object(self.handler, "resolve_app", return_value=resolved),
            patch.object(self.handler, "_matching_app_pids", return_value=set()),
            patch.object(self.handler, "_launch_common", side_effect=OSError("boom")),
            patch.object(self.handler, "_watch_vram_app") as watch,
        ):
            with self.assertRaises(OSError):
                self.handler._open_app("godot")
        self.assertEqual(self.needed, ["app:godot"])
        self.assertEqual(self.released, ["app:godot"])
        watch.assert_not_called()

    def test_watcher_releases_vram_when_launched_process_exits(self):
        done = threading.Event()
        released = []
        handler = LocalCommandHandler(
            start_menu=StartMenuIndex(roots=[]),
            on_vram_released=lambda reason: (released.append(reason), done.set()),
        )
        resolved = ResolvedApp("Godot Engine", common=COMMON_APPS["godot"])
        calls = iter([{101}, {101}, set()])
        with patch.object(handler, "_matching_app_pids", side_effect=lambda *_a: next(calls, set())):
            handler._watch_vram_app("app:godot", resolved, "godot", before_pids=set())
            self.assertTrue(done.wait(3.0))
        self.assertEqual(released, ["app:godot"])


class QwenVRAMTests(unittest.TestCase):
    def test_qwen_request_unloads_and_reloads_xtts(self):
        instance = object.__new__(assistant.EllieAssistant)
        instance._gen_lock = threading.Lock()
        instance._generation = 1
        instance._shutdown = threading.Event()
        instance.stt = SimpleNamespace(
            transcribe=Mock(return_value=SimpleNamespace(text="hello there"))
        )
        instance.hud = Mock()
        instance.command_handler = SimpleNamespace(handle=Mock(return_value=SimpleNamespace(handled=False)))
        instance.chat = SimpleNamespace(history_messages=Mock(return_value=[]), add_turn=Mock())
        instance.local_chat = SimpleNamespace(chat=Mock(return_value="Hi."))
        instance.memory = SimpleNamespace(
            handle_command=Mock(return_value=(False, "")), record_turn=Mock()
        )
        instance.tts = SimpleNamespace(acquire_vram=Mock(), release_vram=Mock())
        instance._speak_reply = Mock()

        with (
            patch.object(assistant.model_control, "get_mode", return_value="qwen"),
            patch.object(assistant.popup_debug, "set_context"),
            patch.object(assistant.popup_debug, "event"),
            self.assertLogs("assistant", level="INFO"),
        ):
            instance._process_utterance(1, None, typed_text="hello there")

        instance.tts.acquire_vram.assert_called_once_with("qwen")
        instance.tts.release_vram.assert_called_once_with("qwen")
        instance._speak_reply.assert_called_once_with("Hi.", 1)


if __name__ == "__main__":
    unittest.main()
