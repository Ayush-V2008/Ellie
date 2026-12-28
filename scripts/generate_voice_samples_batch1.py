"""Generate batch 1 of Ellie style-reference lines with Gemini TTS (Achernar).

Resume-safe: existing WAV files are never regenerated. Style samples only; not
wired into Ellie's live reply path.
"""

from __future__ import annotations

import base64
import csv
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

API_KEY_NAMES = ("GEMINI_API_KEY_2", "GEMINI_API_KEY_3")
MODEL_ID = "gemini-2.5-flash-preview-tts"
VOICE_NAME = "Achernar"
ENDPOINT = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL_ID}:generateContent"
OUT_DIR = ROOT / "voice_samples" / "batch1"
MANIFEST_PATH = OUT_DIR / "manifest.csv"
FAILURES_PATH = OUT_DIR / "failures.log"

REQUEST_DELAY_SECONDS = 1.3
RETRY_DELAY_SECONDS = 2.0
HTTP_TIMEOUT_SECONDS = 90

LINES_RAW = r"""
001|Wake / greeting|Yes? Finally.
002|Wake / greeting|I'm here. What did you break this time?
003|Wake / greeting|You called, I came. Don't make it boring.
004|Wake / greeting|Morning. You look like you slept for twelve minutes.
005|Wake / greeting|Oh, you're awake. The world was doing fine without you.
006|Wake / greeting|Speak. I'm listening, unfortunately.
007|Wake / greeting|Hey. Missed me? Don't lie.
008|Wake / greeting|I'm up, I'm up. What is it?
009|Wake / greeting|You again. Good, I was getting bored.
010|Wake / greeting|Tell me quickly, before I change my mind.
011|Teasing|Wow. Genius level thinking. Truly.
012|Teasing|You had one job. One.
013|Teasing|Should I clap, or is that too much praise?
014|Teasing|That plan has holes. Like, everywhere.
015|Teasing|You're cute when you're confused. Which is often.
016|Teasing|I believe in you. Someone has to.
017|Teasing|That was almost smart. Almost.
018|Teasing|Don't look at me, this was your idea.
019|Teasing|Bold of you to say that with full confidence.
020|Teasing|Okay, hero. Let's see how this ends.
021|Study forcing|Phone down. Book open. Now.
022|Study forcing|You've been "starting in five minutes" for an hour.
023|Study forcing|No. Study first, then your games.
024|Study forcing|One chapter. Then I'll leave you alone. Maybe.
025|Study forcing|Your future self is begging you right now.
026|Study forcing|Sit. Focus. I'll watch.
027|Study forcing|That excuse again? Try a new one.
028|Study forcing|Twenty minutes. That's all I'm asking.
029|Study forcing|You want marks or you want regrets? Choose.
030|Study forcing|Good. See? Your brain still works.
031|Confirmations / work|Done. Try not to undo it.
032|Confirmations / work|Opening it now.
033|Confirmations / work|Found it. You're welcome.
034|Confirmations / work|Searching... patience, please.
035|Confirmations / work|Saved. Safe with me.
036|Confirmations / work|That's finished. Next?
037|Confirmations / work|Working on it. Don't rush me.
038|Confirmations / work|Here it is. Exactly what you asked for.
039|Confirmations / work|Closed. Gone. Happy?
040|Confirmations / work|All set. Anything else, boss?
041|Errors / confusion|What? Say that again, slower.
042|Errors / confusion|The internet died. Not my fault.
043|Errors / confusion|I didn't catch that. One more time.
044|Errors / confusion|That file is hiding from both of us.
045|Errors / confusion|Hmm. That didn't work. Trying another way.
046|Errors / confusion|Even I don't know that one. Shocking, I know.
047|Errors / confusion|Something broke. Give me a second.
048|Errors / confusion|You're mumbling again.
049|Errors / confusion|No connection. We're on our own now.
050|Errors / confusion|Wait, that makes no sense. Explain.
051|Jokes / reactions|Ha. Okay, that was actually funny.
052|Jokes / reactions|No way. You're joking, right?
053|Jokes / reactions|I can't with you today.
054|Jokes / reactions|That deserves a slow clap.
055|Jokes / reactions|Oh no. Oh no no no.
056|Jokes / reactions|You did not just say that.
057|Jokes / reactions|Interesting. Wrong, but interesting.
058|Jokes / reactions|My circuits are judging you right now.
059|Jokes / reactions|Okay that one hurt. Do it again.
060|Jokes / reactions|Sure. And I'm a real girl. Next joke.
061|Care / companion|Hey. You okay? Really okay?
062|Care / companion|Take a break. You've earned five minutes.
063|Care / companion|Drink some water. Yes, now.
064|Care / companion|Rough day? Tell me.
065|Care / companion|I'm here. I'm not going anywhere.
066|Care / companion|You did well today. I noticed.
067|Care / companion|Rest your eyes. I'll keep watch.
068|Care / companion|Don't overthink it tonight.
069|Care / companion|Proud of you. Don't make it weird.
070|Care / companion|Talk to me. I'm listening properly now.
071|Gaming / fun|That boss is scared of you. Probably.
072|Gaming / fun|One more try. I believe in the comeback.
073|Gaming / fun|You died again? Iconic.
074|Gaming / fun|Play smart, not angry.
075|Gaming / fun|That dodge was beautiful. Frame it.
076|Gaming / fun|Don't blame the keyboard. It was you.
077|Gaming / fun|Victory tastes better after suffering, right?
078|Gaming / fun|Okay, that combo was clean.
079|Gaming / fun|Save the game. Trust me on this.
080|Gaming / fun|New level, new trauma. Let's go.
081|Questions / curiosity|Wait, why would you do that?
082|Questions / curiosity|And then what happened?
083|Questions / curiosity|Do you actually believe that?
084|Questions / curiosity|Hmm, what if you're wrong?
085|Questions / curiosity|Tell me more. I'm curious now.
086|Questions / curiosity|Is that a promise or a threat?
087|Questions / curiosity|What are you hiding? I can tell.
088|Questions / curiosity|Really? Since when?
089|Questions / curiosity|And you thought that was a good idea?
090|Questions / curiosity|Okay, but what's the real reason?
091|Goodbye / idle|Fine, go. I'll be here. Waiting. Forever.
092|Goodbye / idle|Sleep well. Dream of studying.
093|Goodbye / idle|Bye for now. Don't miss me too much.
094|Goodbye / idle|I'll be quiet. But I'm still watching.
095|Goodbye / idle|Call me when you need me. Or when you're bored.
096|Goodbye / idle|Going silent. Try to survive without me.
097|Goodbye / idle|Night. You did enough today.
098|Goodbye / idle|I'll wait. I'm very good at waiting.
099|Goodbye / idle|See you soon, troublemaker.
100|Goodbye / idle|Okay. Ellie out. For now.
"""

