"""Repack the Lessac medium checkpoint into a Windows-safe warmstart file.

The published checkpoint stores PosixPath objects inside hyper_parameters, which
torch.load(weights_only=False) cannot unpickle on Windows. Piper's warmstart path
uses weights_only=False, so we keep only the state_dict in a plain container.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import torch

from piper_tts.train.checkpoint import allow_checkpoint_paths

ROOT = Path(__file__).resolve().parents[2]
BASE_DIR = ROOT / "training" / "piper" / "base"
SRC = BASE_DIR / "en_US-lessac-medium.ckpt"
DST = BASE_DIR / "en_US-lessac-medium.warmstart.ckpt"
MANIFEST = BASE_DIR / "en_US-lessac-medium.warmstart.json"


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(16 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> None:
    allow_checkpoint_paths()
    ckpt = torch.load(SRC, map_location="cpu", weights_only=True)
    state = ckpt["state_dict"]
    out = {
        "state_dict": state,
        "epoch": int(ckpt.get("epoch", 0)),
        "global_step": int(ckpt.get("global_step", 0)),
        "source": "rhasspy/piper-checkpoints en/en_US/lessac/medium/epoch=2164-step=1355540.ckpt",
    }
    torch.save(out, DST)

    # Verify the warmstart file loads the way Piper's warmstart hook loads it.
    check = torch.load(DST, map_location="cpu", weights_only=False)
    assert set(check["state_dict"]) == set(state)

    manifest = {
        "source": str(SRC.relative_to(ROOT)),
        "source_sha256": sha256(SRC),
        "source_bytes": SRC.stat().st_size,
        "warmstart": str(DST.relative_to(ROOT)),
        "warmstart_sha256": sha256(DST),
        "warmstart_bytes": DST.stat().st_size,
        "tensors": len(state),
        "source_epoch": int(ckpt.get("epoch", 0)),
        "source_global_step": int(ckpt.get("global_step", 0)),
    }
    MANIFEST.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(json.dumps(manifest, indent=2))
    print("weights_only=False load check: OK")


if __name__ == "__main__":
    main()
