"""Ellie entry point.

Run:
    pythonw.exe ellie.py            (or Start Ellie.bat, no terminal)
    pythonw.exe ellie.py --hidden   (autostart / silent background mode)

The main thread owns the Tkinter HUD (hidden when idle); the system tray icon,
Ctrl+Alt+E global hotkey, audio, wake word, STT and Gemini run on background
threads. Use the tray icon menu to Pause/Start listening, Open logs, or Quit.
"""

from __future__ import annotations

import argparse
import atexit
import ctypes
from ctypes import wintypes
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import signal
import sys
import threading
import time

from mood_art import mood_art_for
import popup_debug
from restart_handoff import RestartHandoff, signal_restart_ready, start_replacement

_SINGLE_INSTANCE_MUTEX_NAME = "Local\\EllieAssistantSingleInstance"
_ERROR_ALREADY_EXISTS = 183
_RESTART_READY_TIMEOUT_SECONDS = 240.0
_mutex_handle = None
_log_stream = None


def _kernel32():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.SetLastError.argtypes = [wintypes.DWORD]
    kernel32.SetLastError.restype = None
    kernel32.GetLastError.argtypes = []
    kernel32.GetLastError.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


def _read_restart_parent_marker(expected_parent_pid: int) -> bool | None:
    marker_path = Path(__file__).resolve().parent / "logs" / "ellie.pid"
    try:
        marker_pid = int(marker_path.read_text(encoding="ascii").split(maxsplit=1)[0])
    except (OSError, ValueError, IndexError):
        return None
    return marker_pid == expected_parent_pid


def _acquire_single_instance(
    *, wait_for_release: bool = False, expected_parent_pid: int | None = None
) -> bool:
    """Return True if this is the only running Ellie instance on Windows."""
    global _mutex_handle
    if os.name != "nt":
        popup_debug.event("SINGLE_INSTANCE", result=True, reason="non_windows")
        return True
    deadline = time.monotonic() + (_RESTART_READY_TIMEOUT_SECONDS if wait_for_release else 0.0)
    while True:
        try:
            kernel32 = _kernel32()
            kernel32.SetLastError(0)
            handle = kernel32.CreateMutexW(None, False, _SINGLE_INSTANCE_MUTEX_NAME)
            if not handle:
                popup_debug.event(
                    "SINGLE_INSTANCE", result=not wait_for_release, reason="CreateMutexW_failed"
                )
                if not wait_for_release:
                    return True
            elif kernel32.GetLastError() == _ERROR_ALREADY_EXISTS:
                popup_debug.event("SINGLE_INSTANCE", result=False, reason="already_running", handle=handle)
                kernel32.CloseHandle(handle)
                if not wait_for_release:
                    return False
                if expected_parent_pid is not None:
                    marker_matches = _read_restart_parent_marker(expected_parent_pid)
                    if marker_matches is False:
                        logging.getLogger("ellie").warning(
                            "A different instance acquired the Ellie lock during restart handoff."
                        )
                        return False
            else:
                _mutex_handle = handle
                popup_debug.event("SINGLE_INSTANCE", result=True, reason="acquired", handle=handle)
                return True
        except Exception as exc:
            popup_debug.event(
                "SINGLE_INSTANCE", result=not wait_for_release, reason="exception", error=repr(exc)
            )
            if not wait_for_release:
                return True
        if time.monotonic() >= deadline:
            logging.getLogger("ellie").error("Timed out waiting for the previous instance to release its lock.")
            return False
        time.sleep(0.1)


def _release_single_instance() -> None:
    global _mutex_handle
    if os.name == "nt" and _mutex_handle:
        try:
            _kernel32().CloseHandle(_mutex_handle)
        except Exception:
            pass
        _mutex_handle = None


def _write_backend_pid_file(path: Path) -> None:
    pid = os.getpid()
    marker = f"{pid} {time.time():.6f}\n"
    temporary_path = path.with_name(f"{path.name}.{pid}.tmp")
    try:
        temporary_path.write_text(marker, encoding="ascii")
        os.replace(temporary_path, path)
    except OSError:
        logging.getLogger("ellie").exception("Could not write backend PID marker")
        return

    def remove_marker() -> None:
        try:
            if path.read_text(encoding="ascii") == marker:
                path.unlink()
        except (OSError, UnicodeError):
            pass

    atexit.register(remove_marker)


