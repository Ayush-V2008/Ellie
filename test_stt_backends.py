import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

import benchmark_stt
import config
import speech_to_text


class ConfigSwitchTests(unittest.TestCase):
    def test_default_backend_is_whisper(self):
        with patch.object(config, "STT_BACKEND", "whisper"):
            self.assertEqual(speech_to_text.resolve_stt_backend(), "whisper")
            self.assertEqual(speech_to_text.resolve_stt_backend(""), "whisper")
            self.assertEqual(speech_to_text.resolve_stt_backend(None), "whisper")

    def test_valid_backend_names_normalize_case_and_whitespace(self):
        self.assertEqual(speech_to_text.resolve_stt_backend(" WHISPER "), "whisper")
        self.assertEqual(speech_to_text.resolve_stt_backend("TinyASR"), "tinyasr")
        self.assertEqual(speech_to_text.resolve_stt_backend(" Auto "), "auto")

    def test_unknown_backend_warns_and_falls_back_to_whisper(self):
        with self.assertLogs("speech_to_text", level="WARNING") as logs:
            resolved = speech_to_text.resolve_stt_backend("bogus")
        self.assertEqual(resolved, "whisper")
        self.assertTrue(any("STT_BACKEND" in line for line in logs.output), logs.output)

    def test_facade_builds_requested_backend_without_loading(self):
        whisper = speech_to_text.SpeechToText(backend="whisper")
        self.assertIsInstance(whisper._impl, speech_to_text.WhisperSpeechToText)
        self.assertEqual(whisper.backend_name, "whisper")
        self.assertFalse(whisper.is_loaded)

        tiny = speech_to_text.SpeechToText(backend="tinyasr")
        self.assertIsInstance(tiny._impl, speech_to_text.TinyASRSpeechToText)
        self.assertEqual(tiny.backend_name, "tinyasr")
        self.assertFalse(tiny.is_loaded)