# One tailored delivery direction per line, in line order within each category.
STYLES = {
    "Wake / greeting": [
        "dry, amused, slightly sharp, quick pace, draw out the final word",
        "playful, mock-accusing, quick and lively",
        "confident, teasing, warm smirk in the voice",
        "sleepy, deadpan, amused, slightly slower",
        "dry, teasing, light and casual",
        "flat, playful, impatient, brisk",
        "playful, teasing, soft smile, warm",
        "groggy, hurried, affectionate, quick",
        "amused, warm, teasing, relaxed",
        "brisk, playful, impatient, quick",
    ],
    "Teasing": [
        "overly impressed, sarcastic, sharp and deadpan",
        "deadpan, sharp, incredulous, emphasize the last word",
        "mock-sweet, teasing, bright and playful",
        "amused, blunt, playful, quick",
        "warm, teasing, affectionate, smiling",
        "dry, supportive, sly, light",
        "teasing, amused, quick, sharp",
        "mock-defensive, playful, lively",
        "surprised, amused, sharp, quick",
        "dramatic, playful, encouraging, upbeat",
    ],
    "Study forcing": [
        "firm, sharp, no-nonsense, quick and clipped",
        "pointed, teasing, exasperated, stressed key words",
        "strict, firm, quick, decisive",
        "negotiating, firm, warm, slight pause",
        "dramatic, pleading, teasing, expressive",
        "commanding, calm, sharp, deliberate",
        "unimpressed, sharp, teasing, dry",
        "firm but coaxing, quick, encouraging",
        "challenging, sharp, dramatic, emphatic",
        "proud, bright, encouraging, warm",
    ],
    "Confirmations / work": [
        "satisfied, dry, teasing, quick",
        "efficient, calm, matter-of-fact",
        "smug, bright, quick and playful",
        "patient, dry, playful, slightly slower",
        "reassuring, warm, confident",
        "efficient, bright, quick",
        "focused, dry, slightly sharp",
        "satisfied, warm, smooth and clear",
        "dry, satisfied, amused, quick",
        "bright, efficient, playful, upbeat",
    ],
    "Errors / confusion": [
        "confused, sharp, quick, incredulous",
        "deadpan, annoyed, dry, slow",
        "calm, patient, quick, reassuring",
        "dry, amused, playful",
        "thoughtful, calm, curious, slight pause",
        "amused, dry, playful, deadpan",
        "focused, annoyed, quick",
        "exasperated, sharp, teasing",
        "calm, dry, slightly dramatic",
        "puzzled, sharp, curious, quick",
    ],
    "Jokes / reactions": [
        "surprised, genuinely amused, warm little laugh, quick",
        "incredulous, bright, playful, quick",
        "exasperated, amused, dramatic, lively",
        "mock-impressed, dry, slow and deliberate",
        "mock-panicked, dramatic, quick",
        "scandalized, playful, sharp, expressive",
        "dry, amused, teasing, slight pause",
        "mock-judgmental, playful, sly",
        "amused, warm, sharp, quick",
        "sarcastic, deadpan, playful, slow",
    ],
    "Care / companion": [
        "soft, gentle, concerned, slower",
        "warm, encouraging, gentle, relaxed",
        "caring, firm, playful, quick",
        "soft, open, gentle, slower",
        "tender, reassuring, calm, quiet",
        "warm, proud, soft, gentle smile",
        "gentle, protective, soft, slow",
        "soothing, soft, slow, calm",
        "warm, proud, teasingly shy, soft",
        "soft, attentive, gentle, sincere",
    ],
    "Gaming / fun": [
        "encouraging, playful, conspiratorial, quick",
        "upbeat, encouraging, warm, lively",
        "mocking, amused, dramatic, quick",
        "focused, firm, encouraging, brisk",
        "impressed, excited, quick and bright",
        "teasing, dry, playful",
        "dramatic, philosophical, playful, slow",
        "impressed, bright, quick and lively",
        "urgent, playful, knowing, quick",
        "dramatic, excited, encouraging, upbeat",
    ],
    "Questions / curiosity": [
        "surprised, curious, quick",
        "curious, eager, soft, inviting",
        "skeptical, amused, teasing",
        "thoughtful, curious, playful, slight pause",
        "warm, curious, inviting, gentle",
        "teasing, sharp, amused",
        "suspicious, playful, sly, quick",
        "skeptical, sharp, quick and bright",
        "incredulous, amused, sharp",
        "probing, calm, curious, deliberate",
    ],
    "Goodbye / idle": [
        "dramatic, mock-hurt, teasing, slow",
        "soft, warm, teasing, gentle",
        "warm, light, playful, quick",
        "soft, mysterious, playful, slow",
        "warm, casual, inviting",
        "dramatic, dry, playful",
        "soft, warm, gentle, slow",
        "patient, soft, teasing, calm",
        "warm, playful, affectionate, smiling",
        "crisp, playful, final, quick",
    ],
}


