# Ellie Piper Phase 2 — setup, smoke test, milestone export

> **REJECTED — STOPPED 2026-12-28 17:32. Do not resume or retrain.**
> The Piper fine-tune voice sounded robotic/dead and lost Ellie's personality.
> Training stopped around epoch 135; the epoch-100 milestone exists at
> `run/milestones/epoch_0100/` (ckpt, ONNX, config, 3 listening WAVs, report).
> Everything in `training/piper/` is preserved as-is; do not delete or move it.
> **Current voice:** XTTS H1 stays live (routing/GUI unchanged) until a replacement
> passes listening. **Current direction:** Qwen3-TTS 0.6B Base zero-shot test with
> `voice_samples\clone_refs` refs 004, 010, 013, 018, 022 (not installed/started yet).
> Everything below is historical record of the rejected Piper attempt.

Status: **setup, smoke test, milestone/export tooling and a partial 500-epoch run completed; run stopped at epoch ~135 and rejected on listening quality.**
See `HANDOFF_PIPER.md` at the repo root for the short handoff version.

## Environment (`.venv_piper`)

| Component | Version |
|---|---|
| Python | 3.13.9 |
| torch | 2.8.0+cu128 (CUDA available: True, CUDA 12.8) |
| GPU | NVIDIA GeForce RTX 3050 Laptop GPU, 4095.5 MiB |
| lightning | 2.6.6 |
| piper-tts | 1.9.2 (`[train]` extra) |
| numpy / librosa / onnxruntime | 2.5.5 / 0.11.0 / 1.32.0 |

Setup commands (from repo root):

```powershell
& "C:\Users\ayush\AppData\Local\Programs\Python\Python313\python.exe" -m venv .venv_piper
.\.venv_piper\Scripts\python.exe -m pip install --upgrade pip
# torch cu128: pip's download stalled, so the wheel was fetched with curl/resumable
# range requests and installed from disk (torch-2.8.0+cu128-cp313-cp313-win_amd64.whl).
.\.venv_piper\Scripts\python.exe -m pip install "torch==2.8.0+cu128" --index-url https://download.pytorch.org/whl/cu128
.\.venv_piper\Scripts\python.exe -m pip install "piper-tts[train]==1.9.2"
```

The Windows `piper-tts` wheel does **not** include the compiled
`piper_tts.train.vits.monotonic_align.core` extension. It was built from upstream
`core.pyx` with Cython + MSYS2 UCRT64 gcc (no MSVC on this machine):

```powershell
powershell -ExecutionPolicy Bypass -File training\piper\build_monotonic_align.ps1
```

## Dataset and preprocessing

- CSV: `training/dataset/metadata.csv` (`wav|text`, 299 rows)
- Audio: `training/dataset/wavs` (299 WAVs, 22050 Hz mono PCM16, 20.41 min, 2.40–6.46 s, median 4.03 s)
- `training/piper/preprocess.py` runs Piper's real `VitsDataModule.prepare_data()/setup()` with `espeak_voice=en-us`, 22050 Hz, `num_symbols=256`, `num_speakers=1`, `validation_split=0.1`, `num_test_examples=5`, `length_bucketing=true`, seed `20261227`.

```powershell
$env:PYTHONIOENCODING="utf-8"
.\.venv_piper\Scripts\python.exe training\piper\preprocess.py
```

Results (`training/piper/run/preprocess_report.json`):

- Cache: `training/piper/run/cache/` — 299 × `.txt`, `.phonemes.txt`, `.phonemes.pt`, `.audio.pt`, `.spec.pt` (1495 files)
- Missing wavs: 0; missing cache files: 0; problems: 0
- Phonemes: 19,615 chars, 40,137 id tokens, 55 unique ids used, max id 144 (< 256); 52 phonemes in `phoneme_counts`
- Splits (`split_seed20261227.json`): **train 265 / val 29 / test 5**
- Voice config: `training/piper/run/ellie-medium.json` — 166 phoneme-map entries, matches piper-tts 1.9.2 default map and is a strict superset of the Lessac map (all shared ids identical). None of the 12 added IPA symbols are used by this dataset. Inference settings: `noise_scale=0.667`, `length_scale=1.0`, `noise_w=0.8`.
- Preprocessing wall time: 24.5 s (cache built once; reruns reuse it)

Note: the fit run re-draws the random split with the same seed after model init;
sizes are guaranteed to be 265/29/5. The manifest split is the seeded reference split.
With batch 6 that is **45 train batches** (`ceil(265/6)`) and 5 validation batches (`ceil(29/6)`) per epoch.

## Fine-tune base

