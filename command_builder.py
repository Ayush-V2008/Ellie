"""Build safe Linux recon command templates from natural-language requests.

Stage 1 of the Ellie command builder.  This module only *builds* commands; it
never executes anything.  Every result is a plain dict with the keys::

    {"command", "tier", "explanation", "target", "allowed", "reason"}

Tiers follow the existing PC-control convention: ``safe`` commands may run
automatically through the Kali bridge, ``confirm`` commands always need an
explicit yes / "confirm run", and ``dangerous`` requests are refused outright.

Target policy
-------------
* ``localhost``, loopback, and RFC1918 / link-local (private) IPs are allowed
  for scanning commands (ping, traceroute, nmap).
* Single-label hostnames, ``.local`` / ``.lan`` / ``.lab`` / ``.internal``
  names, and anything listed in ``lab_targets`` / ``ELLIE_LAB_TARGETS`` are
  treated as user-specified lab targets.
* Public IPs and public domains are rejected for scanning commands unless
  ``lab_allow_public=True`` is passed explicitly.
* Passive lookups (whois, dig, curl -I) accept valid public domains / URLs
  because that is their purpose; shell metacharacters are always rejected.
"""

from __future__ import annotations

import ipaddress
import os
import re

SAFE = "safe"
CONFIRM = "confirm"
DANGEROUS = "dangerous"

PING_COUNT = 4
TRACEROUTE_MAX_HOPS = 15
TRACEROUTE_WAIT_SECONDS = 2
DEFAULT_NMAP_TARGET = "127.0.0.1"
LAB_TARGETS_ENV = "ELLIE_LAB_TARGETS"

# Non-routable lab-style hostname suffixes.
_LAB_SUFFIXES = (".local", ".lan", ".lab", ".internal", ".home.arpa")

_HOST_LABEL = r"[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?"
_HOST_RE = re.compile(rf"^(?=.{{1,253}}$)(?:{_HOST_LABEL}\.)*{_HOST_LABEL}$")

_IPV4_IN_TEXT_RE = re.compile(
    r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?:/\d{1,2})?(?![\w.])"
)
_DOMAIN_IN_TEXT_RE = re.compile(
    r"(?<![\w.-])(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}(?![\w.-])"
)
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
_CURL_IN_TEXT_RE = re.compile(
    r"\bcurl\s+(?:-I\s+)?(?:https?://)?([a-z0-9][a-z0-9.\-]*(?::\d{1,5})?(?:/[^\s'\"]*)?)",
    re.IGNORECASE,
)
_SINGLE_AFTER_RE = re.compile(
    r"\b(?:ping|traceroute|trace\s+route|whois|dig|nmap|"
    r"scan(?:\s+the)?(?:\s+host)?)\s+"
    r"(?:for\s+)?(?:(?:the|my|a|an|host|ip|address|domain|url|website)\s+)*"
    r"([a-z0-9][a-z0-9_-]*)",
    re.IGNORECASE,
)

# Shell control operators are never part of a generated template.  Any intent
# containing them is refused so compound/piped requests cannot sneak through.
_SHELL_META_RE = re.compile(r"(;|\|\||&&|\||`|\$\()")
# Characters that would break out of a generated command / URL.
_BAD_URL_CHARS_RE = re.compile(r"[\s;|&`$<>()'\"\\]")

_WAKE_PREFIX_RE = re.compile(
    r"^\s*(?:(?:hey|ok|okay|yo)\s+)?(?:ellie|elly|elli|eli)\b[\s,:\-]*",
    re.IGNORECASE,
)

