# Ellie — Project Handoff

## Project Structure & Key Files
- `ellie.py` — Entry point (single-instance Win32 mutex, logging, `--hidden` flag, wires HUD, tray, and assistant).
- `assistant.py` — Main orchestrator (wake → STT → local commands / Gemini → TTS → follow-up window).
- `audio.py` — Microphone loop, wake-word trigger, F9 push-to-talk, speaking mute + cooldowns, follow-up RMS listener.
- `wake_word.py` — openWakeWord ONNX wrapper (`wakewords/hey_ellie_v0.1.onnx`).
- `speech_to_text.py` — `faster-whisper` (`base`, `int8`, CPU) with lazy-load & 5-min idle unload.
- `tts.py` — `edge-tts` (`en-IN-NeerjaNeural`, English-only) + `pygame` playback.
- `gemini_client.py` — Gemini chat (`gemini-3.5-flash-lite`), rolling history (`HISTORY_MAX_MESSAGES=6`), dynamic `memory.md` + local date/time/timezone injection.
- `local_commands.py` — Offline-first local PC commands & time/date/day fast-path.
- `hud.py` — Always-on-top Tkinter HUD (hidden when idle, `SW_SHOWNOACTIVATE`, follow-up countdown bar).
- `tray.py` — Native Win32 system tray icon (`assets/ellie.ico` / `assets/ellie_paused.ico`), right-click menu, global `Ctrl+Alt+E` hotkey.
- `config.py` — Central config; loads `.env` (`GEMINI_API_KEY`, `WAKE_THRESHOLD`, `FOLLOWUP_SECONDS`).
- `memory.md` — Editable user facts loaded into Gemini system prompt on every turn.
- `Start Ellie.bat` / `Stop Ellie.bat` — Silent launcher (`pythonw.exe`, no terminal) and stopper.
- `Enable Autostart.bat` / `Disable Autostart.bat` — Toggle Windows Startup folder shortcut (`--hidden`).
- `scripts/setup_shortcuts.ps1` — Manages Start Menu shortcut, pinnable `Ellie.lnk`, and autostart (no Desktop shortcut).
- `logs/ellie.log` — Rotating log file (includes wake scores `>= 0.60` and follow-up events).

## How to Run / Stop
- **Start:** `Start Ellie.bat` or Start Menu → **Ellie** (uses `.venv\Scripts\pythonw.exe`, no console, single-instance).
- **Stop:** Right-click tray icon → **Quit**, or run `Stop Ellie.bat`.
- **Autostart:** `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\Ellie.lnk` (`--hidden`). Toggle with `Enable Autostart.bat` / `Disable Autostart.bat`.
- **Desktop:** Kept clean (no Desktop shortcut). Taskbar-pinnable shortcut at `Ellie.lnk` in project root.

## Voice / TTS Direction (as of 2026-12-28)

- **Piper fine-tune: REJECTED and stopped** (training stopped 2026-12-28 17:32). The fine-tuned voice sounded robotic/dead and lost Ellie's personality, so Piper is out. All Piper work is preserved under `training/piper/` (dataset, logs, checkpoints, epoch_0100 ONNX + listening WAVs); do not retrain or resume it.
- **Current live voice: XTTS H1** remains in place until a replacement passes listening evaluation. Do not modify voice routing or the GUI for voice experiments.
- **Current voice direction:** Qwen3-TTS 0.6B Base zero-shot test using `voice_samples\clone_refs` references **004, 010, 013, 018, 022**. Not installed or started yet; test only until it clearly beats XTTS H1.
- Details/artifacts from the rejected Piper attempt: [`HANDOFF_PIPER.md`](HANDOFF_PIPER.md), [`training/piper/README.md`](training/piper/README.md).

## Wake Word Settings
- **Threshold (locked):** `WAKE_SINGLE_THRESHOLD=0.88` (1 frame) **OR** `WAKE_PAIR_THRESHOLD=0.78` with `WAKE_WORD_CONSECUTIVE_FRAMES=2` (in `.env` / `config.py`).
- **Why:** Previously `0.50` × `1` caused false wakes (`0.742`); `0.85` × `2` missed single high spikes (`0.88–1.00`).
- **Self-trigger & spam guards:**
  - Wake detector muted while Ellie speaks + `1.5s` after TTS ends.
  - `3.0s` cooldown after cancelled / no-speech wakes.
  - Logs every wake score `>= 0.60` with timestamp for tuning.

