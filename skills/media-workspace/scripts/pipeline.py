#!/usr/bin/env python3
"""Orchestrator for 个人音视频工作台 (media-workspace skill).

Commands:
  init                       create the product root + default config.json
  add --video <path>         resolve ONE v3 job, generate / register, rebuild
  batch --videos <paths>     classify by lifecycle, then plan + execute
  rebuild                    regenerate the one player from manifest.json
  status                     print the workspace state
  remove --id <asset_id>     remove one material
  reset                      clear the material list

A pending version is generated in an ISOLATED `<reservation>/attempts/<id>/`
directory; the winning attempt is recorded by the completion proof and becomes
`current.artifacts.dir` at publish time.

Failure policy (P0 fix):
  Every child process is checked. A non-zero exit aborts the generation chain,
  its output is appended to run.log, and `add` returns a NON-ZERO code instead
  of silently registering an empty material. transcript + subtitle are the
  critical products; if they are missing the manifest stays untouched.

All paths come from config.json; nothing is hardcoded here.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import importlib.util
import json
import math
import os
import posixpath
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

import config
import discover
import manifest
import identity
import layout
import locks
import origins
import versions

HERE = Path(__file__).resolve().parent
PY = sys.executable
CRITICAL = ("transcript", "subtitle")
EXIT_GENERATE = 6
EXIT_REBUILD = 5
EXIT_RESOURCE = 7
EXIT_DOCTOR = 4
EXIT_BUSY = 8
EXIT_FORMAT = 9
_LOG_LOCK = threading.Lock()
_RESOURCES = None


class BatchResourceUnavailable(RuntimeError):
    """The saved precision no longer has enough memory to start the next stage."""


class ModelMemoryFailure(RuntimeError):
    """The inference worker exited with a confirmed allocation failure."""


def resources(cfg: dict):
    """Load media-transcribe/resources.py from its sibling skill (zero copy)."""
    global _RESOURCES
    if _RESOURCES is not None:
        return _RESOURCES
    p = config.skill_script(cfg["skills"]["transcribe"], "resources.py")
    if not p.is_file():
        return None
    spec = importlib.util.spec_from_file_location("media_resources", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _RESOURCES = mod
    return mod


def media_info(video: Path) -> tuple[float, int]:
    """Audio duration and source bytes, with container duration as a fallback."""
    duration = 0.0
    try:
        p = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=channels,duration:format=duration", "-of", "json", str(video)],
            capture_output=True, text=True, timeout=20, check=False)
        data = json.loads(p.stdout)
        # FFmpeg's automatic audio stream selection prefers the most channels.
        audio = max(data.get("streams", []), key=lambda stream: stream.get("channels") or 0, default={})
        for value in (audio.get("duration"), data.get("format", {}).get("duration")):
            try:
                seconds = float(value)
            except (ValueError, TypeError):
                continue
            if math.isfinite(seconds) and seconds > 0:
                duration = seconds
                break
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    try:
        size = int(video.stat().st_size)
    except OSError:
        size = 0
    return duration, size


def info(msg: str) -> None:
    print("[media-workspace] " + msg, flush=True)


def error(msg: str) -> None:
    print("ERROR: " + msg, file=sys.stderr, flush=True)


def warn(msg: str) -> None:
    print("WARN: " + msg, file=sys.stderr, flush=True)


def log_path(home: Path, cfg: dict) -> Path:
    return Path(home) / cfg["layout"]["log"]


_FILENAME_RE = re.compile(
    r"(?<![\w/\\])([A-Za-z0-9_\u4e00-\u9fa5.-]{1,120})"
    r"\.(?:txt|srt|vtt|md|json|html|mp4|mkv|mov|avi|wav|mp3|m4a|flac|log|js)\b",
    re.I)


def sanitize(text: str) -> str:
    """Strip absolute paths AND material filenames before persisting output.

    Child processes used to print `<stem>.srt` etc. into run.log, leaking
    real material names / IDs. Only aggregate numbers may reach the log.
    """
    text = re.sub(r"[A-Za-z]:[\\/][^\s\"',;)\]]*", "<path>", text)
    text = re.sub(r"/(?:Users|home|root|mnt)/[^\s\"',;)\]]*", "<path>", text)
    text = _FILENAME_RE.sub("<file>", text)
    text = re.sub(r"douyin-\d{8,}", "<id>", text)
    return text


def log(home: Path, cfg: dict, line: str) -> None:
    p = log_path(home, cfg)
    try:
        with _LOG_LOCK:
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
    except OSError:
        pass


def run_header(home: Path, cfg: dict, command: str) -> None:
    """Mark the start of one run so triage can find it in an append-only log.

    Deliberately contains NO stem / filename / path: run.log keeps the same
    sanitized, aggregate-only privacy contract as every other line.
    """
    from datetime import datetime
    stamp = datetime.now().astimezone().isoformat(timespec="seconds")
    log(home, cfg, "==== RUN %s %s ====" % (stamp, command))


def run_streamed(home: Path, cfg: dict, cmd: list[str], tag: str,
                 env: dict | None = None, cwd: Path | None = None, *, model_memory=False) -> bool:
    """Run a child process with LIVE output, append everything to run.log.

    Streaming (instead of capture_output=True) keeps a 20-minute ASR job from
    looking frozen. Returns False on any non-zero exit so the caller can abort
    the chain — this is the fix for the "success with empty products" bug.

    `cwd` keeps OpenVINO / IGC diagnostic files (e.g. kernel.errors.txt, which
    the GPU plugin drops into the CURRENT directory) out of the skill folder.
    """
    info("%s 开始 …" % tag)
    child_env = dict(env or os.environ)
    child_env.setdefault("PYTHONUTF8", "1")
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
            bufsize=1, env=child_env,
            cwd=str(cwd) if cwd else None)
    except OSError as exc:
        error("%s 无法启动：%s" % (tag, exc))
        log(home, cfg, "---- %s ----\nSPAWN FAILED: %s" % (tag, sanitize(str(exc))))
        return False

    captured: list[str] = []
    try:
        for line in proc.stdout or []:
            print(line, end="" if line.endswith("\n") else "\n", flush=True)
            captured.append(line)
        rc = proc.wait()
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            log(home, cfg, "---- %s ----\nINTERRUPTED: managed child stopped" % tag)
        if proc.stdout is not None:
            proc.stdout.close()
    body = "".join(captured)
    log(home, cfg, "---- %s (rc=%d) ----\n%s" % (tag, rc, sanitize(body).rstrip()))

    if rc != 0:
        error("%s 失败（退出码 %d）。完整输出见 %s 末尾。" %
              (tag, rc, log_path(home, cfg)))
        if model_memory and rc == resources(cfg).EXIT_MODEL_MEMORY:
            raise ModelMemoryFailure(tag)
        return False
    info("%s 完成" % tag)
    return True


def run_model_stage(home: Path, cfg: dict, cmd: list[str], tag: str, env: dict,
                    *, mode: str, dtype: str | None = None, retry=True) -> bool:
    res = resources(cfg)
    limit = 3 if retry else 1
    for attempt in range(1, limit + 1):
        try:
            return run_streamed(home, cfg, cmd, tag, env=env, cwd=home, model_memory=True)
        except ModelMemoryFailure:
            current = available_budget(res, res.probe())
            res.record("model_memory_failure", phase=mode, failures=attempt, available_bytes=current)
            if attempt >= limit:
                break
            time.sleep(1)
            if not admit_stage(cfg, mode, dtype):
                break
            env = {**env, "MEDIA_RESOURCE_CONSTRAINED": "1"}
    error("%s：运行中确认内存分配失败，已停止（失败 %d/%d 次，可用 %s）。"
          % (tag, attempt, limit, "未知" if current is None else "%.2f GiB" % (current / 2**30)))
    raise BatchResourceUnavailable(tag)


SNAPSHOT_META_NAME = "media-workspace-manifest-sha256"
_SNAPSHOT_RE = re.compile(
    r'<meta\s+name="%s"\s+content="([0-9a-f]{64})"\s*/?>' % SNAPSHOT_META_NAME,
    re.I)
# The player builder declares its EXTERNAL subtitle sidecar with two fixed
# meta tags. A matching snapshot alone cannot prove that the separately
# published JS file still exists; these tags make it verifiable.
SIDECAR_FILE_META = "media-workspace-subtitles-file"
SIDECAR_SHA_META = "media-workspace-subtitles-sha256"
_SIDECAR_SCRIPT_RE = re.compile(
    r'<script\s+[^>]*?src="(?:\./)?(subtitles(?:-[0-9a-f]{16})?\.js)"[^>]*>',
    re.I)
_SIDECAR_FILE_RE = re.compile(
    r'<meta\s+name="%s"\s+content="([A-Za-z0-9._-]+)"\s*/?>' % SIDECAR_FILE_META,
    re.I)
_SIDECAR_SHA_RE = re.compile(
    r'<meta\s+name="%s"\s+content="([0-9a-f]{64})"\s*/?>' % SIDECAR_SHA_META,
    re.I)


def manifest_digest(home: Path) -> str:
    """SHA-256 of the manifest bytes that a player build WOULD consume."""
    p = Path(home) / "manifest.json"
    raw = p.read_bytes() if p.is_file() else b""
    return hashlib.sha256(raw).hexdigest()


def entry_snapshot_digest(home: Path, cfg: dict) -> str | None:
    """The manifest snapshot the CURRENTLY PUBLISHED entry was built from."""
    p = Path(home) / cfg["layout"]["player"]
    if not p.is_file():
        return None
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = _SNAPSHOT_RE.search(text)
    return m.group(1) if m else None


def entry_sidecar_ok(home: Path, cfg: dict, text: str | None = None) -> bool:
    """Verify the EXTERNAL subtitle sidecar referenced by the published page.

    Inline pages (no <script src="subtitles-..."> and no declaration) need no
    file and are reported healthy. An external page must declare BOTH the
    filename and the SHA-256 of the payload, and the file on disk must match;
    a legacy external page that predates the declaration is treated as not
    verifiable so the caller rebuilds it once (zero model work).
    """
    p = Path(home) / cfg["layout"]["player"]
    if text is None:
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
    script = _SIDECAR_SCRIPT_RE.search(text)
    fmeta = _SIDECAR_FILE_RE.search(text)
    smeta = _SIDECAR_SHA_RE.search(text)
    if not script:
        # Inline / empty page: a stray declaration without a script is an
        # inconsistent page and must be rebuilt rather than trusted.
        return not (fmeta or smeta)
    if not (fmeta and smeta):
        return False
    name = fmeta.group(1)
    if name != script.group(1) or not _single_filename(name):
        return False
    f = p.parent / name
    if not f.is_file():
        return False
    try:
        digest = hashlib.sha256(f.read_bytes()).hexdigest()
    except OSError:
        return False
    return digest == smeta.group(1)


def _player_command(home: Path, cfg: dict) -> list[str] | None:
    align = config.skill_script(cfg["skills"]["align"], "make_player.py")
    tpl = align.parent.parent / "assets" / "player.html"
    out = Path(home) / cfg["layout"]["player"]
    if not align.is_file() or not tpl.is_file():
        error("缺少 media-align 的脚本或模板：%s" % align)
        return None
    # config.json is the single source of truth for page-size limits.
    kb = int(cfg["policy"].get("external_subtitle_threshold_kb", 512))
    cnt = int(cfg["policy"].get("external_subtitle_count", 5))
    return [PY, str(align), "--workspace", str(home),
            "--template", str(tpl), "--output", str(out),
            "--external-threshold", str(max(0, kb) * 1024),
            "--external-count", str(max(1, cnt))]


def _rebuild_under_lock(home: Path, cfg: dict) -> bool:
    """Player build with the caller ALREADY holding locks.root_lock(home)."""
    cmd = _player_command(home, cfg)
    return bool(cmd) and run_streamed(home, cfg, cmd,
                                      "media-align 重生成播放页")


def rebuild(home: Path, cfg: dict) -> bool:
    """Manual / explicit rebuild: FORCE a fresh build under the root lock."""
    if _player_command(home, cfg) is None:
        return False
    # Serialise the whole read-manifest -> write-page publish with every
    # manifest transaction. A later publish therefore always reads a NEWER
    # manifest, so an older snapshot can never overwrite a newer one.
    with locks.root_lock(home):
        return _rebuild_under_lock(home, cfg)


def ensure_player_current(home: Path, cfg: dict, *, force: bool = False) -> bool:
    """Make sure the published entry reflects the CURRENT manifest.

    One root lock covers check -> build -> re-check, so a concurrent manifest
    transaction cannot slip a newer snapshot between the two reads. A missing
    / stale / untagged entry, or one whose external subtitle sidecar is lost
    or damaged, is rebuilt with ZERO model work; an already current entry is
    left byte-for-byte untouched (idempotent batch reruns).
    """
    with locks.root_lock(home):
        expected = manifest_digest(home)
        if (not force and entry_snapshot_digest(home, cfg) == expected
                and entry_sidecar_ok(home, cfg)):
            return True
        if not _rebuild_under_lock(home, cfg):
            return False
        # Compare with a FRESH read: if anything updated the manifest while
        # the page was being built, the page's snapshot is already stale and
        # the next run must rebuild again instead of reporting success.
        return (entry_snapshot_digest(home, cfg) == manifest_digest(home)
                and entry_sidecar_ok(home, cfg))


def announce_runtime(cfg: dict, seconds: float, pl: dict) -> None:
    """Warn about long synchronous jobs before blocking the terminal."""
    if seconds <= 0:
        return
    minutes = seconds / 60.0
    threshold = float(cfg["policy"].get("long_video_minutes", 10))
    if minutes < threshold:
        return
    timing = pl.get("runtime_observed")
    if timing or has_runtime_baseline(pl):
        rate = (timing["realtime_factor"] if timing else
                float(cfg["policy"].get("asr_minutes_per_hour", 30)) / 60.0)
        est = minutes * rate
        info("长视频 %.1f 分钟：本机离线转写 + 字级对齐预计约 %.0f–%.0f 分钟。" %
             (minutes, est * 0.8, est * 1.3))
    else:
        info("长视频 %.1f 分钟，当前后端的耗时以实际进度为准。" % minutes)
    info("该命令会同步等待完成并实时打印进度；建议由 Agent 以后台任务运行，"
         "或先单独转写再 add（见 workflow.md「稳妥工作流」）。")


def announce_dtype_risk(home: Path, cfg: dict, seconds: float, pl: dict) -> None:
    """Warn before running with an explicitly selected BF16 precision."""
    info("")
    info("本次按指定精度使用 BF16 对齐。")
    if seconds > 0 and has_runtime_baseline(pl):
        info("   · 预计端到端约 %.0f–%.0f 分钟（约 1.8–2.4× 实时，显著慢于 FP32）。" %
             (seconds * 1.8 / 60.0, seconds * 2.4 / 60.0))
    info("   · 规划会同时考虑模型和音频时长，BF16 对齐在部分 CPU 上耗时较长。")
    info("   · 建议先关闭占内存的程序再跑；或设 MEDIA_ALIGN_DTYPE=fp32 强制 FP32。")
    info("   · 若已经跑完想补救：realign --align-dtype fp32（跳过 ASR，只重算字幕）。")
    info("")
    log(home, cfg, "PREFLIGHT bf16 warning=shown duration_sec=%.2f" % max(0.0, seconds))


def effective_dtype(home: Path, cfg: dict, job: dict) -> str | None:
    """Read the ACTUAL aligner precision from the version's OWN meta.json.

    v3 only: the path comes from current.artifacts / job.artifact_dir, never
    from a top-level `dir` mirror.
    """
    p = identity.job_product(home, cfg, job, "meta")
    if not p.is_file():
        return None
    try:
        v = json.loads(p.read_text(encoding="utf-8")).get("align_dtype")
        return v if isinstance(v, str) else None
    except (json.JSONDecodeError, OSError, AttributeError):
        return None


def dtype_notice(home: Path, cfg: dict, dtype: str | None,
                 duration: float, ran_asr: bool) -> None:
    """Surface the BF16 downgrade at the END, where a human will actually see it."""
    if not ran_asr or not dtype:
        return
    if dtype != "bf16":
        info("实际字级对齐精度：%s。" % dtype.upper())
        log(home, cfg, "DTYPE %s notice=ok" % dtype)
        return
    info("")
    info("实际字级对齐精度：BF16。耗时以当前机器和素材的实测为准。")
    info("   · 重跑：关闭占内存程序后重跑同一条命令；或设 MEDIA_ALIGN_DTYPE=fp32 强制 FP32。")
    info("   · 只想换精度、不想重跑 ASR：用 realign --align-dtype fp32（跳过 ASR）。")
    info("")
    log(home, cfg, "DTYPE bf16 notice=shown duration_sec=%.2f" % max(0.0, duration))


def generate_missing(home: Path, cfg: dict, video: Path,
                     entry: dict, missing: list[str],
                     dtype: str | None = None,
                     job: dict | None = None, *, batch_budget_checked: bool = False) -> tuple[dict, list[str], bool]:
    """Generate missing products. Returns (entry, missing, ok). v3 job only."""
    stem = job["artifact_prefix"]
    mdir = Path(home) / job["artifact_dir"]
    mdir.mkdir(parents=True, exist_ok=True)

    def rediscover():
        return discover.for_job(home, cfg, job)

    # Remember the caller's REQUEST. `rediscover()` below recomputes what is
    # still absent on disk and must not silently cancel a requested full
    # regeneration of the reading/outline stage for a new pending version.
    requested = list(missing)
    required = versions.required_products(job)
    need_asr = any(k in requested for k in required)
    if need_asr:
        transcribe = config.skill_script(cfg["skills"]["transcribe"], "transcribe.py")
        if not transcribe.is_file():
            error("找不到 media-transcribe/transcribe.py：%s" % transcribe)
            return entry, missing, False
        py = config.transcribe_python()
        if not py:
            error("未找到离线转写环境（~/.openvino/venv/asr-cu）。"
                  "请先运行 media-model-setup/scripts/setup_models.py prepare。")
            return entry, missing, False

        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["LOCAL_AV_PYTHON"] = py
        env[config.ENV_HOME] = str(home)  # P0: keep resource-log.jsonl beside products
        gen_input = Path(job["generation_input"])
        cmd = [py, str(transcribe), "--input", str(gen_input),
               "--output-dir", str(mdir), "--prefix", stem,
               "--chunk-sec", str(cfg["policy"]["chunk_sec"]),
               "--max-new-tokens", str(cfg["policy"]["max_new_tokens"])]
        if not job.get("asr_only"):
            cmd.append("--timestamps")
        # The child must return an EXPLICIT success receipt bound to THIS
        # task / attempt / input digest / output dir. Without it a child that
        # wrote TXT/SRT and then crashed must never be treated as successful.
        bound = bool(job.get("task_id") and job.get("result_dir"))
        if bound:
            cmd += ["--result-dir", str(job["result_dir"]),
                    "--task-id", str(job["task_id"]),
                    "--attempt-id", str(job.get("attempt_id") or ""),
                    "--asset-id", str(job.get("asset_id") or ""),
                    "--input-sha256", identity.sha256_file(gen_input),
                    "--expected-sha256", str(job.get("expected_sha256") or ""),
                    "--batch-index", str(int(job.get("batch_index") or 0))]
        if dtype in ("fp32", "bf16"):
            cmd += ["--align-dtype", dtype]
        if batch_budget_checked:
            cmd += ["--resource-check", "off"]
        # All arguments above are absolute, so the child can safely run with
        # cwd=<product root>: GPU diagnostic files land in the workspace, not
        # in the skill source directory (where they would pollute the package).
        try:
            ok = run_model_stage(home, cfg, cmd, "media-transcribe 离线转写", env,
                                 mode="plain" if job.get("asr_only") else "timestamps",
                                 dtype=dtype, retry=bool(job.get("asr_only")))
        except BatchResourceUnavailable:
            job["resource_failed"] = True
            ok = False
        if not ok:
            return entry, missing, False
        if bound:
            receipt = versions.verify_receipt(home, cfg, job)
            if not receipt["confirmed"]:
                error("转写子进程没有给出与本次任务/尝试匹配的成功回执：%s；"
                      "拒绝把现存文件当作成功，上一版保持可播。" % receipt["reason"])
                return entry, missing, False
            # IMMUTABLE baseline: keep the receipt's critical-product hashes
            # on the job from here through reading/outline rendering, signing
            # and the final commit. Post-processing can add derived products,
            # but it can NEVER re-sign a changed TXT/SRT as "just generated".
            job["receipt"] = receipt["receipt"]

        # Post-condition: neither a zero exit code nor file existence alone
        # is proof of products; the bound receipt above is the success gate.
        entry, missing = rediscover()
        still = [k for k in required if k in missing]
        if still:
            error("转写子进程返回 0，但关键产物仍缺失：%s" % ", ".join(still))
            return entry, missing, False

    need_reading = any(k in requested for k in ("outline", "reading"))
    transcript = mdir / config.named(cfg, "transcript", stem)
    if need_reading and transcript.is_file():
        outline = mdir / config.named(cfg, "outline", stem)
        reading = mdir / config.named(cfg, "reading", stem)
        quick = config.skill_script(cfg["skills"]["reading"], "quick_outline.py")
        render = config.skill_script(cfg["skills"]["reading"], "render.py")
        chunks = mdir / config.named(cfg, "chunks", stem)
        if not outline.is_file() and quick.is_file():
            cmd = [PY, str(quick), "--transcript", str(transcript),
                   "--output", str(outline)]
            if chunks.is_file():
                cmd += ["--chunks", str(chunks)]
            if not run_streamed(home, cfg, cmd, "media-reading 规则版大纲"):
                return entry, missing, False
            info("阅读版使用规则版大纲（仅占位，按分块机械分段）；如需高质量精读，"
                 "请由 Agent 通读逐字稿撰写语义大纲，再用 read --id … --outline … 发布。")
        if render.is_file() and outline.is_file():
            cmd = [PY, str(render), "--transcript", str(transcript),
                   "--outline", str(outline), "--output", str(reading)]
            if chunks.is_file():
                cmd += ["--chunks", str(chunks)]
            meta = mdir / config.named(cfg, "meta", stem)
            if meta.is_file():
                cmd += ["--meta", str(meta)]
            if not run_streamed(home, cfg, cmd, "media-reading 渲染阅读版"):
                return entry, missing, False
    entry, missing = rediscover()
    return entry, missing, True


def new_generation_job(home: Path, cfg: dict, job: dict, *,
                       result_dir: str, batch_index: int = 0,
                       user_outline: bytes | None = None) -> dict:
    """ONE fresh isolated attempt + a unique bound task receipt identity.

    Used by add / batch / realign / retries alike, so every real generation
    (including a repair of a published version) writes to its OWN directory
    and must return its OWN explicit success receipt before publishing.
    """
    aj = versions.begin_attempt(home, cfg, job, user_outline=user_outline)
    aj["task_id"] = uuid.uuid4().hex[:16]
    aj["batch_index"] = int(batch_index)
    aj["result_dir"] = result_dir
    return aj


def _batch_one(home: Path, cfg: dict, video: Path,
               dtype: str | None = None, job: dict | None = None,
               *, asr_done: bool = False) -> dict:
    """Generate ONE attempt's products inside its OWN isolated directory.

    `asr_done` means the serial single-process batch already transcribed into
    this attempt dir: only the derived reading/outline stage is still needed,
    so ASR is NEVER dispatched a second time. Signing happens ONLY here (the
    generator) and ONLY for a pending version; the commit gate is read-only.
    """
    if job is None:
        return {"ok": False, "error": "缺少已解析的 v3 作业",
                "missing": list(CRITICAL), "critical": list(CRITICAL)}
    gen_input = Path(job["generation_input"])
    pre = versions.assess(home, cfg, job, require_marker=False)
    entry, _ = discover.for_job(home, cfg, job)
    missing = [k for k, v in pre["products"].items() if not v["present"]]
    if asr_done:
        # The serial child already wrote the critical products. Never ask for
        # them again; keep only genuinely absent DERIVED products.
        missing = [k for k in missing if k not in CRITICAL]
    elif not pre["ok"] or job["needs_publish"]:
        # A pending version (or a failed/invalid product set) is generated
        # WHOLESALE: transcript, subtitle AND the derived outline/reading all
        # come from THIS attempt's own TXT. Nothing is reused from a previous
        # attempt, because the attempt dir itself is new.
        missing = list(dict.fromkeys(list(missing) + list(cfg["naming"])))
    elif not missing:
        return {"ok": True, "skipped": True, "missing": [], "status": pre}

    ok = True
    if missing:
        try:
            entry, missing, ok = generate_missing(home, cfg, gen_input, entry,
                                                  missing, dtype, job, batch_budget_checked=True)
        except Exception as exc:
            return {"ok": False, "error": repr(exc), "missing": list(CRITICAL),
                    "critical": list(CRITICAL), "status": pre}
    final = versions.assess(home, cfg, job, require_marker=False)
    if job["needs_publish"] and final["ok"] and ok:
        # The GENERATOR signs once. The commit path only verifies; it never
        # rewrites this marker with whatever files happen to be on disk.
        try:
            versions.sign_completion(home, cfg, job, final)
        except RuntimeError as exc:
            return {"ok": False, "skipped": False, "missing": list(CRITICAL),
                    "critical": list(CRITICAL), "status": final,
                    "error": "签发失败：%s" % exc}
    critical = [k for k in CRITICAL
                if not final["products"].get(k, {}).get("present")]
    return {"ok": bool(ok and final["ok"]), "skipped": False,
            "missing": [k for k, v in final["products"].items()
                        if not v["present"]],
            "critical": critical, "status": final,
            "error": "; ".join(final["reasons"]) if not final["ok"] else ""}


def _execute_task(home: Path, cfg: dict, video: Path, dtype: str | None,
                  task: dict, *, pre_results: dict | None = None) -> dict:
    """Execute STRICTLY according to `classify_tasks()`'s decision (P1).

    Lifecycle states: complete (no write), pending_ready (verify + publish),
    reading_only (re-render), register_only (register), needs_model (ASR).
    ONLY `needs_model` may dispatch ASR. Each result carries the EFFECTIVE
    job (bound to the winning attempt dir) that the commit phase must use.
    """
    kind, job = task["kind"], task["job"]
    if kind == "complete":
        return {"ok": True, "skipped": True, "missing": [], "kind": kind,
                "job": job}
    if kind == "pending_ready":
        proved = versions.proof_job(home, cfg, job)
        if proved is None:
            return {"ok": False, "kind": kind, "error":
                    "待发布版本的有效完成证明在计划与执行之间失效；上一版保持可播",
                    "missing": [], "critical": [], "job": job}
        final = versions.assess(home, cfg, proved, require_marker=True)
        if not final["ok"]:
            return {"ok": False, "kind": kind, "error":
                    "；".join(final["reasons"]), "missing": [],
                    "critical": [], "job": proved}
        return {"ok": True, "skipped": True, "missing": [], "kind": kind,
                "status": final, "job": proved}
    if kind == "register_only":
        return {"ok": True, "skipped": True, "missing": [], "kind": kind,
                "job": task.get("generation_job") or job}
    if kind == "reading_only":
        entry, _ = discover.for_job(home, cfg, job)
        try:
            entry, missing, ok = generate_missing(
                home, cfg, Path(job["generation_input"]), entry,
                ["outline", "reading"], None, job)
        except Exception as exc:
            return {"ok": False, "error": repr(exc), "missing": [],
                    "critical": [], "kind": kind, "job": job}
        final = versions.assess(home, cfg, job, require_marker=False)
        return {"ok": bool(ok and final["critical_ok"]), "skipped": False,
                "missing": [k for k, v in final["products"].items()
                            if not v["present"]],
                "critical": [], "kind": kind, "status": final, "job": job}
    gen_job = task.get("generation_job") or job
    rec = (pre_results or {}).get(identity.canonical(video))
    if rec is None:
        # No serial pre-batch: this task runs its OWN full generation, whose
        # bound success receipt is verified inside generate_missing().
        r = _batch_one(home, cfg, video, dtype, gen_job, asr_done=False)
    elif rec.get("confirmed"):
        # An explicit, task+attempt-bound success receipt. Only the derived
        # reading stage remains; ASR is never dispatched a second time. The
        # receipt's product hashes stay attached to the job as an immutable
        # baseline for signing and for the final commit gate.
        gen_job["receipt"] = rec.get("receipt")
        r = _batch_one(home, cfg, video, dtype, gen_job, asr_done=True)
    elif rec.get("checkpoint_route"):
        status = versions.assess(home, cfg, gen_job, require_marker=False)
        products_ready = (status["critical_ok"] and
                          status["reasons"] == [status["receipt_note"]])
        reason = rec["reason"]
        if not products_ready:
            problems = [why for why in status["reasons"] if why != status["receipt_note"]]
            reason = "；".join([reason, *problems])
        return {"ok": False, "kind": kind, "job": gen_job,
                "failure_stage": "receipt" if products_ready else "generation",
                "error": reason}
    else:
        # Unconfirmed: DO NOT consume the half-written attempt. Retry in a
        # FRESH isolated directory with a NEW task id, so neither the stale
        # products nor any old receipt can be mistaken for success.
        try:
            retry = new_generation_job(
                home, cfg, task["job"],
                result_dir=task.get("result_dir") or "",
                batch_index=int(task["job"].get("batch_index") or 0))
        except (OSError, RuntimeError) as exc:
            return {"ok": False, "kind": kind,
                    "error": "无法创建重试尝试目录：%s" % exc,
                    "missing": list(CRITICAL), "critical": list(CRITICAL),
                    "job": gen_job}
        info("串行回执未确认（%s）：该素材改用独立重试目录 %s（attempt=%s）。"
             % (rec.get("reason") or "缺失", retry["artifact_dir"],
                retry["attempt_id"]))
        r = _batch_one(home, cfg, video, dtype, retry, asr_done=False)
        r["job"] = retry
    r["kind"] = kind
    r.setdefault("job", gen_job)
    return r


def _plan_for(home: Path, cfg: dict, videos: list[Path], jobs: int | None = None):
    res = resources(cfg)
    if res is None:
        error("缺少 media-transcribe/scripts/resources.py")
        return None
    infos = [media_info(v) for v in videos]
    max_dur = max([d for d, _ in infos] or [0.0])
    max_size = max([s for _, s in infos] or [0])
    p = res.probe()
    pl = res.plan(p, "timestamps", max_dur, max_size, jobs or len(videos))
    metrics = [{"duration_sec": round(d, 2), "input_bytes": s} for d, s in infos]
    return res, p, pl, max_dur, max_size, metrics


def cmd_plan(home: Path, cfg: dict, videos: list[Path], jobs: int | None) -> int:
    got = _plan_for(home, cfg, videos, jobs)
    if got is None:
        return 2
    res, p, pl, _, _, metrics = got
    for item in metrics:
        item["capacity"] = res.video_capacity(home, pl, item["input_bytes"], item["duration_sec"])
    print(json.dumps({"probe": p, "plan": pl, "materials": metrics},
                     ensure_ascii=False, indent=2))
    return 0


def has_runtime_baseline(pl: dict) -> bool:
    return pl.get("asr_backend") == "openvino" and bool(pl.get("has_openvino_gpu"))


def budget_source_label(pl: dict) -> str:
    source = pl.get("per_job_source")
    if source == "observed":
        samples = (pl.get("observed") or {}).get("samples")
        return "本机同后端实测（%d 次）" % samples if samples else "本机同后端实测"
    return {"staged_provisional": "分阶段规划预算",
            "dual_gpu": "双 GPU 同时驻留规划预算",
            "provisional": "初始规划预算",
            "baseline": "静态基准"}.get(source, "已记录的预算")


def alignment_expectation(res, events: list[dict], duration: float, backend: str, dtype: str) -> dict:
    sample = res.observed_alignment(events, duration, backend, dtype)
    if sample is None:
        startup, rate = (70.0, .08) if backend == "openvino-genai" else (
            5.0, 1.95 if dtype == "bf16" else .225)
    else:
        startup, rate = sample["startup_seconds"], sample["realtime_factor"]
    count = sample["samples"] if sample else 0
    observed_range = sample["observed_range_seconds"] if sample else None
    evidence = "development_reference"
    if count:
        evidence = "limited_samples" if count < 3 else "multiple_samples"
    return {"seconds": round(startup + rate * duration, 1),
            "startup_seconds": round(startup, 1),
            "samples": count,
            "source": "local_history" if count else "development_reference",
            "sample_evidence": evidence,
            "observed_range_seconds": [round(value, 1) for value in observed_range] if observed_range else None}


def batch_expectation(cfg: dict, pl: dict, metrics: list[dict],
                      n: int, count: int, *, align_eta: dict | None = None) -> dict:
    """Forecast serial/parallel execution BEFORE the batch starts.

    Rates come from measured end-to-end runs (FP32 ~0.5x realtime via
    asr_minutes_per_hour, BF16 ~2.1x realtime). This is expectation setting
    only: it never changes the memory budget or the parallel decision, which
    stay owned by resources.plan().
    """
    fp32_rate = float(cfg["policy"].get("asr_minutes_per_hour", 30)) / 60.0
    bf16_rate = float(cfg["policy"].get("bf16_realtime_factor", 2.1))
    dtype = pl["dtype"]
    timing = pl.get("runtime_observed")
    rate = (timing["realtime_factor"] if timing else
            (bf16_rate if dtype == "bf16" else fp32_rate) if has_runtime_baseline(pl) else None)
    durations = sorted((float(m.get("duration_sec") or 0) for m in metrics),
                       reverse=True)
    total_dur = sum(durations)
    phase_samples = pl.get("runtime_phases", {})
    # Development range across short-material checks and the normal user
    # runs. Use it for orientation until a comparable local sample exists.
    asr_range = (.2, .4) if has_runtime_baseline(pl) else (.5, 1.0)
    align_range = (.15, .30) if dtype == "fp32" else (1.2, 2.7)
    defaults = {"asr": asr_range, "align": align_range}
    phase_eta, phase_ranges, phase_sources = {}, {}, {}
    for phase, sample in phase_samples.items():
        low, high = defaults[phase]
        phase_sources[phase] = "local_history" if sample else "development_reference"
        phase_eta[phase] = round(total_dur * (sample["realtime_factor"] if sample else (low + high) / 2), 1) if total_dur else None
        if not sample and total_dur:
            phase_ranges[phase] = [round(total_dur * low, 1), round(total_dur * high, 1)]
    if align_eta is not None and "align" in phase_eta and total_dur:
        phase_eta["align"] = align_eta["seconds"]
        phase_sources["align"] = align_eta["source"]
        phase_ranges.pop("align", None)
    # A rolling queue is bounded by its LONGEST lane, not total/n. This keeps
    # long/short mixes and a single tail job from looking too optimistic.
    lanes = [0.0] * max(1, n)
    for d in durations:
        lanes[lanes.index(min(lanes))] += d
    lane_max = max(lanes) if lanes else 0.0
    # Timed worker processes spend time starting Python and loading the
    # runtime before recording per-material durations. Staged runs start two
    # workers; short clips make this fixed cost particularly visible.
    if align_eta is not None:
        # The staged alignment estimate already covers its own startup.
        startup_range = (15.0, 40.0) if pl.get("asr_backend") == "transformers" else (12.0, 25.0)
    elif pl.get("asr_backend") == "transformers":
        startup_range = (30.0, 60.0) if pl.get("load_mode") == "staged" else (20.0, 45.0)
    elif pl.get("load_mode") == "staged":
        startup_range = (20.0, 45.0)
    else:
        startup = float(cfg["policy"].get("model_load_seconds", 8))
        startup_range = (startup, startup)
    load_overhead = sum(startup_range) / 2
    if phase_samples and total_dur:
        est_total = sum(phase_eta.values()) + load_overhead
        rate = (est_total - load_overhead) / total_dur
        local_phases = sum(value == "local_history" for value in phase_sources.values())
        source = ("local_history" if local_phases == len(phase_sources) else
                  "mixed" if local_phases else "development_reference")
        estimate_range = [sum(phase_ranges.get(key, [seconds, seconds])[i]
                              for key, seconds in phase_eta.items()) + startup_range[i] for i in (0, 1)]
    else:
        source = "local_history" if timing else "development_reference"
        rate_range = (rate, rate)
        if rate is None and pl.get("asr_backend") == "transformers":
            rate_range = (asr_range[0] + align_range[0], asr_range[1] + align_range[1])
            rate = sum(rate_range) / 2
        est_total = lane_max * rate + load_overhead if rate is not None and lane_max > 0 else None
        estimate_range = [lane_max * bound + startup for bound, startup in zip(rate_range, startup_range)] if est_total is not None else None
    batches = max(1, (count + n - 1) // n)
    per_job = pl.get("per_job_bytes") or 0
    usable = pl.get("usable_bytes")
    gap = None
    if (pl.get("asr_backend") == "openvino" and not pl.get("alignment")
            and pl.get("load_mode") != "staged" and n == 1 and count >= 2
            and usable is not None and per_job
            and int(pl.get("cpu_parallel") or 1) >= 2):
        d = 2 * per_job - usable
        if 0 < d <= per_job:
            gap = d
    return {
        "parallel": n, "batches": batches, "serial": n == 1,
        "dtype": dtype, "rate_realtime": round(rate, 2) if rate is not None else None,
        "total_duration_sec": round(total_dur, 2),
        "estimated_total_seconds": round(est_total, 1) if est_total is not None else None,
        "estimated_total_minutes": round(est_total / 60.0, 1) if est_total is not None else None,
        "estimated_phase_seconds": phase_eta,
        "estimated_phase_ranges_seconds": phase_ranges,
        "estimated_total_range_seconds": [round(value, 1) for value in estimate_range] if estimate_range else None,
        "estimate_source": source if est_total is not None else None,
        "estimate_scope": "model_worker_single_pass_includes_startup_excludes_wait_retries_postprocessing",
        "phase_estimate_sources": phase_sources,
        "alignment_estimate": align_eta,
        "startup_reference_range_seconds": list(startup_range) if est_total is not None else None,
        "startup_estimate_source": "development_reference" if est_total is not None else None,
        "runtime_observed_samples": timing["samples"] if timing else None,
        "lane_max_seconds": round(lane_max, 1),
        "load_overhead_seconds": load_overhead if rate is not None else None,
        "queue": "rolling",
        "per_job_source": pl.get("per_job_source"),
        "observed_samples": (pl.get("observed") or {}).get("samples"),
        "extra_memory_for_two_bytes": gap,
    }


def batch_transcribe_reuse(home: Path, cfg: dict, tasks: list[dict],
                           dtype: str | None = None,
                           result_dir: str = "", plan: dict | None = None,
                           fallback: dict | None = None, timing: dict | None = None) -> tuple[bool, dict]:
    """Serial batch with one shared process, or one process per stage.

    Uses the SAME classification as the executor. Every item carries its own
    task id / attempt id / asset id / input digest / output dir; the child must
    atomically write ONE bound success receipt per FINISHED item. Parent accepts
    NO other evidence: a child that wrote TXT/SRT and then crashed (or a stub
    that only left parseable files behind) is UNCONFIRMED and cannot publish.
    """
    pending, seen = [], set()
    for i, t in enumerate(tasks, 1):
        if t["kind"] != "needs_model":
            continue
        job = t.get("generation_job") or t.get("job")
        if not job:
            continue
        mdir = Path(home) / job["artifact_dir"]
        key = (str(job["generation_input"]), str(mdir), job["artifact_prefix"])
        if key in seen:
            continue
        seen.add(key)
        pending.append({"index": i,
                        "duration_sec": t.get("duration_sec", 0),
                        "task_id": str(job.get("task_id") or ""),
                        "attempt_id": str(job.get("attempt_id") or ""),
                        "asset_id": str(job.get("asset_id") or ""),
                        "input_sha256": identity.sha256_file(
                            Path(job["generation_input"])),
                        "expected_sha256": str(job.get("expected_sha256") or ""),
                        "input": str(job["generation_input"]),
                        "output_dir": str(mdir),
                        "prefix": job["artifact_prefix"]})
    if not pending:
        info("本批无需模型推理：跳过预批转写，按分类结果收尾。")
        return True, {}
    if any(not it["task_id"] or not it["attempt_id"] for it in pending) \
            or not result_dir:
        error("串行任务缺少任务 ID / 独立尝试 / 回执目录，拒绝派发")
        return False, {}

    transcribe = config.skill_script(cfg["skills"]["transcribe"], "transcribe.py")
    if not transcribe.is_file():
        error("找不到 media-transcribe/transcribe.py：%s" % transcribe)
        return False, {}
    py = config.transcribe_python() or (plan or {}).get("alignment", {}).get("python")
    if not py:
        error("未找到离线转写环境（~/.openvino/venv/asr-cu）。"
              "请先运行 media-model-setup/scripts/setup_models.py prepare。")
        return False, {}

    cache = Path(home) / cfg["layout"]["cache"]
    cache.mkdir(parents=True, exist_ok=True)
    # One unique file per run: two concurrent batches must never share a name.
    nonce = os.urandom(4).hex()
    bf = cache / (".batch-%d-%s.json" % (os.getpid(), nonce))
    bf.write_text(json.dumps(pending, ensure_ascii=False), encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["LOCAL_AV_PYTHON"] = py
    env[config.ENV_HOME] = str(home)
    # Relative batch/result paths: the child runs with cwd=<product root>, so
    # no absolute path ever reaches stdout / run.log.
    cmd = [py, str(transcribe), "--batch-file", config.rel(bf, home),
           "--result-dir", config.rel(Path(home) / result_dir, home),
           "--timestamps", "--resource-check", "off",
           "--chunk-sec", str(cfg["policy"]["chunk_sec"]),
           "--max-new-tokens", str(cfg["policy"]["max_new_tokens"])]
    # The parent decides precision ONCE from a fresh snapshot; children must
    # not re-select dtype from their own instantaneous memory reading.
    if dtype in ("fp32", "bf16"):
        cmd += ["--align-dtype", dtype]
    res = resources(cfg)
    plan = plan or res.select_batch_route(res.batch_routes(res.probe(), 0, None, 1), "together", dtype or "auto")
    timing = timing if timing is not None else {}
    timing.update(worker_seconds=0.0, admission_seconds=0.0, memory_failures=0, resource_failed=False)
    env["MEDIA_BATCH_RUN_ID"] = timing.get("run_id", nonce)
    phase_names = {"both": "批量转写和对齐（同时加载）", "asr": "分阶段转写（ASR）", "align": "分阶段对齐"}

    def renew_incomplete():
        receipts = versions.collect_receipts(home, cfg, tasks, result_dir)
        remaining = []
        for item in pending:
            task = tasks[item["index"] - 1]
            if receipts.get(identity.canonical(task["video"]), {}).get("confirmed"):
                continue
            job = new_generation_job(home, cfg, task["job"], result_dir=result_dir, batch_index=item["index"])
            task["generation_job"] = job
            item.update(task_id=job["task_id"], attempt_id=job["attempt_id"],
                        output_dir=str(home / job["artifact_dir"]))
            remaining.append(item)
        pending[:] = remaining
        bf.write_text(json.dumps(pending, ensure_ascii=False), encoding="utf-8")

    def launch(phase: str):
        label = phase_names[phase]
        budget = plan["phases"][phase]
        trial = plan.get("trial_phases", {}).get(phase)
        snapshot = res.probe()
        started = time.monotonic()
        admitted = wait_batch_budget(res, budget, label, snapshot, trial_min=trial,
                                     run_id=env["MEDIA_BATCH_RUN_ID"])
        timing["admission_seconds"] += time.monotonic() - started
        if not admitted:
            raise BatchResourceUnavailable(label)
        if not pending:
            return True
        worker_env = dict(env)
        available = available_budget(res, res.probe())
        if timing["memory_failures"] or available is None or available < budget:
            worker_env["MEDIA_RESOURCE_CONSTRAINED"] = "1"
        extra = []
        if phase != "both" or fallback or plan.get("alignment"):
            extra = ["--batch-stage", phase, "--checkpoint-dir", str(cache / "staged-asr")]
        worker = cmd
        if phase in ("align", "both") and plan.get("alignment"):
            alignment = plan["alignment"]
            worker = [alignment["python"], *cmd[1:], "--genai-align-model", alignment["model"]]
            log(home, cfg, "ALIGNMENT route=openvino-genai device=%s dtype=fp16" % alignment["device"])
            worker_env["LOCAL_AV_PYTHON"] = alignment["python"]
        elif phase == "asr" and plan.get("asr_python"):
            worker = [plan["asr_python"], *cmd[1:]]
            worker_env["LOCAL_AV_PYTHON"] = plan["asr_python"]
        started = time.monotonic()
        try:
            return run_streamed(home, cfg, [*worker, *extra], "media-transcribe " + label,
                                env=worker_env, cwd=home, model_memory=True)
        finally:
            timing["worker_seconds"] += time.monotonic() - started

    phase = "asr" if plan["load_mode"] == "staged" else "both"

    def switch_to_staged(reason: str) -> None:
        nonlocal plan, phase
        plan, phase = fallback, "asr"
        timing["staged_fallback_reason"] = reason
        estimate = timing.get("fallback_estimated_seconds")
        if estimate is not None:
            info("分阶段路线的整批转写与对齐参考%s，含模型初始化。资源等待、重试与精读另计。"
                 % stage_eta_text(estimate))

    current = available_budget(res, res.probe())
    if (phase == "both" and fallback and current is not None
            and res.batch_route_min_bytes(fallback) <= current < plan["phases"]["both"]):
        info("当前资源不足以同时加载，按计划允许的方式改用同精度分阶段处理。")
        switch_to_staged("memory_pressure")
    child_ok = False
    asr_ok = True
    try:
        while True:
            try:
                success = launch(phase)
            except ModelMemoryFailure:
                timing["memory_failures"] += 1
                failures = timing["memory_failures"]
                res.record("model_memory_failure", phase=phase, failures=failures,
                           available_bytes=available_budget(res, res.probe()), run_id=env["MEDIA_BATCH_RUN_ID"])
                if failures >= 3:
                    raise BatchResourceUnavailable(phase_names[phase]) from None
                warn("%s内存分配失败（%d/3）。进程已退出，复查资源并复用已完成产物。"
                     % (phase_names[phase], failures))
                if phase in ("both", "align"):
                    renew_incomplete()
                    if not pending:
                        child_ok = asr_ok
                        break
                if phase == "both" and fallback:
                    info("改用同精度分阶段处理，复用已保存的转写分块。")
                    switch_to_staged("model_memory_failure")
                if phase == "align" and plan.get("cpu_alignment_fallback"):
                    plan = plan["cpu_alignment_fallback"]
                    warn("GPU 对齐内存分配失败，未确认的素材将复用转写分块，由 CPU 对齐。")
                time.sleep(1)
                continue
            if phase == "both" and not success and fallback and plan.get("staged_genai_fallback"):
                renew_incomplete()
                if pending:
                    warn("双 GPU 同时驻留未完成，按计划改用双 GPU 分阶段处理未确认项。")
                    switch_to_staged("combined_worker_failure")
                    continue
                child_ok = True
                break
            if phase == "asr":
                asr_ok, phase = success, "align"
                continue
            if phase == "align" and not success and plan.get("cpu_alignment_fallback"):
                renew_incomplete()
                if pending:
                    plan = plan["cpu_alignment_fallback"]
                    warn("GPU 对齐未完成，未确认的素材将复用转写分块，由 CPU 对齐。")
                    continue
            child_ok = success and asr_ok
            break
    except (BatchResourceUnavailable, OSError, RuntimeError) as exc:
        timing["resource_failed"] = isinstance(exc, BatchResourceUnavailable)
        if timing["resource_failed"] and timing["memory_failures"]:
            current = available_budget(res, res.probe())
            error("%s：运行中确认内存分配失败，已停止（失败 %d/3 次，可用 %s）；已保存的回执与 ASR 分块可续用。"
                  % (exc, timing["memory_failures"], "未知" if current is None else "%.2f GiB" % (current / 2**30)))
        elif not timing["resource_failed"]:
            error("批处理准备失败：%s" % exc)
    finally:
        bf.unlink(missing_ok=True)
    timing.update(executed_load_mode=plan["load_mode"], executed_per_job_bytes=plan["per_job_bytes"],
                  executed_budget_source=plan["per_job_source"],
                  executed_alignment_backend="openvino-genai" if plan.get("alignment") else "pytorch")
    checkpoint_route = (plan["load_mode"] == "staged" or plan.get("alignment")
                        or timing["resource_failed"] or timing["memory_failures"])
    # ONLY explicit, bound, per-item success receipts count. There is NO
    # fallback that infers success from files left on disk: a failed child
    # must leave its items unconfirmed so they can retry in a fresh attempt.
    results = versions.collect_receipts(home, cfg, tasks, result_dir)
    if checkpoint_route:
        for result in results.values():
            result["checkpoint_route"] = True
    unconfirmed = [r["reason"] for r in results.values()
                   if not r["confirmed"]]
    if unconfirmed and not checkpoint_route:
        warn("串行转写有 %d 条缺少有效成功回执（%s）；这些素材不会发布，"
             "将进入新的独立尝试目录重试。" %
             (len(unconfirmed), unconfirmed[0]))
    return child_ok, results


def classify_tasks(home: Path, cfg: dict, videos: list[Path],
                   classified: list[dict] | None = None) -> list[dict]:
    """Resolve ONE job per input; add / batch / realign all consume it.

    The preflight classifier's match result is passed STRAIGHT into the
    unified resolver. A hit on a pending version can no longer be lost and
    turned into a brand-new material (or, worse, a visible-version job whose
    results get published to the pending revision).
    """
    data = manifest.load(home)
    by_path = {}
    for it in classified or []:
        by_path[identity.canonical(it["video"])] = it
    out = []
    for v in videos:
        v = Path(v).resolve()
        item = by_path.get(identity.canonical(v))
        job = identity.resolve_asset_job(home, cfg, v, data=data,
                                         classified=item)
        if not job["ok"]:
            out.append({"video": v, "kind": "error", "error": job["error"],
                        "job": None, "asset_id": "", "digest": "",
                        "revision": 1, "existing": None})
            continue
        job["original_path"] = (item or {}).get("original_path", v)
        if job["source_digest"] != job["expected_sha256"]:
            out.append({"video": v, "kind": "error",
                        "error": "输入内容与目标版本摘要不一致，拒绝派发",
                        "job": None, "asset_id": job["asset_id"],
                        "digest": job["source_digest"],
                        "revision": job["target_revision"], "existing": None})
            continue
        if job["needs_publish"]:
            # LIFECYCLE FIRST. A pending version with a STRICTLY VALID and
            # fully matched completion proof is READY TO PUBLISH: it must be
            # committed with ZERO model starts, never reported as "complete".
            # A pending version WITHOUT such a proof ALWAYS needs generation;
            # it can never fall into reading_only / register_only / complete,
            # because those paths do not switch the visible revision.
            proved = versions.proof_job(home, cfg, job)
            if proved is not None:
                status = versions.assess(home, cfg, proved,
                                         require_marker=True)
                if status["ok"]:
                    job = proved
                    kind = "pending_ready"
                    missing = []
                else:
                    status = versions.assess(home, cfg, job,
                                             require_marker=False)
                    kind = "needs_model"
                    missing = [k for k, s in status["products"].items()
                               if not s["present"]]
            else:
                status = versions.assess(home, cfg, job,
                                         require_marker=False)
                kind = "needs_model"
                missing = [k for k, s in status["products"].items()
                           if not s["present"]]
        elif job["existing"] is None:
            # Brand-new registration: STRICT generation check. It can NEVER
            # be "complete" -- a new material must still be written once.
            status = versions.assess(home, cfg, job, require_marker=False)
            missing = [k for k, s in status["products"].items()
                       if not s["present"]]
            kind = ("needs_model" if not status["ok"] else "register_only")
        elif layout.subtitle_pending(job["existing"]["current"]):
            out.append({"video": v, "kind": "error",
                        "error": "该素材已有逐字稿。使用 complete --id %s 补做字幕和精读，复用已有转写。"
                                 % job["asset_id"]})
            continue
        else:
            # Already-published / imported data: playability only. Missing
            # meta.ok, a completion marker or a historical input digest are
            # provenance facts and must NOT trigger a re-transcription.
            status = versions.verify_published(home, cfg, job["existing"])
            missing = [k for k, s in status["products"].items()
                       if not s["present"]]
            bad = not status["playable"]
            if bad:
                kind = "needs_model"
            elif any(k in missing for k in ("outline", "reading")):
                kind = "reading_only"
            elif missing:
                kind = "register_only"
            else:
                kind = "complete"
        out.append({
            "video": v, "kind": kind, "job": job,
            "existing": job["existing"],
            "digest": job["source_digest"],
            "asset_id": job["asset_id"],
            "revision": job["target_revision"],
            "status": status,
        })
    return out


def stage_eta_text(seconds: float | None) -> str:
    if seconds is None:
        return "同阶段样本不足"
    return "约 %.0f 秒" % seconds if seconds < 60 else "约 %.1f 分钟" % (seconds / 60)


def print_execution_brief(pl: dict, exp: dict, n: int, pending_n: int) -> None:
    """One shared wording for the CLI, dry-run JSON and the expert prompt."""
    if not pending_n:
        return
    g = 2**30
    per = (pl.get("per_job_bytes") or 0) / g
    usable = (pl.get("usable_bytes") or 0) / g
    eta = exp["estimated_total_minutes"]
    if exp["serial"]:
        wording = ("ASR 转完整批并退出后，再由一个独立进程使用 %s / %s / %s 对齐整批" %
                   (exp["alignment_backend"], exp["alignment_device"], exp["alignment_dtype"].upper())
                   if pl.get("load_mode") == "staged" else "一个进程复用 ASR 与对齐模型逐条运行")
        info("本次计划串行处理：%s。本批单路内存规划 %.2f GiB。" % (wording, per))
        if pl.get("load_mode") == "staged":
            parts = exp["estimated_phase_seconds"]
            info("分阶段预算：转写 %.2f GiB（%s），对齐 %.2f GiB（%s）。"
                 % (pl["phases"]["asr"] / g, stage_eta_text(parts["asr"]),
                    pl["phases"]["align"] / g, stage_eta_text(parts["align"])))
        if eta is not None:
            bounds = exp["estimated_total_range_seconds"]
            estimate = ("%s至%s" % tuple(map(stage_eta_text, bounds))
                        if bounds and bounds[0] != bounds[1]
                        else stage_eta_text(exp["estimated_total_seconds"]))
            info("预计模型子进程耗时%s，含启动、转写和对齐。等待、重试、排版和播放页重建另计。" % estimate)
        return
    total = n * per
    info("本次 %d 条待转写，计划同时处理 %d 条。每路独立加载模型，%s 每路参考约 "
         "%.2f GiB；%d 路合计约 %.2f GiB，受约束可用约 %.2f GiB，"
         "估算余量约 %.2f GiB。" %
         (pending_n, n, exp["dtype"].upper(), per, n, total, usable,
          usable - total))
    if pending_n > n:
        first = "、".join("第 %d 条" % i for i in range(1, n + 1))
        info("先启动 %s，其余 %d 条等首个空位（滚动队列）。" %
             (first, pending_n - n))
        more = min(pending_n, n + 1)
        if more * per > usable:
            info("%d 路参考约 %.2f GiB，超过当前预算约 %.2f GiB。" %
                 (more, more * per, more * per - usable))
    if eta is not None:
        info("预计耗时范围仅覆盖转写和字幕对齐（约 %.1f 分钟，按最长队列估算）。" % eta)


def outline_display_label(home: Path, job: dict, title: str | None) -> str | None:
    """Suggest a display name only for a label still showing its opaque original filename."""
    title = " ".join((title or "").split())
    if not title or title.startswith("音视频转写稿 · 整理阅读"):
        return None
    fallback = job["label"]
    opaque = re.compile(
            r"(?:douyin|tiktok|img|dsc|vid|video|audio|recording)[-_ ]*\d{4,}"
            r"|\d{4,}|[a-f0-9]{32}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}|source",
            re.IGNORECASE)
    if not opaque.fullmatch(Path(fallback).stem) or opaque.fullmatch(Path(title).stem):
        return None
    existing = job["existing"]
    if existing is None:
        original = job.get("original_path") or job["video"]
    else:
        if existing.get("label_locked"):
            return None
        try:
            origin = origins.lookup(home, existing)["current"] or {}
        except (OSError, ValueError):
            return None
        original = origin.get("original_path")
    if not original or Path(original).name != fallback:
        return None
    return title if len(title) <= 48 else title[:47].rstrip() + "…"


def commit_entry(home: Path, cfg: dict, job: dict | None, entry: dict, *,
                 media: dict | None = None, label: str | None = None,
                 allow_label: bool = False, outline_title: str | None = None) -> tuple[bool, str, dict | None]:
    """ONE final gate shared by add / batch / realign.

    Verifies the managed media, runs the SAME structured completion check as
    the planner and generator, writes a per-version completion marker, builds
    a COMPLETE `current` description and commits it conditionally. Returns the
    ACTUAL saved entry so callers never fabricate one (and hit a KeyError just
    before rebuilding the player).
    """
    try:
        if job is None:
            return True, "ok", manifest.upsert(home, entry)
        if media is None:
            media = (dict(job["media"]) if job["media"] else
                     identity.ingest_media(
                         home, job["generation_input"], cfg,
                         job["asset_id"], job["target_revision"],
                         job["expected_sha256"],
                         copy_only=bool(job["needs_publish"])))
        media = dict(media)
        media["revision"] = int(job["target_revision"])
        if not media.get("path"):
            return False, "托管媒体路径为空，拒绝发布", None
        state = manifest.media_state(home, media)
        if state == "missing":
            return False, "托管媒体文件失联，拒绝发布", None
        if state == "changed":
            return False, "托管媒体内容已变（可能是原地编辑了硬链接源文件），拒绝发布", None

        imported = bool(job["explicit_import"])
        previous = (job["existing"] or {}).get("current") if job["existing"] else None
        if job.get("asr_only"):
            status = versions.assess(home, cfg, job, require_marker=False)
            if not status["ok"] or status["products"]["subtitle"]["present"]:
                return False, "纯转写校验未通过：" + "；".join(status["reasons"]), None
            provenance = "generated"
        elif job["needs_publish"]:
            # READ-ONLY commit gate. The generator already signed the marker;
            # writing it here would launder any post-signing product edit.
            # `assess` re-hashes every product and compares with the signature.
            status = versions.assess(home, cfg, job, require_marker=True)
            if not status["ok"]:
                return False, ("完成标记/产物校验未通过：" +
                               "；".join(status["reasons"])), None
            provenance = "generated"
        elif imported:
            # Explicit first-time import of already-generated products: only
            # files / format / media facts, never a fake generation provenance.
            status = versions.assess(home, cfg, job, require_marker=False)
            if not (status["critical_ok"]
                    and status["formats"]["subtitle"]["valid"]
                    and status["digest_ok"]):
                return False, "导入产物校验未通过：" + "；".join(
                    status["reasons"]), None
            provenance = "imported"
        elif previous is not None:
            # Normal update of an already-published / imported entry. A missing
            # meta.ok, completion marker or historical input digest is a
            # provenance fact, NOT a playability failure (P1). Keep provenance.
            status = versions.assess(home, cfg, job, require_marker=False)
            if not (status["critical_ok"]
                    and status["formats"]["subtitle"]["valid"]
                    and status["digest_ok"]):
                return False, "发布产物校验未通过：" + "；".join(
                    status["reasons"]), None
            provenance = "generated"
        else:
            status = versions.assess(home, cfg, job, require_marker=False)
            if not status["ok"]:
                return False, "完成性校验未通过：" + "；".join(status["reasons"]), None
            provenance = "generated"

        # ONE gate for every generated path (new material, visible repair,
        # pending publish, realign). A receipt-bound job must still match the
        # ORIGINAL receipt hashes at the very last step; intermediate scans
        # and a freshly re-signed marker can never replace that baseline.
        if str(status.get("receipt_state") or "not_required") not in (
                "matched", "not_required"):
            return False, ("最终提交拒绝：" +
                           str(status.get("receipt_note") or "缺少成功回执基线")), None

        if job["asset_id"]:
            entry["asset_id"] = job["asset_id"]
        if previous is None and not media.get("origin_id"):
            media["origin_id"] = origins.record(
                home, job["asset_id"], job.get("original_path") or job["video"], media)
        current = versions.build_current(
            home, cfg, job, entry, media, status, label=label,
            provenance=provenance,
            # A newly published version MUST carry THIS run's provenance;
            # only a normal update of an existing version keeps the old one.
            previous=(previous if not job["needs_publish"] and
                      (not previous or not layout.subtitle_pending(previous) or job.get("asr_only")) else None))
        automatic = None if allow_label else outline_display_label(home, job, outline_title)
        auto_label_from = job["label"] if automatic is not None else None
        requested_label = label if allow_label else automatic
        manifest.apply_current(entry, current, label=requested_label, expected_label=auto_label_from)
        result = {"current": current, "label": requested_label, "auto_label_from": auto_label_from}
        if job["needs_publish"]:
            return manifest.publish_revision(
                home, job["lookup_key"], job["expected_revision"], result)
        saved, why = manifest.upsert_checked(
            home, entry,
            key=job["lookup_key"] if job["existing"] else None,
            expected_revision=job["expected_revision"] if job["existing"] else None,
            allow_label=allow_label, expected_current=previous, auto_label_from=auto_label_from)
        return saved is not None, why, saved
    except manifest.CorruptManifestError as exc:
        return False, str(exc), None
    except (ValueError, locks.LockTimeout) as exc:
        return False, "本机素材来源记录无法写入：%s" % exc, None
    except (RuntimeError, OSError) as exc:
        return False, "媒体入库失败：%s" % exc, None


def retain_unpublished_attempt(home: Path, cfg: dict, job: dict | None) -> None:
    """Keep failed first registrations out of the active materials directory."""
    if not job or job.get("existing") is not None or job.get("needs_publish"):
        return
    asset_id = job.get("asset_id") or ""
    if job.get("target_revision") != 1 or not re.fullmatch(r"[0-9a-f]{32}", asset_id):
        return
    base = Path(home).resolve()
    materials = (base / cfg["layout"]["materials"]).resolve()
    cache = (base / cfg["layout"]["cache"]).resolve()
    source = materials / asset_id
    attempt = (base / job["artifact_dir"]).resolve()
    if (not materials.is_relative_to(base) or not cache.is_relative_to(base)
            or not attempt.is_relative_to(source) or not attempt.is_dir()):
        return
    archive = cache / "failed-materials" / asset_id
    try:
        with locks.root_lock(home):
            # A commit which finished before the error must stay playable.
            data = manifest.load_for_write(home)
            if any(row["asset_id"] == asset_id for row in data["materials"]):
                return
            if (source.resolve() != source or archive.resolve() != archive
                    or archive.exists()):
                raise OSError("归档路径已存在或指向其他位置")
            archive.parent.mkdir(parents=True, exist_ok=True)
            os.replace(source, archive)
    except (OSError, manifest.CorruptManifestError, locks.LockTimeout) as exc:
        warn("未登记产物仍保留在 %s，未能移入诊断目录（%s）。"
             % (config.rel(attempt, base), exc))
        return
    retained = archive / attempt.relative_to(source)
    warn("未登记产物已保留在 %s。若逐字稿与字幕齐全且校验通过，"
         "可用 add --video <原素材> --artifacts-dir \"%s\" "
         "--artifacts-prefix %s 零模型导入。导入后核对精读页；"
         "有可辨认语音时，继续按原文生成并发布语义精读。"
         % (config.rel(retained, base), config.rel(retained, base),
            job["artifact_prefix"]))


def available_budget(res, snapshot: dict) -> int | None:
    available = res.usable_bytes(snapshot)
    reserve = res.plan(snapshot, "plain", 0, None)["scheduling_reserve_bytes"]
    return max(0, available - reserve) if available is not None else None


def wait_batch_budget(res, required: int, phase: str, snapshot: dict | None = None,
                      *, trial_min: int | None = None, run_id: str | None = None) -> bool:
    snapshot = snapshot if snapshot is not None else res.probe()
    for attempt in range(4):
        available = available_budget(res, snapshot)
        if available is not None and available >= required:
            return True
        trial_ok = trial_min is not None and available is not None and available >= trial_min
        if trial_ok and attempt:
            warn("%s：可用 %.2f GiB 接近阶段实测参考，允许单路试跑；正常规划 %.2f GiB，实际耗时可能更长。"
                 % (phase, available / 2**30, required / 2**30))
            return True
        threshold = required if trial_min is None else trial_min
        gap = ("可用 %.2f GiB，%s门槛 %.2f GiB" %
               (available / 2**30, "试跑" if trial_min is not None else "规划", threshold / 2**30)
               if available is not None else "无法确认可用内存")
        if attempt < 3:
            wait = 1 if trial_ok else 5
            warn("%s：%s。%d 秒后复查（%d/3）。" % (phase, gap, wait, attempt + 1))
            time.sleep(wait)
            snapshot = res.probe()
    error("%s：%s。请关闭暂时不用的应用或稍后重试原计划。" % (phase, gap))
    res.record("admission_failed", phase=phase, budget_bytes=required,
               trial_min_bytes=trial_min, available_bytes=available, retries=3, run_id=run_id)
    return False


def bf16_tradeoff(res, routes: list[dict], selected: dict, load_mode: str) -> dict:
    candidates = [route for route in routes if load_mode in ("auto", route["load_mode"])]
    fp32_routes = [route for route in candidates if route["dtype"] == "fp32"]
    fp32 = min(route["per_job_bytes"] for route in fp32_routes)
    fp32_trial = min(res.batch_route_min_bytes(route) for route in fp32_routes)
    bf16 = min((route for route in candidates if route["dtype"] == "bf16"),
               key=lambda route: route["per_job_bytes"])
    budget = selected["budget_bytes"]
    saving = fp32 - bf16["per_job_bytes"]
    speed = res.bf16_speed_comparison(selected if selected["dtype"] == "bf16" else bf16, routes)
    if speed:
        speed["confidence"] = "local_estimate" if speed["source"] == "local_history" else "small_sample_reference"
    return {"minimum_fp32_budget_bytes": fp32,
            "minimum_fp32_trial_budget_bytes": fp32_trial,
            "minimum_bf16_budget_bytes": bf16["per_job_bytes"],
            "saving_bytes": saving, "fallback_fits": (
                saving > 0 and budget is not None and bf16["per_job_bytes"] <= budget < fp32_trial),
            "fallback_load_mode": bf16["load_mode"], "speed": speed}


def bf16_warning(comparison: dict | None) -> str:
    if comparison is None:
        return "BF16 对齐可能明显变慢；缺少可比实测，当前无法给出倍数。"
    scope = "对齐耗时" if comparison["scope"] == "alignment" else "整批耗时"
    reference = "本机同路线历史估算" if comparison["source"] == "local_history" else "Windows CPU 短素材对照"
    batch = "，该整批耗时为 FP32 的约 %.1f 倍" % comparison["batch_ratio"] if "batch_ratio" in comparison else ""
    return "BF16 %s约为 FP32 的 %.1f 倍（%s%s）。实际耗时随素材与硬件变化。" % (
        scope, comparison["ratio"], reference, batch)


def select_batch_asr(cfg: dict, res, snapshot: dict, duration: float,
                     size: int, jobs: int, load_mode: str, dtype: str,
                     saved: dict | None, initial: dict, total_duration: float) -> tuple[dict, str]:
    """Keep explicit settings and saved plans ahead of automatic GPU selection."""
    backend_env, device_env = "MEDIA_ASR_BACKEND", "MEDIA_ASR_DEVICE"
    if any(os.environ.get(name, "").strip() for name in (backend_env, device_env)):
        return initial, "显式设置"
    if saved is not None:
        route = saved["identity"]
        if route["backend"] not in ("transformers", "openvino") or route["device"] not in ("auto", "cpu", "gpu"):
            raise ValueError("已保存计划的转写路线无效")
        os.environ.update({backend_env: route["backend"], device_env: route["device"]})
        return res.plan(snapshot, "timestamps", duration, size, jobs), "已保存计划"
    rejected = []
    eligible = []
    for backend in ("transformers", "openvino"):
        report, _ = check_model_setup(cfg, "--only", "all", "--backend", backend, "--device", "gpu")
        ready = report.get("ready") is True
        if not ready and backend == "openvino":
            ready = bool(probe_genai_route(cfg, together=True).get("ready"))
        if not ready:
            rejected.append(f"{backend} GPU 未就绪")
            continue
        previous = {name: os.environ.get(name) for name in (backend_env, device_env)}
        os.environ.update({backend_env: backend, device_env: "gpu"})
        try:
            routes = res.batch_routes(snapshot, duration, size, jobs)
            candidate = res.select_batch_route(routes, load_mode, dtype)
            cpu_stage = res.select_batch_route(routes, "staged", candidate["dtype"])
            try:
                candidate = genai_alignment_route(cfg, res, candidate, cpu_stage, total_duration,
                                                  load_mode, dtype, None)
            except ValueError as exc:
                rejected.append(f"{backend} GPU：{exc}")
                continue
        finally:
            for name, value in previous.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        available, required = candidate["budget_bytes"], res.batch_route_min_bytes(candidate)
        if available is None:
            rejected.append(f"{backend} GPU 的可用内存未知")
            continue
        if available < required:
            rejected.append(f"{backend} GPU 单路需 {required / 2**30:.2f} GiB，可用 {available / 2**30:.2f} GiB")
            continue
        eligible.append(candidate)
    if not eligible:
        return initial, "；".join(rejected)
    preferred = [route for route in eligible if route.get("staged_genai_fallback")]
    preferred = preferred or [route for route in eligible if route.get("alignment")]
    preferred = preferred or [route for route in eligible if route["load_mode"] == "together"] or eligible
    if all(route.get("runtime_observed") for route in preferred):
        selected = min(preferred, key=lambda route: route["runtime_observed"]["realtime_factor"])
    else:
        selected = preferred[0]
    os.environ.update({backend_env: selected["asr_backend"], device_env: "gpu"})
    return selected, ("GPU 已就绪，转写及对齐分别检查内存"
                      if selected["load_mode"] == "staged" else "GPU 已就绪且单路内存足够")


def check_model_setup(cfg: dict, *options: str) -> tuple[dict, str]:
    setup = config.skill_script("media-model-setup", "setup_models.py")
    if not setup.is_file():
        return {}, "请安装同级 Skill media-model-setup"
    try:
        checked = subprocess.run([PY, "-B", "-X", "utf8", str(setup), "check", *options, "--json"],
                                 capture_output=True, encoding="utf-8", errors="replace", timeout=55)
        if checked.returncode in (0, 4):
            result = json.loads(checked.stdout)
            if isinstance(result, dict):
                return result, ""
        return {}, checked.stderr.strip() or "模型检查执行失败"
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {}, f"模型检查失败：{exc}"


def probe_genai_route(cfg: dict, *, together: bool) -> dict:
    script = config.skill_script(cfg["skills"]["transcribe"], "genai_align.py")
    scope = ["--only", "aligner"]
    if together:
        scope = ["--only", "all", "--backend", "openvino", "--device", "gpu", "--load-mode", "together"]
    result, problem = check_model_setup(cfg, *scope, "--alignment-backend", "openvino-genai",
                                        "--alignment-script", str(script))
    alignment = result.get("alignment")
    if isinstance(alignment, dict):
        return {**alignment, "ready": result.get("ready") is True and alignment.get("ready") is True}
    if problem:
        return {"error": problem}
    return {}


def genai_alignment_route(cfg: dict, res, route: dict, cpu_staged: dict, duration: float,
                          load_mode: str, dtype: str, saved: dict | None) -> dict:
    preference = os.environ.get("MEDIA_ALIGN_BACKEND", "auto").strip().lower() or "auto"
    if preference not in ("auto", "cpu", "openvino-genai"):
        raise ValueError("MEDIA_ALIGN_BACKEND 必须是 auto、cpu 或 openvino-genai")
    locked = saved is not None
    requested = saved.get("alignment_backend") if locked else preference
    if locked and requested not in (None, "cpu", "openvino-genai"):
        raise ValueError("执行计划的对齐后端无效")
    if requested in (None, "cpu"):
        return {**route, "alignment_reason": "沿用已保存的 CPU 对齐计划" if locked else "显式选择 CPU 对齐"}
    explicit = requested == "openvino-genai"
    compatible = (route["asr_backend"], route["asr_device_preference"]) == ("openvino", "gpu")
    if dtype != "auto" or route["dtype"] != "fp32" or load_mode == "together" and not compatible:
        if explicit:
            raise ValueError("GenAI GPU 对齐需要默认精度；同时驻留还需要 OpenVINO GPU 转写")
        return {**route, "alignment_reason": "当前加载方式或精度设置使用 PyTorch CPU 对齐"}
    events = res.recent_events()
    cpu_eta = alignment_expectation(res, events, duration, "pytorch", "fp32")
    gpu_eta = alignment_expectation(res, events, duration, "openvino-genai", "fp16")
    staged_extra = 20 if route["load_mode"] == "together" else 0
    comparison = {"cpu": cpu_eta, "gpu": gpu_eta, "extra_for_switch_to_staged_seconds": staged_extra}
    route = {**route, "alignment_comparison": comparison}
    available = cpu_staged["budget_bytes"]
    peaks = [entry["rss_peak_bytes"] for entry in events
             if entry.get("event") == "batch_peak" and entry.get("stage") == "both"
             and entry.get("alignment_backend") == "openvino-genai" and entry.get("both_models_resident")
             and entry.get("asr_backend") == "openvino" and entry.get("asr_device_preference") == "gpu"
             and entry.get("rc") == 0 and type(entry.get("rss_peak_bytes")) is int]
    combined_reference = max(7 * 2**30, max(peaks, default=0))
    combined_budget = combined_reference + (combined_reference + 19) // 20  # 5% headroom
    combined = (compatible and load_mode != "staged" and
                (locked or available is not None and available >= combined_budget))
    both_check = probe_genai_route(cfg, together=True) if compatible else {}
    combined = combined and bool(both_check.get("ready"))
    if not combined and load_mode == "together":
        reason = ("双 GPU 同时驻留的环境未就绪" if not both_check.get("ready")
                  else f"双 GPU 同时驻留规划需 {combined_budget / 2**30:.2f} GiB，当前预算不足")
        if explicit:
            raise ValueError(reason)
        return {**route, "alignment_reason": reason + "，当前同时加载使用 CPU 对齐"}
    if not combined and not explicit and not both_check.get("ready") and gpu_eta["seconds"] + staged_extra >= cpu_eta["seconds"]:
        return {**route, "alignment_reason": "计入初始化和分阶段开销后，GPU 对齐预计没有优势"}
    check = both_check if both_check.get("ready") else probe_genai_route(cfg, together=False)
    if not check.get("ready"):
        reason = check.get("error") or "无法完成核显对齐自检，请检查 media-model-setup"
        if explicit:
            raise ValueError("GenAI GPU 对齐未就绪：" + reason)
        return {**route, "alignment_reason": reason}
    device = check["device"]
    samples = [entry["rss_peak_bytes"] for entry in events
               if entry.get("event") == "batch_peak" and entry.get("stage") == "align"
               and entry.get("alignment_backend") == "openvino-genai" and entry.get("aligner_device") == device
               and entry.get("rc") == 0 and type(entry.get("rss_peak_bytes")) is int]
    required = max(4 * 2**30, max(samples) + res.STAGED_MEMORY_MARGIN_BYTES if samples else 0)
    phases = {**cpu_staged["phases"], "align": required}
    trials = {**cpu_staged["trial_phases"], "align": required}
    if not locked and (available is None or available < max(trials.values())):
        if explicit:
            raise ValueError("当前内存无法满足 GenAI GPU 分阶段计划")
        return {**route, "alignment_reason": "当前内存无法满足 GPU 对齐的分阶段试跑预算"}
    peak_budget = max(phases.values())
    staged = {**cpu_staged, "phases": phases, "trial_phases": trials, "per_job_bytes": peak_budget,
            "memory_status": res.memory_status(available, peak_budget),
            "headroom_bytes": available - peak_budget if available is not None else None,
            "insufficient_for_one": available is not None and available < peak_budget,
            "memory_parallel": int(available >= peak_budget) if available is not None else None,
            "alignment_reason": "沿用已保存的 GPU 对齐计划" if locked else
                                "显式选择 GPU 对齐" if explicit else "计入初始化后预计整批更快，分阶段资源可用",
            "phase_memory": {**cpu_staged["phase_memory"], "align": {
                "budget_bytes": required, "observed_peak_bytes": max(samples, default=None),
                "source": "observed_with_headroom" if samples else "planning_floor"}},
            "alignment": {**check, "estimated_seconds": gpu_eta["seconds"]},
            "alignment_estimate": gpu_eta, "alignment_comparison": comparison,
            "asr_python": both_check["python"] if both_check.get("ready") else None,
            "cpu_alignment_fallback": cpu_staged}
    if not combined:
        return staged
    return {**staged, "load_mode": "together", "phases": {"both": combined_budget},
            "trial_phases": {"both": combined_budget}, "phase_memory": {"both": {
                "budget_bytes": combined_budget, "observed_peak_bytes": max(peaks, default=None),
                "source": "observed_with_headroom" if peaks and max(peaks) >= 7 * 2**30 else "planning_floor"}},
            "per_job_bytes": combined_budget, "per_job_source": "dual_gpu",
            "memory_status": res.memory_status(available, combined_budget),
            "headroom_bytes": available - combined_budget if available is not None else None,
            "insufficient_for_one": available is not None and available < combined_budget,
            "memory_parallel": int(available >= combined_budget) if available is not None else None,
            "staged_genai_fallback": staged, "stream_audio": True,
            "alignment_reason": "核显两套模型可同时驻留，单进程逐条完成转写和 FP16 对齐"}


def cmd_batch(home: Path, cfg: dict, videos: list[Path],
              parallel: int | None, dry_run: bool,
              classified: list[dict] | None = None, *, load_mode: str = "auto",
              dtype: str = "auto", saved: dict | None = None) -> int:
    tasks = classify_tasks(home, cfg, videos, classified)
    for t in tasks:
        if t["kind"] == "error":
            error(t["error"])
    if any(t["kind"] == "error" for t in tasks):
        return 2
    task_by_video = {t["video"]: t for t in tasks}
    pending = [t["video"] for t in tasks if t["kind"] == "needs_model"]
    pending_n = len(pending)
    # Resource estimation counts ONLY model jobs; reading-only / register-only
    # inputs must not inflate the memory budget.
    got = _plan_for(home, cfg, pending or videos)
    if got is None:
        return 2
    res, p, pl, max_dur, max_size, metrics = got
    total_duration = sum(row["duration_sec"] for row in metrics)
    asr_reason = ""
    try:
        if pending_n or saved is not None:
            pl, asr_reason = select_batch_asr(cfg, res, p, max_dur, max_size,
                                             max(1, pending_n), load_mode, dtype, saved, pl, total_duration)
    except (OSError, TypeError, AttributeError, KeyError, ValueError) as exc:
        error("无法选择批处理转写路线：%s" % exc)
        return 2
    durations = {video: item["duration_sec"] for video, item in zip(pending, metrics)}
    for task in tasks:
        task["duration_sec"] = durations.get(task["video"], 0.0)
    routes = res.batch_routes(p, max_dur, max_size, max(1, pending_n))
    allow_fallback = load_mode == "auto"
    batch_identity = {"home": str(home), "inputs": [item["digest"] for item in classified]
                      if classified is not None else [identity.sha256_file(v) for v in videos],
                      "backend": pl["asr_backend"], "device": pl["asr_device_preference"],
                      "chunk_sec": cfg["policy"]["chunk_sec"], "max_new_tokens": cfg["policy"]["max_new_tokens"],
                      "reserve_bytes": pl["scheduling_reserve_bytes"]}
    try:
        if saved is not None:
            if saved["identity"] != batch_identity or saved["schema"] != 1:
                raise ValueError("计划的工作台、输入内容或设置已变化，请重新 dry-run")
            pl = res.select_batch_route(routes, saved["load_mode"], saved["dtype"])
        else:
            pl = res.select_batch_route(routes, load_mode, dtype)
        if pending_n:
            stage = res.select_batch_route(routes, "staged", pl["dtype"])
            pl = genai_alignment_route(cfg, res, pl, stage, total_duration,
                                       saved["load_mode"] if saved is not None else load_mode, dtype, saved)
        if saved is not None:
            if saved["load_mode"] != pl["load_mode"]:
                raise ValueError("保存的加载方式与对齐路线不一致")
            if (type(saved["parallel"]) is not int or not 1 <= saved["parallel"] <= min(len(videos), pl["cpu_parallel"], pl["accelerator_parallel"])
                    or (pl["load_mode"] == "staged" or pl.get("alignment")) and saved["parallel"] != 1
                    or type(saved["per_job_bytes"]) is not int or saved["per_job_bytes"] <= 0
                    or not isinstance(saved["phases"], dict) or saved["phases"].keys() != pl["phases"].keys()
                    or any(type(value) is not int or value <= 0 for value in saved["phases"].values())
                    or max(saved["phases"].values()) != saved["per_job_bytes"]):
                raise ValueError("计划预算已失效，请重新 dry-run")
            pl["per_job_bytes"] = saved["per_job_bytes"]
            pl["phases"] = saved["phases"]
            trials = saved.get("trial_phases")
            if trials is not None:
                if (not isinstance(trials, dict) or trials.keys() != pl.get("trial_phases", {}).keys()
                        or any(type(value) is not int or not 0 < value <= pl["phases"][phase]
                               for phase, value in trials.items())):
                    raise ValueError("试跑门槛有误，请重新 dry-run")
                pl["trial_phases"] = trials
            elif pl.get("trial_phases"):
                pl["trial_phases"] = {key: min(value, pl["phases"][key])
                                      for key, value in pl["trial_phases"].items()}
            allow_fallback = saved.get("allow_staged_fallback") is True
    except (OSError, TypeError, KeyError, ValueError) as exc:
        error("无法使用批处理计划：%s" % exc)
        return 2
    cap = max(1, int(pl["suggested_parallel"]))
    requested = int(parallel) if parallel is not None else None
    # --parallel N is a USER REQUESTED CEILING, never an override.
    n = (max(1, min(requested, cap, max(1, pending_n)))
         if requested is not None else max(1, min(cap, max(1, pending_n))))
    if pending_n == 0:
        n = 1
    elif saved is not None:
        n = min(saved["parallel"], pending_n)
    fallback = pl.get("staged_genai_fallback") or next((route for route in routes if route["load_mode"] == "staged"
                                                       and route["dtype"] == pl["dtype"]), None)
    fallback = fallback if (allow_fallback and n == 1 and pl["load_mode"] == "together") else None
    downgrade = ""
    if requested is not None and requested > n:
        downgrade = ("用户请求 --parallel %d，按待转写 %d 条与资源上限 %d 路"
                     "降档为 %d" % (requested, pending_n, cap, n))
    alignment = pl.get("alignment")
    cpu_eta = None
    if pending_n and (fallback and not fallback.get("alignment") or pl["load_mode"] == "staged" and not alignment):
        cpu_eta = alignment_expectation(res, res.recent_events(), total_duration, "pytorch", pl["dtype"])
    align_eta = pl.get("alignment_estimate") if alignment else cpu_eta if pl["load_mode"] == "staged" else None
    exp = batch_expectation(cfg, pl, metrics if pending_n else [], n, len(videos), align_eta=align_eta)
    fallback_info = None
    if fallback and pending_n:
        staged = batch_expectation(cfg, fallback, metrics, 1, len(videos),
                                   align_eta=fallback.get("alignment_estimate") or cpu_eta)
        fallback_seconds, main_seconds = staged["estimated_total_seconds"], exp["estimated_total_seconds"]
        fallback_info = {"estimated_total_seconds": fallback_seconds,
                         "estimated_total_range_seconds": staged["estimated_total_range_seconds"],
                         "difference_seconds": (round(fallback_seconds - main_seconds, 1)
                                                if fallback_seconds is not None and main_seconds is not None else None),
                         "estimate_source": staged["estimate_source"]}
    exp["resource_pressure"] = pl["memory_status"] in ("tight", "low")
    tradeoff = bf16_tradeoff(res, routes, pl, load_mode)
    exp.update({
        "pending_model_jobs": pending_n,
        "requested_parallel": requested,
        "downgrade": downgrade,
        "asr_route_reason": asr_reason,
        "alignment_backend": "openvino-genai" if alignment else "pytorch",
        "alignment_device": alignment["device"] if alignment else "cpu",
        "alignment_dtype": alignment["dtype"] if alignment else pl["dtype"],
        "alignment_reason": pl.get("alignment_reason"),
        "alignment_comparison": pl.get("alignment_comparison"),
        "budget_source_label": budget_source_label(pl),
        "alignment_check": ({key: alignment[key] for key in ("ready", "backend", "device", "dtype", "python", "model")}
                            if alignment else None),
        "staged_fallback": fallback_info,
        "task_kinds": {k: sum(1 for t in tasks if t["kind"] == k)
                       for k in ("needs_model", "pending_ready",
                                 "reading_only", "register_only", "complete")},
    })
    if dry_run:
        print("[media-workspace] 待转写 %d/%d 条%s。" %
              (pending_n, len(videos), "，计划 %d 路，单路内存规划 %.2f GiB" %
               (n, pl["per_job_bytes"] / 2**30) if pending_n else "，无需加载模型"),
              file=sys.stderr)
        if pending_n:
            print("[media-workspace] 转写路线 %s / %s（%s）。" %
                  (pl["asr_backend"], pl["asr_device_preference"], asr_reason), file=sys.stderr)
            if alignment:
                print("[media-workspace] 对齐路线 OpenVINO GenAI / %s / FP16，预计约 %.0f 秒（含初始化）。" %
                      (alignment["device"], alignment["estimated_seconds"]), file=sys.stderr)
            elif exp["alignment_reason"]:
                print("[media-workspace] 对齐路线 PyTorch / CPU（%s）。" % exp["alignment_reason"], file=sys.stderr)
            comparison = exp["alignment_comparison"]
            if comparison:
                labels = {"limited_samples": "本机样本有限", "multiple_samples": "本机历史",
                          "development_reference": "开发样机参考"}
                evidence = "；".join("%s %d 个（%s）" % (label, row["samples"], labels[row["sample_evidence"]])
                                     for label, row in (("CPU", comparison["cpu"]), ("GPU", comparison["gpu"])))
                print("[media-workspace] 对齐估时依据：%s。" % evidence, file=sys.stderr)
            mem = p["memory"]
            def amount(value):
                return "未知" if value is None else "%.2f GiB" % (value / 2**30)
            print("[media-workspace] 物理可用 %s，可提交 %s，有效预算 %s。加载方式 %s，对齐精度 %s。" %
                  (amount(mem["available_bytes"]), amount(mem["commit_available_bytes"]),
                   amount(pl["budget_bytes"]), pl["load_mode"], exp["alignment_dtype"].upper()), file=sys.stderr)
            print("[media-workspace] 预算口径：%s。" % exp["budget_source_label"], file=sys.stderr)
            for route in routes:
                gap = (max(0, route["per_job_bytes"] - route["budget_bytes"])
                       if route["budget_bytes"] is not None else None)
                print("[media-workspace] %s / %s 需要 %s，差额 %s。" %
                      (route["load_mode"], route["dtype"].upper(), amount(route["per_job_bytes"]), amount(gap)),
                      file=sys.stderr)
                if route["load_mode"] == "staged":
                    phases = route["phase_memory"]
                    print("[media-workspace]   ASR 预算 %s（本机观测峰值 %s）；%s 对齐预算 %s（本机观测峰值 %s）。" %
                          (amount(phases["asr"]["budget_bytes"]), amount(phases["asr"]["observed_peak_bytes"]),
                           route["dtype"].upper(), amount(phases["align"]["budget_bytes"]),
                           amount(phases["align"]["observed_peak_bytes"])), file=sys.stderr)
                    print("[media-workspace]   复查后试跑门槛：ASR %s、对齐 %s；两个阶段分别准入。"
                          % (amount(route["trial_phases"]["asr"]), amount(route["trial_phases"]["align"])),
                          file=sys.stderr)
            if not alignment and tradeoff["saving_bytes"] <= 0:
                warn("BF16 未降低本批的最低规划预算，优先使用 FP32。")
            if pl["dtype"] == "bf16" or tradeoff["fallback_fits"]:
                warn(bf16_warning(tradeoff["speed"]))
            if pl["load_mode"] == "staged":
                parts = exp["estimated_phase_seconds"]
                print("[media-workspace] 耗时估计：转写 %s，对齐 %s。" %
                      (stage_eta_text(parts["asr"]), stage_eta_text(parts["align"])), file=sys.stderr)
            if exp["estimate_source"]:
                estimates = {"local_history": "本机同类历史", "mixed": "本机历史与开发参考",
                             "development_reference": "开发样机参考"}
                bounds = exp["estimated_total_range_seconds"]
                band = "，合计参考 %.1f–%.1f 分钟" % (bounds[0]/60, bounds[1]/60) if bounds else ""
                print("[media-workspace] 模型子进程耗时参考：%s%s，含启动；等待、重试、排版和播放页重建另计。"
                      % (estimates[exp["estimate_source"]], band), file=sys.stderr)
            if exp["resource_pressure"]:
                warn("当前可用内存偏低，实际运行可能比正常估时慢。")
            if fallback_info and fallback_info["estimated_total_seconds"] is not None:
                print("[media-workspace] 若资源下降需改用分阶段，转写和对齐共%s，含初始化。"
                      % stage_eta_text(fallback_info["estimated_total_seconds"]), file=sys.stderr)
        print(json.dumps({"probe": p, "plan": pl, "parallel": n,
                          "routes": routes, "bf16_tradeoff": tradeoff, "execution_plan": {
                              "schema": 1, "identity": batch_identity, "load_mode": pl["load_mode"],
                              "videos": [str(item.get("original_path", item["video"])) for item in classified] if classified is not None
                                        else [str(video) for video in videos],
                              "dtype": pl["dtype"], "parallel": n, "per_job_bytes": pl["per_job_bytes"],
                              "phases": pl["phases"], "trial_phases": pl.get("trial_phases"),
                              "alignment_backend": "openvino-genai" if alignment else "cpu",
                              "estimated_total_seconds": exp["estimated_total_seconds"],
                              "allow_staged_fallback": fallback is not None},
                          "materials": metrics, "execution": exp},
                         ensure_ascii=False, indent=2))
        return 0

    started = time.monotonic()
    timing = {"run_id": uuid.uuid4().hex, "worker_seconds": 0.0, "admission_seconds": 0.0,
              "memory_failures": 0, "resource_failed": False,
              "fallback_estimated_seconds": fallback_info["estimated_total_seconds"] if fallback_info else None}
    if pending_n:
        info("转写路线 %s / %s（%s）。" %
             (pl["asr_backend"], pl["asr_device_preference"], asr_reason))
        if alignment:
            info("对齐路线 OpenVINO GenAI / %s / FP16。" % alignment["device"])
        if pl["dtype"] == "bf16":
            warn(bf16_warning(tradeoff["speed"]))
        if n > 1 and not wait_batch_budget(res, pl["per_job_bytes"] * n, "执行批处理计划"):
            if pl["dtype"] == "fp32":
                if tradeoff["saving_bytes"] <= 0:
                    info("切换 BF16 无法降低整批最低预算；建议保留 FP32，腾出内存后重跑。")
                else:
                    info("BF16 的整批规划可少用 %.2f GiB。如能接受下列耗时，可显式重新规划；先核对 BF16 预算是否够用。"
                         % (tradeoff["saving_bytes"] / 2**30))
                    if tradeoff["fallback_fits"]:
                        warn(bf16_warning(tradeoff["speed"]))
            return EXIT_RESOURCE
    else:
        info("本批无需模型推理（0 个模型槽位）：跳过资源预检与模型准入，"
             "只执行精读/登记等后处理。")
    src = pl.get("per_job_source") or "baseline"
    src_txt = budget_source_label(pl)
    info("批量生成 %d 条素材（待转写 %d / 待发布 %d / 仅需精读 %d / "
         "仅登记 %d / 已齐全 %d），并发 %d（资源建议 %d，"
         "单路内存规划 %.2f GiB，来源：%s）" %
         (len(videos), pending_n, exp["task_kinds"]["pending_ready"],
          exp["task_kinds"]["reading_only"],
          exp["task_kinds"]["register_only"], exp["task_kinds"]["complete"],
          n, cap, pl["per_job_bytes"] / 2**30, src_txt))
    if downgrade:
        info("   · ⚠ %s；--parallel 是上限，不会越过资源计划。" % downgrade)
    print_execution_brief(pl, exp, n, pending_n)
    if exp["serial"] and len(videos) > 1:
        info("   · 这是资源计划的正常判定，不是故障。")
    if exp["extra_memory_for_two_bytes"]:
        info("   · 再释放约 %.2f GiB 可用内存即可并行 2 条（需 ≥ %.2f GiB）。" %
             (exp["extra_memory_for_two_bytes"] / 2**30,
              2 * pl["per_job_bytes"] / 2**30))
    if src == "observed":
        info("   · 单任务峰值已按本机实测校准，与文档静态基准不同属正常；"
             "plan 输出含 per_job_source 与校准样本数。")

    # EVERY real generation attempt (pending version, brand-new material or a
    # repair of a published version) gets its OWN isolated directory and a
    # unique task id. This is a WRITE (mkdir), so --dry-run never reaches it.
    result_dir = "%s/receipts/%d-%s" % (cfg["layout"]["cache"], os.getpid(),
                                        uuid.uuid4().hex[:8])
    for idx, t in enumerate(tasks, 1):
        if t["kind"] != "needs_model" or not t.get("job"):
            continue
        t["result_dir"] = result_dir
        try:
            aj = new_generation_job(home, cfg, t["job"], result_dir=result_dir,
                                    batch_index=idx)
        except (OSError, RuntimeError) as exc:
            error("无法为素材创建独立生成目录：%s" % exc)
            return EXIT_GENERATE
        t["generation_job"] = aj
        t["task_id"] = aj["task_id"]

    reuse = n == 1
    pre_results = {}
    if reuse and pending_n:
        info("本批串行（%d 条），%s，计划对齐精度 %s。" %
             (len(videos), "ASR 与对齐器分阶段加载" if pl["load_mode"] == "staged" else "在同一进程复用模型",
              exp["alignment_dtype"].upper()))
        child_ok, pre_results = batch_transcribe_reuse(home, cfg, tasks, pl["dtype"], result_dir, pl, fallback, timing)
        if not child_ok:
            warn("批量转写未全部成功；只按成功回执确认的条目继续。" +
                 ("重跑原计划可复用通过校验的 ASR 检查点。" if
                  pl["load_mode"] == "staged" or timing["resource_failed"] or timing["memory_failures"] else
                  "未确认项进入新的独立尝试目录重试。"))
    elif reuse:
        info("本批无待转写任务：不启动模型复用进程，只按分类结果收尾。")

    def run_task(v):
        t = task_by_video[Path(v).resolve()]
        try:
            return _execute_task(home, cfg, v, pl["dtype"], t,
                                 pre_results=pre_results)
        except Exception as exc:
            return {"ok": False, "error": repr(exc), "missing": list(CRITICAL),
                    "critical": list(CRITICAL), "kind": t["kind"],
                    "job": t.get("generation_job") or t.get("job")}

    results: list[tuple[Path, dict]] = []
    if reuse:
        for v in videos:
            results.append((v, run_task(v)))
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=n) as pool:
            futures = [pool.submit(run_task, v) for v in videos]
            for v, fut in zip(videos, futures):
                try:
                    r = fut.result()
                except Exception as exc:
                    r = {"ok": False, "error": repr(exc),
                         "missing": list(CRITICAL), "critical": list(CRITICAL)}
                results.append((v, r))

    ok_count = 0
    unpublished = []
    for index, (v, r) in enumerate(results, 1):
        task = task_by_video.get(Path(v).resolve())
        job = r.get("job") or (task.get("generation_job") or task.get("job")
                               if task else None)
        if not r.get("ok"):
            stage = r.get("failure_stage", "generation")
            reason = r.get("error") or ", ".join(r.get("critical") or []) or "未知"
            unpublished.append({"index": index, "stage": stage,
                                "reason": reason if stage == "receipt" else "详情见本批命令输出"})
            if stage == "receipt":
                warn("产物已生成，签收未确认：%s（%s）；未登记，可按下方提示恢复。" %
                     (v.name, reason))
            else:
                error("批量素材生成失败：%s（%s）" % (v.name, reason))
            retain_unpublished_attempt(home, cfg, job)
            continue
        if job is None:
            error("批量素材缺少已解析的 v3 作业，拒绝登记")
            unpublished.append({"index": index, "stage": "registration", "reason": "缺少已解析的 v3 作业"})
            continue
        if task["kind"] == "complete":
            # Already published and verified: do not touch the manifest at
            # all. This keeps a zero-model batch a genuinely read-only run.
            ok_count += 1
            continue
        entry, _ = discover.for_job(home, cfg, job)
        entry = discover.from_meta(home, entry, cfg, job)
        ok, why, saved = commit_entry(home, cfg, job, entry)
        if not ok:
            unpublished.append({"index": index, "stage": "registration", "reason": "详情见本批命令输出"})
            error("批量素材未登记：%s。%s" %
                  (why, "旧版本保持可播。" if job and job["needs_publish"] else ""))
            retain_unpublished_attempt(home, cfg, job)
            continue
        if pending_n and reuse:
            stats = material_report_stats(home, saved)
            if stats is not None:
                samples = stats.pop("overlap_examples")
                res.record("batch_material", run_id=timing["run_id"], **stats,
                           overlap_examples=json.dumps(samples))
        ok_count += 1
    # Failed batches retain receipts as local diagnostic evidence. Never put
    # them into the player or a deliverable: they bind absolute output paths.
    if unpublished:
        if (home / result_dir).is_dir():
            warn("本批回执保留在 %s，仅供本机排查。" % result_dir)
        for item in unpublished:
            log(home, cfg, "BATCH_UNPUBLISHED index=%d stage=%s reason=%s" %
                (item["index"], item["stage"], item["reason"]))
        info("批次未登记 %d 条：签收未确认 %d 条，生成失败 %d 条，登记失败 %d 条。" %
             (len(unpublished), *(sum(item["stage"] == stage for item in unpublished)
                                  for stage in ("receipt", "generation", "registration"))))
    else:
        shutil.rmtree(home / result_dir, ignore_errors=True)
    # ANY successful item (including a batch whose tasks are ALL `complete`)
    # must leave the published entry in sync with the manifest it describes.
    # A previous run may have committed r2 but failed to publish index.html;
    # `ensure_player_current()` repairs that with ZERO transcriptions.
    log(home, cfg, "BATCH ok=%d failed=%d parallel=%d pending=%d" %
        (ok_count, len(results) - ok_count, n, pending_n))
    player_ok = not ok_count or ensure_player_current(home, cfg)
    if pending_n and reuse:
        executed_mode = timing.get("executed_load_mode", pl["load_mode"])
        executed_alignment = timing.get("executed_alignment_backend", exp["alignment_backend"])
        executed_eta = (timing["fallback_estimated_seconds"] if executed_mode != pl["load_mode"] else
                        exp["estimated_total_seconds"] if executed_alignment == exp["alignment_backend"] else None)
        planned_eta = (saved or {}).get("estimated_total_seconds")
        if not isinstance(planned_eta, (int, float)) or not 0 <= planned_eta < float("inf"):
            planned_eta = exp["estimated_total_seconds"]
        res.record("batch_run", run_id=timing["run_id"], material_stats_version=1,
                   worker_seconds=round(timing["worker_seconds"], 2),
                   admission_seconds=round(timing["admission_seconds"], 2),
                   elapsed_seconds=round(time.monotonic() - started, 2), memory_failures=timing["memory_failures"],
                   resource_failed=timing["resource_failed"], confirmed=ok_count,
                   unpublished_items=json.dumps(unpublished, ensure_ascii=False),
                   planned_per_job_bytes=pl["per_job_bytes"], planned_budget_source=pl["per_job_source"],
                   planned_load_mode=pl["load_mode"], executed_load_mode=executed_mode,
                   staged_fallback_reason=timing.get("staged_fallback_reason"),
                   planned_estimated_seconds=planned_eta, executed_estimated_seconds=executed_eta,
                   executed_per_job_bytes=timing.get("executed_per_job_bytes", pl["per_job_bytes"]),
                   executed_budget_source=timing.get("executed_budget_source", pl["per_job_source"]),
                   planned_alignment_backend=exp["alignment_backend"],
                   executed_alignment_backend=executed_alignment,
                   dtype="fp16" if timing.get("executed_alignment_backend") == "openvino-genai" else pl["dtype"])
        info("批次运行 ID：%s，可用 report --run-id <运行ID> --json 查看阶段统计。" % timing["run_id"])
    if not player_ok:
        error("素材已登记，但播放页仍落后于清单：本次未改动原入口。"
              "修复后可重跑同一条 batch 命令（零模型启动），或执行 "
              "pipeline.py rebuild --home \"<根目录>\"")
        return EXIT_REBUILD
    if timing["resource_failed"] or any((row.get("job") or {}).get("resource_failed") for _, row in results):
        return EXIT_RESOURCE
    return 0 if ok_count == len(results) else EXIT_GENERATE


def _single_filename(name) -> bool:
    return (isinstance(name, str) and bool(name.strip())
            and "/" not in name and "\\" not in name and ".." not in name
            and name not in (".", ".."))


# Supported local reading-page resources: relative src/href/poster/data-src
# /srcset attributes, CSS url(), @import url() and @import "...". Query strings
# and fragments stay in the HTML; only the PATH part locates the file.
# Protocols / absolute paths / parent traversal are NOT silently skipped: they
# fail the switch explicitly. The document type is supplied by the CALLER
# (reading page or nested resource suffix), never guessed from the text: a CSS
# comment containing "<b>" must not turn a CSS file into an HTML document.
_EXTERNAL_SCHEMES = {
    "http", "https", "data", "javascript", "mailto", "tel", "ftp", "sftp",
    "blob", "about", "ws", "wss",
}
_NESTABLE_RESOURCE_EXT = {".css", ".svg", ".html", ".htm", ".js", ".json"}
_HTML_DOC_EXT = {".html", ".htm", ".svg"}
_RESOURCE_ATTRS = {"src", "href", "poster", "data-src"}
_SRCSET_DESCRIPTOR_RE = re.compile(
    r'(?:\d+(?:\.\d+)?x|\d+w|\d+h)\Z', re.I)
_SRCSET_MAX_CANDIDATES = 64
# Parsed DOCUMENTS (reading page + nested CSS/SVG/HTML files), not discovered
# resources. A queue left non-empty at the budget boundary is a hard failure.
_READING_SCAN_LIMIT = 16
_CSS_IDENT_RE = re.compile(r'[A-Za-z_-][A-Za-z0-9_-]*')
_CSS_IMPORT_RE = re.compile(r'@import\b', re.I)


def _doc_type(name: str, *, root: bool = False) -> str:
    """Route a document to its parser by its REAL name, never by its content."""
    suffix = Path(str(name or "")).suffix.lower()
    if suffix == ".css":
        return "css"
    if suffix in _HTML_DOC_EXT:
        return "html"
    return "html" if root else "other"


def _css_skip(css: str, i: int) -> int:
    """Skip ASCII whitespace and CSS comments starting at position i."""
    n = len(css)
    while i < n:
        if css[i].isspace():
            i += 1
            continue
        if css[i] == "/" and i + 1 < n and css[i + 1] == "*":
            j = css.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        break
    return i


def _css_string(css: str, i: int) -> tuple[str, int]:
    """Read one quoted CSS string, honouring simple backslash escapes."""
    quote = css[i]
    i += 1
    n, buf = len(css), []
    while i < n:
        c = css[i]
        if c == "\\" and i + 1 < n:
            buf.append(css[i + 1])
            i += 2
            continue
        if c == quote:
            return "".join(buf), i + 1
        buf.append(c)
        i += 1
    return "".join(buf), i


def _css_resource_refs(css: str) -> list[str]:
    """Extract url() / @import url() / @import "..." from a CSS document.

    Comments and quoted strings are consumed as whole tokens, so a pseudo
    reference inside `/* ... */` or `content: "url(fake.svg)"` is never
    treated as a file. CSS escapes (not HTML entities) are handled here.
    """
    refs: list[str] = []
    i, n = 0, len(css)
    while i < n:
        c = css[i]
        if c in ('"', "'"):
            _, i = _css_string(css, i)
            continue
        if c == "/" and i + 1 < n and css[i + 1] == "*":
            j = css.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        if c == "@":
            m = _CSS_IMPORT_RE.match(css, i)
            if m:
                k = _css_skip(css, m.end())
                if k < n and css[k] in ('"', "'"):
                    value, k = _css_string(css, k)
                    refs.append(value)
                    i = k
                    continue
                i = k                # e.g. @import url(...); parsed below
                continue
            i += 1
            continue
        m = _CSS_IDENT_RE.match(css, i)
        if m:
            k = _css_skip(css, m.end())
            if m.group(0).lower() == "url" and k < n and css[k] == "(":
                k = _css_skip(css, k + 1)
                if k < n and css[k] in ('"', "'"):
                    value, k = _css_string(css, k)
                else:
                    buf: list[str] = []
                    while k < n and css[k] not in ") \t\r\n\f":
                        if css[k] == "\\" and k + 1 < n:
                            buf.append(css[k + 1])
                            k += 2
                            continue
                        buf.append(css[k])
                        k += 1
                    value = "".join(buf)
                while k < n and css[k] != ")":
                    k += 1
                refs.append(value)
                i = k + 1 if k < n else k
                continue
            i = m.end()
            continue
        i += 1
    return refs


def _srcset_candidates(value: str) -> tuple[list[str], str]:
    """Parse a srcset attribute into COMPLETE candidate URLs.

    Supported subset: comma-separated candidates, each `<URL>` optionally
    followed by a whitespace-separated descriptor (`300w` / `100h` / `1x` /
    `2.5x`). A URL token ends at ASCII whitespace, so the comma inside
    `data:image/png;base64,...` stays part of the URL instead of splitting the
    payload into a bogus local filename. Unsupported descriptors return an
    explicit scope error so the caller keeps the previously published version.
    """
    # HTMLParser has ALREADY decoded this attribute once. Decoding again would
    # turn "&amp;copy;.svg" into "©.svg" and copy the wrong file.
    s = str(value or "")
    n, i, out = len(s), 0, []
    while i < n:
        while i < n and (s[i].isspace() or s[i] == ","):
            i += 1
        if i >= n:
            break
        start = i
        while i < n and not s[i].isspace():
            i += 1
        token = s[start:i]
        if token.endswith(","):
            url = token.rstrip(",")        # bare URL candidate, no descriptor
        else:
            url = token
            dstart = i
            while i < n and s[i] != ",":
                i += 1
            for desc in s[dstart:i].split():
                if not _SRCSET_DESCRIPTOR_RE.fullmatch(desc):
                    return [], ("精读页 srcset 描述符写法暂不支持；"
                                "仅支持 <URL> 后接可选的 1x / 2.5x / 300w / 100h 描述符，"
                                "候选间以逗号分隔")
            if i < n and s[i] == ",":
                i += 1
        if not url:
            return [], "精读页 srcset 候选写法暂不支持"
        out.append(url)
        if len(out) > _SRCSET_MAX_CANDIDATES:
            return [], "精读页 srcset 候选数量超过上限"
    return out, ""


class _ResourceHTMLParser(HTMLParser):
    """Real attribute extraction: ignores comments, scripts and name substrings."""

    def __init__(self, *, requests_only=False):
        super().__init__(convert_charrefs=True)
        self.requests_only = requests_only
        self.refs: list[str] = []
        self.links: list[str] = []
        self.css_chunks: list[str] = []
        self.error = ""
        self._in_style = False

    def _attrs(self, tag, attrs):
        for key, value in attrs:
            k, v = str(key or "").lower(), str(value or "")
            if self.requests_only:
                if k == "href" and tag in ("a", "area"):
                    self.links.append(v)
                    continue
                if k == "href" and tag not in ("link", "image", "use"):
                    continue
                if k == "href" and tag == "link":
                    rel = (dict(attrs).get("rel") or "").lower().split()
                    if set(rel).isdisjoint({"stylesheet", "preload", "modulepreload", "prefetch", "icon",
                                            "apple-touch-icon", "manifest", "preconnect", "dns-prefetch", "prerender"}):
                        continue
                if v and (tag, k) in (("object", "data"), ("image", "xlink:href"), ("use", "xlink:href")):
                    self.refs.append(v)
            if k == "srcset":
                urls, why = _srcset_candidates(v)
                if why:
                    self.error = self.error or why
                    return
                self.refs.extend(urls)
            elif k in _RESOURCE_ATTRS and v.strip():
                self.refs.append(v)
            elif k == "style" and v:
                self.css_chunks.append(v)

    def handle_starttag(self, tag, attrs):
        if tag == "style":
            self._in_style = True
        self._attrs(tag, attrs)

    def handle_endtag(self, tag):
        if str(tag or "").lower() == "style":
            self._in_style = False

    def handle_data(self, data):
        if self._in_style:
            self.css_chunks.append(data)


def _resource_refs(body: str, doc_type: str = "html") -> tuple[list[str], str]:
    """Return (complete URLs, error). `doc_type` comes from the caller, never
    inferred from the text: a CSS comment with "<b>" must not disable CSS
    parsing. HTML documents parse element attributes plus inline / block CSS;
    CSS documents parse url() and both @import forms; other nested files are
    copied but not scanned (declared support subset).
    """
    if doc_type == "css":
        return _css_resource_refs(body), ""
    if doc_type != "html":
        return [], ""
    parser = _ResourceHTMLParser()
    try:
        parser.feed(body)
        parser.close()
    except Exception as exc:                 # malformed HTML must not crash
        return [], "精读页 HTML 无法解析：%s" % type(exc).__name__
    if parser.error:
        return [], parser.error
    refs = list(parser.refs)
    refs.extend(_css_resource_refs("\n".join(parser.css_chunks)))
    return refs, ""


def _local_resource_path(raw: str) -> tuple[str | None, str]:
    """Return (relative file path, error). None = not a local file reference.

    Attributes were decoded ONCE by HTMLParser; CSS strings were unescaped by
    the CSS tokenizer. Only percent-decoding is applied to the URL path here.
    Pure fragments / queries are recognised on the RAW split path, so a file
    literally named `#cover.svg` (written as `%23cover.svg`) stays copyable.
    """
    u = str(raw or "").strip()
    if not u:
        return None, ""
    try:
        parts = urlsplit(u)
    except ValueError as exc:
        # e.g. "http://[broken" raises ValueError("Invalid IPv6 URL").
        # Never let it escape as an unhandled traceback.
        return None, ("精读页资源 URL 无法解析（%s）；原版保持可用"
                      % type(exc).__name__)
    if parts.scheme:
        if parts.scheme.lower() in _EXTERNAL_SCHEMES:
            return None, ""
        return None, "精读页含不支持的本地资源协议：%s" % u
    if parts.netloc:
        return None, ""                    # protocol-relative remote URL
    # Decide "no local file" using the RAW split path, BEFORE percent-decoding.
    # A pure fragment (#top) or pure query (?v=1) has an empty path. A decoded
    # path may legitimately START with '#': `%23cover.svg` names the real file
    # `#cover.svg`, and treating it as a fragment silently dropped the asset.
    if not parts.path:
        return None, ""
    try:
        path = unquote(parts.path, errors="strict")
    except (ValueError, UnicodeError) as exc:
        return None, ("精读页资源路径编码无法解析（%s）；原版保持可用"
                      % type(exc).__name__)
    if not path:
        return None, ""
    if path.startswith("/") or "\\" in path:
        return None, "精读页含绝对路径的本地资源引用：%s" % u
    while path.startswith("./"):
        path = path[2:]
    if not path:
        return None, ""
    # `../` is legal INSIDE a nested CSS/HTML: it is resolved against the
    # referencing file's own directory, then the FINAL path is re-checked so
    # it can never escape the artifact directory.
    return posixpath.normpath(path), ""


def _embedded_json(text: str, prefix: str):
    match = re.search(r"^\s*" + re.escape(prefix) + r"\s*", text, re.M)
    return json.JSONDecoder().raw_decode(text, match.end())[0] if match else None


def _verify_page_resources(home: Path, pages: list[tuple[Path, str]], issues: list[dict]) -> dict:
    """Inspect declared URL attributes and CSS without starting a browser."""
    queue = deque(pages)
    seen = {path for path, _ in pages}
    counts = {"external_resources": 0, "external_links": 0, "local_resources": 0}

    def flag(code, ref):
        issues.append({"code": code, "page": ref.relative_to(home).as_posix()})

    while queue:
        path, text = queue.popleft()
        if path.suffix.lower() == ".css":
            resources, links = _css_resource_refs(text), []
        else:
            parser = _ResourceHTMLParser(requests_only=True)
            parser.feed(text)
            parser.close()
            if parser.error:
                flag("unparsed_resource", path)
            resources = parser.refs + _css_resource_refs("\n".join(parser.css_chunks))
            links = parser.links
        for ref, loads in [(ref, True) for ref in resources] + [(ref, False) for ref in links]:
            ref = ref.strip()
            if ref.lower() == "about:blank":
                continue
            try:
                url = urlsplit(ref)
                if url.scheme.lower() in ("data", "blob"):
                    continue
                relative = unquote(url.path, errors="strict")
            except (ValueError, UnicodeError):
                flag("invalid_url", path)
                continue
            scheme = url.scheme.lower()
            if scheme in ("http", "https") or (not scheme and url.netloc):
                counts["external_resources" if loads else "external_links"] += 1
                if loads:
                    flag("external_resource", path)
                continue
            if (scheme == "file" or re.match(r"^[a-z]:", ref, re.I) or
                    relative.startswith("/") or "\\" in relative):
                flag("absolute_path", path)
                continue
            if not loads or not relative and not scheme:
                continue
            if scheme:
                flag("unsupported_resource_scheme", path)
                continue
            counts["local_resources"] += 1
            try:
                target = (path.parent / relative).resolve()
                if not target.is_relative_to(home):
                    flag("resource_outside_workspace", path)
                elif not target.is_file():
                    flag("missing_resource", path)
                elif target.suffix.lower() in (".css", ".html", ".htm", ".svg") and target not in seen:
                    seen.add(target)
                    queue.append((target, target.read_text(encoding="utf-8-sig")))
            except (OSError, UnicodeError, ValueError, RuntimeError):
                flag("unreadable_resource", path)
    return counts


def cmd_verify(home: Path, cfg: dict, as_json: bool) -> int:
    """Check the published player against the current workspace, without writes."""
    result = {"ok": False, "materials": 0, "player_materials": 0,
              "reading_pages": 0, "alignment_pending": 0, "issues": []}
    issues = result["issues"]
    def flag(code, asset=None):
        issues.append({"code": code, **({"asset_id": asset} if asset else {})})

    rc = EXIT_REBUILD
    pages = []
    player = (home / cfg["layout"]["player"]).resolve()
    try:
        data = manifest.load(home)
        expected_digest = manifest_digest(home)
    except (manifest.CorruptManifestError, OSError):
        flag("invalid_manifest")
        rc = EXIT_FORMAT
    else:
        items = data["materials"]
        result["materials"] = len(items)
        try:
            if not player.is_relative_to(home):
                raise ValueError("player outside workspace")
            text = player.read_text(encoding="utf-8-sig")
            pages.append((player, text))
        except (OSError, ValueError):
            flag("missing_or_unreadable_player")
        else:
            snapshot = _SNAPSHOT_RE.search(text)
            if not snapshot or snapshot[1] != expected_digest:
                flag("stale_player")
            try:
                definitions = _embedded_json(text, "var DEFS =")
                if definitions is None and not items:
                    definitions = []
                if not isinstance(definitions, list) or not all(
                        isinstance(row, dict) and isinstance(row.get("id"), str) for row in definitions):
                    raise ValueError("invalid player materials")
                by_id = {row["id"]: row for row in definitions}
                result["player_materials"] = len(definitions)
                if len(by_id) != len(definitions) or by_id.keys() != {item["asset_id"] for item in items}:
                    flag("player_materials_mismatch")
            except ValueError:
                flag("invalid_player_materials")
                by_id = {}
            sidecar_match = _SIDECAR_SCRIPT_RE.search(text)
            subs = None
            if ((sidecar_match and not (player.parent / sidecar_match[1]).resolve().is_relative_to(home))
                    or not entry_sidecar_ok(home, cfg, text)):
                flag("invalid_subtitle_sidecar")
            elif sidecar_match:
                try:
                    subs = _embedded_json((player.parent / sidecar_match[1]).read_text(encoding="utf-8"),
                                          "window.__AV_SUBS =")
                    if not isinstance(subs, dict) or subs.keys() != by_id.keys():
                        flag("subtitle_sidecar_materials_mismatch")
                        subs = None
                except (OSError, ValueError):
                    flag("invalid_subtitle_sidecar")
            demo = re.search(r'<script id="demo-reading-data" type="application/json">(.*?)</script>', text, re.S)
            if demo:
                try:
                    rendered = json.loads(demo[1])
                    if not isinstance(rendered, str):
                        raise ValueError("invalid demo")
                    pages.append((player, rendered))
                except ValueError:
                    flag("invalid_demo_reading")
            for item in items:
                asset, current = item["asset_id"], item["current"]
                awaiting = layout.subtitle_pending(current)
                result["alignment_pending"] += int(awaiting)
                row = by_id.get(asset, {})
                if bool(row.get("alignmentPending")) != awaiting:
                    flag("player_alignment_state_mismatch", asset)
                folder = home / current["artifacts"]["dir"]
                if awaiting and not (folder / current["files"]["chunks"]).is_file():
                    flag("missing_chunks", asset)
                media = home / current["media"]["path"]
                try:
                    media_resolved = media.resolve()
                    media_ok = media_resolved.is_relative_to(home) and media_resolved.is_file()
                except (OSError, ValueError, RuntimeError):
                    media_ok = False
                if not media_ok:
                    flag("missing_or_external_media", asset)
                else:
                    media_url = os.path.relpath(media_resolved, player.parent).replace("\\", "/")
                    if row.get("video") != media_url or row.get("managedPath") != current["media"]["path"]:
                        flag("player_media_mismatch", asset)
                for kind, field in (("transcript", None), ("subtitle", "subtitlePath"), ("reading", "reading")):
                    name = current["files"].get(kind)
                    if not name:
                        if kind == "subtitle" and awaiting and not row.get(field):
                            continue
                        if kind != "reading" or row.get("reading"):
                            flag("missing_" + kind, asset)
                        continue
                    path = folder / name
                    try:
                        resolved = path.resolve()
                        if not resolved.is_relative_to(home) or not resolved.is_file():
                            raise ValueError("invalid delivered file")
                        if field:
                            relative = (os.path.relpath(resolved, player.parent).replace("\\", "/")
                                        if kind == "reading" else path.relative_to(home).as_posix())
                            if row.get(field) != relative:
                                flag("player_" + kind + "_mismatch", asset)
                        if kind == "reading":
                            pages.append((resolved, resolved.read_text(encoding="utf-8-sig")))
                            result["reading_pages"] += 1
                        if kind == "subtitle":
                            raw = resolved.read_text(encoding="utf-8", errors="replace")
                            delivered = row.get("raw") if not sidecar_match else (subs or {}).get(asset)
                            if raw != delivered:
                                flag("player_subtitle_content_mismatch", asset)
                    except (OSError, ValueError, RuntimeError):
                        flag("missing_or_unreadable_" + kind, asset)
    result["references"] = _verify_page_resources(home, pages, issues)
    result["ok"] = not issues
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        info("交付检查%s：清单 %d 条，播放页 %d 条，阅读页 %d 个，外部资源 %d 个，站外导航链接 %d 个。"
             % ("通过" if result["ok"] else "未通过", result["materials"], result["player_materials"],
                result["reading_pages"], result["references"]["external_resources"],
                result["references"]["external_links"]))
        for item in issues:
            error(item["code"] + (" · " + item.get("asset_id", item.get("page", ""))).removesuffix(" · "))
    return 0 if result["ok"] else rc


def load_user_outline(cfg: dict, path: str):
    renderer = config.skill_script(cfg["skills"]["reading"], "render.py")
    spec = importlib.util.spec_from_file_location("_media_reading_render", renderer)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    content = Path(path).expanduser().read_bytes().removeprefix(b"\xef\xbb\xbf")
    outline = json.loads(content.decode("utf-8"))
    module.validate_outline(outline)
    return content, outline, module


def summarize_outline(module, outline: dict, duration: float | None, transcript: Path | None):
    text = module.load_transcript(transcript)[0] if transcript and transcript.is_file() else None
    return module.outline_summary(outline, duration, text)


def print_outline_summary(result: dict) -> None:
    span = result["time_range_seconds"]
    ratio = result["outline_to_transcript_ratio"]
    info("大纲校验通过，%d 节（%d 节含可核对时间），时间范围 %s，章节与原文篇幅比 %s。"
         % (result["sections"], result["timed_sections"],
            "—" if span is None else "%d–%d 秒" % tuple(span),
            "—" if ratio is None else "%.1f%%" % (ratio * 100)))
    for warning in result["warnings"]:
        warn(warning)


def outline_time_reference(home: Path, duration: float | None, current: dict | None) -> dict:
    """Give timing references without exposing chunk text or local paths."""
    reference = {"duration_seconds": duration, "chunk_count": 0, "chunk_ranges": []}
    if current is None or not (name := current["files"].get("chunks")):
        return reference
    try:
        path = (home / current["artifacts"]["dir"] / name).resolve()
        if not path.is_relative_to(home):
            return reference
        chunks = json.loads(path.read_bytes())
    except (OSError, ValueError, RuntimeError):
        return reference
    if not isinstance(chunks, list):
        return reference
    ranges = []
    for number, chunk in enumerate(chunks, 1):
        if not isinstance(chunk, dict):
            continue
        start, end = chunk.get("start"), chunk.get("end")
        if type(start) not in (int, float) or type(end) not in (int, float):
            continue
        if not 0 <= start <= end < float("inf"):
            continue
        index = chunk.get("chunk")
        ranges.append({"chunk": index if type(index) is int and index > 0 else number,
                       "start_seconds": start, "end_seconds": end})
    count = len(ranges)
    # Show the full timeline for small materials and evenly spaced anchors for longer ones.
    limit = 8
    reference["chunk_count"] = count
    reference["chunk_ranges"] = (ranges if count <= limit else
                                 [ranges[i * (count - 1) // (limit - 1)] for i in range(limit)])
    return reference


def cmd_validate_outline(home: Path, cfg: dict, args) -> int:
    try:
        if not args.outline:
            raise ValueError("需要 --outline 大纲文件。")
        _, outline, module = load_user_outline(cfg, args.outline)
        transcript = duration = current = None
        if args.id:
            item = manifest.find(manifest.load(home), args.id)
            if item is None:
                raise ValueError("未找到该素材 ID。")
            current = item["current"]
            duration = current.get("duration")
            name = current["files"].get("transcript")
            if name:
                transcript = (home / current["artifacts"]["dir"] / name).resolve()
                if not transcript.is_relative_to(home):
                    raise ValueError("逐字稿路径越出工作台。")
        if args.video:
            video = Path(args.video).expanduser()
            if not video.is_file():
                raise ValueError("指定的音视频文件不存在。")
            duration = media_info(video)[0] or duration
        try:
            result = {"ok": True, **summarize_outline(module, outline, duration, transcript)}
        except module.OutlineTimeError as exc:
            result = {"ok": False, "error": str(exc),
                      "time_reference": outline_time_reference(home, duration, current if not args.video else None)}
    except (ValueError, OSError, manifest.CorruptManifestError) as exc:
        result = {"ok": False, "error": str(exc)}
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif result["ok"]:
        print_outline_summary(result)
    else:
        error("语义大纲校验失败：" + result["error"])
        reference = result.get("time_reference")
        if reference and reference["chunk_ranges"]:
            ranges = reference["chunk_ranges"]
            note = "（节选 %d/%d）" % (len(ranges), reference["chunk_count"]) if len(ranges) < reference["chunk_count"] else ""
            error("分块时间参考%s：%s 秒。" % (
                note, "；".join("%d [%s–%s]" % (row["chunk"], row["start_seconds"], row["end_seconds"])
                                for row in ranges)))
    return 0 if result["ok"] else 2


def retain_published_products(home: Path, cfg: dict, job: dict,
                              rjob: dict) -> tuple[bool, str]:
    """Carry the PUBLISHED version's outline / reading into the new attempt.

    Names come ONLY from `current.files`, are validated as single file names
    inside `current.artifacts.dir`, copied byte-for-byte and hashed. Local
    resources referenced by a custom reading page are copied too: HTML/SVG
    element attributes (src/href/poster/data-src/srcset) plus inline / block
    CSS, and CSS documents parsed as CSS (url(), @import url(), @import "...",
    comments and quoted strings skipped). The document type is taken from the
    caller, never inferred from the text. HTML attributes are decoded ONCE,
    malformed URLs return a structured error, and query strings / fragments /
    percent escapes are handled by the path resolver. The bounded BFS counts
    PARSED documents: an exhausted budget with a non-empty queue, an unreadable
    nested file, or an unsupported declaration all fail the switch instead of
    publishing a half-copied reading page. `retained_files` / `retained_hashes`
    are handed to publishing ONLY after the whole traversal succeeded. Nothing
    here is re-signed as an ASR product: the receipt still binds only TXT/SRT.
    """
    old_cur = (job["existing"] or {}).get("current") or {}
    old_files = old_cur.get("files") or {}
    old_dir = (Path(home) / job["artifact_dir"]).resolve()
    new_dir = (Path(home) / rjob["artifact_dir"]).resolve()
    retained: dict[str, str] = {}
    hashes: dict[str, str] = {}
    for kind in ("outline", "reading"):
        name = old_files.get(kind)
        if not name:
            continue                      # an empty reference stays empty
        if not _single_filename(name):
            return False, "原 %s 引用不是合法的单个文件名：%r" % (kind, name)
        src = (old_dir / name).resolve()
        try:
            src.relative_to(old_dir)
        except ValueError:
            return False, "原 %s 引用越出产物目录：%s" % (kind, name)
        if not src.is_file():
            return False, "原 %s 文件失联：%s" % (kind, name)
        dst = new_dir / name
        if dst.exists():
            return False, "本次尝试目录已存在同名文件：%s" % name
        try:
            shutil.copy2(src, dst)
        except OSError as exc:
            return False, "复制原 %s 失败：%s" % (kind, exc)
        if identity.sha256_file(dst) != identity.sha256_file(src):
            return False, "复制后原 %s 字节不一致：%s" % (kind, name)
        retained[kind] = name
        hashes[name] = identity.sha256_file(dst)

    if "reading" in retained:
        try:
            first = (new_dir / retained["reading"]).read_text(
                encoding="utf-8", errors="replace")
        except OSError as exc:
            return False, "无法读取精读页以核对资源：%s" % exc
        # Bounded BFS: a copied CSS / SVG / nested HTML may reference further
        # local assets. Every reference is resolved relative to the file that
        # contains it; query strings and fragments never touch the file path.
        # "Discovered" and "parsed" are separate states. The budget counts
        # PARSED documents (the reading page included); if anything is still
        # queued when the budget is exhausted, the switch FAILS instead of
        # publishing a reading page with half of its resources copied.
        root_type = _doc_type(retained["reading"], root=True)
        queue: deque[tuple[str, str, str, str]] = deque(
            [("", first, "", root_type)])
        queued: set[str] = {""}
        parsed: set[str] = set()
        while queue:
            doc_rel, body, base, doc_type = queue.popleft()
            if doc_rel in parsed:
                continue                       # cycle: already parsed
            if len(parsed) >= _READING_SCAN_LIMIT:
                return False, ("精读依赖超过扫描上限（%d 个文档），仍有未解析资源 %s；"
                               "拒绝发布半套资源"
                               % (_READING_SCAN_LIMIT, doc_rel or "<精读页>"))
            parsed.add(doc_rel)
            refs, why = _resource_refs(body, doc_type)
            if why:
                return False, why
            for ref in refs:
                rel, why = _local_resource_path(ref)
                if why:
                    return False, why
                if rel is None:
                    continue
                rel = (posixpath.normpath(posixpath.join(base, rel))
                       if base else rel)
                if (rel == ".." or rel.startswith("../") or rel.startswith("/")
                        or "\\" in rel):
                    return False, "精读页资源越出产物目录：%s" % rel
                if rel in hashes:
                    continue
                src = (old_dir / rel).resolve()
                try:
                    src.relative_to(old_dir)
                except ValueError:
                    return False, "精读页资源越出产物目录：%s" % rel
                if not src.is_file():
                    return False, "精读页依赖缺失：%s" % rel
                dst = new_dir / rel
                if not dst.exists():
                    try:
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src, dst)
                    except OSError as exc:
                        return False, "复制精读依赖失败：%s" % exc
                if identity.sha256_file(dst) != identity.sha256_file(src):
                    return False, "精读依赖字节不一致：%s" % rel
                hashes[rel] = identity.sha256_file(dst)
                if (src.suffix.lower() in _NESTABLE_RESOURCE_EXT
                        and rel not in queued):
                    queued.add(rel)
                    try:
                        text = dst.read_text(encoding="utf-8", errors="replace")
                    except OSError as exc:
                        return False, ("精读依赖无法读取以继续解析：%s（%s）" % (rel, exc))
                    queue.append((rel, text, posixpath.dirname(rel),
                                  _doc_type(rel)))
    rjob["retained_files"] = retained
    rjob["retained_hashes"] = hashes
    return True, ""


def admit_stage(cfg: dict, mode: str, dtype: str | None = None) -> bool:
    res = resources(cfg)
    if res is None:
        error("缺少资源检查脚本。")
        return False
    snapshot = res.probe()
    stage = "asr" if mode == "plain" else "align"
    phase_memory = res.stage_memory(res.recent_events(), stage, dtype or "none")
    budget = (res.plan(snapshot, mode, 0, None, dtype=dtype)["per_job_bytes"]
              if stage == "asr" else phase_memory["budget_bytes"])
    if stage == "asr" and res.asr_profile()[0] == "transformers":
        budget = max(budget, phase_memory["budget_bytes"])
    title = "仅语音转写" if stage == "asr" else "%s 字幕对齐" % dtype.upper()
    info("%s，当前单阶段内存规划 %.2f GiB。" % (title, budget / 2**30))
    if dtype == "bf16":
        route = {"load_mode": "staged", "asr_backend": res.asr_profile()[0]}
        warn(bf16_warning(res.bf16_speed_comparison(route, res.batch_routes(snapshot, 0, None, 1))))
    trial = phase_memory["trial_min_bytes"] if stage == "align" or res.asr_profile()[0] == "transformers" else None
    return wait_batch_budget(res, budget, title, snapshot, trial_min=trial)


def cmd_transcribe_only(home: Path, cfg: dict, original: Path, label: str | None) -> int:
    video = original.resolve()
    if not video.is_file():
        error("音视频文件不存在。")
        return 2
    config.init_config(home)
    job = identity.resolve_asset_job(home, cfg, video, data=manifest.load_for_write(home))
    if not job["ok"] or job["needs_publish"]:
        error(job.get("error") or "待替换的新版本请用完整处理发布。")
        return 2
    if job["existing"] is not None:
        name = job["existing"]["current"]["files"].get("transcript")
        text = home / job["artifact_dir"] / name if name else None
        if not text or not text.is_file():
            error("同一素材已登记，但逐字稿缺失。请核对现有工作台。")
            return EXIT_GENERATE
        info("已有逐字稿，素材 ID %s：%s" % (job["asset_id"], text))
        return 0 if ensure_player_current(home, cfg) else EXIT_REBUILD
    if not admit_stage(cfg, "plain"):
        return EXIT_RESOURCE
    result_dir = "%s/receipts/asr-%s" % (cfg["layout"]["cache"], uuid.uuid4().hex[:12])
    job["original_path"] = original
    job = new_generation_job(home, cfg, job, result_dir=result_dir)
    job["asr_only"] = True
    entry, _ = discover.for_job(home, cfg, job)
    entry, _, ok = generate_missing(home, cfg, video, entry,
                                     ["transcript", "chunks"], job=job, batch_budget_checked=True)
    if ok:
        entry = discover.from_meta(home, entry, cfg, job)
        ok, why, saved = commit_entry(home, cfg, job, entry, label=label, allow_label=bool(label))
        if not ok:
            error(why)
    if not ok:
        retain_unpublished_attempt(home, cfg, job)
        return EXIT_RESOURCE if job.get("resource_failed") else EXIT_GENERATE
    shutil.rmtree(home / result_dir, ignore_errors=True)
    text = identity.job_product(home, cfg, job, "transcript")
    info("逐字稿已保存，素材 ID %s：%s" % (saved["asset_id"], text))
    return 0 if rebuild(home, cfg) else EXIT_REBUILD


def _check_saved_transcript(home: Path, current: dict, *, chunks: bool = False) -> None:
    files = current["files"]
    products = (current.get("complete") or {}).get("products") or {}
    for kind in (("transcript", "chunks") if chunks else ("transcript",)):
        name = files.get(kind)
        if not _single_filename(name):
            raise ValueError("缺少已保存的 %s" % kind)
        path = (home / current["artifacts"]["dir"] / name).resolve()
        if not path.is_relative_to(home) or not path.is_file():
            raise ValueError("找不到已保存的 %s" % kind)
        if layout.subtitle_pending(current):
            expected = (products.get(kind) or {}).get("sha256")
            if not expected or identity.sha256_file(path) != expected:
                raise ValueError("已保存的 %s 与转写回执不一致" % kind)


def cmd_read_only(home: Path, cfg: dict, key: str, outline_path: str | None, *,
                  rebuild_page=True, label: str | None = None) -> int:
    data = manifest.load_for_write(home)
    item = manifest.find(data, key)
    if item is None:
        error("未找到素材 ID。请先转写。")
        return 2
    current = item["current"]
    try:
        _check_saved_transcript(home, current)
        video = home / current["media"]["path"]
        job = identity.resolve_asset_job(home, cfg, video, data=data, key=key)
        if not job["ok"] or job["source_digest"] != job["expected_sha256"]:
            raise ValueError(job.get("error") or "托管素材内容已变化。")
        job["asr_only"] = layout.subtitle_pending(current)
        files = current["files"]
        reading_name = files.get("reading")
        if not outline_path and reading_name and (home / current["artifacts"]["dir"] / reading_name).is_file():
            info("已有精读页。")
            return 0 if not rebuild_page or ensure_player_current(home, cfg) else EXIT_REBUILD
        outline_title = None
        if outline_path:
            content, outline, renderer = load_user_outline(cfg, outline_path)
            outline_title = outline.get("title")
            transcript = identity.job_product(home, cfg, job, "transcript")
            print_outline_summary(summarize_outline(renderer, outline, current.get("duration"), transcript))
            identity.job_product(home, cfg, job, "outline").write_bytes(content)
        entry, _ = discover.for_job(home, cfg, job)
        entry, missing, ok = generate_missing(home, cfg, video, entry, ["outline", "reading"], job=job)
        if not ok or any(name in missing for name in ("outline", "reading")):
            error("精读文件没有成功生成，请检查阅读模块和大纲。")
            return EXIT_GENERATE
        entry = discover.from_meta(home, entry, cfg, job)
        ok, why, saved = commit_entry(home, cfg, job, entry, label=label,
                                       allow_label=bool(label), outline_title=outline_title)
        if not ok:
            raise ValueError(why)
    except (OSError, ValueError) as exc:
        error("精读未完成：" + str(exc))
        return EXIT_GENERATE
    info("已生成精读，素材 ID %s。" % key)
    if saved.get("label") and saved["label"] != item.get("label"):
        info("展示名称已更新：%s" % saved["label"])
    return 0 if not rebuild_page or rebuild(home, cfg) else EXIT_REBUILD


def cmd_realign(home: Path, cfg: dict, video: Path, dtype: str,
                key: str | None = None, *, rebuild_page=True, stage_only=False) -> int:
    """Redo alignment for the material's CURRENT version, verified by hash.

    Never binds chunks.json by input filename: a renamed file or the managed
    `source.mp4` used to resolve to the wrong artifact directory.
    """
    config.init_config(home)
    if not video.is_file():
        error("托管音视频文件缺失，请先核对素材。")
        return 2
    try:
        data = manifest.load_for_write(home)
    except manifest.CorruptManifestError as exc:
        error(str(exc)); return EXIT_REBUILD
    job = identity.resolve_asset_job(home, cfg, video, data=data, key=key)
    if not job["ok"]:
        error(job["error"]); return 2
    if job["needs_publish"]:
        error("该素材有待处理的新版本；请先用 add/batch 生成并校验新版本产物，"
              "再对新版本执行 realign。")
        return 2
    if job["source_digest"] != job["expected_sha256"]:
        error("传入视频与清单当前版本的内容指纹不一致；拒绝用旧分块重对齐。"
              "请用 --id 指定目标素材，或改用 add 重新转写。")
        return 2
    current = (job["existing"] or {}).get("current") or {}
    enforce_budget = stage_only or layout.subtitle_pending(current)
    res = resources(cfg)
    if dtype == "auto":
        dtype = res.default_dtype("stage-align") if res is not None else "fp32"
    if enforce_budget:
        try:
            _check_saved_transcript(home, current, chunks=True)
        except (OSError, ValueError) as exc:
            error("无法补做对齐：" + str(exc))
            return 2
        if not admit_stage(cfg, "stage-align", dtype):
            return EXIT_RESOURCE
    elif dtype == "bf16":
        warn(bf16_warning(None))
    chunks = identity.job_product(home, cfg, job, "chunks")
    if not chunks.is_file():
        error("仅重对齐需要已有分块产物：%s" % chunks.name)
        error("请先完整转写一次（add 或单独 transcribe.py --timestamps）。")
        return 2
    # A repair of a PUBLISHED version is staged in its OWN attempt: a failed
    # realign can never leave a half-written SRT in the visible directory.
    realign_result_dir = "%s/receipts/realign-%d-%s" % (
        cfg["layout"]["cache"], os.getpid(), uuid.uuid4().hex[:8])
    try:
        rjob = new_generation_job(home, cfg, job,
                                  result_dir=realign_result_dir)
        dst_chunks = identity.job_product(home, cfg, rjob, "chunks")
        shutil.copy2(chunks, dst_chunks)
        ok_retain, why_retain = retain_published_products(home, cfg, job, rjob)
        if not ok_retain:
            raise RuntimeError(why_retain)
    except (OSError, RuntimeError) as exc:
        error("无法为重对齐保留已发布产物：%s。原清单、入口与旧字幕/精读均未改动。" % exc)
        return EXIT_GENERATE
    mdir = Path(home) / rjob["artifact_dir"]
    transcribe = config.skill_script(cfg["skills"]["transcribe"], "transcribe.py")
    py = config.transcribe_python()
    if not transcribe.is_file() or not py:
        error("缺少 media-transcribe/transcribe.py 或离线转写环境。")
        return 2
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["LOCAL_AV_PYTHON"] = py
    env[config.ENV_HOME] = str(home)
    cmd = [py, str(transcribe), "--input", str(rjob["generation_input"]),
           "--output-dir", str(mdir), "--prefix", rjob["artifact_prefix"],
           "--timestamps", "--realign", "--align-dtype", dtype,
           "--chunk-sec", str(cfg["policy"]["chunk_sec"]),
           "--max-new-tokens", str(cfg["policy"]["max_new_tokens"]),
           "--result-dir", realign_result_dir,
           "--task-id", rjob["task_id"],
           "--attempt-id", rjob["attempt_id"],
           "--asset-id", rjob["asset_id"],
           "--input-sha256", identity.sha256_file(
               Path(rjob["generation_input"])),
           "--expected-sha256", str(rjob.get("expected_sha256") or ""),
           "--batch-index", "0"]
    if enforce_budget:
        cmd += ["--resource-check", "off"]
    if current.get("silent"):
        cmd.append("--source-no-speech")
    try:
        ok = run_model_stage(home, cfg, cmd, "media-transcribe 仅重对齐", env,
                             mode="stage-align", dtype=dtype, retry=enforce_budget)
    except BatchResourceUnavailable:
        return EXIT_RESOURCE
    if not ok:
        return EXIT_GENERATE
    receipt = versions.verify_receipt(home, cfg, rjob)
    if not receipt["confirmed"]:
        error("重对齐没有有效成功回执（%s）；可见版本保持不变。" %
              receipt["reason"])
        return EXIT_GENERATE
    rjob["receipt"] = receipt["receipt"]
    # Re-check every preserved byte AFTER the child: the realign process owns
    # only TXT/SRT/timeline products and must not have touched these.
    for name, digest in (rjob.get("retained_hashes") or {}).items():
        p = Path(home) / rjob["artifact_dir"] / name
        if not p.is_file() or identity.sha256_file(p) != digest:
            error("仅重对齐复用的原产物被改写：%s。原清单与入口保持不变。" % name)
            return EXIT_GENERATE
    # REALIGN owns ONLY alignment products (subtitle / timeline). Publishing a
    # DIFFERENT transcript while retaining a reading page derived from the old
    # one would present two views of two different texts as one version. A
    # mismatch is therefore a hard failure: keep the published version intact.
    old_files = ((job["existing"] or {}).get("current") or {}).get("files") or {}
    old_txt = old_files.get("transcript")
    new_txt = identity.job_product(home, cfg, rjob, "transcript")
    if old_txt:
        if not _single_filename(old_txt):
            error("原清单的逐字稿引用不是合法的单个文件名：%r；"
                  "拒绝重对齐，可见版本保持不变。" % old_txt)
            return EXIT_GENERATE
        src_txt = Path(home) / job["artifact_dir"] / old_txt
        if not src_txt.is_file() or not new_txt.is_file():
            error("仅重对齐无法核对原逐字稿（%s）；拒绝提交，"
                  "可见版本保持不变。" % old_txt)
            return EXIT_GENERATE
        if identity.sha256_file(src_txt) != identity.sha256_file(new_txt):
            error("仅重对齐重建出的逐字稿与当前已发布版本不一致："
                  "拒绝把新稿与基于旧稿的大纲/精读一起发布。"
                  "可见版本、字幕与精读均保持原样。\n"
                  "  · 只想刷新字幕/时间轴：让 chunks.json 与当前已发布 TXT 同源，"
                  "然后重跑同一条 realign；\n"
                  "  · 确实要换新稿：用 replace 传入新内容创建待处理版本、完整转写，"
                  "并由新稿重新生成大纲与精读；realign 不覆盖人工整理稿。")
            log(home, cfg, "REALIGN transcript=differs rejected")
            try:
                shutil.rmtree(Path(home) / realign_result_dir)
            except OSError:
                pass
            return EXIT_GENERATE
        log(home, cfg, "REALIGN transcript=identical")
    else:
        log(home, cfg, "REALIGN transcript=no-published-reference")
    entry, missing = discover.for_job(home, cfg, rjob)
    still = [k for k in CRITICAL if k in missing]
    if still:
        error("重对齐返回 0，但关键产物仍缺失：%s" % ", ".join(still))
        return EXIT_GENERATE
    entry = discover.from_meta(home, entry, cfg, rjob)
    ok, why, saved = commit_entry(home, cfg, rjob, entry)
    try:
        shutil.rmtree(Path(home) / realign_result_dir)
    except OSError:
        pass
    if not ok:
        error("重对齐结果未登记：%s" % why)
        return EXIT_GENERATE
    info("登记 %s（%s）" % (saved.get("id") or manifest.key_of(saved),
                          saved.get("label") or ""))
    if rebuild_page and not rebuild(home, cfg):
        return EXIT_REBUILD
    used = effective_dtype(home, cfg, rjob)
    duration, _ = media_info(video)
    dtype_notice(home, cfg, used, duration, True)
    log(home, cfg, "REALIGN ok=1 dtype=%s" % (used or "-"))
    if rebuild_page:
        info("完成：%s" % (Path(home) / cfg["layout"]["player"]))
    return 0


def cmd_complete(home: Path, cfg: dict, key: str, dtype: str, outline: str | None, *, rebuild_page=True) -> int:
    item = manifest.find(manifest.load(home), key)
    if item is None:
        error("未找到素材 ID。请先转写。")
        return 2
    current = item["current"]
    if layout.subtitle_pending(current):
        video = home / current["media"]["path"]
        if outline:
            try:
                _, data, renderer = load_user_outline(cfg, outline)
                summarize_outline(renderer, data, current.get("duration"), None)
            except (OSError, ValueError) as exc:
                error("语义大纲校验失败：" + str(exc))
                return 2
        rc = cmd_realign(home, cfg, video, dtype, key, rebuild_page=False, stage_only=True)
        if rc:
            return rc
        # Keep a successful alignment visible even if the next reading stage fails.
        rc = cmd_read_only(home, cfg, key, outline, rebuild_page=False)
        built = not rebuild_page or rebuild(home, cfg)
        return rc or (0 if built else EXIT_REBUILD)
    return cmd_read_only(home, cfg, key, outline, rebuild_page=rebuild_page)


def doctor_batch_plan(cfg: dict, res, snapshot: dict, duration: float, size: int) -> tuple[dict, list]:
    route_env = {key: os.environ.get(key) for key in ("MEDIA_ASR_BACKEND", "MEDIA_ASR_DEVICE")}
    try:
        initial = res.plan(snapshot, "timestamps", duration, size or None, jobs=1)
        selected, _ = select_batch_asr(cfg, res, snapshot, duration, size or None, 1,
                                       "auto", "auto", None, initial, duration)
        routes = res.batch_routes(snapshot, duration, size or None, jobs=1)
        if selected.get("alignment"):
            return selected, routes
        route = res.select_batch_route(routes, "auto", "auto")
        staged = res.select_batch_route(routes, "staged", route["dtype"])
        return genai_alignment_route(cfg, res, route, staged, duration, "auto", "auto", None), routes
    finally:
        for key, value in route_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def cmd_doctor(home: Path, cfg: dict, home_explicit: bool,
               format_error: str | None = None, video: Path | None = None) -> int:
    """Read-only preflight of the whole offline toolchain.

    Checks the environment once instead of making the Agent probe venv, ffmpeg,
    model weights and skill paths separately, and prints an actionable fix for
    every missing item. Never creates or modifies any file.
    """
    checks: list[tuple[str, bool, str]] = []
    slow: list[str] = []          # usable but slower, NOT a repair item
    attention: list[str] = []     # media drift / loss, NOT a missing tool

    def add(name: str, ok: bool, fix: str) -> None:
        checks.append((name, bool(ok), fix))

    prepare_hint = "运行 media-model-setup/scripts/setup_models.py prepare"
    model_options = []
    res = resources(cfg)
    pl = None
    if res is not None:
        try:
            duration, size = media_info(video) if video else (0.0, 0)
            snap = res.probe()
            pl, routes = doctor_batch_plan(cfg, res, snap, duration, size)
            model_options = ["--backend", pl["asr_backend"], "--device", pl["asr_device_preference"]]
            if pl.get("alignment"):
                script = config.skill_script(cfg["skills"]["transcribe"], "genai_align.py")
                model_options += ["--alignment-backend", "openvino-genai"]
                if pl["load_mode"] == "together" or pl.get("asr_python"):
                    model_options += ["--load-mode", "together"]
                prepare_hint += " " + " ".join(model_options)
                model_options += ["--alignment-script", str(script)]
        except (OSError, TypeError, KeyError, ValueError, RuntimeError) as exc:
            add("资源与批处理路线", False, "规划失败：%s" % exc)
    model_report, model_error = check_model_setup(cfg, *model_options)
    missing_modules = model_report.get("missing_modules")
    add("离线转写 Python 环境", missing_modules == [],
        model_error or ("缺少模块 %s。%s" % (", ".join(missing_modules or []), prepare_hint)))
    if model_report:
        add("ASR 后端 %s，设备 %s，字幕对齐 %s" %
            (model_report["backend"], model_report["asr_device"] or "待就绪",
             model_report["aligner_device"] or "待就绪"),
            bool(model_report["asr_device"]),
            model_report["device_error"] or prepare_hint)
    add("ffmpeg", shutil.which("ffmpeg") is not None, "安装 ffmpeg 并加入 PATH")
    add("ffprobe", shutil.which("ffprobe") is not None,
        "安装 ffprobe 并加入 PATH（ffmpeg 套件自带）")
    for kind, label in (("asr", "ASR 模型权重"), ("aligner", "对齐器模型权重")):
        status = model_report.get("models", {}).get(kind, {})
        ok = status.get("state") == "ready"
        if ok:
            label += "（%s）" % status["path"]
        state = {"missing": "缺失", "incomplete": "不完整"}.get(status.get("state"), "未知")
        add(label, ok, model_error or ("%s：%s（%s）。%s"
                                       % (state, status.get("path", ""),
                                          status.get("detail", ""), prepare_hint)))
    for key, script in (("transcribe", "transcribe.py"), ("reading", "render.py"),
                        ("align", "make_player.py"), ("workspace", "pipeline.py")):
        skill = cfg["skills"][key]
        add("%s/%s" % (skill, script), config.skill_script(skill, script).is_file(),
            "安装 %s skill（五个产品 Skill 需同级）" % skill)
    tpl = (config.skill_script(cfg["skills"]["align"], "make_player.py").parent.parent
           / "assets" / "player.html")
    add("播放页模板 player.html", tpl.is_file(), "重新安装 media-align skill")
    add("工作台 config.json", config.config_path(home).is_file(),
        "运行 pipeline.py init（只写默认配置，不动素材）")
    if format_error:
        add("manifest.json 为 v3 且结构完整", False, format_error)
    else:
        try:
            manifest.load_for_write(home)
            add("manifest.json 为 v3 且结构完整", True, "")
        except manifest.CorruptManifestError as exc:
            add("manifest.json 为 v3 且结构完整", False, str(exc))

    capacity_lines = []
    capacity_attention = False
    if res is None:
        add("资源模块 resources.py", False, "安装 media-transcribe skill")
    elif pl is not None:
        try:
            cap = res.video_capacity(home, pl, size, duration)
            streams_audio = pl["load_mode"] == "staged" or pl.get("stream_audio") is True
            alignment_dtype = pl.get("alignment", {}).get("dtype", pl["dtype"])

            def gib(value):
                if value is None:
                    return "未知"
                return ("%.2f GiB" % (value / 2**30) if value >= 2**30
                        else "%.2f MiB" % (value / 2**20))

            def hours(value):
                if value is None:
                    return "未知"
                return "%.2f 小时" % (value / 3600) if value else "暂无规划余量"

            mem = snap["memory"]
            for route in routes:
                capacity_lines.append("%s / %s 的单路预算 %s（%s）。" %
                                      ("分阶段加载" if route["load_mode"] == "staged" else "同时加载",
                                       route["dtype"].upper(), gib(route["per_job_bytes"]), budget_source_label(route)))
                if route["load_mode"] == "staged":
                    phases = route["phase_memory"]
                    capacity_lines.append("  转写 %s（本机观测峰值 %s），对齐 %s（本机观测峰值 %s）；整批取两者较高值。" %
                                          (gib(phases["asr"]["budget_bytes"]), gib(phases["asr"]["observed_peak_bytes"]),
                                           gib(phases["align"]["budget_bytes"]), gib(phases["align"]["observed_peak_bytes"])))
            capacity_lines.extend((
                "内存：可用物理 %s，可提交余量 %s，规划可用 %s。" %
                (gib(mem["available_bytes"]), gib(mem["commit_available_bytes"]), gib(pl["budget_bytes"])),
                "本次完整转写规划：%s / %s，单路 %s（%s）。" %
                ("分阶段加载" if pl["load_mode"] == "staged" else "同时加载",
                 alignment_dtype.upper(), gib(pl["per_job_bytes"]), budget_source_label(pl)),
                "磁盘空闲：工作台 %s，临时音频 %s（%s，每盘预留 256 MiB）。" %
                (gib(cap["workspace_free_bytes"]), gib(cap["temp_free_bytes"]),
                 {True: "同一卷", False: "不同卷", None: "卷关系未知"}[cap["shared_volume"]]),
                "单素材时长粗算：内存 %s，临时音频磁盘 %s，WAV 格式 %s；综合 %s。%s" %
                ("按块读取，预算不按总时长线性增长" if streams_audio
                 and pl["memory_status"] == "ok" else hours(cap["memory_duration_sec"]),
                 hours(cap["temp_duration_sec"]),
                 hours(cap["wav_format_limit_sec"]), hours(cap["planned_duration_ceiling_sec"]),
                 "" if video else " 此处不含原视频复制空间，可用 doctor --video 按文件核算。"),
            ))
            if pl["asr_backend"] == "transformers" and pl["asr_device_preference"] == "cpu":
                peaks = res.TRANSFORMERS_CPU_LOAD_PEAK_GIB
                capacity_lines.insert(1, "Windows 样机冷启动 RSS 采样：只加载 ASR %.2f GiB；含对齐 FP32 %.2f GiB、BF16 %.2f GiB。" %
                                      (peaks["plain"], peaks["timestamps/fp32"], peaks["timestamps/bf16"]))
            if video and duration:
                wave_cost = ("每次读取最多约 %d 秒音频" % (cfg["policy"]["chunk_sec"] + 5)
                             if streams_audio else
                             "完整音频数组 %s" % gib(cap["audio_array_bytes"]))
                capacity_lines.append("所选素材 %.1f 分钟：原文件 %s，临时 WAV %s，%s。"
                                      " 按该时长和复制模式，工作台磁盘可容纳的单文件上限约 %s。" %
                                      (duration / 60, gib(size), gib(cap["temp_audio_disk_bytes"]),
                                       wave_cost, gib(cap["max_copy_bytes_for_duration"])))
                copy_limit = cap["max_copy_bytes_for_duration"]
                if duration > cap["wav_format_limit_sec"]:
                    capacity_attention = True
                    attention.append("所选素材超过当前单个临时 WAV 的规划时长，建议先拆分音频。")
                elif copy_limit is not None and size > copy_limit:
                    capacity_attention = True
                    attention.append("按复制模式估计，工作台或临时音频盘的空间不足。"
                                     "同盘且成功硬链接时可省去原视频副本。")
            elif video:
                attention.append("无法取得所选视频时长，暂不能按文件计算临时音频和内存。")
            if pl["memory_status"] in ("tight", "low", "unknown"):
                capacity_attention = True
                attention.append("当前资源无法满足完整转写规划；请查看各路线预算，必要时自行释放内存后复查。")
            elif alignment_dtype == "fp16":
                add("当前内存满足 GPU FP16 对齐路线的规划预算", True, "")
            elif pl["dtype"] == "fp32":
                add("当前内存可走 FP32（最快路径）", True, "")
            else:
                slow.append("当前选择 BF16。对齐耗时取决于本机 CPU。")
        except Exception as exc:
            add("资源探测", False, "resources.py 探测失败：%s" % type(exc).__name__)

    try:
        data = manifest.load(home)
        count = len(data["materials"])
    except Exception:
        data, count = {"materials": []}, 0
    # Distinguish media facts from provenance facts (P1). Media bytes come
    # from current.media ONLY; top-level mirrors are never read.
    integrity = {"verified": 0, "missing": 0, "changed": 0, "unknown": 0}
    sources = {"generated": 0, "imported": 0}
    for m in data.get("materials", []):
        cur = m.get("current") or {}
        md = dict(cur.get("media") or {})
        md.setdefault("content_sha256", cur.get("content_sha256") or "")
        integrity[manifest.media_state(home, md)] += 1
        ver = cur.get("verification") or {}
        src = ver.get("source") or "imported"
        sources[src if src in sources else "imported"] += 1
    print("=== 个人音视频工作台 · 环境自检（只读） ===")
    print("工作台根目录：%s（%s）" % (home, "显式指定" if home_explicit else "默认，未指定"))
    print("当前素材数：%d（清单格式 v3）" % count)
    print("媒体快照：已验证 %d / 文件失联 %d / 内容已变 %d / 无可信指纹 %d" %
          (integrity["verified"], integrity["missing"], integrity["changed"],
           integrity["unknown"]))
    print("生成溯源：本次生成可追溯 %d / 历史导入未知 %d"
          "（可播放性与生成溯源是两件不同的事实）" %
          (sources["generated"], sources["imported"]))
    if integrity["missing"]:
        attention.append("有 %d 条素材的媒体文件失联；用 relink --id --video 重定位，"
                         "或在清单中移除后重新 add。" % integrity["missing"])
    if integrity["changed"]:
        attention.append("有 %d 条素材的媒体字节与登记指纹不一致（常见于原地编辑"
                         "硬链接源文件）；请重新 add 或 replace 生成新版本，"
                         "不要继续用旧字幕播放。" % integrity["changed"])
    if not format_error:
        active_ids = {row["asset_id"] for row in data["materials"]}
        try:
            unregistered = sorted(
                child.name for child in (Path(home) / cfg["layout"]["materials"]).iterdir()
                if child.is_dir() and re.fullmatch(r"[0-9a-f]{32}", child.name)
                and child.name not in active_ids)
        except OSError:
            unregistered = []
        if unregistered:
            attention.append("materials 中有 %d 个 UUID 目录未登记，本次仅列出：%s%s。"
                             "如当前有任务正在生成，请等任务结束再核对。"
                             % (len(unregistered), "、".join(unregistered[:8]),
                                "…" if len(unregistered) > 8 else ""))
    for line in capacity_lines:
        print(line)
    print("素材容量为当前快照下的估算。批处理并行数以 batch --dry-run --videos ... 为准。")
    print()
    bad = 0
    for name, ok, fix in checks:
        print("  [%s] %s%s" % ("就绪" if ok else "需要修复", name,
                              "" if ok else "  ->  " + fix))
        if not ok:
            bad += 1
    for s in slow:
        print("  [可用但较慢] %s" % s)
    for s in attention:
        print("  [需要注意] %s" % s)
    print()
    if bad:
        print("结果：%d/%d 项就绪，%d 项需要修复，%d 项可用但较慢。"
              "按上面的提示处理后重跑 doctor。" %
              (len(checks) - bad, len(checks), bad, len(slow)))
        return EXIT_DOCTOR
    print("结果：%d/%d 项全部通过。%s" %
          (len(checks), len(checks), "设备和模型已就绪，运行前请留意上面的资源提示。"
           if capacity_attention else "可以开始处理本地音视频。"))
    return 0


def material_report_stats(home: Path, material: dict) -> dict | None:
    """Collect numbers from a published revision for a path-free report."""
    current = material["current"]
    files = current["files"]
    if not files.get("meta"):
        return None
    directory = home / current["artifacts"]["dir"]
    try:
        meta = json.loads((directory / files["meta"]).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    keys = ("asr_seconds", "align_seconds", "transcript_chars", "cues", "word_units", "cue_overlaps")
    stats = {key: meta.get(key) for key in keys if isinstance(meta.get(key), (int, float))
             and math.isfinite(meta[key])}
    duration = meta.get("audio_seconds") or current.get("duration")
    if isinstance(duration, (int, float)) and 0 < duration < float("inf"):
        stats["duration_seconds"] = duration
    stats.update(asset_id=material["asset_id"],
                 errors=len(meta["errors"]) if isinstance(meta.get("errors"), list) else 0,
                 cue_overlaps_counted=0, overlap_examples=[])
    if current.get("overlaps", 0) and files.get("subtitle"):
        subtitle = directory / files["subtitle"]
        try:
            parsed = versions.parse_subtitle(subtitle.read_text(encoding="utf-8-sig"), subtitle.suffix)
            stats.update(cue_overlaps_counted=parsed.get("overlaps", 0),
                         overlap_examples=parsed.get("overlap_examples", []))
        except (OSError, UnicodeError):
            pass
    return stats


def cmd_report(home: Path, cfg: dict, last: int, as_json: bool, run_id: str | None = None) -> int:
    """Aggregate one batch / recent runs into a single glanceable summary.

    Read-only, aggregate-only: never prints a path, filename, stem or any
    transcript text. Joins resource-log.jsonl (wall / RSS / dtype / parallel)
    with batch snapshots or the current library's published metadata.
    """
    def total(rows, key):
        return sum(float(r[key]) for r in rows
                   if isinstance(r.get(key), (int, float)))

    def peak(rows, key):
        vals = [float(r[key]) for r in rows
                if isinstance(r.get(key), (int, float))]
        return max(vals) if vals else None

    def trough(rows, key):
        vals = [float(r[key]) for r in rows
                if isinstance(r.get(key), (int, float))]
        return min(vals) if vals else None

    res = resources(cfg)
    lp = res.log_path() if res is not None else None
    jobs = []
    batch_peaks = []
    admission_failures = []
    batch_runs = []
    batch_materials = {}
    memory_failures = []
    if lp is not None and Path(lp).is_file():
        try:
            for line in Path(lp).read_text(encoding="utf-8").splitlines():
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(d, dict) or (run_id is not None and d.get("run_id") != run_id):
                    continue
                if d.get("event") == "job":
                    jobs.append(d)
                elif d.get("event") == "batch_peak":
                    batch_peaks.append(d)
                elif d.get("event") == "admission_failed":
                    admission_failures.append({key: d.get(key) for key in (
                        "ts", "run_id", "phase", "budget_bytes", "trial_min_bytes", "available_bytes", "retries")})
                elif d.get("event") == "batch_run":
                    batch = {key: d.get(key) for key in (
                        "ts", "run_id", "elapsed_seconds", "worker_seconds", "admission_seconds",
                        "memory_failures", "resource_failed", "confirmed", "unpublished_items", "planned_per_job_bytes",
                        "planned_budget_source", "planned_load_mode", "executed_load_mode", "staged_fallback_reason",
                        "planned_estimated_seconds", "executed_estimated_seconds",
                        "executed_per_job_bytes", "executed_budget_source", "dtype",
                        "planned_alignment_backend", "executed_alignment_backend", "material_stats_version")}
                    elapsed, worker, admission = (batch[key] for key in (
                        "elapsed_seconds", "worker_seconds", "admission_seconds"))
                    try:
                        batch["unpublished_items"] = json.loads(batch["unpublished_items"] or "null")
                    except (TypeError, ValueError):
                        batch["unpublished_items"] = None
                    batch["execution_elapsed_seconds"] = elapsed
                    batch["other_execution_seconds"] = None
                    if all(type(value) in (int, float) and 0 <= value < float("inf")
                           for value in (elapsed, worker, admission)):
                        batch["other_execution_seconds"] = round(max(0, elapsed - worker - admission), 2)
                    batch_runs.append(batch)
                elif d.get("event") == "batch_material" and run_id is not None:
                    asset_id = d.get("asset_id")
                    if isinstance(asset_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", asset_id):
                        try:
                            d["overlap_examples"] = json.loads(d.get("overlap_examples") or "[]")
                        except (TypeError, ValueError):
                            d["overlap_examples"] = []
                        batch_materials[asset_id] = d
                elif d.get("event") == "model_memory_failure":
                    memory_failures.append({key: d.get(key) for key in (
                        "ts", "phase", "run_id", "failures", "available_bytes")})
        except OSError:
            pass
    if run_id is not None:
        if not (jobs or batch_peaks or batch_runs or batch_materials or memory_failures or admission_failures):
            error("当前工作台未找到该批次运行 ID。")
            return 2
        peaks_in_scope = batch_peaks
    else:
        jobs = jobs[-max(1, last):]
        peaks_in_scope = [row for row in batch_peaks if jobs and row.get("ts", "") >= jobs[0].get("ts", "")]
        batch_runs = batch_runs[-max(1, last):]
        memory_failures = memory_failures[-max(1, last):]
        admission_failures = admission_failures[-max(1, last):]
    material_jobs = [row for row in jobs if row.get("mode") != "stage-asr"]
    staged = bool(jobs) and all(row.get("mode") in ("stage-asr", "stage-align") for row in jobs)

    registered = []
    try:
        registered = manifest.load(home)["materials"]
    except (OSError, ValueError, manifest.CorruptManifestError):
        pass
    if run_id is None:
        materials_scope = "all_registered"
        metas = [stats for row in registered if (stats := material_report_stats(home, row)) is not None]
    elif batch_materials or any(run.get("material_stats_version") == 1 for run in batch_runs):
        materials_scope = "run"
        metas = list(batch_materials.values())
    else:
        materials_scope = "unavailable"
        metas = []
    overlap_details = [
        {"asset_id": row["asset_id"], "count": row["cue_overlaps_counted"],
         "examples": row.get("overlap_examples", [])}
        for row in metas if row.get("cue_overlaps_counted", 0) > 0
    ]

    dtype_counts: dict[str, int] = {}
    job_types: dict[str, int] = {}
    for row in jobs:
        key = "realign" if row.get("realign") else str(row.get("mode") or "unknown")
        job_types[key] = job_types.get(key, 0) + 1
    for r in material_jobs:
        k = str(r.get("dtype") or "none")
        dtype_counts[k] = dtype_counts.get(k, 0) + 1
    rss = peak(jobs + peaks_in_scope, "rss_peak_bytes")
    # Compare against the budget for the precision this batch ACTUALLY used.
    # Using the live-memory prediction would compare a FP32 peak against a
    # BF16 budget (or vice versa) and report a meaningless +49% deviation.
    main_dtype = (max(dtype_counts, key=dtype_counts.get)
                  if dtype_counts else None)
    budget, budget_source, deviation, budget_dtype = None, None, None, None
    compared_rss = None
    locked = batch_runs[-1] if run_id and batch_runs else {}
    if isinstance(locked.get("executed_per_job_bytes"), int) and locked["executed_per_job_bytes"] > 0:
        budget = locked["executed_per_job_bytes"]
        budget_dtype = locked.get("dtype")
        budget_source = locked.get("executed_budget_source") or "recorded_plan"
        comparable = [row for row in peaks_in_scope if
                      (row.get("stage") in ("asr", "align") if locked.get("executed_load_mode") == "staged"
                       else row.get("stage") == "both") and row.get("rc") == 0]
        compared_rss = peak(comparable, "rss_peak_bytes")
        if compared_rss is not None:
            deviation = round((compared_rss - budget) / budget * 100.0, 1)
    elif res is not None:
        try:
            snap = res.probe()
            if staged and main_dtype in ("fp32", "bf16"):
                pl = res.select_batch_route(res.batch_routes(snap, 0, None, 1), "staged", main_dtype)
            else:
                pl = res.plan(snap, "timestamps", 0.0, None, jobs=1,
                              dtype=main_dtype if main_dtype in ("fp32", "bf16") else None)
            budget = pl["per_job_bytes"]
            budget_source = pl["per_job_source"]
            budget_dtype = pl["dtype"]
            profile = res.asr_profile()
            if jobs and rss and budget and all(
                (r.get("asr_backend", "openvino"), r.get("asr_device_preference", "auto")) == profile
                and (r.get("dtype") == budget_dtype or staged and r.get("mode") == "stage-asr")
                and not r.get("realign") for r in jobs
            ) and not (
                not staged and any(r.get("mode") in ("stage-asr", "stage-align") for r in jobs)
            ):
                compared_rss = rss
                deviation = round((rss - budget) / budget * 100.0, 1)
        except Exception:
            pass

    report = {
        "scope": {"recent_runs": last if run_id is None else None, "run_id": run_id,
                  "run_records": len(jobs), "runs": "recent_job_records" if run_id is None else "batch_job_records",
                  "run_record_unit": "one material per job or stage",
                  "wall_seconds_unit": "sum of selected job records including failures; not batch elapsed time",
                  "materials": materials_scope,
                  "registered_materials": len(registered),
                  "materials_count": len(metas) if materials_scope != "unavailable" else None},
        "admission_failures": admission_failures,
        "batch_runs": batch_runs,
        "model_memory_failures": memory_failures,
        "runs": {
            "ok": sum(1 for r in jobs if r.get("rc") == 0),
            "failed": sum(1 for r in jobs if r.get("rc") not in (0, None)),
            "skipped": sum(1 for r in jobs if r.get("skipped")),
            "checkpoint_reuses": sum(1 for r in jobs if r.get("checkpoint_reused") is True),
            "wall_seconds": round(total(jobs, "wall_seconds"), 2),
            "successful_job_seconds": round(total([r for r in jobs if r.get("rc") == 0], "wall_seconds"), 2),
            "duration_seconds": round(total(material_jobs, "duration_sec"), 2),
            "input_bytes": int(total(material_jobs, "input_bytes")),
            "rss_peak_bytes": rss,
            "available_min_bytes": trough(jobs + peaks_in_scope, "available_min_bytes"),
            "max_parallel": int(peak(jobs, "parallel") or 0),
            "dtype_counts": dtype_counts,
            "job_types": job_types,
        },
        "materials": None if materials_scope == "unavailable" else {
            "duration_seconds": (round(total(metas, "duration_seconds"), 2)
                                 if all(isinstance(row.get("duration_seconds"), (int, float)) for row in metas) else None),
            "asr_seconds": round(total(metas, "asr_seconds"), 2),
            "align_seconds": round(total(metas, "align_seconds"), 2),
            "transcript_chars": int(total(metas, "transcript_chars")),
            "cues": int(total(metas, "cues")),
            "word_units": int(total(metas, "word_units")),
            "errors": int(total(metas, "errors")),
            "cue_overlaps": int(total(metas, "cue_overlaps")),
            "cue_overlaps_policy": "diagnostic_only",
            "materials_with_cue_overlaps": sum(isinstance(m.get("cue_overlaps"), (int, float))
                                               and m["cue_overlaps"] > 0 for m in metas),
            "cue_overlap_details": overlap_details,
        },
        "budget": {"per_job_bytes": budget, "source": budget_source,
                   "source_label": budget_source_label({"per_job_source": budget_source}) if budget_source else None,
                   "dtype": budget_dtype, "compared_rss_peak_bytes": compared_rss,
                   "rss_deviation_percent": deviation},
    }
    if run_id is not None:
        report["stage_runs"] = [{key: row.get(key) for key in (
            "ts", "stage", "dtype", "rc", "wall_seconds", "rss_peak_bytes", "available_start_bytes",
            "available_min_bytes", "asr_backend", "asr_device_preference", "asr_device", "aligner_device",
            "alignment_backend",
            "asr_init_seconds", "align_init_seconds", "asr_inference_seconds", "align_inference_seconds",
            "aligned_audio_seconds", "both_models_resident", "alignment_clipped_chunks", "alignment_rescaled_chunks",
            "alignment_redistributed_chunks")}
            for row in batch_peaks]
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    g = 2**30
    r = report["runs"]
    m = report["materials"]
    b = report["budget"]
    print("=== 个人音视频工作台 · 批次汇总（只读，仅聚合指标） ===")
    label = "最近" if run_id is None else "当前批次"
    print("范围：%s %d 条运行记录 / 当前工作台 %d 条登记素材" %
          (label, report["scope"]["run_records"], report["scope"]["registered_materials"]))
    if run_id is not None and batch_runs:
        batch = batch_runs[-1]
        print("执行阶段总耗时 %.1f 秒，模型子进程 %.1f 秒，准入耗时 %.1f 秒，其他执行耗时 %s。"
              % (batch["execution_elapsed_seconds"], batch["worker_seconds"], batch["admission_seconds"],
                 "%.1f 秒" % batch["other_execution_seconds"] if batch["other_execution_seconds"] is not None else "未记录"))
        print("计划估时与正常单次运行的模型子进程耗时比较，进程启动计入，排版和播放页重建另计。"
              "确认 %d 条，内存失败 %d 次。" % (batch["confirmed"], batch["memory_failures"]))
    if admission_failures:
        print("%s %d 次资源准入失败（含阶段、预算与可用内存，详见 --json）。"
              % (label, len(admission_failures)))
    if not jobs:
        print("此批次暂无可关联的逐项记录。" if run_id is not None else "暂无运行记录；处理素材后会自动记录。")
        return 0
    print("运行：成功 %d / 失败 %d / 跳过 %d" %
          (r["ok"], r["failed"], r["skipped"]))
    print("耗时：%s记录合计 %.1f 分钟。" % (label, r["wall_seconds"] / 60.0))
    print("内存：峰值 %s | 可用最低 %s | 预算 %s（%s / %s）| 偏差 %s" %
          ("%.2f GiB" % (r["rss_peak_bytes"] / g) if r["rss_peak_bytes"] else "—",
           "%.2f GiB" % (r["available_min_bytes"] / g)
           if r["available_min_bytes"] else "—",
           "%.2f GiB" % (b["per_job_bytes"] / g) if b["per_job_bytes"] else "—",
           (b["dtype"] or "—").upper(), b["source_label"] or "—",
           "%+.1f%%" % b["rss_deviation_percent"]
           if b["rss_deviation_percent"] is not None else "—"))
    print("并行：最大 %d 路 | 精度分布 %s" %
          (r["max_parallel"],
           ", ".join("%s×%d" % kv for kv in sorted(r["dtype_counts"].items()))
           or "—"))
    print("%s运行涉及音轨 %.1f 分钟。" % (label, r["duration_seconds"] / 60.0))
    if m is None:
        print("该批次没有独立的素材产物统计记录。")
        return 0
    scope_label = "全库" if run_id is None else "本批发布或更新"
    print("%s素材（%d 条）：ASR %.1f 分钟 / 对齐 %.1f 分钟。" %
          (scope_label, len(metas), m["asr_seconds"] / 60.0, m["align_seconds"] / 60.0))
    print("产物：字数 %d / 字幕 %d 条 / 字级单元 %d / 错误 %d / 相邻字幕重叠 %d 处，涉及 %d 条素材。" %
          (m["transcript_chars"], m["cues"], m["word_units"], m["errors"],
           m["cue_overlaps"], m["materials_with_cue_overlaps"]))
    if m["cue_overlaps"]:
        print("相邻字幕重叠用于诊断，重叠本身不阻止发布。")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="个人音视频工作台 · 编排")
    ap.add_argument("command", choices=["init", "add", "rebuild", "realign", "doctor",
                                        "status", "report", "remove", "reset",
                                        "plan", "batch", "rename", "relink",
                                        "replace", "origins", "verify", "validate-outline",
                                        "transcribe", "align", "read", "complete"])
    ap.add_argument("--home", help="产品根目录；省略则按 MEDIA_WORKSPACE_HOME / cwd / 默认")
    ap.add_argument("--video", help="add / transcribe / replace / relink / realign / doctor：本地音视频路径")
    ap.add_argument("--videos", nargs="+", help="plan / batch：多个本地视频路径")
    ap.add_argument("--label", help="add / transcribe / read --outline / rename：下拉显示名")
    ap.add_argument("--id", help="已登记素材的 asset_id；align / read / complete 必填")
    ap.add_argument("--artifacts-dir",
                    help="add：首次导入已生成产物时，显式给出产物目录（工作台内相对路径）")
    ap.add_argument("--artifacts-prefix",
                    help="add：首次导入时的产物文件名前缀（默认 source）")
    ap.add_argument("--outline",
                    help="add / read / complete / validate-outline：Agent 撰写的语义大纲 JSON")
    ap.add_argument("--no-generate", action="store_true",
                    help="add：只发现与登记，不补跑任何上游 skill")
    ap.add_argument("--cancel-pending", action="store_true",
                    help="replace：显式放弃已有的待处理版本预留"
                         "（需传入与当前可见版本相同的文件）")
    ap.add_argument("--no-rebuild", action="store_true", help="add / read：暂缓刷新播放页；全部更新后执行一次 rebuild")
    ap.add_argument("--parallel", type=int, default=None,
                    help="batch：并发数；省略则由资源计划自动决定")
    ap.add_argument("--jobs", type=int, default=None, help="plan：假设的素材数")
    ap.add_argument("--dry-run", action="store_true",
                    help="batch：只输出资源计划，不实际执行")
    report_scope = ap.add_mutually_exclusive_group()
    report_scope.add_argument("--last", type=int, default=10,
                              help="report：汇总最近 N 条运行记录")
    report_scope.add_argument("--run-id", help="report：按运行 ID 汇总一个串行批次")
    ap.add_argument("--json", action="store_true", help="report / status / verify / validate-outline：以 JSON 输出")
    ap.add_argument("--deliverable", action="store_true", help="verify：检查已发布的交付页面（默认范围）")
    ap.add_argument("--align-dtype", choices=["auto", "fp32", "bf16"], default="auto",
                    help="add / batch / align / realign / complete：对齐精度，默认 FP32")
    ap.add_argument("--load-mode", choices=["auto", "together", "staged"], default="auto",
                    help="batch：模型加载方式")
    ap.add_argument("--from-plan", help="batch：使用 dry-run 导出的 JSON 计划，素材路径保存在新版计划内")
    args = ap.parse_args()
    if args.deliverable and args.command != "verify":
        ap.error("--deliverable 仅用于 verify")
    if args.run_id is not None and args.command != "report":
        ap.error("--run-id 仅用于 report")
    # One model-loading job per user + machine, covering independent `add`,
    # `batch` and `realign` calls across DIFFERENT --home roots. Child
    # processes inherit the parent's admission and never re-lock.
    heavy = (args.command in ("add", "batch", "realign", "transcribe", "align", "read", "complete")
             and not args.no_generate
             and not (args.dry_run and args.command == "batch"))
    if heavy:
        wait = float(os.environ.get("MEDIA_HEAVY_WAIT_SEC", "0") or 0)
        try:
            with locks.admitted(wait):
                return _run(args)
        except locks.LockBusy as exc:
            error(str(exc))
            return EXIT_BUSY
    return _run(args)


def _run(args) -> int:
    home = config.resolve_home(args.home)
    home_explicit = bool(args.home) or bool(os.environ.get(config.ENV_HOME, "").strip())
    # resource-log.jsonl and config_policy() live under resources.workspace_home(),
    # which only reads MEDIA_WORKSPACE_HOME. Mirror the resolved home into the
    # env so --home works too; child processes inherit it, keeping observations
    # and products in the SAME root. Standalone transcribe.py is unaffected.
    os.environ[config.ENV_HOME] = str(home)
    cfg = config.load_config(home)
    if args.command == "verify":
        return cmd_verify(home, cfg, args.json)
    if args.command == "validate-outline":
        return cmd_validate_outline(home, cfg, args)
    writes_log = args.command in ("add", "batch", "rebuild", "realign", "transcribe", "align", "read", "complete",
                                  "remove", "reset", "rename", "relink",
                                  "replace")
    if writes_log and not (args.dry_run and args.command == "batch"):
        run_header(home, cfg, args.command)

    # ONE format gate: a non-v3 / malformed manifest is an explicit error, not
    # an empty workbook. `doctor` still runs so it can report the repair.
    format_error = None
    if args.command != "init":
        try:
            manifest.load(home)
        except manifest.CorruptManifestError as exc:
            format_error = str(exc)
    if format_error and args.command != "doctor":
        error("工作台清单格式错误：" + format_error)
        error("本版只接受 v3（asset_id + current）。其他工作根目录需先做一次性"
              "离线转换；转换脚本与备份不属于交付包。")
        return EXIT_FORMAT

    if args.command in ("plan", "batch"):
        saved = None
        raw = args.videos or ([args.video] if args.video else [])
        if args.from_plan:
            if (args.command != "batch" or args.dry_run or args.load_mode != "auto" or args.align_dtype != "auto"):
                error("--from-plan 仅用于执行 batch，路数、精度和加载方式由保存的计划决定")
                return 2
            try:
                saved = json.loads(Path(args.from_plan).read_bytes())["execution_plan"]
                if not isinstance(saved, dict) or saved.get("schema") != 1:
                    raise ValueError("计划版本无效")
                if not raw:
                    raw = saved.get("videos")
                    if raw is None:
                        raise ValueError("旧计划缺少素材路径，请带上 --videos 或重新 dry-run")
                    if not isinstance(raw, list) or not raw or any(
                            not isinstance(path, str) or not path or "\0" in path or not Path(path).is_absolute()
                            for path in raw):
                        raise ValueError("计划素材路径无效")
            except (OSError, KeyError, TypeError, ValueError) as exc:
                error("无法读取执行计划：%s" % exc)
                return 2
        if not raw:
            error("plan / batch 需要 --videos（或 --video）")
            return 2
        submitted = {}
        vids = []
        for value in raw:
            original = origins.absolute_input(value)
            resolved = original.resolve()
            submitted.setdefault(identity.canonical(resolved), original)
            vids.append(resolved)
        cls = identity.classify_inputs(home, cfg, vids)
        for msg in cls["errors"]:
            error(msg)
        if cls["errors"]:
            return 2
        if cls["deduped"]:
            warn("输入去重：%d 条重复项已合并（同一路径或同一内容）。" % cls["deduped"])
        vids = [it["video"] for it in cls["items"]]
        if not vids:
            error("没有可处理的素材")
            return 2
        if args.parallel is not None and args.parallel < 1:
            error("--parallel 必须是正整数（用户请求的并发上限）")
            return 2
        for item in cls["items"]:
            item["original_path"] = submitted[identity.canonical(item["video"])]
        return (cmd_plan(home, cfg, vids, args.jobs) if args.command == "plan"
                else cmd_batch(home, cfg, vids, args.parallel, args.dry_run,
                               cls["items"], load_mode=args.load_mode, dtype=args.align_dtype,
                               saved=saved))

    if args.command == "init":
        p = config.init_config(home)
        info("根目录 %s，配置 %s" % (home, p))
        return 0

    if args.command == "doctor":
        video = Path(args.video).expanduser().resolve() if args.video else None
        if video is not None and not video.is_file():
            error("视频不存在：%s" % video)
            return 2
        return cmd_doctor(home, cfg, home_explicit, format_error, video)

    if args.command == "report":
        return cmd_report(home, cfg, args.last, args.json, args.run_id)

    if args.command == "status":
        data = manifest.load(home)
        print(json.dumps({"home": str(home), "materials": len(data["materials"]),
                          "items": data["materials"]}, ensure_ascii=False, indent=2))
        return 0

    if args.command == "origins":
        if not args.id:
            error("origins 需要 --id")
            return 2
        item = manifest.find(manifest.load(home), args.id)
        if item is None:
            error("未找到素材：%s" % args.id)
            return 3
        try:
            result = origins.lookup(home, item)
        except (OSError, ValueError) as exc:
            error("无法读取本机素材来源记录：%s" % exc)
            return EXIT_FORMAT
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "rename":
        if not args.id or not args.label:
            error("rename 需要 --id 与 --label")
            return 2
        try:
            changed = manifest.rename(home, args.id, args.label)
        except manifest.CorruptManifestError as exc:
            error(str(exc)); return EXIT_REBUILD
        if not changed:
            error("未找到素材：%s" % args.id); return 3
        if not args.no_rebuild and not rebuild(home, cfg):
            error("展示名已更新，但播放页待更新：执行 pipeline.py rebuild --home \"<根目录>\"")
            return EXIT_REBUILD
        info("展示名已更新：%s" % args.label)
        return 0

    if args.command in ("relink", "replace"):
        if not args.id or not args.video:
            error("%s 需要 --id 与 --video" % args.command)
            return 2
        original_path = origins.absolute_input(args.video)
        rv = original_path.resolve()
        if not rv.is_file():
            error("视频不存在：%s" % rv.name)
            return 2
        cur = manifest.find(manifest.load(home), args.id)
        if cur is None:
            error("未找到素材：%s" % args.id); return 3
        curdesc = cur["current"]
        digest = identity.sha256_file(rv)
        expected_rev = int(cur.get("revision") or 1)
        expected_sha = str(curdesc.get("content_sha256") or "")
        target_rev = expected_rev + (1 if args.command == "replace" else 0)
        if args.command == "relink" and digest != expected_sha:
            error("新位置的内容与当前版本不同；relink 只接受同一内容摘要，"
                  "要换成新内容请用 replace。")
            return 2
        if args.command == "replace" and digest == expected_sha:
            # Same content as the visible version: creating a pending rN with
            # the SAME digest makes the input match BOTH versions and the
            # batch preflight fail with an ambiguity error. No-op instead.
            if args.cancel_pending:
                ok, why = manifest.cancel_pending(
                    home, args.id, expected_revision=expected_rev,
                    expected_sha256=expected_sha)
                if not ok:
                    error("放弃预留未提交：%s" % why)
                    return EXIT_GENERATE
                if not rebuild(home, cfg):
                    error("预留已放弃，但播放页待更新：执行 pipeline.py rebuild")
                    return EXIT_REBUILD
                info("%s；可见版本仍为 r%d（媒体、字幕与精读未改动）。"
                     % (why, expected_rev))
                return 0
            old = cur.get("pending") or {}
            if old:
                error("内容与当前可见版本 r%d 相同，无需替换；"
                      "但已登记另一个内容的待处理版本 r%d。"
                      "请先生成并发布它，或用 "
                      "replace --id <%s> --video <当前版本文件> "
                      "--cancel-pending 显式放弃该预留。"
                      % (expected_rev, int(old.get("revision") or
                                           expected_rev + 1), args.id))
                return 2
            info("内容与当前可见版本 r%d 相同，无需替换；"
                 "未创建待处理版本，也未改动清单与播放页。" % expected_rev)
            return 0
        if args.cancel_pending:
            error("--cancel-pending 需要传入与当前可见版本相同的文件；"
                  "本次输入内容不同，未作任何改动。")
            return 2
        token = (manifest.pending_token(args.id, target_rev, digest)
                 if args.command == "replace" else None)
        old_token = str((cur.get("pending") or {}).get("token") or "")
        try:
            if args.command == "relink" and rv == (home / curdesc["media"]["path"]).resolve():
                media = dict(curdesc["media"])
            else:
                # Explicit replacement and relocation create an independent file.
                media = identity.ingest_media(
                    home, rv, cfg, args.id, target_rev, digest, token=token, copy_only=True)
                if not media.get("path"):
                    raise RuntimeError("托管媒体路径为空")
                previous_origin = ((cur["pending"].get("media") or {}).get("origin_id")
                                   if args.command == "replace" and token == old_token else None)
                media["origin_id"] = previous_origin or origins.record(home, args.id, original_path, media)
        except (RuntimeError, OSError, ValueError, locks.LockTimeout) as exc:
            error("媒体入库或来源记录失败：%s" % exc); return EXIT_GENERATE
        try:
            if args.command == "relink":
                ok, why = manifest.relink(
                    home, args.id, media, expected_revision=expected_rev,
                    expected_sha256=expected_sha)
                out = ok
            else:
                ok, why, out = manifest.replace(
                    home, args.id, media, digest, token,
                    expected_revision=expected_rev,
                    expected_sha256=expected_sha,
                    target_revision=target_rev)
                if ok:
                    warn("replace 为实验性功能：只登记待处理新版本，"
                         "不会立即切换可见版本，避免新媒体配旧字幕。")
                    if old_token and old_token != token:
                        warn("检测到已有不同内容的待处理版本，本次已用独立暂存路径"
                             "生成新预留，旧预留与其产物自动作废（旧可见版本不受影响）。")
        except manifest.CorruptManifestError as exc:
            error(str(exc)); return EXIT_FORMAT
        if not ok:
            # Interleaving: r1 was read, r2 was published meanwhile. The
            # transaction refused; current version is intact and replayable.
            error("%s 未提交：%s" % (args.command, why))
            error("清单与播放页均未改动；暂存副本保留，重新执行同一条命令即可。")
            return EXIT_GENERATE
        if not rebuild(home, cfg):
            error("素材已更新，但播放页待更新：执行 pipeline.py rebuild --home \"<根目录>\"")
            return EXIT_REBUILD
        if args.command == "replace":
            info("replace 已登记待处理版本 r%d；可见版本仍为 r%d（旧版保持可播）。"
                 "用 add/batch 生成并校验 r%d 产物后才会切换。"
                 % (target_rev, expected_rev, target_rev))
        else:
            info("relink 完成：同一内容，素材身份与产物保持不变。")
        return 0

    if args.command == "rebuild":
        ok = rebuild(home, cfg)
        info("播放页重生成：%s" % ("成功" if ok else "失败"))
        return 0 if ok else EXIT_REBUILD

    if args.command == "transcribe":
        if not args.video:
            error("transcribe 需要 --video。")
            return 2
        return cmd_transcribe_only(home, cfg, origins.absolute_input(args.video), args.label)

    if args.command in ("align", "read", "complete"):
        if not args.id:
            error("%s 需要 --id。可从 status 查询素材 ID。" % args.command)
            return 2
        if args.command == "read":
            if args.label and not args.outline:
                error("仅改展示名称请用 rename；发布精读时可用 read --outline --label。")
                return 2
            return cmd_read_only(home, cfg, args.id, args.outline,
                                 rebuild_page=not args.no_rebuild, label=args.label)
        if args.command == "complete":
            return cmd_complete(home, cfg, args.id, args.align_dtype, args.outline)
        item = manifest.find(manifest.load(home), args.id)
        if item is None:
            error("未找到素材 ID。请先转写。")
            return 2
        state = versions.verify_published(home, cfg, item)
        if not state["alignment_pending"] and state["playable"]:
            info("已有可用字幕。需要重新对齐时使用 realign。")
            return 0 if ensure_player_current(home, cfg) else EXIT_REBUILD
        return cmd_realign(home, cfg, home / item["current"]["media"]["path"], args.align_dtype,
                           args.id, stage_only=True)

    if args.command == "realign":
        if not args.video:
            error("realign 需要 --video")
            return 2
        rv = Path(args.video).expanduser().resolve()
        if not rv.is_file():
            error("视频不存在：%s" % rv)
            return 2
        return cmd_realign(home, cfg, rv, args.align_dtype, args.id)

    if args.command == "remove":
        if not args.id:
            error("需要 --id")
            return 2
        try:
            ok = manifest.remove(home, args.id)
        except manifest.CorruptManifestError as exc:
            error(str(exc)); return EXIT_REBUILD
        if ok:
            built = rebuild(home, cfg)
            log(home, cfg, "REMOVE %s rebuild=%d" % (args.id, int(built)))
            if not built:
                error("素材已移除，但播放页待更新：执行 pipeline.py rebuild --home \"<根目录>\"")
                return EXIT_REBUILD
        info("移除 %s：%s" % (args.id, "成功" if ok else "未找到"))
        return 0 if ok else 3

    if args.command == "reset":
        try:
            manifest.reset(home)
        except manifest.CorruptManifestError as exc:
            error(str(exc)); return EXIT_REBUILD
        if not rebuild(home, cfg):
            error("清单已清空，但播放页待更新：执行 pipeline.py rebuild --home \"<根目录>\"")
            return EXIT_REBUILD
        log(home, cfg, "RESET")
        info("已清空素材清单")
        return 0

    # ---------------- add ----------------
    config.init_config(home)
    info("工作台根目录：%s%s" %
         (home, "" if home_explicit else
          "（默认；如需指定用 --home 或 MEDIA_WORKSPACE_HOME）"))
    if not args.video:
        error("add 需要 --video")
        return 2
    original_path = origins.absolute_input(args.video)
    video = original_path.resolve()
    if not video.is_file():
        error("视频不存在：%s" % video)
        return 2

    user_outline = None
    if args.outline:
        if args.no_generate or args.artifacts_dir or cfg["policy"]["on_missing"] != "auto_generate":
            error("--outline 需要渲染阅读页，请先登记素材，再用 add --outline 更新精读。")
            return 2
        try:
            user_outline, outline, renderer = load_user_outline(cfg, args.outline)
        except (ValueError, OSError) as exc:
            error("语义大纲校验失败：%s" % exc)
            return 2

    # ONE asset resolution shared by discover, generation and publishing.
    # --id resolves ambiguity explicitly, so classify's "multiple candidates"
    # error must not block an otherwise valid explicit target.
    cls = identity.classify_inputs(home, cfg, [video])
    if args.id:
        if cls["errors"]:
            warn("自动分类发现冲突，将按显式 --id 核验目标素材及内容指纹。")
        else:
            info("按指定的素材 ID 定位。")
    else:
        for msg in cls["errors"]:
            error(msg)
        if cls["errors"] or not cls["items"]:
            return 2
    item = (cls["items"][0] if cls["items"] else
            {"video": video, "existing": None, "match_kind": "none",
             "digest": identity.sha256_file(video), "stem": video.stem,
             "size": video.stat().st_size, "action": "new"})
    try:
        data = manifest.load_for_write(home)
    except manifest.CorruptManifestError as exc:
        error(str(exc)); return EXIT_REBUILD
    # `--artifacts-dir` is always interpreted relative to the product root.
    # An absolute path INSIDE the root is normalised; outside the root (or a
    # path escaping via `..`) is rejected before any file is written.
    artifacts_dir = None
    if args.artifacts_dir:
        raw = Path(args.artifacts_dir).expanduser()
        root = Path(home).resolve()
        try:
            resolved = (raw if raw.is_absolute() else root / raw).resolve()
            rel = resolved.relative_to(root)
        except (ValueError, OSError):
            error("--artifacts-dir 必须位于工作台根目录内：%s" % raw)
            return 2
        if any(part == ".." for part in raw.parts) or str(rel) == ".":
            error("--artifacts-dir 不能是根目录本身或包含越界段：%s" % raw)
            return 2
        artifacts_dir = rel.as_posix()
        if artifacts_dir != str(args.artifacts_dir).replace("\\", "/"):
            info("已把产物目录规范为工作台相对路径：%s" % artifacts_dir)
    job = identity.resolve_asset_job(
        home, cfg, video, data=data, key=args.id, classified=item,
        artifacts_dir=artifacts_dir,
        artifacts_prefix=args.artifacts_prefix)
    if not job["ok"]:
        error(job["error"]); return 2
    job["original_path"] = original_path
    if job["existing"] and not job["needs_publish"] and layout.subtitle_pending(job["existing"]["current"]):
        if args.no_generate:
            info("素材已登记，字幕待生成。可使用 align、read 或 complete 继续。")
            return 0 if args.no_rebuild or ensure_player_current(home, cfg) else EXIT_REBUILD
        if args.outline:
            return cmd_read_only(home, cfg, job["asset_id"], args.outline,
                                 rebuild_page=not args.no_rebuild, label=args.label)
        return cmd_complete(home, cfg, job["asset_id"], args.align_dtype, None,
                            rebuild_page=not args.no_rebuild)
    if args.artifacts_dir and job["existing"] is not None:
        error("--artifacts-dir 只用于首次导入已生成产物；该输入已匹配清单中的"
              "素材，后续定位一律读 current.artifacts。")
        return 2
    import_mode = bool(job["explicit_import"])
    if import_mode:
        # The explicit directory is an INPUT SOURCE only. Copy every core
        # product into this material's own UUID attempt directory under the
        # `source` prefix, then publish from there. An arbitrary root-level
        # directory can never become `current.artifacts.dir`.
        src = job.get("import_source") or {}
        src_dir = Path(home) / str(src.get("dir") or "")
        src_prefix = str(src.get("prefix") or "source")
        dst_dir = Path(home) / job["artifact_dir"]
        if not _single_filename(src_prefix):
            error("--artifacts-prefix 必须是单个文件名前缀")
            return 2
        try:
            transcript, subtitle = (
                src_dir / config.named(cfg, kind, src_prefix) for kind in CRITICAL)
            if not transcript.is_file() or not subtitle.is_file():
                error("显式导入源目录必须同时包含逐字稿和字幕：%s" % src_dir)
                return 2
            fmt = versions.parse_subtitle(
                subtitle.read_text(encoding="utf-8-sig"), subtitle.suffix)
            if not fmt["valid"]:
                error("显式导入的字幕校验未通过：%s" % fmt["reason"])
                return EXIT_GENERATE
            dst_dir.mkdir(parents=True, exist_ok=True)
            for kind, pattern in cfg["naming"].items():
                name = pattern.format(stem=src_prefix)
                f = src_dir / name
                if not f.is_file():
                    continue
                target = dst_dir / pattern.format(stem=job["artifact_prefix"])
                if f.resolve() != target.resolve():
                    shutil.copy2(f, target)
            for kind, pattern in (cfg.get("extra_products") or {}).items():
                f = src_dir / pattern.format(stem=src_prefix)
                if f.is_file():
                    t = dst_dir / pattern.format(stem=job["artifact_prefix"])
                    if f.resolve() != t.resolve():
                        shutil.copy2(f, t)
        except (OSError, UnicodeError) as exc:
            error("显式导入产物无法复制进 UUID 尝试目录：%s" % exc)
            retain_unpublished_attempt(home, cfg, job)
            return EXIT_GENERATE
        info("首次导入已生成产物：源目录 %s（前缀 %s）已复制进 %s（前缀 %s），"
             "不补跑上游生成。" % (src.get("dir"), src_prefix,
                                job["artifact_dir"], job["artifact_prefix"]))
    asset_id = job["asset_id"]
    revision = job["target_revision"]
    if job["source_digest"] != job["expected_sha256"]:
        error("传入视频与目标版本的内容指纹不一致；拒绝把该输入的产物发布给"
              "另一版本。请用 --id 指定目标素材、传入待处理版本对应文件，"
              "或用 replace 登记新版本。")
        return 2
    if user_outline is not None:
        try:
            summary = summarize_outline(renderer, outline, media_info(video)[0] or None,
                                        identity.job_product(home, cfg, job, "transcript"))
        except (ValueError, OSError) as exc:
            error("语义大纲校验失败：%s" % exc)
            return 2
        print_outline_summary(summary)
    if job["pending_hint"]:
        info("该素材已有待处理新版本；本次输入匹配的是当前可见版本 r%d，"
             "只处理可见版本。要生成新版本请传入待处理版本对应文件。" % revision)

    # LIFECYCLE-FIRST resolution for a pending version (P0/P1):
    #   * a STRICTLY VALID, fully matched proof  -> consume & publish ONLY;
    #   * no valid proof + generation allowed   -> a FRESH isolated attempt
    #     directory, so no stale outline / reading page can be carried over;
    #   * no valid proof + skipped generation   -> keep r1, return retryable.
    pending = bool(job["needs_publish"])
    consume_proof = False
    add_result_dir = "%s/receipts/add-%d-%s" % (
        cfg["layout"]["cache"], os.getpid(), uuid.uuid4().hex[:8])
    if pending:
        proved = versions.proof_job(home, cfg, job)
        gen_allowed = (not args.no_generate and not import_mode
                       and cfg["policy"]["on_missing"] == "auto_generate")
        if proved is not None:
            if args.outline:
                error("该待处理版本已有有效完成证明，本次不会再生成，"
                      "所以 --outline 不会生效。可执行的两步：")
                error("  1) 先执行 add --id %s --video <待处理版本文件> "
                      "--no-generate 发布已签发版本；" % asset_id)
                error("  2) 再执行 add --id %s --video <新可见版本文件> "
                      "--outline <大纲.json> 重渲染阅读版。" % asset_id)
                error("或去掉 --no-generate 并重新生成，"
                      "让本次大纲随新的独立尝试一起签发。")
                return 2
            job = proved
            consume_proof = True
            info("检测到待发布版本 r%d 的有效完成证明（attempt=%s）："
                 "只验证并发布，不启动模型、不重新生成。"
                 % (revision, proved.get("attempt_id") or "-"))
        elif gen_allowed:
            try:
                job = new_generation_job(home, cfg, job,
                                         result_dir=add_result_dir,
                                         user_outline=user_outline)
            except (OSError, RuntimeError) as exc:
                error("无法为待处理版本创建独立生成目录：%s" % exc)
                return EXIT_GENERATE
            info("待处理版本 r%d 使用独立生成目录 %s（attempt=%s）；"
                 "本次大纲/精读一律由本次逐字稿生成。"
                 % (revision, job["artifact_dir"], job["attempt_id"]))

    # Shared structured completion assessment (planner / generator / commit).
    # Imported products are judged ONLY on files + format + media facts; a
    # historical meta.ok / completion marker / input digest is NOT required.
    lenient = import_mode or (job["existing"] is not None and not pending)
    allow_gen = (not args.no_generate and not import_mode and not consume_proof
                 and cfg["policy"]["on_missing"] == "auto_generate")

    def acceptable(st: dict) -> bool:
        if lenient:
            return bool(st["critical_ok"]
                        and st["formats"]["subtitle"]["valid"]
                        and st["digest_ok"])
        return bool(st["ok"])

    entry, _ = discover.for_job(home, cfg, job)
    status0 = versions.assess(home, cfg, job, require_marker=False)
    missing = [k for k, s in status0["products"].items() if not s["present"]]
    info("发现产物：%s" % ("缺 " + ", ".join(missing) if missing else "文件已齐全"))
    if pending:
        info("检测到待处理新版本 r%d：%s，校验通过后才切换可见版本。"
             % (revision, ("消费已有完成证明" if consume_proof
                           else "产物写入本次独立尝试目录 " + job["artifact_dir"])))
        if allow_gen and not consume_proof:
            # A pending version is produced by THIS run inside a FRESH attempt
            # directory. Regenerate the COMPLETE product set (not just the two
            # critical files) so a stale outline / reading page from a failed
            # attempt can never be picked up or laundered into a new proof.
            missing = list(dict.fromkeys(list(missing) + list(cfg["naming"])))
    if not acceptable(status0) and allow_gen and not lenient and not pending:
        missing = list(dict.fromkeys(list(missing) + list(CRITICAL)))
        info("上一轮产物未完成（%s），将重新生成关键产物。" %
             "；".join(status0["reasons"]))

    # P0 fix: an injected / updated semantic outline used to be silently
    # ignored when every product already existed ("exists => skip"), leaving a
    # stale reading.html behind. Mark `reading` as pending so generate_missing
    # re-runs render.py ONLY -- it is not a CRITICAL product, so ASR never
    # re-runs and the injected outline is never overwritten by quick_outline.py.
    # Detection covers both an explicit --outline and an Agent editing the
    # outline.json in place (mtime newer than the reading page).
    will_generate = allow_gen
    outline_p = identity.job_product(home, cfg, job, "outline")
    reading_p = identity.job_product(home, cfg, job, "reading")
    transcript_p = identity.job_product(home, cfg, job, "transcript")
    injected = bool(args.outline)
    stale = False
    if not injected and outline_p.is_file() and reading_p.is_file():
        try:
            stale = outline_p.stat().st_mtime > reading_p.stat().st_mtime
        except OSError:
            pass
    if (will_generate and (injected or stale) and transcript_p.is_file()
            and "reading" not in missing):
        missing = missing + ["reading"]
        info("大纲已更新，将重新渲染阅读版。")
        log(home, cfg, "OUTLINE rerender=1 injected=%d stale=%d" %
            (int(injected), int(stale)))

    # Remember whether THIS run really transcribed, so the dtype notice never
    # reports a stale precision from a previous run on already-complete files.
    need_asr = (any(k in missing for k in CRITICAL) and will_generate)
    requested_dtype = None if args.align_dtype == "auto" else args.align_dtype
    rp_plan = {}
    if need_asr:
        duration, input_size = media_info(video)
        res = resources(cfg)
        if res is not None:
            rp_plan = res.plan(res.probe(), "timestamps", duration, input_size,
                               jobs=1, dtype=requested_dtype)
            info("单路内存规划 %.2f GiB（%s），对齐精度 %s" %
                 (rp_plan["per_job_bytes"] / 2**30, budget_source_label(rp_plan),
                  rp_plan["dtype"].upper()))
        if rp_plan.get("dtype") == "bf16":
            announce_dtype_risk(home, cfg, duration, rp_plan)
        else:
            announce_runtime(cfg, duration, rp_plan)

    # A FULL generation on a non-pending job (brand-new material or a repair
    # of a published version) also gets its OWN isolated attempt + bound task
    # receipt, so a half-written set can never enter the visible directory.
    # Outline-only re-rendering deliberately stays in place (no ASR).
    if need_asr and not job.get("task_id"):
        try:
            job = new_generation_job(home, cfg, job,
                                     result_dir=add_result_dir, user_outline=user_outline)
        except (OSError, RuntimeError) as exc:
            error("无法创建独立生成目录：%s" % exc)
            return EXIT_GENERATE
        entry, _ = discover.for_job(home, cfg, job)
        status0 = versions.assess(home, cfg, job, require_marker=False)
        missing = list(cfg["naming"])
        info("本次完整生成使用独立尝试目录 %s（attempt=%s），"
             "只有本次成功回执指向的产物才会提交。"
             % (job["artifact_dir"], job["attempt_id"]))

    if user_outline is not None and not pending and not need_asr:
        dst = identity.job_product(home, cfg, job, "outline")
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(user_outline)
        except OSError as exc:
            error("语义大纲注入失败：%s" % exc)
            return 2
        info("已注入语义大纲（目标版本 r%d）" % revision)

    gen_ok = True
    generated_this_run = False
    if missing and allow_gen:
        entry, missing, gen_ok = generate_missing(
            home, cfg, Path(job["generation_input"]), entry, missing,
            rp_plan.get("dtype", requested_dtype), job)
        generated_this_run = bool(gen_ok)
    elif (args.no_generate or import_mode) and missing:
        info("已指定 --no-generate 或首次导入已有产物，跳过补跑")

    # SIGNING POLICY (P0):
    #   * only a run that REALLY generated products may sign a new proof;
    #   * --no-generate / import / plain re-registration can only CONSUME an
    #     already-valid, strictly matched proof;
    #   * a missing / corrupt / mismatched marker keeps r1 + pending intact.
    if pending and generated_this_run:
        pre = versions.assess(home, cfg, job, require_marker=False)
        if not pre["ok"]:
            error("本轮生成结果未完成性校验：**未签发完成证明，也未发布**。")
            error("；".join(pre["reasons"]))
            return EXIT_GENERATE
        try:
            attempt = versions.sign_completion(home, cfg, job, pre)
        except RuntimeError as exc:
            error("签发失败：%s。上一版保持可播，请重新生成。" % exc)
            return EXIT_GENERATE
        info("已签发完成证明 attempt=%s；提交时重新核验产物哈希。" % attempt)
        final = versions.assess(home, cfg, job, require_marker=True)
    elif pending:
        final = versions.assess(home, cfg, job, require_marker=True)
        if final["marker_state"] != "matched":
            error("待处理版本没有有效的完成证明（%s：%s）。" %
                  (final["marker_state"], final["marker_note"]))
            error("已保留上一版与 pending，清单和播放页均未改动。"
                  "请去掉 --no-generate 重新生成，或重跑 add / batch。")
            log(home, cfg, "FAIL ADD no-valid-proof state=%s"
                % final["marker_state"])
            return EXIT_GENERATE
    else:
        final = versions.assess(home, cfg, job, require_marker=False)

    critical = [k for k in CRITICAL
                if not final["products"].get(k, {}).get("present")]
    if not acceptable(final) and not critical:
        critical = list(CRITICAL)
    if not gen_ok or critical:
        error("素材未完整生成，**未登记到 manifest，也未重建播放页**。")
        if final["reasons"]:
            error("产物校验：%s" % "；".join(final["reasons"]))
        error("缺少关键产物：%s" % (", ".join(critical) if critical else "上游子进程失败"))
        error("排查：查看 %s 末尾；修复后可重新执行同一条 add 命令（幂等）。" %
              log_path(home, cfg))
        try:
            tail = log_path(home, cfg).read_text(encoding="utf-8")[-6000:]
        except OSError:
            tail = ""
        if any(k in tail for k in ("not enough memory", "OutOfMemory",
                                   "out of memory", "CUDA error", "OOM")):
            error("日志显示内存不足：关闭其他占内存的程序后重跑；"
                  "或按稳妥工作流先单独转写（含字级对齐）再 add。")
        else:
            error("或按 workflow.md「稳妥工作流」先单独转写，再 add。")
        log(home, cfg, "FAIL ADD critical=%s gen_ok=%s" %
            (",".join(critical) or "-", gen_ok))
        retain_unpublished_attempt(home, cfg, job)
        return EXIT_GENERATE

    optional = [k for k in missing if k not in CRITICAL]
    if optional:
        info("可选产物仍缺：%s（对应能力显示空态）" % ", ".join(optional))

    label = args.label or job["label"]
    entry["label"] = label
    entry = discover.from_meta(home, entry, cfg, job)
    ok, why, saved = commit_entry(
        home, cfg, job, entry, label=args.label or None,
        allow_label=bool(args.label), outline_title=outline.get("title") if user_outline is not None else None)
    if not ok:
        error("素材未登记：%s。%s" %
              (why, "旧版本保持可播。" if job["needs_publish"] else ""))
        error("清单与播放页均未改动；修复后可重新执行同一条 add 命令（幂等）。")
        log(home, cfg, "FAIL ADD commit=%s" % why)
        retain_unpublished_attempt(home, cfg, job)
        return EXIT_GENERATE
    if job["needs_publish"]:
        info("新版本 r%d 已校验并切换为可见版本（媒体、字幕与精读同批发布）。"
             % revision)
    count = len(manifest.load(home)["materials"])
    info("登记 %s（%s），根目录共 %d 条" %
         (saved.get("id") or manifest.key_of(saved),
          saved.get("label") or label, count))
    if args.no_rebuild:
        info("本次登记已完成；批量更新后运行 rebuild 刷新播放页。")
    else:
        if not rebuild(home, cfg):
            log(home, cfg, "FAIL rebuild")
            return EXIT_REBUILD
        info("完成：%s" % (Path(home) / cfg["layout"]["player"]))
    log(home, cfg, "ADD ok=1 optional_missing=%s" % (",".join(optional) or "-"))
    if need_asr:
        dtype_notice(home, cfg, effective_dtype(home, cfg, job), duration, True)
    # Receipts are transient evidence; do not leave absolute output paths in
    # the product root after a successful commit.
    try:
        shutil.rmtree(Path(home) / add_result_dir)
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