# (regex, human label) pairs.  Matching any of these refuses the request even
# before intent parsing.
_DANGEROUS_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\brm\s+(?:-[a-z]*r[a-z]*f[a-z]*|-[a-z]*f[a-z]*r[a-z]*|"
            r"-[a-z]*r\b|-[a-z]*f\b|--recursive|--force)",
            re.IGNORECASE,
        ),
        "recursive/forced delete (rm -rf)",
    ),
    (re.compile(r"\bdd\b", re.IGNORECASE), "raw disk copy (dd)"),
    (re.compile(r"\bmkfs(?:\.[a-z0-9]+)?\b", re.IGNORECASE), "filesystem format (mkfs)"),
    (
        re.compile(
            r"\b(?:shutdown|reboot|poweroff|halt)\b|\binit\s+[06]\b",
            re.IGNORECASE,
        ),
        "system power control",
    ),
    (
        re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:"),
        "fork bomb",
    ),
    (
        re.compile(r">\s*/dev/(?:sd|hd|nvme|mmcblk|xvd)", re.IGNORECASE),
        "raw disk overwrite",
    ),
    (
        re.compile(r"\b(?:format|fdisk|parted|wipefs)\b", re.IGNORECASE),
        "disk formatting",
    ),
    (
        re.compile(r"\bchmod\s+(?:-R\s+)?777\s+/(?:\s|$)", re.IGNORECASE),
        "world-writable root permissions",
    ),
    (re.compile(r"\bdel\s+/[fsq]\b", re.IGNORECASE), "forced Windows delete"),
    (re.compile(r"\b(?:shred|wipe)\b", re.IGNORECASE), "data shredding"),
    (
        re.compile(r"\b(?:passwd|userdel|groupdel)\b", re.IGNORECASE),
        "account modification",
    ),
    (
        re.compile(r"\b(?:iptables\s+-F|ufw\s+disable)\b", re.IGNORECASE),
        "firewall disable",
    ),
    (
        re.compile(r"\b(?:curl|wget)\b[^|]*\|\s*(?:sudo\s+)?(?:ba)?sh\b", re.IGNORECASE),
        "download piped into a shell",
    ),
    (re.compile(r"\bsudo\b", re.IGNORECASE), "privilege escalation (sudo)"),
)

# Words that should never be captured as the single-label target after a verb.
_SINGLE_STOPWORDS = frozenset(
    {
        "my",
        "the",
        "a",
        "an",
        "this",
        "that",
        "it",
        "me",
        "you",
        "us",
        "him",
        "her",
        "them",
        "local",
        "network",
        "networks",
        "host",
        "hosts",
        "domain",
        "site",
        "website",
        "server",
        "address",
        "ip",
        "port",
        "ports",
        "version",
        "for",
        "of",
        "to",
        "on",
        "and",
        "with",
        "please",
        "now",
        "command",
        "linux",
        "bash",
        "shell",
        "machine",
        "computer",
        "system",
        "info",
        "information",
        "routes",
        "route",
        "default",
        "gateway",
        "up",
        "down",
        "out",
        "around",
        "into",
        "about",
    }
)


def _result(
    command: str,
    tier: str,
    explanation: str,
    target: str,
    allowed: bool,
    reason: str,
) -> dict:
    return {
        "command": command,
        "tier": tier,
        "explanation": explanation,
        "target": target,
        "allowed": bool(allowed),
        "reason": reason,
    }


def dangerous_reason(text: str) -> str | None:
    """Return a short reason if *text* matches the dangerous blocklist."""
    raw = str(text or "")
    for pattern, label in _DANGEROUS_PATTERNS:
        if pattern.search(raw):
            return label
    return None


def is_dangerous_command(command: str) -> bool:
    return dangerous_reason(command) is not None


def _normalize(text: str) -> str:
    norm = str(text or "").strip()
    norm = norm.replace("\u2019", "'").replace("\u2018", "'")
    norm = _WAKE_PREFIX_RE.sub("", norm)
    return " ".join(norm.lower().split())


def _lab_targets(lab_targets) -> set[str]:
    values: set[str] = set()
    env = os.environ.get(LAB_TARGETS_ENV, "")
    for item in env.split(","):
        item = item.strip().lower().rstrip(".")
        if item:
            values.add(item)
    if lab_targets:
        for item in lab_targets:
            item = str(item).strip().lower().rstrip(".")
            if item:
                values.add(item)
    return values


def _looks_numeric_host(target: str) -> bool:
    return bool(re.fullmatch(r"[0-9.]+(?:/\d{1,3})?", target))


def _syntax_valid_host(target: str) -> bool:
    t = target.strip().rstrip(".")
    if not t:
        return False
    if _looks_numeric_host(t):
        if "/" in t:
            try:
                ipaddress.IPv4Network(t, strict=False)
            except ValueError:
                return False
            return True
        try:
            ipaddress.IPv4Address(t)
        except ValueError:
            return False
        return True
    if ":" in t:
        # IPv6 is not supported by the Stage 1 templates.
        return False
    return bool(_HOST_RE.match(t))


