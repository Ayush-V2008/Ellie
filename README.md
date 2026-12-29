# Ellie — a friendly Windows voice companion

Ellie is a hands-free Windows desktop voice assistant written in Python.
Say **“Hey Ellie”** (or press **F9**) and talk to her naturally — she opens apps,
checks the time, controls volume, takes screenshots, searches the web, and
chats with you through Google Gemini like a close, casual friend.

> This project was renamed from *Jarvis* to **Ellie**. Every file, window title,
> prompt and log line now says Ellie.

---

## What she can do

| Feature | How it works |
|---|---|
| **Wake word** | “Hey Ellie”, always listening locally via openWakeWord (ONNX, CPU). |
| **Push-to-talk** | Global **F9** hotkey (works even if the wake word is unavailable). |
| **Speech to text** | Local faster-whisper `base` (int8, CPU); fixed to English (`language='en'`), no auto-detect. |
| **Local commands** | Time, date, volume, mute, screenshot, web search, open/close apps — handled offline, **no API call**. |
| **Free chat** | Anything that isn’t a local command goes to **Google Gemini** with a rolling 6-message history. |
| **Screen awareness** | Optional and off by default; locally watches foreground app/title and sends an in-memory screenshot to Gemini only after a meaningful window change or an explicit request. |
| **Female voice** | edge-tts `en-IN-NeerjaNeural` (English-only) with pygame playback. |
| **Interruptible** | Say “Hey Ellie” or press F9 while she’s talking to interrupt and give a new command. |
| **Always-on-top HUD** | Small dark status window showing what you said and Ellie’s reply. |

---

## Requirements

- Windows 10 or 11
- **Python 3.10 – 3.13 (64-bit)**. Python 3.13 is what this project was built and tested with; Python 3.15 is too new for some dependencies, so install Python 3.13 and use `py -3.13`.
- A working microphone and speakers/headphones
- Internet access for: the first run (model downloads), Gemini chat, and speech synthesis

---

## Setup (one time)

Open PowerShell in the project folder (`C:\Users\ayush\OneDrive\Ellie`).

