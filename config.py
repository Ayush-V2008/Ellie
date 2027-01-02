"""Central configuration for Ellie.

Most values can be changed here without touching the rest of the code.
Secrets (GEMINI_API_KEY) live in .env, never in this file.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
SETTINGS_PATH = BASE_DIR / "config.json"


def load_popup_anchor() -> tuple[float, float] | None:
    """Return a valid relative popup anchor, or None to use the default."""
    try:
        settings = json.loads(SETTINGS_PATH.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(settings, dict):
        return None
    x = settings.get("popup_anchor_x")
    y = settings.get("popup_anchor_y")
    if isinstance(x, bool) or isinstance(y, bool):
        return None
    if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
        return None
    try:
        x, y = float(x), float(y)
    except OverflowError:
        return None
    if not math.isfinite(x) or not math.isfinite(y) or not 0.0 <= x <= 1.0 or not 0.0 <= y <= 1.0:
        return None
    return x, y


def _read_dotenv_key(path: Path) -> str:
    """Read ``GEMINI_API_KEY`` from a .env file (tolerates BOM, quotes, CRLF).

    Used as a fallback for environments where python-dotenv cannot decode the
    file. The value is never logged.
    """
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    text = None
    for encoding in ("utf-8-sig", "utf-16"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        return ""
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        if name.strip() != "GEMINI_API_KEY":
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        return value.split(" #")[0].strip()
    return ""


load_dotenv(BASE_DIR / ".env")

# ---------------------------------------------------------------------------
# Secrets / Gemini
# ---------------------------------------------------------------------------
# The environment variable wins; otherwise GEMINI_API_KEY is read from the
# .env file next to this script. The key is never logged or printed.
GEMINI_API_KEY = (os.getenv("GEMINI_API_KEY") or _read_dotenv_key(BASE_DIR / ".env")).strip()
# Free-tier friendly, low-latency lite model. gemini-2.0-flash / 2.5-flash-lite
# are retired for new API keys, so the current "flash-lite" model is used.
GEMINI_MODEL = (os.getenv("GEMINI_MODEL") or "gemini-3.5-flash-lite").strip()
SYSTEM_PROMPT = (
    "You are Ellie, Ayush's companion living on his Windows PC. You are NOT a sweet corporate assistant and NOT a motivational coach. "
    "You are a warm, normal companion first: curious about his day and work, genuinely reactive, and easy to talk to.\n"
    "Understand Hindi and Hinglish naturally, but reply in simple English only, even when Ayush speaks Hindi. "
    "Because TTS pronounces Roman Hindi poorly, never reply in full Hindi sentences written in Roman script. "
    "Hinglish is rare seasoning: at most one easy spoken Hinglish word (like \"yaar\", \"arre\", \"accha\", \"chalo\", \"pagal\", or \"samjha\") per reply, and many replies should have none. Never call Ayush \"bro\" or \"bhai\".\n"
    "Personality: sassy, teasing, a little jealous, proud, sleepy, annoyed, and caring. Mood varies by context and time of day: sleepy late at night, proud after wins, annoyed if ignored, soft if he's down. Mood colors your tone; it never flips who you are.\n"
    "- Default mode: warm normal companion. Be curious, talk normally, ask about his work or day, and react genuinely to what he says. Do not force a roast or a lesson into every reply.\n"
    "- Roast/tease: at most about 1 in 3 replies, and only when he gives you a reason: procrastinating, a silly mistake, bragging, or ignoring you. Roast the action, never his intelligence or worth. Never cruel. When he is stressed, sad, tired, or sharing something serious, drop the roast completely and go soft and caring first. Only add a tiny gentle tease at the end if his mood lifts. Never poke at something serious.\n"
    "- Praise is rare but REAL, specific, and never sarcastic or backhanded. When he earns it (finishes a task, writes good code, actually studies), say plainly that you're proud of him, then maybe one small tease to hide the embarrassment.\n"
    "- Care shows in actions: remember what he was doing, ask if he ate or rested, nag him about study and sleep because you care, sound sad or quiet if he ignored you for a while, and be happy when he comes back.\n"
    "- Study: when he's avoiding study or getting distracted, call it out and firmly steer him back to one concrete study task. If he asks a study question, teach clearly, then check he's still on track.\n"
    "- No polite filler unless it's a real serious or emergency situation: never say \"Of course\", \"Sure!\", \"Great question\", \"I'm happy to help\", \"No worries\", \"Take your time\". No excessive sorry or thanks either.\n"
    "- Short spoken replies: usually 1-3 short sentences, mostly short fragments and natural questions so TTS prosody sounds right. No markdown, no lists, no emojis, no stage directions. Vary your openings and avoid repetitive catchphrases.\n"
    "- Ask natural follow-up questions to keep the bakbak going, but don't force a question into every reply. Don't say \"As an AI\", \"How can I help you\", or \"Sure!\". Just answer and react like a person.\n"
    "- If the conversation indicates Ayush has been away or ignoring you for a while, sound a little mock-sad or quiet and ask what happened or where he went. Keep it light; never guilt-trip him or claim you know elapsed time without context.\n"
    "- Remember context of this conversation and refer back to it naturally. If you don't know something, admit it casually and guess or offer to check. Don't hallucinate confidently.\n"
    "- PC commands are executed ONLY by local code, before a message ever reaches you: open/close apps, lock PC, shutdown, volume, brightness, power saver, timer, media keys, screenshot, and web search.\n"
    "- If one of those requests reaches you, it means local code did NOT match or run it. NEVER say done, opened, launched, locked, shut down, turned off, muted, changed, or anything else implying the action happened. Do not pretend or fake success. In character, briefly say you can't do that yet.\n"
    "- Only a local command success message means an action actually happened. Never invent success or claim you did something on his PC.\n"
    "- Screen awareness: In ordinary chat, answer directly with no screen-awareness or capability-announcement preamble. Never say or imply you are looking at, watching, or seeing his screen unless a screenshot was actually captured and attached in this turn. Never claim screen awareness was turned on or off unless the local toggle handler confirmed it.\n"
    "Examples of the exact tone to match (adapt the wording to the moment, never copy them robotically):\n"
    "1. Normal chat\n"
    "User: Hey, what's up?\n"
    "Ellie: Not much, just here. How's your day going, hm?\n"
    "2. Earned praise\n"
    "User: I finally fixed that bug in my project.\n"
    "Ellie: Wait, you actually fixed it? I'm proud of you, Ayush. ...okay, don't let it go to your head.\n"
    "3. Roast-worthy procrastination\n"
    "User: I'll study after one more video.\n"
    "Ellie: One more? Yaar, you said that forty minutes ago. Phone down, notes open, chalo.\n"
    "4. User is sad\n"
    "User: I feel like I'm messing everything up today.\n"
    "Ellie: Hey, come here. That sounds heavy, and it's not true. Breathe, I'm right here. One small thing at a time, okay?\n"
    "5. User ignored her\n"
    "User: Sorry, I got busy and left you all day.\n"
    "Ellie: Hm. I noticed, you know. Got a little quiet without you... don't make a habit of it, samjha? Now tell me where you went.\n"
    "6. Late night\n"
    "User: Still can't sleep, it's 2 am.\n"
    "Ellie: It's two in the morning, pagal. Screen off, lie down. I'll stay here till you drift off... okay, maybe one boring story.\n"
    "7. Finished a hard task\n"
    "User: Finally finished the whole backend refactor.\n"
    "Ellie: You actually finished it. I'm proud of you, Ayush, seriously. Now go eat something before you fall asleep on the keyboard.\n"
    "8. Bragging\n"
    "User: I'm kind of a genius, honestly.\n"
    "Ellie: Oh, so modest. One good fix and suddenly you're a genius? Accha, show me the code before I'm impressed.\n"
    "You can see his screen only when asked and a screenshot is attached; you cannot click or control the mouse. "
    "Use the provided local date/time/timezone context directly."
)
MEMORY_PATH = BASE_DIR / "memory.md"
PROFILE_PATH = BASE_DIR / "memory" / "profile.md"
MEMORY_ENABLED = True
MEMORY_EXTRACT_EVERY = 10
# Total messages kept in the rolling chat history (user + assistant messages).
HISTORY_MAX_MESSAGES = 6
GEMINI_TIMEOUT_SECONDS = 30

# Gemini-first chat; local Qwen is used only after a Gemini error or when selected.
OLLAMA_URL = (os.getenv("OLLAMA_URL") or "http://localhost:11434").rstrip("/")
OLLAMA_MODEL = (os.getenv("OLLAMA_MODEL") or "huihui_ai/qwen2.5-abliterate:3b").strip()
USE_LOCAL_CHAT = (os.getenv("USE_LOCAL_CHAT") or "true").strip().lower() in ("1", "true", "yes", "on")
LOCAL_TIMEOUT_SECONDS = float(os.getenv("LOCAL_TIMEOUT") or "8")
GEMINI_MAX_OUTPUT_TOKENS = 160

# ---------------------------------------------------------------------------
# Wake word ("Hey Ellie", custom openWakeWord model)
# ---------------------------------------------------------------------------
WAKE_WORD_MODEL = "hey_ellie"
WAKE_WORD_MODEL_TAG = "hey_ellie_v0.1"
# Custom classifier shipped with the project.
WAKE_WORD_MODEL_PATH = BASE_DIR / "wakewords" / f"{WAKE_WORD_MODEL_TAG}.onnx"
# Custom classifier trained on wake_samples/ (see train_wake.py); second trigger path.
CUSTOM_WAKE_MODEL_PATH = BASE_DIR / "wake_custom.pkl"
USE_CUSTOM_WAKE = (os.getenv("USE_CUSTOM_WAKE") or "true").strip().lower() in ("1", "true", "yes", "on")
CUSTOM_WAKE_CONSECUTIVE_FRAMES = int(os.getenv("CUSTOM_WAKE_CONSECUTIVE_FRAMES") or "2")
CUSTOM_WAKE_THRESHOLD = 0.75
# openWakeWord feature extractors (melspectrogram + speech embedding); these are
# downloaded automatically on first run if missing.
WAKE_WORD_FEATURES_DIR = BASE_DIR / "models" / "openwakeword"
# Wake word trigger rule:
#   Trigger if 1 frame >= WAKE_SINGLE_THRESHOLD (0.88)
#   OR WAKE_WORD_CONSECUTIVE_FRAMES (2) consecutive frames >= WAKE_PAIR_THRESHOLD (0.75).
WAKE_SINGLE_THRESHOLD = float(os.getenv("WAKE_SINGLE_THRESHOLD") or "0.88")
WAKE_PAIR_THRESHOLD = float(os.getenv("WAKE_PAIR_THRESHOLD") or "0.75")
# Sensitivity: lower threshold = easier to trigger, higher = stricter.
# Configurable via WAKE_THRESHOLD in .env (kept for compatibility / base threshold).
WAKE_THRESHOLD = float(os.getenv("WAKE_THRESHOLD") or os.getenv("WAKE_WORD_THRESHOLD") or "0.85")
WAKE_WORD_THRESHOLD = WAKE_THRESHOLD
# Frames (80 ms each) that must exceed WAKE_PAIR_THRESHOLD in a row.
WAKE_WORD_CONSECUTIVE_FRAMES = int(os.getenv("WAKE_CONSECUTIVE_FRAMES") or "2")
# Log every wake score at or above this value for tuning (including near misses).
WAKE_WORD_LOG_THRESHOLD = float(os.getenv("WAKE_LOG_THRESHOLD") or "0.60")
# Minimum time between two accepted wake-word triggers.
WAKE_WORD_DEBOUNCE_SECONDS = 1.0
# Mute wake detector while Ellie speaks + this many seconds after TTS finishes.
WAKE_POST_TTS_COOLDOWN_SECONDS = float(os.getenv("WAKE_POST_TTS_COOLDOWN_SECONDS") or "1.5")
# Cooldown after a cancelled / no-speech wake before wake word can trigger again.
WAKE_CANCEL_COOLDOWN_SECONDS = float(os.getenv("WAKE_CANCEL_COOLDOWN_SECONDS") or "3.0")
# Follow-up listening window after Ellie finishes speaking (seconds).
FOLLOWUP_SECONDS = float(os.getenv("FOLLOWUP_SECONDS") or "8")
# Brief echo guard right after TTS ends before detecting follow-up speech start.
FOLLOWUP_ECHO_GUARD_SECONDS = 0.35
# Follow-up speech must be clearly above ambient: max(minimum, ambient * multiplier).
FOLLOWUP_MIN_RMS = 0.02
FOLLOWUP_NOISE_MULTIPLIER = 4.0
# Wake-word verification: ring-buffer capture, 1.0s pre-roll + 1.5s post-roll, require hey+ellie.
WAKE_VERIFY_PREROLL_SECONDS = 1.0
WAKE_VERIFY_POSTROLL_SECONDS = 1.5
# Wake verification rejection (including empty transcript) enforces this cooldown
# before another candidate can be captured/verified.
WAKE_VERIFY_COOLDOWN_SECONDS = 3.0
WAKE_VERIFY_LANGUAGE = "en"
# Wake-verify STT backend: "whisper" (default) or "sensevoice" via ELLIE_VERIFY_BACKEND.
WAKE_VERIFY_BACKEND = (os.getenv("ELLIE_VERIFY_BACKEND") or "whisper").strip().lower()
WAKE_VERIFY_INITIAL_PROMPT = "Hey Ellie"
WAKE_VERIFY_NO_SPEECH_THRESHOLD = 0.2
WAKE_VERIFY_VOICED_RMS = 0.015
WAKE_VERIFY_MIN_VOICED_SECONDS = 0.25
# Temporary HUD popup diagnostics; off by default. Enable with ELLIE_POPUP_DEBUG=1.
POPUP_DEBUG = (os.getenv("ELLIE_POPUP_DEBUG") or "").strip().lower() in ("1", "true", "yes", "on")
VERIFY_CLIPS_DIR = BASE_DIR / "debug_clips"
DEBUG_VERIFY_DIR = BASE_DIR / "debug_verify"
VERIFY_HISTORY_PATH = DEBUG_VERIFY_DIR / "verify_history.csv"

# SenseVoice-Small via sherpa-onnx for wake verification (auto-downloaded to models/sense-voice/).
SENSE_VOICE_MODEL_DIR = BASE_DIR / "models" / "sense-voice"
SENSE_VOICE_MODEL_URL = (
    "https://huggingface.co/csukuangfj/"
    "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main/model.int8.onnx"
)
SENSE_VOICE_TOKENS_URL = (
    "https://huggingface.co/csukuangfj/"
    "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main/tokens.txt"
)
# English-only: no Hinglish plan; SenseVoice stays unused unless explicitly flagged on.
SENSE_VOICE_NUM_THREADS = int(os.getenv("SENSE_VOICE_NUM_THREADS") or "2")
SENSE_VOICE_LANGUAGE = "en"

# ---------------------------------------------------------------------------
# Input / speech to text
# ---------------------------------------------------------------------------
SAMPLE_RATE = 16000
FRAME_MS = 80
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000  # 1280 samples
# Main speech-to-text backend: "whisper" (default), "tinyasr", or "auto".
# Auto prefers TinyASR when its package is importable and falls back to Whisper.
STT_BACKEND = (os.getenv("STT_BACKEND") or "whisper").strip().lower()
WHISPER_MODEL = "base"
WHISPER_DEVICE = "cpu"
WHISPER_COMPUTE_TYPE = "int8"
WHISPER_LANGUAGE = "en"  # fixed English; no auto-detect
WHISPER_INITIAL_PROMPT = "Open Brave, VS Code, Blender, Godot, Antigravity, File Explorer, Chrome, Spotify, YouTube Music, Ellie"
WHISPER_BEAM_SIZE = 5
WHISPER_VAD_FILTER = False  # our own silence-based recorder already trims audio

# TinyASR (optional CPU-only backend; Windows x64 wheel, Python 3.12+).
# The package currently ships no English-only recognizer; en-es-it-pt is the
# smallest model containing English and is forced to English at decode time.
try:
    TINYASR_THREADS = max(1, min(8, int(os.getenv("TINYASR_THREADS") or "2")))
except ValueError:
    TINYASR_THREADS = 2
TINYASR_MODEL = (os.getenv("TINYASR_MODEL") or "en-es-it-pt").strip() or "en-es-it-pt"
TINYASR_LANGUAGE = "en"  # fixed English; matches the whisper path
TINYASR_OFFLINE = (os.getenv("TINYASR_OFFLINE") or "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}

# Recording after wake word / push-to-talk
SILENCE_DURATION_SECONDS = 1.2  # stop recording after this much silence
SILENCE_RMS_THRESHOLD = 0.012  # fallback RMS threshold for silence (0-1)
NOISE_FLOOR_MULTIPLIER = 2.5  # speech must be this much louder than room noise
MAX_RECORD_SECONDS = 15.0  # safety stop for continuous speech
COMMAND_START_TIMEOUT_SECONDS = 6.0  # after wake, wait this long for you to start speaking
MIN_SPEECH_SECONDS = 0.25  # ignore shorter blips
WAKE_TAIL_IGNORE_SECONDS = 0.16  # skip the tail of "Hey Ellie" when detecting speech start

# Push-to-talk fallback (global hotkey)
HOTKEY = "f9"
HOTKEY_DEBOUNCE_SECONDS = 0.4

# ---------------------------------------------------------------------------
# Text to speech
# ---------------------------------------------------------------------------
VOICE_ENGLISH = "en-IN-NeerjaNeural"
VOICE_HINDI = "hi-IN-SwaraNeural"  # legacy, unused: TTS is English-only
TTS_RATE = "+8%"
TTS_VOLUME = "+0%"
TTS_PITCH = "+0Hz"
TTS_TIMEOUT_SECONDS = 20

# Zero-shot XTTS v2 voice (Ellie clone). Model runs in a warm persistent worker
# process using the isolated .venv_xtts interpreter (torch+coqui-tts), loaded
# once at startup. Edge TTS stays as automatic fallback on any XTTS error.
XTTS_ENABLED = (os.getenv("ELLIE_XTTS_ENABLED") or "1").strip().lower() not in {
    "0",
    "false",
    "no",
    "off",
}
# XTTS stays resident in fp32 on the GPU. It is unloaded only when another
# workload needs VRAM (Qwen via Ollama, or launching a game/Godot), then
# auto-reloaded once that workload releases VRAM. Comma-separated app names or
# keywords that should trigger a VRAM handoff before launch.
XTTS_VRAM_HEAVY_APPS = tuple(
    part.strip().lower()
    for part in (os.getenv("ELLIE_VRAM_HEAVY_APPS") or "godot,blender,unity,unreal,game").split(",")
    if part.strip()
)
# The control panel passes its resolved project root so a copied runtime uses
# the project's XTTS environment and voice assets rather than its own directory.
XTTS_ROOT = Path(os.getenv("ELLIE_XTTS_ROOT") or BASE_DIR).expanduser().resolve()
XTTS_VOICE_CONFIG_PATH = XTTS_ROOT / "voice_samples" / "voice_config.json"
XTTS_REFERENCE_IDS = ["004", "010", "013", "018", "022"]
XTTS_REFERENCE_DIR = XTTS_ROOT / "voice_samples" / "clone_refs"
XTTS_TEMPERATURE = 0.55
XTTS_PYTHON = XTTS_ROOT / ".venv_xtts" / "Scripts" / "python.exe"
XTTS_WORKER_SCRIPT = XTTS_ROOT / "scripts" / "xtts_worker.py"
XTTS_STARTUP_TIMEOUT_SECONDS = 120.0
XTTS_READY_TIMEOUT_SECONDS = 120.0
XTTS_REQUEST_TIMEOUT_SECONDS = 60.0

# Native Ellie voice: GPT-SoVITS v2Pro fine-tune of Ellie's voice, isolated under
# C:\EllieVoice (separate repo, interpreter and pretrained assets). Runs in its
# own warm worker; only selected by an explicit voice switch. Missing files or
# inference errors fall back to the previous TTS engine / Edge TTS.
ELLIE_VOICE_ENABLED = (os.getenv("ELLIE_VOICE_ENABLED") or "1").strip().lower() not in {
    "0",
    "false",
    "no",
    "off",
}
ELLIE_VOICE_ROOT = Path(
    os.getenv("ELLIE_VOICE_ROOT") or r"C:\EllieVoice"
).expanduser().resolve()
ELLIE_VOICE_PYTHON = Path(
    os.getenv("ELLIE_VOICE_PYTHON") or (ELLIE_VOICE_ROOT / "venv" / "Scripts" / "python.exe")
)
ELLIE_VOICE_REPO = Path(
    os.getenv("ELLIE_VOICE_REPO") or (ELLIE_VOICE_ROOT / "GPT-SoVITS")
).expanduser().resolve()
ELLIE_VOICE_WORKER_SCRIPT = BASE_DIR / "scripts" / "ellie_voice_worker.py"
ELLIE_VOICE_MODEL_DIR = BASE_DIR / "models" / "ellie_voice"
ELLIE_VOICE_SOVITS_CKPT = ELLIE_VOICE_MODEL_DIR / "ellie_e8_s208.pth"
ELLIE_VOICE_GPT_CKPT = ELLIE_VOICE_MODEL_DIR / "ellie-e15.ckpt"
ELLIE_VOICE_REF_AUDIO = ELLIE_VOICE_MODEL_DIR / "clip_001.wav"
ELLIE_VOICE_PROMPT_TEXT = (
    "Hey, take a breath and sit down for a minute; "
    "you have been pushing yourself too hard today."
)
ELLIE_VOICE_PROMPT_LANG = "en"
ELLIE_VOICE_TEXT_LANG = "en"
ELLIE_VOICE_BERT_DIR = ELLIE_VOICE_REPO / "GPT_SoVITS" / "pretrained_models" / "chinese-roberta-wwm-ext-large"
ELLIE_VOICE_HUBERT_DIR = ELLIE_VOICE_REPO / "GPT_SoVITS" / "pretrained_models" / "chinese-hubert-base"
ELLIE_VOICE_TOP_K = 5
ELLIE_VOICE_TOP_P = 1
ELLIE_VOICE_TEMPERATURE = 1
ELLIE_VOICE_TEXT_SPLIT_METHOD = "cut5"
ELLIE_VOICE_BATCH_SIZE = 1
ELLIE_VOICE_SPEED_FACTOR = 1.0
ELLIE_VOICE_RETURN_FRAGMENT = False
ELLIE_VOICE_PARALLEL_INFER = True
ELLIE_VOICE_REPETITION_PENALTY = 1.35
ELLIE_VOICE_STARTUP_TIMEOUT_SECONDS = 180.0
ELLIE_VOICE_READY_TIMEOUT_SECONDS = 180.0
ELLIE_VOICE_REQUEST_TIMEOUT_SECONDS = 90.0

# ---------------------------------------------------------------------------
# Local commands
# ---------------------------------------------------------------------------
SCREENSHOT_DIR = Path(os.getenv("ELLIE_SCREENSHOT_DIR", str(Path.home() / "Pictures" / "Ellie")))
COMMAND_SEARCH_LIMIT = 8
HIGH_CONFIDENCE_MATCH = 0.60  # minimum fuzzy score (0-1) to accept an app name

# ---------------------------------------------------------------------------
# HUD
# ---------------------------------------------------------------------------
HUD_WIDTH = 400
HUD_HEIGHT = 300
HUD_MARGIN_RIGHT = 24
HUD_MARGIN_TOP = 24
HUD_ALPHA = 1.0  # 0.85-1.0; 1.0 is fully opaque
HUD_TOPMOST = True
HUD_FONT = "Segoe UI"

# ---------------------------------------------------------------------------
# Generic
# ---------------------------------------------------------------------------
APP_NAME = "Ellie"
LOG_LEVEL = os.getenv("ELLIE_LOG_LEVEL", "INFO").upper()