- Source: `rhasspy/piper-checkpoints` `en/en_US/lessac/medium/epoch=2164-step=1355540.ckpt`
  - saved as `training/piper/base/en_US-lessac-medium.ckpt` (806.71 MiB)
  - SHA-256 `ab7e5b8dab40f834b7cc58ae4ad7b7009c954b901e4ddbb784bbe11ce379a1cd` (matches HF LFS oid)
  - `epoch=2164`, `global_step=1355540`, 784 tensors, medium architecture (22050 Hz, upsample 8/8/4, 192 ch, segment 8192)
- `training/piper/repack_base.py` writes `training/piper/base/en_US-lessac-medium.warmstart.ckpt` (268.9 MiB, state_dict only), because the original checkpoint embeds `PosixPath` objects in `hyper_parameters` and Piper's warmstart `torch.load(weights_only=False)` fails on Windows. Warmstart uses this repacked file; `train.sh` / original checkpoint are untouched.
- Warmstart log confirms: `Copied 784 parameters ... (0 skipped)`.

## Config, batch size, smoke test

- Full-run config: `training/piper/train_config.yaml` (`max_epochs: 500`, bf16-mixed, batch 6)
- Smoke config: `training/piper/smoke_config.yaml` (25 batches = 50 Lightning global steps / 25 optimizer iterations)
- Wrapper: `training/piper/train_ellie.py` — same as `python -m piper_tts.train`, with:
  - `last.ckpt` written every N epochs (default **5**, env `ELLIE_LAST_CKPT_EVERY=1` for every epoch). Top-5 `val_mel` checkpoints unchanged. This avoids an 807 MB write every epoch on a disk that intermittently drops to ~20 MB/s.
  - `MilestoneExportCallback` for checkpoint + ONNX + listening-test generation at epochs **100, 200, 300, 500** (see below; override with `ELLIE_MILESTONE_EPOCHS`, empty disables).
- `mos_metric: none` — no UTMOS torch.hub download; validation still logs `val_mel`, `val_vocoder_mel`, and 5 TensorBoard audio clips.

VRAM probes (nvidia-smi total used, 4096 MiB card, ~145 MiB desktop baseline):

| Config | Batch | Peak VRAM | s/batch | Decision |
|---|---|---|---|---|
| fp32 | 8 | 3931 MiB | 0.70–0.79 | rejected (165 MiB headroom) |
| bf16-mixed | 10 | 3947 MiB | ~0.85 | rejected |
| bf16-mixed | 8 | 3507 MiB | 0.79 | works, 589 MiB headroom |
| fp32 | 4 | 3251 MiB | 0.61 | fallback, 845 MiB headroom |
| **bf16-mixed** | **6** | **3149 MiB** | **0.59** | **chosen: 947 MiB headroom** |

Smoke command (run from repo root):

```powershell
$env:PYTHONIOENCODING="utf-8"; $env:ELLIE_LAST_CKPT_EVERY="1"
.\.venv_piper\Scripts\python.exe training\piper\train_ellie.py fit --config training\piper\smoke_config.yaml
```

Smoke result (`training/piper/run/lightning_logs/version_0`):

- Exit 0, wall 48.3 s: 25 batches in 14.6 s (0.59 s/batch), validation + test audio 1.8 s, two checkpoint saves 24.3 s
- Peak VRAM 3149 MiB, GPU util peak 96 %, **no OOM**
- All logged losses finite: `loss_g` 66.5 → 53.1, `loss_d` 5.73 → 1.60, `train_mel` 0.727 → 0.607, `train_kl` 12.45 → 4.45, `train_dur` 2.15 → 1.37, `train_fm` 16.42 → 15.85; 25 `iters` (0–24)
- Validation: `val_mel` 0.58184, `val_vocoder_mel` 0.60164, `val_loss` 49.02; audio tags `val/00..04`
- Checkpoints: `checkpoints/last.ckpt` and `checkpoints/epoch=0-val_mel=0.5818.ckpt`, each 806.7 MiB, 784 tensors, 2 optimizer states, `epoch=0 global_step=50`

Resume verification (resumed the smoke `last.ckpt` with `--trainer.max_epochs 2 --trainer.limit_train_batches 2 --trainer.limit_val_batches 0`):

```powershell
$env:ELLIE_LAST_CKPT_EVERY="1"
.\.venv_piper\Scripts\python.exe training\piper\train_ellie.py fit --config training\piper\smoke_config.yaml `
  --ckpt_path training/piper/run/lightning_logs/version_0/checkpoints/last.ckpt `
  --trainer.max_epochs 2 --trainer.limit_train_batches 2 --trainer.limit_val_batches 0
```

- Exit 0; log: `Restored all states from the checkpoint ...; skipping the warmstart carried in its hyperparameters`
- `version_1/checkpoints/last.ckpt`: `epoch=1 global_step=54`, `iters` continued at 25–26 (loss_g 48.47 → 50.81)
- For a real resume use the same `max_epochs=500` so the derived LR gamma is unchanged. The smoke test used `max_epochs 2` only for this check, so its LR was annealed much faster by design.

