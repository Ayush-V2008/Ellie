"""Self-generated ASCII art prompts, validation, and the local art collection."""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

import config
import mood_art

log = logging.getLogger(__name__)

MAX_ART_WIDTH = 24
MAX_ART_LINES = 10
MAX_BIG_ART_WIDTH = 40
MAX_BIG_ART_LINES = 18
MAX_SAVED_ARTS = 40
ART_COLLECTION_PATH = Path(config.BASE_DIR) / "ellie_art_collection.json"
_COLLECTION_LOCK = threading.Lock()
_FENCE_LINE_RE = re.compile(r"^\s*```")
_BIG_ART_CUE_RE = re.compile(
    r"\b(?:big|large|huge|detailed|intricate|elaborate|more\s+detail)\b",
    re.IGNORECASE,
)
_GENERIC_ART_TOPIC_RE = re.compile(
    r"(?:something|anything|whatever|"
    r"something\s+(?:cute|cool|nice|pretty|happy|sad)|"
    r"cute|cool|nice|pretty|happy|sad|me)",
    re.IGNORECASE,
)

# Two big library-style samples used only by the big-art prompt.
BIG_ART_SAMPLES = (
    "              /\\________/\\\n"
    "             /   o    o   \\\n"
    "            |     \\__/     |\n"
    "             \\   ______   /\n"
    "           ___)/  ____  \\(___\n"
    "          /    \\ /    \\ /    \\\n"
    "         |  /\\  |  /\\  |  /\\  |\n"
    "          \\/  \\_|_/  \\_|_/  \\/\n"
    "           \\      ____      /\n"
    "            \\____/    \\____/\n"
    "                /______\\",
    "              ░▒▓███▓▒░\n"
    "            ░▒▓███████▓▒░\n"
    "           ░▒▓██▓▓▓▓▓██▓▒░\n"
    "          ░▒▓██  ⣿ ⣿  ██▓▒░\n"
    "          ░▒▓███  ▄▄  ███▓▒░\n"
    "           ░▒▓███▓▓▓███▓▒░\n"
    "            ░▒▓███████▓▒░\n"
    "              ░▒▓███▓▒░\n"
    "             ░▒▓█████▓▒░\n"
    "            ░▒▓███████▓▒░\n"
    "           ░▒▓█████████▓▒░",
)

ART_SYSTEM_PROMPT = (
    "You are Ellie, a small companion character who draws her own monospace ASCII and "
    "block-character artwork. Return ONLY the art itself: no markdown fences, no title, "
    "no labels, no explanation, and no surrounding text."
)


def _normalize_newlines(text: str) -> str:
    return (text or "").replace("\r\n", "\n").replace("\r", "\n")


def strip_markdown_fences(text: str) -> str:
    """Remove markdown code fences and anything outside a fenced block."""
    normalized = _normalize_newlines(text)
    fenced = re.search(r"```[^\n]*\n(.*?)\n?```", normalized, re.DOTALL)
    if fenced:
        normalized = fenced.group(1)
    else:
        normalized = normalized.replace("```", "")
        lines = [line for line in normalized.split("\n") if not _FENCE_LINE_RE.match(line)]
        normalized = "\n".join(lines)
    return _normalize_newlines(normalized)


def _is_big_art_char(char: str) -> bool:
    """Block Elements (█▓▒░...) and Braille Patterns (⣿...) for big art."""
    code = ord(char)
    return 0x2580 <= code <= 0x259F or 0x2800 <= code <= 0x28FF


def validate_art(text: str, *, big: bool = False) -> tuple[bool, str, str]:
    """Return ``(valid, cleaned, error)`` for a candidate portrait/artwork."""
    cleaned = strip_markdown_fences(text)
    lines = [line.rstrip() for line in cleaned.split("\n")]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return False, "", "the art was empty"
    max_width = MAX_BIG_ART_WIDTH if big else MAX_ART_WIDTH
    max_lines = MAX_BIG_ART_LINES if big else MAX_ART_LINES
    if len(lines) > max_lines:
        return False, "", f"too many lines ({len(lines)} > {max_lines})"
    for number, line in enumerate(lines, start=1):
        if len(line) > max_width:
            return False, "", f"line {number} is too wide ({len(line)} > {max_width} chars)"
        for char in line:
            code = ord(char)
            allowed = 32 <= code <= 126 or (big and _is_big_art_char(char))
            if not allowed:
                if big:
                    return (
                        False,
                        "",
                        f"line {number} contains characters other than ASCII, blocks, or braille",
                    )
                return False, "", f"line {number} contains non-ASCII or control characters"
            if char == "`":
                return False, "", f"line {number} contains a backtick/markdown fence"
    if not any(line.strip() for line in lines):
        return False, "", "the art was empty"
    return True, "\n".join(lines), ""


def extract_draw_topic(text: str) -> str:
    """Pull the requested subject out of a draw command."""
    topic = " ".join((text or "").split())
    topic = re.sub(
        r"^(?:(?:hey|hi|ok|okay)?\s*ellie[,\s]+)?(?:please\s+)?"
        r"(?:(?:can|could|would|will)\s+you\s+)?"
        r"(?:(?:draw|sketch|doodle)\b\s*|"
        r"(?:show|show\s+me|show\s+us|let\s+me\s+see|display)\s+"
        r"(?:(?:me|us)\s+)?(?:your|some|a|the)\s+(?:art|artwork|drawing|portrait|doodle|picture|sketch)\b\s*)",
        "",
        topic,
        flags=re.IGNORECASE,
    ).strip()
    topic = re.sub(r"^(?:me|us|for\s+me)\s+", "", topic, flags=re.IGNORECASE).strip()
    topic = re.sub(r"^(?:a|an|the|some|something)\s+", "", topic, flags=re.IGNORECASE).strip()
    topic = re.sub(r"^(?:of|about|with)\s+", "", topic, flags=re.IGNORECASE).strip()
    topic = re.sub(r"[.!?]+$", "", topic).strip()
    return topic or "Ellie's current mood"


