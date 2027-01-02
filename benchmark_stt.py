"""CPU-only STT benchmark: Whisper base vs TinyASR (English).

Runs the same WAV clips through each backend in an isolated child process so
peak RSS and per-backend timings are measured cleanly. Writes a JSON report and
a Markdown summary table. No GPU is used by either backend.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

import numpy as np

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DATASET_DIR = BASE_DIR / "benchmarks" / "stt"
DEFAULT_OUTPUT = BASE_DIR / "benchmarks" / "stt_benchmark.json"
DEFAULT_SUMMARY = BASE_DIR / "benchmarks" / "stt_benchmark.md"

_DIGIT_WORDS = {
    "0": "zero",
    "1": "one",
    "2": "two",
    "3": "three",
    "4": "four",
    "5": "five",
    "6": "six",
    "7": "seven",
    "8": "eight",
    "9": "nine",
}


def normalize_words(text: str) -> list[str]:
    """Normalize transcript text for word-error-rate scoring."""
    value = str(text or "").casefold()
    value = value.replace("_", "").replace("-", "").replace("'", "")
    value = re.sub(r"[^a-z0-9]+", " ", value)
    words: list[str] = []
    for token in value.split():
        words.append(_DIGIT_WORDS.get(token, token))
    return words


def edit_distance(reference: list[str], hypothesis: list[str]) -> int:
    """Levenshtein word edit distance."""
    if len(reference) < len(hypothesis):
        reference, hypothesis = hypothesis, reference
    previous = list(range(len(hypothesis) + 1))
    for i, ref_word in enumerate(reference, 1):
        current = [i]
        for j, hyp_word in enumerate(hypothesis, 1):
            substitution = previous[j - 1] + (ref_word != hyp_word)
            insertion = current[j - 1] + 1
            deletion = previous[j] + 1
            current.append(min(substitution, insertion, deletion))
        previous = current
    return previous[-1]


def word_error_rate(reference: str, hypothesis: str) -> float:
    """Corpus-style WER for one clip: edits / reference word count."""
    ref = normalize_words(reference)
    hyp = normalize_words(hypothesis)
    errors = edit_distance(ref, hyp)
    if not ref:
        return 0.0 if not hyp else float(len(hyp))
    return errors / len(ref)


def read_wav_16k(path: Path) -> np.ndarray:
    """Read a mono 16-bit WAV into float32 samples in [-1, 1]."""
    with wave.open(str(path), "rb") as handle:
        channels = handle.getnchannels()
        width = handle.getsampwidth()
        rate = handle.getframerate()
        frames = handle.readframes(handle.getnframes())
    if channels != 1 or width != 2 or rate != 16000:
        raise ValueError(
            f"{path} must be 16 kHz mono 16-bit PCM WAV "
            f"(got {rate} Hz, {channels} channel(s), {width * 8}-bit)"
        )
    return np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0


def load_manifest(dataset_dir: Path, manifest_path: Path | None = None) -> tuple[Path, list[dict]]:
    dataset_dir = Path(dataset_dir).resolve()
    manifest_path = Path(manifest_path) if manifest_path else dataset_dir / "manifest.json"
    raw = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    entries = raw.get("clips", raw) if isinstance(raw, dict) else raw
    manifest = []
    for item in entries:
        clip = dict(item)
        clip["path"] = (dataset_dir / clip["file"]).resolve()
        manifest.append(clip)
    return dataset_dir, manifest


def _query_nvidia_vram_mib(pid: int) -> tuple[float, str]:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return 0.0, "nvidia-smi unavailable; backends run CPU-only code paths"
    try:
        proc = subprocess.run(
            [
                exe,
                "--query-compute-apps=pid,used_gpu_memory",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception as exc:
        return 0.0, f"nvidia-smi query failed: {exc}"
    if proc.returncode != 0:
        return 0.0, "nvidia-smi query returned nonzero; CPU-only"
    total = 0.0
    listed = False
    for line in proc.stdout.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 2:
            continue
        try:
            row_pid = int(parts[0])
            row_mib = float(parts[1])
        except ValueError:
            continue
        if row_pid == pid:
            listed = True
            total += row_mib
    if listed:
        return total, "nvidia-smi compute-apps query for worker pid"
    return 0.0, "nvidia-smi compute-apps query: worker pid not listed (0 MiB VRAM)"


def _make_worker_backend(name: str):
    from speech_to_text import (
        SpeechToText,
        TinyASRSpeechToText,
        WhisperSpeechToText,
    )

    if name == "whisper":
        return WhisperSpeechToText()
    if name == "tinyasr":
        return TinyASRSpeechToText()
    if name == "auto":
        return SpeechToText(backend="auto")
    raise ValueError(f"unknown backend {name!r}")


def _run_worker(args) -> int:
    import config

    config.WHISPER_MODEL = args.whisper_model
    config.TINYASR_MODEL = args.tinyasr_model
    config.TINYASR_THREADS = max(1, min(8, int(args.tinyasr_threads)))
    dataset_dir, manifest = load_manifest(Path(args.dataset_dir), Path(args.manifest) if args.manifest else None)
    result = {
        "backend": args._worker,
        "model": (
            args.whisper_model
            if args._worker == "whisper"
            else args.tinyasr_model
            if args._worker == "tinyasr"
            else "auto"
        ),
        "available": False,
        "fatal_error": "",
        "load_seconds": None,
        "clips": [],
        "errors": 0,
        "fallbacks": 0,
        "vram_mib": 0.0,
        "vram_source": "not queried",
        "device": "cpu",
        "partials_supported": args._worker != "whisper",
    }
    backend = _make_worker_backend(args._worker)
    started = time.perf_counter()
    try:
        backend.load()
        result["load_seconds"] = time.perf_counter() - started
        result["available"] = True
    except Exception as exc:
        result["fatal_error"] = f"{type(exc).__name__}: {exc}"
        result["errors"] = 1
        result["clip_errors"] = []

    if result["available"] and manifest:
        # Warm up CPU kernels / thread pools without counting this pass.
        try:
            backend.transcribe(read_wav_16k(manifest[0]["path"]))
        except Exception:
            pass
        vram_peak = 0.0
        vram_sources = []
        clip_rows = []
        for item in manifest:
            row = {
                "id": item["id"],
                "category": item.get("category", ""),
                "latency_ms": None,
                "transcript": "",
                "partial_count": 0,
                "error": "",
            }
            try:
                audio = read_wav_16k(item["path"])
                partials = 0

                def on_partial(_text: str) -> None:
                    nonlocal partials
                    partials += 1

                started = time.perf_counter()
                transcript = backend.transcribe(audio, on_partial=on_partial)
                row["latency_ms"] = round((time.perf_counter() - started) * 1000.0, 3)
                row["transcript"] = getattr(transcript, "text", str(transcript or ""))
                row["partial_count"] = partials
            except Exception as exc:
                row["error"] = f"{type(exc).__name__}: {exc}"
                result["errors"] += 1
            clip_rows.append(row)
            vram_mib, source = _query_nvidia_vram_mib(os.getpid())
            vram_peak = max(vram_peak, vram_mib)
            if source not in vram_sources:
                vram_sources.append(source)
        result["clips"] = clip_rows
        result["vram_mib"] = round(vram_peak, 3)
        result["vram_source"] = "; ".join(vram_sources) or "not queried"

    fallback_count = getattr(backend, "fallback_count", None)
    if fallback_count is None:
        impl = getattr(backend, "_impl", None)
        fallback_count = getattr(impl, "fallback_count", 0)
    result["fallbacks"] = int(fallback_count or 0)
    try:
        import psutil

        mem = psutil.Process().memory_info()
        peak_bytes = getattr(mem, "peak_wset", None) or mem.rss
        result["peak_rss_mib"] = round(peak_bytes / (1024 * 1024), 2)
        result["peak_rss_source"] = "worker peak working set"
    except Exception:
        result["peak_rss_mib"] = None

    output_path = Path(args.worker_output)
    output_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return 0


def build_report(manifest: list[dict], worker_results: dict[str, dict]) -> dict:
    """Score worker transcripts against expected transcripts."""
    expected_by_id = {item["id"]: item for item in manifest}
    backends: dict[str, dict] = {}
    for name, raw in worker_results.items():
        clips = []
        total_ref_words = 0
        total_edits = 0
        clip_wers = []
        category_stats: dict[str, dict] = {}
        for item in manifest:
            row = next((r for r in raw.get("clips", []) if r.get("id") == item["id"]), None)
            transcript = (row or {}).get("transcript", "")
            wer = word_error_rate(item["transcript"], transcript)
            ref_words = len(normalize_words(item["transcript"]))
            hyp_words = len(normalize_words(transcript))
            edits = edit_distance(
                normalize_words(item["transcript"]), normalize_words(transcript)
            )
            total_ref_words += ref_words
            total_edits += edits
            clip_wers.append(wer)
            category = item.get("category", "uncategorized")
            cat = category_stats.setdefault(
                category, {"clips": 0, "errors": 0, "ref_words": 0, "edits": 0}
            )
            cat["clips"] += 1
            cat["ref_words"] += ref_words
            cat["edits"] += edits
            if (row or {}).get("error"):
                cat["errors"] += 1
            clips.append(
                {
                    "id": item["id"],
                    "category": category,
                    "expected": item["transcript"],
                    "transcript": transcript,
                    "wer": round(wer, 6),
                    "accuracy": round(max(0.0, 1.0 - wer), 6),
                    "edit_distance": edits,
                    "reference_words": ref_words,
                    "hypothesis_words": hyp_words,
                    "latency_ms": (row or {}).get("latency_ms"),
                    "partial_count": (row or {}).get("partial_count", 0),
                    "error": (row or {}).get("error", ""),
                }
            )
        for cat in category_stats.values():
            cat["wer"] = round(
                cat["edits"] / cat["ref_words"] if cat["ref_words"] else 0.0, 6
            )
            cat["accuracy"] = round(max(0.0, 1.0 - cat["wer"]), 6)

        latencies = [
            c["latency_ms"] for c in clips if isinstance(c["latency_ms"], (int, float))
        ]
        errors = len([c for c in clips if c["error"]])
        if not raw.get("available", True):
            errors += 1
        corpus_wer = total_edits / total_ref_words if total_ref_words else 0.0
        backends[name] = {
            "backend": name,
            "model": raw.get("model", name),
            "device": raw.get("device", "cpu"),
            "available": bool(raw.get("available", False)),
            "fatal_error": raw.get("fatal_error", ""),
            "clips_run": len([c for c in clips if not c["error"]]),
            "wer": round(corpus_wer, 6),
            "accuracy": round(max(0.0, 1.0 - corpus_wer), 6),
            "mean_clip_wer": round(sum(clip_wers) / len(clip_wers), 6)
            if clip_wers
            else 0.0,
            "model_load_seconds": raw.get("load_seconds"),
            "avg_latency_ms": round(sum(latencies) / len(latencies), 3)
            if latencies
            else None,
            "min_latency_ms": round(min(latencies), 3) if latencies else None,
            "max_latency_ms": round(max(latencies), 3) if latencies else None,
            "peak_rss_mib": raw.get("peak_rss_mib"),
            "vram_mib": raw.get("vram_mib", 0.0),
            "vram_source": raw.get("vram_source", ""),
            "partials_supported": bool(raw.get("partials_supported", False)),
            "errors": errors,
            "fallbacks": int(raw.get("fallbacks", 0)),
            "categories": category_stats,
            "clips": clips,
        }
    return {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S %z"),
        "dataset": {"clips": len(manifest), "expected_transcripts": True},
        "backends": backends,
    }


def render_markdown(report: dict) -> str:
    lines = [
        "# STT Benchmark: Whisper base vs TinyASR",
        "",
        "CPU-only (VRAM expected 0); same clips through both backends.",
        "",
        "| Backend | Model | WER | Accuracy | Avg latency (ms) | Peak RAM (MiB) | VRAM (MiB) | Errors | Fallbacks | Load (s) |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for name, b in report["backends"].items():
        def fmt(value, digits=1):
            if value is None:
                return "n/a"
            return f"{value:.{digits}f}"
        lines.append(
            "| {name} | {model} | {wer} | {acc} | {lat} | {ram} | {vram} | {errors} | {fallbacks} | {load} |".format(
                name=name,
                model=b.get("model", ""),
                wer=f"{b['wer'] * 100:.2f}%",
                acc=f"{b['accuracy'] * 100:.2f}%",
                lat=fmt(b.get("avg_latency_ms")),
                ram=fmt(b.get("peak_rss_mib")),
                vram=fmt(b.get("vram_mib"), 2),
                errors=b.get("errors", 0),
                fallbacks=b.get("fallbacks", 0),
                load=fmt(b.get("model_load_seconds"), 2),
            )
        )
    lines.extend(
        [
            "",
            "WER is corpus word error rate after lowercase/punctuation/hyphen/single-digit normalization; "
            "accuracy = max(0, 1 - WER). Latency is per-clip time-to-final after model load and one warm-up pass.",
            "",
        ]
    )
    for name, b in report["backends"].items():
        if not b.get("available"):
            lines.append(f"- `{name}` unavailable: {b.get('fatal_error')}")
            continue
        lines.append(
            f"- `{name}` VRAM check: {b.get('vram_mib')} MiB ({b.get('vram_source')}); "
            f"partials supported: {b.get('partials_supported')}."
        )
    lines.append("")
    lines.append("## Per-clip results")
    for name, b in report["backends"].items():
        lines.extend(
            [
                "",
                f"### {name}",
                "",
                "| Clip | Category | Latency (ms) | WER | Transcript |",
                "|---|---|---:|---:|---|",
            ]
        )
        for clip in b.get("clips", []):
            latency = clip.get("latency_ms")
            latency_text = f"{latency:.1f}" if isinstance(latency, (int, float)) else "error"
            transcript = (clip.get("transcript") or "").replace("|", "\\|")
            if clip.get("error"):
                transcript = f"ERROR: {clip['error']}"
            lines.append(
                f"| {clip['id']} | {clip['category']} | {latency_text} | {clip['wer']:.3f} | {transcript} |"
            )
    lines.append("")
    return "\n".join(lines)


def _run_backend_process(
    backend: str,
    dataset_dir: Path,
    manifest_path: Path,
    args,
    timeout: float = 600.0,
) -> dict:
    import psutil

    with tempfile.TemporaryDirectory(prefix="ellie_stt_bench_") as temp_dir:
        temp_dir_path = Path(temp_dir)
        output_path = temp_dir_path / f"{backend}.json"
        log_path = temp_dir_path / f"{backend}.log"
        cmd = [
            sys.executable,
            str(Path(__file__).resolve()),
            "--_worker",
            backend,
            "--dataset-dir",
            str(dataset_dir),
            "--manifest",
            str(manifest_path),
            "--worker-output",
            str(output_path),
            "--whisper-model",
            args.whisper_model,
            "--tinyasr-model",
            args.tinyasr_model,
            "--tinyasr-threads",
            str(args.tinyasr_threads),
        ]
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        with log_path.open("wb") as log_handle:
            proc = subprocess.Popen(
                cmd,
                cwd=str(BASE_DIR),
                env=env,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
            )
            peak_rss = 0
            deadline = time.monotonic() + timeout
            try:
                ps_proc = psutil.Process(proc.pid)
            except psutil.Error:
                ps_proc = None
            while True:
                if ps_proc is not None:
                    try:
                        peak_rss = max(peak_rss, ps_proc.memory_info().rss)
                    except psutil.Error:
                        pass
                if proc.poll() is not None:
                    break
                if time.monotonic() > deadline:
                    proc.kill()
                    proc.wait(timeout=5)
                    break
                time.sleep(0.01)
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
        if output_path.is_file():
            result = json.loads(output_path.read_text(encoding="utf-8"))
        else:
            result = {
                "backend": backend,
                "model": backend,
                "available": False,
                "fatal_error": f"worker exited with code {proc.returncode}: {log_text[-1000:]}",
                "load_seconds": None,
                "clips": [],
                "errors": 1,
                "fallbacks": 0,
                "vram_mib": 0.0,
                "vram_source": "not queried",
                "device": "cpu",
                "partials_supported": backend != "whisper",
            }
        parent_peak_mib = round(peak_rss / (1024 * 1024), 2) if peak_rss else None
        worker_peak_mib = result.get("peak_rss_mib")
        if isinstance(worker_peak_mib, (int, float)):
            result["peak_rss_mib"] = max(worker_peak_mib, parent_peak_mib or 0.0)
        else:
            result["peak_rss_mib"] = parent_peak_mib
            result["peak_rss_source"] = "parent process poll"
        result["worker_exit_code"] = proc.returncode
        result["worker_log_tail"] = log_text[-2000:]
        return result


def run_benchmark(args) -> dict:
    dataset_dir = Path(args.dataset_dir).resolve()
    manifest_path = Path(args.manifest).resolve() if args.manifest else dataset_dir / "manifest.json"
    dataset_dir, manifest = load_manifest(dataset_dir, manifest_path)
    worker_results = {}
    backends = [name.strip().lower() for name in args.backends.split(",") if name.strip()]
    for backend in backends:
        print(f"[bench] running {backend}...", flush=True)
        worker_results[backend] = _run_backend_process(
            backend, dataset_dir, manifest_path, args, timeout=args.timeout
        )
    report = build_report(manifest, worker_results)
    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    summary = render_markdown(report)
    summary_path = Path(args.summary)
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(summary, encoding="utf-8")
    return report


def parse_args(argv: list[str] | None = None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dataset-dir",
        default=str(DEFAULT_DATASET_DIR),
        help="Directory containing manifest.json and WAV clips.",
    )
    parser.add_argument("--manifest", default="", help="Override manifest.json path.")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    parser.add_argument("--summary", default=str(DEFAULT_SUMMARY))
    parser.add_argument(
        "--backends",
        default="whisper,tinyasr",
        help="Comma-separated backend names (whisper,tinyasr,auto).",
    )
    parser.add_argument("--whisper-model", default="base")
    parser.add_argument("--tinyasr-model", default="en-es-it-pt")
    parser.add_argument("--tinyasr-threads", type=int, default=2)
    parser.add_argument("--timeout", type=float, default=600.0)
    parser.add_argument("--_worker", default="", help=argparse.SUPPRESS)
    parser.add_argument("--worker-output", default="", help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args._worker:
        return _run_worker(args)
    report = run_benchmark(args)
    print(render_markdown(report))
    print(f"Saved JSON: {args.output}")
    print(f"Saved summary: {args.summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