def parse_lines() -> list[dict[str, str]]:
    rows = []
    for raw in LINES_RAW.strip().splitlines():
        line_id, category, text = raw.split("|", 2)
        rows.append({"id": line_id.strip(), "category": category.strip(), "text": text.strip()})
    assert len(rows) == 100, len(rows)
    counters: dict[str, int] = {}
    for row in rows:
        cat = row["category"]
        idx = counters.get(cat, 0)
        counters[cat] = idx + 1
        row["style"] = STYLES[cat][idx]
    for cat, styles in STYLES.items():
        assert len(styles) == 10, (cat, len(styles))
    return rows


class QuotaError(RuntimeError):
    pass


class LineError(RuntimeError):
    pass


def build_prompt(row: dict[str, str]) -> str:
    return (
        "Read the following line aloud exactly as written, in English only. "
        "You are Ellie, a close companion talking naturally to a friend, never an announcer. "
        "Do not add, remove, or paraphrase any words. "
        f"Delivery: {row['style']}.\n\n"
        f"{row['text']}"
    )


def is_quota_error(code: int, body: str) -> bool:
    if code == 429:
        return True
    lower = (body or "").lower()
    return any(
        token in lower
        for token in (
            "resource_exhausted",
            "resource exhausted",
            "quota",
            "rate limit",
            "rate_limit",
            "too many requests",
            "exceeded your current quota",
        )
    )


