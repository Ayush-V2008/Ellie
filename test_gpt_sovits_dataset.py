"""Lightweight tests for the GPT-SoVITS dataset manifest validator."""

from __future__ import annotations

import importlib.util
import tempfile
import unittest
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SCRIPT = ROOT / "training" / "make_gpt_sovits_dataset.py"

_spec = importlib.util.spec_from_file_location("make_gpt_sovits_dataset", SCRIPT)
dataset = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(dataset)


def _write_wav(path: Path, seconds: float, *, rate: int = 24000, channels: int = 1) -> None:
    frames = int(round(seconds * rate))
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        # Non-silent 16-bit mono/stereo frames.
        sample = b"\x10\x27" * channels
        wf.writeframes(sample * frames)


class GptSovitsDatasetValidationTests(unittest.TestCase):
    def _build_dataset(self, root: Path) -> Path:
        wav_dir = root / "wavs"
        _write_wav(wav_dir / "clip_001.wav", 3.5)
        _write_wav(wav_dir / "clip_002.wav", 4.0)
        (root / "dataset.list").write_text(
            "wavs/clip_001.wav|Exact first transcript.\n"
            "wavs/clip_002.wav|Exact second transcript.\n",
            encoding="utf-8",
        )
        return root

    def test_valid_manifest_passes_and_sums_duration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = self._build_dataset(Path(tmp))
            result = dataset.validate_dataset(root, min_clips=2, max_clips=60)
            self.assertTrue(result["ok"], result["errors"])
            self.assertEqual(result["clip_count"], 2)
            self.assertAlmostEqual(result["total_duration_seconds"], 7.5, places=3)
            self.assertEqual(result["sample_rates_hz"], [24000])
            self.assertEqual(result["errors"], [])

    def test_missing_wav_empty_transcript_and_orphan_are_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wav_dir = root / "wavs"
            _write_wav(wav_dir / "clip_001.wav", 3.5)
            _write_wav(wav_dir / "clip_002.wav", 4.0)
            _write_wav(wav_dir / "orphan.wav", 3.2)
            (root / "dataset.list").write_text(
                "wavs/clip_001.wav|\n"
                "wavs/missing.wav|Missing audio.\n",
                encoding="utf-8",
            )
            result = dataset.validate_dataset(root, min_clips=1)
            self.assertFalse(result["ok"])
            joined = "\n".join(result["errors"])
            self.assertIn("empty transcript", joined)
            self.assertIn("missing wav", joined)
            self.assertIn("orphan wav", joined)

    def test_duration_outside_bounds_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_wav(root / "wavs" / "clip_001.wav", 2.0)
            (root / "dataset.list").write_text(
                "wavs/clip_001.wav|Too short.\n",
                encoding="utf-8",
            )
            result = dataset.validate_dataset(root, min_clips=1)
            self.assertFalse(result["ok"])
            joined = "\n".join(result["errors"])
            self.assertIn("wav too short", joined)

    def test_non_mono_and_mixed_rate_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_wav(root / "wavs" / "clip_001.wav", 3.5, channels=2)
            _write_wav(root / "wavs" / "clip_002.wav", 3.5, rate=16000)
            (root / "dataset.list").write_text(
                "wavs/clip_001.wav|Stereo clip.\n"
                "wavs/clip_002.wav|Other rate.\n",
                encoding="utf-8",
            )
            result = dataset.validate_dataset(root, min_clips=1)
            self.assertFalse(result["ok"])
            joined = "\n".join(result["errors"])
            self.assertIn("not mono", joined)
            self.assertIn("mixed sample rates", joined)

    def test_voice_recipe_uses_runtime_reference_order(self) -> None:
        import config

        recipe = dataset.read_config(ROOT / "voice_samples" / "voice_config.json")
        self.assertEqual(recipe["refs"], list(config.XTTS_REFERENCE_IDS))
        self.assertEqual(recipe["temperature"], float(config.XTTS_TEMPERATURE))

    def test_lines_parser_supports_categories_and_plain_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lines.txt"
            path.write_text("caring|Hello there.\nPlain line.\n", encoding="utf-8")
            parsed = dataset.load_lines(path)
            self.assertEqual(
                parsed,
                [
                    {"category": "caring", "text": "Hello there."},
                    {"category": "normal_chat", "text": "Plain line."},
                ],
            )


if __name__ == "__main__":
    unittest.main()
