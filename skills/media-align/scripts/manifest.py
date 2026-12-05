#!/usr/bin/env python3
"""Read-only v3 manifest consumer for the player builder.

The workspace skill owns ALL writes to manifest.json. This module exposes no
write helpers so the two copies can never diverge on upsert semantics.

Only v3 (`asset_id` + `current`) is accepted. A corrupt / non-v3 / incomplete
manifest raises an explicit ManifestFormatError so a failed player build NEVER
overwrites a previously published index.html with an empty page. Only a
MISSING manifest.json initialises an empty workbook. Types are checked before
any conversion, so a malformed manifest cannot produce an uncaught traceback.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import re
from pathlib import Path

MANIFEST_NAME = "manifest.json"
VERSION = 3
SNAPSHOT_META_NAME = "media-workspace-manifest-sha256"
_SNAPSHOT_RE = re.compile(
    r'<meta\s+name="%s"\s+content="([0-9a-f]{64})"\s*/?>' % SNAPSHOT_META_NAME,
    re.I)
CURRENT_REQUIRED = ("revision", "asset_id", "content_sha256",
                    "media", "artifacts", "files", "state")


class ManifestFormatError(Exception):
    """Explicit format error; the caller must keep the previous player page."""


class CorruptManifestError(ManifestFormatError):
    """manifest.json is unreadable."""


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _text(v) -> bool:
    return isinstance(v, str) and bool(v.strip())


def _safe_rel(v) -> bool:
    if not _text(v):
        return False
    s = v.replace("\\", "/")
    if s.startswith("/") or re.match(r"^[A-Za-z]:", s):
        return False
    return all(part != ".." for part in s.split("/"))


def _bad(msg: str):
    raise ManifestFormatError(msg + "。已保留原播放页，未写入任何文件。")


_LAYOUT_MOD = None


def _layout_validator():
    """The SAME pure-v3 layout validator the workspace manifest uses.

    Cross-skill loading (already used for the cue validator) guarantees that
    `status`, manifest writes and player builds can never disagree about which
    layout is legitimate.
    """
    global _LAYOUT_MOD
    if _LAYOUT_MOD is None:
        p = (Path(__file__).resolve().parents[2] / "media-workspace"
             / "scripts" / "layout.py")
        if not p.is_file():
            raise RuntimeError(
                "找不到 media-workspace/scripts/layout.py：播放页重建必须与"
                "发布闸门共用同一份 v3 布局校验器；请一并安装 media-workspace skill。")
        spec = importlib.util.spec_from_file_location("_media_ws_layout", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _LAYOUT_MOD = mod
    return _LAYOUT_MOD


def load_with_digest(workspace: Path) -> tuple[dict, str]:
    """Parse + validate + hash the SAME raw bytes used for rendering.

    The player page carries this digest in a fixed meta tag. A batch can then
    tell whether the published entry actually reflects the CURRENT manifest,
    without reading the manifest a second time after rendering.
    """
    p = Path(workspace) / MANIFEST_NAME
    if not p.is_file():
        return {"version": VERSION, "materials": []}, hashlib.sha256(b"").hexdigest()
    raw = p.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    try:
        data = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeError, OSError) as exc:
        raise CorruptManifestError(
            "清单文件损坏或无法读取（%s：%s）。已保留原播放页，未写入任何文件；"
            "请从备份恢复或修复 JSON 后重试。" % (type(exc).__name__, exc)) from exc
    if not isinstance(data, dict) or not isinstance(data.get("materials"), list):
        _bad("清单结构不合法（缺少 materials 数组）")
    v = data.get("version")
    if not _is_int(v) or v != VERSION:
        _bad("清单版本不是 v3（读到 %r，类型 %s）；本版只接受整数 3"
             % (v, type(v).__name__))
    seen = set()
    for i, m in enumerate(data["materials"], 1):
        if not isinstance(m, dict):
            _bad("第 %d 条素材不是对象" % i)
        aid = m.get("asset_id")
        if not _text(aid):
            _bad("第 %d 条素材缺少 asset_id；本版只接受 v3 格式" % i)
        if aid in seen:
            _bad("第 %d 条素材的 asset_id 重复：%r" % (i, aid))
        seen.add(aid)
        rev = m.get("revision")
        if not _is_int(rev) or rev <= 0:
            _bad("第 %d 条素材的 revision 不是正整数" % i)
        mat_digest = m.get("content_sha256")
        if not _text(mat_digest):
            _bad("第 %d 条素材缺少 content_sha256" % i)
        cur = m.get("current")
        if not isinstance(cur, dict):
            _bad("第 %d 条素材缺少 current 当前版本描述" % i)
        for k in CURRENT_REQUIRED:
            if k not in cur:
                _bad("第 %d 条素材的 current 缺少必需字段 %r" % (i, k))
        # Full structural validation lives here too (the player can be run
        # stand-alone), with the same rules as the workspace validator.
        if cur.get("asset_id") != aid:
            _bad("第 %d 条素材的 current.asset_id 与素材身份不一致" % i)
        if not _is_int(cur.get("revision")) or cur["revision"] != rev:
            _bad("第 %d 条素材的 current.revision 与顶层不一致" % i)
        if cur.get("content_sha256") != mat_digest:
            _bad("第 %d 条素材的 current.content_sha256 与素材摘要不一致" % i)
        if cur.get("state") != "published":
            _bad("第 %d 条素材的 current.state 不是 published" % i)
        media, art, files = cur.get("media"), cur.get("artifacts"), cur.get("files")
        if not isinstance(media, dict) or not _safe_rel(media.get("path")):
            _bad("第 %d 条素材的 current.media.path 不是合法相对路径" % i)
        if not _is_int(media.get("revision")) or media["revision"] != rev:
            _bad("第 %d 条素材的 current.media.revision 与当前版本不一致" % i)
        if media.get("content_sha256") != mat_digest:
            _bad("第 %d 条素材的 current.media.content_sha256 与摘要不一致" % i)
        if not isinstance(art, dict) or not _safe_rel(art.get("dir")) \
                or not _text(art.get("prefix")):
            _bad("第 %d 条素材的 current.artifacts 缺少合法 dir/prefix" % i)
        if not _is_int(art.get("revision")) or art["revision"] != rev:
            _bad("第 %d 条素材的 current.artifacts.revision 与当前版本不一致" % i)
        required = ("chunks", "transcript") if _layout_validator().subtitle_pending(cur) else ("subtitle", "transcript")
        if not isinstance(files, dict) or not all(_text(files.get(k)) for k in required):
            _bad("第 %d 条素材的 current.files 缺少逐字稿或字幕" % i)
        for k, v in files.items():
            if v is not None and (not _text(v) or "/" in v or ".." in v):
                _bad("第 %d 条素材的 current.files.%s 不是合法文件名" % (i, k))
        for k in ("verification", "complete"):
            v = cur.get(k)
            if v is not None and not isinstance(v, dict):
                _bad("第 %d 条素材的 current.%s 必须是对象或 null" % (i, k))
        for k in ("verified", "silent"):
            v = cur.get(k)
            if v is not None and not isinstance(v, bool):
                _bad("第 %d 条素材的 current.%s 必须是布尔值" % (i, k))
        for k in ("cue_count", "overlaps", "zero_length"):
            v = cur.get(k)
            if v is not None and not _is_int(v):
                _bad("第 %d 条素材的 current.%s 必须是整数" % (i, k))
        for k in ("video_name", "label", "input_sha256", "run_id",
                  "pending_token"):
            v = cur.get(k)
            if v is not None and not isinstance(v, str):
                _bad("第 %d 条素材的 current.%s 必须是字符串" % (i, k))
        ver = cur.get("verification")
        if isinstance(ver, dict) and ver.get("source") is not None \
                and not isinstance(ver.get("source"), str):
            _bad("第 %d 条素材的 current.verification.source 必须是字符串" % i)
        pending = m.get("pending")
        if pending is not None:
            if not isinstance(pending, dict):
                _bad("第 %d 条素材的 pending 不是对象" % i)
            if not _is_int(pending.get("revision")) \
                    or pending["revision"] != rev + 1:
                _bad("第 %d 条素材的 pending.revision 不连续" % i)
            if not _text(pending.get("token")) \
                    or not _text(pending.get("content_sha256")):
                _bad("第 %d 条素材的 pending 缺少 token 或摘要" % i)
            pm, pa = pending.get("media"), pending.get("artifacts")
            if not isinstance(pm, dict) or not _safe_rel(pm.get("path")) \
                    or pm.get("content_sha256") != pending["content_sha256"] \
                    or not _is_int(pm.get("revision")) \
                    or pm["revision"] != pending["revision"]:
                _bad("第 %d 条素材的 pending.media 结构或摘要不合法" % i)
            if not isinstance(pa, dict) or not _safe_rel(pa.get("dir")) \
                    or not _text(pa.get("prefix")) \
                    or not _is_int(pa.get("revision")) \
                    or pa["revision"] != pending["revision"]:
                _bad("第 %d 条素材的 pending.artifacts 结构不合法" % i)
            for k in ("state", "run_id", "supersedes"):
                v = pending.get(k)
                if v is not None and not isinstance(v, str):
                    _bad("第 %d 条素材的 pending.%s 必须是字符串" % (i, k))
    # Pure-v3 layout: the player NEVER renders a flat legacy layout, a
    # cross-material directory, a reference-only medium or a top-level mirror.
    try:
        lay = _layout_validator()
    except RuntimeError as exc:
        _bad(str(exc))
    try:
        lay.validate_layout(data)
    except lay.LayoutError as exc:
        _bad("清单布局不是纯 v3（%s）" % exc)
    return data, digest


def load(workspace: Path) -> dict:
    """Read-only compatibility wrapper; no digest needed by callers."""
    return load_with_digest(workspace)[0]


def snapshot_meta(digest: str) -> str:
    return '<meta name="%s" content="%s">' % (SNAPSHOT_META_NAME, digest)


def snapshot_digest_from_html(text: str) -> str | None:
    """Read the manifest snapshot an entry page was BUILT from."""
    m = _SNAPSHOT_RE.search(text or "")
    return m.group(1) if m else None


def player_key(material: dict) -> str:
    """Stable dropdown identity: asset_id ONLY."""
    return str(material.get("asset_id") or "")


def current_view(material: dict) -> dict:
    """Strict v3 schema check + one normalised view. No legacy fallback."""
    def bad(msg):
        raise ManifestFormatError(
            "素材 %s 的当前版本描述不合法：%s。已保留原播放页，未写入任何文件。"
            % (player_key(material), msg))

    cur = material.get("current")
    if not isinstance(cur, dict):
        bad("缺少 current")
    for k in CURRENT_REQUIRED:
        if k not in cur:
            bad("缺少字段 %r" % k)
    aid = player_key(material)
    if cur.get("asset_id") != aid:
        bad("current.asset_id 与素材身份不一致")
    rev = material.get("revision")
    if not _is_int(rev) or rev <= 0 or not _is_int(cur.get("revision")) \
            or cur["revision"] != rev:
        bad("顶层 revision 与 current.revision 不一致或类型非法")
    media, art, files = cur.get("media"), cur.get("artifacts"), cur.get("files")
    if not isinstance(media, dict) or not _safe_rel(media.get("path")):
        bad("current.media 缺少合法 path")
    if not _is_int(media.get("revision")) or media["revision"] != rev:
        bad("current.media.revision=%r 与当前版本 r%d 不一致"
            % (media.get("revision"), rev))
    if not isinstance(art, dict) or not _safe_rel(art.get("dir")) \
            or not _text(art.get("prefix")):
        bad("current.artifacts 缺少合法 dir/prefix")
    if not _is_int(art.get("revision")) or art["revision"] != rev:
        bad("current.artifacts.revision=%r 与当前版本 r%d 不一致"
            % (art.get("revision"), rev))
    awaiting = _layout_validator().subtitle_pending(cur)
    if not isinstance(files, dict) or (not awaiting and not _text(files.get("subtitle"))):
        bad("current.files 缺少字幕")
    if cur.get("state") != "published":
        bad("state 不是 published")

    ver = cur.get("verification")
    return {
        "revision": rev, "asset_id": aid,
        "media": dict(media), "artifacts": dict(art), "files": dict(files),
        "video": str(media.get("path") or ""),
        "video_name": str(cur.get("video_name")
                          or Path(str(media.get("path") or "")).name),
        "dir": str(art.get("dir") or ""),
        "duration": cur.get("duration"),
        "alignment_pending": awaiting,
        "cue_count": cur.get("cue_count"),
        "verified": cur.get("verified"),
        "verification": ver,
        "silent": bool(cur.get("silent")
                       or (isinstance(cur.get("complete"), dict)
                           and cur["complete"].get("silent"))),
        "source": ver.get("source") if isinstance(ver, dict) else "imported",
    }