## Milestone checkpoint + ONNX export + listening test

At the end of **1-based epochs 100, 200, 300 and 500**, `MilestoneExportCallback`
in `train_ellie.py` runs automatically after validation and writes to
`<default_root_dir>/milestones/epoch_XXXX/` (so with the full config:
`training/piper/run/milestones/epoch_0100/`, `epoch_0200/`, `epoch_0300/`, `epoch_0500/`):

| File | Contents |
|---|---|
| `ellie-epochXXXX.ckpt` | lightweight export checkpoint (state_dict + hyper_parameters; ~269 MiB, no optimizer) |
| `ellie-epochXXXX.onnx` | ONNX exported with piper_tts's own `train.export_onnx` (opset 15, dynamic batch/phoneme/time axes; ~60.6 MiB) |
| `ellie-epochXXXX.onnx.json` | copy of `run/ellie-medium.json` so `PiperVoice.load(onnx)` works standalone |
| `line_1.wav`, `line_2.wav`, `line_3.wav` | the same 3 test lines, synthesized through the **exported ONNX** on CPU with `noise_scale=0.667`, `length_scale=1.0`, `noise_w=0.8` (22050 Hz mono PCM16) |
| `report.json` | status, sizes, SHA-256, ONNX input/output shapes, per-line text/duration/synth time |
| `milestone.log` | subprocess command/output |

The 3 test lines (`training/piper/test_lines.txt`) are the same lines used for
the XTTS clone test (`scripts/xtts_clone_test.py` `TEST_LINES`):

1. `Good morning. You slept late again, did you not?`
2. `That boss fight took you nine tries. Nine.`
3. `Fine, five more minutes. Then I am opening your books myself.`

How it works: the callback writes the lightweight checkpoint on CPU, then runs
`training/piper/export_milestone.py` in a subprocess with `CUDA_VISIBLE_DEVICES=""`,
so ONNX export and synthesis use **no GPU VRAM** while training continues. Total
cost measured in the self-test: **15.5 s** at a milestone (save 269 MiB + export
11–13 s + load ONNX + synthesize 3 lines ~1–1.6 s). The `torch.onnx.export` TracerWarnings
are expected upstream behavior. If a milestone export fails, the error is logged
and written to `report.json`; training is **not** aborted. On resume, milestones
whose `report.json` has `"status": "ok"` and all outputs are skipped.

Self-test (without waiting for epoch 100): the smoke config was run for 1 epoch
with `ELLIE_MILESTONE_EPOCHS=1` and `--trainer.default_root_dir` in a temp dir.
Result: exit 0, milestone completed in 15.5 s, `report.json` status `ok`,
ONNX 60,567,050 bytes, 3 WAVs as above (2.95 s / 2.68 s / 3.61 s, 22050 Hz mono).
A standalone run of `export_milestone.py` against the official smoke
`last.ckpt` also passed (`export_s=13.06`, `synth_s=1.55`).

Standalone export of any checkpoint later (e.g. top-k or final):

```powershell
$env:CUDA_VISIBLE_DEVICES=""; $env:PYTHONIOENCODING="utf-8"
.\.venv_piper\Scripts\python.exe training\piper\export_milestone.py `
  --checkpoint training/piper/run/lightning_logs/version_<N>/checkpoints/last.ckpt `
  --output-dir training/piper/run/milestones/final --epoch 500
```

## Full training (NOT started — run when instructed)

```powershell
$env:PYTHONIOENCODING="utf-8"
.\.venv_piper\Scripts\python.exe training\piper\train_ellie.py fit --config training\piper\train_config.yaml
# after an interruption (keep max_epochs=500 so LR matches):
.\.venv_piper\Scripts\python.exe training\piper\train_ellie.py fit --config training\piper\train_config.yaml `
  --ckpt_path training/piper/run/lightning_logs/version_<N>/checkpoints/last.ckpt