class TinyASRBackendTests(unittest.TestCase):
    def _fake_tinyasr(self):
        class FakeWord:
            def __init__(self, text, join=False):
                self.text = text
                self.join = join

        class FakePartial:
            def __init__(self, open_words=(), tail_words=()):
                self.open = tuple(open_words)
                self.tail = tuple(tail_words)

        class FakeCommit:
            def __init__(self, words=()):
                self.words = tuple(words)

        state = {"model_inits": [], "streams": [], "push_bytes": [], "finish_calls": 0}

        class FakeStream:
            def __init__(self, language):
                self.language = language
                self.closed = False
                self._pushed = 0

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.close()

            def close(self):
                self.closed = True

            def push(self, pcm):
                state["push_bytes"].append(len(pcm))
                self._pushed += 1
                if self._pushed == 1:
                    return (FakePartial((FakeWord("Hey", False),), (FakeWord("Ellie", False),)),)
                return ()

            def finish(self):
                state["finish_calls"] += 1
                return (
                    FakeCommit(
                        (
                            FakeWord("Open", False),
                            FakeWord("Visual", False),
                            FakeWord("Studio", False),
                            FakeWord("Code.", False),
                        )
                    ),
                )

        class FakeModel:
            def __init__(self, model, *, offline=False, threads=1):
                state["model_inits"].append(
                    {"model": model, "offline": offline, "threads": threads}
                )
                self.model = model

            def stream(self, *, language=None):
                state["streams"].append(language)
                return FakeStream(language)

        module = types.SimpleNamespace(
            Model=FakeModel, Partial=FakePartial, Commit=FakeCommit
        )
        return module, state

    def test_missing_package_raises_honest_unavailable_error(self):
        with patch.dict(sys.modules, {"tinyasr": None}):
            backend = speech_to_text.TinyASRSpeechToText()
            with self.assertRaises(speech_to_text.SpeechToTextError) as ctx:
                backend.load()
        message = str(ctx.exception)
        self.assertIn("TinyASR", message)
        self.assertIn("not installed", message)
        self.assertIn("Windows x64", message)

    def test_streaming_partials_and_final_text_use_tinyasr_join_rules(self):
        fake_module, state = self._fake_tinyasr()
        audio = np.zeros(3200, dtype=np.float32)
        with (
            patch.dict(sys.modules, {"tinyasr": fake_module}),
            patch.object(config, "TINYASR_MODEL", "en-es-it-pt"),
            patch.object(config, "TINYASR_THREADS", 2),
            patch.object(config, "TINYASR_OFFLINE", False),
        ):
            backend = speech_to_text.TinyASRSpeechToText()
            partials = []
            result = backend.transcribe(
                audio, language="es", on_partial=partials.append
            )
            second = backend.transcribe(audio)
        self.assertEqual(result.text, "Open Visual Studio Code.")
        self.assertEqual(result.language, "en")
        self.assertEqual(second.text, "Open Visual Studio Code.")
        self.assertEqual(partials, ["Hey Ellie"])
        self.assertEqual(state["model_inits"][0], {
            "model": "en-es-it-pt",
            "offline": False,
            "threads": 2,
        })
        self.assertEqual(state["streams"], ["en", "en"])
        self.assertEqual(len(state["model_inits"]), 1)
        self.assertTrue(all(0 < size <= 5120 for size in state["push_bytes"]))
        self.assertEqual(sum(state["push_bytes"]), audio.size * 2 * 2)
        self.assertTrue(backend.is_loaded)

    def test_transcription_error_is_wrapped_as_speech_to_text_error(self):
        class BrokenStream:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return None

            def push(self, _pcm):
                raise RuntimeError("native decode failed")

            def finish(self):
                return ()

        class FakeModel:
            def __init__(self, *_args, **_kwargs):
                pass

            def stream(self, **_kwargs):
                return BrokenStream()

        fake_module = types.SimpleNamespace(
            Model=FakeModel, Partial=type("Partial", (), {}), Commit=type("Commit", (), {})
        )
        with patch.dict(sys.modules, {"tinyasr": fake_module}):
            backend = speech_to_text.TinyASRSpeechToText()
            with self.assertRaises(speech_to_text.SpeechToTextError) as ctx:
                backend.transcribe(np.zeros(160, dtype=np.float32))
        self.assertIn("TinyASR speech recognition failed", str(ctx.exception))


class AutoFallbackTests(unittest.TestCase):
    def test_auto_prefers_whisper_when_tinyasr_is_unavailable(self):
        with patch.object(speech_to_text, "_tinyasr_importable", return_value=False):
            auto = speech_to_text.AutoSpeechToText()
        self.assertEqual(auto.resolved_backend, "whisper")
        self.assertIsInstance(auto._active, speech_to_text.WhisperSpeechToText)
        self.assertEqual(auto.fallback_count, 0)

    def test_auto_falls_back_to_whisper_on_tinyasr_failure(self):
        primary = Mock()
        primary.load.side_effect = speech_to_text.SpeechToTextError("tinyasr missing")
        primary.is_loaded = False
        fallback = Mock()
        fallback.load.return_value = object()
        fallback.transcribe.return_value = speech_to_text.Transcript("fallback text")
        fallback.is_loaded = True

        with (
            patch.object(speech_to_text, "_tinyasr_importable", return_value=True),
            patch.object(speech_to_text, "_new_backend", return_value=fallback) as make,
        ):
            auto = speech_to_text.AutoSpeechToText()
            auto._active = primary
            make.reset_mock()
            with self.assertLogs("speech_to_text", level="WARNING") as logs:
                auto.load()
                result = auto.transcribe(np.zeros(160, dtype=np.float32))
        self.assertEqual(result.text, "fallback text")
        self.assertEqual(auto.resolved_backend, "whisper")
        self.assertEqual(auto.fallback_count, 1)
        self.assertTrue(auto._using_fallback)
        make.assert_called_once_with("whisper")
        self.assertTrue(any("falling back" in line.lower() for line in logs.output))

    def test_auto_raises_when_both_backends_fail(self):
        primary = Mock()
        primary.load.side_effect = speech_to_text.SpeechToTextError("primary down")
        fallback = Mock()
        fallback.load.side_effect = speech_to_text.SpeechToTextError("fallback down")
        with (
            patch.object(speech_to_text, "_tinyasr_importable", return_value=True),
            patch.object(speech_to_text, "_new_backend", return_value=fallback),
        ):
            auto = speech_to_text.AutoSpeechToText()
            auto._active = primary
            with self.assertRaises(speech_to_text.SpeechToTextError) as ctx:
                auto.load()
        self.assertIn("All STT backends failed", str(ctx.exception))
        self.assertIn("primary down", str(ctx.exception))
        self.assertIn("fallback down", str(ctx.exception))


