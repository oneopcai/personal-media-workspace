#!/usr/bin/env python3
"""Cross-platform resource probe, budget model, parallel planner and raw-data log.

Design goals
------------
* Never hardcode one OS. Windows uses ctypes GlobalMemoryStatusEx, Linux reads
  /proc/meminfo, macOS uses sysctl/vm_stat; anything unavailable is recorded as
  ``unavailable`` and MUST NOT abort the caller.
* psutil is used when present (it is already in requirements.txt), but every
  essential number can be obtained with the standard library alone.
* Numbers written into BASELINES are MEASURED peaks, not estimates with extra
  safety margins. They are reference values, overridable by environment.
* Input FILE SIZE does not drive runtime memory (audio is decoded to a fixed
  16 kHz mono float32 array); DURATION does. Both are recorded so an Agent can
  calibrate the model from resource-log.jsonl.
* Nothing here ever writes a path, filename, stem or transcript text.

CLI
---
  python resources.py --json
  python resources.py --plan --mode timestamps --duration 2642 \
      --input-bytes 527000000 --jobs 3
  python resources.py --show-log --limit 20
  python resources.py --selftest
"""
from __future__ import annotations

import argparse
import copy
import ctypes
import datetime as _dt
import json
import math
import os
import re
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

try:
    import psutil  # optional; standard-library fallbacks cover the essentials
except ImportError:  # pragma: no cover
    psutil = None

GIB = 1024 ** 3
MIB = 1024 ** 2
SAMPLE_RATE = 16000
WAV_BYTES_PER_SEC = SAMPLE_RATE * 4          # float32 mono
TEMP_AUDIO_BYTES_PER_SEC = SAMPLE_RATE * 2   # PCM s16le mono
TEMP_WAV_MAX_SECONDS = (2**32 - 4096) // TEMP_AUDIO_BYTES_PER_SEC
MEMORY_MARGIN_BYTES = 64 * MIB
DISK_MARGIN_BYTES = 256 * MIB
BASELINE_MEASURED_AT_SEC = 110.5              # clip used for the peak measurements
CORES_PER_JOB = 4                             # empirical, overridable
GPU_SHARED_LIMIT = 2                          # concurrent jobs on one shared GPU

# Measured 2026-11-13 on Intel Core Ultra 5 125H / 31.5 GB / Arc iGPU,
# torch 2.15.0+cpu, OpenVINO GPU ASR, chunk_sec=60.
# Values are PEAK process-tree RSS (or system-available drop), no extra margin.
BASELINES: dict[str, dict] = {
    "plain": {
        "rss_peak_bytes": int(4.08 * GIB),
        "available_drop_bytes": int(4.00 * GIB),
        "note": "ASR only, no aligner",
    },
    "timestamps/fp32": {
        "rss_peak_bytes": int(6.14 * GIB),
        "available_drop_bytes": int(6.11 * GIB),
        "note": "ASR + ForcedAligner float32 (fastest, highest memory)",
    },
    "timestamps/bf16": {
        "rss_peak_bytes": int(4.08 * GIB),
        "available_drop_bytes": int(4.02 * GIB),
        "note": "ASR + ForcedAligner bfloat16, measured 4172.8 MB peak; "
                "low memory but ~7x slower alignment on CPU",
    },
}

# Isolated from_pretrained measurements, kept for the dtype decision.
ALIGNER_LOAD_PEAK = {"fp32": int(5.72 * GIB), "bf16": int(0.72 * GIB)}
_BASELINE_DEFAULTS = copy.deepcopy(BASELINES)
# Starting planning allowances, in GiB. This is a CPU-first budget, calibrated
# on the current machine as full runs are reported.
TRANSFORMERS_BUDGET_GIB = {"plain": 6.0, "timestamps/fp32": 8.75, "timestamps/bf16": 6.5}
# Initial CPU planning references, including room above observed process RSS.
# These are not validated minimum available-memory thresholds.
STAGED_BUDGET_GIB = {"stage-asr": 6.25, "stage-align/fp32": 6.25, "stage-align/bf16": 5.0}
STAGED_MEMORY_MARGIN_BYTES = 256 * MIB
# Windows Transformers CPU development observations. A small tolerance is
# for probe jitter; the full planning budget still includes headroom.
STAGE_TRIAL_REFERENCE_GIB = {"stage-asr": 5.89, "stage-align/fp32": 5.63, "stage-align/bf16": 2.45}
STAGE_PROBE_TOLERANCE = 64 * MIB
EXIT_MODEL_MEMORY = 10


def is_memory_error(exc: BaseException) -> bool:
    while exc is not None:
        if isinstance(exc, MemoryError) or type(exc).__name__ == "OutOfMemoryError":
            return True
        if isinstance(exc, OSError) and (exc.errno == 12 or getattr(exc, "winerror", None) in (8, 14, 1455)):
            return True
        if re.search(r"\bout of memory\b|can't allocate memory|cannot allocate memory|"
                     r"not enough memory|paging file is too small|bad allocation|std::bad_alloc|"
                     r"\b(?:can not|cannot|can't) allocate \d+ bytes for USM\b|CL_MEM_OBJECT_ALLOCATION_FAILURE",
                     str(exc), re.I):
            return True
        exc = exc.__cause__
    return False
# Sampled process-tree RSS during cold load on Windows, Intel Core Ultra 5 125H.
TRANSFORMERS_CPU_LOAD_PEAK_GIB = {"plain": 5.81, "timestamps/fp32": 8.72, "timestamps/bf16": 5.81}


def asr_profile() -> tuple[str, str]:
    backend = os.environ.get("MEDIA_ASR_BACKEND", "transformers").strip().lower() or "transformers"
    device = os.environ.get("MEDIA_ASR_DEVICE", "auto").strip().lower() or "auto"
    if backend == "transformers" and device == "auto":
        device = "cpu"
    return backend, device