def _valid_url(url: str) -> bool:
    if not re.match(r"^https?://[^\s]+$", url, re.IGNORECASE):
        return False
    if _BAD_URL_CHARS_RE.search(url):
        return False
    rest = url.split("://", 1)[1]
    host = re.split(r"[/?#]", rest, maxsplit=1)[0]
    if "@" in host:
        host = host.rsplit("@", 1)[1]
    if not host:
        return False
    if host.startswith("["):
        return False  # no IPv6 literals in Stage 1
    host = host.split(":", 1)[0]
    if not host:
        return False
    if _looks_numeric_host(host):
        try:
            ipaddress.IPv4Address(host)
        except ValueError:
            return False
        return True
    return bool(_HOST_RE.match(host))


def classify_target(target: str, *, lab_targets=None) -> str:
    """Classify a target as localhost / private / lab / public / invalid."""
    t = str(target or "").strip().lower().rstrip(".")
    if not t:
        return "invalid"
    if t in _lab_targets(lab_targets):
        return "lab"
    if t == "localhost":
        return "localhost"
    if "/" in t:
        try:
            net = ipaddress.IPv4Network(t, strict=False)
        except ValueError:
            return "invalid"
        if net.network_address.is_loopback:
            return "localhost"
        if net.network_address.is_private or net.network_address.is_link_local:
            return "private"
        return "public_ip"
    try:
        ip = ipaddress.ip_address(t)
    except ValueError:
        ip = None
    if ip is not None:
        if ip.version != 4:
            return "invalid"
        if ip.is_loopback:
            return "localhost"
        if ip.is_private or ip.is_link_local:
            return "private"
        return "public_ip"
    if not _HOST_RE.match(t):
        return "invalid"
    if "." not in t:
        # Single-label hostnames are local machine/LAN names.
        return "lab"
    if any(t.endswith(suffix) for suffix in _LAB_SUFFIXES):
        return "lab"
    return "public_domain"


def validate_target(
    target: str, *, allow_public: bool = False, lab_targets=None
) -> tuple[bool, str]:
    """Validate a scan target (localhost, private RFC1918, or lab only)."""
    t = str(target or "").strip()
    if not t:
        return False, "missing target; give a hostname or IP"
    if not _syntax_valid_host(t):
        return False, f"invalid target {t!r}"
    cls = classify_target(t, lab_targets=lab_targets)
    if cls == "invalid":
        return False, f"invalid target {t!r}"
    if cls in {"public_ip", "public_domain"} and not allow_public:
        return (
            False,
            f"target {t} is public; only localhost, private RFC1918, or lab targets "
            "are allowed unless lab_allow_public is enabled",
        )
    return True, ""


def _extract_target(norm: str, key: str) -> str:
    if key == "curl":
        url_match = _URL_IN_TEXT_RE.search(norm)
        if url_match:
            return url_match.group(0).rstrip(".,")
        curl_match = _CURL_IN_TEXT_RE.search(norm)
        if curl_match:
            candidate = curl_match.group(1).rstrip(".,")
            if _valid_url(candidate):
                return candidate
            return candidate
        # fallthrough: "check the headers of example.com"
    ip_match = _IPV4_IN_TEXT_RE.search(norm)
    if ip_match:
        return ip_match.group(0)
    if re.search(r"\blocalhost\b", norm):
        return "localhost"
    domain_match = _DOMAIN_IN_TEXT_RE.search(norm)
    if domain_match:
        return domain_match.group(0)
    single_match = _SINGLE_AFTER_RE.search(norm)
    if single_match:
        candidate = single_match.group(1).lower()
        if candidate not in _SINGLE_STOPWORDS:
            return candidate
    return ""