def is_big_art_request(text: str, topic: str | None = None) -> bool:
    """Big mode for specific subjects or explicit big/detailed requests."""
    raw = text or ""
    if _BIG_ART_CUE_RE.search(raw):
        return True
    topic = extract_draw_topic(raw) if topic is None else topic
    cleaned = " ".join(str(topic).lower().split())
    if not cleaned or cleaned == "ellie's current mood":
        return False
    return not _GENERIC_ART_TOPIC_RE.fullmatch(cleaned)


def big_art_examples() -> list[str]:
    """The two big library-style samples included in the big-art prompt."""
    return list(BIG_ART_SAMPLES[:2])


def build_art_prompt(
    mood: str,
    topic: str,
    examples: list[str],
    *,
    big: bool = False,
    error: str | None = None,
) -> str:
    """Prompt for one self-generated mood portrait or big detailed artwork."""
    example_blocks = []
    for index, example in enumerate(examples, start=1):
        example_blocks.append(f"Example {index}:\n{example}")
    examples_text = "\n\n".join(example_blocks) if example_blocks else "(none)"
    retry_note = ""
    if error:
        retry_note = (
            f"\nYour previous attempt was rejected: {error}. "
            "Return corrected art that obeys every rule.\n"
        )
    if big:
        return (
            "Draw ONE big, detailed monospace artwork of the requested subject yourself.\n"
            f"Mood: {mood}\n"
            f"Subject from the user's words: {topic}\n\n"
            "Style references (big library-style samples; create something original):\n"
            f"{examples_text}\n\n"
            "STRICT RULES:\n"
            f"- Maximum {MAX_BIG_ART_WIDTH} characters wide (count every character and space).\n"
            f"- Maximum {MAX_BIG_ART_LINES} lines.\n"
            "- Fill the canvas with a rich, recognizable, detailed drawing.\n"
            "- Printable ASCII plus Unicode block characters (e.g. █ ▓ ▒ ░) and "
            "braille patterns (e.g. ⣿) are allowed. No emoji, tabs, or other Unicode.\n"
            "- No markdown code fences and no backticks.\n"
            "- No explanation, title, labels, or text outside the art.\n"
            "- Return ONLY the art itself."
            f"{retry_note}"
        )
    return (
        "Draw ONE small monospace ASCII portrait of Ellie yourself.\n"
        f"Mood: {mood}\n"
        f"Topic from the user's words: {topic}\n\n"
        "Style references (same small monospace style; create something original):\n"
        f"{examples_text}\n\n"
        "STRICT RULES:\n"
        f"- Maximum {MAX_ART_WIDTH} characters wide (count every character and space).\n"
        f"- Maximum {MAX_ART_LINES} lines.\n"
        "- Monospace ASCII only: printable ASCII characters, newlines, no Unicode, no emoji, no tabs.\n"
        "- No markdown code fences and no backticks.\n"
        "- No explanation, title, labels, or text outside the art.\n"
        "- Return ONLY the art itself."
        f"{retry_note}"
    )


# ---------------------------------------------------------------------------
# Pinned / praised art collection (saved examples for future generation)
# ---------------------------------------------------------------------------
def _read_collection(path: Path) -> list[dict[str, Any]]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as exc:
        log.warning("Could not read art collection %s: %s", path, exc)
        return []
    try:
        data = json.loads(raw)
    except (ValueError, TypeError) as exc:
        log.warning("Ignoring malformed art collection %s: %s", path, exc)
        return []
    if not isinstance(data, list):
        return []
    entries: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        mood = item.get("mood")
        art = item.get("art")
        date = item.get("date")
        if isinstance(mood, str) and isinstance(art, str) and art.strip() and isinstance(date, str):
            entries.append({"mood": mood, "art": art, "date": date})
    return entries


def load_art_collection(path: Path | None = None) -> list[dict[str, Any]]:
    target = Path(path) if path is not None else ART_COLLECTION_PATH
    with _COLLECTION_LOCK:
        return _read_collection(target)


def save_art_to_collection(mood: str, art: str, *, path: Path | None = None) -> bool:
    """Append pinned/praised art to the JSON collection (deduplicated)."""
    art = (art or "").strip("\n")
    if not art.strip():
        return False
    mood = mood if isinstance(mood, str) and mood else "playful"
    entry = {
        "mood": mood,
        "art": art,
        "date": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    target = Path(path) if path is not None else ART_COLLECTION_PATH
    with _COLLECTION_LOCK:
        entries = _read_collection(target)
        if any(item["mood"] == mood and item["art"] == art for item in entries):
            return True
        entries.append(entry)
        if len(entries) > MAX_SAVED_ARTS:
            entries = entries[-MAX_SAVED_ARTS:]
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + ".tmp")
            tmp.write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, target)
            return True
        except OSError as exc:
            log.warning("Could not save art collection %s: %s", target, exc)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return False


def examples_for_mood(
    mood: str,
    *,
    limit: int = 2,
    path: Path | None = None,
) -> list[str]:
    """Up to ``limit`` examples for a mood: saved arts first, then library ones."""
    examples: list[str] = []
    for entry in reversed(load_art_collection(path)):
        if len(examples) >= limit:
            break
        if (
            entry["mood"] == mood
            and entry["art"] not in examples
            and validate_art(entry["art"])[0]
        ):
            examples.append(entry["art"])
    for art in mood_art.MOOD_VARIANTS.get(mood, []):
        if len(examples) >= limit:
            break
        if art not in examples:
            examples.append(art)
    return examples