### 1. Create a Python 3.13 virtual environment

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
```

### 2. Install dependencies

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 3. Add your Gemini API key

Copy `.env.example` to `.env` and put your key in it:

```powershell
Copy-Item .env.example .env
notepad .env
```

```dotenv
GEMINI_API_KEY=your_real_key_here
```

Get a free API key from <https://aistudio.google.com/app/apikey>.

- The key is read from `.env` (or the `GEMINI_API_KEY` environment variable) at
  startup. It is **never hard-coded** and is **never logged or printed**.
- `.env` is listed in `.gitignore` — don’t commit it or share it.
- Optional: set `GEMINI_MODEL=...` in `.env` to override the default chat model.

### 4. First run

```powershell
.\.venv\Scripts\python.exe ellie.py
```

On the first run Ellie downloads:

- **Whisper `base`** (~145 MB) from Hugging Face, cached in your user profile
- **openWakeWord feature models** into `models/openwakeword/` (if missing)

The custom wake-word model `wakewords/hey_ellie_v0.1.onnx` ships with the project.

---

## Running Ellie

```powershell
cd C:\Users\ayush\OneDrive\Ellie
.\.venv\Scripts\python.exe ellie.py
```

You’ll see a console banner and a small dark **ELLIE** window in the top-right corner of the screen. She greets you with a casual *“Hey, I’m Ellie. What’s up?”* (or a clear spoken warning if the wake word, microphone, or Gemini key has a problem).

### Talking to her

1. Say **“Hey Ellie”** — the HUD shows **“Wake word heard - recording, speak now”**, or
2. Press **F9** — the HUD shows **“F9 pressed - recording, speak now”**.
3. Speak your command or question. Recording stops automatically after ~1.2 seconds of silence.
4. Ellie answers out loud and shows the text in the HUD.

To interrupt her mid-sentence, just say “Hey Ellie” or press F9 again.

### Quitting

- Click the HUD’s close button, or
- Press **Ctrl+Q** while the HUD is focused, or
- Press **Ctrl+C** in the console.

---

## Local commands (no API used)

These are matched locally, before Gemini is ever considered:

| Say… | What happens |
|---|---|
| “What time is it?” / “What’s the date?” | Speaks the current time / date |
| “Volume up” / “Volume down” / “Mute” | Adjusts system volume |
| “Open Notepad” / “Open Calculator” / “Open Chrome” | Launches the app via Start Menu shortcuts (with fuzzy matching for common apps) |
| “Close Notepad” / “Close Calculator” | Closes the app’s windows (uses psutil + `WM_CLOSE`) |
| “Search Google for *query*” / “Search YouTube for *query*” | Opens the search in your browser |
| “Take a screenshot” | Saves a PNG to `Pictures\Ellie` and opens it |

Anything else goes to Gemini. If a local command matches but the app can’t be found, Ellie tells you — she doesn’t silently forward it to Gemini.

### Optional screen awareness

Screen awareness is **off by default**. Enable it from the Ellie control panel or
say **“start watching”**; say **“stop watching”** to turn it off. While enabled,
Ellie checks the foreground process and title locally every five seconds, but
captures only after a meaningful window change and at most once per minute.
Screenshots are downscaled to at most 1280 pixels wide, JPEG-encoded in memory,
and sent only to the configured Gemini model; they are never saved to disk.
Unprompted comments are limited to one every three minutes. A 45-minute
unchanged window can prompt one gentle nudge before its timer resets.

Ellie does not capture while the screen is locked, a fullscreen window is
active, or the foreground process is blocklisted. The default process blocklist
is in `config.json` under `screen_awareness_blocklist`; add executable names
there to customize it. “Look at my screen” and similar requests bypass the
capture cooldown, but not the master toggle or privacy gates. Vision API errors
are shown directly and are not routed to another brain.

### Restart Ellie

Say **“restart yourself”** or **“reboot yourself”**, or click **RESTART** in the
control panel. Ellie speaks a brief confirmation, starts a detached replacement
with the same Python entrypoint and virtual environment. The old instance then
releases the microphone, XTTS, and orb, relinquishes the single-instance lock,
and waits for the replacement's listener to become ready before exiting.
Restart does not rewrite `config.json`, so persisted screen-awareness and other
settings remain as they were. A failed handoff is reported rather than
automatically retried.

### Mood art

After a conversational reply, Ellie shows a small ASCII portrait in the content
window above her orb. The portrait follows the exchange: supportive when you're
having a rough time, proud after a win, sleepy when you're tired or it's late,
and playfully annoyed around procrastination; ordinary chat gets her playful
default. Portraits come from `ascii_library.py`: each mood picks a random
variant (never repeating the same one twice in a row), and the content window
cycles a matching blink/wave/sleep/sparkle animation loop until it closes or
is pinned. If the library cannot be imported, Ellie falls back to her original
hand-written portraits. This is a local text-based cue and does not add another
model request.
The content window auto-sizes to its art, and you can pin a portrait with **PIN**
so it is never replaced or auto-closed; click **×** to close it manually.
Unpinned art closes itself after 25 seconds idle, or as soon as you praise it
("nice", "cute", "good", "wow", "beautiful", "achha", "badhiya", "sundar"), when
Ellie closes it herself; you can also say "close your content window" / "draw something".
To preview the five portraits live in the orb content window, run
`.\.venv\Scripts\python.exe ellie.py --test-content-window` after building the
WPF popup renderer. The demo cycles through moods, then shows the Ellie icon.

---

## Chat with Gemini

- **Model:** `gemini-3.5-flash-lite` by default — a fast, low-cost “lite” model that is friendly to free-tier quotas. You can override it with `GEMINI_MODEL` in `.env`.
  > Note: older `gemini-2.0-flash` / `gemini-2.5-flash-lite` models are retired for new API keys and return `404 NOT_FOUND`, which is why the current lite model is used.
- **Persona:** Ellie chats like a warm, casual female friend — not a formal butler. She always replies in English only, even if you speak Hindi or Hinglish, and never mixes Hindi words. Replies are kept to at most two short sentences because they are spoken aloud.
- **History:** the last 6 messages (3 exchanges) are sent with each request.
- **Errors are never hidden:** if a chat call fails (bad key, no internet, unknown model, quota, timeout, …), the **exact, key-redacted error** is shown in the HUD and console, and spoken aloud. Chat stays enabled — nothing is silently switched off.
- If `GEMINI_API_KEY` is genuinely missing, Ellie still starts and local commands work; she tells you the key is missing so you can add it to `.env`.

---

## Project layout

| File | Purpose |
|---|---|
| `ellie.py` | Entry point: console/DPI setup, HUD on the Tk main thread, signal handling, clean shutdown |
| `config.py` | Central configuration: key loading from `.env`, model names, persona prompt, wake-word tuning, audio/recording/TTS/HUD settings |
| `config.json` | Local app settings, including popup placement and the screen-awareness toggle / process blocklist |
| `assistant.py` | `EllieAssistant` orchestrator: startup, event loop, generation tokens (interrupt handling), local-command-first routing, Gemini errors, TTS |
| `screen_awareness.py` | Opt-in foreground watcher, safety gates, cooldowns, and ephemeral screenshot scheduling |
| `restart_handoff.py` | Explicit self-restart phrase matching and detached Windows ready-event handoff |
| `mood_art.py` | Local mood selection and ASCII portraits for the orb content window |
| `audio.py` | Microphone listener thread: openWakeWord, F9 polling (Win32 `GetAsyncKeyState`), silence-based recording, generation handoff |
| `wake_word.py` | `WakeWordDetector` around openWakeWord ONNX: loads `wakewords/hey_ellie_v0.1.onnx` + shared feature models, threshold/streak/debounce logic, silence-safe reset |
| `speech_to_text.py` | faster-whisper wrapper (lazy load, thread-safe, English fixed) |
| `gemini_client.py` | Gemini chat client with rolling history, key sanitisation in every error, clear exception types |
| `local_commands.py` | Offline command matcher + Start Menu `.lnk` scanner, app resolver, volume, screenshot, search, open/close |
| `tts.py` | edge-tts synthesis (English voice only), pygame playback, epoch-based interruption |
| `hud.py` | Python state bridge for the native always-on-top WPF popup |
| `EllieGUI/` | WPF control panel and popup renderer, including the draggable placement overlay |
| `wakewords/hey_ellie_v0.1.onnx` | Custom-trained wake-word classifier for “Hey Ellie” |
| `models/openwakeword/` | Shared openWakeWord mel-spectrogram + speech-embedding ONNX models |
| `requirements.txt` | Pinned Python dependencies |
| `.env.example` | Template for your Gemini API key |

### GUI distribution

The EllieGUI self-contained win-x64 build is published to `C:\EllieDist`, and the Start Menu `Ellie.lnk` shortcut targets `C:\EllieDist\Ellie.exe --start-ellie` with the repository root as its working directory. Keep the repo root as the shortcut's working directory so the GUI can locate `ellie.py`. `EllieGUI/bin/` and `EllieGUI/obj/` are disposable build outputs and may be deleted at any time.

---

## Custom voice: Piper rejected — XTTS H1 live, Qwen3-TTS 0.6B Base next

The Piper fine-tune (`en_US-lessac-medium` warmstart, 299 Ellie clips / 20.4 min)
is **rejected and stopped** (2026-12-28): the voice sounded robotic/dead and lost
Ellie's personality. Its files, dataset, logs and epoch-0100 checkpoint/ONNX
listening samples are preserved under `training/piper/` and are not used live.

- **Current live voice:** XTTS H1, unchanged, until a replacement passes listening
  evaluation. Voice routing and the GUI are not being changed for voice tests.
- **Current voice direction:** Qwen3-TTS 0.6B Base zero-shot test using
  `voice_samples\clone_refs` references **004, 010, 013, 018, 022** (not installed
  or started yet).
- **Piper archive / historical notes:** [`HANDOFF_PIPER.md`](HANDOFF_PIPER.md),
  [`training/piper/README.md`](training/piper/README.md)
- **Raw material:** `training/dataset/` (299 WAVs + `metadata.csv`), voice
  references in `voice_samples/`, XTTS comparison in `scripts/xtts_clone_test.py`.

---

## Wake word: “Hey Ellie”

openWakeWord doesn’t ship a “Hey Ellie” model, and the community models on
openwakeword.com require sign-in and have low recall, so this project includes
its **own custom classifier**: `wakewords/hey_ellie_v0.1.onnx`.

- **How it works:** openWakeWord’s shared mel-spectrogram + speech-embedding
  models turn audio into 16×96 feature windows (1.28 s of audio, updated every
  80 ms). The custom ONNX model is a small neural network that scores each
  window from 0 to 1 for “Hey Ellie”. It runs on CPU with `onnxruntime`.
- **How it was trained:** on synthetic speech generated with edge-tts across
  35 training voices, with many confusable phrases as negatives (“Hey Ella”,
  “Hey Elly”, “Ellie”, “Hey Jarvis”, “Hey Alexa”, other “Hey …” wake words),
  plus general speech sentences, with extra rounds focused on the
  confusable names and “Ellie …” phrases that were hardest to separate.
  Held-out **unseen voices** (never used for training) were used to measure
  detection and false alarms; only the exported ONNX classifier ships here.
- **Tuning:** `WAKE_WORD_THRESHOLD` (default `0.50`), `WAKE_WORD_CONSECUTIVE_FRAMES`
  (default `1`), `WAKE_WORD_DEBOUNCE_SECONDS` (default `1.0`) in `config.py`.
  Raise the threshold or set `WAKE_WORD_CONSECUTIVE_FRAMES = 2` if you get
  false triggers; lower the threshold if she misses you.
- **If the model file is missing or fails to load:** Ellie still starts, tells
  you clearly in the HUD, and F9 push-to-talk keeps working.

### Wake-word verification results (`wakewords/hey_ellie_v0.1.onnx`)

**Training evaluation (K2 config):**
- **TEST:** 22/22 positive detected, 0/61 negative false alarms
- **DEV:** 16/16 positive detected, 0 general false alarms, 7/49 confusable false alarms

**Live `WakeWordDetector` runtime test** (threshold `0.50`, `consecutive_frames=1`):
- **Silence / low noise:** 0/100 false triggers (`max_score=0.0000`)
- **Positive (`"Hey Ellie"`):** 4/5 triggered
  - `en-US-JennyNeural`: `True` (`0.9999`)
  - `en-IN-NeerjaNeural`: `True` (`0.9999`)
  - `en-GB-SoniaNeural`: `True` (`0.9721`)
  - `en-US-GuyNeural`: `True` (`0.8441`)
  - `en-IN-PrabhatNeural`: `False` (`0.2643`)
- **Negative phrases:** 0/4 false alarms (`"Hey Jarvis"` `0.0002`, `"Hey Alexa"` `0.0007`, `"What is the weather today"` `0.0049`, `"Can you open notepad please"` `0.0000`)
- **Confusable phrases:** 1/2 (`"Hey Ella"` `0.0113`, `"Hey Elly"` `0.8488` — homophone)

If your voice scores lower on `"Hey Ellie"`, lower `WAKE_WORD_THRESHOLD` in `config.py` (e.g., `0.35`–`0.40`). If confusable words trigger falsely, raise it to `0.60`–`0.70` or set `WAKE_WORD_CONSECUTIVE_FRAMES = 2`.

---

## Configuration (`config.py`)

| Setting | Default | Meaning |
|---|---|---|
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | Chat model (override with env var / `.env`) |
| `SYSTEM_PROMPT` | Ellie persona | Casual, friendly, same-language, max 2 sentences |
| `HISTORY_MAX_MESSAGES` | `6` | Rolling chat history size |
| `WAKE_WORD_THRESHOLD` | `0.50` | Wake sensitivity (0–1) |
| `WAKE_WORD_CONSECUTIVE_FRAMES` | `1` | Frames above threshold needed to trigger |
| `WAKE_WORD_DEBOUNCE_SECONDS` | `1.0` | Minimum time between triggers |
| `HOTKEY` | `f9` | Push-to-talk key |
| `WHISPER_MODEL` | `base` | faster-whisper model (`tiny`, `base`, `small`, …) |
| `SILENCE_DURATION_SECONDS` | `1.2` | Silence after speech before recording stops |
| `COMMAND_START_TIMEOUT_SECONDS` | `6.0` | Wait for you to start speaking after wake |
| `VOICE_ENGLISH` | `en-IN-NeerjaNeural` | TTS voice (English only; `VOICE_HINDI` unused) |
| `TTS_RATE` | `+8%` | Speaking rate |
| `SCREENSHOT_DIR` | `~/Pictures/Ellie` | Where screenshots go (env: `ELLIE_SCREENSHOT_DIR`) |
| `HUD_*` | size/position/opacity | HUD look and placement |
| `LOG_LEVEL` | `INFO` | Console log level (env: `ELLIE_LOG_LEVEL`) |

---

## Troubleshooting

**Ellie doesn’t hear “Hey Ellie”.**
- Check the HUD/console: if the wake model failed to load, the exact error is shown.
- Press **F9** to verify mic + recording work.
- Speak clearly, not too fast, within ~1–2 m of the mic. Try lowering
  `WAKE_WORD_THRESHOLD` to `0.40` (or `0.35`) in `config.py`.
- Run the built-in live listener to watch wake/recording events in real time:
  `.\.venv\Scripts\python.exe audio.py` (prints `>>> WAKE`, `>>> UTTERANCE` and the detector’s log lines; Ctrl+C to stop)

**She triggers on other speech.**
- Raise `WAKE_WORD_THRESHOLD` to `0.60`–`0.70`, or set
  `WAKE_WORD_CONSECUTIVE_FRAMES = 2` in `config.py`.

**No sound / “Recording discarded (too short)” / all-zero capture.**
- Make sure your microphone isn’t muted in Windows (Sound settings → Input).
  On this machine the Realtek microphone was found muted at the Windows
  endpoint and had to be unmuted.
- Check Windows Settings → Privacy → Microphone → “Let desktop apps access your microphone”.

**Gemini chat error shown in the HUD.**
- Read the exact error in the HUD/console; it is the API’s own message with the key removed.
- `400 API key not valid` / `401` / `403` → re-copy the key into `.env` (no quotes needed, no spaces).
- `404 NOT_FOUND ... no longer available` → that model is retired for your key; set `GEMINI_MODEL=gemini-3.5-flash-lite` in `.env` (or another available model from Google’s model list).
- `429 RESOURCE_EXHAUSTED` → free-tier rate limit; wait a moment and retry.
- `no internet connection` → check your connection.
- Chat is never disabled after an error; just try again.

**First run is slow or fails downloading models.**
- Whisper downloads ~145 MB the first time; openWakeWord feature models download once into `models/openwakeword/`. Check your internet and retry.

**`pip install` fails building a package.**
- Make sure you’re using 64-bit **Python 3.10–3.13** (here: `py -3.13 -m venv .venv`), not 3.14/3.15.

**HUD is in the way.**
- Drag it by its title bar; resize from the corner. Edit `HUD_ALPHA`, `HUD_WIDTH`, `HUD_HEIGHT`, `HUD_MARGIN_*` in `config.py`.

---

## Notes & limitations

- Wake-word detection is tuned on synthetic speech; every real voice and room
  is a little different, so use `WAKE_WORD_THRESHOLD` to find your sweet spot.
- The first spoken greeting takes a few seconds to synthesise (edge-tts needs internet).
- Gemini chat requires internet; local commands, wake word, Whisper and the HUD run offline (TTS needs internet).
- This project is Windows-only (Start Menu shortcuts, Win32 volume/window APIs, `GetAsyncKeyState`).
