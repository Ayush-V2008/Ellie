"""Export a Piper milestone checkpoint to ONNX and synthesize the test lines.

Called by MilestoneExportCallback (train_ellie.py) at epochs 100/200/300/500,
and usable standalone:

    .venv_piper\\Scripts\\python.exe training/piper/export_milestone.py ^
        --checkpoint <checkpoint.ckpt> --output-dir <dir> --epoch 100

The ONNX export uses piper_tts's own exporter (same opset, inputs, dynamic
axes). The test WAVs are synthesized through onnxruntime on CPU, so this also
verifies the exported ONNX file actually runs. Writes report.json atomically.
"""

from __future__ import annotations

import argparse
import array
import hashlib
import json
import math
import shutil
import sys
import time
import traceback
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_CONFIG = ROOT / "training" / "piper" / "run" / "ellie-medium.json"
DEFAULT_TEST_LINES = ROOT / "training" / "piper" / "test_lines.txt"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(path)


def _read_wav_info(path: Path) -> dict:
    with wave.open(str(path), "rb") as handle:
        frames = handle.getnframes()
        rate = handle.getframerate()
        channels = handle.getnchannels()
        sampwidth = handle.getsampwidth()
        raw = handle.readframes(frames)
    peak = 0
    if sampwidth == 2 and len(raw) >= 2:
        samples = array.array("h")
        samples.frombytes(raw[: len(raw) - (len(raw) % 2)])
        if sys.byteorder == "big":
            samples.byteswap()
        if samples:
            peak = max(abs(min(samples)), abs(max(samples)))
    return {
        "seconds": round(frames / float(rate), 3),
        "sample_rate": rate,
        "channels": channels,
        "sampwidth": sampwidth,
        "peak_dbfs": round(20 * math.log10(peak / 32768.0), 2) if peak > 0 else None,
        "bytes": path.stat().st_size,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--epoch", type=int, required=True, help="1-based epoch label")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--test-lines", default=str(DEFAULT_TEST_LINES))
    parser.add_argument(
        "--keep-existing",
        action="store_true",
        help="Reuse an existing ONNX file instead of re-exporting.",
    )
    args = parser.parse_args()

    checkpoint = Path(args.checkpoint)
    if not checkpoint.is_absolute():
        checkpoint = ROOT / checkpoint
    out_dir = Path(args.output_dir)
    if not out_dir.is_absolute():
        out_dir = ROOT / out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    config_path = Path(args.config)
    if not config_path.is_absolute():
        config_path = ROOT / config_path
    lines_path = Path(args.test_lines)
    if not lines_path.is_absolute():
        lines_path = ROOT / lines_path

    label = f"epoch{args.epoch:04d}"
    onnx_path = out_dir / f"ellie-{label}.onnx"
    onnx_config_path = Path(str(onnx_path) + ".json")
    report_path = out_dir / "report.json"

    report: dict = {
        "status": "starting",
        "epoch": args.epoch,
        "checkpoint": str(checkpoint),
        "checkpoint_bytes": checkpoint.stat().st_size if checkpoint.exists() else None,
        "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }

    try:
        if not checkpoint.is_file():
            raise FileNotFoundError(f"checkpoint not found: {checkpoint}")
        if not lines_path.is_file():
            raise FileNotFoundError(f"test lines not found: {lines_path}")

        # Copy the voice config next to the ONNX so PiperVoice.load(onnx) finds it.
        shutil.copyfile(config_path, onnx_config_path)
        voice_config = json.loads(config_path.read_text(encoding="utf-8"))
        inference = voice_config.get("inference", {})
        length_scale = float(inference.get("length_scale", 1.0))
        noise_scale = float(inference.get("noise_scale", 0.667))
        noise_w_scale = float(inference.get("noise_w", 0.8))
        report["voice_config"] = str(config_path)
        report["inference"] = {
            "length_scale": length_scale,
            "noise_scale": noise_scale,
            "noise_w_scale": noise_w_scale,
        }

        # 1) Export with piper_tts's own exporter (CPU, deterministic torch seed).
        t0 = time.time()
        if args.keep_existing and onnx_path.is_file():
            export_seconds = 0.0
        else:
            import piper_tts.train.export_onnx as export_onnx

            old_argv = sys.argv
            sys.argv = [
                "export_onnx",
                "--checkpoint",
                str(checkpoint),
                "--output-file",
                str(onnx_path),
            ]
            try:
                export_onnx.main()
            finally:
                sys.argv = old_argv
            export_seconds = round(time.time() - t0, 2)
        if not onnx_path.is_file() or onnx_path.stat().st_size == 0:
            raise RuntimeError(f"ONNX export produced no file: {onnx_path}")
        report["onnx"] = str(onnx_path)
        report["onnx_bytes"] = onnx_path.stat().st_size
        report["onnx_sha256"] = _sha256(onnx_path)
        report["onnx_config"] = str(onnx_config_path)
        report["export_seconds"] = export_seconds

        # 2) Verify the ONNX graph loads in onnxruntime.
        import onnxruntime as ort

        session = ort.InferenceSession(str(onnx_path), providers=["CPUExecutionProvider"])
        report["onnx_inputs"] = [
            {"name": i.name, "shape": list(i.shape), "type": i.type}
            for i in session.get_inputs()
        ]
        report["onnx_outputs"] = [
            {"name": o.name, "shape": list(o.shape), "type": o.type}
            for o in session.get_outputs()
        ]
        report["onnxruntime"] = ort.__version__
        del session

        # 3) Synthesize the same 3 test lines on CPU through the exported ONNX.
        from piper_tts import PiperVoice, SynthesisConfig

        test_lines = [
            line.strip()
            for line in lines_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        if len(test_lines) != 3:
            raise RuntimeError(f"expected 3 test lines, got {len(test_lines)}")
        report["test_lines_file"] = str(lines_path)
        report["test_lines"] = test_lines

        t0 = time.time()
        voice = PiperVoice.load(onnx_path, config_path=onnx_config_path, use_cuda=False)
        syn_config = SynthesisConfig(
            length_scale=length_scale,
            noise_scale=noise_scale,
            noise_w_scale=noise_w_scale,
        )
        wavs = []
        for index, text in enumerate(test_lines, start=1):
            wav_path = out_dir / f"line_{index}.wav"
            line_t0 = time.time()
            with wave.open(str(wav_path), "wb") as wav_file:
                voice.synthesize_wav(text, wav_file, syn_config=syn_config)
            info = _read_wav_info(wav_path)
            info.update(
                {
                    "index": index,
                    "text": text,
                    "file": wav_path.name,
                    "synth_seconds": round(time.time() - line_t0, 2),
                }
            )
            wavs.append(info)
        report["wavs"] = wavs
        report["synth_total_seconds"] = round(time.time() - t0, 2)
        report["onnx_sha256_after_run"] = _sha256(onnx_path)

        report["status"] = "ok"
        report["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _write_json(report_path, report)
        print(
            f"MILESTONE epoch={args.epoch} ok onnx_bytes={report['onnx_bytes']} "
            f"export_s={export_seconds} synth_s={report['synth_total_seconds']} "
            f"wavs={[w['seconds'] for w in wavs]}",
            flush=True,
        )
        return 0
    except Exception as exc:  # noqa: BLE001
        report["status"] = "error"
        report["error"] = f"{type(exc).__name__}: {exc}"
        report["traceback"] = traceback.format_exc()
        report["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _write_json(report_path, report)
        print(f"MILESTONE epoch={args.epoch} ERROR {report['error']}", file=sys.stderr, flush=True)
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
