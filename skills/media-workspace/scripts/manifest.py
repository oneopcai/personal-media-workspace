#!/usr/bin/env python3
"""Workspace state for 个人音视频工作台 — ONE contract only: manifest v3.

Runtime contract (1.3.3)
-------------------------
  version = 3, every material has `asset_id` (stable uuid4) and `label`.
  `current` is the ONLY description of the visible content:
     media / artifacts / files / revision / content_sha256 / state
  `pending` is the ONLY description of a reserved, not-yet-published version.
  Identity is resolved by `asset_id` ONLY. There is no legacy reader, no
  numeric-id fallback, no stem-based binding, no migration entry point and
  NO top-level mirror of media/product fields. Legacy mirror fields that
  already exist in converted data are never read, written or removed at
  runtime.

  A non-v3 / malformed manifest produces an explicit ManifestFormatError.
  Only a MISSING manifest.json initialises an empty v3 workbook.

Conditional writes (P0)
-----------------------
  relink / replace / publish_revision all re-read the manifest INSIDE one
  short root-lock transaction and verify asset id, expected current revision,
  expected content digest, target revision, reservation token, media bytes and
  the staged description. A result that read r1 but arrives after r2 was
  published is refused with a retryable reason; the current version is kept.

All writes are cross-process locked and atomically published via os.replace.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import tempfile
import uuid
from pathlib import Path

import layout
import locks

VERSION = 3
MANIFEST_NAME = "manifest.json"

# Required structural fields of `current`. Optional provenance fields
# (verified / complete / verification / input_sha256 / run_id / pending_token /
# video_name / duration / cue_count / label) are deliberately NOT required:
# imported historical data has them set to null / false.
CURRENT_REQUIRED = ("revision", "asset_id", "content_sha256",
                    "media", "artifacts", "files", "state")


class CorruptManifestError(Exception):
    """manifest.json is unreadable or not v3; writes are refused."""


class ManifestFormatError(CorruptManifestError):
    """Explicit, actionable format error (never silently an empty workbook)."""


def _empty() -> dict:
    return {"version": VERSION, "materials": []}


def _require(cond: bool, message: str) -> None:
    if not cond:
        raise ManifestFormatError(message)


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _text(v) -> bool:
    return isinstance(v, str) and bool(v.strip())


def _safe_rel(v) -> bool:
    """Workspace-relative only: no absolute path, no drive, no `..`."""
    if not _text(v):
        return False
    s = v.replace("\\", "/")
    if s.startswith("/") or re.match(r"^[A-Za-z]:", s):
        return False
    return all(part != ".." for part in s.split("/"))


def validate(data: dict) -> dict:
    """Strict v3 schema check. Types are checked BEFORE any conversion so a
    malformed manifest always produces ManifestFormatError, never a traceback.
    """
    _require(isinstance(data, dict) and isinstance(data.get("materials"), list),
             "清单结构不合法：缺少 materials 数组。原文件已保留，未做任何写入。")
    version = data.get("version")
    _require(_is_int(version) and version == VERSION,
             "清单版本不是 v3（读到 %r，类型 %s）。本版只接受整数 3；"
             "其他工作根目录需先做一次性离线转换后再使用。"
             % (version, type(version).__name__))
    seen_ids = set()
    for i, m in enumerate(data["materials"], 1):
        _require(isinstance(m, dict), "第 %d 条素材不是对象" % i)
        aid = m.get("asset_id")
        _require(_text(aid),
                 "第 %d 条素材缺少有效的 asset_id；本版只接受 v3 格式，"
                 "请先做一次性离线转换。" % i)
        _require(aid not in seen_ids,
                 "第 %d 条素材的 asset_id 重复：%r" % (i, aid))
        seen_ids.add(aid)
        _require("label_locked" not in m or isinstance(m["label_locked"], bool),
                 "第 %d 条素材的 label_locked 必须是布尔值" % i)
        rev = m.get("revision")
        _require(_is_int(rev) and rev > 0,
                 "第 %d 条素材的 revision 不是正整数" % i)
        digest = m.get("content_sha256")
        _require(_text(digest), "第 %d 条素材缺少 content_sha256" % i)
        cur = m.get("current")
        _require(isinstance(cur, dict),
                 "第 %d 条素材缺少 current 当前版本描述；请先做一次性离线转换。" % i)
        for k in CURRENT_REQUIRED:
            _require(k in cur, "第 %d 条素材的 current 缺少必需字段 %r" % (i, k))
        _require(cur.get("asset_id") == aid,
                 "第 %d 条素材的 current.asset_id 与素材身份不一致" % i)
        _require(_is_int(cur.get("revision")) and cur["revision"] == rev,
                 "第 %d 条素材的顶层 revision 与 current.revision 不一致" % i)
        _require(cur.get("content_sha256") == digest,
                 "第 %d 条素材的 current.content_sha256 与素材摘要不一致" % i)
        _require(cur.get("state") == "published",
                 "第 %d 条素材的 current.state 不是 published" % i)

        media, art, files = cur.get("media"), cur.get("artifacts"), cur.get("files")
        _require(isinstance(media, dict), "第 %d 条素材的 current.media 不是对象" % i)
        _require(_safe_rel(media.get("path")),
                 "第 %d 条素材的 current.media.path 不是合法的相对路径" % i)
        _require(_is_int(media.get("revision")) and media["revision"] == rev,
                 "第 %d 条素材的 current.media.revision 与当前版本不一致" % i)
        _require(_text(media.get("content_sha256"))
                 and media["content_sha256"] == digest,
                 "第 %d 条素材的 current.media.content_sha256 缺失或与摘要不一致" % i)

        _require(isinstance(art, dict), "第 %d 条素材的 current.artifacts 不是对象" % i)
        _require(_safe_rel(art.get("dir")) and _text(art.get("prefix")),
                 "第 %d 条素材的 current.artifacts.dir/prefix 不是合法相对值" % i)
        _require(_is_int(art.get("revision")) and art["revision"] == rev,
                 "第 %d 条素材的 current.artifacts.revision 与当前版本不一致" % i)

        _require(isinstance(files, dict), "第 %d 条素材的 current.files 不是对象" % i)
        for k, v in files.items():
            _require(v is None or (_text(v) and "/" not in v and ".." not in v),
                     "第 %d 条素材的 current.files.%s 不是合法文件名" % (i, k))
        required = ("chunks", "transcript") if layout.subtitle_pending(cur) else ("subtitle", "transcript")
        for k in required:
            _require(_text(files.get(k)),
                     "第 %d 条素材的 current.files.%s 缺少文件名" % (i, k))
        # Optional provenance / status fields: type-check nested values too,
        # otherwise a malformed `verification` or `complete` survives `status`
        # and crashes a later reader with a traceback.
        for k in ("verification", "complete"):
            v = cur.get(k)
            _require(v is None or isinstance(v, dict),
                     "第 %d 条素材的 current.%s 必须是对象或 null" % (i, k))
        for k in ("verified", "silent"):
            v = cur.get(k)
            _require(v is None or isinstance(v, bool),
                     "第 %d 条素材的 current.%s 必须是布尔值" % (i, k))
        for k in ("cue_count", "overlaps", "zero_length"):
            v = cur.get(k)
            _require(v is None or _is_int(v),
                     "第 %d 条素材的 current.%s 必须是整数" % (i, k))
        for k in ("video_name", "label", "input_sha256", "run_id",
                  "pending_token", "state"):
            v = cur.get(k)
            _require(v is None or isinstance(v, str),
                     "第 %d 条素材的 current.%s 必须是字符串" % (i, k))
        verification = cur.get("verification")
        if isinstance(verification, dict):
            _require(verification.get("source") is None
                     or isinstance(verification.get("source"), str),
                     "第 %d 条素材的 current.verification.source 必须是字符串" % i)

        pending = m.get("pending")
        if pending is not None:
            _require(isinstance(pending, dict),
                     "第 %d 条素材的 pending 不是对象" % i)
            _require(_is_int(pending.get("revision"))
                     and pending["revision"] == rev + 1,
                     "第 %d 条素材的 pending.revision 不连续" % i)
            _require(_text(pending.get("token"))
                     and _text(pending.get("content_sha256")),
                     "第 %d 条素材的 pending 缺少 token 或摘要" % i)
            pmedia, part = pending.get("media"), pending.get("artifacts")
            _require(isinstance(pmedia, dict) and _safe_rel(pmedia.get("path")),
                     "第 %d 条素材的 pending.media.path 不是合法相对路径" % i)
            _require(pmedia.get("content_sha256") == pending["content_sha256"],
                     "第 %d 条素材的 pending.media 摘要与预留摘要不一致" % i)
            _require(_is_int(pmedia.get("revision"))
                     and pmedia["revision"] == pending["revision"],
                     "第 %d 条素材的 pending.media.revision 不连续" % i)
            _require(isinstance(part, dict) and _safe_rel(part.get("dir"))
                     and _text(part.get("prefix")),
                     "第 %d 条素材的 pending.artifacts 缺少合法 dir/prefix" % i)
            _require(_is_int(part.get("revision"))
                     and part["revision"] == pending["revision"],
                     "第 %d 条素材的 pending.artifacts.revision 不连续" % i)
            for k in ("state", "run_id", "supersedes"):
                v = pending.get(k)
                _require(v is None or isinstance(v, str),
                         "第 %d 条素材的 pending.%s 必须是字符串" % (i, k))
    # Pure-v3 LAYOUT check: both readers (workspace + player) call the SAME
    # validator. Flat legacy paths, cross-material dirs, reference-only media
    # and deprecated top-level mirrors are hard format errors, never a silent
    # fallback. Types above are checked first so a bad shape errors cleanly.
    try:
        layout.validate_layout(data)
    except layout.LayoutError as exc:
        raise ManifestFormatError(
            "清单布局不是纯 v3（%s）。原文件已保留，未做任何写入；"
            "请先用包外的一次性迁移脚本把旧布局数据转成 v3。" % exc) from exc
    return data


def load(workspace: Path, *, strict: bool = False) -> dict:
    """Only a MISSING file initialises an empty workbook.

    A corrupt / non-v3 / incomplete manifest ALWAYS raises: falling back to an
    empty list used to let the player overwrite a good index.html with an
    empty page (P1).
    """
    p = Path(workspace) / MANIFEST_NAME
    if not p.is_file():
        return _empty()
    try:
        raw = p.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (json.JSONDecodeError, OSError, UnicodeError) as exc:
        raise CorruptManifestError(
            "清单文件损坏或无法读取（%s：%s）。原文件已保留，未做任何写入；"
            "请从备份恢复或手工修复 JSON 后重试。" % (type(exc).__name__, exc)) from exc
    return validate(data)


def load_for_write(workspace: Path) -> dict:
    return load(workspace, strict=True)


def _atomic_write(workspace: Path, data: dict) -> None:
    ws = Path(workspace)
    ws.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".manifest-", suffix=".json", dir=str(ws))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, ws / MANIFEST_NAME)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save(workspace: Path, data: dict) -> None:
    data = dict(data)
    data["version"] = VERSION
    _atomic_write(workspace, validate(data))


@contextlib.contextmanager
def transaction(workspace: Path, wait: float = 30.0):
    """Read -> modify -> atomic publish inside ONE cross-process lock."""
    with locks.root_lock(workspace, wait):
        data = load_for_write(workspace)
        yield data
        save(workspace, data)


def new_asset_id() -> str:
    return uuid.uuid4().hex


def key_of(material: dict) -> str:
    """Identity is asset_id ONLY."""
    return str(material.get("asset_id") or "")


def player_key(material: dict) -> str:
    return key_of(material)


def find(data: dict, key: str):
    """Exact asset_id match. No stem fallback, no legacy-id fallback."""
    if not key:
        return None
    for m in data.get("materials", []):
        if str(m.get("asset_id") or "") == str(key):
            return m
    return None


def find_by_hash(data: dict, digest: str) -> list:
    return [m for m in data.get("materials", [])
            if str((m.get("current") or {}).get("content_sha256") or "") == digest]


def find_by_pending_hash(data: dict, digest: str) -> list:
    return [m for m in data.get("materials", [])
            if str((m.get("pending") or {}).get("content_sha256") or "") == digest]


def pending_token(asset_id: str, revision: int, digest: str) -> str:
    """Content-addressed reservation token (one source of truth)."""
    return hashlib.sha256(("%s|r%d|%s" % (asset_id, revision, digest))
                          .encode("utf-8")).hexdigest()[:12]


def media_state(workspace: Path, media: dict) -> str:
    """`missing` / `changed` / `verified` / `unknown` for a media file."""
    rel = str((media or {}).get("path") or "")
    if not rel:
        return "missing"
    p = Path(workspace) / rel
    if not p.is_file():
        return "missing"
    expected = str((media or {}).get("content_sha256") or "")
    if not expected:
        return "unknown"
    try:
        h = hashlib.sha256()
        with p.open("rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
        return "verified" if h.hexdigest() == expected else "changed"
    except OSError:
        return "unknown"


def _update_label(material: dict, label: str | None, expected_label: str | None = None) -> None:
    if label and (expected_label is None or
                  (not material.get("label_locked") and material.get("label") == expected_label)):
        material["label"] = label
        if expected_label is None:
            material["label_locked"] = True
    if material.get("label") and isinstance(material.get("current"), dict):
        material["current"]["label"] = material["label"]


def apply_current(material: dict, current: dict, *, label: str | None = None,
                  expected_label: str | None = None) -> dict:
    """Publish ONE complete current description; NO top-level mirror fields.

    Kept minimal on purpose: media, artifacts and product filenames live ONLY
    inside `current`. Legacy mirror fields in converted data are left alone.
    """
    material["current"] = current
    material["revision"] = int(current["revision"])
    material["content_sha256"] = current.get("content_sha256")
    _update_label(material, label, expected_label)
    material.pop("pending", None)
    return material


GENERATION_FIELDS = ("revision", "content_sha256", "current")


def upsert(workspace: Path, entry: dict) -> dict:
    """Register by asset_id only. A new entry MUST carry its own asset_id."""
    ws = Path(workspace)
    with transaction(ws) as data:
        aid = str(entry.get("asset_id") or "")
        _require(bool(aid), "登记素材必须带 asset_id（身份只按 asset_id 定位）")
        for m in data["materials"]:
            if str(m.get("asset_id") or "") == aid:
                m.update({k: v for k, v in entry.items()
                          if k in GENERATION_FIELDS or k in ("label", "stem")})
                return m
        # A brand-new material carries ONLY current v3 fields. `entry` comes
        # from discover.for_job() and also holds display metadata (video_name,
        # stem, duration, cue_count); copying it wholesale created deprecated
        # TOP-LEVEL mirror fields, which pure v3 now rejects outright.
        fresh = {k: v for k, v in entry.items()
                 if k in GENERATION_FIELDS or k in ("asset_id", "label", "label_locked")}
        fresh.setdefault("revision", int((fresh.get("current") or {})
                                         .get("revision") or 1))
        data["materials"].append(fresh)
        return fresh


def upsert_checked(workspace: Path, entry: dict, *, key: str | None,
                   expected_revision: int | None,
                   allow_label: bool = False, expected_current: dict | None = None,
                   auto_label_from: str | None = None) -> tuple[dict | None, str]:
    """Conditional update: refuse late results after remove / rename / publish."""
    if not key:
        return upsert(workspace, entry), "ok"
    ws = Path(workspace)
    with transaction(ws) as data:
        target = find(data, key)
        if target is None:
            return None, "素材已被删除，丢弃过期结果（可重试）"
        if (expected_revision is not None
                and int(target.get("revision") or 1) != int(expected_revision)):
            return None, "素材版本已被替换，丢弃过期结果（可重试）"
        if expected_current is not None:
            fields = ("media", "artifacts", "files", "alignment")
            if any(target["current"].get(k) != expected_current.get(k) for k in fields):
                return None, "素材产物已更新，丢弃过期结果（可重试）"
        for k in GENERATION_FIELDS:
            if k in entry:
                target[k] = entry[k]
        label = entry.get("label") if allow_label or auto_label_from is not None else None
        _update_label(target, label, auto_label_from)
        return target, "ok"


def remove(workspace: Path, asset_id: str) -> bool:
    ws = Path(workspace)
    with transaction(ws) as data:
        before = len(data["materials"])
        data["materials"] = [m for m in data["materials"]
                             if key_of(m) != asset_id]
        return len(data["materials"]) != before


def reset(workspace: Path) -> None:
    ws = Path(workspace)
    with transaction(ws) as data:
        data["materials"] = []


def rename(workspace: Path, asset_id: str, label: str) -> bool:
    ws = Path(workspace)
    with transaction(ws) as data:
        m = find(data, asset_id)
        if m is None:
            return False
        _update_label(m, label)
        return True


def _retry(why: str):
    return False, why + "；当前版本已保留，请重新读取状态后重试", None


def relink(workspace: Path, asset_id: str, media: dict, *,
           expected_revision: int, expected_sha256: str) -> tuple[bool, str]:
    """Conditional same-content relocation INSIDE one short transaction.

    A relink that read r1 but arrives after r2 was published must never write
    r1 media into the r2 entry (that made the player reject the material).
    """
    ws = Path(workspace)
    with transaction(ws) as data:
        m = find(data, asset_id)
        if m is None:
            return False, "素材已被删除；当前版本已保留，请重新读取状态后重试"
        cur = m["current"]
        if (int(m.get("revision") or 0) != int(expected_revision)
                or int(cur.get("revision") or 0) != int(expected_revision)):
            return False, ("重定位读到 r%d，提交时当前版本已变为 r%d；"
                           "已拒绝，当前版本保留，请重试"
                           % (expected_revision, int(m.get("revision") or 0)))
        if str(cur.get("content_sha256") or "") != expected_sha256:
            return False, "素材内容摘要已变化；已拒绝，当前版本保留，请重试"
        if str(media.get("content_sha256") or "") != expected_sha256:
            return False, "新位置的媒体摘要与目标版本不一致；relink 只接受同一内容"
        if media_state(ws, media) != "verified":
            return False, "新位置的媒体不可验证（缺失或内容已变）；已拒绝，请重试"
        new_media = dict(media)
        new_media["revision"] = int(cur["revision"])   # never downgrade
        cur["media"] = new_media
        return True, "ok"


def replace(workspace: Path, asset_id: str, media: dict, digest: str,
            token: str, *, expected_revision: int, expected_sha256: str,
            target_revision: int) -> tuple[bool, str, dict | None]:
    """Reserve a pending version with an EXACT, interleaving-safe identity."""
    ws = Path(workspace)
    with transaction(ws) as data:
        m = find(data, asset_id)
        if m is None:
            return _retry("素材已被删除")
        cur = m["current"]
        now = int(m.get("revision") or 0)
        if now != int(expected_revision) or int(cur.get("revision") or 0) != now:
            return _retry("替换读到 r%d，提交时当前版本已变为 r%d"
                          % (expected_revision, now))
        if digest == str(cur.get("content_sha256") or ""):
            return _retry("目标内容与当前可见版本相同，无需替换；"
                          "拒绝创建与可见版同摘要的歧义预留")
        if str(cur.get("content_sha256") or "") != expected_sha256:
            return _retry("当前内容摘要已变化")
        if int(target_revision) != now + 1:
            return _retry("目标版本 r%d 与当前版本 r%d 不连续"
                          % (target_revision, now))
        want_token = pending_token(asset_id, target_revision, digest)
        if token != want_token:
            return _retry("预留令牌与目标版本/摘要不匹配")
        if str(media.get("content_sha256") or "") != digest:
            return _retry("暂存媒体摘要与目标摘要不一致")
        if media_state(ws, media) != "verified":
            return _retry("暂存媒体不可验证")
        new_media = dict(media)
        new_media["revision"] = target_revision
        old = dict(m.get("pending") or {})
        if (int(old.get("revision") or 0) == target_revision
                and old.get("token") == token
                and str(old.get("content_sha256") or "") == digest
                and str((old.get("media") or {}).get("path") or "")
                == str(new_media.get("path") or "")
                and media_state(ws, old.get("media") or {}) == "verified"):
            if not old["media"].get("origin_id") and new_media.get("origin_id"):
                old["media"]["origin_id"] = new_media["origin_id"]
            return True, "ok", old
        m["pending"] = {
            "revision": target_revision,
            "token": token,
            "content_sha256": digest,
            "media": new_media,
            "artifacts": {
                "revision": target_revision,
                "dir": "materials/%s/r%d/%s" % (asset_id, target_revision, token),
                "prefix": "source",
            },
            "state": "awaiting_generation",
            "run_id": uuid.uuid4().hex,
            "supersedes": str(old.get("token") or ""),
        }
        return True, "ok", m["pending"]


def cancel_pending(workspace: Path, asset_id: str, *,
                   expected_revision: int,
                   expected_sha256: str) -> tuple[bool, str]:
    """Explicit operator action: abandon an invalid / unwanted reservation.

    Conditional like every other write: a concurrent publish of r2 makes this
    a no-op-with-reason instead of silently deleting the newer reservation.
    """
    ws = Path(workspace)
    with transaction(ws) as data:
        m = find(data, asset_id)
        if m is None:
            return False, "素材已被删除"
        if int(m.get("revision") or 0) != int(expected_revision):
            return False, ("读到 r%d，提交时当前版本已变为 r%d；未改动清单"
                           % (expected_revision, int(m.get("revision") or 0)))
        if str((m.get("current") or {}).get("content_sha256") or "") \
                != expected_sha256:
            return False, "当前内容摘要已变化；未改动清单"
        if not m.get("pending"):
            return True, "没有待处理版本需要放弃"
        m.pop("pending", None)
        return True, "ok"


def publish_revision(workspace: Path, asset_id: str, expected_revision: int,
                     result: dict) -> tuple[bool, str, dict | None]:
    """Commit a generated version ONLY if the reservation still matches."""
    def no(why):
        return False, why + "；上一版保持可播", None

    ws = Path(workspace)
    with transaction(ws) as data:
        m = find(data, asset_id)
        if m is None:
            return no("素材已被删除")
        if int(m.get("revision") or 0) != int(expected_revision):
            return no("素材版本已被替换")
        pending = dict(m.get("pending") or {})
        if not pending:
            return no("没有待处理版本预留，拒绝普通结果冒充版本提交")
        cur = result.get("current")
        if not isinstance(cur, dict):
            return no("缺少完整当前版本描述")
        comp = dict(cur.get("complete") or {})
        ver = dict(cur.get("verification") or {})
        rev = int(cur.get("revision") or 0)
        digest = str(cur.get("content_sha256") or "")
        media = dict(cur.get("media") or {})
        art = dict(cur.get("artifacts") or {})
        files = dict(cur.get("files") or {})
        checks = (
            (rev == int(pending.get("revision") or 0), "待处理版本已变化"),
            (str(cur.get("asset_id") or "") == str(m.get("asset_id") or ""),
             "素材身份不匹配"),
            (str(cur.get("pending_token") or "") == str(pending.get("token") or ""),
             "预留令牌已变化"),
            (str(cur.get("run_id") or "") == str(pending.get("run_id") or ""),
             "运行 ID 已变化"),
            (digest == str(pending.get("content_sha256") or ""),
             "目标摘要与预留不一致"),
            (str(cur.get("input_sha256") or "") == digest,
             "生成输入摘要与目标版本不一致"),
            (str(media.get("content_sha256") or "") == digest,
             "托管媒体摘要与目标版本不一致"),
            (media.get("origin_id") == (pending.get("media") or {}).get("origin_id"),
             "媒体来源记录与待处理版本不一致"),
            (int(media.get("revision") or 0) == rev
             and int(art.get("revision") or 0) == rev,
             "媒体/产物版本与当前版本不一致"),
            (media_state(ws, media) == "verified", "托管媒体不可验证"),
            (bool(files.get("subtitle")) and bool(files.get("transcript")),
             "当前版本描述缺少逐字稿或字幕"),
            (comp.get("ok") is True, "新版本产物未完成性校验"),
            (str(comp.get("marker_state") or "") == "matched",
             "完成标记不是本次生成的有效标记"),
            (str(comp.get("receipt_state") or "not_required")
             in ("matched", "not_required"),
             "缺少与本次生成绑定的成功回执基线"),
            (str(comp.get("input_sha256") or "") == digest,
             "校验记录的输入摘要与目标版本不一致"),
            (str(comp.get("revision") or "") == str(rev),
             "校验记录的版本号与目标版本不一致"),
            (cur.get("verified") is True, "新版本产物未通过校验"),
            (ver.get("generation_provenance") == "verified",
             "缺少本次生成的溯源证明"),
            # The published product dir must belong to THIS reservation. A
            # proof that switched to a foreign / traversal directory can never
            # turn a stale attempt's artefacts into the new visible version.
            (bool(str((pending.get("artifacts") or {}).get("dir") or ""))
             and (str(art.get("dir") or "") ==
                  str((pending.get("artifacts") or {}).get("dir") or "")
                  or str(art.get("dir") or "").replace("\\", "/").startswith(
                      str((pending.get("artifacts") or {}).get("dir") or "")
                      + "/attempts/")),
             "产物目录不属于本次预留"),
            (str(comp.get("artifact_dir") or "") == str(art.get("dir") or ""),
             "完成证明记录的实际生成目录与发布目录不一致"),
        )
        for good, why in checks:
            if not good:
                return no(why)
        apply_current(m, cur, label=result.get("label"), expected_label=result.get("auto_label_from"))
        return True, "ok", m
