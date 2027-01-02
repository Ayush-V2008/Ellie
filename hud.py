"""Thread-safe bridge from Ellie's state API to the native WPF popup."""

from __future__ import annotations

import json
import logging
import os
import queue
import subprocess
import threading
import time
import tkinter as tk
from pathlib import Path
from typing import Callable

import config
import popup_debug

log = logging.getLogger(__name__)

MUTED = "#7d8da1"
ACCENT = "#3ddc97"
AMBER = "#f5b942"
BLUE = "#4da6ff"
RED = "#ff5d5d"
GREY = "#8b98a5"

STATE_COLORS = {
    "Starting": GREY,
    "Idle": GREY,
    "Paused": AMBER,
    "Listening": "#63d8ff",
    "Reviewing": "#63d8ff",
    "Looking": BLUE,
    "Thinking": "#b28aff",
    "Executing": "#b28aff",
    "Speaking": "#44e0b8",
    "Error": RED,
}

STATE_DEFAULT_DETAIL = {
    "Starting": "Starting up...",
    "Idle": "Say 'Hey Ellie' or press the hotkey",
    "Paused": "Paused — press Ctrl+Alt+E to resume",
    "Listening": "Say 'Hey Ellie' or press the hotkey",
    "Reviewing": "Review transcript...",
    "Looking": "Looking at your screen...",
    "Thinking": "Working on it...",
    "Executing": "Running command...",
    "Speaking": "Replying...",
    "Error": "",
}

WELCOME_TRANSCRIPT = f"Say 'Hey {config.APP_NAME}' or press {config.HOTKEY.upper()} to talk."
WELCOME_REPLY = "Hey, I'm Ellie. What's up?"
_ALLOWED_SHOW_REASONS = {
    "wake_word",
    "f9",
    "vision",
    "screen_awareness",
    "screen_awareness_error",
}


def _renderer_executable() -> Path:
    candidates: list[Path] = []
    override = (os.environ.get("ELLIE_GUI_EXE") or "").strip()
    if override:
        candidates.append(Path(override))
    candidates.append(
        config.BASE_DIR / "EllieGUI" / "bin" / "Release" / "net9.0-windows" / "Ellie.exe"
    )
    candidates.append(Path(r"C:\EllieDist\Ellie.exe"))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    joined = ", ".join(str(path) for path in candidates)
    raise FileNotFoundError(f"Ellie popup renderer was not found (tried: {joined})")