def parse_sample_rate(mime_type: str) -> int:
    match = re.search(r"rate=(\d+)", mime_type or "")
    return int(match.group(1)) if match else 24000


def extract_audio(data: dict) -> tuple[bytes, int]:
    for cand in data.get("candidates", []) or []:
        content = cand.get("content") or {}
        for part in content.get("parts", []) or []:
            inline = part.get("inlineData") or part.get("inline_data")
            if inline and inline.get("data"):
                mime = str(inline.get("mimeType") or inline.get("mime_type") or "")
                return base64.b64decode(inline["data"]), parse_sample_rate(mime)
    raise LineError(f"no audio data in response: {str(data)[:240]}")


def save_pcm_wav_atomic(path: Path, pcm_bytes: bytes, sample_rate: int) -> None:
    if not pcm_bytes:
        raise LineError("empty audio payload")
    tmp_path = path.with_suffix(path.suffix + ".part")
    try:
        with wave.open(str(tmp_path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm_bytes)
        os.replace(tmp_path, path)
    finally:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass


def request_tts(row: dict[str, str], api_key: str) -> tuple[bytes, int]:
    payload = {
        "contents": [{"parts": [{"text": build_prompt(row)}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {
                "voiceConfig": {
                    "prebuiltVoiceConfig": {
                        "voiceName": VOICE_NAME,
                    }
                }
            },
        },
    }
    req = urllib.request.Request(
        ENDPOINT,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        summary = " ".join(body.split())[:400]
        if is_quota_error(exc.code, body):
            raise QuotaError(f"HTTP {exc.code}: {summary}") from exc
        raise LineError(f"HTTP {exc.code}: {summary}") from exc
    except Exception as exc:
        raise LineError(f"request failed: {exc}") from exc

    try:
        data = json.loads(raw)
    except Exception as exc:
        raise LineError(f"invalid JSON response: {exc}") from exc
    pcm, sample_rate = extract_audio(data)
    return pcm, sample_rate


def log_failure(line_id: str, attempt: int, error: str, key_name: str = "") -> None:
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
    key_part = f" key={key_name}" if key_name else ""
    with open(FAILURES_PATH, "a", encoding="utf-8") as fh:
        fh.write(
            f"{stamp} id={line_id}{key_part} attempt={attempt} "
            f"error={' '.join(error.split())}\n"
        )


def log_note(text: str) -> None:
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
    with open(FAILURES_PATH, "a", encoding="utf-8") as fh:
        fh.write(f"{stamp} {text}\n")


def write_manifest(rows: list[dict[str, str]]) -> None:
    tmp_path = MANIFEST_PATH.with_suffix(".csv.part")
    with open(tmp_path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["id", "category", "text", "file"])
        writer.writeheader()
        for row in rows:
            final = OUT_DIR / f"{row['id']}.wav"
            if final.is_file() and final.stat().st_size > 0:
                writer.writerow(
                    {
                        "id": row["id"],
                        "category": row["category"],
                        "text": row["text"],
                        "file": final.name,
                    }
                )
    os.replace(tmp_path, MANIFEST_PATH)


def total_duration_seconds(rows: list[dict[str, str]]) -> float:
    total = 0.0
    for row in rows:
        final = OUT_DIR / f"{row['id']}.wav"
        if not final.is_file() or final.stat().st_size == 0:
            continue
        try:
            with wave.open(str(final), "rb") as wf:
                total += wf.getnframes() / float(wf.getframerate() or 1)
        except Exception:
            pass
    return total


def print_summary(
    rows: list[dict[str, str]],
    *,
    stopped_reason: str,
    failed_ids: list[str],
    key_counts: dict[str, int],
    quota_stops: dict[str, str],
    stopped_id: str,
) -> None:
    done_ids = [r["id"] for r in rows if (OUT_DIR / f"{r['id']}.wav").is_file()]
    remaining_ids = [r["id"] for r in rows if r["id"] not in set(done_ids)]
    duration = total_duration_seconds(rows)
    counts_text = ";".join(f"{name}={count}" for name, count in key_counts.items())
    quota_text = ";".join(f"{name}@{line_id}" for name, line_id in quota_stops.items())
    print(
        "SUMMARY "
        f"done={len(done_ids)} "
        f"total={len(rows)} "
        f"failed={','.join(failed_ids) if failed_ids else 'none'} "
        f"remaining={','.join(remaining_ids) if remaining_ids else 'none'} "
        f"key_counts={counts_text} "
        f"quota_429={quota_text if quota_text else 'none'} "
        f"stopped_at={stopped_id or 'none'} "
        f"duration_seconds={duration:.2f} "
        f"duration_minutes={duration / 60.0:.2f} "
        f"stopped_reason={stopped_reason} "
        f"folder={OUT_DIR}",
        flush=True,
    )


def load_api_keys() -> list[tuple[str, str]]:
    keys: list[tuple[str, str]] = []
    for name in API_KEY_NAMES:
        value = (os.getenv(name) or "").strip()
        if value:
            keys.append((name, value))
    return keys


def main() -> int:
    api_keys = load_api_keys()
    if not api_keys:
        print("ERROR: GEMINI_API_KEY_2 and GEMINI_API_KEY_3 are missing from .env")
        return 1

    rows = parse_lines()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    FAILURES_PATH.touch(exist_ok=True)

    failed_ids: list[str] = []
    stopped_reason = "completed"
    stopped_id = ""
    quota_stops: dict[str, str] = {}
    key_index = 0
    key_counts: dict[str, int] = {"GEMINI_API_KEY (initial 001-011)": 0}
    for name, _ in api_keys:
        key_counts[name] = 0
    for row in rows:
        final = OUT_DIR / f"{row['id']}.wav"
        if final.is_file() and final.stat().st_size > 0:
            key_counts["GEMINI_API_KEY (initial 001-011)"] += 1

    for row in rows:
        line_id = row["id"]
        final = OUT_DIR / f"{line_id}.wav"
        if final.is_file() and final.stat().st_size > 0:
            continue

        success = False
        last_error = ""
        line_attempts = 0
        while line_attempts < 2:
            line_attempts += 1
            key_name, key_value = api_keys[key_index]
            try:
                pcm, sample_rate = request_tts(row, key_value)
                save_pcm_wav_atomic(final, pcm, sample_rate)
                key_counts[key_name] += 1
                success = True
                print(
                    f"DONE {line_id} {row['category']} "
                    f"({len(pcm) / 2 / sample_rate:.2f}s) key={key_name}",
                    flush=True,
                )
                break
            except QuotaError as exc:
                last_error = str(exc)
                log_failure(line_id, line_attempts, f"QUOTA_429 {exc}", key_name)
                quota_stops[key_name] = line_id
                if key_index + 1 < len(api_keys):
                    next_name = api_keys[key_index + 1][0]
                    log_note(
                        f"key={key_name} quota/rate error at id={line_id}; "
                        f"switching to {next_name}; same voice/model"
                    )
                    print(f"ROTATE {key_name} -> {next_name} at id={line_id}", flush=True)
                    key_index += 1
                    line_attempts = 0
                    continue
                log_note(
                    f"STOP both keys quota/rate at id={line_id}; last key={key_name}; "
                    "not retrying; same voice/model"
                )
                stopped_reason = "quota_or_rate_limit_all_keys"
                stopped_id = line_id
                break
            except LineError as exc:
                last_error = str(exc)
                log_failure(line_id, line_attempts, exc, key_name)
                print(
                    f"FAIL {line_id} key={key_name} attempt={line_attempts}: {last_error}",
                    flush=True,
                )
                if line_attempts == 1:
                    time.sleep(RETRY_DELAY_SECONDS)
            except Exception as exc:  # noqa: BLE001
                last_error = f"{type(exc).__name__}: {exc}"
                log_failure(line_id, line_attempts, last_error, key_name)
                print(
                    f"FAIL {line_id} key={key_name} attempt={line_attempts}: {last_error}",
                    flush=True,
                )
                if line_attempts == 1:
                    time.sleep(RETRY_DELAY_SECONDS)

        if stopped_reason == "quota_or_rate_limit_all_keys":
            break
        if not success:
            failed_ids.append(line_id)
        write_manifest(rows)
        time.sleep(REQUEST_DELAY_SECONDS)

    write_manifest(rows)
    print_summary(
        rows,
        stopped_reason=stopped_reason,
        failed_ids=failed_ids,
        key_counts=key_counts,
        quota_stops=quota_stops,
        stopped_id=stopped_id,
    )
    return 0 if stopped_reason == "completed" else 2


if __name__ == "__main__":
    raise SystemExit(main())
