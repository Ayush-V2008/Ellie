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
MAX_SAVED_ARTS = 40
ART_COLLECTION_PATH = Path(config.BASE_DIR) / "ellie_art_collection.json"
_COLLECTION_LOCK = threading.Lock()
_FENCE_LINE_RE = re.compile(r"^\s*```")

ART_SYSTEM_PROMPT = (
    "You are Ellie, a small companion character who draws her own tiny monospace ASCII "
    "portraits. Return ONLY the ASCII art itself: no markdown fences, no title, no labels, "
    "no explanation, and no surrounding text."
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


def validate_art(text: str) -> tuple[bool, str, str]:
    """Return ``(valid, cleaned, error)`` for a candidate ASCII portrait."""
    cleaned = strip_markdown_fences(text)
    lines = [line.rstrip() for line in cleaned.split("\n")]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return False, "", "the art was empty"
    if len(lines) > MAX_ART_LINES:
        return False, "", f"too many lines ({len(lines)} > {MAX_ART_LINES})"
    for number, line in enumerate(lines, start=1):
        if len(line) > MAX_ART_WIDTH:
            return False, "", f"line {number} is too wide ({len(line)} > {MAX_ART_WIDTH} chars)"
        for char in line:
            code = ord(char)
            if code < 32 or code > 126:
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


def build_art_prompt(
    mood: str,
    topic: str,
    examples: list[str],
    *,
    error: str | None = None,
) -> str:
    """Prompt for one self-generated portrait in Ellie's tiny ASCII style."""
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
        if entry["mood"] == mood and entry["art"] not in examples:
            examples.append(entry["art"])
    for art in mood_art.MOOD_VARIANTS.get(mood, []):
        if len(examples) >= limit:
            break
        if art not in examples:
            examples.append(art)
    return examples
