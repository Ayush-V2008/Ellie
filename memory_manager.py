"""Local durable user profile and extraction scheduling."""

from __future__ import annotations

import logging
import re
import threading
from collections import deque
from difflib import SequenceMatcher
from pathlib import Path
from typing import Callable, Iterable

import config

log = logging.getLogger(__name__)

PROFILE_SECTIONS = (
    "Facts",
    "Preferences",
    "Projects",
    "Routines",
    "Mood/Patterns",
    "Inside Jokes",
    "Important Dates",
)
PROFILE_HEADER = "# Ellie User Profile"
MAX_PROFILE_TOKENS = 800
_COMMAND_RE = re.compile(r"^\s*(remember|forget)\s+(.+?)\s*$", re.IGNORECASE)
_CORRECTION_RE = re.compile(
    r"^\s*actually[\s,:-]+i\s+(hate|dislike|love|like|prefer|don't like|do not like)\s+(.+?)\s*[.!]*\s*$",
    re.IGNORECASE,
)
_NON_DURABLE_RE = re.compile(
    r"^(?:what|when|where|why|how|who|which|can you|could you|would you|will you|"
    r"open|close|launch|start|stop|play|pause|resume|set|turn|increase|decrease|"
    r"show|tell me|explain|calculate|search|find|remind me|"
    r"(?:the )?user (?:asked|requested|said|commanded)\b)",
    re.IGNORECASE,
)
_TOPIC_STOPWORDS = {
    "actually", "i", "me", "my", "you", "the", "a", "an", "is", "am", "are",
    "was", "were", "be", "being", "been", "to", "of", "for", "about", "that",
    "this", "it", "not", "don't", "do", "does", "did", "hate", "dislike", "love",
    "like", "prefer", "really", "just",
}


def _empty_profile() -> str:
    return PROFILE_HEADER + "\n\n" + "\n\n".join(f"## {section}\n" for section in PROFILE_SECTIONS)


def _sections(profile: str) -> tuple[str, dict[str, list[str]]]:
    title = PROFILE_HEADER
    result = {section: [] for section in PROFILE_SECTIONS}
    current: str | None = None
    for line in (profile or "").splitlines():
        if line.startswith("# ") and not line.startswith("## "):
            title = line
            current = None
        elif line.startswith("## "):
            name = line[3:].strip()
            current = name if name in result else None
        elif current and line.strip():
            result[current].append(line.rstrip())
    return title, result


def _entry_key(line: str) -> str:
    value = line.strip()
    if value.startswith("- "):
        value = value[2:]
    return " ".join(re.findall(r"\w+", value.casefold()))


def _deduplicate_sections(sections: dict[str, list[str]]) -> dict[str, list[str]]:
    seen: set[str] = set()
    for section in PROFILE_SECTIONS:
        unique = []
        for line in sections[section]:
            key = _entry_key(line)
            if key and key not in seen:
                seen.add(key)
                unique.append(line.strip())
        sections[section] = unique
    return sections


def _durable_profile(profile: str) -> str:
    title, sections = _sections(profile)
    for section in PROFILE_SECTIONS:
        sections[section] = [
            line.strip()
            for line in sections[section]
            if line.strip().startswith("- ")
            and not line.rstrip().endswith("?")
            and not _NON_DURABLE_RE.match(line.strip()[2:])
        ]
    return UserMemory._render(title, _deduplicate_sections(sections))


def _topic_words(text: str) -> set[str]:
    return {
        word for word in re.findall(r"\w+", text.casefold())
        if word not in _TOPIC_STOPWORDS and len(word) > 1
    }


def _is_forget_match(line: str, query: str) -> bool:
    entry = line[2:].strip() if line.startswith("- ") else line.strip()
    normalized_entry = " ".join(re.findall(r"\w+", entry.casefold()))
    normalized_query = " ".join(re.findall(r"\w+", query.casefold()))
    if normalized_query in normalized_entry:
        return True
    if SequenceMatcher(None, normalized_entry, normalized_query).ratio() >= 0.78:
        return True
    query_words = _topic_words(query)
    entry_words = _topic_words(entry)
    if query_words and entry_words:
        overlap = len(query_words & entry_words) / len(query_words | entry_words)
        return overlap >= 0.75
    return False