def stage_reference_bytes(stage: str, dtype: str) -> tuple[int, int]:
    key = "stage-asr" if stage == "asr" else f"stage-align/{dtype}"
    if stage == "asr" and asr_profile() == ("openvino", "gpu"):
        reference = BASELINES["plain"]["rss_peak_bytes"]
        return reference + STAGED_MEMORY_MARGIN_BYTES, reference
    return int(STAGED_BUDGET_GIB[key] * GIB), int(STAGE_TRIAL_REFERENCE_GIB[key] * GIB)


def _env_float(name: str, default: float | None = None) -> float | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_bytes(name: str) -> int | None:
    v = _env_float(name)
    return int(v * GIB) if v is not None else None


def override_baselines() -> None:
    """Apply machine-specific calibration without editing code.

    Always rebuilds from the immutable measured defaults, so a transient
    environment override can never permanently mutate the module state.
    """
    for key in BASELINES:
        BASELINES[key].clear()
        BASELINES[key].update(_BASELINE_DEFAULTS[key])
    for key, env_name in (("plain", "MEDIA_BASELINE_PLAIN_GIB"),
                          ("timestamps/fp32", "MEDIA_BASELINE_TS_FP32_GIB"),
                          ("timestamps/bf16", "MEDIA_BASELINE_TS_BF16_GIB")):
        v = _env_bytes(env_name)
        if v:
            BASELINES[key]["rss_peak_bytes"] = v
            BASELINES[key]["available_drop_bytes"] = v
            BASELINES[key]["note"] = "overridden by " + env_name


# ---------------------------------------------------------------------------
# Pure parsers (independently unit-testable on any OS)
# ---------------------------------------------------------------------------

def parse_meminfo(text: str) -> dict:
    """Parse Linux /proc/meminfo. Values are kB -> bytes."""
    out: dict[str, int] = {}
    keys = ("MemTotal", "MemAvailable", "MemFree", "SwapTotal", "SwapFree",
            "CommitLimit", "Committed_AS", "Buffers", "Cached")
    for line in text.splitlines():
        if ":" not in line:
            continue
        k, _, rest = line.partition(":")
        k = k.strip()
        if k not in keys:
            continue
        parts = rest.strip().split()
        if parts and parts[0].lstrip("-").isdigit():
            out[k] = int(parts[0]) * 1024
    return out


def parse_vm_stat(text: str, page_size: int = 4096) -> dict:
    """Parse macOS vm_stat free/speculative pages into bytes."""
    out: dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        k, _, rest = line.partition(":")
        num = rest.strip().split(".")[0].replace(" ", "")
        if num.isdigit():
            out[k.strip()] = int(num) * page_size
    free = out.get("Pages free", 0) + out.get("Pages speculative", 0)
    out["free_bytes"] = free
    return out


def parse_nvidia_smi(text: str) -> list[dict]:
    """Parse `nvidia-smi --query-gpu=name,memory.total --format=csv,noheader`."""
    gpus = []
    for line in text.splitlines():
        if "," not in line:
            continue
        name, _, mem = line.partition(",")
        gpus.append({"type": "GPU", "name": name.strip(),
                     "memory_total": mem.strip()})
    return gpus


def _windows_commit() -> dict:
    """Windows: available COMMIT (page file) is the real OOM predictor."""
    if not hasattr(ctypes, "windll"):
        return {}

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    m = MEMORYSTATUSEX()
    m.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    try:
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
            return {}
    except (AttributeError, OSError):
        return {}
    return {"total_phys": int(m.ullTotalPhys), "available_phys": int(m.ullAvailPhys),
            "commit_limit": int(m.ullTotalPageFile),
            "commit_available": int(m.ullAvailPageFile)}


def _run(cmd: list[str], timeout: float = 4.0) -> str:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           check=False)
        return p.stdout or ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _cpu_model(system: str) -> str:
    if system == "Linux":
        try:
            for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
                if line.lower().startswith("model name"):
                    return line.partition(":")[2].strip()[:120]
        except OSError:
            pass
    elif system == "Darwin":
        return _run(["sysctl", "-n", "machdep.cpu.brand_string"]).strip()[:120]
    elif system == "Windows":
        return (os.environ.get("PROCESSOR_IDENTIFIER") or
                platform.processor() or "")[:120]
    return platform.processor() or ""


def _accelerators() -> list[dict]:
    found: list[dict] = []
    if asr_profile()[0] == "openvino":
        try:
            import openvino as ov
            core = ov.Core()
            for dev in core.available_devices:
                try:
                    name = str(core.get_property(dev, "FULL_DEVICE_NAME"))
                except Exception:
                    name = dev
                found.append({"type": dev, "name": name[:120]})
        except Exception:
            pass
    if shutil.which("nvidia-smi"):
        for g in parse_nvidia_smi(_run(
                ["nvidia-smi", "--query-gpu=name,memory.total",
                 "--format=csv,noheader"])):
            found.append(g)
    if platform.system() == "Darwin" and platform.machine() == "arm64":
        found.append({"type": "AppleSilicon", "name": "Apple Silicon (unified memory)"})
    # de-duplicate by (type, name)
    seen, uniq = set(), []
    for a in found:
        key = (a["type"], a["name"])
        if key not in seen:
            seen.add(key)
            uniq.append(a)
    return uniq


