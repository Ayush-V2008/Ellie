"""Small ASCII portraits reflecting Ellie's conversational mood."""

from __future__ import annotations

import re
from datetime import datetime

MOOD_ART = {
    "playful": " /\\_/\\\n( o.o )\n > ^ <",
    "proud": " \\(^_^)/\n  /| |\\\n   / \\",
    "caring": "  .-.\n(o o)\n |=|\n __|__",
    "sleepy": " .-.__\n( -.- ) z\n /   \\",
    "annoyed": " .-.\n( -_- )\n /|__|\\\n  /  \\",
}

_CARE_RE = re.compile(
    r"\b(?:sad|stressed|overwhelmed|anxious|lonely|hurt|worried|scared|rough day|"
    r"feeling down|bad day|panic|grief|crying|upset)\b",
    re.IGNORECASE,
)
_PROUD_RE = re.compile(
    r"\b(?:proud|finished|completed|fixed|solved|nailed|won|passed|achieved|"
    r"made progress|got it working|shipped)\b",
    re.IGNORECASE,
)
_SLEEPY_RE = re.compile(
    r"\b(?:sleepy|exhausted|bedtime|going to sleep|need sleep|can't stay awake|"
    r"cannot stay awake|worn out)\b",
    re.IGNORECASE,
)
_ANNOYED_RE = re.compile(
    r"\b(?:ignored me|ignoring me|again\?|still procrastinating|procrastinating|"
    r"you forgot|you did it again|annoyed|frustrated|messing around)\b",
    re.IGNORECASE,
)


def classify_mood(user_text: str, reply: str, *, now: datetime | None = None) -> str:
    """Choose a lightweight companion mood from the current exchange and local time."""
    exchange = f"{user_text or ''}\n{reply or ''}"
    if _CARE_RE.search(exchange):
        return "caring"
    if _PROUD_RE.search(exchange):
        return "proud"
    if _ANNOYED_RE.search(exchange):
        return "annoyed"
    if _SLEEPY_RE.search(exchange):
        return "sleepy"
    local_now = now or datetime.now().astimezone()
    if local_now.hour >= 23 or local_now.hour < 5:
        return "sleepy"
    return "playful"


def mood_art_for(user_text: str, reply: str, *, now: datetime | None = None) -> str:
    """Return the ASCII portrait for the exchange's detected mood."""
    return MOOD_ART[classify_mood(user_text, reply, now=now)]


# ---------------------------------------------------------------------------
# Content-window state shared with the chat prompts (local only, no model call)
# ---------------------------------------------------------------------------
_current_mood = "playful"
_current_art = MOOD_ART["playful"]
_current_visible = False


def set_current_art(mood: str, art: str, *, visible: bool = True) -> None:
    """Record the latest portrait so chat context knows what Ellie drew."""
    global _current_mood, _current_art, _current_visible
    _current_mood = mood if mood in MOOD_ART else "playful"
    _current_art = art or MOOD_ART[_current_mood]
    _current_visible = bool(visible)


def set_current_visible(visible: bool) -> None:
    global _current_visible
    _current_visible = bool(visible)


def current_art_context_line() -> str:
    """Describe the content window/mood for the system prompt of either brain."""
    state = "visible" if _current_visible else "hidden"
    return (
        "Your content window sits above your orb and can show ASCII portraits. "
        "You can draw through your local mood_art.py portraits; local code shows the "
        "chosen portrait in your content window. You have access to that window, so "
        "never say you have no hands or that you need a window to draw.\n"
        f"Current mood: {_current_mood}. Current content window: {state}. "
        f"Current portrait:\n{_current_art}"
    )


_PRAISE_WORD_PATTERN = (
    r"(?:nice|cute|good|wow|beautiful|achha|achcha|accha|acha|achhaa|"
    r"badhiya|badhiyaa|badhia|badiya|badiyaa|sundar|sundara|soondar)"
)
_PRAISE_RE = re.compile(rf"\b{_PRAISE_WORD_PATTERN}\b", re.IGNORECASE)
_PRAISE_NEGATIVE_RE = re.compile(
    r"\b(?:not\s+(?:nice|cute|good|beautiful)|no\s+good|bad\s+(?:art|drawing|picture)|"
    r"good\s+(?:morning|night|evening|afternoon|bye|luck)|sounds?\s+good|"
    r"good\s+(?:idea|point|question|to\s+go)|i'?m\s+good|i\s+am\s+good|"
    r"all\s+good|we'?re\s+good)\b",
    re.IGNORECASE,
)
_DIRECT_PRAISE_RE = re.compile(
    rf"\b(?:so|very|really|super|too|looks?|that'?s|it'?s|is|are|was|were)\s+"
    rf"{_PRAISE_WORD_PATTERN}\b|"
    r"\b(?:good\s+job|nice\s+work|nice\s+art|good\s+art|nice\s+drawing|good\s+drawing|"
    r"cute\s+art|cute\s+drawing|beautiful\s+(?:art|drawing|work)|well\s+done|"
    r"badhiya\s+(?:art|drawing|work)|sundar\s+(?:art|drawing))\b",
    re.IGNORECASE,
)


def is_praise_for_art(text: str) -> bool:
    """Local praise detector for art (includes Hinglish praise words)."""
    cleaned = " ".join((text or "").split())
    if not cleaned or _PRAISE_NEGATIVE_RE.search(cleaned):
        return False
    if _DIRECT_PRAISE_RE.search(cleaned):
        return True
    if len(cleaned.split()) <= 6 and _PRAISE_RE.search(cleaned):
        return True
    return False
