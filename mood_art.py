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
