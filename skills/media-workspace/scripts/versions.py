#!/usr/bin/env python3
"""Completion / provenance checks for 个人音视频工作台 (v3 only).

Two DISTINCT paths
------------------
  assess(job)             STRICT, for a pending version produced by THIS run.
  verify_published(entry) LENIENT, for already-published / imported data.

Completion signature (P0)
-------------------------
  The generator SIGNS `.complete.json` once, after all products are written.
  Each product records name / bytes / present / SHA-256, plus an attempt id
  and an aggregate artifact digest. The commit path NEVER rewrites the marker:
  it re-hashes every product on disk and compares it with the signature, so
  editing a subtitle after signing can no longer be laundered into a success.
  Marker states: absent | invalid | mismatch | matched.

Isolated generation attempts (P0)
---------------------------------
  EVERY generation attempt owns a fresh directory
  `<reservation>/attempts/<attempt_id>/`. Stale outlines / reading pages /
  transcripts left by a failed attempt in the shared reservation dir can
  therefore never be picked up by a later attempt. The proof lives at the
  RESERVATION root (stable path) and records the WINNING attempt's directory;
  publishing switches `current.artifacts.dir` to that directory. Explicitly
  supplied user outlines are copied into the attempt dir, bound to this run's
  input digest; all derived outlines are regenerated from THIS run's TXT.

Subtitle parsing (P1)
---------------------
  One cue parser with the SAME timestamp grammar as the player
  (`HH:MM:SS[,.]mmm` or `MM:SS[,.]mmm`): minutes/seconds must be < 60,
  start/end finite, end > start, cue text non-empty, starts monotonic.
  Overlaps are reported separately and do not fail the cue set.
  `[]` / empty text is a POTENTIAL silence; it is accepted ONLY when meta.json
  explicitly says `no_speech: true` together with `ok: true`. An empty file
  without that success state is a failure. Silence is its own state and the
  player shows "此素材未检测到语音".

Success receipt -> immutable baseline (P0)
-----------------------------------------
  The receipt's TXT/SRT name+bytes+SHA-256 and input digest become a baseline
  attached to the job right after `verify_receipt()`. `baseline_state()`
  re-checks those hashes on EVERY `assess()` (including after reading/outline
  rendering), `sign_completion()` refuses to sign without a matched baseline,
  and both `_marker_state()` and `commit_entry()` re-check it at the final
  commit. A subtitle edited at any point between the receipt and the publish
  can therefore never be laundered into a freshly signed "success".

Verification sources are declared separately:
  media_sha256           media bytes match content_sha256
  artifacts_format       subtitle / transcript parse successfully
  generation_provenance  the generation input digest is traceable
  source                 "generated" | "imported"
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import uuid
from pathlib import Path

CRITICAL = ("transcript", "subtitle")


def required_products(job: dict) -> tuple[str, str]:
    return ("transcript", "chunks") if job.get("asr_only") else CRITICAL
MARKER_NAME = ".complete.json"
ATTEMPTS_DIR = "attempts"
MARKER_REQUIRED = ("ok", "run_id", "asset_id", "lookup_key", "revision",
                   "input_sha256", "expected_sha256", "pending_token",
                   "artifact_dir", "artifact_prefix", "products",
                   "attempt_id", "artifact_sha256", "reservation_dir")
RECEIPT_REQUIRED = ("schema", "task_id", "index", "attempt_id", "asset_id",
                    "input_sha256", "output_dir", "prefix", "ok",
                    "exit_code", "status", "products")

# Same grammar as player.html `toSeconds()`.
_TS_FULL = re.compile(r"^(\d{1,3}):(\d{1,2}):(\d{1,2})[,.]([0-9]{1,3})$")
_TS_SHORT = re.compile(r"^(\d{1,2}):(\d{1,2})[,.]([0-9]{1,3})$")
_TS_ANY = re.compile(
    r"(?:\d{1,3}:)?\d{1,2}:\d{1,2}[,.]\d{1,3}\s*-->\s*"
    r"(?:\d{1,3}:)?\d{1,2}:\d{1,2}[,.]\d{1,3}")


def reservation_dir(job: dict) -> str:
    """Stable root of a pending version (the reserved artifacts dir)."""
    return str(job.get("reservation_dir") or job["artifact_dir"]).rstrip("/")


def marker_path(home: Path, job: dict) -> Path:
    # One proof per RESERVATION, not per attempt: a stale attempt's proof is
    # cleared as soon as a new attempt starts.
    return Path(home) / reservation_dir(job) / MARKER_NAME


def _marker_artifact_dir(job: dict, d: dict) -> str | None:
    """The ONLY product dir a proof may point at.

    A v3 proof names the WINNING attempt: `<reservation>/attempts/<attempt_id>`
    whose directory name equals the proof's own attempt id. The reservation
    ROOT is where the proof FILE lives, but it is NOT a product directory --
    accepting it used to let a stale, externally written root masquerade as a
    freshly generated attempt. Absolute paths, traversal and foreign
    reservations are rejected before any `.get()`/hashing is attempted.
    """
    base = reservation_dir(job)
    adir = str(d.get("artifact_dir") or "").replace("\\", "/").rstrip("/")
    if not adir or adir.startswith("/") or ".." in adir.split("/"):
        return None
    attempt = str(d.get("attempt_id") or "")
    if not attempt or "/" in attempt or attempt in (".", ".."):
        return None
    if adir == "%s/%s/%s" % (base, ATTEMPTS_DIR, attempt):
        return adir
    return None


def _valid_products(value) -> bool:
    """Type-check the marker's per-product table BEFORE any `.get()` on it."""
    if not isinstance(value, dict) or not value:
        return False
    for kind, rec in value.items():
        if not isinstance(kind, str) or not isinstance(rec, dict):
            return False
        if not isinstance(rec.get("present"), bool):
            return False
        if not isinstance(rec.get("bytes"), int) or isinstance(rec.get("bytes"), bool) \
                or rec["bytes"] < 0:
            return False
        if not isinstance(rec.get("name"), str) or not isinstance(rec.get("sha256"), str):
            return False
    return True


