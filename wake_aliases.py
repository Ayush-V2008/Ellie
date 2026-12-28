"""Strict, utterance-leading wake alias parsing."""

from __future__ import annotations

import re

_INTRODUCERS = frozenset({"okay", "ok", "hey", "hi"})
_INTRODUCED_ALIASES = frozenset(
    {"ellie", "ellei", "elly", "elli", "ely", "elie", "ali", "ally", "allie"}
)
_NAME_ONLY_ALIASES = frozenset({"ellie", "ellei", "elly", "elli", "ely", "elie"})


def parse_wake_alias(text: str) -> tuple[str | None, str]:
    """Return a matched leading alias phrase and its remaining command, if any."""
    cleaned = (text or "").lower().replace("’", "'").replace("'", "")
    cleaned = re.sub(r"[^a-z0-9\s]+", " ", cleaned)
    tokens = cleaned.split()
    if len(tokens) >= 2 and tokens[0] in _INTRODUCERS and tokens[1] in _INTRODUCED_ALIASES:
        return " ".join(tokens[:2]), " ".join(tokens[2:])
    if tokens and tokens[0] in _NAME_ONLY_ALIASES:
        return tokens[0], " ".join(tokens[1:])
    return None, " ".join(tokens)