def _select_template(norm: str) -> tuple[str, str] | None:
    """Map natural language to (template key, tier), or None if unknown."""
    # nmap version check vs. service scan.
    if re.search(r"\bnmap\s+(?:--)?version\b", norm) or (
        "nmap" in norm and "version" in norm and "scan" not in norm
    ):
        return "nmap_version", SAFE
    if re.search(
        r"\bversion\s+of\s+nmap\b|\bnmap\s+-v\b|\bcheck\s+nmap\b",
        norm,
    ):
        return "nmap_version", SAFE

    if re.search(
        r"\bnmap\b|"
        r"\b(?:port|service)\s*scan\b|"
        r"\bscan\s+(?:my\s+|the\s+)?(?:local\s+)?(?:network|subnet|lan)\b|"
        r"\b(?:local\s+)?(?:network|lan)\s+scan\b|"
        r"\bscan\s+(?:(?:the\s+)?host\s+|ip\s+|ports?\s+on\s+)?"
        r"(?:\d{1,3}\.){3}\d{1,3}(?:/\d{1,2})?\b|"
        r"\bscan\s+(?:the\s+)?(?:host\s+|ip\s+|domain\s+|ports?\s+on\s+)?"
        r"(?:[a-z0-9-]+\.)+[a-z]{2,63}\b|"
        r"\bscan\s+localhost\b",
        norm,
    ):
        return "nmap_scan", CONFIRM

    if re.search(r"\btraceroute\b|\btrace\s+route\b", norm):
        if (
            _extract_target(norm, "traceroute")
            or _mentions_command_request(norm)
            or norm in {"traceroute", "trace route"}
        ):
            return "traceroute", SAFE
    if re.search(r"\bping\b", norm):
        if (
            _extract_target(norm, "ping")
            or _mentions_command_request(norm)
            or norm == "ping"
        ):
            return "ping", SAFE
    if re.search(r"\bwhois\b", norm):
        if (
            _extract_target(norm, "whois")
            or _mentions_command_request(norm)
            or norm == "whois"
        ):
            return "whois", SAFE
    if re.search(r"\bdig\b|\bdns\s+lookup\b", norm):
        if (
            _extract_target(norm, "dig")
            or _mentions_command_request(norm)
            or norm in {"dig", "dns lookup"}
        ):
            return "dig", SAFE
    if re.search(
        r"\bcurl\b|\bhttp\s+headers?\b|\bcheck\s+(?:the\s+)?headers?\b|"
        r"\bheaders?\s+(?:of|for)\b",
        norm,
    ):
        if (
            _extract_target(norm, "curl")
            or _mentions_command_request(norm)
            or norm == "curl"
        ):
            return "curl", SAFE

    if re.search(
        r"\bip\s+route\b|\brouting\s+table\b|\bdefault\s+gateway\b|"
        r"\bshow\s+routes?\b",
        norm,
    ):
        return "ip_route", SAFE
    if re.search(
        r"\bip\s+(?:addr|address|a)\b|"
        r"\bnetwork\s+interfaces?\b|\binterface\s+(?:info|addresses)\b|"
        r"\bmy\s+ip(?:\s+address(?:es)?)?\b|"
        r"\b(?:show|check|get|find|list|what(?:'s| is))\s+(?:my|the)\s+"
        r"(?:local\s+)?ip(?:\s+address(?:es)?)?\b",
        norm,
    ):
        return "ip_addr", SAFE
    if re.search(
        r"\bhostname\b|\b(?:computer|machine|host)\s+name\b",
        norm,
    ):
        return "hostname", SAFE
    if re.search(
        r"\buname\b|\bkernel\s+version\b|\bsystem\s+info(?:rmation)?\b|"
        r"\bos\s+version\b|\boperating\s+system\s+version\b",
        norm,
    ):
        return "uname", SAFE

    return None


def _mentions_command_request(norm: str) -> bool:
    return bool(
        re.search(
            r"\b(?:write|give|show|find|make|build|suggest|need|want)\b[^.]*\bcommand\b|"
            r"\b(?:linux|bash|shell)\s+command\b|"
            r"\bcommand\s+(?:to|for)\b",
            norm,
        )
    )


def is_command_request(text: str) -> bool:
    """True when *text* asks for a Linux/recon command in Ellie's scope."""
    raw = str(text or "")
    if not raw.strip():
        return False
    if dangerous_reason(raw):
        return True
    norm = _normalize(raw)
    if _mentions_command_request(norm):
        return True
    if _select_template(norm) is not None:
        return True
    # Recognized network-recon verbs with a plausible target.
    if re.search(r"\b(?:ping|traceroute|trace\s+route|whois|dig|curl|nmap)\b", norm):
        if _extract_target(norm, "curl" if "curl" in norm else "generic"):
            return True
    return False