def begin_attempt(home: Path, cfg: dict, job: dict, *,
                  user_outline: bytes | None = None) -> dict:
    """Create an ISOLATED product directory for ONE generation attempt.

    The attempt id exists from the very beginning (not only at signing time),
    so no file can slip into this attempt before it is bound to an id. Only an
    explicitly supplied user outline is carried in; derived outlines and
    reading pages are ALWAYS produced from this attempt's own transcript.
    """
    base = reservation_dir(job)
    attempt_id = uuid.uuid4().hex[:12]
    rel = "%s/%s/%s" % (base, ATTEMPTS_DIR, attempt_id)
    d = Path(home) / rel
    d.mkdir(parents=True, exist_ok=False)
    new = dict(job)
    new["artifact_dir"] = rel
    new["reservation_dir"] = base
    new["attempt_id"] = attempt_id
    if user_outline is not None:
        dst = d / cfg["naming"]["outline"].format(stem=job["artifact_prefix"])
        dst.write_bytes(user_outline)
        new["user_outline_sha256"] = _sha256_file(dst)
    else:
        new["user_outline_sha256"] = ""
    clear_marker(home, job)   # the previous attempt's proof is no longer valid
    return new


def proof_job(home: Path, cfg: dict, job: dict) -> dict | None:
    """Return the job bound to a STRICTLY VALID, fully matched proof, else None.

    This is the ONLY way a skipped-generation / pending-ready path may obtain
    the winning attempt's directory. It never creates or writes anything.
    """
    marker = read_marker(home, job)
    state, _ = _marker_state(home, cfg, job, marker)
    if state != "matched":
        return None
    d = marker["data"]
    adir = _marker_artifact_dir(job, d)
    if not adir:
        return None
    new = dict(job)
    new["artifact_dir"] = adir
    new["reservation_dir"] = reservation_dir(job)
    new["attempt_id"] = str(d["attempt_id"])
    return new


def _sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _to_seconds(value: str):
    """Return seconds or None. Matches the player's timestamp grammar."""
    v = value.strip()
    m = _TS_FULL.match(v)
    if m:
        h, mm, ss, frac = int(m[1]), int(m[2]), int(m[3]), m[4]
        if mm >= 60 or ss >= 60:
            return None
        return h * 3600 + mm * 60 + ss + int(frac) / (10 ** len(frac))
    m = _TS_SHORT.match(v)
    if m:
        mm, ss, frac = int(m[1]), int(m[2]), m[3]
        if mm >= 60 or ss >= 60:
            return None
        return mm * 60 + ss + int(frac) / (10 ** len(frac))
    return None


def _cue_order_error(times: list[tuple[float, float]]) -> str:
    first = None
    count = 0
    for index in range(1, len(times)):
        previous, current = times[index - 1][0], times[index][0]
        if current < previous:
            count += 1
            if first is None:
                first = index + 1, previous, current
    if first is None:
        return ""
    return ("cue 时间倒序（共 %d 处，首处第 %d 条：%.3f 秒 → %.3f 秒）"
            % (count, *first))


def _overlap_details(times: list[tuple[float, float]]) -> dict:
    count = 0
    examples = []
    for index in range(1, len(times)):
        start, previous_end = times[index][0], times[index - 1][1]
        if previous_end <= start:
            continue
        count += 1
        if len(examples) < 5:
            examples.append({"cue": index + 1, "start_seconds": round(start, 3),
                             "previous_end_seconds": round(previous_end, 3),
                             "overlap_seconds": round(previous_end - start, 3)})
    return {"overlaps": count, "overlap_examples": examples}


