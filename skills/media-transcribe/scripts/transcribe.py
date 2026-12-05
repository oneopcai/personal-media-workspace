#!/usr/bin/env python3
"""Local audio/video transcription, with optional word-level timestamps.

Privacy contract
----------------
* Input MUST be a local file path. URLs and remote resources are rejected.
* Transcription performs NO network calls. Model weights must already exist
  locally. The media-model-setup skill prepares missing models.
* Audio, transcripts and logs never leave this machine.
* Logs and metadata never contain the input path, filename or transcript text.

Two modes
---------
  default              plain transcript (txt / md)
  --timestamps         transcript + exact SRT/VTT/word-level JSON

Timestamp mode supports PyTorch CPU alignment or OpenVINO GenAI GPU alignment in batches.
Cues use the model's alignment units. Out-of-window corrections are reported
per chunk in metadata.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from functools import partial
from pathlib import Path
from typing import Callable

import numpy as np
import soundfile as sf

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
MODEL_SCRIPTS = SCRIPT_DIR.parents[1] / "media-model-setup" / "scripts"
if not (MODEL_SCRIPTS / "model_layout.py").is_file():
    raise SystemExit("ERROR: install the sibling media-model-setup skill first.")
sys.path.insert(0, str(MODEL_SCRIPTS))

from model_layout import (  # noqa: E402
    BACKENDS, DEVICES, MODELS, asr_kind, asr_options, model_status, models_dir,
    select_asr_device,
)
from qwen_asr.inference.utils import MIN_ASR_INPUT_SECONDS, SAMPLE_RATE, split_audio_into_chunks  # noqa: E402
from srt_utils import (  # noqa: E402
    bound_alignment,
    build_cues,
    count_units,
    fmt_time,
    render_srt,
    render_timeline_md,
    render_vtt,
)
import resources  # noqa: E402  cross-platform resource preflight / raw-data log

AUDIO_EXTS = {".wav", ".mp3", ".flac", ".m4a", ".ogg", ".aac", ".wma", ".opus"}
VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".flv", ".mov", ".avi", ".mts", ".m2ts", ".ts"}
ALL_EXTS = AUDIO_EXTS | VIDEO_EXTS

ALIGNMENT_NOTICES = {
    "clipped": ("info", "轻微时间戳越界已截回分块边界"),
    "rescaled": ("warn", "时间轴已按分块重新缩放，建议抽查字幕同步"),
    "redistributed": ("warn", "时间戳已按文本量重新估算，建议抽查字幕同步"),
}

ALIGNER_LANGUAGES = {
    "Chinese", "English", "Cantonese", "French", "German", "Italian",
    "Japanese", "Korean", "Portuguese", "Russian", "Spanish",
}

RECEIPT_SCHEMA = 1


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def write_success_receipt(args, out_dir: Path, prefix: str, *,
                          task_id: str | None, attempt_id: str | None,
                          asset_id: str | None, input_path: Path,
                          input_sha256: str | None,
                          expected_sha256: str | None, index: int) -> bool:
    """Atomically record ONE completed item, bound to its task and attempt.

    This is the ONLY evidence the orchestrator accepts for a generated
    critical product set. A child that wrote TXT/SRT and then crashed never
    writes this file, so its half-finished attempt can never be published.
    Each item has its OWN file: an aborted batch keeps earlier confirmations.
    """
    if not (args.result_dir and task_id):
        return False
    # Compute the digest of the bytes actually read by THIS process and bind
    # it to the digest fixed at dispatch time. Never echo a supplied value.
    try:
        real_digest = _sha256_file(input_path)
    except OSError:
        real_digest = ""
    if not real_digest or (expected_sha256 and real_digest != expected_sha256):
        log("[fatal] 生成输入摘要与派发时确定的目标摘要不一致，未签发成功回执",
            False)
        return False
    products = {}
    aligned = ("subtitle", f"{prefix}.srt") if args.timestamps else ("chunks", f"{prefix}.chunks.json")
    for kind, name in (("transcript", f"{prefix}.txt"), aligned):
        p = out_dir / name
        if p.is_file():
            products[kind] = {"name": name, "bytes": p.stat().st_size,
                              "sha256": _sha256_file(p)}
    payload = {
        "schema": RECEIPT_SCHEMA,
        "task_id": task_id,
        "index": int(index),
        "attempt_id": str(attempt_id or ""),
        "asset_id": str(asset_id or ""),
        "input_sha256": real_digest,
        "output_dir": str(out_dir.resolve()),
        "prefix": prefix,
        "ok": True,
        "exit_code": 0,
        "status": "ok",
        "products": products,
    }
    d = Path(args.result_dir).expanduser()
    d.mkdir(parents=True, exist_ok=True)
    target = d / ("%s.receipt.json" % task_id)
    fd, tmp = tempfile.mkstemp(prefix=".receipt-", suffix=".tmp", dir=str(d))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return True


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Local offline audio/video transcription (optionally with exact subtitles)",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--input", default=None,
                   help="LOCAL audio/video file path (URLs rejected); omit when --batch-file is used")
    p.add_argument("--batch-stage", choices=("both", "asr", "align"), default="both")
    p.add_argument("--checkpoint-dir", type=Path)
    p.add_argument("--genai-align-model", type=Path,
                   help="Optional OpenVINO GenAI IR directory for the staged GPU alignment worker")
    p.add_argument("--batch-file", default=None,
                   help="JSON array of {input, output_dir, prefix}; load models ONCE and "
                        "process all items serially in this process (saves repeated weight "
                        "loading, does NOT unlock true parallelism)")
    p.add_argument("--result-file", default=None,
                   help="batch mode: optional aggregate per-item diagnostics "
                        "(NOT a proof of success; receipts are)")
    p.add_argument("--result-dir", default=None,
                   help="write ONE atomic success receipt per completed item here; "
                        "the orchestrator publishes ONLY items whose receipt is "
                        "structurally complete and bound to that task/attempt")
    p.add_argument("--task-id", default=None, help="generation task id (receipt binding)")
    p.add_argument("--attempt-id", default=None, help="isolated attempt directory id")
    p.add_argument("--asset-id", default=None, help="target material asset_id")
    p.add_argument("--input-sha256", default=None,
                   help="input content digest supplied by the orchestrator "
                        "(informational; the receipt always records the digest "
                        "computed from the bytes this process actually read)")
    p.add_argument("--expected-sha256", default=None,
                   help="digest fixed at dispatch time; refuse to sign a receipt "
                        "when the input changed before this item was read")
    p.add_argument("--batch-index", type=int, default=0,
                   help="1-based position inside the serial batch")
    p.add_argument("--timestamps", action="store_true",
                   help="also produce exact SRT/VTT and word-level timestamp JSON")
    p.add_argument("--output-dir", default=None,
                   help="output directory (default: same directory as input)")
    p.add_argument("--prefix", default=None,
                   help="output filename stem (default: input file stem)")
    p.add_argument("--chunk-sec", type=int, default=60,
                   help="ASR chunk length in seconds; 60 is the validated safe value")
    p.add_argument("--max-new-tokens", type=int, default=768,
                   help="max decoded tokens per chunk")
    p.add_argument("--backend", choices=BACKENDS,
                   help="ASR backend (default: MEDIA_ASR_BACKEND or transformers)")
    p.add_argument("--device", choices=DEVICES,
                   help="ASR device (default: CPU for Transformers, Intel GPU if available for OpenVINO)")
    p.add_argument("--align-language", default="Chinese",
                   help="forced-aligner language (11 supported) or 'auto'")
    p.add_argument("--max-chars", type=int, default=28,
                   help="max characters per subtitle line")
    p.add_argument("--asr-model",
                   help="local ASR weights directory matching the selected backend")
    p.add_argument("--aligner-model",
                   help="local Qwen3-ForcedAligner weights directory")
    p.add_argument("--keep-audio", action="store_true",
                   help="keep the intermediate 16 kHz WAV")
    p.add_argument("--no-vtt", action="store_true", help="skip WebVTT output")
    p.add_argument("--quiet", action="store_true", help="suppress per-chunk progress")
    p.add_argument("--align-dtype", choices=["auto", "fp32", "bf16"], default="auto",
                   help="forced-aligner precision; auto = fp32 when RAM allows, "
                        "bf16 (low memory, ~7x slower on CPU) otherwise")
    p.add_argument("--realign", action="store_true",
                   help="skip ASR: reuse <prefix>.chunks.json and re-run alignment only "
                        "(requires --timestamps; useful after changing --align-dtype)")
    p.add_argument("--source-no-speech", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--resource-check", choices=["warn", "strict", "off"],
                   default=None,
                   help="preflight policy; default warn (env MEDIA_RESOURCE_CHECK)")
    return p


def log(message: str, quiet: bool = False) -> None:
    if not quiet:
        print(message, flush=True)


def format_progress_eta(seconds: float | None) -> str:
    if seconds is None:
        return "未知"
    if seconds < 60:
        return f"{seconds:.0f} 秒"
    hours, minutes = divmod(round(seconds / 60), 60)
    if hours:
        return f"{hours} 小时 {minutes} 分钟"
    return f"{minutes} 分钟"


def validate_input(raw: str) -> Path:
    if raw.startswith(("http://", "https://", "ftp://", "s3://", "\\\\")):
        raise SystemExit("ERROR: only LOCAL file paths are allowed (remote input rejected).")
    path = Path(raw).expanduser()
    if not path.is_file():
        raise SystemExit("ERROR: input is not an existing local file.")
    if path.suffix.lower() not in ALL_EXTS:
        raise SystemExit(f"ERROR: unsupported extension {path.suffix!r}; allowed: {sorted(ALL_EXTS)}")
    return path.resolve()


def require_ffmpeg() -> None:
    try:
        subprocess.run(["ffmpeg", "-version"], capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        raise SystemExit("ERROR: ffmpeg is required and must be on PATH.")


def decode_wav(input_path: Path, wav_path: Path) -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(input_path),
         "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", str(wav_path)],
        check=True,
    )


def load_wav(input_path: Path, work_dir: Path, keep_audio: bool):
    """Return (float32 mono 16k waveform, sample_rate)."""
    wav_path = work_dir / "audio.wav" if not keep_audio else input_path.parent / f"{input_path.stem}.16k.wav"
    if input_path.suffix.lower() in VIDEO_EXTS or input_path.suffix.lower() != ".wav":
        decode_wav(input_path, wav_path)
        wav, sr = sf.read(str(wav_path), dtype="float32")
    else:
        wav, sr = sf.read(str(input_path), dtype="float32")
        if wav.ndim > 1:
            wav = wav.mean(axis=1)
        if sr != SAMPLE_RATE:
            decode_wav(input_path, wav_path)
            wav, sr = sf.read(str(wav_path), dtype="float32")
    return np.asarray(wav, dtype=np.float32), int(sr), wav_path


class DiskWave:
    """Read only the samples required by the current model invocation."""

    def __init__(self, source: Path, directory: Path):
        if source.suffix.lower() != ".wav" or sf.info(str(source)).samplerate != SAMPLE_RATE:
            wav_path = directory / "audio.wav"
            decode_wav(source, wav_path)
            source = wav_path
        self.stream = sf.SoundFile(str(source))

    def __len__(self):
        return self.stream.frames

    def __getitem__(self, interval: slice):
        self.stream.seek(interval.start)
        data = self.stream.read(interval.stop - interval.start, dtype="float32")
        return data.mean(axis=1) if data.ndim > 1 else data

    def chunks(self, chunk_seconds: int):
        limit = chunk_seconds * SAMPLE_RATE
        start = 0
        while len(self) - start > limit:
            window = self[start:min(len(self), start + limit + 5 * SAMPLE_RATE)]
            parts = split_audio_into_chunks(window, SAMPLE_RATE, chunk_seconds)
            size = round(parts[1][1] * SAMPLE_RATE)
            yield parts[0][0], start / SAMPLE_RATE, (start + size) / SAMPLE_RATE
            start += size
        tail = self[start:len(self)]
        if start:
            tail = np.pad(tail, (0, max(0, int(MIN_ASR_INPUT_SECONDS * SAMPLE_RATE) - len(tail))))
        yield tail, start / SAMPLE_RATE, len(self) / SAMPLE_RATE


_MODEL_CACHE: dict = {}


def load_asr(args, asr_model: Path):
    """Create one inference callable for the selected backend and token budget."""
    try:
        device = select_asr_device(args.backend, args.device)
        log(f"[asr] backend={args.backend} device={device} loading …", args.quiet)
        t_load = time.monotonic()
        if args.backend == "openvino":
            from ov_asr_engine import OVQwen3ASRPipeline, make_processor
            pipeline = OVQwen3ASRPipeline(str(asr_model), device=device)
            infer = partial(pipeline.transcribe_audio, processor=make_processor(asr_model),
                            max_new_tokens=args.max_new_tokens)
        else:
            import torch
            from qwen_asr import Qwen3ASRModel

            model = Qwen3ASRModel.from_pretrained(
                str(asr_model), local_files_only=True, device_map=device,
                dtype=torch.float32 if device == "cpu" else torch.float16,
                attn_implementation="sdpa", max_inference_batch_size=1,
                max_new_tokens=args.max_new_tokens,
            )

            def infer(audio):
                result, = model.transcribe(audio=(audio, SAMPLE_RATE))
                return {"text": result.text, "language": result.language}
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        raise SystemExit(f"ERROR: cannot load ASR ({args.backend}): {exc}") from exc
    log(f"[asr] loaded in {time.monotonic() - t_load:.1f}s", args.quiet)
    return infer, device


def cached_aligner(aligner_model: Path, align_dtype: str, quiet: bool):
    """Load the forced aligner ONCE per (model, dtype) for the whole batch."""
    import torch
    from qwen_asr import Qwen3ForcedAligner
    key = ("align", str(aligner_model), align_dtype)
    if key not in _MODEL_CACHE:
        torch_dtype = torch.bfloat16 if align_dtype == "bf16" else torch.float32
        t_load = time.time()
        log(f"[align] dtype={align_dtype} loading (once per batch) …", quiet)
        _MODEL_CACHE[key] = Qwen3ForcedAligner.from_pretrained(
            str(aligner_model), device_map="cpu", dtype=torch_dtype, local_files_only=True)
        log(f"[align] loaded in {time.time() - t_load:.1f}s", quiet)
    return _MODEL_CACHE[key]


def run_asr(wav, sr, args, asr_model: Path, quiet: bool, models=None,
            on_chunk: Callable[[float, str], None] | None = None):
    infer, device = models if models is not None else load_asr(args, asr_model)

    if isinstance(wav, DiskWave):
        chunks = wav.chunks(args.chunk_sec)
        total = "流式"
    else:
        parts = split_audio_into_chunks(wav, sr=sr, max_chunk_sec=args.chunk_sec)
        chunks = ((part, float(offset), float(offset) + len(part) / sr) for part, offset in parts)
        total = str(len(parts))
    log(f"[asr] chunks={total} chunk_sec={args.chunk_sec}", quiet)

    records, t0 = [], time.time()
    for idx, (chunk_wav, start, end) in enumerate(chunks, 1):
        result = infer(chunk_wav)
        records.append({
            "chunk": idx,
            "start": round(start, 3),
            "end": round(end, 3),
            "text": result["text"],
            "language": result["language"],
        })
        log(f"[asr {idx}/{total}] {start:8.1f}-{end:8.1f}s "
            f"chars={len(result['text']):4d} elapsed={time.time() - t0:6.0f}s", quiet)
        if on_chunk is not None:
            on_chunk(end, "转写")
    return records, device, time.time() - t0


def run_align(wav, sr, records, args, aligner_model: Path, quiet: bool,
              align_dtype: str = "fp32", aligner=None,
              on_chunk: Callable[[float, str], None] | None = None):
    if aligner is None:
        aligner = cached_aligner(aligner_model, align_dtype, quiet)

    words, cues, errors, adjustments = [], [], [], []
    t0 = time.time()
    for rec in records:
        text = rec["text"].strip()
        if not text:
            continue
        lang = args.align_language
        if lang == "auto":
            detected = rec.get("language", "")
            lang = detected if detected in ALIGNER_LANGUAGES else "Chinese"
        first = max(0, round(rec["start"] * sr))
        last = min(len(wav), round(rec["end"] * sr))
        if last <= first:
            errors.append({"chunk": rec["chunk"], "reason": "empty audio segment"})
            continue
        segment = wav[first:last]
        try:
            if args.genai_align_model is not None:
                units = aligner.align_units(segment, text, lang, rec["chunk"])
            else:
                result = aligner.align(audio=(segment, sr), text=text, language=lang)
                units = [{"text": it.text, "start": it.start_time, "end": it.end_time,
                          "chunk": rec["chunk"]} for it in result[0].items]
            items, adjustment = bound_alignment(units, first / sr, last / sr)
            if not items and count_units(text):
                raise ValueError("aligner produced no units for a non-empty transcript")
        except Exception as exc:
            if resources.is_memory_error(exc):
                raise
            errors.append({"chunk": rec["chunk"], "reason": repr(exc)})
            log(f"[align {rec['chunk']}] ERROR {exc!r}", quiet)
            continue
        group, used = build_cues(text, items, args.max_chars)
        words.extend(items)
        cues.extend(group)
        if used != len(items):
            errors.append({"chunk": rec["chunk"], "reason": f"unit mismatch {used}/{len(items)}"})
        if adjustment:
            adjustments.append({"chunk": rec["chunk"], "mode": adjustment})
            level, notice = ALIGNMENT_NOTICES[adjustment]
            log(f"[{level}] [align {rec['chunk']}] {notice}（{adjustment}）", quiet)
        log(f"[align {rec['chunk']}/{len(records)}] units={len(items):4d} "
            f"used={used:4d} cues={len(group):3d} elapsed={time.time() - t0:6.0f}s", quiet)
        if on_chunk is not None:
            on_chunk(last / sr, "对齐")
    return words, cues, errors, adjustments, time.time() - t0


def write_outputs(out_dir: Path, prefix: str, records, words, cues, args,
                  meta: dict, quiet: bool):
    out_dir.mkdir(parents=True, exist_ok=True)
    full_text = "".join(rec["text"] for rec in records)
    written = []

    def put(name: str, content: str):
        target = out_dir / name
        target.write_text(content, encoding="utf-8")
        written.append(target.name)

    put(f"{prefix}.txt", full_text + "\n")
    timestamp_label = "字级时间戳" if args.timestamps else "无"
    if meta.get("alignment_adjustments"):
        timestamp_label += "（含分块校准）"
    md = [f"# 本地转写稿", "", "| 项目 | 内容 |", "| --- | --- |",
          f"| 音频时长 | {meta['audio_seconds']:.1f} 秒 |",
          f"| 识别语言 | {meta['language']} |",
          f"| 分块 | {meta['chunks']} 块 × {args.chunk_sec} 秒 |",
          f"| 字数 | {meta['transcript_chars']} |",
          f"| 时间戳 | {timestamp_label} |",
          f"| 运行方式 | 本地离线 |", "", "## 正文", ""]
    for rec in records:
        md.append(rec["text"])
        md.append("")
    put(f"{prefix}.md", "\n".join(md))

    put(f"{prefix}.chunks.json", json.dumps(records, ensure_ascii=False, indent=2))

    if args.timestamps:
        put(f"{prefix}.srt", render_srt(cues))
        if not args.no_vtt:
            put(f"{prefix}.vtt", render_vtt(cues))
        put(f"{prefix}.words.json", json.dumps(words, ensure_ascii=False, indent=2))
        timeline_title = ("字级时间轴（含分块校准）" if meta.get("alignment_adjustments")
                          else "字级精确时间轴")
        put(f"{prefix}.timeline.md", render_timeline_md(cues, title=timeline_title))
        put(f"{prefix}.cues.json", json.dumps(
            [{"index": i, "start": round(s, 3), "end": round(e, 3), "text": t}
             for i, (s, e, t) in enumerate(cues, 1)],
            ensure_ascii=False, indent=2))

    meta_out = dict(meta)
    meta_out["outputs"] = len(written)
    meta_out["timestamps"] = args.timestamps
    meta_out["errors"] = meta.get("errors", [])
    # Products may exist on disk even when alignment reported errors. An
    # explicit flag lets the orchestrator refuse to register them as success.
    meta_out["ok"] = not bool(meta_out["errors"])
    # A no-speech result is a THREE-WAY agreement: empty transcript, zero cues
    # and a successful full (not realign-only) run. The orchestrator accepts
    # zero-cue products ONLY when this flag is present, so a truncated ASR or
    # a failed alignment can never masquerade as silence.
    cues_n = len(cues) if args.timestamps else 0
    meta_out["no_speech"] = bool(
        meta_out["ok"]
        and int(meta.get("transcript_chars") or 0) == 0
        and cues_n == 0
        and (not meta.get("realign") or args.source_no_speech))
    put(f"{prefix}.meta.json", json.dumps(meta_out, ensure_ascii=False, indent=2))

    log(f"[out] files: {len(written)} 个产物已写入", quiet)
    return written


def checked_model(kind: str, override: str | None) -> Path:
    try:
        path = Path(override).expanduser().resolve() if override else models_dir() / MODELS[kind][1]
        status = model_status(kind, path)
    except (OSError, ValueError) as exc:
        raise SystemExit(f"ERROR: invalid model configuration: {exc}") from exc
    if status["state"] != "ready":
        raise SystemExit(f"ERROR: {kind} model is {status['state']} at {path}: "
                         f"{status['detail']}. Run media-model-setup prepare.")
    return path


def run_batch(args, phase_metrics: dict) -> int:
    """Load models ONCE, then process a JSON list of materials serially.

    Why: `pipeline.py batch` used to spawn one transcribe.py per video, so the
    ASR and the ForcedAligner weights were re-loaded and
    re-compiled for every clip. In one process those read-only, stateless model
    instances can be shared safely: alignment stays deterministic and each item
    keeps its own outputs, meta.json and resource-log observation.

    IMPORTANT: this is a SERIAL optimisation that removes repeated loading
    overhead. It does NOT reduce the N x per_job memory required for N truly
    parallel processes; parallel execution is still governed by resources.plan().
    """
    bf = Path(args.batch_file).expanduser()
    if not bf.is_file():
        raise SystemExit("ERROR: --batch-file is not an existing local file.")
    try:
        items = json.loads(bf.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit("ERROR: cannot read --batch-file: %s" % exc)
    if not isinstance(items, list) or not items:
        raise SystemExit("ERROR: --batch-file must be a non-empty JSON array.")
    if args.realign:
        raise SystemExit("ERROR: --batch-file does not support --realign "
                         "(use pipeline.py realign per material).")
    require_ffmpeg()

    stage = args.batch_stage
    if stage != "both" and (not args.checkpoint_dir or not args.timestamps or args.keep_audio):
        raise SystemExit("ERROR: staged batches require --checkpoint-dir and --timestamps, without --keep-audio.")
    asr_model = checked_model(asr_kind(args.backend), args.asr_model)
    aligner_model = checked_model("aligner", args.aligner_model) if (
        args.timestamps and stage != "asr" and args.genai_align_model is None) else None
    if args.checkpoint_dir:
        args.checkpoint_dir.mkdir(parents=True, exist_ok=True)
        identity = [str(asr_model), args.backend, args.device, args.chunk_sec, args.max_new_tokens,
                    _sha256_file(Path(__file__)),
                    [(p.name, p.stat().st_size, p.stat().st_mtime_ns) for p in sorted(asr_model.iterdir()) if p.is_file()]]
        checkpoint_scope = hashlib.sha256(json.dumps(identity).encode()).hexdigest()

    mode = {"asr": "stage-asr", "align": "stage-align"}.get(stage,
               "timestamps" if args.timestamps else "plain")
    forced = None if args.align_dtype == "auto" or stage == "asr" else args.align_dtype
    initial_resources = resources.probe()
    admission = resources.preflight(mode, 0.0, None, policy=args.resource_check,
                                    dtype=forced, snapshot=initial_resources)
    if admission["block"]:
        log("[fatal] 批处理加载模型前内存不足，已中止", False)
        return 7
    fixed_dtype = "fp16" if args.genai_align_model is not None else admission["plan"]["dtype"]
    log(f"[batch] items={len(items)} mode={mode} dtype={fixed_dtype}", args.quiet)
    def initialize_asr():
        started = time.monotonic()
        models = load_asr(args, asr_model)
        phase_metrics["asr_init_seconds"] = round(time.monotonic() - started, 3)
        phase_metrics["asr_device"] = models[1]
        return models

    asr_models = initialize_asr() if stage == "both" else None
    if asr_models is not None:
        log("[batch] ASR model loaded", args.quiet)
    aligner = None
    if aligner_model or args.genai_align_model is not None:
        started = time.monotonic()
        if args.genai_align_model is not None:
            from genai_align import GenAIAligner
            aligner = GenAIAligner(args.genai_align_model)
            log(f"[align] OpenVINO GenAI FP16 ready device={aligner.device}", args.quiet)
            if stage == "both":
                if asr_models[1] != aligner.device or not aligner.device.startswith("GPU"):
                    raise ValueError("Both models must use the same OpenVINO GPU.")
                phase_metrics["both_models_resident"] = True
                log("[batch] GPU 转写与 GPU FP16 对齐已在同一进程加载", args.quiet)
        else:
            aligner = cached_aligner(aligner_model, fixed_dtype, args.quiet)
        phase_metrics["align_init_seconds"] = round(time.monotonic() - started, 3)
        phase_metrics["aligner_device"] = str(aligner.device)
        for adjustment in ALIGNMENT_NOTICES:
            phase_metrics[f"alignment_{adjustment}_chunks"] = 0
    run_id = os.environ.get("MEDIA_BATCH_RUN_ID")

    def note_skip(code: str) -> None:
        """Keep pre-start rejections observable without leaking paths/names."""
        resources.record(
            "job", mode=mode, dtype=fixed_dtype, duration_sec=0.0,
            input_bytes=None, rss_peak_bytes=None,
            available_start_bytes=None, available_min_bytes=None,
            wall_seconds=0.0, rc=1, parallel=1, realign=False,
            batch=True, skipped=code, run_id=run_id)

    ok = failed = 0
    result_rows = []
    progressed_audio = work_audio = work_seconds = 0.0
    durations = [float(item.get("duration_sec") or 0) if isinstance(item, dict) else 0.0
                 for item in items]
    total_audio = sum(durations) if all(d > 0 for d in durations) else None
    remaining_audio = total_audio

    def batch_progress(seconds: float) -> str:
        if total_audio is None:
            return f"本阶段全批累计 {fmt_time(seconds)[:-4]}"
        return f"本阶段全批 {fmt_time(seconds)[:-4]} / {fmt_time(total_audio)[:-4]}"

    for idx, (item, planned_duration) in enumerate(zip(items, durations), 1):
        if remaining_audio is not None:
            remaining_audio = max(0.0, remaining_audio - planned_duration)
        # STRUCTURED per-item result. It starts as a failure and is flipped
        # only after this item's products were actually written successfully.
        row = {"index": idx, "output_dir": "", "prefix": "", "ok": False}
        result_rows.append(row)
        if not isinstance(item, dict) or not item.get("input"):
            log(f"[batch {idx}/{len(items)}] 跳过：缺少 input", False)
            note_skip("invalid_item")
            failed += 1
            continue
        try:
            inp = validate_input(str(item["input"]))
        except SystemExit as exc:
            log(f"[batch {idx}/{len(items)}] 跳过：{exc}", False)
            note_skip("invalid_input")
            failed += 1
            continue
        out_dir = Path(str(item.get("output_dir") or inp.parent)).expanduser().resolve()
        prefix = str(item.get("prefix") or inp.stem)
        row["output_dir"], row["prefix"] = str(out_dir), prefix
        if "/" in prefix or "\\" in prefix or prefix in (".", ".."):
            log(f"[batch {idx}/{len(items)}] 跳过：非法 prefix", False)
            note_skip("invalid_prefix")
            failed += 1
            continue

        work = tempfile.TemporaryDirectory(prefix="local-av-transcribe-")
        t_item = time.monotonic()
        last_update = t_item
        rc_i = 1
        audio_seconds, input_bytes = 0.0, None
        monitor = resources.ResourceMonitor()
        disk_wave = None
        resumed_asr = False

        def notice_chunk(end: float, phase: str) -> None:
            nonlocal last_update
            now = time.monotonic()
            if now - last_update < 30:
                return
            last_update = now
            position = min(audio_seconds, max(0.0, end))
            message = (f"[progress {stage}] 正在{phase}第 {idx}/{len(items)} 条，"
                       f"当前素材 {fmt_time(position)[:-4]} / {fmt_time(audio_seconds)[:-4]}，"
                       f"{batch_progress(progressed_audio + min(position, planned_duration or audio_seconds))}")
            if stage != "both" and remaining_audio is not None and work_audio + position > 0:
                seconds = (remaining_audio + audio_seconds - position) * (
                    work_seconds + now - t_item) / (work_audio + position)
                message += f"，按当前速度预计本阶段还需约 {format_progress_eta(seconds)}"
            log(message, args.quiet)

        with monitor:
          try:
            saved = None
            if args.checkpoint_dir:
                actual_digest = _sha256_file(inp)
                if actual_digest != item.get("expected_sha256"):
                    raise ValueError("输入摘要与计划不一致")
                checkpoint = args.checkpoint_dir / f"{actual_digest}-{checkpoint_scope}.json"
                saved = read_checkpoint(checkpoint)
                if stage == "asr" and saved:
                    resumed_asr = True
                    ok += 1
                    row["ok"] = True
                    rc_i = 0
                    log(f"[batch {idx}/{len(items)}] 恢复已完成的 ASR 分块", args.quiet)
                    continue
                if stage == "align" and not saved:
                    raise ValueError("缺少有效 ASR 分块，无法开始对齐")
            if stage != "both" or args.genai_align_model is not None:
                if stage == "asr" and asr_models is None:
                    asr_models = initialize_asr()
                    log("[batch] ASR model loaded", args.quiet)
                disk_wave = DiskWave(inp, Path(work.name))
                wav, sr = disk_wave, SAMPLE_RATE
            else:
                wav, sr, _ = load_wav(inp, Path(work.name), args.keep_audio)
            audio_seconds = len(wav) / sr
            input_bytes = inp.stat().st_size
            log(f"[batch {idx}/{len(items)}] duration={audio_seconds:.1f}s", args.quiet)
            # The parent admits GenAI by its own stage budget. PyTorch
            # preflight has only CPU FP32/BF16 reference profiles.
            pre = {"block": False}
            if args.genai_align_model is None:
                pre = resources.preflight(
                    mode, audio_seconds, input_bytes, policy=args.resource_check,
                    dtype=fixed_dtype, snapshot=initial_resources)
            if pre["block"]:
                log("[fatal] 资源预检（strict）判定内存不足，跳过本条", False)
                rc_i = 7
            else:
                if saved:
                    records, device, asr_seconds = saved
                else:
                    records, device, asr_seconds = run_asr(
                        wav, sr, args, asr_model, args.quiet, models=asr_models, on_chunk=notice_chunk)
                    phase_metrics["asr_inference_seconds"] = round(
                        phase_metrics.get("asr_inference_seconds", 0) + asr_seconds, 3)
                if args.checkpoint_dir and not saved:
                    if _sha256_file(inp) != actual_digest:
                        raise ValueError("转写过程中输入内容变化")
                    save_checkpoint(checkpoint, [records, device, asr_seconds])
                if stage == "asr":
                    ok += 1
                    row["ok"] = True
                    rc_i = 0
                    continue
                full_text = "".join(r["text"] for r in records)
                languages = [r["language"] for r in records if r.get("language")]
                language = (max(set(languages), key=languages.count)
                            if languages else "unknown")
                meta = {
                    "audio_seconds": round(audio_seconds, 3),
                    "sample_rate": sr,
                    "chunks": len(records),
                    "chunk_sec": args.chunk_sec,
                    "transcript_chars": len(full_text),
                    "language": language,
                    "asr_backend": args.backend,
                    "asr_device": device,
                    "asr_seconds": round(asr_seconds, 3),
                    "realign": False,
                    "wall_seconds": None,
                    "errors": [],
                }
                words, cues, errors = [], [], []
                if args.timestamps:
                    meta["align_dtype"] = fixed_dtype
                    meta["alignment_backend"] = "openvino-genai" if args.genai_align_model is not None else "pytorch"
                    words, cues, errors, adjustments, align_seconds = run_align(
                        wav, sr, records, args, aligner_model, args.quiet,
                        fixed_dtype, aligner=aligner, on_chunk=notice_chunk)
                    meta["align_seconds"] = round(align_seconds, 3)
                    phase_metrics["align_inference_seconds"] = round(
                        phase_metrics.get("align_inference_seconds", 0) + align_seconds, 3)
                    meta["word_units"] = len(words)
                    meta["cues"] = len(cues)
                    meta["errors"] = errors
                    meta["alignment_adjustments"] = adjustments
                    for item in adjustments:
                        phase_metrics[f"alignment_{item['mode']}_chunks"] += 1
                    overlaps = sum(1 for i in range(1, len(cues))
                                   if cues[i][0] < cues[i - 1][1] - 0.001)
                    meta["cue_overlaps"] = overlaps
                    if cues:
                        meta["first_cue"] = fmt_time(cues[0][0])
                        meta["last_cue"] = fmt_time(cues[-1][1])
                meta["wall_seconds"] = round(time.monotonic() - t_item, 3)
                write_outputs(out_dir, prefix, records, words, cues,
                              args, meta, args.quiet)
                rc_i = 1 if errors else 0
                if rc_i == 0:
                    signed = write_success_receipt(
                        args, out_dir, prefix,
                        task_id=item.get("task_id"),
                        attempt_id=item.get("attempt_id"),
                        asset_id=item.get("asset_id"),
                        input_path=inp,
                        input_sha256=item.get("input_sha256"),
                        expected_sha256=item.get("expected_sha256"),
                        index=int(item.get("index") or idx))
                    if item.get("task_id") and not signed:
                        rc_i = 1
                log(f"[batch {idx}/{len(items)}] done rc={rc_i} "
                    f"chars={len(full_text)} cues={len(cues)}", args.quiet)
          except (SystemExit, Exception) as exc:
            if resources.is_memory_error(exc):
                rc_i = resources.EXIT_MODEL_MEMORY
                raise
            log(f"[batch {idx}/{len(items)}] 失败：{exc!r}", False)
            rc_i = 1
          finally:
            if disk_wave is not None:
                disk_wave.stream.close()
            if not args.keep_audio:
                work.cleanup()
            snap = monitor.snapshot()
            spent = time.monotonic() - t_item
            constrained = (os.environ.get("MEDIA_RESOURCE_CONSTRAINED") == "1"
                           or isinstance(snap.get("available_min_bytes"), int)
                           and snap["available_min_bytes"] < 256 * resources.MIB)
            resources.record(
                "job", mode=mode, dtype=fixed_dtype,
                duration_sec=round(audio_seconds, 2), input_bytes=input_bytes,
                rss_peak_bytes=snap.get("rss_peak_bytes"),
                available_start_bytes=snap.get("available_start_bytes"),
                available_min_bytes=snap.get("available_min_bytes"),
                wall_seconds=round(spent, 2), resource_constrained=constrained,
                rc=rc_i, parallel=1, realign=False, batch=True, run_id=run_id,
                checkpoint_reused=resumed_asr)
            if rc_i == 0:
                progressed_audio += planned_duration or audio_seconds
                if stage == "align":
                    phase_metrics["aligned_audio_seconds"] = round(
                        phase_metrics.get("aligned_audio_seconds", 0.0) + audio_seconds, 3)
                if audio_seconds and not resumed_asr:
                    work_audio += audio_seconds
                    work_seconds += spent
                remaining = (0.0 if idx == len(items) else remaining_audio * work_seconds / work_audio
                             if remaining_audio is not None and work_audio else None)
                item_seconds = fmt_time(audio_seconds or planned_duration)[:-4]
                log(f"[progress {stage}] {idx}/{len(items)}，当前素材 {item_seconds} / {item_seconds}，"
                    f"{batch_progress(progressed_audio)}，"
                    f"按当前速度预计本阶段还需 {format_progress_eta(remaining)}", args.quiet)
        if rc_i == 0:
            ok += 1
            row["ok"] = True
        else:
            failed += 1
    if args.result_file:
        try:
            rp = Path(args.result_file).expanduser()
            rp.parent.mkdir(parents=True, exist_ok=True)
            rp.write_text(json.dumps(result_rows, ensure_ascii=False, indent=2),
                          encoding="utf-8")
        except OSError as exc:
            log(f"[batch] 无法写入结构化逐项结果：{exc!r}", False)
    log(f"[batch] summary ok={ok} failed={failed} stage={stage}", False)
    return 0 if failed == 0 else 6


def read_checkpoint(path: Path):
    try:
        data = json.loads(path.read_bytes())
        payload = data["payload"]
        if hashlib.sha256(payload.encode()).hexdigest() == data["sha256"]:
            return json.loads(payload)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return None


def save_checkpoint(path: Path, value) -> None:
    payload = json.dumps(value, ensure_ascii=False)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        f.write(json.dumps({"payload": payload, "sha256": hashlib.sha256(payload.encode()).hexdigest()},
                           ensure_ascii=False).encode())
        f.flush()
        os.fsync(f.fileno())
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def main() -> int:
    args = build_parser().parse_args()
    try:
        args.backend, args.device = asr_options(args.backend, args.device)
    except ValueError as exc:
        raise SystemExit(f"ERROR: {exc}") from exc
    if args.genai_align_model is not None and (
            not args.batch_file or not args.timestamps or args.resource_check != "off" or args.keep_audio
            or args.batch_stage == "asr"
            or args.batch_stage == "both" and (args.backend, args.device) != ("openvino", "gpu")):
        raise SystemExit("ERROR: GenAI requires an admitted align worker or a combined OpenVINO GPU batch")
    os.environ["MEDIA_ASR_BACKEND"] = args.backend
    os.environ["MEDIA_ASR_DEVICE"] = args.device
    if args.batch_file:
        monitor = resources.ResourceMonitor(interval=0.05)
        phase_metrics = {}
        rc = 1
        started = time.monotonic()
        try:
            with monitor:
                rc = run_batch(args, phase_metrics)
            return rc
        except (SystemExit, Exception) as exc:
            if not resources.is_memory_error(exc):
                raise
            rc = resources.EXIT_MODEL_MEMORY
            log("模型阶段内存分配失败（%s）。" % args.batch_stage, False)
            return rc
        finally:
            resources.record("batch_peak", stage=args.batch_stage,
                             dtype=("none" if args.batch_stage == "asr" else
                                    "fp16" if args.genai_align_model is not None else args.align_dtype),
                             alignment_backend=("openvino-genai" if args.genai_align_model is not None else
                                                "pytorch" if args.batch_stage != "asr" else None),
                             rc=rc, wall_seconds=round(time.monotonic() - started, 2),
                             resource_constrained=os.environ.get("MEDIA_RESOURCE_CONSTRAINED") == "1",
                             run_id=os.environ.get("MEDIA_BATCH_RUN_ID"), **monitor.snapshot(), **phase_metrics)
    if not args.input:
        raise SystemExit("ERROR: --input is required (or use --batch-file).")
    if args.realign and not args.timestamps:
        raise SystemExit("ERROR: --realign requires --timestamps (it only redoes alignment).")
    input_path = validate_input(args.input)
    require_ffmpeg()

    asr_model = None if args.realign else checked_model(asr_kind(args.backend), args.asr_model)
    aligner_model = checked_model("aligner", args.aligner_model) if args.timestamps else None

    out_dir = Path(args.output_dir).expanduser().resolve() if args.output_dir else input_path.parent
    prefix = args.prefix or input_path.stem

    work = tempfile.TemporaryDirectory(prefix="local-av-transcribe-")
    t_start = time.time()
    rc = 1
    mode = "timestamps" if args.timestamps else "plain"
    align_dtype = "none"
    audio_seconds = 0.0
    input_bytes = None
    monitor = resources.ResourceMonitor()
    disk_wave = None
    with monitor:
      try:
        if (args.realign or not args.timestamps) and not args.keep_audio:
            disk_wave = DiskWave(input_path, Path(work.name))
            wav, sr = disk_wave, SAMPLE_RATE
        else:
            wav, sr, _ = load_wav(input_path, Path(work.name), args.keep_audio)
        audio_seconds = len(wav) / sr
        input_bytes = input_path.stat().st_size
        log(f"[in] local file accepted, duration={audio_seconds:.1f}s sr={sr}", args.quiet)

        # Preflight runs BEFORE any model weight is loaded. Default = warn.
        forced = None if args.align_dtype == "auto" else args.align_dtype
        pre = resources.preflight(mode, audio_seconds, input_bytes,
                                  policy=args.resource_check, dtype=forced)
        if pre["block"]:
            log("[fatal] 资源预检（strict）判定内存不足，已中止；"
                "可用 MEDIA_RESOURCE_CHECK=warn 或关闭其他程序后重试", False)
            return 7
        align_dtype = pre["plan"]["dtype"]

        if args.realign:
            chunks_path = out_dir / f"{prefix}.chunks.json"
            if not chunks_path.is_file():
                raise SystemExit(
                    "ERROR: --realign needs an existing <prefix>.chunks.json in --output-dir. "
                    "Run a full transcription first.")
            try:
                records = json.loads(chunks_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError) as exc:
                raise SystemExit("ERROR: cannot read chunks.json: %s" % exc)
            if not isinstance(records, list) or not records:
                raise SystemExit("ERROR: chunks.json is empty; run a full transcription first.")
            device, asr_seconds = "skipped(realign)", 0.0
            log("[realign] ASR skipped, reused %d chunks" % len(records), args.quiet)
        else:
            records, device, asr_seconds = run_asr(wav, sr, args, asr_model, args.quiet)
        full_text = "".join(r["text"] for r in records)
        languages = [r["language"] for r in records if r.get("language")]
        language = max(set(languages), key=languages.count) if languages else "unknown"

        meta = {
            "audio_seconds": round(audio_seconds, 3),
            "sample_rate": sr,
            "chunks": len(records),
            "chunk_sec": args.chunk_sec,
            "transcript_chars": len(full_text),
            "language": language,
            "asr_backend": None if args.realign else args.backend,
            "asr_device": device,
            "asr_seconds": round(asr_seconds, 3),
            "realign": bool(args.realign),
            "wall_seconds": None,
            "errors": [],
        }

        words, cues, errors = [], [], []
        if args.timestamps:
            meta["align_dtype"] = align_dtype
            words, cues, errors, adjustments, align_seconds = run_align(
                wav, sr, records, args, aligner_model, args.quiet, align_dtype
            )
            meta["align_seconds"] = round(align_seconds, 3)
            meta["word_units"] = len(words)
            meta["cues"] = len(cues)
            meta["errors"] = errors
            meta["alignment_adjustments"] = adjustments
            overlaps = sum(1 for i in range(1, len(cues)) if cues[i][0] < cues[i - 1][1] - 0.001)
            meta["cue_overlaps"] = overlaps
            if cues:
                meta["first_cue"] = fmt_time(cues[0][0])
                meta["last_cue"] = fmt_time(cues[-1][1])

        meta["wall_seconds"] = round(time.time() - t_start, 3)
        write_outputs(out_dir, prefix, records, words, cues, args, meta, args.quiet)

        log(f"[done] chunks={len(records)} chars={len(full_text)} "
            f"units={len(words)} cues={len(cues)} errors={len(errors)} "
            f"overlaps={meta.get('cue_overlaps', 0)} wall={meta['wall_seconds']}s", args.quiet)
        if errors:
            log(f"[warn] aligner errors: {errors}", args.quiet)
            rc = 1
        else:
            rc = 0
            signed = write_success_receipt(
                args, out_dir, prefix,
                task_id=args.task_id, attempt_id=args.attempt_id,
                asset_id=args.asset_id, input_path=input_path,
                input_sha256=args.input_sha256,
                expected_sha256=args.expected_sha256,
                index=int(args.batch_index or 0))
            if args.task_id and not signed:
                rc = 1
      except (SystemExit, Exception) as exc:
        if not resources.is_memory_error(exc):
            raise
        rc = resources.EXIT_MODEL_MEMORY
        log("模型阶段内存分配失败。", False)
      finally:
        if disk_wave is not None:
            disk_wave.stream.close()
        if not args.keep_audio:
            work.cleanup()
        # Raw observation for later dynamic calibration by the Agent.
        # Contains ONLY aggregate metrics - no paths, filenames or text.
        snap = monitor.snapshot()
        resources.record(
            "job", mode=mode, dtype=align_dtype,
            duration_sec=round(audio_seconds, 2), input_bytes=input_bytes,
            rss_peak_bytes=snap.get("rss_peak_bytes"),
            available_start_bytes=snap.get("available_start_bytes"),
            available_min_bytes=snap.get("available_min_bytes"),
            wall_seconds=round(time.time() - t_start, 2),
            resource_constrained=(os.environ.get("MEDIA_RESOURCE_CONSTRAINED") == "1"
                                  or isinstance(snap.get("available_min_bytes"), int)
                                  and snap["available_min_bytes"] < 256 * resources.MIB),
            rc=rc, parallel=1, realign=bool(args.realign),
        )
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