class BenchmarkScoringTests(unittest.TestCase):
    def test_normalize_words_handles_case_punctuation_hyphens_and_digits(self):
        self.assertEqual(
            benchmark_stt.normalize_words("Hey, Ellie! It's back-end 5."),
            ["hey", "ellie", "its", "backend", "five"],
        )

    def test_word_error_rate_handles_exact_substitution_deletion_insertion(self):
        self.assertEqual(benchmark_stt.word_error_rate("Open Brave.", "open brave"), 0.0)
        self.assertAlmostEqual(benchmark_stt.word_error_rate("Open Brave", "Open Chrome"), 0.5)
        self.assertAlmostEqual(benchmark_stt.word_error_rate("Open Brave", "Open"), 0.5)
        self.assertAlmostEqual(benchmark_stt.word_error_rate("Open Brave", "Open Brave Now"), 0.5)
        self.assertEqual(benchmark_stt.word_error_rate("", ""), 0.0)
        self.assertEqual(benchmark_stt.word_error_rate("", "extra word"), 2.0)

    def test_build_report_scores_mocked_transcripts_and_counts_errors(self):
        manifest = [
            {"id": "c1", "category": "command", "transcript": "Open Brave."},
            {"id": "c2", "category": "chat", "transcript": "Set a timer for five minutes."},
        ]
        worker_results = {
            "whisper": {
                "backend": "whisper",
                "model": "base",
                "available": True,
                "load_seconds": 1.5,
                "clips": [
                    {"id": "c1", "latency_ms": 400.0, "transcript": "Open Brave."},
                    {"id": "c2", "latency_ms": 600.0, "transcript": "Set a timer for 5 minutes."},
                ],
                "errors": 0,
                "fallbacks": 0,
                "peak_rss_mib": 150.0,
                "vram_mib": 0.0,
                "vram_source": "nvidia-smi query",
            },
            "tinyasr": {
                "backend": "tinyasr",
                "model": "en-es-it-pt",
                "available": True,
                "load_seconds": 0.4,
                "clips": [
                    {"id": "c1", "latency_ms": 200.0, "transcript": "OpenVisual Brave."},
                    {
                        "id": "c2",
                        "latency_ms": 300.0,
                        "transcript": "Set a timer for five minutes.",
                    },
                ],
                "errors": 0,
                "fallbacks": 2,
                "peak_rss_mib": 80.0,
                "vram_mib": 0.0,
                "vram_source": "nvidia-smi query",
            },
        }
        report = benchmark_stt.build_report(manifest, worker_results)
        whisper = report["backends"]["whisper"]
        tiny = report["backends"]["tinyasr"]
        self.assertEqual(whisper["wer"], 0.0)
        self.assertEqual(whisper["accuracy"], 1.0)
        self.assertEqual(whisper["avg_latency_ms"], 500.0)
        self.assertEqual(whisper["peak_rss_mib"], 150.0)
        self.assertEqual(whisper["vram_mib"], 0.0)
        self.assertEqual(whisper["errors"], 0)
        self.assertAlmostEqual(tiny["wer"], 1 / 8, places=6)
        self.assertAlmostEqual(tiny["accuracy"], 1 - 1 / 8, places=6)
        self.assertEqual(tiny["avg_latency_ms"], 250.0)
        self.assertEqual(tiny["fallbacks"], 2)
        self.assertEqual(tiny["errors"], 0)
        self.assertEqual(tiny["categories"]["command"]["wer"], 0.5)
        self.assertEqual(tiny["categories"]["chat"]["wer"], 0.0)

    def test_build_report_marks_unavailable_backend_and_clip_error(self):
        manifest = [{"id": "c1", "category": "wake", "transcript": "Hey Ellie."}]
        worker_results = {
            "tinyasr": {
                "backend": "tinyasr",
                "available": False,
                "fatal_error": "not installed",
                "clips": [],
                "errors": 1,
                "fallbacks": 0,
                "vram_mib": 0.0,
            }
        }
        report = benchmark_stt.build_report(manifest, worker_results)
        tiny = report["backends"]["tinyasr"]
        self.assertFalse(tiny["available"])
        self.assertEqual(tiny["errors"], 1)  # one fatal backend error
        self.assertEqual(tiny["wer"], 1.0)
        self.assertIn("not installed", benchmark_stt.render_markdown(report))

    def test_cli_writes_json_and_markdown_with_mocked_workers(self):
        dataset_dir = Path(__file__).resolve().parent / "benchmarks" / "stt"
        manifest_path = dataset_dir / "manifest.json"

        def fake_run(backend, dataset_dir_arg, manifest_path_arg, args, timeout=600.0):
            _, manifest = benchmark_stt.load_manifest(dataset_dir_arg, manifest_path_arg)
            return {
                "backend": backend,
                "model": backend,
                "available": True,
                "load_seconds": 0.25,
                "clips": [
                    {
                        "id": item["id"],
                        "latency_ms": 100.0,
                        "transcript": item["transcript"],
                        "partial_count": 1 if backend == "tinyasr" else 0,
                    }
                    for item in manifest
                ],
                "errors": 0,
                "fallbacks": 0,
                "peak_rss_mib": 90.0,
                "vram_mib": 0.0,
                "vram_source": "mock",
                "device": "cpu",
                "partials_supported": backend == "tinyasr",
            }

        with tempfile.TemporaryDirectory() as temp_dir:
            out = Path(temp_dir) / "result.json"
            summary = Path(temp_dir) / "summary.md"
            with patch.object(benchmark_stt, "_run_backend_process", side_effect=fake_run):
                rc = benchmark_stt.main(
                    [
                        "--dataset-dir",
                        str(dataset_dir),
                        "--manifest",
                        str(manifest_path),
                        "--output",
                        str(out),
                        "--summary",
                        str(summary),
                        "--backends",
                        "whisper,tinyasr",
                    ]
                )
            self.assertEqual(rc, 0)
            data = json.loads(out.read_text(encoding="utf-8"))
            markdown = summary.read_text(encoding="utf-8")
        self.assertEqual(data["backends"]["whisper"]["wer"], 0.0)
        self.assertEqual(data["backends"]["tinyasr"]["wer"], 0.0)
        self.assertIn("| Backend | Model | WER |", markdown)
        self.assertIn("whisper", markdown)
        self.assertIn("tinyasr", markdown)


class BenchmarkDatasetTests(unittest.TestCase):
    def test_manifest_has_short_english_clips_for_wake_commands_and_chat(self):
        dataset_dir = Path(__file__).resolve().parent / "benchmarks" / "stt"
        _, manifest = benchmark_stt.load_manifest(dataset_dir)
        self.assertGreaterEqual(len(manifest), 10)
        self.assertLessEqual(len(manifest), 20)
        categories = {item["category"] for item in manifest}
        self.assertEqual(categories, {"wake", "command", "chat"})
        for item in manifest:
            self.assertTrue(item["transcript"].strip())
            self.assertTrue(item["path"].is_file(), item["path"])


if __name__ == "__main__":
    unittest.main()