def parse_subtitle(text: str, suffix: str) -> dict:
    """Strict cue validation. Returns valid/cues/silent/overlaps/reason.

    An empty subtitle is a POTENTIAL silence (valid, cues=0, silent=True);
    `assess()` decides whether it is acceptable using meta.no_speech.
    """
    s = (suffix or "").lower()
    raw = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    if s == ".json":
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError) as exc:
            return {"valid": False, "cues": 0, "silent": False, "overlaps": 0,
                    "reason": "cues JSON 无法解析：%s" % type(exc).__name__}
        if isinstance(data, dict):
            cues = data.get("cues", data.get("items"))
        elif isinstance(data, list):
            cues = data
        else:
            cues = None
        if not isinstance(cues, list):
            return {"valid": False, "cues": 0, "silent": False, "overlaps": 0,
                    "reason": "cues JSON 不是数组或缺少 cues 字段"}
        if not cues:
            return {"valid": True, "cues": 0, "silent": True, "overlaps": 0,
                    "reason": ""}
        parsed = []
        zero_length = 0
        for i, c in enumerate(cues):
            if not isinstance(c, dict):
                return {"valid": False, "cues": 0, "silent": False,
                        "overlaps": 0, "zero_length": 0,
                        "reason": "cue #%d 不是对象" % (i + 1)}
            start = c.get("start")
            end = c.get("end", (start + 2) if isinstance(start, (int, float)) else None)
            body = c.get("text", c.get("txt"))
            if (not isinstance(start, (int, float)) or isinstance(start, bool)
                    or not math.isfinite(float(start))):
                return {"valid": False, "cues": 0, "silent": False,
                        "overlaps": 0, "zero_length": 0,
                        "reason": "cue #%d 缺少有效 start" % (i + 1)}
            if (not isinstance(end, (int, float)) or isinstance(end, bool)
                    or not math.isfinite(float(end))
                    or float(end) < float(start)):
                return {"valid": False, "cues": 0, "silent": False,
                        "overlaps": 0, "zero_length": 0,
                        "reason": "cue #%d 的 end 早于 start 或不是有限数" % (i + 1)}
            if float(end) == float(start):
                zero_length += 1
            if not isinstance(body, str) or not body.strip():
                return {"valid": False, "cues": 0, "silent": False,
                        "overlaps": 0, "zero_length": zero_length,
                        "reason": "cue #%d 缺少文本" % (i + 1)}
            parsed.append((float(start), float(end)))
        overlap = _overlap_details(parsed)
        order_error = _cue_order_error(parsed)
        if order_error:
            return {"valid": False, "cues": 0, "silent": False,
                    **overlap, "zero_length": zero_length,
                    "reason": order_error}
        return {"valid": True, "cues": len(parsed), "silent": False,
                **overlap, "zero_length": zero_length, "reason": ""}

    if not raw.strip():
        return {"valid": True, "cues": 0, "silent": True, "overlaps": 0,
                "reason": ""}
    if not _TS_ANY.search(raw):
        return {"valid": False, "cues": 0, "silent": False, "overlaps": 0,
                "reason": "字幕中没有合法的时间戳行（-->, HH:MM:SS,mmm）"}
    body = re.sub(r"^WEBVTT[^\n]*\n", "", raw.strip())
    blocks = re.split(r"\n\s*\n", body)
    cues = []
    zero_length = 0
    for block in blocks:
        lines = block.split("\n")
        row = next((i for i, l in enumerate(lines) if "-->" in l), None)
        if row is None:
            continue
        parts = lines[row].split("-->")
        if len(parts) < 2:
            return {"valid": False, "cues": 0, "silent": False, "overlaps": 0,
                    "zero_length": zero_length, "reason": "时间戳行缺少结束时间"}
        start = _to_seconds(parts[0])
        end = _to_seconds(parts[1])
        if start is None or end is None or not math.isfinite(start) \
                or not math.isfinite(end):
            return {"valid": False, "cues": 0, "silent": False, "overlaps": 0,
                    "zero_length": zero_length,
                    "reason": "时间戳非法（分钟/秒必须 < 60，毫秒 1–3 位）"}
        if end < start:
            return {"valid": False, "cues": 0, "silent": False, "overlaps": 0,
                    "zero_length": zero_length, "reason": "cue 的结束时间早于开始时间"}
        if end == start:
            zero_length += 1
        text_body = " ".join(l.strip() for l in lines[row + 1:]).strip()
        if not text_body:
            return {"valid": False, "cues": 0, "silent": False, "overlaps": 0,
                    "zero_length": zero_length,
                    "reason": "cue 缺少文本；静音请输出空字幕并标记 no_speech"}
        cues.append((start, end))
    if not cues:
        return {"valid": False, "cues": 0, "silent": False, "overlaps": 0,
                "zero_length": zero_length, "reason": "未解析出任何有效 cue"}
    overlap = _overlap_details(cues)
    order_error = _cue_order_error(cues)
    if order_error:
        return {"valid": False, "cues": 0, "silent": False,
                **overlap, "zero_length": zero_length,
                "reason": order_error}
    return {"valid": True, "cues": len(cues), "silent": False,
            **overlap, "zero_length": zero_length, "reason": ""}


def _products(home: Path, cfg: dict, artifact_dir: str, prefix: str,
              job: dict | None = None) -> dict:
    """Per-product state INCLUDING a content SHA-256 (empty files allowed).

    A job's `retained_files` supplies VALIDATED custom names for preserved
    outline / reading products; all other names still come from config.
    """
    out = {}
    retained = (job.get("retained_files") or {}) if job else {}
    for kind, pattern in cfg["naming"].items():
        name = retained.get(kind) if kind in ("outline", "reading") else None
        if not isinstance(name, str) or not name:
            name = pattern.format(stem=prefix)
        p = Path(home) / artifact_dir / name
        present = p.is_file()
        size, digest = 0, ""
        if present:
            try:
                size = p.stat().st_size
                digest = _sha256_file(p)
            except OSError:
                present, size, digest = False, 0, ""
        out[kind] = {"present": present, "bytes": size,
                     "name": p.name, "sha256": digest}
    return out


def _meta_state(home: Path, cfg: dict, artifact_dir: str, prefix: str) -> dict:
    p = Path(home) / artifact_dir / cfg["naming"]["meta"].format(stem=prefix)
    if not p.is_file():
        return {"ok": None, "no_speech": False, "note": "元信息文件缺失"}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeError):
        return {"ok": False, "no_speech": False, "note": "元信息无法解析"}
    if not isinstance(raw, dict):
        return {"ok": False, "no_speech": False, "note": "元信息不是 JSON 对象"}
    if "ok" not in raw:
        return {"ok": None, "no_speech": raw.get("no_speech") is True,
                "note": "元信息没有 ok 字段（来源未知）"}
    return {"ok": raw.get("ok") is True,
            "no_speech": raw.get("no_speech") is True, "note": ""}