class _WpfPopup:
    def __init__(self, on_event: Callable[[tuple], None]) -> None:
        executable = _renderer_executable()
        self._process = subprocess.Popen(
            [str(executable), "--popup-overlay"],
            cwd=str(config.BASE_DIR),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self._write_lock = threading.Lock()
        self._on_event = on_event
        threading.Thread(target=self._read_events, daemon=True, name="ellie-popup-events").start()
        threading.Thread(target=self._read_errors, daemon=True, name="ellie-popup-errors").start()

    def send(self, message: dict) -> None:
        process = self._process
        if process.poll() is not None:
            raise BrokenPipeError(f"Ellie popup renderer exited with code {process.returncode}")
        if process.stdin is None:
            raise BrokenPipeError("Ellie popup renderer input is unavailable")
        with self._write_lock:
            process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
            process.stdin.flush()

    def close(self) -> None:
        if self._process.poll() is None:
            try:
                self.send({"type": "shutdown"})
            except (BrokenPipeError, OSError, ValueError):
                pass
        if self._process.stdin is not None:
            self._process.stdin.close()
        try:
            self._process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            log.warning("Ellie popup renderer did not stop after shutdown request.")
            self._process.terminate()
            self._process.wait(timeout=2)

    def _read_events(self) -> None:
        stream = self._process.stdout
        if stream is None:
            return
        for line in stream:
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                log.error("Invalid event from Ellie popup renderer: %s", line.rstrip())
                continue
            event = payload.get("event") if isinstance(payload, dict) else None
            if event == "close":
                self._on_event(("renderer_close", ""))
            elif event == "input_open":
                self._on_event(("input_open", ""))
            elif event == "typed_command":
                text = payload.get("text")
                if isinstance(text, str) and text.strip():
                    self._on_event(("typed_command", text))
            elif event == "transcript_review_cancelled":
                generation = payload.get("generation")
                if isinstance(generation, int):
                    self._on_event(("transcript_review_cancelled", generation))
            elif event == "content_pin":
                self._on_event(("content_pin", bool(payload.get("pinned"))))
            elif event == "content_shown":
                self._on_event(("content_shown", ""))
            elif event == "content_closed":
                self._on_event(("content_closed", ""))
        self._on_event(("renderer_exit", self._process.poll()))

    def _read_errors(self) -> None:
        stream = self._process.stderr
        if stream is None:
            return
        for line in stream:
            log.error("Ellie popup renderer: %s", line.rstrip())


class HUD:
    def __init__(
        self,
        on_close: Callable[[], None] | None = None,
        external_close: Callable[[], bool] | None = None,
        start_hidden: bool = True,
        hide_on_close: bool = True,
    ) -> None:
        self._on_close = on_close
        self._external_close = external_close
        self._hide_on_close = hide_on_close
        self._on_typed_command: Callable[[str], None] | None = None
        self._on_transcript_review_cancel: Callable[[int], None] | None = None
        self._on_content_state: Callable[[str, object], None] | None = None
        self._on_status_change: Callable[[str], None] | None = None
        self._queue: "queue.Queue[tuple]" = queue.Queue()
        self._renderer_events: "queue.Queue[tuple]" = queue.Queue()
        self._closing = False
        self._visible = False
        self._current_state = "Starting"
        self._status_color = GREY
        self._status_detail = STATE_DEFAULT_DETAIL["Starting"]
        self._voice_status = "Voice: XTTS"
        self._transcript = WELCOME_TRANSCRIPT
        self._reply = WELCOME_REPLY
        self._last_action = ""
        self._countdown_end = 0.0
        self._countdown_total = 0.0
        self._countdown_detail = ""
        self._review_generation: int | None = None
        self._review_pending: int | None = None
        self._renderer_failed = False
        self._popup_anchor = config.load_popup_anchor()

        self._root = tk.Tk()
        self._root.title(config.APP_NAME)
        self._root.withdraw()
        self._root.protocol("WM_DELETE_WINDOW", self._handle_window_x)
        self._root.bind("<Control-q>", lambda _event: self._handle_close())
        self._root.bind("<Control-Q>", lambda _event: self._handle_close())

        try:
            self._renderer: _WpfPopup | None = _WpfPopup(self._renderer_events.put)
        except OSError:
            self._renderer = None
            log.exception("Could not start Ellie popup renderer")
        self._send_renderer(
            {"type": "status", "status": self._current_state, "detail": self._format_status_detail()}
        )
        self._send_popup_anchor()
        self._send_renderer({"type": "transcript", "text": self._transcript, "heard": False})
        self._send_renderer({"type": "reply", "text": self._reply})
        if start_hidden:
            self._visible = False
        else:
            self._visible = True
            self._send_renderer({"type": "visibility", "visible": True})

        self._root.after(50, self._poll_queue)
        self._root.after(150, self._watch_external_close)
        try:
            popup_debug.event(
                "HUD_INIT",
                start_hidden=start_hidden,
                visible=self._visible,
                tk_state=self._root.state(),
                topmost=bool(config.HUD_TOPMOST),
            )
        except Exception:
            log.exception("Could not record HUD initialization")

    def _send_renderer(self, message: dict) -> None:
        if self._renderer is None:
            return
        try:
            self._renderer.send(message)
        except (BrokenPipeError, OSError, ValueError) as exc:
            if not self._renderer_failed:
                log.error("Could not update Ellie popup renderer: %s", exc)
                self._renderer_failed = True

    def _send_popup_anchor(self) -> None:
        if self._popup_anchor is None:
            self._send_renderer({"type": "anchor", "default": True})
            return
        x, y = self._popup_anchor
        self._send_renderer({"type": "anchor", "x": x, "y": y})

    # ------------------------------------------------------- thread-safe API
    def set_status(self, state: str, detail: str = "") -> None:
        self._queue.put(("status", state, detail))

    def set_transcript(self, text: str, *, heard: bool = True) -> None:
        self._queue.put(("transcript", text, bool(heard)))

    def set_reply(self, text: str) -> None:
        self._queue.put(("reply", text, ""))

    def set_last_action(self, text: str) -> None:
        """Record the last handled action for the status detail line."""
        value = " ".join(str(text or "").split())[:160]
        self._last_action = value
        self._queue.put(("last_action", value, ""))

    def show(self, reason: str = "other") -> None:
        try:
            popup_debug.log_show_request(
                str(reason or "other"),
                visible=self._visible,
                current_state=self._current_state,
                queue_size=self._queue.qsize(),
            )
        except Exception:
            log.exception("Could not record HUD show request")
        self._queue.put(("visibility", True, str(reason or "other")))

    def hide(self) -> None:
        self._queue.put(("visibility", False, ""))

    def reload_popup_anchor(self) -> None:
        self._queue.put(("anchor", config.load_popup_anchor(), ""))

    def start_followup_countdown(self, duration_seconds: float) -> None:
        self._queue.put(("countdown_start", float(duration_seconds), ""))

    def clear_followup_countdown(self) -> None:
        self._queue.put(("countdown_clear", 0.0, ""))

    def show_content_text(
        self,
        text: str,
        *,
        frames: list[str] | None = None,
        interval_ms: int | None = None,
        big: bool = False,
    ) -> None:
        clean_frames = [str(frame) for frame in (frames or []) if str(frame)]
        self._queue.put(
            ("content_text", str(text), (clean_frames, interval_ms or 0, bool(big)))
        )

    def show_content_ascii_frames(
        self,
        title: str,
        frames: list[str],
        fps: float = 2.0,
    ) -> None:
        clean_frames = [str(frame) for frame in (frames or []) if str(frame)]
        if not clean_frames:
            return
        self._queue.put(
            (
                "content_ascii_frames",
                str(title or ""),
                (clean_frames, max(0.5, float(fps or 2.0))),
            )
        )

    def show_content_image(self, path: str) -> None:
        self._queue.put(("content_image", str(path), ""))

    def show_content_face(self) -> None:
        self._queue.put(("content_face", "", ""))

    def show_content_scene(self, scene: str = "bouquet", params: dict | None = None) -> None:
        payload = ""
        if params:
            payload = json.dumps(params, separators=(",", ":"), sort_keys=True)
        self._queue.put(("content_scene", str(scene or "bouquet"), payload))

    def hide_content_face(self) -> None:
        self._queue.put(("content_face_hide", "", ""))

    def hide_content(self) -> None:
        self._queue.put(("content_hide", "", ""))

    def clear_content(self) -> None:
        self._queue.put(("content_clear", "", ""))

    def dismiss_content(self) -> None:
        self._queue.put(("content_dismiss", "", ""))

    def set_voice_hint(self, text: str) -> None:
        pass

    def set_voice_status(self, mode: str, locked: bool = False) -> None:
        self._queue.put(("voice_status", str(mode or "xtts"), bool(locked)))

    def _format_status_detail(self) -> str:
        detail = self._status_detail or ""
        last_action = getattr(self, "_last_action", "")
        if last_action:
            detail = f"{detail} | Last action: {last_action}" if detail else f"Last action: {last_action}"
        if not detail:
            return self._voice_status
        if self._voice_status in detail:
            return detail
        return f"{detail} | {self._voice_status}"

    def set_typed_command_handler(self, handler: Callable[[str], None]) -> None:
        self._on_typed_command = handler

    def set_transcript_review_cancel_handler(self, handler: Callable[[int], None]) -> None:
        self._on_transcript_review_cancel = handler

    def set_content_state_handler(self, handler: Callable[[str, object], None]) -> None:
        self._on_content_state = handler

    def set_status_change_handler(self, handler: Callable[[str], None]) -> None:
        self._on_status_change = handler

    @property
    def is_transcript_review_open(self) -> bool:
        """True from a review request until it is sent or cancelled."""
        return self._review_generation is not None or self._review_pending is not None

    def review_transcript(
        self, text: str, generation: int, seconds: float = 2.0
    ) -> None:
        self._review_pending = int(generation)
        self._queue.put(
            ("transcript_review", text, (int(generation), max(0.1, float(seconds))))
        )

    # ----------------------------------------------------------- Tk-thread API
    def _poll_queue(self) -> None:
        if self._closing:
            return
        try:
            while True:
                kind, value, extra = self._queue.get_nowait()
                if kind == "status":
                    self._apply_status(value, extra)
                elif kind == "voice_status":
                    mode = str(value or "xtts").strip().lower()
                    if mode == "edge":
                        self._voice_status = "Voice: Edge (locked)" if extra else "Voice: Edge"
                    elif mode == "ellie_voice":
                        self._voice_status = (
                            "Voice: Ellie (locked)" if extra else "Voice: Ellie"
                        )
                    else:
                        self._voice_status = "Voice: XTTS (locked)" if extra else "Voice: XTTS"
                    self._send_renderer(
                        {
                            "type": "status",
                            "status": self._current_state,
                            "detail": self._format_status_detail(),
                        }
                    )
                    if self._on_status_change is not None:
                        try:
                            self._on_status_change(self._current_state)
                        except Exception:
                            log.exception("HUD status change callback failed")
                elif kind == "transcript":
                    self._transcript = value or "…"
                    self._send_renderer(
                        {"type": "transcript", "text": self._transcript, "heard": bool(extra)}
                    )
                elif kind == "transcript_review":
                    generation, seconds = extra
                    self._countdown_end = 0.0
                    self._countdown_total = 0.0
                    self._countdown_detail = ""
                    self._send_renderer({"type": "countdown_clear"})
                    self._transcript = value or "…"
                    self._review_generation = generation
                    self._review_pending = None
                    if not self._visible:
                        self._visible = True
                        self._send_renderer({"type": "visibility", "visible": True})
                    self._send_renderer(
                        {
                            "type": "transcript_review",
                            "text": self._transcript,
                            "generation": generation,
                            "seconds": seconds,
                        }
                    )
                elif kind == "reply":
                    self._reply = value or "…"
                    self._send_renderer({"type": "reply", "text": self._reply})
                elif kind == "last_action":
                    self._last_action = value or ""
                    self._send_renderer(
                        {
                            "type": "status",
                            "status": self._current_state,
                            "detail": self._format_status_detail(),
                        }
                    )
                elif kind == "visibility":
                    self._apply_visibility(bool(value), extra or "other")
                elif kind == "anchor":
                    self._popup_anchor = value
                    self._send_popup_anchor()
                elif kind == "countdown_start":
                    duration = max(0.1, float(value))
                    self._countdown_total = duration
                    self._countdown_end = time.monotonic() + duration
                    self._countdown_detail = ""
                    self._send_renderer({"type": "countdown_start", "seconds": duration})
                elif kind == "countdown_clear":
                    self._countdown_end = 0.0
                    self._countdown_total = 0.0
                    self._countdown_detail = ""
                    self._send_renderer({"type": "countdown_clear"})
                elif kind == "content_text":
                    payload = {"type": "content_text", "text": value}
                    frames, interval_ms, big = extra or ([], 0, False)
                    if frames:
                        payload["frames"] = frames
                    if interval_ms:
                        payload["interval_ms"] = int(interval_ms)
                    if big:
                        payload["big"] = True
                    self._send_renderer(payload)
                elif kind == "content_ascii_frames":
                    frames, fps = extra
                    self._send_renderer(
                        {
                            "type": "content_ascii_frames",
                            "title": value,
                            "frames": frames,
                            "fps": fps,
                        }
                    )
                elif kind == "content_image":
                    self._send_renderer({"type": "content_image", "path": value})
                elif kind == "content_face":
                    self._send_renderer({"type": "content_face"})
                elif kind == "content_scene":
                    message = {"type": "content_scene", "scene": value}
                    if extra:
                        try:
                            message["params"] = json.loads(extra)
                        except (TypeError, ValueError):
                            log.warning("Ignoring malformed scene params: %r", extra)
                    self._send_renderer(message)
                elif kind == "content_face_hide":
                    self._send_renderer({"type": "content_face_hide"})
                elif kind == "content_hide":
                    self._send_renderer({"type": "content_hide"})
                elif kind == "content_clear":
                    self._send_renderer({"type": "content_clear"})
                elif kind == "content_dismiss":
                    self._send_renderer({"type": "content_dismiss"})
        except queue.Empty:
            pass

        try:
            while True:
                event, value = self._renderer_events.get_nowait()
                if event == "renderer_close":
                    self._handle_window_x()
                elif event == "renderer_exit" and not self._closing:
                    log.error("Ellie popup renderer exited unexpectedly (code=%s).", value)
                    self._renderer_failed = True
                elif event == "input_open":
                    self._visible = True
                elif event == "typed_command":
                    self._review_generation = None
                    self._review_pending = None
                    if self._on_typed_command is None:
                        log.error("Typed command received before the assistant handler was ready.")
                        continue
                    try:
                        self._on_typed_command(value)
                    except Exception:
                        log.exception("Could not submit typed command to Ellie.")
                elif event == "transcript_review_cancelled":
                    if value == self._review_generation:
                        self._review_generation = None
                        self._review_pending = None
                        if self._on_transcript_review_cancel is None:
                            log.error("Transcript review was cancelled before its handler was ready.")
                            continue
                        try:
                            self._on_transcript_review_cancel(value)
                        except Exception:
                            log.exception("Could not cancel Ellie transcript review.")
                elif event in ("content_pin", "content_shown", "content_closed"):
                    if self._on_content_state is None:
                        continue
                    try:
                        self._on_content_state(event, value)
                    except Exception:
                        log.exception("Could not update content window state.")
        except queue.Empty:
            pass

        if not self._closing:
            self._tick_countdown()
            self._root.after(50, self._poll_queue)

    def _tick_countdown(self) -> None:
        if self._countdown_end <= 0.0 or self._countdown_total <= 0.0:
            return
        remaining = max(0.0, self._countdown_end - time.monotonic())
        if self._current_state == "Listening":
            detail = f"Listening for follow-up... {int(remaining + 0.9)}s  (say 'stop' to dismiss)"
            if detail != self._countdown_detail:
                self._countdown_detail = detail
                self._status_detail = detail
                self._send_renderer(
                    {
                        "type": "status",
                        "status": self._current_state,
                        "detail": self._format_status_detail(),
                    }
                )
                if self._on_status_change is not None:
                    try:
                        self._on_status_change(self._current_state)
                    except Exception:
                        log.exception("HUD status change callback failed")
        if remaining <= 0.0:
            self._countdown_end = 0.0
            self._countdown_total = 0.0

    def _apply_visibility(self, show: bool, reason: str = "other") -> None:
        if self._closing:
            return
        tk_state, viewable = self._debug_tk_state()
        popup_debug.log_visibility(
            "enter",
            show=bool(show),
            reason=reason,
            allowed=(reason in _ALLOWED_SHOW_REASONS) if show else None,
            visible=self._visible,
            tk_state=tk_state,
            viewable=viewable,
            extra=f"current_state={self._current_state!r}",
        )
        if show:
            allowed = reason in _ALLOWED_SHOW_REASONS
            log.info("HUD show requested (reason=%s, allowed=%s).", reason, allowed)
            if not allowed:
                popup_debug.log_visibility(
                    "ignore",
                    show=True,
                    reason=reason,
                    allowed=False,
                    visible=self._visible,
                    tk_state=tk_state,
                    viewable=viewable,
                )
                return
            if self._review_generation is not None or self._review_pending is not None:
                self._send_renderer({"type": "transcript_review_cancel"})
                self._review_generation = None
                self._review_pending = None
            if not self._visible:
                self._visible = True
                self._send_renderer({"type": "visibility", "visible": True})
            state = "exit-shown"
        else:
            if self._review_generation is not None or self._review_pending is not None:
                self._send_renderer({"type": "transcript_review_cancel"})
                self._review_generation = None
                self._review_pending = None
            if self._visible:
                self._visible = False
                self._send_renderer({"type": "visibility", "visible": False})
            state = "exit-hidden"
        tk_state, viewable = self._debug_tk_state()
        popup_debug.log_visibility(
            state,
            show=bool(show),
            reason=reason,
            visible=self._visible,
            tk_state=tk_state,
            viewable=viewable,
            extra=f"current_state={self._current_state!r}",
        )

    def _debug_tk_state(self) -> tuple[str, str]:
        try:
            return str(self._root.state()), str(self._root.winfo_viewable())
        except tk.TclError:
            return "", ""

    def _handle_window_x(self) -> None:
        if self._hide_on_close:
            self._apply_visibility(False)
            return
        self._handle_close()

    def _apply_status(self, state: str, detail: str) -> None:
        if state not in STATE_COLORS:
            state = "Listening"
        self._current_state = state
        self._status_color = STATE_COLORS[state]
        self._status_detail = detail or STATE_DEFAULT_DETAIL.get(state, "")
        if state != "Listening":
            self._countdown_end = 0.0
            self._countdown_total = 0.0
            self._countdown_detail = ""
        self._send_renderer(
            {
                "type": "status",
                "status": self._current_state,
                "detail": self._format_status_detail(),
            }
        )
        if self._on_status_change is not None:
            try:
                self._on_status_change(self._current_state)
            except Exception:
                log.exception("HUD status change callback failed")

    def _watch_external_close(self) -> None:
        if self._closing:
            return
        if self._external_close is not None:
            try:
                if self._external_close():
                    self._handle_close()
                    return
            except Exception:
                log.exception("Error checking external HUD close request")
        self._root.after(150, self._watch_external_close)

    def _handle_close(self) -> None:
        if self._closing:
            return
        self._closing = True
        if self._on_close is not None:
            try:
                self._on_close()
            except Exception:
                log.exception("Error in HUD close callback")
        if self._renderer is not None:
            self._renderer.close()
        try:
            self._root.destroy()
        except tk.TclError:
            pass

    # ------------------------------------------------------------------ run
    def run(self) -> None:
        """Enter the Tk event loop used to serialize state updates."""
        try:
            self._root.mainloop()
        except KeyboardInterrupt:
            self._handle_close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    hud = HUD(start_hidden=False)
    hud.set_status("Listening", "Demo mode")
    hud.set_transcript("Open notepad")
    hud.set_reply("Opening Notepad.")
    hud.run()