## 30-Second Follow-Up Flow
- State flow: `WAKE_LISTEN → ACTIVE_LISTEN → THINKING → SPEAKING → FOLLOWUP_LISTEN (30s) → WAKE_LISTEN`.
- Configurable via `FOLLOWUP_SECONDS=30`.
- Timer starts **after TTS ends** (with `0.35s` echo guard).
- HUD shows `"Listening for follow-up... Xs"` with a shrinking `3px` countdown bar.
- Dismiss phrases (`"stop"`, `"that's all"`, `"go to sleep"`, `"bye ellie"`) end follow-up immediately.
- Logs: `FOLLOWUP_START`, `FOLLOWUP_SPEECH`, `FOLLOWUP_TIMEOUT`, `FOLLOWUP_END`.

## Personality & Memory
- `memory.md` is read dynamically before each Gemini request (edits apply immediately without restart).
- Personality: warm, witty, short natural replies (max 2 sentences, spoken), English-only replies even for Hindi/Hinglish input, calls user Ayush occasionally, no `"as an AI"`.
- Rolling conversation history: last 6 messages (`HISTORY_MAX_MESSAGES=6`).

## Time / Date / Day Fast-Path
- Local Python `datetime` answers `"what time"`, `"what date"`, `"what day"` (English replies; accepts Hindi/Hinglish input patterns) without calling Gemini.
- Every Gemini request also includes current local date, time, day, and timezone.

## Tray, Autostart & Hotkeys
- **System tray right-click:** Pause/Start listening, Open logs, Quit. (Double-click toggles listening.)
- **Global toggle hotkey:** `Ctrl+Alt+E` (Win32 `RegisterHotKey`) toggles listening/paused.
- **Push-to-talk:** `F9` (also interrupts TTS).
- **HUD:** Starts withdrawn; only shown during wake/listening, thinking, speaking, follow-up, or errors. Clicking `×` hides to tray.

## Screen Vision (Explicit Trigger Only)
- **Triggers:** `"what's on my screen"`, `"look at my screen"`, `"look at this"`, `"check screen"`, `"check this"`, `"read this"`, `"what do you see"`, `"yeh kya hai screen pe"`, `"screen pe kya hai"`, `"screen dekho"`, `"dekho screen"`, `"fix this error"`, etc. Also `"click a screenshot"` added to local screenshot command.
- **Flow:** Shows HUD `"Looking..."` → captures screen → resizes/compresses to max `1280px` wide JPEG (`quality=75`, ~31–62 KB) → sends to Gemini Vision with spoken question, personality, `memory.md`, and local time context → deletes temp JPEG immediately in `finally`.
- **Privacy & Logging:** Only captures on explicit trigger (never periodic/background). Logs `VISION_TRIGGER`, `VISION_CAPTURE_OK` (bytes), `VISION_REPLY_OK` (chars), and `VISION_ERROR` — never image bytes. Plain Gemini chat is instructed never to pretend to check/take a screenshot if no image is attached.
- **Fallback:** On capture/API error, replies in character without crashing.

## Local PC Commands (No Gemini)
- `open brave`, `open vs code`, `open file explorer` (+ fuzzy Start Menu apps)
- `close <app>`
- `volume up` / `volume down` / `mute`
- `battery percentage`
- `lock pc` (asks for yes/no confirmation before locking)
- `screenshot` (saves to `Pictures\Ellie`)
- `search google for <query>` / `search youtube for <query>`

## RAM Optimization
- Before: ~`2,060 MB` idle.
- Profile: base + imports `113.0 MB`, `+wake_word` `240.1 MB` (kept resident), `+whisper_base` `379.0 MB`.
- Change: Whisper STT is now **lazy-loaded** on first utterance and **unloaded after 5 min idle** (`gc.collect()`). Wake word stays resident.
- After: `259.2 MB` idle (`pythonw.exe`, ~`355 MB` after Whisper loads during use).

## Known Issues
- Whisper `base` occasionally mishears short/accented words or Hinglish phrases (language is fixed to English).
- No voice-only mode (HUD pops up on wake/looking/speaking/follow-up).
- First utterance after idle unload incurs a brief Whisper reload delay.

## Next v2 Plans
- Upgrade STT accuracy (e.g., `small` model option or VAD/prompt hints; language stays fixed to English).
- Optional voice-only mode (disable HUD popup).
- Additional smart PC / browser / media controls.