def read_marker(home: Path, job: dict) -> dict:
    """Four-way distinction: absent / invalid / present. Never merges them.

    P1: EVERY nested field is type-checked HERE. A `products` array / string,
    a non-object product record, or a malformed `formats` table returns
    `invalid` instead of raising AttributeError later in the recovery path.
    """
    p = marker_path(home, job)
    if not p.is_file():
        return {"state": "absent", "data": None, "error": "完成标记不存在"}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeError) as exc:
        return {"state": "invalid", "data": None,
                "error": "完成标记损坏：%s" % type(exc).__name__}
    if not isinstance(data, dict):
        return {"state": "invalid", "data": None,
                "error": "完成标记不是 JSON 对象"}
    missing = [k for k in MARKER_REQUIRED if k not in data]
    if missing:
        return {"state": "invalid", "data": None,
                "error": "完成标记缺少字段：%s" % ",".join(missing)}

    def bad(why):
        return {"state": "invalid", "data": None,
                "error": "完成标记字段类型不合法：%s" % why}

    for k in ("run_id", "asset_id", "lookup_key", "input_sha256",
              "expected_sha256", "pending_token", "artifact_dir",
              "artifact_prefix", "attempt_id", "artifact_sha256",
              "reservation_dir"):
        if not isinstance(data[k], str):
            return bad("%s 不是字符串" % k)
    if not isinstance(data["ok"], bool) or not isinstance(data["revision"], int) \
            or isinstance(data["revision"], bool):
        return bad("ok / revision 类型不合法")
    if len(data["artifact_sha256"]) != 64:
        return bad("artifact_sha256 不是 SHA-256")
    if not _valid_products(data["products"]):
        return bad("products 必须是字典，且每项含 present/bytes/name/sha256")
    if not isinstance(data.get("formats", {}), dict):
        return bad("formats 不是对象")
    for k, v in (data.get("formats") or {}).items():
        if not isinstance(k, str) or not isinstance(v, dict):
            return bad("formats.%s 不是对象" % k)
    for k in ("meta_ok", "no_speech", "silent"):
        v = data.get(k)
        if v is not None and not isinstance(v, bool):
            return bad("%s 不是布尔值或 null" % k)
    rec = data.get("receipt")
    if rec is not None and (not isinstance(rec, dict)
                            or not isinstance(rec.get("products"), dict)):
        return bad("receipt 不是含产物表的对象")
    return {"state": "present", "data": data, "error": ""}


def _artifact_digest(products: dict) -> str:
    h = hashlib.sha256()
    for kind in sorted(products):
        v = products[kind]
        h.update(("%s|%s|%d|%s\n" % (kind, v["name"], v["bytes"],
                                     v["sha256"])).encode("utf-8"))
    return h.hexdigest()


