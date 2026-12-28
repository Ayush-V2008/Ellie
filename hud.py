"""Small always-on-top Tkinter HUD for Ellie.

Tkinter must own the main thread. Other threads call the thread-safe
``set_status`` / ``set_transcript`` / ``set_reply`` methods, which enqueue
updates that are applied by ``_poll_queue`` on the Tk thread.
"""

from __future__ import annotations

import ctypes
import logging
import os
import queue
import time
import tkinter as tk
from tkinter import ttk
from typing import Callable

import config
import popup_debug

log = logging.getLogger(__name__)

# Palette
BG = "#0b0f14"
PANEL = "#111821"
DIVIDER = "#1e2a38"
TEXT = "#e6edf3"
MUTED = "#7d8da1"
SUBTLE = "#526174"
ACCENT = "#3ddc97"
AMBER = "#f5b942"
BLUE = "#4da6ff"
RED = "#ff5d5d"
GREY = "#8b98a5"

STATE_COLORS = {
    "Starting": GREY,
    "Idle": GREY,
    "Paused": MUTED,
    "Listening": ACCENT,
    "Looking": BLUE,
    "Thinking": AMBER,
    "Speaking": BLUE,
    "Error": RED,
}

STATE_DEFAULT_DETAIL = {
    "Starting": "Starting up...",
    "Idle": "Say 'Hey Ellie' or press the hotkey",
    "Paused": "Paused — press Ctrl+Alt+E to resume",
    "Listening": "Say 'Hey Ellie' or press the hotkey",
    "Looking": "Looking at your screen...",
    "Thinking": "Working on it...",
    "Speaking": "Replying...",
    "Error": "",
}

WELCOME_TRANSCRIPT = f"Say 'Hey Ellie' or press {config.HOTKEY.upper()} to talk."
WELCOME_REPLY = "Hey, I'm Ellie. What's up?"

