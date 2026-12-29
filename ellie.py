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
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import signal
import sys
import threading
import time

import popup_debug

_SINGLE_INSTANCE_MUTEX_NAME = "Local\\EllieAssistantSingleInstance"
_ERROR_ALREADY_EXISTS = 183
_mutex_handle = None
_log_stream = None


def _acquire_single_instance() -> bool:
    """Return True if this is the only running Ellie instance on Windows."""
    global _mutex_handle
    if os.name != "nt":
        popup_debug.event("SINGLE_INSTANCE", result=True, reason="non_windows")
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, _SINGLE_INSTANCE_MUTEX_NAME)
        if not handle:
            popup_debug.event("SINGLE_INSTANCE", result=True, reason="CreateMutexW_failed")
            return True
        if kernel32.GetLastError() == _ERROR_ALREADY_EXISTS:
            popup_debug.event("SINGLE_INSTANCE", result=False, reason="already_running", handle=handle)
            kernel32.CloseHandle(handle)
            return False
        _mutex_handle = handle
        popup_debug.event("SINGLE_INSTANCE", result=True, reason="acquired", handle=handle)
        return True
    except Exception as exc:
        popup_debug.event("SINGLE_INSTANCE", result=True, reason="exception", error=repr(exc))
        return True


def _release_single_instance() -> None:
    global _mutex_handle
    if os.name == "nt" and _mutex_handle:
        try:
            ctypes.windll.kernel32.CloseHandle(_mutex_handle)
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

    if not _acquire_single_instance():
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
    assistant: EllieAssistant | None = None
    tray: TrayController | None = None

    def request_quit() -> None:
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

    def on_health_query() -> int:
        listener = assistant.listener if assistant is not None else None
        if listener is None:
            return 0
        return (
            (2 if listener.is_healthy else 0)
            | (4 if listener.startup_complete else 0)
            | (8 if listener.startup_failed else 0)
            | (16 if assistant is not None and assistant.is_screen_awareness_enabled else 0)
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
        initial_mode=model_control.get_mode(),
        on_mode_change=assistant.set_model_mode,
        hotkey_label="Ctrl+Alt+E",
    )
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
        hud.show_content_text(
            "  .-=====-.\n"
            " /  ELLIE  \\\n"
            "|  +----+  |\n"
            "|  | :-) |  |\n"
            "|  +----+  |\n"
            " \\________/"
        )
        image_timer = threading.Timer(
            6.0,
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
            tray.stop()
        except Exception:
            log.exception("Error stopping tray")
        try:
            assistant.shutdown()
        except Exception:
            log.exception("Error during shutdown")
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