def _configure_console(log_path: Path) -> None:
    """Make output UTF-8 safe and avoid None-stream crashes under pythonw.exe."""
    global _log_stream
    if sys.stdout is None or sys.stderr is None:
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            _log_stream = open(log_path, "a", encoding="utf-8", buffering=1)
            if sys.stdout is None:
                sys.stdout = _log_stream
            if sys.stderr is None:
                sys.stderr = _log_stream
        except Exception:
            pass
        return
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
            except Exception:
                pass


def _enable_dpi_awareness() -> None:
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _configure_logging(level_name: str, log_path: Path) -> None:
    level = getattr(logging, str(level_name).upper(), logging.INFO)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    handlers: list[logging.Handler] = []
    file_handler = RotatingFileHandler(
        log_path,
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setFormatter(fmt)
    handlers.append(file_handler)

    # Also echo to console only when running interactively (not pythonw).
    if sys.stderr is not None and sys.stderr is not _log_stream:
        stream_handler = logging.StreamHandler(sys.stderr)
        stream_handler.setFormatter(fmt)
        handlers.append(stream_handler)

    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(level)
    for h in handlers:
        root.addHandler(h)

    for noisy in ("httpx", "httpx2", "httpcore", "httpcore2", "urllib3", "faster_whisper", "huggingface_hub"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Ellie Windows AI companion")
    parser.add_argument(
        "--hidden",
        "--autostart",
        action="store_true",
        dest="hidden",
        help="Start silently in the system tray (HUD stays hidden until woken).",
    )
    parser.add_argument(
        "--test-content-window",
        action="store_true",
        help="Show test ASCII art, then the Ellie icon, in the content window.",
    )
    parser.add_argument("--restart-ready-event", default="", help=argparse.SUPPRESS)
    parser.add_argument("--restart-parent-pid", type=int, default=0, help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def _open_logs(log_path: Path) -> None:
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if log_path.is_file():
            os.startfile(str(log_path))
        else:
            os.startfile(str(log_path.parent))
    except Exception:
        logging.getLogger("ellie").exception("Could not open logs")


def main() -> int:
    args = _parse_args()
    base_dir = Path(__file__).resolve().parent
    popup_debug.event(
        "PROCESS_START",
        pid=os.getpid(),
        ppid=os.getppid(),
        argv=list(sys.argv),
        hidden=bool(args.hidden),
    )
    log_path = base_dir / "logs" / "ellie.log"
    _configure_console(log_path)
    os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
    # Avoid a noisy symlink warning from huggingface_hub on normal Windows accounts.
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

    # Imported after console setup so config.py can read .env relative to itself.
    import config
    import model_control

    _configure_logging(config.LOG_LEVEL, log_path)
    log = logging.getLogger("ellie")

    if os.name != "nt":
        log.error("Ellie is built for Windows 10/11.")
        return 1

    if not _acquire_single_instance(
        wait_for_release=bool(args.restart_ready_event),
        expected_parent_pid=args.restart_parent_pid or None,
    ):
        log.info("Ellie is already running; skipping duplicate launch.")
        popup_debug.event("DUPLICATE_EXIT", pid=os.getpid())
        return 0

    _write_backend_pid_file(base_dir / "logs" / "ellie.pid")
    _enable_dpi_awareness()

    try:
        from hud import HUD
        from assistant import EllieAssistant
        from tray import TrayController
    except Exception as exc:
        print(f"[Ellie] Could not import required modules: {exc}")
        print("[Ellie] Run: pip install -r requirements.txt")
        _release_single_instance()
        return 1

    quit_event = threading.Event()
    shutdown_lock = threading.Lock()
    assistant: EllieAssistant | None = None
    tray: TrayController | None = None
    restart_requested = False
    restart_handoff: RestartHandoff | None = None

    def request_quit() -> None:
        with shutdown_lock:
            if quit_event.is_set():
                return
            popup_debug.event("QUIT_REQUESTED")
            log.info("Quit requested.")
            quit_event.set()
        if assistant is not None:
            try:
                assistant.request_stop()
            except Exception:
                pass

    def on_toggle() -> None:
        popup_debug.event("ON_TOGGLE_CALLBACK")
        if assistant is not None:
            assistant.toggle_listening()

    def on_paused_change(paused: bool) -> None:
        popup_debug.event("ON_PAUSED_CHANGE", paused=bool(paused))
        if tray is not None:
            tray.set_paused(paused)

    def on_mode_change(mode: str) -> None:
        if tray is not None:
            tray.set_mode(mode)

    def on_focus_hud() -> None:
        if hud is not None:
            hud.show("f9")

    def on_reload_popup_position() -> None:
        if hud is not None:
            hud.reload_popup_anchor()

    def on_toggle_screen_awareness() -> None:
        if assistant is not None:
            assistant.toggle_screen_awareness()

    def on_restart() -> None:
        if assistant is not None:
            assistant.request_restart()

    def signal_ready() -> None:
        if args.restart_ready_event:
            listener = assistant.listener if assistant is not None else None
            deadline = time.monotonic() + 8.0
            while (
                listener is not None
                and not listener.is_healthy
                and not listener.startup_failed
                and time.monotonic() < deadline
            ):
                time.sleep(0.1)
            if listener is None or not listener.is_healthy:
                log.error("Replacement listener did not become healthy; ready event was not signalled.")
                request_quit()
                return
            try:
                signal_restart_ready(args.restart_ready_event)
            except OSError:
                log.exception("Could not signal replacement readiness to the old process.")
                request_quit()
                return
            log.info("Replacement instance is ready (pid=%d).", os.getpid())

    def on_startup_failed() -> None:
        if args.restart_ready_event:
            log.error("Replacement instance failed during startup.")
            request_quit()

    def begin_restart_handoff() -> bool:
        nonlocal restart_requested, restart_handoff
        with shutdown_lock:
            if restart_requested or quit_event.is_set():
                return False
            try:
                restart_handoff = start_replacement(base_dir / "ellie.py")
            except Exception as exc:
                log.exception("Could not launch replacement Ellie instance")
                hud.set_reply(f"I couldn't start the restart: {exc}")
                hud.set_status("Error", "Restart handoff could not start.")
                hud.show("runtime_error")
                return False
            restart_requested = True
        popup_debug.event(
            "RESTART_CHILD_STARTED", pid=restart_handoff.process.pid, parent_pid=os.getpid()
        )
        request_quit()
        return True

    def on_health_query() -> int:
        listener = assistant.listener if assistant is not None else None
        if listener is None:
            return 32 if assistant is not None and assistant.is_restart_pending else 0
        return (
            (2 if listener.is_healthy else 0)
            | (4 if listener.startup_complete else 0)
            | (8 if listener.startup_failed else 0)
            | (16 if assistant is not None and assistant.is_screen_awareness_enabled else 0)
            | (32 if assistant is not None and assistant.is_restart_pending else 0)
        )

    def should_close() -> bool:
        return quit_event.is_set()

    try:
        hud = HUD(
            on_close=request_quit,
            external_close=should_close,
            start_hidden=True,
            hide_on_close=True,
        )
    except Exception as exc:
        print(f"[Ellie] Could not create the HUD window: {exc}")
        _release_single_instance()
        return 1

    try:
        assistant = EllieAssistant(
            hud,
            start_hidden=bool(args.hidden),
            on_paused_change=on_paused_change,
            on_mode_change=on_mode_change,
            on_restart_requested=begin_restart_handoff,
            on_ready=signal_ready,
            on_startup_failed=on_startup_failed,
        )
    except Exception as exc:
        print(f"[Ellie] Could not initialise the assistant: {exc}")
        try:
            hud.set_status("Error", "Could not initialise. See logs.")
            hud.set_reply(str(exc))
            hud.show("startup_error")
            hud.run()
        except Exception:
            pass
        _release_single_instance()
        return 1

    hud.set_typed_command_handler(assistant.submit_typed_command)
    hud.set_transcript_review_cancel_handler(assistant.cancel_transcript_review)
    hud.set_content_state_handler(assistant.handle_content_state_event)

    tray = TrayController(
        icon_active=base_dir / "assets" / "ellie.ico",
        icon_paused=base_dir / "assets" / "ellie_paused.ico",
        on_toggle_listening=on_toggle,
        on_open_logs=lambda: _open_logs(log_path),
        on_quit=request_quit,
        on_focus_hud=on_focus_hud,
        on_reload_popup_position=on_reload_popup_position,
        on_health_query=on_health_query,
        on_toggle_screen_awareness=on_toggle_screen_awareness,
        on_restart=on_restart,
        on_submit_command=assistant.submit_typed_command,
        initial_mode=model_control.get_mode(),
        on_mode_change=assistant.set_model_mode,
        hotkey_label="Ctrl+Alt+E",
    )
    hud.set_status_change_handler(tray.set_chat_state)
    tray.start()

    def handle_sigint(_signum, _frame) -> None:
        request_quit()

    try:
        signal.signal(signal.SIGINT, handle_sigint)
    except Exception:
        pass

    print("=" * 62)
    print(f" {config.APP_NAME} - your friendly Windows AI companion")
    print(f" Say 'Hey {config.APP_NAME}' or press {config.HOTKEY.upper()} to talk.")
    print(" Ctrl+Alt+E toggles listening. Right-click the tray icon to Quit.")
    print("=" * 62)
    log.info(
        "Starting Ellie (model=%s, mode=%s, whisper=%s, hidden=%s, toggle_hotkey=%s).",
        config.GEMINI_MODEL,
        model_control.get_mode(),
        config.WHISPER_MODEL,
        bool(args.hidden),
        tray.hotkey_registered,
    )

    assistant.start()
    if args.test_content_window:
        hud.show("f9")
        test_moods = (
            ("I finally fixed the bug.", "I'm proud of you."),
            ("I've had a rough day and feel anxious.", "I'm here with you."),
            ("I'm exhausted and need sleep.", "Go get some rest."),
            ("You forgot again?", "Still procrastinating?"),
            ("What's up?", "Not much."),
        )
        for index, (user_text, reply) in enumerate(test_moods):
            timer = threading.Timer(
                index * 1.5,
                lambda user_text=user_text, reply=reply: hud.show_content_text(
                    mood_art_for(user_text, reply)
                ),
            )
            timer.daemon = True
            timer.start()
        image_timer = threading.Timer(
            len(test_moods) * 1.5,
            lambda: hud.show_content_image(str(base_dir / "assets" / "ellie.ico")),
        )
        image_timer.daemon = True
        image_timer.start()
    popup_debug.event("ELLIE_READY", pid=os.getpid(), mode=model_control.get_mode())
    try:
        hud.run()
    except KeyboardInterrupt:
        request_quit()
    except Exception as exc:
        log.exception("HUD loop failed")
        print(f"[Ellie] HUD error: {exc}")
    finally:
        quit_event.set()
        print("[Ellie] Shutting down...")
        try:
            assistant.shutdown()
        except Exception:
            log.exception("Error during shutdown")
        if restart_handoff is not None:
            # Keep restart status visible through one control-panel health poll.
            time.sleep(2.2)
        try:
            tray.stop()
        except Exception:
            log.exception("Error stopping tray")
        try:
            hud.close()
        except Exception:
            log.exception("Error closing HUD renderer")
        if restart_handoff is not None:
            _release_single_instance()
            try:
                if restart_handoff.wait_until_ready(_RESTART_READY_TIMEOUT_SECONDS):
                    log.info("Replacement Ellie reported ready; old process is exiting.")
                else:
                    log.error(
                        "Replacement Ellie did not report ready within %.0f seconds "
                        "(child exit code=%s).",
                        _RESTART_READY_TIMEOUT_SECONDS,
                        restart_handoff.process.poll(),
                    )
            finally:
                restart_handoff.close()
        else:
            _release_single_instance()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as unexpected:  # last-resort guard; never spin in a crash loop
        print(f"[Ellie] Fatal error: {unexpected}")
        raise SystemExit(1)
