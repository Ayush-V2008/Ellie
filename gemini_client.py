"""Gemini chat client (google-genai) with a small rolling history.

Only free-form chat reaches this module. Local commands never call Gemini.
History keeps at most config.HISTORY_MAX_MESSAGES messages (user + model).

The API key comes from config (environment or .env) and is never logged,
printed or included in error messages.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import socket
import threading
import urllib.parse
from collections import deque
from typing import Any

import capabilities
import config
import mood_art
from memory_manager import UserMemory
from local_commands import guard_llm_action_reply

log = logging.getLogger(__name__)

_PLACEHOLDER_KEYS = {"your_gemini_api_key_here", "your_api_key", "changeme"}
_MAX_ERROR_CHARS = 600  # full error text kept for the HUD / console
_SPOKEN_ERROR_CHARS = 220  # prefix read aloud by TTS (the HUD shows the whole error)


class GeminiError(RuntimeError):
    """Chat failure with a clear, sanitized message safe for the HUD and console."""

    def __init__(self, message: str, spoken: str | None = None) -> None:
        super().__init__(message)
        # ``spoken`` is a TTS-friendly version; by default it equals the message.
        self.spoken = spoken or message


class GeminiNotConfiguredError(GeminiError):
    pass


class GeminiNetworkError(GeminiError):
    pass


class GeminiRequestError(GeminiError):
    pass


def _has_internet(host: str = "generativelanguage.googleapis.com", port: int = 443, timeout: float = 3.0) -> None:
    """Raise OSError with the real reason if the Gemini endpoint is unreachable."""
    with socket.create_connection((host, port), timeout=timeout):
        return


def _is_network_exception(exc: BaseException) -> bool:
    """Return True if an SDK exception chain looks like a network failure."""
    network_names = (
        "connecterror",
        "connecttimeout",
        "readtimeout",
        "writetimeout",
        "pooltimeout",
        "readerror",
        "writeerror",
        "networkerror",
        "remoteprotocolerror",
        "proxyerror",
        "socketerror",
        "dnserror",
        "gaierror",
    )
    network_text = (
        "connection error",
        "connection refused",
        "connection reset",
        "connection aborted",
        "name or service not known",
        "temporary failure in name resolution",
        "getaddrinfo",
        "network is unreachable",
        "failed to establish a new connection",
        "timed out",
        "timeout",
        "server disconnected",
        "remote end closed connection",
        "ssl",
    )
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        name = type(cur).__name__.lower()
        module = (type(cur).__module__ or "").lower()
        if isinstance(cur, (ConnectionError, TimeoutError, socket.gaierror)):
            return True
        if any(key in name for key in network_names):
            return True
        if module.startswith(("httpx", "httpcore", "urllib3", "ssl", "socket", "aiohttp")):
            if any(key in name for key in ("connect", "timeout", "network", "read", "protocol", "proxy", "ssl", "dns", "transport")):
                return True
        text = str(cur).lower()
        if any(key in text for key in network_text):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def sanitize_secret(text: str, api_key: str) -> str:
    """Remove the API key (raw or URL-encoded) and any ``key=`` query value from text."""
    out = str(text or "")
    if api_key:
        out = out.replace(api_key, "[hidden]")
        encoded = urllib.parse.quote(api_key, safe="")
        if encoded != api_key:
            out = out.replace(encoded, "[hidden]")
    out = re.sub(r"(?i)([?&]key=)[^&\s'\"]+", r"\1[hidden]", out)
    out = re.sub(r"(?i)(x-goog-api-key['\"]?\s*[:=]\s*['\"]?)[^\s'\",}]+", r"\1[hidden]", out)
    return out


def _load_memory_text() -> str:
    """Read editable memory.md so updates apply on the next turn without restarting."""
    try:
        path = config.MEMORY_PATH
        if not path.is_file():
            return ""
        text = path.read_text(encoding="utf-8", errors="replace").strip()
        if not text:
            return ""
        return f"Memory about the user (use naturally, do not recite):\n{text[:2000]}"
    except Exception:
        return ""


def _local_context_line() -> str:
    """Return the current local date, time, day, and timezone for Gemini."""
    now = dt.datetime.now().astimezone()
    hour = now.strftime("%I").lstrip("0") or "12"
    time_str = f"{hour}:{now.strftime('%M %p')}"
    date_str = f"{now.strftime('%A')}, {now.strftime('%B')} {now.day}, {now.year}"
    tz_name = now.tzname() or "local time"
    offset = now.strftime("%z")
    offset_str = f"UTC{offset[:3]}:{offset[3:]}" if len(offset) == 5 else ""
    tz_label = f"{tz_name} ({offset_str})" if offset_str and offset_str not in tz_name else tz_name
    return (
        f"Current local context: {date_str}, {time_str}, timezone {tz_label}. "
        "Use this directly whenever the user asks about the time, date, or day."
    )


def _clean_reply(text: str) -> str:
    """Keep replies speakable: one line, no markdown bullets/emphasis."""
    cleaned = " ".join((text or "").split())
    cleaned = re.sub(r"[*_`#]+", "", cleaned)
    cleaned = re.sub(r"^\s*[-•]\s*", "", cleaned)
    cleaned = cleaned.strip().strip('"').strip()
    return cleaned


class GeminiChat:
    def __init__(self, api_key: str | None = None, model: str | None = None) -> None:
        self._api_key = (config.GEMINI_API_KEY if api_key is None else api_key).strip()
        self._model_name = model or config.GEMINI_MODEL
        self._client: Any = None
        self._client_lock = threading.Lock()
        self._history: deque[dict[str, str]] = deque(maxlen=config.HISTORY_MAX_MESSAGES)
        self.memory = UserMemory(extractor=self.extract_profile)

    @property
    def is_configured(self) -> bool:
        key = self._api_key
        return bool(key) and key.lower() not in _PLACEHOLDER_KEYS

    @property
    def model_name(self) -> str:
        return self._model_name

    def history_length(self) -> int:
        return len(self._history)

    def reset_history(self) -> None:
        self._history.clear()

    def history_messages(self) -> list[dict[str, str]]:
        """Portable copy of rolling history for the local Ollama client."""
        return [dict(turn) for turn in self._history]

    def add_turn(self, user_text: str, reply: str) -> None:
        """Record a non-Gemini reply (e.g. local Ollama) so context stays shared."""
        self._history.append({"role": "user", "text": user_text})
        self._history.append({"role": "model", "text": reply})

    def _history_contents(self, types) -> list[Any]:
        return [
            types.Content(
                role=turn.get("role", "user"),
                parts=[types.Part.from_text(text=turn.get("text", ""))],
            )
            for turn in self._history
        ]

    def _system_instruction(self) -> str:
        system_parts = [
            config.SYSTEM_PROMPT,
            capabilities.prompt_section(),
            _local_context_line(),
            mood_art.current_art_context_line(),
        ]
        memory_text = _load_memory_text()
        if memory_text:
            system_parts.append(memory_text)
        profile_text = self.memory.profile_for_prompt()
        if profile_text:
            system_parts.append(profile_text)
        return "\n\n".join(system_parts)

    def extract_profile(self, recent_turns: list[dict[str, str]], current_profile: str) -> str:
        """Ask the existing Gemini client for a durable profile update without changing chat history."""
        client = self._get_client()
        try:
            from google.genai import types
        except Exception as exc:
            raise GeminiNotConfiguredError("The google-genai package is not installed.") from exc

        extraction_prompt = (
            "Update the user's durable profile using the recent conversation turns and current profile below. "
            "Return ONLY the complete updated profile.md as Markdown, with these exact sections: "
            "Facts, Preferences, Projects, Routines, Mood/Patterns, Inside Jokes, Important Dates. "
            "Save only explicit, durable facts or preferences about the user (including durable projects, routines, "
            "patterns, jokes, or important dates). Never save one-off commands, requests, questions, temporary "
            "activities, assistant instructions, or inferred/guessed information. Deduplicate entries and update "
            "facts or preferences that have changed. Never save passwords, API keys, or secrets. "
            "If nothing durable is new, return the profile unchanged. Do not include code fences or commentary.\n\n"
            f"CURRENT PROFILE:\n{current_profile}\n\n"
            f"RECENT TURNS:\n{json.dumps(recent_turns, ensure_ascii=False)}"
        )
        try:
            response = client.models.generate_content(
                model=self._model_name,
                contents=extraction_prompt,
                config=types.GenerateContentConfig(
                    system_instruction=(
                        "You are a conservative user-memory profile editor. Follow the requested output format "
                        "exactly and only record explicit, durable information."
                    ),
                    max_output_tokens=1400,
                    temperature=0.1,
                ),
            )
        except Exception as exc:
            raise self._error_from_exception(exc) from exc
        result = getattr(response, "text", None)
        if not isinstance(result, str) or not result.strip():
            raise ValueError("Gemini returned an empty user profile.")
        return result.strip()

    def _missing_key_message(self) -> str:
        return (
            "Gemini API key is missing. Add GEMINI_API_KEY to the .env file to enable chat. "
            "Local commands still work."
        )

    def _get_client(self):
        if not self.is_configured:
            raise GeminiNotConfiguredError(self._missing_key_message())
        if self._client is not None:
            return self._client
        with self._client_lock:
            if self._client is not None:
                return self._client
            try:
                from google import genai
                from google.genai import types
            except Exception as exc:
                raise GeminiNotConfiguredError(
                    "The google-genai package is not installed. Run: pip install -r requirements.txt"
                ) from exc
            try:
                options = types.HttpOptions(timeout=config.GEMINI_TIMEOUT_SECONDS * 1000)
                self._client = genai.Client(api_key=self._api_key, http_options=options)
            except Exception as exc:
                raise GeminiNotConfiguredError(
                    f"Could not initialise the Gemini client: {sanitize_secret(str(exc), self._api_key)}"
                ) from exc
            return self._client

    def warm_up(self) -> None:
        """Create the SDK client early so configuration/import errors surface at startup."""
        self._get_client()

    def _error_from_exception(self, exc: Exception) -> GeminiRequestError:
        """Build a GeminiRequestError carrying the exact, sanitized API error."""
        raw = sanitize_secret(str(exc), self._api_key).strip()
        name = type(exc).__name__
        detail = raw if (not raw or name in raw) else f"{name}: {raw}"
        if not detail:
            detail = name
        if len(detail) > _MAX_ERROR_CHARS:
            detail = detail[:_MAX_ERROR_CHARS].rstrip() + "..."
        message = f"Gemini API error: {detail}"
        # The HUD/console show ``message`` verbatim. For the voice, pull the
        # human-readable API "message" out of the JSON-ish error when present so
        # TTS doesn't read braces and field names aloud.
        spoken_detail = detail
        api_msg = re.search(r"['\"]message['\"]\s*:\s*['\"]([^'\"]{1,220})['\"]", detail)
        if api_msg:
            code = re.match(r"\s*(\d{3}\s+[A-Z_]+)", detail)
            spoken_detail = (f"{code.group(1)}. " if code else "") + api_msg.group(1)
        else:
            spoken_detail = detail[:_SPOKEN_ERROR_CHARS].rstrip()
            if len(detail) > _SPOKEN_ERROR_CHARS:
                spoken_detail += "..."
        spoken = f"Gemini API error. {spoken_detail}"
        if _is_network_exception(exc):
            return GeminiNetworkError(message, spoken=spoken)
        return GeminiRequestError(message, spoken=spoken)

    def chat(self, user_text: str) -> str:
        """Send one chat turn with the last 6 messages of history as context."""
        user_text = " ".join((user_text or "").split()).strip()
        if not user_text:
            raise GeminiRequestError("Nothing to send. Say something first.")

        if not self.is_configured:
            raise GeminiNotConfiguredError(self._missing_key_message())

        try:
            _has_internet()
        except OSError as exc:
            detail = sanitize_secret(f"{type(exc).__name__}: {exc}", self._api_key)
            message = f"Gemini API error: no internet connection ({detail})"
            raise GeminiNetworkError(
                message,
                spoken="Gemini API error. Can't reach Gemini, no internet connection.",
            ) from exc

        client = self._get_client()
        try:
            from google.genai import types
        except Exception as exc:  # pragma: no cover
            raise GeminiNotConfiguredError("The google-genai package is not installed.") from exc

        contents = self._history_contents(types)
        user_content = types.Content(role="user", parts=[types.Part.from_text(text=user_text)])

        system_instruction = self._system_instruction()

        log.info("Gemini request (%s), history messages=%d", self._model_name, len(self._history))
        try:
            response = client.models.generate_content(
                model=self._model_name,
                contents=[*contents, user_content],
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    max_output_tokens=config.GEMINI_MAX_OUTPUT_TOKENS,
                    temperature=0.9,
                ),
            )
            raw_text = getattr(response, "text", None)
        except Exception as exc:
            error = self._error_from_exception(exc)
            log.error("Gemini request failed: %s", str(error))
            raise error from exc

        reply = _clean_reply(raw_text or "")
        if not reply:
            message = "Gemini API error: the model returned an empty response."
            log.error(message)
            raise GeminiRequestError(message)
        reply = guard_llm_action_reply(user_text, reply)

        # Store the completed turn; the deque drops the oldest messages beyond 6.
        self._history.append({"role": "user", "text": user_text})
        self._history.append({"role": "model", "text": reply})
        return reply

    def generate_art(
        self,
        prompt: str,
        *,
        system_instruction: str,
        max_output_tokens: int = 400,
        temperature: float = 0.9,
    ) -> str:
        """One raw-art completion that does not touch chat history."""
        if not self.is_configured:
            raise GeminiNotConfiguredError(self._missing_key_message())
        try:
            _has_internet()
        except OSError as exc:
            detail = sanitize_secret(f"{type(exc).__name__}: {exc}", self._api_key)
            raise GeminiNetworkError(
                f"Gemini API error: no internet connection ({detail})",
                spoken="Gemini API error. Can't reach Gemini, no internet connection.",
            ) from exc
        client = self._get_client()
        try:
            from google.genai import types
        except Exception as exc:
            raise GeminiNotConfiguredError("The google-genai package is not installed.") from exc
        log.info("Gemini art request (%s)", self._model_name)
        try:
            response = client.models.generate_content(
                model=self._model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    max_output_tokens=max_output_tokens,
                    temperature=temperature,
                ),
            )
            raw_text = getattr(response, "text", None)
        except Exception as exc:
            error = self._error_from_exception(exc)
            log.error("Gemini art request failed: %s", str(error))
            raise error from exc
        if not isinstance(raw_text, str) or not raw_text.strip():
            message = "Gemini API error: the model returned an empty art response."
            log.error(message)
            raise GeminiRequestError(message)
        return raw_text

    def chat_with_image(
        self,
        user_text: str,
        image_bytes: bytes,
        mime_type: str = "image/jpeg",
        window_title: str = "",
    ) -> str:
        """Send a screenshot + spoken question to Gemini Vision with personality/memory."""
        user_text = " ".join((user_text or "").split()).strip() or "What's on my screen?"
        if not self.is_configured:
            raise GeminiNotConfiguredError(self._missing_key_message())
        if not image_bytes:
            raise GeminiRequestError("Screen capture came back empty. Try again.")

        try:
            _has_internet()
        except OSError as exc:
            detail = sanitize_secret(f"{type(exc).__name__}: {exc}", self._api_key)
            message = f"Gemini API error: no internet connection ({detail})"
            raise GeminiNetworkError(
                message,
                spoken="Can't look at your screen right now. No internet.",
            ) from exc

        client = self._get_client()
        try:
            from google.genai import types
        except Exception as exc:  # pragma: no cover
            raise GeminiNotConfiguredError("The google-genai package is not installed.") from exc

        system_parts = [
            config.SYSTEM_PROMPT,
            capabilities.prompt_section(),
            "You are looking at a screenshot of Ayush's screen right now. Answer his question concisely (1-2 short spoken sentences). If it shows an error or code issue, briefly explain the fix.",
            _local_context_line(),
            mood_art.current_art_context_line(),
        ]
        memory_text = _load_memory_text()
        if memory_text:
            system_parts.append(memory_text)
        system_instruction = "\n\n".join(system_parts)

        contents = self._history_contents(types)
        image_part = types.Part.from_bytes(data=image_bytes, mime_type=mime_type)
        title_context = f"Foreground window title: {window_title}\n" if window_title else ""
        text_part = types.Part.from_text(text=f"{title_context}User question: {user_text}")
        user_content = types.Content(role="user", parts=[image_part, text_part])

        log.info("Gemini vision request (%s), history messages=%d", self._model_name, len(self._history))
        try:
            response = client.models.generate_content(
                model=self._model_name,
                contents=[*contents, user_content],
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    max_output_tokens=config.GEMINI_MAX_OUTPUT_TOKENS,
                    temperature=0.6,
                ),
            )
            raw_text = getattr(response, "text", None)
        except Exception as exc:
            error = self._error_from_exception(exc)
            log.error("Gemini vision request failed: %s", str(error))
            raise error from exc

        reply = _clean_reply(raw_text or "")
        if not reply:
            raise GeminiRequestError("I looked. Got nothing useful back. Ask again.")

        # Store text-only summary in rolling history (never store raw image bytes in history).
        self._history.append({"role": "user", "text": f"[Background context] {user_text}"})
        self._history.append({"role": "model", "text": reply})
        return reply

    def observe_screen(self, image_bytes: bytes, window_title: str) -> str:
        """Return one brief opt-in screen observation, or the exact sentinel SKIP."""
        if not self.is_configured:
            raise GeminiNotConfiguredError(self._missing_key_message())
        if not image_bytes:
            raise GeminiRequestError("Screen capture came back empty. Try again.")

        client = self._get_client()
        try:
            from google.genai import types
        except Exception as exc:  # pragma: no cover
            raise GeminiNotConfiguredError("The google-genai package is not installed.") from exc

        prompt = (
            "Screen awareness is explicitly enabled by the user. Inspect this screenshot and its "
            "foreground window title. Return exactly one short, grounded observation about the "
            "app, activity, or something notable or mildly funny. Do not infer private facts or "
            "invent details. If there is nothing notable to comment on, return exactly SKIP."
        )
        contents = types.Content(
            role="user",
            parts=[
                types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"),
                types.Part.from_text(text=f"{prompt}\nForeground window title: {window_title}"),
            ],
        )
        try:
            response = client.models.generate_content(
                model=self._model_name,
                contents=[contents],
                config=types.GenerateContentConfig(
                    system_instruction=(
                        f"{config.SYSTEM_PROMPT}\n\n"
                        f"{mood_art.current_art_context_line()}\n\n"
                        "Screen inspection is permitted only because the user enabled screen "
                        "awareness. Return only the requested observation or SKIP."
                    ),
                    max_output_tokens=min(config.GEMINI_MAX_OUTPUT_TOKENS, 100),
                    temperature=0.5,
                ),
            )
        except Exception as exc:
            error = self._error_from_exception(exc)
            log.error("Gemini screen-awareness request failed: %s", str(error))
            raise error from exc

        reply = _clean_reply(getattr(response, "text", None) or "")
        if not reply:
            raise GeminiRequestError("Gemini API error: the screen observer returned an empty response.")
        return reply


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    chat = GeminiChat()
    if not chat.is_configured:
        print("GEMINI_API_KEY is not configured; copy .env.example to .env and add your key.")
    else:
        chat.warm_up()
        print(f"Gemini client ready with model {chat.model_name}.")
