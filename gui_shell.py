"""Standalone mock GUI shell for Ellie; it does not start assistant services."""

from __future__ import annotations

import math
import os
import time
import tkinter as tk
from tkinter import messagebox, ttk

import config
from local_commands import COMMON_APPS

BG = "#0b1115"
SURFACE = "#111a1f"
SURFACE_HI = "#172329"
EDGE = "#203039"
TEXT = "#e8f0ed"
MUTED = "#91a39c"
DIM = "#52625c"
GREEN = "#39e58c"
GREEN_BRIGHT = "#70ffad"
AMBER = "#f4bd58"
BLUE = "#58b8ff"
OFFLINE = "#68736f"

BOOT_STEPS = ("Loading brain", "Starting voice", "Warming ears", "Preparing interface")
BOOT_STEP_SECONDS = 1.5
DEMO_STATES = ("Idle", "Listening", "Thinking", "Speaking")


def command_groups() -> tuple[tuple[str, tuple[tuple[str, str], ...]], ...]:
    apps = ", ".join(sorted(spec.display_name for spec in COMMON_APPS.values()))
    return (
        ("APPS", (
            ("Open / launch / start / run <app>", f"Common built-ins: {apps}. Installed Start Menu apps are also indexed."),
            ("Close / quit / exit <app>", "Close a matched running app or window."),
        )),
        ("SYSTEM", (
            ("Volume up / increase volume / volume badhao", "Raise system volume; increase/up can include a level from 0 to 100."),
            ("Volume down / decrease volume / volume kam karo", "Lower system volume; decrease/down can include a level from 0 to 100."),
            ("Set volume to <0-100>", "Set a numeric level. Also: mute, mute volume, mute audio, unmute, unmute audio."),
            ("Brightness up / increase brightness / brightness badhao", "Raise internal display brightness by 10; roshni badhao also works."),
            ("Brightness down / decrease brightness / brightness kam karo", "Lower internal display brightness by 10; roshni kam karo also works."),
            ("Set brightness to <0-100>", "Set internal display brightness."),
            ("Battery status / check battery", "Also: battery percentage/level/status, what's my battery, how much battery is left."),
            ("Lock PC / lock computer / lock screen", "Also: lock laptop or lock Windows. Ellie asks for confirmation."),
            ("Shut down / power off / turn off the PC", "Also supports computer, laptop, system, or Windows. Ellie asks for confirmation."),
            ("Power saver / battery saver", "Turn on, enable, activate, switch to, or start power saver mode."),
            ("Set timer for <N> seconds/minutes/hours", "A new timer replaces the existing timer; '<N> minutes ka timer lagao' also works."),
            ("Cancel timer", "Cancel the active timer; 'timer band karo' also works."),
            ("How much time is left?", "Read remaining time on the active timer; 'timer mein kitna time bacha hai' also works."),
            ("What time is it? / what is the date? / what day is it?", "Read local time, date, or weekday; Hindi time/date/day phrases are also recognized."),
            ("Take a screenshot", "Save a screenshot locally."),
        )),
        ("MEMORY", (
            ("Remember <thing>", "Save a fact or preference to the local profile."),
            ("Forget <thing>", "Remove a matching profile entry; close spelling variants are matched."),
            ("Actually, I like/love/prefer/hate/dislike/don't like <thing>", "Correct a saved preference."),
            ("What do you remember?", "Summarize saved profile entries."),
        )),
        ("VOICE", (
            ("Hey Ellie", f"Wake phrase. Push-to-talk hotkey: {config.HOTKEY.upper()}."),
            ("Switch to Gemini / Qwen / Auto mode", "Also: change, set, go, or use a model/mode to Gemini, Qwen, or Auto."),
            ("Load voice / wake up", "Load the voice model."),
            ("Unload voice / free the GPU / go to sleep", "Unload the voice model."),
            ("What do you see? / look at my screen / read this", "Also: what's on my screen, check this, describe my screen, or fix this error."),
            ("Stop / stop listening / that's all / bye Ellie", "Also: bye, goodbye Ellie, never mind, dismiss; ends the current follow-up."),
        )),
        ("FUN", (
            ("Play / pause / play pause", "Send the matching Windows media key; 'gaana chalao' and 'gaana pause karo' also work."),
            ("Next song / next track", "Skip to the next track; 'agla gaana' also works."),
            ("Previous song / previous track", "Return to the previous track; 'pichla gaana' also works."),
            ("Stop music", "Send the media stop key; 'gaana band karo' also works."),
            ("Search YouTube for <query> / play <query> on YouTube", "Also: find, look up, browse, or search a query on YouTube."),
            ("Search Google for <query>", "Also: find, look up, or Google-search a query."),
        )),
    )


