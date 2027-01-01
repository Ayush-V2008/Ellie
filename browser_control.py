"""Bounded browser search and URL opening for Ellie (Stage 2).

Only ``http`` and ``https`` URLs are ever handed to the browser.  Search
queries are URL-encoded and support the default engine plus Brave and Google.
Every public function returns ``(message, ok)`` and is easy to mock in tests.
"""

from __future__ import annotations

import logging
import re
import webbrowser
from urllib.parse import quote_plus, urlparse

log = logging.getLogger(__name__)

MAX_QUERY_LENGTH = 300
MAX_URL_LENGTH = 2048

SEARCH_ENGINES = {
    "default": ("Google", "https://www.google.com/search?q="),
    "google": ("Google", "https://www.google.com/search?q="),
    "brave": ("Brave", "https://search.brave.com/search?q="),
}
ALLOWED_SCHEMES = frozenset({"http", "https"})
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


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


def build_search_url(query: str, engine: str = "default") -> tuple[str | None, str]:
    cleaned = " ".join(str(query or "").split())
    if not cleaned:
        return None, "What should I search for?"
    if len(cleaned) > MAX_QUERY_LENGTH:
        return None, f"Search query is too long (maximum {MAX_QUERY_LENGTH} characters)."
    name = str(engine or "default").strip().lower()
    spec = SEARCH_ENGINES.get(name)
    if spec is None:
        return None, f"Unsupported search engine '{engine}'. Use default, brave or google."
    _label, prefix = spec
    return prefix + quote_plus(cleaned), ""


def search_site(query: str, engine: str = "default") -> tuple[str, bool]:
    """Open a search results page in the browser for ``query``."""
    url, error = build_search_url(query, engine)
    if url is None:
        return error, False
    name = str(engine or "default").strip().lower()
    label = SEARCH_ENGINES[name][0]
    try:
        opened = webbrowser.open(url, new=2)
    except Exception as exc:  # noqa: BLE001
        return f"I couldn't open a browser to search {label}: {exc}", False
    if not opened:
        return f"I couldn't open a browser to search {label}.", False
    log.info("BROWSER_SEARCH engine=%s query_chars=%d", name, len(query))
    return f"Searching {label} for {query.strip()}.", True


def open_url(url: str) -> tuple[str, bool]:
    """Open an explicit http/https URL in the default browser."""
    raw = str(url or "").strip()
    allowed, reason = validate_url(raw)
    if not allowed:
        log.warning("BROWSER_URL_BLOCKED url=%r reason=%s", raw, reason)
        return reason, False
    try:
        opened = webbrowser.open(raw, new=2)
    except Exception as exc:  # noqa: BLE001
        return f"I couldn't open that URL: {exc}", False
    if not opened:
        return "I couldn't open a browser for that URL.", False
    log.info("BROWSER_OPEN host=%s", urlparse(raw).netloc)
    return f"Opened {raw} in your browser.", True