def probe() -> dict:
    """Snapshot of host resources. Never raises; missing items are null."""
    system = platform.system()
    out: dict = {
        "schema": 1,
        "ts": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "os": {"system": system, "release": platform.release(),
               "machine": platform.machine(), "python": platform.python_version()},
        "cpu": {"logical": os.cpu_count() or 1, "model": _cpu_model(system)},
        "memory": {"total_bytes": None, "available_bytes": None,
                   "commit_limit_bytes": None, "commit_available_bytes": None,
                   "swap_free_bytes": None},
        "disk": {"free_bytes": None, "total_bytes": None},
        "accelerators": [],
        "sources": [],
    }
    try:
        out["disk"]["free_bytes"] = shutil.disk_usage(Path.home()).free
        out["disk"]["total_bytes"] = shutil.disk_usage(Path.home()).total
        out["sources"].append("shutil.disk_usage")
    except OSError:
        pass

    if psutil is not None:
        try:
            vm = psutil.virtual_memory()
            out["memory"]["total_bytes"] = int(vm.total)
            out["memory"]["available_bytes"] = int(vm.available)
            sw = psutil.swap_memory()
            out["memory"]["swap_free_bytes"] = int(sw.free)
            out["sources"].append("psutil")
        except Exception:
            pass

    try:
        if system == "Windows":
            w = _windows_commit()
            if w:
                for k, target in (("total_phys", "total_bytes"),
                                  ("available_phys", "available_bytes"),
                                  ("commit_limit", "commit_limit_bytes"),
                                  ("commit_available", "commit_available_bytes")):
                    if out["memory"][target] is None or target.endswith("commit_available_bytes"):
                        out["memory"][target] = w[k]
                out["sources"].append("ctypes.GlobalMemoryStatusEx")
        elif system == "Linux":
            mi = parse_meminfo(Path("/proc/meminfo").read_text(encoding="utf-8"))
            out["memory"]["total_bytes"] = mi.get("MemTotal")
            out["memory"]["available_bytes"] = mi.get("MemAvailable") or mi.get("MemFree")
            out["memory"]["commit_limit_bytes"] = mi.get("CommitLimit")
            if mi.get("CommitLimit") is not None and mi.get("Committed_AS") is not None:
                out["memory"]["commit_available_bytes"] = max(
                    0, mi["CommitLimit"] - mi["Committed_AS"])
            out["memory"]["swap_free_bytes"] = mi.get("SwapFree")
            out["sources"].append("/proc/meminfo")
        elif system == "Darwin":
            total = _run(["sysctl", "-n", "hw.memsize"]).strip()
            if total.isdigit():
                out["memory"]["total_bytes"] = int(total)
            page = _run(["sysctl", "-n", "hw.pagesize"]).strip()
            vs = parse_vm_stat(_run(["vm_stat"]), int(page) if page.isdigit() else 4096)
            if out["memory"]["available_bytes"] is None:
                out["memory"]["available_bytes"] = vs.get("free_bytes")
            swap = _run(["sysctl", "-n", "vm.swapusage"]).strip()
            out["sources"].append("sysctl/vm_stat")
    except Exception as exc:  # never let preflight break the main flow
        out["probe_error"] = type(exc).__name__

    try:
        out["accelerators"] = _accelerators()
    except Exception:
        pass
    out["cpu"]["physical"] = (psutil.cpu_count(logical=False)
                              if psutil is not None else None)
    return out


# ---------------------------------------------------------------------------
# Budget model / planning
# ---------------------------------------------------------------------------

def usable_bytes(p: dict) -> int | None:
    """The tighter of available physical RAM and available commit."""
    m = p.get("memory", {})
    vals = [m.get("available_bytes"), m.get("commit_available_bytes")]
    vals = [v for v in vals if isinstance(v, int) and v >= 0]
    return min(vals) if vals else None


def memory_status(available: int | None, required: int) -> str:
    if available is None:
        return "unknown"
    if available >= required:
        return "ok"
    return "tight" if available > 0 and required - available <= MEMORY_MARGIN_BYTES else "low"


def _volume_space(path: Path) -> tuple[int | None, int | None]:
    try:
        path = path.resolve()
        while not path.exists() and path != path.parent:
            path = path.parent
        return path.stat().st_dev, shutil.disk_usage(path).free
    except OSError:
        return None, None