```

- **Why 500, not 2000:** this is a fine-tune from Lessac medium `epoch=2164`, with
  warmstart copying 784 parameters and a fresh optimizer/LR schedule. `max_epochs=500`
  makes Lightning derive `gamma = 0.05^(1/500) ≈ 0.99403`, so LR anneals smoothly
  from 100% to 5% of initial over the run (at epoch 100 ≈55%, 200 ≈30%, 300 ≈17%,
  400 ≈9%, 500 5%). 500 epochs × 45 batches = 22,500 optimizer iterations
  (45,000 Lightning global steps).
- `last.ckpt` every 5 epochs; top-5 `val_mel` checkpoints on improvement; `val_mos` skipped
  (`mos_metric: none`). Milestone exports at 100/200/300/500 as above.
- Checkpoints under `training/piper/run/lightning_logs/version_<N>/checkpoints/`:
  top-5 `epoch=*-val_mel=*.ckpt` plus `last.ckpt`. TensorBoard events in the same
  version dir (`tensorboard --logdir training/piper/run/lightning_logs`).
- **ETA for 500 epochs:** base compute ≈ 28.4 s/epoch (45 × 0.59 s = 26.6 s train
  + ~1.8 s val/audio) → **≈3.9 h**. Add checkpoint I/O: `last.ckpt` 100 saves ×
  ~5–12 s = 8–20 min, top-k saves on improving epochs maybe 3–15 min, milestones
  ~1 min → **≈4.1–4.5 h typical; plan ~4.5 h** (could approach ~5 h if disk drops
  to 20 MB/s). This replaces the earlier 2000-epoch estimate of 17–23 h.
- Disk before run: ~63 GB free on C:; `.venv_piper` ~8–10 GB, base checkpoints ~1.1 GB,
  cache ~0.31 GB. Milestone outputs: ~4 × (269 + 61 + ~0.4) MB ≈ 1.3 GB.
- Keep XTTS/Ellie stopped while training so the 4 GB GPU stays free
  (~145 MiB desktop baseline; training peaks at ~3.1 GiB).

## Watchdog and the 2026-12-28 kill (current state)

- Training was first launched 14:45, reached epoch 49 (`version_2`, 50 epochs, best
  `val_mel=0.3895` at epoch 33), and was manually killed in Task Manager at 15:35:50
  (mistaken for Ellie). `version_2/checkpoints/last.ckpt` is incomplete (full size,
  missing zip EOCD, tail zeros) and was quarantined next to the checkpoint as
  `last.ckpt.corrupt-20261228-153550`. All five top-k checkpoints load cleanly; the
  latest, `epoch=45-val_mel=0.3917.ckpt` (epoch 45, global_step 4048, 2 optimizer
  states, no nonfinite tensors), is the resume point.
- Resumed 15:51:12 into `version_3` (warmstart is skipped on resume by Piper itself).
  `train_stdout.log` / `train_stderr.log` are the current run; run 1 is archived as
  `train_run1_*.log`. Epochs 46-50 completed by 15:58; `version_3/checkpoints/last.ckpt`
  is valid. Best in the resumed run so far: `val_mel=0.3872` at epoch 48 (0-based).
- `.venv_piper\Scripts\python.exe` is still used: copying the venv launcher to
  `training/piper/python_ellie_training.exe` breaks the venv ("failed to locate
  pyvenv.cfg", exit 106; even with a pyvenv bridge, torch is missing and it spawns
  base `python.exe`). Fallback: the training console is titled
  **ELLIE TRAINING DO NOT KILL** (wrapper `.cmd` + `SetConsoleTitleW` in
  `train_ellie.py`), and `train_ellie.py` writes `training/piper/run/train_pid.txt`.
- `training/piper/watchdog.py` (launched detached via WMI, `.venv` Python): every 60 s
  appends one line to `training/piper/run/watchdog.log` (alive, PID, completed epoch
  from `Epoch N: 100%` in `train_stdout.log`, newest top-k `val_mel`, GPU util/mem,
  `last.ckpt` mtime/age, log age, restarts, status). On exit with completed < 500 it
  logs the exit code to `train_exitcode.txt` + `watchdog.log` and auto-resumes (max 3)
  from the newest valid `last.ckpt` (zip-validated), falling back to the newest valid
  top-k if `last.ckpt` is incomplete. A stale log while the PID is alive is logged as
  `STALE` only. It never kills a process and never starts Ellie/XTTS.
- Epoch-27 ONNX export (from `version_2/.../epoch=27-val_mel=0.3898.ckpt`):
  `training/piper/run/exports/epoch27_ckpt/` (ONNX, config, `line_1..3.wav`, report).

## Files

- `training/piper/preprocess.py` — cache + verification
- `training/piper/repack_base.py` — Windows-safe warmstart checkpoint
- `training/piper/train_ellie.py` — trainer wrapper (last.ckpt interval + milestone callback)
- `training/piper/export_milestone.py` — ONNX export + 3-line ONNX synthesis test
- `training/piper/test_lines.txt` — the 3 listening-test lines (same as XTTS test)
- `training/piper/train_config.yaml`, `smoke_config.yaml`
- `training/piper/build_monotonic_align.ps1`, `core.pyx` — extension build
- `training/piper/base/` — downloaded base config + checkpoints (ignored by git)
- `training/piper/run/cache/`, `training/piper/run/lightning_logs/`, `training/piper/run/milestones/` — ignored by git
- `training/piper/run/ellie-medium.json`, `preprocess_report.json`, `split_seed20261227.json` — config + reports (committed)