class EllieShell:
    def __init__(self, root: tk.Tk | None = None) -> None:
        self.root = root or tk.Tk()
        self.root.title("Ellie")
        self.root.configure(bg=BG)
        self.root.geometry("940x700")
        self.root.minsize(820, 620)
        self.root.protocol("WM_DELETE_WINDOW", self._exit_shell)

        self._state = "Offline"
        self._visual_state = "Offline"
        self._ready = False
        self._paused = False
        self._boot_started = 0.0
        self._boot_after_id: str | None = None
        self._animation_after_id: str | None = None
        self._tray = None
        self._phase = 0.0

        self._build_ui()
        self._animate()

    def _build_ui(self) -> None:
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(
            "Ellie.TCombobox",
            fieldbackground=SURFACE_HI,
            background=SURFACE_HI,
            foreground=TEXT,
            arrowcolor=GREEN,
            bordercolor=EDGE,
        )
        style.map(
            "Ellie.TCombobox",
            fieldbackground=[("disabled", SURFACE), ("readonly", SURFACE_HI)],
            foreground=[("disabled", DIM), ("readonly", TEXT)],
        )
        style.configure(
            "Ellie.Vertical.TScrollbar",
            background=EDGE,
            troughcolor=BG,
            bordercolor=BG,
            arrowcolor=MUTED,
            lightcolor=EDGE,
            darkcolor=EDGE,
        )
        self.root.grid_columnconfigure(0, weight=1)
        self.root.grid_rowconfigure(1, weight=1)

        header = tk.Frame(self.root, bg=BG, padx=30, pady=20)
        header.grid(row=0, column=0, sticky="ew")
        header.grid_columnconfigure(1, weight=1)

        tk.Label(header, text="ELLIE", bg=BG, fg=TEXT, font=("Segoe UI", 19, "bold")).grid(
            row=0, column=0, sticky="w"
        )
        tk.Label(header, text="PERSONAL AI COMPANION", bg=BG, fg=DIM, font=("Segoe UI", 8, "bold")).grid(
            row=1, column=0, sticky="w", pady=(1, 0)
        )
        self.status_var = tk.StringVar(value="Offline")
        self.status_label = tk.Label(
            header, textvariable=self.status_var, bg=SURFACE, fg=OFFLINE,
            font=("Segoe UI", 10, "bold"), padx=13, pady=8,
        )
        self.status_label.grid(row=0, column=2, rowspan=2, padx=(0, 12))
        self._button(header, "HELP", self._show_help, width=9).grid(row=0, column=3, rowspan=2)

        content = tk.Frame(self.root, bg=BG, padx=30)
        content.grid(row=1, column=0, sticky="nsew")
        content.grid_columnconfigure(0, weight=1)
        content.grid_rowconfigure(0, weight=1)

        center = tk.Frame(content, bg=BG)
        center.grid(row=0, column=0, sticky="nsew")
        center.grid_columnconfigure(0, weight=1)
        center.grid_rowconfigure(0, weight=1)

        self.logo_canvas = tk.Canvas(
            center, width=390, height=330, bg=BG, highlightthickness=0, cursor="hand2"
        )
        self.logo_canvas.grid(row=0, column=0, sticky="s")
        self.logo_canvas.bind("<Button-1>", self._cycle_demo_state)
        self.logo_canvas.bind("<Configure>", lambda _event: self._draw_logo())

        self.center_title_var = tk.StringVar(value="ELLIE IS OFFLINE")
        self.center_detail_var = tk.StringVar(value="Boot the mock shell to preview the interface.")
        tk.Label(
            center, textvariable=self.center_title_var, bg=BG, fg=MUTED,
            font=("Segoe UI", 11, "bold"),
        ).grid(row=1, column=0, pady=(8, 2))
        tk.Label(
            center, textvariable=self.center_detail_var, bg=BG, fg=DIM, font=("Segoe UI", 9),
        ).grid(row=2, column=0)

        preview = tk.Frame(center, bg=BG)
        preview.grid(row=3, column=0, pady=(16, 8))
        tk.Label(preview, text="DEMO STATE", bg=BG, fg=DIM, font=("Segoe UI", 8, "bold")).pack(
            side="left", padx=(0, 9)
        )
        self.demo_state_var = tk.StringVar(value="Idle")
        self.state_picker = ttk.Combobox(
            preview, textvariable=self.demo_state_var, values=DEMO_STATES,
            state="disabled", width=13, style="Ellie.TCombobox",
        )
        self.state_picker.pack(side="left")
        self.state_picker.bind("<<ComboboxSelected>>", self._select_demo_state)

        self.boot_panel = tk.Frame(center, bg=SURFACE, padx=18, pady=12)
        self.boot_panel.grid(row=4, column=0, pady=(4, 8), sticky="ew")
        self.boot_panel.grid_remove()
        self.boot_text_var = tk.StringVar()
        tk.Label(
            self.boot_panel, textvariable=self.boot_text_var, bg=SURFACE, fg=TEXT,
            font=("Segoe UI", 9, "bold"),
        ).pack(anchor="w")
        self.boot_canvas = tk.Canvas(self.boot_panel, height=5, bg=EDGE, highlightthickness=0)
        self.boot_canvas.pack(fill="x", pady=(10, 0))
        self.boot_bar = self.boot_canvas.create_rectangle(0, 0, 0, 5, fill=GREEN, outline="")

        footer = tk.Frame(self.root, bg=BG, padx=30, pady=20)
        footer.grid(row=2, column=0, sticky="ew")
        for column in range(3):
            footer.grid_columnconfigure(column, weight=1, uniform="controls")
        self.boot_button = self._button(footer, "BOOT ELLIE", self._start_boot, primary=True)
        self.pause_button = self._button(footer, "PAUSE", self._pause, state="disabled")
        self.stop_button = self._button(footer, "STOP", self._stop, danger=True, state="disabled")
        self.boot_button.grid(row=0, column=0, sticky="ew", padx=(0, 9), ipady=11)
        self.pause_button.grid(row=0, column=1, sticky="ew", padx=9, ipady=11)
        self.stop_button.grid(row=0, column=2, sticky="ew", padx=(9, 0), ipady=11)
        tk.Label(
            footer, text="UI prototype only · boot, states, pause, and stop are mocked",
            bg=BG, fg=DIM, font=("Segoe UI", 8),
        ).grid(row=1, column=0, columnspan=3, pady=(12, 0))
        self._draw_logo()

    @staticmethod
    def _button(parent, text, command, *, primary=False, danger=False, width=None, state="normal"):
        bg = GREEN if primary else ("#3a2024" if danger else SURFACE_HI)
        fg = "#07120c" if primary else (TEXT if not danger else "#ff8c91")
        return tk.Button(
            parent, text=text, command=command, width=width, state=state,
            bg=bg, fg=fg, activebackground=GREEN_BRIGHT if primary else EDGE,
            activeforeground="#07120c" if primary else TEXT,
            disabledforeground=DIM,
            font=("Segoe UI", 10, "bold"), padx=12, pady=8,
            bd=0, relief="flat", cursor="hand2" if state != "disabled" else "arrow",
        )

    def _set_status(self, state: str) -> None:
        self._state = state
        if state.startswith("Ready · "):
            self._visual_state = state.split("·", 1)[1].strip()
            self.center_title_var.set(f"ELLIE IS {self._visual_state.upper()}")
            self.center_detail_var.set("Click the logo or choose a demo state to preview animations.")
        elif state == "Booting":
            self._visual_state = "Booting"
            self.center_title_var.set("ELLIE IS BOOTING")
            self.center_detail_var.set("Mock startup sequence · no services are started.")
        elif state == "Paused-in-background":
            self._visual_state = "Idle"
            self.center_title_var.set("ELLIE IS PAUSED")
            self.center_detail_var.set("Resume from the Ellie tray icon.")
        elif state == "Offline":
            self._visual_state = "Offline"
            self.center_title_var.set("ELLIE IS OFFLINE")
            self.center_detail_var.set("Boot the mock shell to preview the interface.")
        elif state in DEMO_STATES:
            self._visual_state = state
            self.center_title_var.set(f"ELLIE IS {state.upper()}")
        else:
            self._visual_state = "Idle"
        if self._visual_state == "Offline":
            color = OFFLINE
        elif self._visual_state == "Thinking":
            color = AMBER
        elif self._visual_state == "Speaking":
            color = BLUE
        elif self._visual_state == "Listening":
            color = GREEN_BRIGHT
        else:
            color = GREEN
        self.status_var.set(state)
        self.status_label.configure(fg=color)
        self._draw_logo()

    def _start_boot(self) -> None:
        if self._boot_after_id is not None:
            return
        self._ready = False
        self._paused = False
        self.boot_button.configure(state="disabled")
        self.pause_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.state_picker.configure(state="disabled")
        self._set_status("Booting")
        self.boot_panel.grid()
        self._boot_started = time.monotonic()
        self._tick_boot()

    def _tick_boot(self) -> None:
        elapsed = time.monotonic() - self._boot_started
        total = len(BOOT_STEPS) * BOOT_STEP_SECONDS
        remaining = max(0, math.ceil(total - elapsed))
        step_index = min(len(BOOT_STEPS) - 1, int(elapsed / BOOT_STEP_SECONDS))
        self.boot_text_var.set(
            f"Ellie will be ready in {remaining}s  ·  {BOOT_STEPS[step_index]}..."
        )
        self.boot_canvas.update_idletasks()
        width = self.boot_canvas.winfo_width()
        self.boot_canvas.coords(self.boot_bar, 0, 0, width * min(1.0, elapsed / total), 5)
        if elapsed >= total:
            self._boot_after_id = None
            self._ready = True
            self.demo_state_var.set("Idle")
            self.state_picker.configure(state="readonly")
            self.boot_panel.grid_remove()
            self.boot_button.configure(state="disabled")
            self.pause_button.configure(state="normal")
            self.stop_button.configure(state="normal")
            self._set_status("Ready · Idle")
            return
        self._boot_after_id = self.root.after(100, self._tick_boot)

    def _stop(self) -> None:
        if not messagebox.askyesno("Stop Ellie?", "Stop the mock shell and set Ellie offline?", parent=self.root):
            return
        if self._boot_after_id is not None:
            self.root.after_cancel(self._boot_after_id)
            self._boot_after_id = None
        self._ready = False
        self._paused = False
        self.boot_panel.grid_remove()
        self.demo_state_var.set("Idle")
        self.state_picker.configure(state="disabled")
        self.boot_button.configure(state="normal")
        self.pause_button.configure(state="disabled")
        self.stop_button.configure(state="disabled")
        self._set_status("Offline")

    def _pause(self) -> None:
        if not self._ready or self._paused:
            return
        self._paused = True
        self.status_var.set("Paused-in-background")
        self.status_label.configure(fg=AMBER)
        self._ensure_tray()
        if self._tray is not None:
            self._tray.set_paused(True)
            self.root.withdraw()
        else:
            self.root.iconify()

    def _ensure_tray(self) -> None:
        if self._tray is not None or os.name != "nt":
            return
        try:
            from tray import TrayController
            icon = config.BASE_DIR / "assets" / "ellie.ico"
            self._tray = TrayController(
                icon_active=icon,
                icon_paused=icon,
                on_toggle_listening=lambda: self.root.after(0, self._resume),
                on_open_logs=lambda: self.root.after(0, self._resume),
                on_quit=lambda: self.root.after(0, self._exit_shell),
                paused_toggle_label="Resume Ellie",
                initial_mode="gemini",
            )
            self._tray.start()
        except Exception:
            self._tray = None
            self.root.iconify()

    def _restore_window(self) -> None:
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def _resume(self) -> None:
        if not self._paused:
            self._restore_window()
            return
        self._paused = False
        if self._tray is not None:
            self._tray.set_paused(False)
        self._restore_window()
        self._set_status("Ready · " + self.demo_state_var.get())

    def _exit_shell(self) -> None:
        if self._tray is not None:
            self._tray.stop()
            self._tray = None
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def _select_demo_state(self, _event=None) -> None:
        if self._ready:
            self._set_status("Ready · " + self.demo_state_var.get())

    def _cycle_demo_state(self, _event=None) -> None:
        if not self._ready:
            return
        current = self.demo_state_var.get()
        next_index = (DEMO_STATES.index(current) + 1) % len(DEMO_STATES)
        self.demo_state_var.set(DEMO_STATES[next_index])
        self._select_demo_state()

    def _draw_logo(self) -> None:
        if not hasattr(self, "logo_canvas"):
            return
        canvas = self.logo_canvas
        canvas.delete("all")
        width = max(1, canvas.winfo_width())
        height = max(1, canvas.winfo_height())
        cx, cy = width / 2, height / 2 + 5
        visual_state = self._visual_state
        if visual_state == "Offline":
            color = OFFLINE
            radius = 82
            canvas.create_oval(cx - radius, cy - radius, cx + radius, cy + radius,
                               fill="#20282b", outline="#36413e", width=2)
            canvas.create_text(cx, cy, text="E", fill="#98a39f", font=("Segoe UI", 52, "bold"))
            return

        phase = self._phase
        if visual_state == "Booting":
            color = GREEN
            radius = 82
        elif visual_state == "Listening":
            color = GREEN_BRIGHT
            radius = 84 + 2 * math.sin(phase * 2)
            for offset in (0.0, 0.5):
                ring = 101 + ((phase * 32 + offset * 50) % 42)
                canvas.create_oval(cx - ring, cy - ring, cx + ring, cy + ring,
                                   outline="#1c6946", width=2)
        elif visual_state == "Thinking":
            color = AMBER
            radius = 82
            canvas.create_arc(cx - 105, cy - 105, cx + 105, cy + 105,
                              start=int(phase * 85) % 360, extent=92, style="arc",
                              outline=AMBER, width=3)
            for index in range(3):
                angle = phase * 2.8 + index * (2 * math.pi / 3)
                dx, dy = math.cos(angle) * 102, math.sin(angle) * 102
                canvas.create_oval(cx + dx - 4, cy + dy - 4, cx + dx + 4, cy + dy + 4,
                                   fill=AMBER, outline="")
        elif visual_state == "Speaking":
            color = BLUE
            radius = 82
            for index in range(3):
                ring = 99 + math.sin(phase * 2.5 + index * 1.8) * 8 + index * 9
                canvas.create_oval(cx - ring, cy - ring, cx + ring, cy + ring,
                                   outline="#245c78", width=2)
            for index in range(11):
                x = cx - 36 + index * 7
                amp = 8 + abs(math.sin(phase * 3 + index * 0.7)) * 14
                canvas.create_line(x, cy - amp, x, cy + amp, fill=BLUE, width=2)
        else:
            color = GREEN
            radius = 82 + math.sin(phase) * 4
            canvas.create_oval(cx - 101, cy - 101, cx + 101, cy + 101,
                               outline="#153a2a", width=2)
        canvas.create_oval(cx - radius, cy - radius, cx + radius, cy + radius,
                           fill="#10261b", outline=color, width=3)
        canvas.create_text(cx, cy, text="E", fill=color, font=("Segoe UI", 52, "bold"))

    def _animate(self) -> None:
        self._phase += 0.055 if self._visual_state == "Idle" else 0.12
        self._draw_logo()
        try:
            self._animation_after_id = self.root.after(40, self._animate)
        except tk.TclError:
            self._animation_after_id = None

    def _show_help(self) -> None:
        window = tk.Toplevel(self.root)
        window.title("Ellie · Command help")
        window.configure(bg=BG)
        window.geometry("700x740")
        window.minsize(560, 500)
        window.transient(self.root)
        window.grab_set()

        shell = tk.Frame(window, bg=BG, padx=22, pady=18)
        shell.pack(fill="both", expand=True)
        shell.grid_columnconfigure(0, weight=1)
        shell.grid_rowconfigure(3, weight=1)

        tk.Label(shell, text="COMMAND GUIDE", bg=BG, fg=TEXT, font=("Segoe UI", 16, "bold")).grid(
            row=0, column=0, sticky="w"
        )
        tk.Label(
            shell,
            text="Search supported phrases · app names may include installed Start Menu shortcuts",
            bg=BG, fg=MUTED, font=("Segoe UI", 9),
        ).grid(row=1, column=0, sticky="w", pady=(4, 12))
        search_var = tk.StringVar()
        search = tk.Entry(
            shell, textvariable=search_var, bg=SURFACE_HI, fg=TEXT, insertbackground=TEXT,
            relief="flat", font=("Segoe UI", 11), highlightthickness=1,
            highlightbackground=EDGE, highlightcolor=GREEN, bd=0,
        )
        search.grid(row=2, column=0, sticky="ew", ipady=10, pady=(0, 12))
        search.insert(0, "")

        body = tk.Frame(shell, bg=BG)
        body.grid(row=3, column=0, sticky="nsew")
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(0, weight=1)
        canvas = tk.Canvas(body, bg=BG, highlightthickness=0)
        scrollbar = ttk.Scrollbar(
            body, orient="vertical", command=canvas.yview, style="Ellie.Vertical.TScrollbar"
        )
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        content = tk.Frame(canvas, bg=BG)
        content_id = canvas.create_window((0, 0), window=content, anchor="nw")
        content.bind("<Configure>", lambda _event: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(content_id, width=event.width))
        canvas.bind("<MouseWheel>", lambda event: canvas.yview_scroll(-int(event.delta / 120), "units"))

        def render(*_args) -> None:
            for child in content.winfo_children():
                child.destroy()
            needle = search_var.get().strip().casefold()
            found = False
            for group, items in command_groups():
                visible = [(title, detail) for title, detail in items if not needle or needle in f"{group} {title} {detail}".casefold()]
                if not visible:
                    continue
                found = True
                tk.Label(content, text=group, bg=BG, fg=GREEN, font=("Segoe UI", 9, "bold")).pack(
                    anchor="w", pady=(9, 5)
                )
                for title, detail in visible:
                    card = tk.Frame(content, bg=SURFACE, padx=12, pady=9)
                    card.pack(fill="x", pady=3)
                    tk.Label(card, text=title, bg=SURFACE, fg=TEXT, font=("Segoe UI", 10, "bold")).pack(
                        anchor="w"
                    )
                    tk.Label(
                        card, text=detail, bg=SURFACE, fg=MUTED, font=("Segoe UI", 9),
                        justify="left", anchor="w", wraplength=590,
                    ).pack(anchor="w", fill="x", pady=(3, 0))
            if not found:
                tk.Label(content, text="No matching commands.", bg=BG, fg=MUTED, font=("Segoe UI", 10)).pack(
                    anchor="w", pady=20
                )
            canvas.configure(scrollregion=canvas.bbox("all"))

        search_var.trace_add("write", render)
        render()
        tk.Label(
            shell,
            text="Command sources: local_commands.py · memory_manager.py · model_control.py · assistant.py",
            bg=BG, fg=DIM, font=("Segoe UI", 8),
        ).grid(row=4, column=0, sticky="w", pady=(12, 0))
        search.focus_set()


def main() -> None:
    app = EllieShell()
    app.root.mainloop()


if __name__ == "__main__":
    main()
