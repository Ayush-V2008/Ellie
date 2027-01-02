"""Bounded browser search and URL opening for Ellie (Stage 2).

Only ``http`` and ``https`` URLs are ever handed to the browser.  Search
queries are URL-encoded and support the default engine plus Brave and Google.
Every public function returns ``(message, ok)`` and is easy to mock in tests.
"""

from __future__ import annotations

import logging
import os
import re
import webbrowser
from urllib.parse import quote_plus, urlparse

import config  # noqa: F401  (loads .env defaults such as ELLIE_DEFAULT_SEARCH_ENGINE)

log = logging.getLogger(__name__)

MAX_QUERY_LENGTH = 300
MAX_URL_LENGTH = 2048

# Explicit engines map to their own search URL.  "default" follows the
# browser's own default search when possible; since webbrowser cannot ask the
# browser which engine that is, it falls back to the configured default below.
SEARCH_ENGINES = {
    "google": ("Google", "https://www.google.com/search?q="),
    "brave": ("Brave", "https://search.brave.com/search?q="),
    "duckduckgo": ("DuckDuckGo", "https://duckduckgo.com/?q="),
}
ENGINE_ALIASES = {
    "default": "default",
    "browser": "default",
    "browser default": "default",
    "browser_default": "default",
    "google": "google",
    "google search": "google",
    "brave": "brave",
    "brave search": "brave",
    "duckduckgo": "duckduckgo",
    "duck duck go": "duckduckgo",
    "duck_duck_go": "duckduckgo",
    "ddg": "duckduckgo",
}
DEFAULT_SEARCH_ENGINE = "google"
ALLOWED_SCHEMES = frozenset({"http", "https"})
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


def normalize_engine(engine: str) -> str | None:
    """Return the canonical engine name, or None when unsupported."""
    key = " ".join(str(engine or "default").strip().lower().replace("_", " ").split())
    canonical = ENGINE_ALIASES.get(key)
    if canonical is None:
        return None
    if canonical == "default":
        return "default"
    return canonical if canonical in SEARCH_ENGINES else None


def configured_default_engine() -> str:
    """Engine used when the caller asks for the browser default (fallback)."""
    configured = os.getenv("ELLIE_DEFAULT_SEARCH_ENGINE", DEFAULT_SEARCH_ENGINE)
    resolved = normalize_engine(configured)
    if resolved in SEARCH_ENGINES:
        return resolved
    log.warning(
        "Unknown ELLIE_DEFAULT_SEARCH_ENGINE=%r; falling back to %s",
        configured,
        DEFAULT_SEARCH_ENGINE,
    )
    return DEFAULT_SEARCH_ENGINE


def validate_url(url: str) -> tuple[bool, str]:
    """Return ``(allowed, reason)`` for a URL.  Only http/https pass."""
    raw = str(url or "").strip()
    if not raw:
        return False, "No URL was given."
    if len(raw) > MAX_URL_LENGTH:
        return False, f"URL is too long (maximum {MAX_URL_LENGTH} characters)."
    if _CONTROL_CHARS_RE.search(raw):
        return False, "URL contains control characters."
    try:
        parsed = urlparse(raw)
    except Exception:
        return False, "That URL could not be parsed."
    scheme = (parsed.scheme or "").lower()
    if scheme not in ALLOWED_SCHEMES:
        return False, f"Blocked URL scheme '{scheme or 'none'}'; only http and https are allowed."
    if not parsed.netloc:
        return False, "That URL is missing a host."
    if any(ch.isspace() for ch in raw):
        return False, "URL contains spaces."
    return True, ""


def resolve_engine(engine: str | None = "default") -> tuple[str | None, str]:
    """Resolve an engine name/alias to a concrete engine key and error text."""
    normalized = normalize_engine(engine or "default")
    if normalized is None:
        return (
            None,
            f"Unsupported search engine '{engine}'. "
            "Use default, brave, google or duckduckgo.",
        )
    if normalized == "default":
        return configured_default_engine(), ""
    return normalized, ""


def build_search_url(query: str, engine: str = "default") -> tuple[str | None, str]:
    cleaned = " ".join(str(query or "").split())
    if not cleaned:
        return None, "What should I search for?"
    if len(cleaned) > MAX_QUERY_LENGTH:
        return None, f"Search query is too long (maximum {MAX_QUERY_LENGTH} characters)."
    resolved, error = resolve_engine(engine)
    if resolved is None:
        return None, error
    _label, prefix = SEARCH_ENGINES[resolved]
    return prefix + quote_plus(cleaned), ""


def launch_browser(url: str) -> tuple[bool, str]:
    """Hand an allowed URL to the default browser (separate from URL building)."""
    allowed, reason = validate_url(url)
    if not allowed:
        return False, reason
    try:
        opened = webbrowser.open(url, new=2)
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)
    if not opened:
        return False, "the default browser did not open"
    return True, ""


def search_site(query: str, engine: str = "default") -> tuple[str, bool]:
    """Open a search results page in the browser for ``query``."""
    url, error = build_search_url(query, engine)
    if url is None:
        return error, False
    resolved, _error = resolve_engine(engine)
    label = SEARCH_ENGINES[resolved][0]
    opened, launch_error = launch_browser(url)
    if not opened:
        log.warning("BROWSER_SEARCH_FAILED engine=%s reason=%s", resolved, launch_error)
        return f"I couldn't open a browser to search {label}: {launch_error}", False
    log.info("BROWSER_SEARCH engine=%s query_chars=%d", resolved, len(query))
    return f"Searching {label} for {query.strip()}.", True


def open_url(url: str) -> tuple[str, bool]:
    """Open an explicit http/https URL in the default browser."""
    raw = str(url or "").strip()
    allowed, reason = validate_url(raw)
    if not allowed:
        log.warning("BROWSER_URL_BLOCKED url=%r reason=%s", raw, reason)
        return reason, False
    opened, launch_error = launch_browser(raw)
    if not opened:
        if launch_error == "the default browser did not open":
            return "I couldn't open a browser for that URL.", False
        return f"I couldn't open that URL: {launch_error}", False
    log.info("BROWSER_OPEN host=%s", urlparse(raw).netloc)
    return f"Opened {raw} in your browser.", True
