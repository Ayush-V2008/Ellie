"""Local Ollama chat client for casual conversation (hybrid fallback to Gemini)."""

from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.request

import capabilities
import config
import mood_art
from gemini_client import _clean_reply, _load_memory_text, _local_context_line
from local_commands import guard_llm_action_reply

log = logging.getLogger(__name__)

_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_HINGLISH_MARKERS = {
    "kya", "hai", "hain", "kal", "ka", "ki", "ke", "ko", "mein", "nahi", "nahin",
    "haan", "kar", "karo", "karna", "karte", "karta", "karti", "batao", "bata",
    "acha", "accha", "theek", "thik", "yaar", "bhai", "tum", "aap", "mera", "meri",
    "mujhe", "chahiye", "hoga", "hogi", "raha", "rahi", "wala", "wali", "wale",
    "tumhara", "aapka", "hamara", "apna", "apni", "kaise", "kyun", "kyon", "kab",
    "kahan", "kaun", "kaisa", "kaisi", "matlab", "samajh", "suno", "bolo", "chalo",
    "abhi", "waqt", "samay", "kitna", "kitne", "thoda", "bahut", "bilkul", "sirf",
    "liye", "saath", "bina", "kholo", "band", "chalu", "bajao", "dikhao", "banao",
    "likho", "padho", "ruko", "gaya", "gayi", "gaye", "hoon", "hun", "dekho", "jao",
    "aao", "dena", "upar", "neeche", "andar", "bahar", "phir", "fir", "lekin",
    "kyunki", "agar", "kuch", "sab", "toh", "bhi", "aur", "ek", "baar", "jaata",
    "jaati", "rehna", "rehne", "kare", "karenge", "hua", "hui", "hue",
}


def _is_english_only(text: str) -> bool:
    """False if the reply contains Devanagari or common Hindi/Hinglish words."""
    if _DEVANAGARI_RE.search(text or ""):
        return False
    words = re.findall(r"[a-zA-Z]+", (text or "").lower())
    return not any(word in _HINGLISH_MARKERS for word in words)


class OllamaError(RuntimeError):
    """Local Ollama chat failed; caller should fall back to Gemini."""


class OllamaChat:
    def __init__(
        self,
        url: str | None = None,
        model: str | None = None,
        timeout: float | None = None,
    ) -> None:
        self.url = (url or config.OLLAMA_URL).rstrip("/")
        self.model = model or config.OLLAMA_MODEL
        self.timeout = float(config.LOCAL_TIMEOUT_SECONDS if timeout is None else timeout)

    def _system_prompt(self) -> str:
        parts = [
            config.SYSTEM_PROMPT,
            capabilities.prompt_section(),
            _local_context_line(),
            mood_art.current_art_context_line(),
        ]
        memory = _load_memory_text()
        if memory:
            parts.append(memory)
        return "\n\n".join(parts)

    def chat(self, user_text: str, history: list[dict[str, str]] | None = None) -> str:
        user_text = " ".join((user_text or "").split()).strip()
        if not user_text:
            raise OllamaError("empty user text")
        messages: list[dict[str, str]] = [{"role": "system", "content": self._system_prompt()}]
        recent = list(history or [])[-int(config.HISTORY_MAX_MESSAGES):]
        for turn in recent:
            role = "assistant" if turn.get("role") in ("model", "assistant") else "user"
            text = " ".join(str(turn.get("text") or "").split()).strip()
            if text:
                messages.append({"role": role, "content": text})
        messages.append({"role": "user", "content": user_text})
        reply = self._send(messages)
        if _is_english_only(reply):
            return guard_llm_action_reply(user_text, reply)

        log.warning("Qwen reply was not English-only; retrying in English.")
        retry_messages = [
            {
                "role": "system",
                "content": (
                    "You are Ellie. Always reply in English only. "
                    "Never use Hindi or Hinglish words. Keep it short, sharp, and natural."
                ),
            },
            {
                "role": "user",
                "content": (
                    "Rewrite this message in English only, with no Hindi or Hinglish words:\n"
                    f"{reply}"
                ),
            },
        ]
        try:
            retried = self._send(retry_messages, temperature=0.2, num_predict=80)
        except OllamaError as exc:
            log.warning("English-only Qwen retry failed: %s", exc)
            retried = ""
        if retried and _is_english_only(retried):
            return guard_llm_action_reply(user_text, retried)

        log.warning("Qwen could not produce an English-only reply.")
        return "That came out in Hindi. Ask me again."

    def generate_art(
        self,
        prompt: str,
        *,
        system: str,
        timeout: float | None = None,
        max_output_tokens: int = 300,
    ) -> str:
        """One raw-art completion from Qwen that keeps the exact ASCII spacing."""
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ]
        return self._send(
            messages,
            temperature=0.9,
            num_predict=max_output_tokens,
            clean=False,
            timeout=timeout,
        )

    def _send(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.9,
        num_predict: int = 120,
        clean: bool = True,
        timeout: float | None = None,
    ) -> str:
        payload = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            # Free Qwen's VRAM as soon as the reply is ready so XTTS can reload
            # on the 4 GB GPU.
            "keep_alive": 0,
            "options": {"temperature": temperature, "num_predict": num_predict},
        }
        request = urllib.request.Request(
            f"{self.url}/api/chat",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(
                request, timeout=self.timeout if timeout is None else timeout
            ) as response:
                raw = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:200]
            except Exception:
                pass
            raise OllamaError(f"HTTP {exc.code}: {detail or exc.reason}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise OllamaError(f"request failed: {exc}") from exc
        except Exception as exc:
            raise OllamaError(str(exc)) from exc

        try:
            data = json.loads(raw)
        except Exception as exc:
            raise OllamaError(f"invalid JSON response: {exc}") from exc
        if not isinstance(data, dict):
            raise OllamaError("unexpected response shape")
        message = data.get("message")
        content = message.get("content") if isinstance(message, dict) else data.get("response")
        if clean:
            reply = _clean_reply(str(content or ""))
        else:
            reply = str(content or "").strip("\n")
        if not reply.strip():
            raise OllamaError("empty reply")
        return reply
