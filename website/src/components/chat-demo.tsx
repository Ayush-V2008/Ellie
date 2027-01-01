"use client";

import { FormEvent, KeyboardEvent, useEffect, useRef, useState } from "react";
import {
  ArrowUp,
  Download,
  KeyRound,
  LockKeyhole,
  RotateCcw,
  Sparkles,
  X,
} from "lucide-react";

type ChatMessage = {
  role: "ellie" | "you";
  text: string;
};

const BYOK_STORAGE_KEY = "ellie_byok_gemini_key";
const DOWNLOAD_URL =
  "https://github.com/Ayush-V2008/Ellie/releases/download/v0.1.0/Ellie.zip";

const welcomeMessage: ChatMessage = {
  role: "ellie",
  text: "Hey, I’m Ellie. Ask me something—keep it interesting, yeah?",
};

export function ChatDemo() {
  const [messages, setMessages] = useState<ChatMessage[]>([welcomeMessage]);
  const [draft, setDraft] = useState("");
  const [sending, setSending] = useState(false);
  const [error, setError] = useState("");
  const [limitReached, setLimitReached] = useState(false);
  const [limitMessage, setLimitMessage] = useState("");

  const [byokOpen, setByokOpen] = useState(false);
  const [byokKey, setByokKey] = useState("");
  const [byokInput, setByokInput] = useState("");
  const [byokConfirmed, setByokConfirmed] = useState(false);
  const [byokNotice, setByokNotice] = useState("");

  const endRef = useRef<HTMLDivElement>(null);
  const byokInputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    try {
      const saved = window.sessionStorage.getItem(BYOK_STORAGE_KEY) ?? "";
      if (saved) {
        setByokKey(saved);
        setByokConfirmed(true);
      }
    } catch {
      // sessionStorage may be unavailable in restricted contexts
    }
  }, []);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [messages, sending, limitReached]);

  function openByokPanel() {
    setByokOpen(true);
    setByokNotice("");
    setTimeout(() => byokInputRef.current?.focus(), 0);
  }

  function saveByokKey() {
    const trimmed = byokInput.trim();
    if (!byokConfirmed) {
      setByokNotice("Please confirm the session-only notice first.");
      return;
    }
    if (trimmed.length < 16 || trimmed.length > 256 || /\s/.test(trimmed)) {
      setByokNotice("Enter a valid Gemini API key.");
      return;
    }
    try {
      window.sessionStorage.setItem(BYOK_STORAGE_KEY, trimmed);
    } catch {
      // Fallback to in-memory state only
    }
    setByokKey(trimmed);
    setByokInput("");
    setByokNotice("Using your key for this browser session.");
    setLimitReached(false);
    setLimitMessage("");
    setError("");
    setByokOpen(false);
  }

  function clearByokKey() {
    try {
      window.sessionStorage.removeItem(BYOK_STORAGE_KEY);
    } catch {
      // ignore
    }
    setByokKey("");
    setByokInput("");
    setByokNotice("Removed your key from this session.");
  }

  const inputLocked = limitReached && !byokKey;

  async function sendMessage(event?: FormEvent<HTMLFormElement>) {
    event?.preventDefault();
    const message = draft.trim();
    if (!message || sending || inputLocked) return;

    setDraft("");
    setError("");
    setMessages((current) => [...current, { role: "you", text: message }]);
    setSending(true);

    try {
      const headers: Record<string, string> = {
        "Content-Type": "application/json",
      };
      if (byokKey) {
        headers["x-gemini-api-key"] = byokKey;
      }

      const response = await fetch("/api/chat", {
        method: "POST",
        headers,
        body: JSON.stringify({ message }),
      });
      const result = (await response.json()) as {
        reply?: string;
        error?: string;
        limitReached?: boolean;
        message?: string;
        ctas?: string[];
      };

      if (response.status === 429 && result.limitReached) {
        const msg =
          result.message ??
          "Demo quota khatam, bro. Download Ellie or use your own API key to keep chatting.";
        setLimitReached(true);
        setLimitMessage(msg);
        setMessages((current) => [...current, { role: "ellie", text: msg }]);
        return;
      }

      if (!response.ok) {
        setError(result.error ?? "That didn’t work. Give it another go.");
        return;
      }

      const reply = result.reply;
      if (typeof reply !== "string" || !reply) {
        setError("Ellie sent an empty reply. Try again.");
        return;
      }
      setMessages((current) => [...current, { role: "ellie", text: reply }]);
    } catch {
      setError("Couldn’t reach Ellie. Check your connection and try again.");
    } finally {
      setSending(false);
    }
  }

  function onComposerKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      void sendMessage();
    }
  }

  return (
    <div className="overflow-hidden rounded-[1.4rem] border border-white/10 bg-[#111116] shadow-[0_32px_100px_rgba(0,0,0,.4)]">
      <div className="flex items-center justify-between border-b border-white/[0.08] px-5 py-4 sm:px-7">
        <div className="flex items-center gap-3">
          <div className="grid size-9 place-items-center rounded-full border border-acid/40 bg-acid/10 text-acid">
            <Sparkles size={16} aria-hidden="true" />
          </div>
          <div>
            <div className="text-sm font-semibold">Ellie</div>
            <div className="mt-0.5 flex items-center gap-1.5 font-mono text-[0.62rem] uppercase tracking-[0.1em] text-white/40">
              <span className="size-1.5 rounded-full bg-acid shadow-[0_0_8px_#d8ff75]" />
              {byokKey ? "BYOK session · text only" : "Demo mode · text only"}
            </div>
          </div>
        </div>
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => (byokOpen ? setByokOpen(false) : openByokPanel())}
            className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-2 text-xs transition ${
              byokKey
                ? "border-acid/40 bg-acid/10 text-acid"
                : "border-white/10 text-white/55 hover:border-white/25 hover:text-white"
            }`}
            aria-expanded={byokOpen}
            aria-label="Use your own Gemini API key"
          >
            <KeyRound size={13} aria-hidden="true" />
            <span className="hidden sm:inline">
              {byokKey ? "Own key active" : "Use your own API key"}
            </span>
          </button>
          <button
            type="button"
            onClick={() => {
              setMessages([welcomeMessage]);
              setError("");
            }}
            className="inline-flex items-center gap-2 rounded-full border border-white/10 px-3 py-2 text-xs text-white/55 transition hover:border-white/25 hover:text-white"
            aria-label="Reset chat"
          >
            <RotateCcw size={13} aria-hidden="true" />
            <span className="hidden sm:inline">Reset</span>
          </button>
        </div>
      </div>

      {byokOpen && (
        <div className="border-b border-white/[0.08] bg-[#0e0e13] px-5 py-4 sm:px-7">
          <div className="flex items-center justify-between gap-2">
            <span className="text-xs font-medium text-white/85">
              Use your own Gemini API key
            </span>
            <button
              type="button"
              onClick={() => setByokOpen(false)}
              className="text-white/40 transition hover:text-white"
              aria-label="Close API key panel"
            >
              <X size={14} aria-hidden="true" />
            </button>
          </div>
          {byokKey ? (
            <div className="mt-3 flex flex-wrap items-center justify-between gap-3">
              <span className="font-mono text-[0.68rem] text-acid">
                Key saved in sessionStorage for this tab only.
              </span>
              <button
                type="button"
                onClick={clearByokKey}
                className="rounded-full border border-white/15 px-3 py-1.5 text-xs text-white/70 transition hover:border-white/35 hover:text-white"
              >
                Remove key
              </button>
            </div>
          ) : (
            <div className="mt-3 space-y-2.5">
              <div className="flex flex-col gap-2 sm:flex-row">
                <input
                  ref={byokInputRef}
                  type="password"
                  value={byokInput}
                  onChange={(event) => setByokInput(event.target.value)}
                  placeholder="AIza..."
                  autoComplete="off"
                  spellCheck={false}
                  aria-label="Gemini API key"
                  className="flex-1 rounded-lg border border-white/[0.12] bg-[#09090c] px-3 py-2 font-mono text-xs text-paper outline-none placeholder:text-white/25 focus:border-acid/40"
                />
                <button
                  type="button"
                  onClick={saveByokKey}
                  className="rounded-lg bg-acid px-4 py-2 text-xs font-semibold text-ink transition hover:bg-[#e6ffac]"
                >
                  Save for session
                </button>
              </div>
              <label className="flex cursor-pointer items-center gap-2 text-[0.7rem] text-white/55">
                <input
                  type="checkbox"
                  checked={byokConfirmed}
                  onChange={(event) => setByokConfirmed(event.target.checked)}
                  className="accent-[#d8ff75]"
                />
                <span>This key is stored only in this browser session.</span>
              </label>
              {byokNotice && (
                <p className="text-[0.7rem] text-[#ffab9d]">{byokNotice}</p>
              )}
            </div>
          )}
        </div>
      )}

      <div
        className="chat-scroll flex h-[330px] flex-col gap-5 overflow-y-auto px-5 py-6 sm:h-[390px] sm:px-7"
        aria-live="polite"
        aria-label="Chat messages"
      >
        {messages.map((message, index) => (
          <div
            key={`${index}-${message.role}`}
            className={`flex ${message.role === "you" ? "justify-end" : "justify-start"}`}
          >
            <div
              className={`max-w-[84%] rounded-2xl px-4 py-3 text-sm leading-6 ${
                message.role === "you"
                  ? "rounded-br-md bg-[#292634] text-white"
                  : "rounded-bl-md border border-white/[0.08] bg-[#19191f] text-[#dedbe3]"
              }`}
            >
              {message.text}
            </div>
          </div>
        ))}
        {sending && (
          <div className="flex justify-start" aria-label="Ellie is thinking">
            <div className="flex gap-1 rounded-2xl rounded-bl-md border border-white/[0.08] bg-[#19191f] px-4 py-4">
              <span className="size-1.5 animate-bounce rounded-full bg-acid/80 [animation-delay:-.25s]" />
              <span className="size-1.5 animate-bounce rounded-full bg-acid/80 [animation-delay:-.12s]" />
              <span className="size-1.5 animate-bounce rounded-full bg-acid/80" />
            </div>
          </div>
        )}
        <div ref={endRef} />
      </div>

      <form onSubmit={sendMessage} className="border-t border-white/[0.08] p-4 sm:px-6 sm:py-5">
        {inputLocked && (
          <div
            role="status"
            className="mb-3 rounded-xl border border-acid/25 bg-acid/[0.06] p-3.5"
          >
            <p className="text-xs leading-5 text-white/85">{limitMessage}</p>
            <div className="mt-3 flex flex-wrap gap-2">
              <a
                href={DOWNLOAD_URL}
                target="_blank"
                rel="noreferrer"
                className="inline-flex items-center gap-1.5 rounded-full bg-acid px-3.5 py-2 text-xs font-semibold text-ink transition hover:bg-[#e6ffac]"
              >
                <Download size={13} aria-hidden="true" />
                Download Ellie for Windows
              </a>
              <button
                type="button"
                onClick={openByokPanel}
                className="inline-flex items-center gap-1.5 rounded-full border border-white/20 px-3.5 py-2 text-xs font-medium text-white/85 transition hover:border-acid/50 hover:text-acid"
              >
                <KeyRound size={13} aria-hidden="true" />
                Continue with my own API key
              </button>
            </div>
          </div>
        )}
        {error && (
          <p role="alert" className="mb-3 text-xs leading-5 text-[#ffab9d]">
            {error}
          </p>
        )}
        <div className="flex items-end gap-3 rounded-xl border border-white/[0.12] bg-[#0c0c10] p-2 pl-4 transition focus-within:border-acid/40">
          <textarea
            value={draft}
            onChange={(event) => setDraft(event.target.value.slice(0, 500))}
            onKeyDown={onComposerKeyDown}
            maxLength={500}
            rows={1}
            disabled={inputLocked}
            placeholder={
              inputLocked
                ? "Daily demo limit reached — download Ellie or add your own key."
                : "Ask Ellie something..."
            }
            aria-label="Your message"
            className="max-h-28 min-h-10 flex-1 resize-none bg-transparent py-2 text-sm leading-6 text-paper outline-none placeholder:text-white/30 disabled:cursor-not-allowed disabled:opacity-50"
          />
          <button
            type="submit"
            disabled={sending || inputLocked || draft.trim().length === 0}
            aria-label="Send message"
            className="grid size-10 shrink-0 place-items-center rounded-lg bg-acid text-ink transition hover:bg-[#e6ffac] disabled:cursor-not-allowed disabled:opacity-40"
          >
            <ArrowUp size={18} strokeWidth={2.5} aria-hidden="true" />
          </button>
        </div>
        <div className="mt-3 flex flex-wrap items-center justify-between gap-2 px-1 text-[0.65rem] text-white/35">
          <span>Enter to send · Shift + Enter for a new line</span>
          <span>{draft.length}/500</span>
        </div>
      </form>

      <div className="flex items-center justify-center gap-2 border-t border-white/[0.06] bg-black/20 px-4 py-3 text-[0.67rem] text-white/40">
        <LockKeyhole size={12} aria-hidden="true" />
        <span>
          {byokKey
            ? "Chat only. No PC access. Using your session API key."
            : "Chat only. No PC access. 10 messages per day."}
        </span>
      </div>
    </div>
  );
}
