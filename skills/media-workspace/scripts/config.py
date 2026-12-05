#!/usr/bin/env python3
"""Single source of truth for the 个人音视频工作台 naming / layout / policy.

Root resolution (highest priority first):
  --home / explicit arg  >  MEDIA_WORKSPACE_HOME  >  cwd/个人音视频工作台
  >  ~/个人音视频工作台

config.json lives INSIDE the root and never stores its own absolute path.
Every script obtains paths from here; no hardcoded filenames elsewhere.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

PRODUCT = "个人音视频工作台"
ENV_HOME = "MEDIA_WORKSPACE_HOME"
CONFIG_NAME = "config.json"

DEFAULTS: dict = {
    "schema": 2,
    "product": PRODUCT,
    "version": "1.0.0",
    "layout": {
        "materials": "materials",
        "media": "media",
        "cache": "cache",
        "player": "index.html",
        "manifest": "manifest.json",
        "log": "run.log",
    },
    # Core products. discover() iterates exactly these keys: a missing entry
    # may trigger an upstream skill, and CRITICAL ones abort the chain.
    "naming": {
        "transcript": "{stem}.txt",
        "subtitle": "{stem}.srt",
        "outline": "{stem}.outline.json",
        "reading": "{stem}.reading.html",
        "chunks": "{stem}.chunks.json",
        "meta": "{stem}.meta.json",
    },
    # Extra products emitted by `media-transcribe --timestamps`. Listed here
    # so config.json is the complete product catalogue, but deliberately NOT
    # part of `naming`: discover() must never report them as missing/required,
    # and their absence must never re-trigger a transcription job.
    "extra_products": {
        "subtitle_vtt": "{stem}.vtt",
        "words": "{stem}.words.json",
        "cues": "{stem}.cues.json",
        "timeline": "{stem}.timeline.md",
    },
    "policy": {
        "demo_inline_srcdoc": True,
        "show_original_filename": True,
        # Aggregated page size control. Reading pages are ALWAYS external files
        # loaded on demand by the iframe; only SUBTITLE TEXT is inlined. When
        # total subtitle bytes or material count crosses these limits,
        # make_player.py writes an external subtitles.js instead of inlining.
        "external_subtitle_threshold_kb": 512,
        "external_subtitle_count": 5,
        "chunk_sec": 60,
        "max_new_tokens": 768,
        "on_missing": "auto_generate",
        "long_video_minutes": 10,
        "asr_minutes_per_hour": 30,
        # Measured end-to-end realtime factor for batch expectation only.
        # FP32 reuses asr_minutes_per_hour / 60 (~0.5x); BF16 is ~1.8-2.4x.
        "bf16_realtime_factor": 2.1,
        "resource_check": "warn",
    },
    "skills": {
        "transcribe": "media-transcribe",
        "reading": "media-reading",
        "align": "media-align",
        "workspace": "media-workspace",
    },
}


def default_home() -> Path:
    return Path.home() / PRODUCT


def transcribe_python() -> str:
    """Find the configured offline interpreter on Windows or POSIX."""
    override = os.environ.get("LOCAL_AV_PYTHON", "").strip()
    if override:
        path = Path(override).expanduser()
        return str(path.resolve()) if path.is_file() else ""
    venv = Path.home() / ".openvino" / "venv" / "asr-cu"
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    return str(python) if python.is_file() else ""


def resolve_home(explicit: str | os.PathLike | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    env = os.environ.get(ENV_HOME, "").strip()
    if env:
        return Path(env).expanduser().resolve()
    local = Path.cwd() / PRODUCT
    if (local / CONFIG_NAME).is_file():
        return local.resolve()
    return default_home()


def config_path(home: Path) -> Path:
    return Path(home) / CONFIG_NAME


def load_config(home: Path) -> dict:
    p = config_path(home)
    if not p.is_file():
        return json.loads(json.dumps(DEFAULTS))
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("schema") == DEFAULTS["schema"]:
            merged = json.loads(json.dumps(DEFAULTS))
            for key in ("layout", "naming", "extra_products", "policy", "skills"):
                if isinstance(data.get(key), dict):
                    merged[key].update(data[key])
            return merged
    except (json.JSONDecodeError, OSError):
        pass
    return json.loads(json.dumps(DEFAULTS))


def init_config(home: Path) -> Path:
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    for sub in DEFAULTS["layout"].values():
        if sub.endswith(".json") or sub.endswith(".html") or sub.endswith(".log"):
            continue
        (home / sub).mkdir(exist_ok=True)
    p = config_path(home)
    if not p.is_file():
        p.write_text(json.dumps(DEFAULTS, ensure_ascii=False, indent=2) + "\n",
                     encoding="utf-8")
    return p


def named(cfg: dict, kind: str, stem: str) -> str:
    """Resolve any product name, core or extra, from config.json only."""
    pattern = (cfg["naming"].get(kind)
               or cfg.get("extra_products", {}).get(kind))
    if not pattern:
        raise KeyError("未知的命名类型：%s" % kind)
    return pattern.format(stem=stem)


def rel(target: Path, base: Path) -> str:
    """Never crash on Windows cross-drive paths; caller must handle ""."""
    try:
        return os.path.relpath(Path(target).resolve(),
                               Path(base).resolve()).replace("\\", "/")
    except (ValueError, OSError):
        return ""


def skills_root() -> Path:
    """The four media-* skills share a parent directory."""
    return Path(__file__).resolve().parent.parent.parent


def skill_script(skill: str, name: str) -> Path:
    return skills_root() / skill / "scripts" / name


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="显示或初始化工作台配置")
    ap.add_argument("--home", help="产品根目录")
    ap.add_argument("--init", action="store_true", help="创建根目录与默认 config.json")
    args = ap.parse_args()
    home = resolve_home(args.home)
    if args.init:
        p = init_config(home)
        print("OK home=%s config=%s" % (home, p))
        return 0
    print(json.dumps({"home": str(home), "config": load_config(home)},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