def sign_completion(home: Path, cfg: dict, job: dict, status: dict) -> str:
    """SIGN the completion proof ONCE, right after a successful generation.

    This is the ONLY writer of `.complete.json`. The commit path only reads
    and verifies; a skipped-generation entry can never obtain a fresh proof.
    """
    p = marker_path(home, job)
    p.parent.mkdir(parents=True, exist_ok=True)
    # A receipt-bound generation can never be signed from a fresh scan of the
    # current files; the original receipt hashes are the immutable baseline.
    if job.get("task_id") and status.get("receipt_state") != "matched":
        raise RuntimeError("缺少与本次派发匹配的成功回执基线（%s），拒绝签发"
                           % (status.get("receipt_note") or "缺失"))
    base = reservation_dir(job)
    attempt_id = str(job.get("attempt_id") or "").strip()
    if not attempt_id:
        raise RuntimeError("本次生成缺少独立尝试编号，拒绝签发")
    want = "%s/%s/%s" % (base, ATTEMPTS_DIR, attempt_id)
    if str(job.get("artifact_dir") or "").replace("\\", "/") != want \
            or not (Path(home) / want).is_dir():
        raise RuntimeError("本次生成没有使用独立的尝试目录，拒绝签发")
    # The generator's pre-check and this signing are two independent reads.
    # Anything that changed between them must abort the signature instead of
    # being signed into a "successful" proof.
    products = _products(home, cfg, job["artifact_dir"], job["artifact_prefix"], job)
    declared = status.get("products") or {}
    if not _valid_products(declared):
        raise RuntimeError("生成校验的产物清单结构不合法，拒绝签发")
    for kind, now in products.items():
        prev = declared.get(kind)
        if not isinstance(prev, dict):
            raise RuntimeError("生成校验与签发之间的产物清单不一致：%s" % kind)
        for field in ("present", "bytes", "name", "sha256"):
            if prev.get(field) != now.get(field):
                raise RuntimeError(
                    "产物在生成校验与签发之间发生变化：%s（%s），拒绝签发"
                    % (kind, field))
    payload = {
        "ok": bool(status.get("ok")),
        "attempt_id": attempt_id,
        "artifact_sha256": _artifact_digest(products),
        "run_id": job.get("run_id") or "",
        "asset_id": job.get("asset_id") or "",
        "lookup_key": job.get("lookup_key") or "",
        "revision": int(job.get("target_revision") or 1),
        "input_sha256": (job.get("generation_digest")
                         or job.get("source_digest") or ""),
        "expected_sha256": job.get("expected_sha256") or "",
        "pending_token": job.get("pending_token") or "",
        "reservation_dir": base,
        "artifact_dir": job.get("artifact_dir") or "",
        "artifact_prefix": job.get("artifact_prefix") or "",
        "products": products,
        "receipt": status.get("receipt"),
        "formats": status.get("formats") or {},
        "meta_ok": status.get("meta_ok"),
        "no_speech": bool(status.get("no_speech")),
        "silent": bool(status.get("silent")),
    }
    fd, tmp = tempfile.mkstemp(prefix=".complete-", suffix=".tmp",
                               dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return attempt_id


def clear_marker(home: Path, job: dict) -> None:
    try:
        marker_path(home, job).unlink()
    except OSError:
        pass


# ------------------------------------------------------------------ receipts
# A transcribe child writes ONE atomic receipt per FINISHED item. Parent
# publishing accepts ONLY a structurally complete receipt bound to THAT task,
# THAT attempt, THAT input digest and THAT output directory. File existence,
# a zero exit code, or a parseable TXT/SRT are NEVER proof of success.


def _norm_path(value) -> str:
    return os.path.normcase(os.path.normpath(str(value)))


def _receipt_problem(home: Path, cfg: dict, job: dict, data) -> str:
    """Return "" for a fully bound success receipt, else why it is unconfirmed."""
    if not isinstance(data, dict):
        return "回执不是 JSON 对象"
    missing = [k for k in RECEIPT_REQUIRED if k not in data]
    if missing:
        return "回执缺少字段：" + ",".join(missing)
    for k in ("task_id", "attempt_id", "asset_id", "input_sha256",
              "output_dir", "prefix", "status"):
        if not isinstance(data[k], str):
            return "回执字段 %s 不是字符串" % k
    if not isinstance(data["ok"], bool) or data["ok"] is not True:
        return "回执 ok 不是布尔值 true"
    if (not isinstance(data["exit_code"], int)
            or isinstance(data["exit_code"], bool) or data["exit_code"] != 0):
        return "回执退出码不是整数 0"
    if (not isinstance(data["index"], int) or isinstance(data["index"], bool)
            or data["index"] < 0):
        return "回执序号不是非负整数"
    if (not isinstance(data["schema"], int) or isinstance(data["schema"], bool)
            or data["schema"] != 1):
        return "回执协议版本不是 1"
    if data["status"] != "ok":
        return "回执状态不是 ok"
    if data["task_id"] != str(job.get("task_id") or ""):
        return "回执任务 ID 与本次派发不一致"
    if data["index"] != int(job.get("batch_index") or 0):
        return "回执序号与本次派发不一致"
    if data["attempt_id"] != str(job.get("attempt_id") or ""):
        return "回执尝试 ID 与本次独立目录不一致"
    if not data["attempt_id"]:
        return "回执缺少独立尝试 ID"
    if data["asset_id"] != str(job.get("asset_id") or ""):
        return "回执素材 ID 与本次作业不一致"
    if data["prefix"] != str(job.get("artifact_prefix") or ""):
        return "回执产物前缀与本次作业不一致"
    want_dir = (Path(home) / job["artifact_dir"]).resolve()
    if _norm_path(data["output_dir"]) != _norm_path(want_dir):
        return "回执输出目录与本次独立目录不一致"
    gen_input = Path(job["generation_input"])
    if not gen_input.is_file():
        return "回执对应的生成输入不可读"
    if data["input_sha256"] != _sha256_file(gen_input):
        return "回执输入摘要与本次生成输入不一致"
    if str(job.get("expected_sha256") or "") \
            and data["input_sha256"] != str(job["expected_sha256"]):
        return "回执输入摘要与派发时确定的目标摘要不一致"
    products = data["products"]
    if not isinstance(products, dict):
        return "回执产物表不是对象"
    for kind in required_products(job):
        rec = products.get(kind)
        if not isinstance(rec, dict):
            return "回执缺少产物记录：%s" % kind
        if not isinstance(rec.get("name"), str) \
                or not isinstance(rec.get("sha256"), str):
            return "回执产物记录字段类型不合法：%s" % kind
        if (not isinstance(rec.get("bytes"), int)
                or isinstance(rec.get("bytes"), bool) or rec["bytes"] < 0):
            return "回执产物字节数不合法：%s" % kind
        name = rec["name"]
        if not name or "/" in name or ".." in name:
            return "回执产物文件名不合法：%s" % kind
        expected_name = cfg["naming"][kind].format(stem=job["artifact_prefix"])
        if name != expected_name:
            return "回执产物名与本次命名规则不一致：%s" % kind
        real = Path(home) / job["artifact_dir"] / name
        if not real.is_file() or real.stat().st_size != rec["bytes"] \
                or _sha256_file(real) != rec["sha256"]:
            return "回执指向的产物已被改写或缺失：%s" % kind
    return ""


def verify_receipt(home: Path, cfg: dict, job: dict) -> dict:
    """Check ONE task's success receipt (single-item generation path)."""
    if not str(job.get("task_id") or "") or not str(job.get("result_dir") or ""):
        return {"confirmed": False, "reason": "本次作业未绑定任务 ID / 回执目录"}
    rdir = Path(home) / job["result_dir"]
    tid = job["task_id"]
    p = rdir / (tid + ".receipt.json")
    if not p.is_file():
        return {"confirmed": False, "reason": "缺少本次生成成功回执"}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeError) as exc:
        return {"confirmed": False,
                "reason": "回执无法解析：%s" % type(exc).__name__}
    # A duplicate receipt for THIS task is ambiguous evidence, even when the
    # extra file has a different name (a crashed / retried child may leave one).
    matches = []
    if rdir.is_dir():
        for f in rdir.glob("*.receipt.json"):
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError, UnicodeError):
                continue
            if isinstance(d, dict) and d.get("task_id") == tid:
                matches.append(d)
    if len(matches) != 1:
        return {"confirmed": False,
                "reason": "本次任务的成功回执缺失或重复（%d 份）" % len(matches)}
    why = _receipt_problem(home, cfg, job, data)
    return {"confirmed": not why, "reason": why, "receipt": data if not why else None}


