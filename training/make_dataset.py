"""Generate Ellie's Phase 1 voice-distillation dataset (no training).

Uses the locked H1 XTTS v2 configuration in ``voice_samples/voice_config.json``:
fp32 CUDA worker, configured reference order, locked temperature and seed.
A single resident XTTS worker is kept alive for the whole run and reused for
every clip. Whisper ``base`` on CPU verifies each clip (WER <= 0.20).

Outputs:
    training/dataset/wavs/0001.wav ...  22050 Hz mono 16-bit PCM, peak -3 dB
    training/dataset/metadata.csv       filename|text
    training/dataset/rejects.txt        sentences rejected after WER retries
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import math
import os
import re
import sys
import time
from pathlib import Path

import numpy as np
import soundfile as sf
from scipy.signal import resample_poly

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
from tts import _XTTSWorker  # noqa: E402

TRAIN_DIR = Path(__file__).resolve().parent
DEFAULT_SENTENCES = TRAIN_DIR / "sentences.txt"
DEFAULT_OUTPUT = TRAIN_DIR / "dataset"
DEFAULT_CONFIG = ROOT / "voice_samples" / "voice_config.json"

TARGET_SAMPLE_RATE = 22050
SOURCE_SAMPLE_RATE = 24000
TARGET_PEAK = 10.0 ** (-3.0 / 20.0)  # -3 dBFS
MIN_SECONDS = 1.0
MAX_SECONDS = 12.0
WER_THRESHOLD = 0.20
MAX_REGENERATIONS = 2  # initial attempt + 2 retries
PROGRESS_EVERY = 25
SYNTH_TIMEOUT_SECONDS = 180.0

log = logging.getLogger("make_dataset")


# --------------------------------------------------------------------- logging
def setup_logging(output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    log.setLevel(logging.INFO)
    log.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S")
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(fmt)
    log.addHandler(stream)
    file_handler = logging.FileHandler(output_dir / "generation.log", encoding="utf-8")
    file_handler.setFormatter(fmt)
    log.addHandler(file_handler)


# --------------------------------------------------------------- text utilities
_ONES = [
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
    "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen",
    "seventeen", "eighteen", "nineteen",
]
_TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]


def int_to_words(n: int) -> str:
    if n < 0:
        return "minus " + int_to_words(-n)
    if n < 20:
        return _ONES[n]
    if n < 100:
        tens, rest = divmod(n, 10)
        return _TENS[tens] + ((" " + _ONES[rest]) if rest else "")
    if n < 1000:
        hundreds, rest = divmod(n, 100)
        return _ONES[hundreds] + " hundred" + ((" " + int_to_words(rest)) if rest else "")
    if n < 1_000_000:
        thousands, rest = divmod(n, 1000)
        return int_to_words(thousands) + " thousand" + ((" " + int_to_words(rest)) if rest else "")
    return " ".join(_ONES[int(d)] for d in str(n))


def _time_to_words(match: re.Match[str]) -> str:
    hour = int(match.group(1))
    minute = int(match.group(2))
    out = int_to_words(hour)
    if minute == 0:
        return out + " oclock"
    if minute < 10:
        return out + " oh " + int_to_words(minute)
    if minute % 10 == 0:
        return out + " " + _TENS[minute // 10]
    return out + " " + int_to_words(minute)


def _number_token_to_words(match: re.Match[str]) -> str:
    raw = match.group(0)
    if "." in raw:
        whole, frac = raw.split(".", 1)
        frac_words = " ".join(_ONES[int(d)] for d in frac)
        return int_to_words(int(whole)) + " point " + frac_words
    return int_to_words(int(raw))


_CONTRACTIONS = {
    "dont": "do not", "doesnt": "does not", "didnt": "did not", "cant": "can not",
    "cannot": "can not", "wont": "will not", "wouldnt": "would not", "couldnt": "could not",
    "shouldnt": "should not", "isnt": "is not", "arent": "are not", "wasnt": "was not",
    "werent": "were not", "havent": "have not", "hasnt": "has not", "hadnt": "had not",
    "im": "i am", "ive": "i have", "youre": "you are", "youve": "you have",
    "hes": "he is", "shes": "she is", "theyre": "they are", "weve": "we have",
    "thats": "that is", "whats": "what is", "lets": "let us", "theres": "there is",
}


def normalize_text(text: str) -> str:
    """Normalize reference/hypothesis text for a fair WER comparison."""
    s = text.lower().strip()
    s = s.replace("&", " and ")
    s = s.replace("\u2019", "'").replace("\u2018", "'")
    s = s.replace("o'clock", "o clock")
    s = s.replace("%", " percent ")
    s = re.sub(r"(\d{1,2}):(\d{2})", _time_to_words, s)
    # Whisper often writes spoken times such as "7:30" as "7.30".
    s = re.sub(r"\b(\d{1,2})\.(\d{2})\b", _time_to_words, s)
    s = re.sub(r"\d+\.\d+", _number_token_to_words, s)
    s = re.sub(r"\d+", _number_token_to_words, s)
    s = s.replace("'", "")
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    tokens = s.split()
    expanded: list[str] = []
    for token in tokens:
        # Spoken "dot" in file names ("notes dot txt") is written as "." by ASR;
        # punctuation is stripped, so drop the spoken separator on both sides.
        if token == "dot":
            continue
        expanded.extend(_CONTRACTIONS.get(token, token).split())
    joined = " " + " ".join(expanded) + " "
    # Common TTS/ASR spelling variants.
    phrases = {
        " v s code ": " vs code ",
        " whats app ": " whatsapp ",
        " per cent ": " percent ",
        " arre ": " are ",
        " accha ": " acha ",
        " acchi ": " achi ",
        " yaar ": " yar ",
        " challo ": " chalo ",
        " samja ": " samjha ",
        " bilkul ": " bilkul ",
    }
    for src, dst in phrases.items():
        joined = joined.replace(src, dst)
    return " ".join(joined.split())


def edit_distance(ref: list[str], hyp: list[str]) -> int:
    if len(ref) < len(hyp):
        ref, hyp = hyp, ref
    previous = list(range(len(hyp) + 1))
    for i, rword in enumerate(ref, start=1):
        current = [i]
        for j, hword in enumerate(hyp, start=1):
            cost = 0 if rword == hword else 1
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + cost))
        previous = current
    return previous[-1]


def word_error_rate(reference: str, hypothesis: str) -> tuple[float, int, int]:
    ref_words = normalize_text(reference).split()
    hyp_words = normalize_text(hypothesis).split()
    if not ref_words:
        return 1.0, 0, len(hyp_words)
    errors = edit_distance(ref_words, hyp_words)
    return errors / len(ref_words), errors, len(ref_words)


# ----------------------------------------------------------------- audio helpers
def trim_silence(audio: np.ndarray, sample_rate: int) -> np.ndarray:
    data = np.asarray(audio, dtype=np.float32).reshape(-1)
    if data.size == 0:
        return data
    peak = float(np.max(np.abs(data)))
    if peak <= 0.0:
        return data
    threshold = max(peak * 0.02, 1e-4)
    active = np.flatnonzero(np.abs(data) >= threshold)
    if active.size == 0:
        return data
    pad = int(0.05 * sample_rate)
    start = max(0, int(active[0]) - pad)
    end = min(data.size, int(active[-1]) + 1 + pad)
    return data[start:end]


def process_audio(raw_path: Path, out_path: Path) -> tuple[float, float]:
    """Trim, resample to 22050 Hz mono, peak-normalize to -3 dB, write PCM_16."""
    data, sr = sf.read(str(raw_path), dtype="float32", always_2d=False)
    data = np.asarray(data, dtype=np.float32)
    if data.ndim > 1:
        data = data.mean(axis=1)
    if sr != SOURCE_SAMPLE_RATE:
        raise ValueError(f"unexpected source sample rate {sr}")
    data = trim_silence(data, sr)
    # 24000 -> 22050 is 147/160.
    data = resample_poly(data, 147, 160).astype(np.float32)
    duration = data.size / TARGET_SAMPLE_RATE
    if duration < MIN_SECONDS or duration > MAX_SECONDS:
        raise ValueError(f"duration {duration:.2f}s outside {MIN_SECONDS:.0f}-{MAX_SECONDS:.0f}s")
    peak = float(np.max(np.abs(data))) if data.size else 0.0
    if peak <= 0.0:
        raise ValueError("silent audio")
    data = data * (TARGET_PEAK / peak)
    tmp = out_path.with_name(out_path.stem + ".tmp.wav")
    sf.write(str(tmp), data, TARGET_SAMPLE_RATE, subtype="PCM_16", format="WAV")
    os.replace(str(tmp), str(out_path))
    return duration, TARGET_PEAK


def existing_wav_ok(path: Path, expected_text: str | None = None) -> bool:
    """Validate a previously generated clip for resume."""
    try:
        if not path.is_file() or path.stat().st_size < 44:
            return False
        info = sf.info(str(path))
        if info.samplerate != TARGET_SAMPLE_RATE or info.channels != 1:
            return False
        if info.subtype != "PCM_16":
            return False
        if not (MIN_SECONDS <= info.frames / info.samplerate <= MAX_SECONDS):
            return False
        data, sr = sf.read(str(path), dtype="float32", always_2d=False)
        if sr != TARGET_SAMPLE_RATE:
            return False
        arr = np.asarray(data, dtype=np.float32).reshape(-1)
        if arr.size == 0 or not np.all(np.isfinite(arr)):
            return False
        peak = float(np.max(np.abs(arr)))
        if abs(peak - TARGET_PEAK) > 0.02:
            return False
        return True
    except Exception:  # noqa: BLE001
        return False


# ------------------------------------------------------------------- dataset IO
def read_existing_metadata(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    if not path.is_file():
        return result
    try:
        for raw in path.read_text(encoding="utf-8").splitlines():
            if "|" not in raw:
                continue
            filename, text = raw.split("|", 1)
            result[filename.strip()] = text.strip()
    except OSError:
        pass
    return result


def write_metadata(path: Path, rows: list[tuple[str, str]]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter="|", lineterminator="\n", quoting=csv.QUOTE_MINIMAL)
        for filename, text in rows:
            writer.writerow([filename, text])
    os.replace(str(tmp), str(path))


def write_rejects(path: Path, rejects: dict[str, dict]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    lines = []
    for filename in sorted(rejects):
        item = rejects[filename]
        lines.append(
            f"{filename} | attempts={item['attempts']} | "
            f"reason={item['reason']} | best_wer={item['best_wer']:.3f} | "
            f"text={item['text']} | transcript={item.get('transcript', '')}"
        )
    tmp.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    os.replace(str(tmp), str(path))


# ------------------------------------------------------------------ worker setup
def read_config(config_path: Path) -> dict:
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    inference = cfg.get("inference") or {}
    refs = cfg.get("references") or {}
    order = [str(r) for r in (refs.get("order") or [])]
    temperature = float(inference["temperature"])
    seed = int(cfg.get("seed", inference.get("torch_manual_seed", 20261227)))
    return {
        "cfg": cfg,
        "model": (cfg.get("model") or {}).get("name") or "tts_models/multilingual/multi-dataset/xtts_v2",
        "refs": order,
        "temperature": temperature,
        "seed": seed,
        "language": str(cfg.get("language") or "en"),
        "refs_dir": ROOT / "voice_samples" / "clone_refs",
    }


class DatasetSynth:
    """Owns one persistent fp32 XTTS worker and one CPU Whisper model."""

    def __init__(self, cfg_info: dict, config_path: Path, work_dir: Path) -> None:
        self.cfg_info = cfg_info
        self.config_path = config_path
        self.work_dir = work_dir
        self.worker: _XTTSWorker | None = None
        self.whisper = None

    def ensure_worker(self) -> _XTTSWorker:
        if self.worker is not None:
            return self.worker
        python_exe = Path(config.XTTS_PYTHON)
        script = Path(config.XTTS_WORKER_SCRIPT)
        refs_dir = Path(self.cfg_info["refs_dir"])
        if not python_exe.is_file():
            raise FileNotFoundError(f"XTTS python not found: {python_exe}")
        if not script.is_file():
            raise FileNotFoundError(f"XTTS worker script not found: {script}")
        refs = self.cfg_info["refs"]
        if not refs:
            raise ValueError("voice_config.json has no reference order")
        missing = [str(refs_dir / f"ref_{rid}.wav") for rid in refs if not (refs_dir / f"ref_{rid}.wav").is_file()]
        if missing:
            raise FileNotFoundError(f"missing reference WAVs: {missing}")
        args = [
            "--config", str(self.config_path),
            "--refs", ",".join(refs),
            "--refs-dir", str(refs_dir),
            "--temperature", str(self.cfg_info["temperature"]),
            "--device", "cuda",
        ]
        log.info(
            "Starting resident fp32 XTTS worker (config=%s, refs=%s, temp=%s, seed=%s)...",
            self.cfg_info["cfg"].get("label"), refs, self.cfg_info["temperature"], self.cfg_info["seed"],
        )
        worker = _XTTSWorker(python_exe, script, args, ROOT)
        t0 = time.perf_counter()
        worker.start(timeout=float(config.XTTS_STARTUP_TIMEOUT_SECONDS))
        info = worker.info
        log.info(
            "XTTS worker ready in %.2fs (model load=%ss, conditioning=%ss, peak=%s MiB, gpu=%s).",
            time.perf_counter() - t0, info.get("model_load_seconds"), info.get("conditioning_seconds"),
            info.get("vram_peak_allocated_mib"), info.get("gpu"),
        )
        self.worker = worker
        return worker

    def ensure_whisper(self):
        if self.whisper is not None:
            return self.whisper
        from faster_whisper import WhisperModel

        t0 = time.perf_counter()
        log.info("Loading Whisper base on CPU (int8)...")
        self.whisper = WhisperModel("base", device="cpu", compute_type="int8")
        log.info("Whisper base ready in %.2fs.", time.perf_counter() - t0)
        return self.whisper

    def synth(self, text: str, raw_path: Path, seed: int) -> dict:
        worker = self.ensure_worker()
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            return worker.synth(text, raw_path, seed, timeout=SYNTH_TIMEOUT_SECONDS)
        except Exception:
            # A dead worker must not poison the rest of the run; restart lazily.
            try:
                worker.close()
            except Exception:  # noqa: BLE001
                pass
            self.worker = None
            raise

    def transcribe(self, wav_path: Path) -> str:
        model = self.ensure_whisper()
        segments, _info = model.transcribe(
            str(wav_path),
            language="en",
            temperature=0.0,
            beam_size=5,
            vad_filter=False,
            condition_on_previous_text=False,
            without_timestamps=True,
        )
        return " ".join(seg.text.strip() for seg in segments if seg.text).strip()

    def close(self) -> None:
        if self.worker is not None:
            log.info("Stopping resident XTTS worker.")
            try:
                self.worker.close()
            except Exception:  # noqa: BLE001
                pass
            self.worker = None


# ------------------------------------------------------------------------ main
def generate_clip(
    synth: DatasetSynth,
    *,
    sentence: str,
    final_path: Path,
    raw_dir: Path,
    work_dir: Path,
    base_seed: int,
) -> tuple[bool, dict, float]:
    """Generate one accepted clip. Returns (ok, rejection_info, duration_seconds)."""
    filename = final_path.name
    last_reason = "unknown"
    best_wer = 1.0
    best_transcript = ""
    for attempt in range(MAX_REGENERATIONS + 1):
        seed = base_seed + attempt
        raw_path = raw_dir / f"{final_path.stem}_raw{attempt}.wav"
        candidate = work_dir / f"{final_path.stem}_candidate{attempt}.wav"
        raw_path.unlink(missing_ok=True)
        candidate.unlink(missing_ok=True)
        try:
            result = synth.synth(sentence, raw_path, seed)
            try:
                duration, _peak = process_audio(raw_path, candidate)
            except ValueError as exc:
                last_reason = f"audio:{exc}"
                log.warning("%s attempt %d audio rejected: %s", filename, attempt + 1, exc)
                raw_path.unlink(missing_ok=True)
                candidate.unlink(missing_ok=True)
                continue
            raw_path.unlink(missing_ok=True)
            transcript = synth.transcribe(candidate)
            wer, errors, ref_len = word_error_rate(sentence, transcript)
            if wer < best_wer:
                best_wer, best_transcript = wer, transcript
            log.info(
                "%s attempt %d: seed=%s dur=%.2fs wer=%.3f (%d/%d) synth=%ss transcript=%r",
                filename, attempt + 1, seed, duration, wer, errors, ref_len,
                result.get("seconds"), transcript,
            )
            if wer <= WER_THRESHOLD:
                os.replace(str(candidate), str(final_path))
                return True, {}, duration
            last_reason = "wer"
            candidate.unlink(missing_ok=True)
        except Exception as exc:  # noqa: BLE001
            last_reason = f"synth:{type(exc).__name__}:{exc}"
            log.warning("%s attempt %d failed: %s", filename, attempt + 1, last_reason)
            raw_path.unlink(missing_ok=True)
            candidate.unlink(missing_ok=True)
    return False, {
        "attempts": MAX_REGENERATIONS + 1,
        "reason": last_reason,
        "best_wer": best_wer,
        "text": sentence,
        "transcript": best_transcript,
    }, 0.0


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate Ellie's Phase 1 XTTS dataset.")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--sentences", default=str(DEFAULT_SENTENCES))
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    parser.add_argument("--limit", type=int, default=0, help="Only process the first N sentences (0 = all).")
    parser.add_argument("--start", type=int, default=1, help="1-based first sentence index to process.")
    args = parser.parse_args()

    output_dir = Path(args.output).resolve()
    wav_dir = output_dir / "wavs"
    raw_dir = output_dir / "_raw"
    work_dir = output_dir / "_work"
    metadata_path = output_dir / "metadata.csv"
    rejects_path = output_dir / "rejects.txt"
    for directory in (wav_dir, raw_dir, work_dir):
        directory.mkdir(parents=True, exist_ok=True)
    setup_logging(output_dir)

    config_path = Path(args.config).resolve()
    cfg_info = read_config(config_path)
    sentences_path = Path(args.sentences).resolve()
    sentences = [line.strip() for line in sentences_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    total = len(sentences)
    if total == 0:
        log.error("No sentences in %s", sentences_path)
        return 1
    log.info(
        "Loaded %d sentences; locked config=%s refs=%s temp=%s seed=%s threshold=%.2f.",
        total, cfg_info["cfg"].get("label"), cfg_info["refs"], cfg_info["temperature"],
        cfg_info["seed"], WER_THRESHOLD,
    )
    if len(set(sentences)) != total:
        log.warning("sentences.txt contains duplicate lines; all lines will still be processed in order.")

    # Which indices to process.
    if args.start < 1:
        args.start = 1
    end = total if args.limit <= 0 else min(total, args.start - 1 + args.limit)

    existing_meta = read_existing_metadata(metadata_path)
    valid_rows: dict[int, str] = {}
    pending: list[int] = []
    for idx in range(args.start, end + 1):
        filename = f"{idx:04d}.wav"
        final_path = wav_dir / filename
        if existing_wav_ok(final_path):
            prev_text = existing_meta.get(filename)
            if prev_text is None or prev_text == sentences[idx - 1]:
                valid_rows[idx] = sentences[idx - 1]
                continue
        pending.append(idx)
    log.info("Resume scan: %d valid existing clip(s), %d pending.", len(valid_rows), len(pending))

    def all_metadata_rows() -> list[tuple[str, str]]:
        rows: list[tuple[str, str]] = []
        for idx in range(1, total + 1):
            filename = f"{idx:04d}.wav"
            if idx in valid_rows:
                rows.append((filename, valid_rows[idx]))
            elif existing_wav_ok(wav_dir / filename):
                rows.append((filename, sentences[idx - 1]))
        return rows

    write_metadata(metadata_path, all_metadata_rows())

    rejects: dict[str, dict] = {}
    write_rejects(rejects_path, rejects)
    synth = DatasetSynth(cfg_info, config_path, output_dir)
    started = time.perf_counter()
    total_audio_seconds = 0.0
    for idx in valid_rows:
        try:
            info = sf.info(str(wav_dir / f"{idx:04d}.wav"))
            total_audio_seconds += info.frames / info.samplerate
        except Exception:  # noqa: BLE001
            pass

    processed = 0
    generated = 0
    try:
        for idx in pending:
            sentence = sentences[idx - 1]
            filename = f"{idx:04d}.wav"
            final_path = wav_dir / filename
            candidates = total_audio_seconds
            ok, reject, duration = generate_clip(
                synth,
                sentence=sentence,
                final_path=final_path,
                raw_dir=raw_dir,
                work_dir=work_dir,
                base_seed=cfg_info["seed"],
            )
            if ok:
                generated += 1
                valid_rows[idx] = sentence
                total_audio_seconds += duration
                rejects.pop(filename, None)
                write_metadata(metadata_path, all_metadata_rows())
            else:
                rejects[filename] = reject
                write_rejects(rejects_path, rejects)
                log.warning("REJECTED %s: %s", filename, reject)
            # Clean candidate leftovers for this index.
            for leftover in work_dir.glob(f"{idx:04d}_*"):
                leftover.unlink(missing_ok=True)
            for leftover in raw_dir.glob(f"{idx:04d}_*"):
                leftover.unlink(missing_ok=True)

            processed += 1
            done_this_run = processed
            planned_this_run = len(pending)
            # Progress every 25 overall or at the end of a limited run.
            overall_done = len(valid_rows) + len(rejects) + max(0, (args.start - 1))
            if done_this_run % PROGRESS_EVERY == 0 or done_this_run == planned_this_run:
                elapsed = time.perf_counter() - started
                rate = elapsed / done_this_run if done_this_run else 0.0
                eta = rate * (planned_this_run - done_this_run)
                log.info(
                    "PROGRESS %d/%d processed (overall accepted=%d, rejects=%d, newly_generated=%d) | "
                    "elapsed=%s | ETA=%s | rejects=%d",
                    done_this_run, planned_this_run, len(valid_rows), len(rejects), generated,
                    _fmt_duration(elapsed), _fmt_duration(eta), len(rejects),
                )
                _ = overall_done
    except KeyboardInterrupt:
        log.warning("Interrupted; progress saved. Re-run to resume.")
    finally:
        synth.close()
        # Final metadata + rejects state.
        write_metadata(metadata_path, all_metadata_rows())

    accepted = len(valid_rows)
    minutes = total_audio_seconds / 60.0
    elapsed = time.perf_counter() - started
    log.info(
        "DONE accepted=%d/%d clips (%.2f minutes audio) rejects=%d newly_generated=%d this_run_elapsed=%s",
        accepted, end - args.start + 1, minutes, len(rejects), generated, _fmt_duration(elapsed),
    )
    return 0


def _fmt_duration(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h{minutes:02d}m{secs:02d}s"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


if __name__ == "__main__":
    raise SystemExit(main())