def limit_profile(profile: str, max_tokens: int = MAX_PROFILE_TOKENS) -> str:
    """Keep the profile within an approximate token budget, dropping older low-priority entries first."""
    title, sections = _sections(profile)

    def render() -> str:
        blocks = [title]
        blocks.extend(f"## {name}\n" + "\n".join(sections[name]) for name in PROFILE_SECTIONS)
        return "\n\n".join(blocks).strip() + "\n"

    limit = max(1, max_tokens) * 4
    discard_order = (
        "Mood/Patterns",
        "Routines",
        "Important Dates",
        "Inside Jokes",
        "Projects",
        "Preferences",
        "Facts",
    )
    while len(render()) > limit:
        removed = False
        for section in discard_order:
            if sections[section]:
                sections[section].pop(0)
                removed = True
                break
        if not removed:
            text = render()
            return text[:limit].rsplit("\n", 1)[0].rstrip() + "\n"
    return render()


def load_profile_for_prompt(path: Path | None = None) -> str:
    target = Path(path or config.PROFILE_PATH)
    if not config.MEMORY_ENABLED or not target.is_file():
        return ""
    profile = limit_profile(target.read_text(encoding="utf-8", errors="replace"))
    if not profile.strip():
        return ""
    return f"Durable user profile (use naturally; do not recite):\n{profile}"


