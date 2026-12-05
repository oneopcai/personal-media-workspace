#!/usr/bin/env python3
"""Pure-v3 layout validation, shared by BOTH manifest readers.

`media-workspace/scripts/manifest.py` imports this module directly;
`media-align/scripts/manifest.py` loads it through the SAME cross-skill
loader it already uses for the cue validator. Reading, writing and building
the player therefore all enforce ONE notion of a legitimate v3 layout.

A v3 material owns exactly two managed trees, both keyed by its asset_id:

  media/<asset_id>/r<N>[/<token>]/source.<ext>
  materials/<asset_id>/r<N>[/<token>][/attempts/<attempt_id>]

with artifacts.prefix == "source". A pending reservation MUST use its own
token in both trees. Flat legacy paths (media/legacy.mp4, materials/legacy),
cross-material directories, reference-only media and deprecated top-level
mirror fields are all hard format errors. There is no compatibility branch.
"""
from __future__ import annotations

import re
from pathlib import PurePosixPath

# Deprecated top-level mirrors of `current`. These used to let a legacy flat
# entry masquerade as v3 and, in the player, override the display name.
# Pure metadata (label / revision / cue_count / duration / stem) is NOT part
# of this list: it never resolves a path or an identity.
LEGACY_TOP_MIRRORS = ("id", "video", "media", "dir", "artifacts",
                      "subtitle", "reading", "video_name")


def subtitle_pending(current: dict) -> bool:
    return current.get("alignment") == "pending"

# An asset_id is an opaque non-empty token (uuid4().hex in production). The
# layout contract cares that the DIRECTORY belongs to THIS material, not about
# the token's alphabet; manifest.validate() owns the id's own type check.
_SEG = r"[A-Za-z0-9_-]{1,64}"
_AID = _SEG
_REV = r"r(\d+)"
_TOKEN = _SEG                          # pending_token() / attempt id
_EXT = r"[A-Za-z0-9]{1,8}"

MEDIA_RE = re.compile(
    r"^media/(" + _AID + r")/" + _REV + r"(?:/(" + _TOKEN + r"))?/source\.(" + _EXT + r")$")
ART_RE = re.compile(
    r"^materials/(" + _AID + r")/" + _REV
    + r"(?:/(" + _TOKEN + r"))?(?:/attempts/(" + _TOKEN + r"))?$")


class LayoutError(ValueError):
    """A manifest violates the pure-v3 layout contract."""


def _rel_ok(v) -> bool:
    if not isinstance(v, str) or not v:
        return False
    s = v.replace("\\", "/")
    if s.startswith("/") or re.match(r"^[A-Za-z]:", s):
        return False
    return all(p not in ("", ".", "..") for p in s.split("/"))