def collect_receipts(home: Path, cfg: dict, tasks: list[dict],
                     result_dir: str) -> dict:
    """Bind the serial child's per-item receipts to the RESOLVED jobs.

    Returns {canonical(video): {"confirmed": bool, "reason": str}}.
    Duplicate task ids, duplicate indices, corrupt rows or rows belonging to
    another task are unconfirmed; OTHER items with valid receipts stay usable.
    """
    rdir = Path(home) / result_dir
    parsed = {}
    if rdir.is_dir():
        for f in sorted(rdir.glob("*.receipt.json")):
            try:
                parsed[f.name] = json.loads(f.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError, UnicodeError):
                parsed[f.name] = None
    jobs = [(t, t.get("generation_job") or t.get("job")) for t in tasks
            if t["kind"] == "needs_model"]
    active_ids = {job.get("task_id") for _, job in jobs if job}
    by_id, index_counts = {}, {}
    for d in parsed.values():
        if isinstance(d, dict):
            tid = d.get("task_id")
            idx = d.get("index")
            if isinstance(tid, str) and tid in active_ids:
                by_id.setdefault(tid, []).append(d)
                if type(idx) is int:
                    index_counts[idx] = index_counts.get(idx, 0) + 1
    out = {}
    for t, job in jobs:
        if not job:
            continue
        owner = _norm_path(t["video"])
        tid = str(job.get("task_id") or "")
        filename = tid + ".receipt.json"
        d = parsed.get(filename)
        if filename not in parsed:
            why = "缺少本次生成成功回执"
        elif d is None:
            why = "回执无法解析或内容为空"
        elif len(by_id.get(tid, [])) > 1:
            why = "回执任务 ID 重复"
        else:
            try:
                why = _receipt_problem(home, cfg, job, d)
            except OSError:
                why = "回执指向的输入或产物无法读取"
        if not why and index_counts.get(d.get("index"), 0) != 1:
            why = "回执序号重复或乱序"
        out[owner] = {"confirmed": not why, "reason": why,
                      "receipt": d if not why else None}
    return out


def baseline_state(home: Path, cfg: dict, job: dict, adir: str,
                   products: dict | None = None) -> tuple[str, str, dict | None]:
    """Immutable ASR-product description carried from the SUCCESS RECEIPT.

    The receipt is verified immediately after the transcribe child returns.
    Reading/outline rendering happens AFTER that, so signing or committing
    from "whatever files are on disk now" would let a subtitle edited during
    post-processing be laundered into a fresh proof. This baseline pins the
    critical products to the hashes the receipt actually confirmed.
    """
    baseline = job.get("receipt")
    if not baseline and not job.get("task_id"):
        return "not_required", "", None
    if not isinstance(baseline, dict):
        return "missing", "本次生成没有已确认的成功回执基线", None
    recorded = baseline.get("products")
    if not isinstance(recorded, dict):
        return "mismatched", "成功回执基线缺少产物表", baseline
    if str(baseline.get("input_sha256") or "") \
            != str(job.get("expected_sha256") or ""):
        return "mismatched", "回执输入摘要与派发时确定的目标摘要不一致", baseline
    real = products if products is not None else _products(
        home, cfg, adir, job["artifact_prefix"], job)
    for kind in required_products(job):
        rec, now = recorded.get(kind), real.get(kind)
        if not isinstance(rec, dict) or not isinstance(now, dict):
            return "mismatched", "成功回执基线缺少产物记录：%s" % kind, baseline
        # A receipt records name/bytes/sha256 only; `present` is a property of
        # the CURRENT scan and must independently still be true.
        if now.get("present") is not True:
            return ("mismatched",
                    "回执确认的关键产物在提交前缺失：%s" % kind, baseline)
        for field in ("bytes", "name", "sha256"):
            if rec.get(field) != now.get(field):
                return ("mismatched",
                        "回执确认的关键产物在后处理期间被改写：%s（%s）"
                        % (kind, field), baseline)
    return "matched", "", baseline


def _marker_state(home: Path, cfg: dict, job: dict, marker: dict) -> tuple[str, str]:
    if marker["state"] == "absent":
        return "absent", marker["error"]
    if marker["state"] == "invalid":
        return "invalid", marker["error"]
    d = marker["data"]
    checks = (
        (d.get("ok") is True, "完成标记记录为失败"),
        # A proof MUST name a real attempt, but its id is an opaque safe
        # segment (production uses 12 hex chars; fixtures may use shorter).
        # The binding is enforced by `_marker_artifact_dir()` and the receipt
        # comparison below, not by an arbitrary minimum length.
        (isinstance(d.get("attempt_id"), str)
         and bool(d["attempt_id"].strip())
         and "/" not in d["attempt_id"]
         and "\\" not in d["attempt_id"]
         and ".." not in d["attempt_id"],
         "完成标记缺少独立的生成尝试编号"),
        (isinstance(d.get("artifact_sha256"), str)
         and len(d["artifact_sha256"]) == 64, "完成标记缺少产物聚合摘要"),
        (str(d.get("run_id") or "") == str(job.get("run_id") or ""), "运行 ID 不匹配"),
        (str(d.get("asset_id") or "") == str(job.get("asset_id") or ""),
         "素材 ID 不匹配"),
        (str(d.get("pending_token") or "") == str(job.get("pending_token") or ""),
         "预留令牌不匹配"),
        (str(d.get("input_sha256") or "")
         == str(job.get("generation_digest") or job.get("source_digest") or ""),
         "输入摘要不匹配"),
        (str(d.get("expected_sha256") or "") == str(job.get("expected_sha256") or ""),
         "目标摘要不匹配"),
        (str(d.get("revision") or "") == str(job.get("target_revision") or ""),
         "版本号不匹配"),
        (str(d.get("reservation_dir") or "") == reservation_dir(job),
         "预留目录不匹配"),
        (str(d.get("artifact_prefix") or "") == str(job.get("artifact_prefix") or ""),
         "产物前缀不匹配"),
    )
    for good, why in checks:
        if not good:
            return "mismatch", why
    # The proof names the WINNING attempt directory. It must stay inside this
    # reservation; an absolute path / traversal / foreign dir is a mismatch.
    adir = _marker_artifact_dir(job, d)
    if not adir:
        return "mismatch", "完成标记指向的产物目录不属于本次预留"
    # Re-hash EVERY product on disk. A subtitle edited after signing changes
    # its SHA-256 / size and is rejected here instead of being laundered.
    real = _products(home, cfg, adir, job["artifact_prefix"], job)
    recorded = d["products"]
    if set(recorded) != set(real):
        return "mismatch", "完成标记的产物清单与实际产物不一致"
    for kind, now in real.items():
        rec = recorded[kind]
        for field in ("present", "bytes", "name", "sha256"):
            if rec.get(field) != now.get(field):
                return "mismatch", ("产物在标记签发后被改写：%s（%s）"
                                    % (kind, field))
    if _artifact_digest(real) != d.get("artifact_sha256"):
        return "mismatch", "产物聚合摘要与完成标记不一致"
    # The ORIGINAL success receipt's critical-product hashes must survive all
    # the way to the final commit. A proof WITHOUT a receipt used to skip this
    # comparison entirely; it can no longer be laundered into a publish.
    rec = d.get("receipt")
    if not isinstance(rec, dict) or not isinstance(rec.get("products"), dict):
        return "mismatch", "完成标记缺少与本次派发绑定的成功回执"
    for field in ("task_id", "attempt_id", "asset_id", "input_sha256"):
        if not isinstance(rec.get(field), str) or not rec[field]:
            return "mismatch", "成功回执缺少绑定字段：%s" % field
    if str(rec.get("attempt_id") or "") != str(d.get("attempt_id") or "") \
            or str(rec.get("asset_id") or "") != str(d.get("asset_id") or ""):
        return "mismatch", "成功回执与完成标记的尝试/素材绑定不一致"
    for kind in CRITICAL:
        b = rec["products"].get(kind)
        now = real.get(kind)
        if not isinstance(b, dict) or not isinstance(now, dict):
            return "mismatch", "完成标记缺少回执产物记录：%s" % kind
        if now.get("present") is not True:
            return "mismatch", "最终产物缺失：%s" % kind
        for field in ("bytes", "name", "sha256"):
            if b.get(field) != now.get(field):
                return "mismatch", ("最终产物与成功回执基线不一致：%s（%s）"
                                    % (kind, field))
    return "matched", ""