def build_command(
    intent: str,
    target: str | None = None,
    *,
    lab_allow_public: bool = False,
    lab_targets=None,
) -> dict:
    """Turn *intent* into a validated command template result dict."""
    raw = str(intent or "").strip()
    explicit_target = str(target).strip() if target is not None else ""

    danger = dangerous_reason(raw)
    if danger:
        return _result(
            "",
            DANGEROUS,
            f"Refused: matches the dangerous command blocklist ({danger}).",
            explicit_target,
            False,
            f"blocked dangerous pattern ({danger})",
        )
    if _SHELL_META_RE.search(raw):
        return _result(
            "",
            DANGEROUS,
            "Refused: compound shell operators are not allowed in requests.",
            explicit_target,
            False,
            "shell control operators are not allowed",
        )

    norm = _normalize(raw)
    selected = _select_template(norm)
    if selected is None:
        return _result(
            "",
            SAFE,
            "No safe Stage 1 command template matched this request.",
            explicit_target,
            False,
            "I don't have a safe template for that request yet",
        )
    key, tier = selected

    # Fixed templates without a user target.
    if key == "ip_addr":
        return _result(
            "ip addr",
            SAFE,
            "Lists network interfaces and their IP addresses.",
            "",
            True,
            "",
        )
    if key == "ip_route":
        return _result(
            "ip route",
            SAFE,
            "Shows the routing table and default gateway.",
            "",
            True,
            "",
        )
    if key == "hostname":
        return _result(
            "hostname",
            SAFE,
            "Prints the machine's hostname.",
            "",
            True,
            "",
        )
    if key == "uname":
        return _result(
            "uname -a",
            SAFE,
            "Shows kernel and operating-system details.",
            "",
            True,
            "",
        )
    if key == "nmap_version":
        return _result(
            "nmap --version",
            SAFE,
            "Checks that nmap is installed and prints its version.",
            "",
            True,
            "",
        )

    tgt = explicit_target or _extract_target(norm, key)
    if not tgt and key == "nmap_scan":
        tgt = DEFAULT_NMAP_TARGET

    if key == "curl":
        if not tgt:
            return _result(
                "",
                SAFE,
                "Curl needs a URL or domain.",
                "",
                False,
                "missing target for curl; give a URL such as https://example.com",
            )
        if "://" not in tgt:
            tgt = f"http://{tgt}"
        if not _valid_url(tgt):
            return _result(
                "",
                SAFE,
                "Curl target must be a plain http(s) URL without shell characters.",
                tgt,
                False,
                f"invalid URL target {tgt!r}",
            )
        return _result(
            f"curl -I {tgt}",
            SAFE,
            "Fetches HTTP response headers only (passive HEAD request).",
            tgt,
            True,
            "",
        )

    if not tgt:
        return _result(
            "",
            tier,
            f"The {key.replace('_', ' ')} template needs a target.",
            "",
            False,
            f"missing target for {key}; give a hostname or IP",
        )

    # Syntax validation shared by all host/domain templates.
    if key == "nmap_scan":
        valid_syntax = _syntax_valid_host(tgt)
    else:
        valid_syntax = "/" not in tgt and _syntax_valid_host(tgt)
    if not valid_syntax:
        return _result(
            "",
            tier,
            "Target contains unsupported or unsafe characters.",
            tgt,
            False,
            f"invalid target {tgt!r}",
        )

    if key == "whois":
        command = f"whois {tgt}"
        explanation = "Looks up domain/IP registration details (passive lookup)."
    elif key == "dig":
        command = f"dig {tgt}"
        explanation = "Queries DNS records for the target (passive lookup)."
    elif key == "ping":
        command = f"ping -c {PING_COUNT} {tgt}"
        explanation = f"Sends {PING_COUNT} ICMP echo requests to check reachability."
    elif key == "traceroute":
        command = (
            f"traceroute -m {TRACEROUTE_MAX_HOPS} -w {TRACEROUTE_WAIT_SECONDS} {tgt}"
        )
        explanation = (
            f"Traces the route with at most {TRACEROUTE_MAX_HOPS} hops and a "
            f"{TRACEROUTE_WAIT_SECONDS}s probe timeout."
        )
    elif key == "nmap_scan":
        command = f"nmap -sV {tgt}"
        explanation = (
            "Runs an nmap service-version scan against the target; needs confirmation."
        )
    else:  # pragma: no cover - defensive
        return _result(
            "",
            tier,
            "Unsupported template.",
            tgt,
            False,
            "unsupported command template",
        )

    # Target policy applies to active scanning commands.
    if key in {"ping", "traceroute", "nmap_scan"}:
        allowed, reason = validate_target(
            tgt, allow_public=bool(lab_allow_public), lab_targets=lab_targets
        )
        if not allowed:
            return _result(command, tier, explanation, tgt, False, reason)

    final_danger = dangerous_reason(command)
    if final_danger:
        return _result(
            "",
            DANGEROUS,
            f"Refused: generated command matched the blocklist ({final_danger}).",
            tgt,
            False,
            f"blocked dangerous pattern ({final_danger})",
        )

    return _result(command, tier, explanation, tgt, True, "")