def validate_layout(data: dict) -> None:
    """Raise LayoutError on ANY non-v3 layout. Pure: no I/O, no side effects."""
    if not isinstance(data, dict) or not isinstance(data.get("materials"), list):
        raise LayoutError("清单结构不合法（缺少 materials 数组）")
    for i, m in enumerate(data["materials"], 1):
        where = "第 %d 条素材" % i
        if not isinstance(m, dict):
            raise LayoutError("%s 不是对象" % where)
        aid = str(m.get("asset_id") or "")
        if not aid:
            raise LayoutError("%s 缺少 asset_id" % where)
        for k in LEGACY_TOP_MIRRORS:
            if k in m:
                # NO exceptions: even a `video_name` identical to `label` is a
                # deprecated mirror. `current` keeps its own legitimate copy;
                # readers must never fall back to a top-level name.
                raise LayoutError(
                    "%s 含已废弃的顶层镜像字段 %s；v3 只允许 label / current / "
                    "pending 等现行字段" % (where, k))
        rev = m.get("revision")
        if not isinstance(rev, int) or isinstance(rev, bool) or rev <= 0:
            raise LayoutError("%s 的 revision 不是正整数" % where)
        cur = m.get("current")
        if not isinstance(cur, dict):
            raise LayoutError("%s 缺少 current" % where)
        if cur.get("alignment") not in (None, "pending"):
            raise LayoutError("%s 的字幕阶段状态无效" % where)
        if subtitle_pending(cur):
            files = cur.get("files")
            if (not isinstance(files, dict) or files.get("subtitle") is not None
                    or not isinstance(files.get("chunks"), str) or not files["chunks"]
                    or cur.get("cue_count") != 0):
                raise LayoutError("%s 的字幕待生成状态与产物清单不一致" % where)

        # ----- visible media -----
        media = cur.get("media")
        if not isinstance(media, dict):
            raise LayoutError("%s 的 current 缺少 media 对象" % where)
        path = str(media.get("path") or "")
        if not _rel_ok(path):
            raise LayoutError("%s 的 current.media.path 不是工作台内相对路径" % where)
        if str(media.get("mode") or "") == "reference" \
                or str(media.get("storage") or "") == "external":
            raise LayoutError("%s 是仅引用媒体（mode=reference / storage=external）；"
                              "本版只发布托管媒体" % where)
        mo = MEDIA_RE.match(path)
        if not mo:
            raise LayoutError(
                "%s 的 current.media.path 不是 v3 托管布局（应为 "
                "media/<asset_id>/rN[/<token>]/source.<ext>）：%s" % (where, path))
        if mo.group(1) != aid:
            raise LayoutError("%s 的 current.media.path 指向别的素材目录（%s ≠ %s）"
                              % (where, mo.group(1), aid))
        if int(mo.group(2)) != rev:
            raise LayoutError("%s 的 current.media.path 版本号与 r%d 不一致" % (where, rev))
        media_rev = media.get("revision")
        if media_rev != rev:
            raise LayoutError("%s 的 current.media.revision 与 r%d 不一致" % (where, rev))

        # ----- visible artifacts -----
        art = cur.get("artifacts")
        if not isinstance(art, dict):
            raise LayoutError("%s 的 current 缺少 artifacts 对象" % where)
        adir = str(art.get("dir") or "").rstrip("/")
        if not _rel_ok(adir):
            raise LayoutError("%s 的 current.artifacts.dir 不是工作台内相对路径" % where)
        ao = ART_RE.match(adir)
        if not ao:
            raise LayoutError(
                "%s 的 current.artifacts.dir 不是 v3 布局（应为 "
                "materials/<asset_id>/rN[/<token>][/attempts/<attempt_id>]）：%s"
                % (where, adir))
        if ao.group(1) != aid:
            raise LayoutError("%s 的 current.artifacts.dir 指向别的素材目录（%s ≠ %s）"
                              % (where, ao.group(1), aid))
        if int(ao.group(2)) != rev:
            raise LayoutError("%s 的 current.artifacts.dir 版本号与 r%d 不一致"
                              % (where, rev))
        if art.get("revision") != rev:
            raise LayoutError("%s 的 current.artifacts.revision 与 r%d 不一致" % (where, rev))
        # A prefix is a SINGLE safe filename stem (custom product names are a
        # supported v3 feature). What matters is that it cannot escape the
        # material's own attempt directory.
        prefix = str(art.get("prefix") or "")
        if not prefix or "/" in prefix or "\\" in prefix or prefix == ".." \
                or prefix.startswith("."):
            raise LayoutError("%s 的 current.artifacts.prefix 不是合法文件名 stem：%r"
                              % (where, prefix))

        # ----- pending reservation -----
        pend = m.get("pending")
        if pend is None:
            continue
        if not isinstance(pend, dict):
            raise LayoutError("%s 的 pending 不是对象" % where)
        prev = pend.get("revision")
        token = str(pend.get("token") or "")
        if not isinstance(prev, int) or prev != rev + 1 or not token:
            raise LayoutError("%s 的 pending 版本号或 token 不合法" % where)
        pm, pa = pend.get("media"), pend.get("artifacts")
        if not isinstance(pm, dict) or not isinstance(pa, dict):
            raise LayoutError("%s 的 pending 缺少 media / artifacts" % where)
        ppath = str(pm.get("path") or "")
        pdir = str(pa.get("dir") or "").rstrip("/")
        if not _rel_ok(ppath) or not _rel_ok(pdir):
            raise LayoutError("%s 的 pending 路径不是工作台内相对路径" % where)
        if str(pm.get("mode") or "") == "reference" \
                or str(pm.get("storage") or "") == "external":
            raise LayoutError("%s 的 pending 是仅引用媒体；本版只发布托管媒体" % where)
        pmo = MEDIA_RE.match(ppath)
        pao = ART_RE.match(pdir)
        if not pmo or not pao:
            raise LayoutError("%s 的 pending 路径不是 v3 托管布局" % where)
        if pmo.group(1) != aid or pao.group(1) != aid:
            raise LayoutError("%s 的 pending 路径指向别的素材目录" % where)
        if int(pmo.group(2)) != prev or int(pao.group(2)) != prev:
            raise LayoutError("%s 的 pending 路径版本号与 r%d 不一致" % (where, prev))
        if pmo.group(3) != token or pao.group(3) != token:
            raise LayoutError("%s 的 pending 路径未使用自身预留 token" % where)
        pprefix = str(pa.get("prefix") or "")
        if not pprefix or "/" in pprefix or "\\" in pprefix \
                or pprefix == ".." or pprefix.startswith("."):
            raise LayoutError("%s 的 pending.artifacts.prefix 不是合法文件名 stem"
                              % where)


def validate_relative(target: str, base: str) -> bool:
    """A path parsed from the manifest must remain INSIDE the product root."""
    try:
        PurePosixPath(str(base).replace("\\", "/")) / str(target).replace("\\", "/")
    except (TypeError, ValueError):
        return False
    return _rel_ok(target)
