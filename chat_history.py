"""Append-only JSONL chat history shared with the GUI history tab.

Each exchange is stored as one ``you`` line followed by one ``ellie`` line.
Writes are best-effort: a history failure must never interrupt a chat turn.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)

VALID_ROLES = ("you", "ellie")
VALID_SOURCES = ("voice", "typed", "screen_peek", "proactive")
MAX_LINES = 5000
KEEP_LINES = 4000
DEFAULT_DEDUPE_SECONDS = 30.0


class ChatHistoryWriter:
    def __init__(
        self,
        path: str | Path,
        *,
        max_lines: int = MAX_LINES,
        keep_lines: int = KEEP_LINES,
        dedupe_seconds: float = DEFAULT_DEDUPE_SECONDS,
    ) -> None:
        self.path = Path(path)
        self.max_lines = max_lines
        self.keep_lines = keep_lines
        self.dedupe_seconds = dedupe_seconds
        self._lock = threading.Lock()
        self._last_key: tuple | None = None
        self._last_time = 0.0
        self._line_count: int | None = None

    @staticmethod
    def _entry(role: str, text: str, source: str) -> dict:
        if role not in VALID_ROLES:
            raise ValueError(f"invalid role: {role!r}")
        if source not in VALID_SOURCES:
            raise ValueError(f"invalid source: {source!r}")
        return {
            "ts": datetime.now(timezone.utc).isoformat(),
            "role": role,
            "text": " ".join(str(text or "").split()),
            "source": source,
        }

    def _count_locked(self) -> int:
        if self._line_count is None:
            try:
                with self.path.open("r", encoding="utf-8") as fh:
                    self._line_count = sum(1 for _ in fh)
            except FileNotFoundError:
                self._line_count = 0
        return self._line_count

    def _append_lines_locked(self, lines: list[str]) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            count = self._count_locked()
            with self.path.open("a", encoding="utf-8", newline="\n") as fh:
                for line in lines:
                    fh.write(line + "\n")
            self._line_count = count + len(lines)
            if self._line_count > self.max_lines:
                self._rotate_locked()
            return True
        except Exception as exc:  # noqa: BLE001 - history must never crash chat
            log.warning("CHAT_HISTORY_WRITE_FAILED path=%s error=%s", self.path, exc)
            return False

    def _rotate_locked(self) -> None:
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                existing = fh.read().splitlines()
            if len(existing) <= self.max_lines:
                self._line_count = len(existing)
                return
            kept = existing[-self.keep_lines :]
            tmp = self.path.with_name(self.path.name + ".tmp")
            with tmp.open("w", encoding="utf-8", newline="\n") as fh:
                for line in kept:
                    fh.write(line + "\n")
            os.replace(tmp, self.path)
            self._line_count = len(kept)
        except Exception as exc:  # noqa: BLE001
            log.warning("CHAT_HISTORY_ROTATE_FAILED path=%s error=%s", self.path, exc)

    def append(self, role: str, text: str, source: str) -> bool:
        """Append a single entry. Returns False on validation/write failure."""
        try:
            entry = self._entry(role, text, source)
            line = json.dumps(entry, ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001
            log.warning("CHAT_HISTORY_INVALID_ENTRY error=%s", exc)
            return False
        with self._lock:
            return self._append_lines_locked([line])

    def append_exchange(
        self,
        user_text: str,
        ellie_text: str,
        source: str,
        *,
        dedupe_key: object | None = None,
    ) -> bool:
        """Append one user+Ellie exchange, suppressing rapid retry duplicates."""
        try:
            user_entry = self._entry("you", user_text, source)
            ellie_entry = self._entry("ellie", ellie_text, source)
            lines = [
                json.dumps(user_entry, ensure_ascii=False),
                json.dumps(ellie_entry, ensure_ascii=False),
            ]
        except Exception as exc:  # noqa: BLE001
            log.warning("CHAT_HISTORY_INVALID_ENTRY error=%s", exc)
            return False
        key = dedupe_key if dedupe_key is not None else (source, user_entry["text"], ellie_entry["text"])
        now = time.monotonic()
        with self._lock:
            if (
                self._last_key == key
                and self.dedupe_seconds > 0
                and now - self._last_time < self.dedupe_seconds
            ):
                return False
            ok = self._append_lines_locked(lines)
            if ok:
                self._last_key = key
                self._last_time = now
            return ok
