"""Gemini-generated text-only ASCII art: validation, prompt, and cache.

This module never executes, evaluates, or writes code. It only accepts a
strict JSON document describing printable ASCII frames, validates it, and
caches successful results under ``assets/ascii_cache/<subject>.json``.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import config

log = logging.getLogger(__name__)

ASCII_SYSTEM_INSTRUCTION = (
    "Reply ONLY with JSON, no markdown, no code. Format:\n"
    '{"title":"...","frames":["line1\\nline2\\n..."],"fps":2}\n'
    "Rules: max 48 chars wide, max 28 lines per frame, max 8 frames,\n"
    "only printable ASCII characters, no tabs, subject must be recognizable,\n"
    "1 frame if static, multiple frames only if animation adds meaning."
)

MAX_WIDTH = 48
MAX_LINES = 28
MAX_FRAMES = 8
MIN_FPS = 0.5
MAX_FPS = 12.0
DEFAULT_FPS = 2.0
MAX_TITLE_CHARS = 80

ASCII_CACHE_DIR = Path(config.BASE_DIR) / "assets" / "ascii_cache"
_SAFE_SLUG_RE = re.compile(r"[^a-z0-9]+")

# Patterns that look like executable / script / shell content rather than art.
_CODE_LIKE_RE = re.compile(
    r"(?im)(?:"
    r"^\s*(?:def|class|import|from|return|function|const|let|var|public|private|"
    r"protected|void|static|#include|#!|<\?|eval|exec|lambda)\b"
    r"|\b(?:subprocess|powershell|cmd\.exe|os\.system|system\s*\(|eval\s*\(|"
    r"exec\s*\(|__import__|base64|invoke-expression|iex|rm\s+-rf|"
    r"pip\s+install|npm\s+install|sudo\s+|chmod\s+|curl\s+|wget\s+)\b"
    r"|\.(?:py|ps1|bat|cmd|sh|exe)\b"
    r"|<\s*/?\s*(?:script|html|body|div|iframe|svg)\b"
    r"|=>|`|\$\(|\$\{"
    r"|;\s*$"
    r")"
)


class AsciiArtError(RuntimeError):
    """Final failure after validation/retry."""


@dataclass(frozen=True)
class AsciiArt:
    title: str
    frames: tuple[str, ...]
    fps: float
    subject: str = ""

    def as_payload(self) -> dict[str, Any]:
        return {"title": self.title, "frames": list(self.frames), "fps": self.fps}


def subject_slug(subject: str) -> str:
    text = (subject or "").strip().lower()
    # "draw ascii art of a cat" and "draw ascii art of cat" share cat.json.
    text = re.sub(r"^(?:a|an|the)\s+", "", text)
    slug = _SAFE_SLUG_RE.sub("_", text).strip("_")
    return slug[:60] or "art"


def cache_path(subject: str, *, cache_dir: Path | None = None) -> Path:
    base = Path(cache_dir) if cache_dir is not None else ASCII_CACHE_DIR
    return base / f"{subject_slug(subject)}.json"


def build_prompt(subject: str, *, error: str | None = None) -> str:
    prompt = (
        f"Subject: {subject}\n"
        "Create a recognizable printable-ASCII drawing of this subject and "
        "return it in the required JSON format.\n"
        "JSON escaping rules (important):\n"
        "- Return one JSON object only, with no markdown fences, comments, or extra text.\n"
        "- Put each frame in a JSON string; write newlines as the two characters \\n, "
        "never as raw line breaks.\n"
        "- Every literal backslash in the artwork must be escaped as two backslashes "
        "inside the JSON string. For example, a cat face using /\\_/\\ in the drawing "
        "must be written as /\\\\_/\\\\ in the JSON text.\n"
        "- Do not use double-quote characters inside frame strings; use single quotes "
        "or other printable ASCII characters instead.\n"
        "- Keep spaces and punctuation inside the JSON strings so the art stays aligned."
    )
    if error:
        prompt += (
            f"\nYour previous reply was rejected: {error}. "
            "Return corrected JSON that obeys every rule, including the JSON escaping rules above."
        )
    return prompt


def _normalize_frame(frame: str) -> str:
    text = frame.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip(" ") for line in text.split("\n")]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines)


def _is_printable_ascii(text: str) -> bool:
    return all(32 <= ord(char) <= 126 or char == "\n" for char in text)


def validate_ascii_art(data: Any, *, subject: str = "") -> tuple[bool, AsciiArt | None, str]:
    """Strictly validate a decoded JSON object describing ASCII art."""
    if not isinstance(data, dict):
        return False, None, "top-level JSON must be an object"
    title = data.get("title")
    if not isinstance(title, str) or not title.strip():
        return False, None, "missing title"
    title = title.strip()
    if len(title) > MAX_TITLE_CHARS:
        return False, None, f"title is too long ({len(title)} > {MAX_TITLE_CHARS})"
    if not _is_printable_ascii(title) or "\n" in title:
        return False, None, "title contains non-ASCII or control characters"
    if _CODE_LIKE_RE.search(title):
        return False, None, "title looks like code"

    frames = data.get("frames")
    if not isinstance(frames, list) or not frames:
        return False, None, "frames must be a non-empty array"
    if len(frames) > MAX_FRAMES:
        return False, None, f"too many frames ({len(frames)} > {MAX_FRAMES})"

    fps = data.get("fps", DEFAULT_FPS)
    if isinstance(fps, bool) or not isinstance(fps, (int, float)):
        return False, None, "fps must be a number"
    fps = float(fps)
    if not (MIN_FPS <= fps <= MAX_FPS):
        return False, None, f"fps out of range ({fps}; allowed {MIN_FPS}-{MAX_FPS})"

    cleaned_frames: list[str] = []
    for index, frame in enumerate(frames, start=1):
        if not isinstance(frame, str):
            return False, None, f"frame {index} is not a string"
        if not _is_printable_ascii(frame):
            return False, None, f"frame {index} contains non-ASCII or control characters"
        if "\t" in frame:
            return False, None, f"frame {index} contains a tab"
        normalized = _normalize_frame(frame)
        if not normalized.strip():
            return False, None, f"frame {index} is empty"
        lines = normalized.split("\n")
        if len(lines) > MAX_LINES:
            return False, None, f"frame {index} has too many lines ({len(lines)} > {MAX_LINES})"
        for line_number, line in enumerate(lines, start=1):
            if len(line) > MAX_WIDTH:
                return False, None, (
                    f"frame {index} line {line_number} is too wide "
                    f"({len(line)} > {MAX_WIDTH} chars)"
                )
            if not _is_printable_ascii(line):
                return False, None, f"frame {index} line {line_number} has non-ASCII characters"
            if "\t" in line:
                return False, None, f"frame {index} line {line_number} contains a tab"
            if _CODE_LIKE_RE.search(line):
                return False, None, f"frame {index} line {line_number} looks like code"
        # Reject code spread across lines inside one frame too.
        if _CODE_LIKE_RE.search(normalized):
            return False, None, f"frame {index} contains code-like content"
        cleaned_frames.append(normalized)

    art = AsciiArt(
        title=title,
        frames=tuple(cleaned_frames),
        fps=round(fps, 2),
        subject=subject,
    )
    return True, art, ""


def parse_ascii_art(raw: str, *, subject: str = "") -> tuple[bool, AsciiArt | None, str]:
    """Parse and validate a raw JSON reply from Gemini."""
    text = (raw or "").strip()
    if not text:
        return False, None, "the reply was empty"
    if text.startswith("```") or text.endswith("```"):
        return False, None, "reply must be plain JSON with no markdown or code fences"
    try:
        data = json.loads(text)
    except (ValueError, TypeError) as exc:
        return False, None, f"invalid JSON ({exc})"
    return validate_ascii_art(data, subject=subject)


def load_cached(subject: str, *, cache_dir: Path | None = None) -> AsciiArt | None:
    """Return cached valid ASCII art for a subject, or None."""
    path = cache_path(subject, cache_dir=cache_dir)
    try:
        raw = path.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError) as exc:
        log.warning("Ignoring malformed ASCII cache %s: %s", path, exc)
        return None
    valid, art, reason = validate_ascii_art(data, subject=subject)
    if not valid or art is None:
        log.warning("Ignoring invalid ASCII cache %s: %s", path, reason)
        return None
    return art


def save_cache(art: AsciiArt, *, cache_dir: Path | None = None) -> Path | None:
    """Atomically write validated art under assets/ascii_cache/<subject>.json."""
    path = cache_path(art.subject or art.title, cache_dir=cache_dir)
    payload = art.as_payload()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
        return path
    except OSError as exc:
        log.warning("Could not write ASCII cache %s: %s", path, exc)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return None