def video_capacity(home: Path, memory_plan: dict, input_bytes: int = 0,
                   duration_sec: float = 0.0) -> dict:
    """Single-video planning envelope assuming material import copies the source."""
    workspace_device, workspace_free = _volume_space(home)
    temp_device, temp_free = _volume_space(Path(tempfile.gettempdir()))
    shared = workspace_device == temp_device if None not in (workspace_device, temp_device) else None
    mem = memory_plan["budget_bytes"]
    base = memory_plan["planning_baseline_bytes"]
    staged = memory_plan.get("load_mode") == "staged" or memory_plan.get("stream_audio") is True
    memory_seconds = (None if mem is None else 0 if mem < base else None if staged else
                      int(BASELINE_MEASURED_AT_SEC + (mem - base) // WAV_BYTES_PER_SEC))
    work_budget = None if workspace_free is None else max(0, workspace_free - DISK_MARGIN_BYTES)
    temp_budget = None if temp_free is None else max(0, temp_free - DISK_MARGIN_BYTES)
    temp_bytes = math.ceil(duration_sec * TEMP_AUDIO_BYTES_PER_SEC) + 4096
    disk_seconds = None
    if temp_budget is not None and shared is not None:
        audio_budget = min(temp_budget, work_budget) - input_bytes if shared else temp_budget
        disk_seconds = max(0, (audio_budget - 4096) // TEMP_AUDIO_BYTES_PER_SEC)
    known = [s for s in (memory_seconds, disk_seconds, TEMP_WAV_MAX_SECONDS) if s is not None]
    import_cap = None
    if work_budget is not None and temp_budget is not None and shared is not None:
        max_when_copying = min(temp_budget, work_budget) - temp_bytes if shared else work_budget
        import_cap = (max(0, max_when_copying)
                      if temp_budget >= temp_bytes and duration_sec <= TEMP_WAV_MAX_SECONDS else 0)
    return {
        "workspace_free_bytes": workspace_free, "temp_free_bytes": temp_free, "shared_volume": shared,
        "disk_reserve_bytes": DISK_MARGIN_BYTES, "memory_duration_sec": memory_seconds,
        "temp_duration_sec": disk_seconds, "wav_format_limit_sec": TEMP_WAV_MAX_SECONDS,
        "planned_duration_ceiling_sec": min(known) if disk_seconds is not None
        and (memory_seconds is not None or staged and mem is not None) else None,
        "assumed_copy_bytes": input_bytes, "temp_audio_disk_bytes": temp_bytes if duration_sec else None,
        "audio_array_bytes": math.ceil(duration_sec * WAV_BYTES_PER_SEC) if duration_sec else None,
        "max_copy_bytes_for_duration": import_cap if duration_sec else None,
    }


def estimate(mode: str, dtype: str, duration_sec: float,
             input_bytes: int | None = None) -> dict:
    """Per-job memory for ONE transcription job.

    Runtime memory = measured baseline + waveform delta for duration.
    Compressed input size affects decode time/disk only, NOT runtime memory,
    because every input is decoded to 16 kHz mono float32 first.
    """
    override_baselines()
    key = "plain" if mode == "plain" else "timestamps/" + dtype
    base = BASELINES.get(key, BASELINES["timestamps/fp32"])
    if asr_profile()[0] == "transformers" and not base["note"].startswith("overridden"):
        base = {"rss_peak_bytes": int(TRANSFORMERS_BUDGET_GIB[key] * GIB),
                "note": "Provisional Transformers memory budget"}
    if mode in ("stage-asr", "stage-align"):
        key = mode if mode == "stage-asr" else f"stage-align/{dtype}"
        phase = "asr" if mode == "stage-asr" else "align"
        base = {"rss_peak_bytes": stage_reference_bytes(phase, dtype)[0],
                "note": "Staged model execution budget"}
    wav_delta = (0 if mode in ("stage-asr", "stage-align") else
                 max(0.0, duration_sec - BASELINE_MEASURED_AT_SEC) * WAV_BYTES_PER_SEC)
    wav_total = duration_sec * WAV_BYTES_PER_SEC
    return {
        "key": key,
        "baseline_rss_bytes": base["rss_peak_bytes"],
        "baseline_note": base["note"],
        "wav_bytes": int(wav_total),
        "wav_delta_from_baseline_bytes": int(wav_delta),
        "per_job_bytes": int(base["rss_peak_bytes"] + wav_delta),
        "input_bytes": input_bytes,
        "duration_sec": duration_sec,
        "input_size_affects_memory": False,
        "input_size_affects": "decode time and disk space only",
    }


def workspace_home() -> Path:
    env = os.environ.get("MEDIA_WORKSPACE_HOME", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    local = Path.cwd() / "个人音视频工作台"
    return local.resolve() if (local / "config.json").is_file() else (
        Path.home() / "个人音视频工作台")


def config_policy() -> str | None:
    """Optional: read policy.resource_check from the workspace config.json."""
    try:
        data = json.loads((workspace_home() / "config.json").read_text(encoding="utf-8"))
        v = data.get("policy", {}).get("resource_check")
        return v if isinstance(v, str) else None
    except (OSError, json.JSONDecodeError, AttributeError):
        return None


def log_path() -> Path | None:
    explicit = os.environ.get("MEDIA_RESOURCE_LOG", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    return workspace_home() / "resource-log.jsonl"


def record(event: str, **metrics) -> None:
    """Append ONE structured raw observation. Never contains paths or names."""
    p = log_path()
    if p is None:
        return
    row = {"ts": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
           "event": event,
           "platform": platform.system()}
    row["asr_backend"], row["asr_device_preference"] = asr_profile()
    for k, v in metrics.items():
        if isinstance(v, (str, int, float, bool)) or v is None:
            row[k] = v
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def recent_events() -> list[dict]:
    p = log_path()
    if not p or not p.is_file():
        return []
    rows = []
    try:
        for line in p.read_text(encoding="utf-8").splitlines()[-500:]:
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(d, dict):
                rows.append(d)
    except OSError:
        return []
    return rows


def history(limit: int = 50, mode: str | None = None,
            dtype: str | None = None) -> list[dict]:
    return [row for row in recent_events()
            if row.get("event") == "job" and isinstance(row.get("rss_peak_bytes"), int)
            and (mode is None or row.get("mode") == mode)
            and (dtype is None or row.get("dtype") in (None, dtype))][-limit:]


def _matching_jobs(mode: str, dtype: str) -> list[dict]:
    profile = asr_profile()
    return [r for r in history(50, mode, dtype) if r.get("rc") == 0
            and r.get("platform") in (None, platform.system())
            and (r.get("asr_backend", "openvino"), r.get("asr_device_preference", "auto")) == profile
            and not r.get("realign") and not r.get("skipped")]


def observed_per_job(mode: str, dtype: str, min_samples: int = 3) -> dict | None:
    """Normalize measured peaks to the baseline duration before reusing them."""
    jobs = [r for r in _matching_jobs(mode, dtype) if r.get("rss_peak_bytes")]
    if len(jobs) < min_samples:
        return None
    raw = [r["rss_peak_bytes"] for r in jobs]
    baseline = [max(1, r["rss_peak_bytes"] - int(max(
                0.0, (r.get("duration_sec") or 0) - BASELINE_MEASURED_AT_SEC) * WAV_BYTES_PER_SEC))
                for r in jobs]
    return {"samples": len(jobs), "mean_bytes": int(sum(raw) / len(raw)),
            "max_bytes": max(raw), "recommended_bytes": max(baseline)}


def observed_runtime(mode: str, dtype: str, duration: float) -> dict | None:
    """Estimate elapsed seconds per audio second from nearby durations."""
    if not 0 < duration < float("inf"):
        return None
    samples = []
    for row in _matching_jobs(mode, dtype):
        audio, wall = row.get("duration_sec"), row.get("wall_seconds")
        if (not row.get("resource_constrained") and isinstance(audio, (int, float))
                and isinstance(wall, (int, float)) and 0 < audio < float("inf") and 0 < wall < float("inf")):
            samples.append((abs(math.log(audio) - math.log(duration)), wall / audio))
    if len(samples) < 3:
        return None
    nearest = sorted(samples)[:5]
    return {"realtime_factor": statistics.median(row[1] for row in nearest), "samples": len(nearest)}


def observed_alignment(events: list[dict], duration: float, backend: str, dtype: str) -> dict | None:
    """Use comparable, successful standalone alignment stages, including startup."""
    if not 0 < duration < float("inf"):
        return None
    totals: dict[str, float] = {}
    stages: dict[str, list[dict]] = {}
    excluded = set()
    for row in events:
        key = row.get("run_id")
        if not isinstance(key, str) or not key:
            continue
        if row.get("event") == "batch_run" and (row.get("memory_failures") or row.get("resource_failed")):
            excluded.add(key)
        if row.get("event") == "batch_peak" and row.get("stage") == "align":
            stages.setdefault(key, []).append(row)
        if row.get("event") == "job" and row.get("mode") == "stage-align" and row.get("rc") == 0:
            if row.get("resource_constrained"):
                excluded.add(key)
            seconds = row.get("duration_sec")
            if isinstance(seconds, (int, float)) and 0 < seconds < float("inf"):
                totals[key] = totals.get(key, 0) + seconds
    samples = []
    for key, attempts in stages.items():
        if key in excluded or len(attempts) != 1:
            continue
        row = attempts[0]
        device = row.get("aligner_device")
        if (row.get("rc") != 0 or row.get("resource_constrained") or row.get("platform") != platform.system()
                or row.get("dtype") != dtype or row.get("alignment_backend") != backend
                or (device != "cpu" if backend == "pytorch" else not str(device).startswith("GPU"))):
            continue
        audio = row.get("aligned_audio_seconds", totals.get(key))
        wall, load = row.get("wall_seconds"), row.get("align_init_seconds")
        if not (isinstance(audio, (int, float)) and 0 < audio < float("inf")
                and isinstance(wall, (int, float)) and isinstance(load, (int, float))
                and 0 < load < wall < float("inf")):
            continue
        samples.append((abs(math.log(audio) - math.log(duration)), load, (wall - load) / audio))
    nearest = sorted(samples)[:3]
    if not nearest:
        return None
    projected = [load + rate * duration for _, load, rate in nearest]
    return {"samples": len(nearest), "startup_seconds": statistics.median(row[1] for row in nearest),
            "realtime_factor": statistics.median(row[2] for row in nearest),
            "observed_range_seconds": [min(projected), max(projected)] if len(projected) >= 2 else None}


def default_dtype(mode: str) -> str:
    """Keep FP32 unless the caller explicitly selects BF16."""
    if mode in ("plain", "stage-asr"):
        return "none"
    preference = os.environ.get("MEDIA_ALIGN_DTYPE", "auto").strip().lower()
    return "bf16" if preference in ("bf16", "bfloat16") else "fp32"


def plan(p: dict, mode: str, duration_sec: float, input_bytes: int | None,
         jobs: int = 1, dtype: str | None = None) -> dict:
    """Return a parallel-execution plan with all raw numbers for the Agent."""
    override_baselines()
    dtype = dtype or default_dtype(mode)
    est = estimate(mode, dtype if dtype != "none" else "fp32", duration_sec, input_bytes)
    obs = observed_per_job(mode, dtype)
    backend, device = asr_profile()
    provisional = backend == "transformers"
    use_observed = bool(obs and (not provisional or obs["recommended_bytes"] > est["baseline_rss_bytes"]))
    base = obs["recommended_bytes"] if use_observed else est["baseline_rss_bytes"]
    per_job = base + est["wav_delta_from_baseline_bytes"]
    u = usable_bytes(p)
    # `u == 0` is a KNOWN exhausted budget, not an unknown probe. Treating it
    # as unknown would silently fall back to the CPU-only parallel cap.
    reserve = int((_env_float("MEDIA_RESERVE_GIB", 0) or 0) * GIB)
    budget_u = max(0, u - reserve) if u is not None else None
    mem_parallel = (max(0, int(budget_u // per_job))
                    if budget_u is not None else None)
    logical = int(p.get("cpu", {}).get("logical") or 1)
    cores = int(_env_float("MEDIA_CORES_PER_JOB", CORES_PER_JOB) or CORES_PER_JOB)
    cpu_parallel = max(1, logical // max(1, cores))
    accel = p.get("accelerators") or []
    openvino_gpu = backend == "openvino" and (
        device == "gpu" or device == "auto" and any(
            str(a.get("type", "")).split(".")[0] == "GPU" for a in accel))
    has_gpu = device == "gpu" or openvino_gpu
    accel_parallel = (1 if provisional else
                      min(GPU_SHARED_LIMIT, cpu_parallel) if has_gpu else cpu_parallel)
    caps = [c for c in (mem_parallel, cpu_parallel, accel_parallel)
            if isinstance(c, int)]
    suggested = max(1, min(caps)) if caps else 1
    if mem_parallel == 0:
        suggested = 1  # still allow a single attempt; preflight will warn
    batches = [list(range(i, min(i + suggested, jobs)))
               for i in range(0, jobs, max(1, suggested))]
    source = "observed" if use_observed else "provisional" if provisional else "baseline"
    source_note = (
        "per_job source=observed: %d matching peaks normalized for audio duration." % obs["samples"]
        if use_observed else est["baseline_note"])
    return {
        "mode": mode, "dtype": dtype, "jobs": jobs, "asr_backend": backend,
        "asr_device_preference": device,
        "per_job_bytes": per_job,
        "per_job_source": source,
        "planning_baseline_bytes": base,
        "budget_bytes": budget_u,
        "memory_status": memory_status(budget_u, per_job),
        "observed": obs, "estimate": est,
        "runtime_observed": observed_runtime(mode, dtype, duration_sec),
        "usable_bytes": u,
        "memory_parallel": mem_parallel, "cpu_parallel": cpu_parallel,
        "accelerator_parallel": accel_parallel,
        "has_shared_gpu": has_gpu,
        "has_openvino_gpu": openvino_gpu,
        "suggested_parallel": suggested,
        "batches": batches,
        "headroom_bytes": ((u - suggested * per_job)
                           if u is not None else None),
        "scheduling_reserve_bytes": reserve,
        "insufficient_for_one": bool(budget_u is not None and budget_u < per_job),
        "notes": [
            "Input file size does not affect runtime memory; duration does "
            "(16 kHz mono float32 waveform).",
            "BF16 may reduce CPU aligner memory and can take longer.",
            "Transformers runs one job at a time." if provisional else
            "Shared GPU is capped at %d concurrent jobs to avoid device-memory contention."
            % GPU_SHARED_LIMIT if has_gpu else "No shared GPU detected.",
            source_note,
        ],
    }


def preflight(mode: str, duration_sec: float, input_bytes: int | None,
              policy: str | None = None, dtype: str | None = None,
              snapshot: dict | None = None) -> dict:
    """Run BEFORE loading model weights. Default policy is warn (non-blocking)."""
    policy = (policy or os.environ.get("MEDIA_RESOURCE_CHECK")
              or config_policy() or "warn").lower()
    if policy not in ("warn", "strict", "off"):
        policy = "warn"
    p = probe() if snapshot is None else snapshot
    pl = plan(p, mode, duration_sec, input_bytes, jobs=1, dtype=dtype)
    result = {"policy": policy, "probe": p, "plan": pl,
              "level": "ok", "block": False, "messages": []}
    if policy == "off":
        return result
    if pl["insufficient_for_one"]:
        available, required = pl["budget_bytes"], pl["per_job_bytes"]
        result["level"] = "tight" if pl["memory_status"] == "tight" else "insufficient"
        if result["level"] == "tight":
            result["messages"].append("接近内存规划预算，相差约 %.0f MiB。" %
                                      ((required - available) / MIB))
        else:
            result["messages"].append("本次内存预算 %.2f GiB，高于当前规划可用 %.2f GiB；"
                                      "建议释放内存或重新规划处理方式。" %
                                      (required / GIB, available / GIB))
        if policy == "strict":
            result["block"] = True
            result["level"] = "blocked"
    if pl["dtype"] == "bf16" and mode != "plain":
        result["messages"].append("按指定精度使用 BF16 对齐器。对齐耗时取决于 CPU 与运行时。")
    for m in result["messages"]:
        print("[resources] " + m, file=sys.stderr, flush=True)
    record("preflight", mode=mode, dtype=pl["dtype"],
           duration_sec=round(duration_sec, 2), input_bytes=input_bytes,
           usable_bytes=pl["usable_bytes"], per_job_bytes=pl["per_job_bytes"],
           suggested_parallel=pl["suggested_parallel"],
           level=result["level"], policy=policy)
    return result


def batch_routes(snapshot: dict, duration_sec: float, input_bytes: int | None, jobs: int) -> list[dict]:
    """Show independent budgets for each batch route using the same resource snapshot."""
    together = plan(snapshot, "timestamps", duration_sec, input_bytes, jobs, dtype="fp32")
    together.update(load_mode="together", phases={"both": together["per_job_bytes"]})
    routes = [together]
    events = recent_events()
    asr = stage_memory(events, "asr", "none")
    asr_time = observed_runtime("stage-asr", "none", duration_sec)
    for dtype in ("fp32", "bf16"):
        align = stage_memory(events, "align", dtype)
        phase_memory = {"asr": asr, "align": align}
        phases = {stage: values["budget_bytes"] for stage, values in phase_memory.items()}
        trials = {stage: values["trial_min_bytes"] for stage, values in phase_memory.items()}
        required = max(phases.values())
        available = together["budget_bytes"]
        align_time = observed_runtime("stage-align", dtype, duration_sec)
        routes.append({**together, "dtype": dtype, "load_mode": "staged",
                       "phases": phases, "trial_phases": trials, "phase_memory": phase_memory,
                       "per_job_bytes": required,
                       "planning_baseline_bytes": required,
                       "per_job_source": "staged_provisional", "observed": None,
                       "estimate": estimate("stage-align", dtype, duration_sec, input_bytes),
                       "runtime_observed": staged_runtime(asr_time, align_time),
                       "runtime_phases": {"asr": asr_time, "align": align_time},
                       "suggested_parallel": 1,
                       "memory_parallel": int(available >= required) if available is not None else None,
                       "batches": [[i] for i in range(jobs)],
                       "memory_status": memory_status(available, required),
                       "headroom_bytes": available - required if available is not None else None,
                       "insufficient_for_one": available is not None and available < required})
    bf16 = plan(snapshot, "timestamps", duration_sec, input_bytes, jobs, dtype="bf16")
    bf16.update(load_mode="together", phases={"both": bf16["per_job_bytes"]})
    return [*routes, bf16]


def stage_memory(events: list[dict], stage: str, dtype: str) -> dict:
    """RSS includes stage startup. Keep the planning floor and increase it if needed."""
    floor, reference = stage_reference_bytes(stage, dtype)
    profile = asr_profile()
    samples = [row["rss_peak_bytes"] for row in events
               if row.get("event") == "batch_peak" and row.get("stage") == stage
               and row.get("dtype") == dtype and row.get("rc") == 0
               and row.get("platform") == platform.system()
               and (row.get("aligner_device", "cpu") == "cpu" if stage == "align" else
                    (row.get("asr_backend"), row.get("asr_device_preference")) == profile)
               and isinstance(row.get("rss_peak_bytes"), int) and row["rss_peak_bytes"] > 0][-20:]
    peak = max(samples) if samples else None
    budget = floor if peak is None else max(floor, peak + STAGED_MEMORY_MARGIN_BYTES)
    reference = max(reference, peak or 0)
    return {"budget_bytes": budget, "planning_floor_bytes": floor, "observed_peak_bytes": peak,
            "trial_reference_bytes": reference, "trial_min_bytes": reference - STAGE_PROBE_TOLERANCE,
            "samples": len(samples), "source": "observed_with_headroom" if budget > floor else "planning_floor"}


def staged_runtime(asr: dict | None, align: dict | None) -> dict | None:
    if asr is None or align is None:
        return None
    return {"realtime_factor": asr["realtime_factor"] + align["realtime_factor"],
            "samples": min(asr["samples"], align["samples"])}


def bf16_speed_comparison(pl: dict, routes: list[dict]) -> dict | None:
    matched = {route["dtype"]: route for route in routes if route["load_mode"] == pl["load_mode"]}
    fp32, bf16 = matched.get("fp32", {}), matched.get("bf16", {})
    if pl["load_mode"] == "staged":
        a = fp32.get("runtime_phases", {}).get("align")
        b = bf16.get("runtime_phases", {}).get("align")
        if a and b:
            return {"scope": "alignment", "ratio": round(b["realtime_factor"] / a["realtime_factor"], 1),
                    "source": "local_history", "samples": min(a["samples"], b["samples"])}
        if platform.system() == "Windows" and pl["asr_backend"] == "transformers":
            # Two identical audio/video inputs: FP32 alignment 13.25 s, BF16 117.80 s.
            return {"scope": "alignment", "ratio": 8.9, "batch_ratio": 2.1,
                    "source": "windows_cpu_short_media_reference", "samples": 2}
    else:
        a, b = fp32.get("runtime_observed"), bf16.get("runtime_observed")
        if a and b:
            return {"scope": "batch", "ratio": round(b["realtime_factor"] / a["realtime_factor"], 1),
                    "source": "local_history", "samples": min(a["samples"], b["samples"])}
    return None


def batch_route_min_bytes(route: dict) -> int:
    return max((route.get("trial_phases") or route["phases"]).values())


def batch_route_fits(route: dict) -> bool:
    available = route["budget_bytes"]
    return available is not None and available >= batch_route_min_bytes(route)


def select_batch_route(routes: list[dict], load_mode: str, dtype: str) -> dict:
    if dtype == "auto":
        dtype = default_dtype("timestamps")
    candidates = [route for route in routes if route["dtype"] == dtype
                  and load_mode in ("auto", route["load_mode"])]
    if not candidates:
        raise ValueError("没有对应加载方式与精度的批处理路线")
    return next((route for route in candidates if batch_route_fits(route)),
                min(candidates, key=batch_route_min_bytes))


# ---------------------------------------------------------------------------
# Runtime monitor (raw observations for later dynamic calibration)
# ---------------------------------------------------------------------------

class ResourceMonitor:
    """Sample this process tree's RSS and system available memory."""

    def __init__(self, interval: float = 0.2):
        self.interval = interval
        self.rss_peak = 0
        self.available_min: int | None = None
        self.available_start: int | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _sample(self) -> None:
        proc = psutil.Process() if psutil is not None else None
        while not self._stop.wait(self.interval):
            try:
                if proc is not None:
                    rss = proc.memory_info().rss
                    for c in proc.children(recursive=True):
                        try:
                            rss += c.memory_info().rss
                        except psutil.Error:
                            pass
                    self.rss_peak = max(self.rss_peak, rss)
                if psutil is not None:
                    a = psutil.virtual_memory().available
                    self.available_min = (a if self.available_min is None
                                          else min(self.available_min, a))
            except Exception:
                pass

    def __enter__(self) -> "ResourceMonitor":
        if psutil is not None:
            self.available_start = psutil.virtual_memory().available
            self._thread = threading.Thread(target=self._sample, daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *exc) -> bool:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1)
        return False

    def snapshot(self) -> dict:
        if psutil is None:
            return {"rss_peak_bytes": None, "available_min_bytes": None,
                    "monitor": "unavailable (psutil missing)"}
        return {"rss_peak_bytes": self.rss_peak or None,
                "available_start_bytes": self.available_start,
                "available_min_bytes": self.available_min,
                "monitor": "psutil"}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def selftest() -> int:
    checks = []

    def chk(name, ok):
        checks.append((name, bool(ok)))

    mi = parse_meminfo("MemTotal:       32768000 kB\n"
                       "MemAvailable:    5242880 kB\n"
                       "CommitLimit:    73400320 kB\n"
                       "Committed_AS:   58720256 kB\n"
                       "SwapFree:        1048576 kB\n")
    chk("linux MemTotal", mi.get("MemTotal") == 32768000 * 1024)
    chk("linux MemAvailable", mi.get("MemAvailable") == 5242880 * 1024)
    chk("linux CommitLimit", mi.get("CommitLimit") == 73400320 * 1024)
    chk("linux Committed_AS", mi.get("Committed_AS") == 58720256 * 1024)

    vm = parse_vm_stat("Mach Virtual Memory Statistics: (page size of 4096 bytes)\n"
                       "Pages free:                               1000.\n"
                       "Pages speculative:                         500.\n", 4096)
    chk("macOS vm_stat free", vm.get("free_bytes") == 1500 * 4096)

    nv = parse_nvidia_smi("NVIDIA RTX 4090, 24564 MiB\nNVIDIA A100, 81920 MiB\n")
    chk("nvidia-smi 2 gpus", len(nv) == 2 and nv[0]["memory_total"] == "24564 MiB")

    w = _windows_commit()
    if platform.system() == "Windows":
        chk("windows commit available present", bool(w.get("commit_available")))
        chk("windows commit <= limit", w.get("commit_available", 0)
            <= w.get("commit_limit", 0))

    p = probe()
    chk("probe has memory total", isinstance(p["memory"]["total_bytes"], int))
    chk("probe has cpu logical", isinstance(p["cpu"]["logical"], int))
    chk("probe has disk free", isinstance(p["disk"]["free_bytes"], int))
    chk("probe no path fields", "path" not in p and "home" not in p)

    e = estimate("timestamps", "fp32", 2642, 527000000)
    chk("duration grows per-job memory",
        e["per_job_bytes"] > e["baseline_rss_bytes"])
    chk("file size does not grow memory", e["input_size_affects_memory"] is False)
    chk("wav delta linear", e["wav_delta_from_baseline_bytes"] ==
        int((2642 - BASELINE_MEASURED_AT_SEC) * WAV_BYTES_PER_SEC))

    pl = plan(p, "timestamps", 110.5, 15_000_000, jobs=4)
    chk("plan suggested >= 1", pl["suggested_parallel"] >= 1)
    chk("plan batches cover jobs", sum(len(b) for b in pl["batches"]) == 4)
    chk("plan has headroom", "headroom_bytes" in pl)

    from unittest.mock import patch

    p["memory"]["available_bytes"] = 2 * GIB
    p["memory"]["commit_available_bytes"] = 2 * GIB
    with patch.dict(os.environ, {"MEDIA_ALIGN_DTYPE": "auto"}):
        chk("low memory keeps FP32 by default", plan(p, "timestamps", 0, None)["dtype"] == "fp32")
        chk("explicit BF16 preserved", plan(p, "timestamps", 0, None, dtype="bf16")["dtype"] == "bf16")
    with patch.dict(os.environ, {"MEDIA_ALIGN_DTYPE": "bf16"}):
        chk("BF16 environment never changes ASR-only precision", default_dtype("plain") == "none")

    p["memory"]["available_bytes"] = 6 * GIB
    p["memory"]["commit_available_bytes"] = 6 * GIB
    with patch.dict(os.environ, {"MEDIA_ASR_BACKEND": "openvino", "MEDIA_ASR_DEVICE": "gpu",
                                 "MEDIA_RESERVE_GIB": "0", "MEDIA_BASELINE_PLAIN_GIB": "",
                                 "MEDIA_BASELINE_TS_FP32_GIB": ""}):
        with patch(__name__ + ".recent_events", return_value=[]):
            routes = batch_routes(p, 60, None, 2)
        chosen = select_batch_route(routes, "auto", "fp32")
        chk("GPU keeps staged route when combined budget exceeds six GiB",
            chosen["load_mode"] == "staged" and chosen["asr_backend"] == "openvino")
        chk("staged planning uses maximum phase budget",
            chosen["per_job_bytes"] == max(chosen["phases"].values()) and chosen["suggested_parallel"] == 1)
        chk("both stages must fit the initial trial snapshot",
            not batch_route_fits({**chosen, "budget_bytes": chosen["trial_phases"]["asr"]}))
    chk("OpenVINO USM allocation failure is a retryable memory error",
        is_memory_error(RuntimeError("[CL ext] Can not allocate 31033344 bytes for USM Device")))

    for name, ok in checks:
        print("  %s  %s" % ("PASS" if ok else "FAIL", name))
    bad = [n for n, ok in checks if not ok]
    print("TOTAL %d/%d" % (len(checks) - len(bad), len(checks)))
    return 1 if bad else 0


def main() -> int:
    ap = argparse.ArgumentParser(description="跨平台资源探测 / 预算 / 并行计划")
    ap.add_argument("--json", action="store_true", help="输出资源快照 JSON")
    ap.add_argument("--plan", action="store_true", help="输出并行计划")
    ap.add_argument("--mode", choices=["plain", "timestamps"], default="timestamps")
    ap.add_argument("--dtype", choices=["auto", "fp32", "bf16"], default="auto")
    ap.add_argument("--duration", type=float, default=110.5)
    ap.add_argument("--input-bytes", type=int, default=None)
    ap.add_argument("--jobs", type=int, default=1)
    ap.add_argument("--show-log", action="store_true", help="显示历史原始资源记录")
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()

    if args.selftest:
        return selftest()
    if args.show_log:
        print(json.dumps(history(args.limit), ensure_ascii=False, indent=2))
        return 0

    override_baselines()
    p = probe()
    dtype = None if args.dtype == "auto" else args.dtype
    pl = plan(p, args.mode, args.duration, args.input_bytes, args.jobs, dtype)
    if args.plan:
        print(json.dumps({"probe": p, "plan": pl}, ensure_ascii=False, indent=2))
    elif args.json:
        print(json.dumps({"probe": p, "plan": pl}, ensure_ascii=False, indent=2))
    else:
        m = p["memory"]
        print("系统 %s %s | CPU %s 核 | 可用内存 %.2f GiB | 可提交 %.2f GiB"
              % (p["os"]["system"], p["os"]["machine"], p["cpu"]["logical"],
                 (m["available_bytes"] or 0) / GIB,
                 (m["commit_available_bytes"] or 0) / GIB))
        print("单任务参考峰值 %.2f GiB | 建议并行 %d | 对齐精度 %s"
              % (pl["per_job_bytes"] / GIB, pl["suggested_parallel"], pl["dtype"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