def product_dir(home: Path, cfg: dict, job: dict) -> str:
    """Directory whose products `assess()` inspects.

    When a structurally valid proof exists, it is the WINNING attempt dir
    recorded by that proof; otherwise it is the job's own (fresh attempt)
    dir. This keeps the planner, generator and commit gate in agreement.
    """
    marker = read_marker(home, job)
    if marker["state"] == "present":
        adir = _marker_artifact_dir(job, marker["data"])
        if adir:
            return adir
    return job["artifact_dir"]


def assess(home: Path, cfg: dict, job: dict, *,
           require_marker: bool = True) -> dict:
    """STRICT completion check for a pending version produced by THIS run.

    `require_marker=False` is the generator-side pre-check before signing.
    Publishing MUST use require_marker=True (the commit path never signs).
    """
    adir = product_dir(home, cfg, job)
    products = _products(home, cfg, adir, job["artifact_prefix"], job)
    formats = {}
    for kind in ("subtitle", "transcript"):
        p = Path(home) / adir / cfg["naming"][kind].format(
            stem=job["artifact_prefix"])
        if not p.is_file():
            formats[kind] = {"valid": False, "cues": 0, "silent": False,
                             "overlaps": 0, "reason": "文件缺失"}
        elif kind == "subtitle":
            formats[kind] = parse_subtitle(
                p.read_text(encoding="utf-8", errors="replace"), p.suffix)
        else:
            text = p.read_text(encoding="utf-8", errors="replace")
            formats[kind] = {"valid": True, "cues": 0, "silent": False,
                             "overlaps": 0,
                             "empty": not bool(text.strip()), "reason": ""}
    meta = _meta_state(home, cfg, adir, job["artifact_prefix"])
    sub = formats["subtitle"]
    asr_only = bool(job.get("asr_only"))
    critical = required_products(job)
    silent = bool(meta["no_speech"] if asr_only else sub.get("silent"))
    no_speech = bool(meta["no_speech"] and silent)
    marker = read_marker(home, job)
    marker_state, marker_note = _marker_state(home, cfg, job, marker)
    digest_ok = ((job.get("generation_digest") or job["source_digest"])
                 == job["expected_sha256"])

    reasons = []
    for k in critical:
        if not products.get(k, {}).get("present"):
            reasons.append("关键产物缺失：%s" % k)
    if not asr_only and not sub["valid"]:
        reasons.append("字幕格式无效：%s" % sub["reason"])
    if silent:
        # Real silence is a THREE-WAY agreement: empty transcript, zero-cue
        # subtitle and an explicit successful no_speech state from the
        # generator. A lone empty file is damage, not silence.
        if not (no_speech and meta["ok"] is True):
            reasons.append("静音产物缺少明确的 no_speech 成功状态"
                           "（空文件且无成功状态不能发布）")
        if not formats["transcript"].get("empty"):
            reasons.append("静音状态下逐字稿必须为空（三者需一致）")
    else:
        if not formats["transcript"]["valid"] or formats["transcript"].get("empty"):
            reasons.append("逐字稿为空或缺失")
    if not digest_ok:
        reasons.append("生成输入摘要与目标版本不一致")
    if meta["ok"] is not True:
        reasons.append("本次生成元信息未标记成功（meta.ok）：%s"
                       % (meta["note"] or "ok 字段缺失"))
    if require_marker and marker_state != "matched":
        reasons.append("完成标记 %s：%s" % (marker_state, marker_note))
    rec_state, rec_note, rec_baseline = baseline_state(
        home, cfg, job, adir, products)
    if rec_state in ("missing", "mismatched"):
        reasons.append(rec_note)

    return {
        "ok": not reasons, "reasons": reasons,
        "receipt_state": rec_state, "receipt_note": rec_note,
        "receipt": rec_baseline,
        "products": products, "formats": formats,
        "silent": silent, "no_speech": no_speech,
        "overlaps": sub.get("overlaps", 0),
        "zero_length": sub.get("zero_length", 0),
        "meta_ok": meta["ok"], "meta_note": meta["note"],
        "marker_state": marker_state, "marker_note": marker_note,
        "critical_ok": all(products.get(k, {}).get("present") for k in critical),
        "optional_missing": [k for k, v in products.items()
                             if not v["present"] and k not in critical],
        "input_sha256": job.get("generation_digest") or job["source_digest"],
        "expected_sha256": job["expected_sha256"],
        "digest_ok": digest_ok,
        "run_id": job.get("run_id") or "",
        "revision": int(job.get("target_revision") or 1),
        "asset_id": job.get("asset_id") or "",
        "lookup_key": job.get("lookup_key") or "",
        "pending_token": job.get("pending_token") or "",
        "artifact_dir": adir,
        "reservation_dir": reservation_dir(job),
        "attempt_id": str(job.get("attempt_id") or ""),
        "verification": {
            "media_sha256": "unknown",
            "artifacts_format": "verified" if (asr_only and not reasons) or sub["valid"] else "invalid",
            "generation_provenance": "verified" if digest_ok else "unknown",
            "input_sha256": job.get("generation_digest") or job["source_digest"],
            "source": "generated",
        },
    }