class UserMemory:
    def __init__(
        self,
        path: Path | None = None,
        extractor: Callable[[list[dict[str, str]], str], str] | None = None,
        extract_every: int | None = None,
        enabled: bool | None = None,
    ) -> None:
        self.path = Path(path or config.PROFILE_PATH)
        self.extractor = extractor
        self.extract_every = max(1, int(extract_every or config.MEMORY_EXTRACT_EVERY))
        self.enabled = config.MEMORY_ENABLED if enabled is None else bool(enabled)
        self._lock = threading.RLock()
        self._extract_lock = threading.Lock()
        self._turn_count = 0
        self._recent_turns: deque[dict[str, str]] = deque(maxlen=20)
        if self.enabled and not self.path.exists():
            self._atomic_write(_empty_profile())
        elif self.enabled:
            existing = self.path.read_text(encoding="utf-8", errors="replace")
            normalized = self._render(*_deduplicate_sections_from(existing))
            if normalized != existing:
                self._atomic_write(normalized)

    def read_profile(self) -> str:
        with self._lock:
            if not self.path.is_file():
                return _empty_profile()
            title, sections = _deduplicate_sections_from(
                self.path.read_text(encoding="utf-8", errors="replace")
            )
            return limit_profile(self._render(title, sections))

    def profile_for_prompt(self) -> str:
        if not self.enabled:
            return ""
        try:
            return load_profile_for_prompt(self.path)
        except Exception:
            log.exception("[memory] could not load user profile")
            return ""

    def handle_command(self, text: str) -> tuple[bool, str]:
        if not self.enabled:
            return False, ""
        normalized = " ".join((text or "").split())
        if re.fullmatch(r"what do you remember(?: about me)?\??", normalized, re.IGNORECASE):
            profile = self.read_profile()
            entries = [line[2:].strip() for line in profile.splitlines() if line.startswith("- ")]
            if not entries:
                return True, "I don't have anything saved about you yet."
            return True, "Here's what I remember: " + "; ".join(entries[:8]) + "."

        match = _COMMAND_RE.fullmatch(normalized)
        correction = _CORRECTION_RE.fullmatch(normalized)
        if not match and not correction:
            return False, ""
        command = "correct" if correction else match.group(1).lower()
        thing = correction.group(2).strip() if correction else match.group(2).strip()
        if not thing:
            return False, ""
        with self._lock:
            profile = self.read_profile()
            title, sections = _sections(profile)
            if command == "correct":
                if re.search(r"\b(password|passcode|api[\s_-]*key|secret|access token)\b", thing, re.IGNORECASE):
                    return True, "I can't save passwords, API keys, or secrets."
                verb = correction.group(1).lower()
                replacement = f"- I {verb} {thing.rstrip('.!?')}"
                topic = _topic_words(thing)
                for section in PROFILE_SECTIONS:
                    if section != "Preferences":
                        continue
                    kept = []
                    for line in sections[section]:
                        prior_topic = _topic_words(line)
                        union = topic | prior_topic
                        similarity = len(topic & prior_topic) / len(union) if union else 0
                        if topic and (topic <= prior_topic or similarity >= 0.6):
                            continue
                        kept.append(line)
                    sections[section] = kept
                sections["Preferences"].append(replacement)
                self._atomic_write(self._render(title, _deduplicate_sections(sections)))
                return True, "Got it, correction saved. I'll remember the updated preference."
            if command == "remember":
                if re.search(r"\b(password|passcode|api[\s_-]*key|secret|access token)\b", thing, re.IGNORECASE):
                    return True, "I can't save passwords, API keys, or secrets."
                entry = f"- {thing}"
                if _entry_key(entry) in {_entry_key(line) for lines in sections.values() for line in lines}:
                    return True, "I already have that saved."
                target_section = (
                    "Preferences"
                    if re.match(r"^(?:I\s+(?:like|love|prefer|hate|dislike|don't like|do not like))\b", thing, re.IGNORECASE)
                    else "Facts"
                )
                sections[target_section].append(entry)
                updated = self._render(title, _deduplicate_sections(sections))
                self._atomic_write(limit_profile(updated))
                return True, "Got it. I'll remember that."

            removed = False
            for section in PROFILE_SECTIONS:
                kept = []
                for line in sections[section]:
                    if _is_forget_match(line, thing):
                        removed = True
                    else:
                        kept.append(line)
                sections[section] = kept
            if removed:
                self._atomic_write(self._render(title, sections))
                return True, "Okay, I forgot that."
            return True, "I couldn't find that in my saved profile."

    def record_turn(self, user_text: str, assistant_text: str, recent_turns: Iterable[dict[str, str]]) -> None:
        if not self.enabled:
            return
        with self._lock:
            self._turn_count += 1
            self._recent_turns.append({"user": user_text, "assistant": assistant_text})
            due = self._turn_count % self.extract_every == 0
        if due:
            self.extract(list(recent_turns))

    def extract(self, recent_turns: list[dict[str, str]] | None = None) -> bool:
        if not self.enabled or self.extractor is None:
            return False
        try:
            with self._extract_lock:
                with self._lock:
                    turns = list(recent_turns) if recent_turns is not None else list(self._recent_turns)
                    current = self.read_profile()
                if not turns:
                    print("[memory] no-change")
                    return False
                updated = self.extractor(turns, current)
                if not isinstance(updated, str) or not updated.strip():
                    raise ValueError("profile extractor returned an empty or non-text result")
                if any(f"## {section}" not in updated for section in PROFILE_SECTIONS):
                    raise ValueError("profile extractor omitted one or more required sections")
                updated = limit_profile(_durable_profile(updated))
                if updated.strip() == current.strip():
                    print("[memory] no-change")
                    return False
                self._atomic_write(updated)
                print("[memory] updated")
                return True
        except Exception:
            log.exception("[memory] profile extraction failed")
            print("[memory] no-change")
            return False

    @staticmethod
    def _render(title: str, sections: dict[str, list[str]]) -> str:
        blocks = [title]
        blocks.extend(f"## {name}\n" + "\n".join(sections[name]) for name in PROFILE_SECTIONS)
        return "\n\n".join(blocks).strip() + "\n"

    def _atomic_write(self, profile: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = self.path.with_name("profile.tmp")
        backup_path = self.path.with_name("profile.bak")
        if self.path.is_file():
            backup_path.write_text(self.path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
        temp_path.write_text(profile, encoding="utf-8", newline="\n")
        temp_path.replace(self.path)


def _deduplicate_sections_from(profile: str) -> tuple[str, dict[str, list[str]]]:
    title, sections = _sections(profile)
    return title, _deduplicate_sections(sections)