_SW_SHOWNOACTIVATE = 4
_ALLOWED_SHOW_REASONS = {"wake_word", "f9"}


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
        self._queue: "queue.Queue[tuple]" = queue.Queue()
        self._closing = False
        self._visible = False
        self._current_state = "Starting"
        self._status_color = GREY
        self._countdown_end = 0.0
        self._countdown_total = 0.0
        self._reply_wheel_remainder = 0.0

        self._root = tk.Tk()
        self._root.title(config.APP_NAME)
        self._root.configure(bg=BG)
        self._root.protocol("WM_DELETE_WINDOW", self._handle_window_x)
        self._root.bind("<Control-q>", lambda _event: self._handle_close())
        self._root.bind("<Control-Q>", lambda _event: self._handle_close())
        self._apply_window_icon()

        width = int(config.HUD_WIDTH)
        height = int(config.HUD_HEIGHT)
        self._root.update_idletasks()
        screen_w = self._root.winfo_screenwidth()
        x = max(0, screen_w - width - int(config.HUD_MARGIN_RIGHT))
        y = max(0, int(config.HUD_MARGIN_TOP))
        self._root.geometry(f"{width}x{height}+{x}+{y}")
        self._root.minsize(350, 255)
        self._root.resizable(True, True)
        try:
            self._root.attributes("-alpha", float(config.HUD_ALPHA))
        except tk.TclError:
            pass

        self._build_ui()
        self._root.bind("<Configure>", self._on_resize)
        self._root.bind("<MouseWheel>", self._on_reply_mousewheel, add="+")
        self._apply_dark_titlebar()
        if start_hidden:
            self._root.withdraw()
            self._visible = False
        else:
            try:
                self._root.attributes("-topmost", bool(config.HUD_TOPMOST))
            except tk.TclError:
                pass
            self._visible = True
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
            pass

    def _apply_window_icon(self) -> None:
        ico_path = config.BASE_DIR / "assets" / "ellie.ico"
        if ico_path.is_file():
            try:
                self._root.iconbitmap(str(ico_path))
            except Exception:
                pass

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        font = config.HUD_FONT
        outer = tk.Frame(self._root, bg=BG, padx=16, pady=11)
        outer.pack(fill="both", expand=True)
        outer.grid_columnconfigure(0, weight=1)
        outer.grid_rowconfigure(4, weight=1, minsize=42)  # last transcript
        outer.grid_rowconfigure(6, weight=1, minsize=62)  # last reply

        # Header row: coloured dot + title + status.
        header = tk.Frame(outer, bg=BG)
        header.grid(row=0, column=0, sticky="ew")
        header.grid_columnconfigure(1, weight=1)

        self._dot = tk.Canvas(header, width=14, height=14, bg=BG, highlightthickness=0, bd=0)
        self._dot.grid(row=0, column=0, padx=(0, 8), pady=(2, 0))
        self._dot_id = self._dot.create_oval(2, 2, 12, 12, fill=GREY, outline="")

        tk.Label(
            header, text="ELLIE", bg=BG, fg=TEXT, font=(font, 12, "bold")
        ).grid(row=0, column=1, sticky="w")

        self._status_var = tk.StringVar(value="Starting")
        self._status_label = tk.Label(
            header, textvariable=self._status_var, bg=BG, fg=GREY, font=(font, 10, "bold")
        )
        self._status_label.grid(row=0, column=2, sticky="e")

        self._detail_var = tk.StringVar(value=STATE_DEFAULT_DETAIL["Starting"])
        self._detail_label = tk.Label(
            outer, textvariable=self._detail_var, bg=BG, fg=SUBTLE, font=(font, 8), anchor="w", justify="left"
        )
        self._detail_label.grid(row=1, column=0, sticky="ew", pady=(3, 7))

        tk.Frame(outer, bg=DIVIDER, height=1).grid(row=2, column=0, sticky="ew", pady=(0, 8))

        # Subtle countdown bar shown only during follow-up listening window.
        self._countdown_canvas = tk.Canvas(outer, height=3, bg=DIVIDER, highlightthickness=0, bd=0)
        self._countdown_rect = self._countdown_canvas.create_rectangle(0, 0, 0, 3, fill=ACCENT, outline="")
        self._countdown_canvas.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        self._countdown_canvas.grid_remove()

        tk.Label(outer, text="YOU", bg=BG, fg=MUTED, font=(font, 8, "bold"), anchor="w").grid(
            row=3, column=0, sticky="w", pady=(0, 2)
        )

        self._transcript_var = tk.StringVar(value=WELCOME_TRANSCRIPT)
        self._transcript_label = tk.Label(
            outer,
            textvariable=self._transcript_var,
            bg=BG,
            fg="#c7d2de",
            font=(font, 10),
            anchor="nw",
            justify="left",
            wraplength=340,
        )
        self._transcript_label.grid(row=4, column=0, sticky="new", pady=(0, 7))

        tk.Label(outer, text="ELLIE", bg=BG, fg=MUTED, font=(font, 8, "bold"), anchor="w").grid(
            row=5, column=0, sticky="w", pady=(0, 2)
        )
        reply_frame = tk.Frame(outer, bg=BG)
        reply_frame.grid(row=6, column=0, sticky="nsew", pady=(0, 6))
        reply_frame.grid_columnconfigure(0, weight=1)
        reply_frame.grid_rowconfigure(0, weight=1)
        style = ttk.Style(self._root)
        style.configure(
            "Ellie.Vertical.TScrollbar",
            width=6,
            arrowsize=6,
            background=DIVIDER,
            troughcolor=BG,
            bordercolor=BG,
            lightcolor=BG,
            darkcolor=BG,
        )
        self._reply_scrollbar = ttk.Scrollbar(
            reply_frame,
            orient="vertical",
            style="Ellie.Vertical.TScrollbar",
        )
        self._reply_text = tk.Text(
            reply_frame,
            bg=BG,
            fg=TEXT,
            font=(font, 10),
            wrap="word",
            height=3,
            padx=0,
            pady=0,
            borderwidth=0,
            highlightthickness=0,
            insertwidth=0,
            yscrollcommand=self._on_reply_scroll,
        )
        self._reply_text.grid(row=0, column=0, sticky="nsew")
        self._reply_text.configure(state="normal")
        self._reply_text.insert("1.0", WELCOME_REPLY)
        self._reply_text.configure(state="disabled")
        self._reply_scrollbar.configure(command=self._reply_text.yview)
        self._reply_scrollbar.grid(row=0, column=1, sticky="ns")
        self._reply_scrollbar.grid_remove()
        self._reply_frame = reply_frame

        hotkey = config.HOTKEY.upper()
        hint = f"Hey {config.APP_NAME}  ·  {hotkey} PTT  ·  Ctrl+Alt+E toggle"

        tk.Label(outer, text=hint, bg=BG, fg=SUBTLE, font=(font, 8), anchor="w").grid(
            row=7, column=0, sticky="w", pady=(4, 0)
        )

        self._outer = outer
        self._apply_wraplength(int(config.HUD_WIDTH))

    def _on_resize(self, event) -> None:
        if event.widget is self._root:
            self._apply_wraplength(event.width)

    def _apply_wraplength(self, width: int) -> None:
        wrap = max(250, int(width) - 44)
        self._transcript_label.configure(wraplength=wrap)

    def _on_reply_scroll(self, first: str, last: str) -> None:
        self._reply_scrollbar.set(first, last)
        if float(last) - float(first) < 0.999:
            if not self._reply_scrollbar.winfo_ismapped():
                self._reply_scrollbar.grid()
        elif self._reply_scrollbar.winfo_ismapped():
            self._reply_scrollbar.grid_remove()

    def _on_reply_mousewheel(self, event) -> str | None:
        if not self._reply_scrollbar.winfo_ismapped():
            return None
        self._reply_wheel_remainder -= float(event.delta) / 120.0
        steps = int(self._reply_wheel_remainder)
        if steps:
            self._reply_wheel_remainder -= steps
            self._reply_text.yview_scroll(steps, "units")
        return "break"

    def _apply_reply(self, text: str) -> None:
        first, last = self._reply_text.yview()
        was_near_bottom = last >= 0.98
        self._reply_text.configure(state="normal")
        self._reply_text.delete("1.0", "end")
        self._reply_text.insert("1.0", text or "…")
        self._reply_text.configure(state="disabled")
        if was_near_bottom:
            self._reply_text.yview_moveto(1.0)
        else:
            self._reply_text.yview_moveto(first)

    def _apply_dark_titlebar(self) -> None:
        if os.name != "nt":
            return
        try:
            from ctypes import wintypes

            self._root.update_idletasks()
            user32 = ctypes.windll.user32
            dwmapi = ctypes.windll.dwmapi
            user32.GetParent.argtypes = [wintypes.HWND]
            user32.GetParent.restype = wintypes.HWND
            hwnd = user32.GetParent(self._root.winfo_id())
            if not hwnd:
                return
            enabled = ctypes.c_int(1)
            # 20 = DWMWA_USE_IMMERSIVE_DARK_MODE (Win10 2004+), 19 = older builds.
            for attribute in (20, 19):
                try:
                    dwmapi.DwmSetWindowAttribute(
                        wintypes.HWND(hwnd),
                        ctypes.c_uint(attribute),
                        ctypes.byref(enabled),
                        ctypes.sizeof(enabled),
                    )
                except Exception:
                    pass
        except Exception:
            pass

    # ------------------------------------------------------- thread-safe API
    def set_status(self, state: str, detail: str = "") -> None:
        self._queue.put(("status", state, detail))

    def set_transcript(self, text: str) -> None:
        self._queue.put(("transcript", text, ""))

    def set_reply(self, text: str) -> None:
        self._queue.put(("reply", text, ""))

    def show(self, reason: str = "other") -> None:
        try:
            popup_debug.log_show_request(
                str(reason or "other"),
                visible=self._visible,
                current_state=self._current_state,
                queue_size=self._queue.qsize(),
            )
        except Exception:
            pass
        self._queue.put(("visibility", True, str(reason or "other")))

    def _debug_tk_state(self) -> tuple[str, str]:
        try:
            return str(self._root.state()), str(self._root.winfo_viewable())
        except Exception:
            return "", ""

    def hide(self) -> None:
        self._queue.put(("visibility", False, ""))

    def start_followup_countdown(self, duration_seconds: float) -> None:
        self._queue.put(("countdown_start", float(duration_seconds), ""))

    def clear_followup_countdown(self) -> None:
        self._queue.put(("countdown_clear", 0.0, ""))

    def set_voice_hint(self, text: str) -> None:  # reserved for future use
        pass

    # ----------------------------------------------------------- Tk-thread UI
    def _poll_queue(self) -> None:
        if self._closing:
            return
        try:
            while True:
                kind, value, extra = self._queue.get_nowait()
                if kind == "status":
                    self._apply_status(value, extra)
                elif kind == "transcript":
                    self._transcript_var.set(value or "…")
                elif kind == "reply":
                    self._apply_reply(value)
                elif kind == "visibility":
                    self._apply_visibility(bool(value), extra or "other")
                elif kind == "countdown_start":
                    dur = max(0.1, float(value))
                    self._countdown_total = dur
                    self._countdown_end = time.monotonic() + dur
                    self._countdown_canvas.grid()
                elif kind == "countdown_clear":
                    self._countdown_end = 0.0
                    self._countdown_total = 0.0
                    self._countdown_canvas.grid_remove()
        except queue.Empty:
            pass
        if not self._closing:
            self._tick_countdown()
            self._root.after(50, self._poll_queue)

    def _tick_countdown(self) -> None:
        if self._countdown_end <= 0.0 or self._countdown_total <= 0.0:
            return
        remaining = max(0.0, self._countdown_end - time.monotonic())
        ratio = min(1.0, remaining / self._countdown_total)
        w = max(1, self._countdown_canvas.winfo_width())
        self._countdown_canvas.coords(self._countdown_rect, 0, 0, int(w * ratio), 3)
        if self._current_state == "Listening":
            self._detail_var.set(f"Listening for follow-up... {int(remaining + 0.9)}s  (say 'stop' to dismiss)")
        if remaining <= 0.0:
            self._countdown_end = 0.0
            self._countdown_total = 0.0
            self._countdown_canvas.grid_remove()

    def _apply_visibility(self, show: bool, reason: str = "other") -> None:
        if self._closing:
            return
        before_tk, before_view = self._debug_tk_state()
        popup_debug.log_visibility(
            "enter",
            show=bool(show),
            reason=reason,
            allowed=(reason in _ALLOWED_SHOW_REASONS) if show else None,
            visible=self._visible,
            tk_state=before_tk,
            viewable=before_view,
            extra=f"current_state={self._current_state!r}",
        )
        if show:
            allowed = reason in _ALLOWED_SHOW_REASONS
            log.info("HUD show requested (reason=%s, allowed=%s).", reason, allowed)
            if not allowed:
                after_tk, after_view = self._debug_tk_state()
                popup_debug.log_visibility(
                    "ignore",
                    show=True,
                    reason=reason,
                    allowed=False,
                    visible=self._visible,
                    tk_state=after_tk,
                    viewable=after_view,
                )
                return
            if not self._visible:
                self._visible = True
                try:
                    self._root.deiconify()
                    if os.name == "nt":
                        from ctypes import wintypes

                        self._root.update_idletasks()
                        user32 = ctypes.windll.user32
                        user32.GetParent.argtypes = [wintypes.HWND]
                        user32.GetParent.restype = wintypes.HWND
                        hwnd = user32.GetParent(self._root.winfo_id()) or self._root.winfo_id()
                        user32.ShowWindow(wintypes.HWND(hwnd), _SW_SHOWNOACTIVATE)
                    self._root.attributes("-topmost", bool(config.HUD_TOPMOST))
                    self._root.lift()
                except tk.TclError:
                    pass
            after_tk, after_view = self._debug_tk_state()
            popup_debug.log_visibility(
                "exit-shown",
                show=True,
                reason=reason,
                allowed=True,
                visible=self._visible,
                tk_state=after_tk,
                viewable=after_view,
                extra=f"current_state={self._current_state!r}",
            )
        else:
            if self._visible:
                self._visible = False
                try:
                    self._root.attributes("-topmost", False)
                    self._root.withdraw()
                except tk.TclError:
                    pass
            after_tk, after_view = self._debug_tk_state()
            popup_debug.log_visibility(
                "exit-hidden",
                show=False,
                reason=reason,
                visible=self._visible,
                tk_state=after_tk,
                viewable=after_view,
                extra=f"current_state={self._current_state!r}",
            )

    def _handle_window_x(self) -> None:
        if self._hide_on_close:
            self._apply_visibility(False)
            return
        self._handle_close()

    def _apply_status(self, state: str, detail: str) -> None:
        state = state if state in STATE_COLORS else "Listening"
        color = STATE_COLORS[state]
        self._current_state = state
        self._status_color = color
        self._status_var.set(state)
        self._status_label.configure(fg=color)
        self._dot.itemconfigure(self._dot_id, fill=color)
        if detail is None:
            detail = STATE_DEFAULT_DETAIL.get(state, "")
        self._detail_var.set(detail or STATE_DEFAULT_DETAIL.get(state, ""))

    def _watch_external_close(self) -> None:
        if self._closing:
            return
        if self._external_close is not None:
            try:
                if self._external_close():
                    self._handle_close()
                    return
            except Exception:
                pass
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
        try:
            self._root.destroy()
        except tk.TclError:
            pass

    # ------------------------------------------------------------------ run
    def run(self) -> None:
        """Enter the Tk main loop (blocking, main thread only)."""
        try:
            self._root.mainloop()
        except KeyboardInterrupt:
            self._handle_close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    hud = HUD()
    hud.set_status("Listening", "Demo mode")
    hud.set_transcript("Open notepad")
    hud.set_reply("Opening Notepad.")
    hud.run()