def verify_published(home: Path, cfg: dict, entry: dict) -> dict:
    """LENIENT playability check for imported / already-published data.

    Never demands meta.ok, a completion marker, or a historical input digest.
    A zero-cue subtitle is playable (the player shows a no-speech notice).
    """
    cur = entry["current"]
    art = cur["artifacts"]
    files = cur.get("files") or {}
    products = {}
    for kind, pattern in cfg["naming"].items():
        name = files.get(kind)
        p = Path(home) / art["dir"] / name if name else None
        present = bool(p and p.is_file())
        products[kind] = {"present": present, "name": name or "",
                          "bytes": (p.stat().st_size if present else 0)}
    sub = products.get("subtitle") or {}
    sub_fmt = {"valid": False, "cues": 0, "silent": False, "overlaps": 0,
               "reason": "字幕文件缺失"}
    if sub["present"]:
        p = Path(home) / art["dir"] / sub["name"]
        sub_fmt = parse_subtitle(p.read_text(encoding="utf-8", errors="replace"),
                                 p.suffix)
    import manifest as _manifest
    media_state = _manifest.media_state(home, cur["media"])
    verification = cur.get("verification")
    if not isinstance(verification, dict):
        verification = {
            "media_sha256": "unknown", "artifacts_format": "unknown",
            "generation_provenance": "unknown", "input_sha256": None,
            "source": "imported",
        }
    reasons = []
    pending = cur.get("alignment") == "pending"
    if pending and not products.get("chunks", {}).get("present"):
        reasons.append("字幕待生成的素材缺少转写分块")
    if not pending and (not sub["present"] or not sub_fmt["valid"]):
        reasons.append("字幕缺失或格式无效")
    if sub_fmt.get("silent") and not bool(cur.get("silent")):
        reasons.append("字幕为空但清单未声明静音（current.silent）；按损坏处理")
    if not products.get("transcript", {}).get("present"):
        reasons.append("逐字稿缺失")
    if media_state == "missing":
        reasons.append("媒体文件失联")
    elif media_state == "changed":
        reasons.append("媒体字节与登记指纹不一致")
    return {
        "playable": not reasons, "reasons": reasons,
        "products": products, "subtitle_format": sub_fmt,
        "media_state": media_state,
        "silent": bool(sub_fmt.get("silent")) or bool(cur.get("silent")),
        "alignment_pending": pending,
        "verification": verification,
        "source": verification.get("source") or "imported",
    }


def build_current(home: Path, cfg: dict, job: dict, entry: dict,
                  media: dict, status: dict, *, label: str | None = None,
                  provenance: str = "generated",
                  previous: dict | None = None) -> dict:
    """FULL current-version description."""
    files = {k: (v["name"] if v["present"] else None)
             for k, v in status["products"].items()}
    new_media = dict(media)
    new_media["revision"] = int(job["target_revision"])
    generated = provenance == "generated"
    cues = int(status["formats"]["subtitle"].get("cues") or 0)
    result = {
        "revision": int(job["target_revision"]),
        "asset_id": job["asset_id"],
        "content_sha256": job["expected_sha256"],
        "input_sha256": status["input_sha256"] if generated else None,
        "media": new_media,
        "artifacts": {"revision": int(job["target_revision"]),
                      "dir": job["artifact_dir"],
                      "prefix": job["artifact_prefix"]},
        "files": files,
        "video_name": str(entry.get("video_name") or ""),
        "duration": entry.get("duration"),
        "cue_count": cues,
        "silent": bool(status.get("silent")),
        "overlaps": int(status.get("overlaps") or 0),
        "zero_length": int(status.get("zero_length") or 0),
        "label": label or job.get("label") or "",
        "state": "published",
        "verified": generated,
        "complete": status if generated else None,
        "verification": {
            "media_sha256": "verified",
            "artifacts_format": "verified",
            "generation_provenance": "verified" if generated else "unknown",
            "input_sha256": status["input_sha256"] if generated else None,
            "source": "generated" if generated else "imported",
        },
        "run_id": job["run_id"] if generated else "",
        "pending_token": job.get("pending_token") or "" if generated else "",
        "attempt_id": str(job.get("attempt_id") or ""),
        "reservation_dir": status.get("reservation_dir") or job["artifact_dir"],
    }
    if job.get("asr_only"):
        result["alignment"] = "pending"
    if previous is not None:
        keep = ("verified", "complete", "verification", "input_sha256",
                "run_id", "pending_token")
        # A NEW isolated attempt must keep ITS OWN identity. Copying the old
        # attempt id would make `current` describe files from a different dir.
        if not job.get("attempt_id"):
            keep += ("attempt_id", "reservation_dir")
        for k in keep:
            if k in previous:
                result[k] = previous[k]
    return result
