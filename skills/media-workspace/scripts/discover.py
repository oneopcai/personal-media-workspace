#!/usr/bin/env python3
"""Discover a material's products from a RESOLVED v3 job, never from a stem.

The artifact directory and prefix come from `current.artifacts` (or from the
reserved `pending.artifacts`, or from an EXPLICIT first-import directory).
There is no filename guessing and no stem-based binding to an existing entry.

Only the six CORE products in `config.naming` participate in discovery;
`config.extra_products` (vtt / words.json / cues.json / timeline.md) is
read-only metadata and never triggers a re-run.
"""
from __future__ import annotations

import json
from pathlib import Path

import config
import identity
import manifest


def for_job(home: Path, cfg: dict, job: dict) -> tuple[dict, list[str]]:
    """Discover products from the job's recorded artifact dir / prefix."""
    home = Path(home)
    found: dict[str, str | None] = {}
    for kind in cfg["naming"]:
        f = identity.job_product(home, cfg, job, kind)
        found[kind] = f.name if f.is_file() else None
    missing = [k for k, v in found.items() if v is None]
    entry = {
        "stem": job["stem"],
        "label": job["label"],
        "video_name": job["video"].name,
        "duration": None,
        "cue_count": None,
    }
    return entry, missing


def from_meta(home: Path, entry: dict, cfg: dict, job: dict) -> dict:
    """Fill duration / cue_count from the version's own meta.json."""
    p = identity.job_product(home, cfg, job, "meta")
    if not p.is_file():
        return entry
    try:
        meta = json.loads(p.read_text(encoding="utf-8"))
        entry["duration"] = meta.get("audio_seconds") or meta.get("duration")
        entry["cue_count"] = meta.get("cue_count") or meta.get("cues")
    except (json.JSONDecodeError, OSError, AttributeError):
        pass
    return entry


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="按已解析的 v3 作业发现配套产物")
    ap.add_argument("--home", help="产品根目录")
    ap.add_argument("--video", required=True, help="本地视频路径")
    args = ap.parse_args()
    import identity
    home = config.resolve_home(args.home)
    cfg = config.load_config(home)
    job = identity.resolve_asset_job(home, cfg, Path(args.video))
    if not job["ok"]:
        print(json.dumps(job, ensure_ascii=False, indent=2))
        return 2
    entry, missing = for_job(home, cfg, job)
    print(json.dumps({"entry": entry, "missing": missing,
                      "artifact_dir": job["artifact_dir"],
                      "artifact_prefix": job["artifact_prefix"]},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
