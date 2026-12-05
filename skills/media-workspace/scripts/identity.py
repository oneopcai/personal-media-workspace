#!/usr/bin/env python3
"""Stable media identity and ONE unified asset resolver (v3 only).

Contract
--------
  * A material is located by `asset_id` ONLY; media, artifacts and product
    filenames come from `current` (or `pending` for a reserved version).
    There is NO stem-based binding, no legacy reader, no numeric-id lookup.
  * A brand-new material gets a uuid `asset_id` and its own UUID directory
    `materials/<asset_id>/r1/` with the `source` prefix. First-time import of
    already-generated products uses an EXPLICIT `--artifacts-dir` / prefix
    supplied by the caller; it is never guessed from the input filename.
  * Content identity is a streaming SHA-256. Equal size / name / timestamp are
    never proof of equality.
  * Managed ingest writes media/<asset_id>/r<rev>[/<token>]/source<ext>.
    Replacement / relocation ALWAYS use an independent copy: a hard link to a
    source edited in place would silently change the bytes a version claims.
  * Absolute source paths live only here (and in local memory); they are never
    written into manifest.json, run.log or index.html.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import uuid
from pathlib import Path

VIDEO_EXT = {".mp4", ".mkv", ".webm", ".flv", ".mov", ".avi",
             ".mts", ".m2ts", ".ts", ".wav", ".mp3", ".m4a", ".flac"}


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            block = f.read(chunk)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def canonical(path: Path) -> str:
    return os.path.normcase(os.path.normpath(str(Path(path).resolve())))


def same_drive(a: Path, b: Path) -> bool:
    try:
        return os.path.splitdrive(str(a))[0].lower() == os.path.splitdrive(str(b))[0].lower()
    except (ValueError, IndexError):
        return True


def safe_rel(target: Path, base: Path) -> str | None:
    try:
        return os.path.relpath(Path(target).resolve(), Path(base).resolve()).replace("\\", "/")
    except (ValueError, OSError):
        return None


def ingest_media(home: Path, video: Path, cfg: dict,
                 asset_id: str, revision: int, digest: str, *,
                 token: str | None = None,
                 copy_only: bool = False) -> dict:
    """Place a verified playable copy inside the root; return media info."""
    home = Path(home).resolve()
    video = Path(video).resolve()
    ext = video.suffix.lower() or ".mp4"
    dest_dir = home / cfg["layout"]["media"] / asset_id / ("r%d" % revision)
    if token:
        dest_dir = dest_dir / token
    dest = dest_dir / ("source" + ext)
    dest_dir.mkdir(parents=True, exist_ok=True)
    size = video.stat().st_size

    if dest.is_file():
        try:
            if sha256_file(dest) == digest and (not copy_only or dest.stat().st_nlink == 1):
                return {"mode": "managed",
                        "storage": "copy" if copy_only else _storage(dest, video),
                        "path": safe_rel(dest, home) or "",
                        "size_bytes": size, "content_sha256": digest,
                        "revision": revision, "snapshot": bool(copy_only),
                        "token": token or ""}
        except OSError:
            pass

    staging = dest_dir / (".ingest-%d-%s.tmp" % (os.getpid(), os.urandom(4).hex()))
    methods = ("copy",) if copy_only else ("hardlink", "copy")
    for how in methods:
        try:
            if how == "hardlink" and same_drive(video, dest):
                os.link(video, staging)
            elif how == "copy":
                shutil.copy2(video, staging)
            else:
                continue
            if sha256_file(staging) != digest:
                raise OSError("staged bytes do not match the source digest")
            os.replace(staging, dest)
            rel = safe_rel(dest, home)
            if not rel:
                raise OSError("托管路径无法解析为工作台内相对路径")
            return {"mode": "managed", "storage": how, "path": rel,
                    "size_bytes": size, "content_sha256": digest,
                    "revision": revision, "snapshot": bool(copy_only),
                    "token": token or ""}
        except (OSError, NotImplementedError):
            try:
                if staging.exists():
                    staging.unlink()
            except OSError:
                pass

    # Pure v3 publishes MANAGED media ONLY. A "reference-only" entry used to
    # survive here as a fallback, letting an out-of-root video be registered;
    # the shared layout validator now rejects it, so fail loudly instead.
    raise RuntimeError(
        "媒体无法托管入库：同盘硬链接与复制均失败（或跨盘限制）。"
        "纯 v3 不接受仅引用媒体；请把视频放到工作台同盘的可读位置后重试。")


def _storage(dest: Path, video: Path) -> str:
    try:
        return "hardlink" if os.path.samefile(dest, video) else "copy"
    except OSError:
        return "copy"


def artifacts_of(material: dict) -> dict:
    """Visible artifact location comes from `current` ONLY."""
    import manifest as _manifest
    cur = material.get("current")
    if not isinstance(cur, dict) or not isinstance(cur.get("artifacts"), dict):
        raise _manifest.ManifestFormatError(
            "素材缺少 current.artifacts；本版只接受 v3 清单。")
    a = dict(cur["artifacts"])
    a["revision"] = int(cur.get("revision") or 1)
    return a


def classify_inputs(home: Path, cfg: dict, videos: list[Path],
                    data: dict | None = None) -> dict:
    """Batch-level dedup + REAL identity collisions.

    Managed media ALL live at `media/<asset_id>/rN/source.<ext>`, so every
    video in a batch may legitimately be named `source.mp4`. A basename is
    therefore NOT an identity. Resolve each input against the manifest by its
    content digest FIRST, then detect collisions on the ACTUAL target identity
    (asset_id for registered inputs; basename only for still-unregistered
    inputs, which would otherwise compete for one new directory).
    """
    import manifest as _manifest
    if data is None:
        data = _manifest.load(home)
    items, errors = [], []
    seen_path: dict[str, dict] = {}
    seen_digest: dict[str, dict] = {}
    # Only UNREGISTERED inputs keep the legacy same-name guard.
    new_stems: dict[str, str] = {}
    # Registered target identity -> list of digests. A visible version and a
    # pending version of ONE asset (different content) are NOT a collision.
    registered: dict[str, set[str]] = {}
    deduped = 0
    for raw in videos:
        v = Path(raw).expanduser().resolve()
        if not v.is_file():
            errors.append("视频不存在或不是普通文件：%s" % v.name)
            continue
        if v.suffix.lower() not in VIDEO_EXT:
            errors.append("不支持的媒体格式：%s" % v.suffix)
            continue
        key = canonical(v)
        if key in seen_path:
            deduped += 1
            continue
        digest = sha256_file(v)
        stem = v.stem
        vis = _manifest.find_by_hash(data, digest)
        pend = _manifest.find_by_pending_hash(data, digest)
        candidates = vis + pend
        if len(candidates) > 1:
            errors.append(
                "同一内容匹配到多条素材（%s），请用 --id 明确指定目标条目。"
                % ", ".join(str(c.get("asset_id") or "")[:12] for c in candidates))
            continue
        asset_id = str(candidates[0].get("asset_id") or "") if candidates else ""
        if asset_id:
            registered.setdefault(asset_id, set()).add(digest)
        else:
            norm = stem.casefold()
            if norm in new_stems and new_stems[norm] != digest:
                errors.append(
                    "两个未登记的同名视频内容不一致（%r），会争用同一新产物目录。"
                    "请重命名其中一个后重试。" % stem)
                continue
            new_stems.setdefault(norm, digest)
        if digest in seen_digest:
            deduped += 1
            continue
        item = {"video": v, "stem": stem, "digest": digest,
                "size": v.stat().st_size,
                "asset_id": asset_id,
                "existing": candidates[0] if candidates else None,
                "match_kind": ("visible" if vis else "pending") if candidates
                              else "new",
                "action": "existing" if candidates else "new"}
        seen_path[key] = item
        seen_digest[digest] = item
        items.append(item)
    return {"items": items, "errors": errors, "deduped": deduped}


def _err(message: str) -> dict:
    return {"ok": False, "error": message}


def resolve_asset_job(home: Path, cfg: dict, video: Path, *,
                      data: dict | None = None, key: str | None = None,
                      classified: dict | None = None,
                      artifacts_dir: str | None = None,
                      artifacts_prefix: str | None = None) -> dict:
    """Resolve ONE job from the manifest. add / batch / realign share it."""
    import manifest as _manifest

    home = Path(home)
    v = Path(video).expanduser().resolve()
    digest = sha256_file(v)
    data = data if data is not None else _manifest.load(home)

    cur = None
    match_kind = "new"
    if key:
        cur = _manifest.find(data, key)
        if cur is None:
            return _err("未找到素材：%s；请用 status 查看可用 --id。" % key)
        match_kind = "explicit"
    else:
        vis = _manifest.find_by_hash(data, digest)
        pend = _manifest.find_by_pending_hash(data, digest)
        if len(vis) + len(pend) > 1:
            return _err("同一内容匹配到多条素材，请用 --id 明确指定目标条目。")
        if vis:
            cur, match_kind = vis[0], "visible"
        elif pend:
            cur, match_kind = pend[0], "pending"

    run_id = ""
    token = ""
    generation_digest = digest

    reservation = None
    if cur is None:
        aid = _manifest.new_asset_id()
        target = 1
        reservation = "materials/%s/r1" % aid
        if artifacts_dir:
            # Pure v3: a first import may READ products from an explicit
            # directory, but it can NEVER register that directory as
            # `current.artifacts.dir`. The imported files are staged into
            # this material's own UUID attempt directory first.
            art = {"revision": 1,
                   "dir": "materials/%s/r1/attempts/%s" % (
                       aid, uuid.uuid4().hex[:12]),
                   "prefix": "source"}
        else:
            art = {"revision": 1, "dir": reservation, "prefix": "source"}
        media = {}
        expected = digest
        needs_publish = False
        generation_input = v
        label = v.name
        lookup = aid
        explicit_import = bool(artifacts_dir)
        import_source = {
            "dir": artifacts_dir or "",
            "prefix": artifacts_prefix or "source",
        }
    else:
        aid = str(cur["asset_id"] or "")
        curdesc = cur["current"]
        visible = int(cur["revision"] or 1)
        pending = dict(cur.get("pending") or {})
        vis_digest = str(curdesc.get("content_sha256") or "")
        pend_digest = str(pending.get("content_sha256") or "")
        label = cur.get("label") or v.name
        lookup = aid
        explicit_import = False
        import_source = None
        reservation = None

        if match_kind == "explicit":
            if pend_digest and digest == pend_digest:
                match_kind = "pending"
            elif digest == vis_digest:
                match_kind = "visible"
            else:
                match_kind = "mismatch"
        if match_kind == "mismatch":
            return _err("传入视频内容既不匹配当前可见版本，也不匹配待处理版本；"
                        "拒绝把该输入的产物发布给另一版本。请用 --id 指定目标，"
                        "传入待处理版本对应文件，或用 replace 登记新版本。")

        if match_kind == "pending":
            target = int(pending.get("revision") or visible + 1)
            art = dict(pending.get("artifacts") or {})
            media = dict(pending.get("media") or {})
            expected = pend_digest or digest
            needs_publish = True
            token = str(pending.get("token") or "")
            run_id = str(pending.get("run_id") or "")
            snap = home / str(media.get("path") or "")
            if not snap.is_file():
                return _err("待处理版本的托管媒体缺失，请重新执行 replace 预留新版本。")
            try:
                generation_digest = sha256_file(snap)
            except OSError:
                return _err("待处理版本的托管媒体不可读，请重新执行 replace。")
            if generation_digest != expected:
                return _err("待处理版本的托管媒体内容已变化，拒绝用错误字节生成；"
                            "请重新执行 replace 预留新版本。")
            generation_input = snap
        else:
            target = visible
            art = dict(artifacts_of(cur))
            media = dict(curdesc.get("media") or {})
            expected = vis_digest or digest
            needs_publish = False
            snap = home / str(media.get("path") or "")
            if snap.is_file() and _manifest.media_state(home, media) == "verified":
                generation_input = snap
            else:
                generation_input = v

    if digest != expected:
        return _err("输入内容摘要与目标版本不一致，拒绝派发。")
    if not art.get("dir") or not art.get("prefix"):
        return _err("产物目录/前缀缺失，清单不是有效的 v3 格式。")
    # Preflight and execution MUST agree on the resolved identity. The
    # classifier resolved it from the manifest by content digest; never let a
    # later filename-based decision silently switch the target material.
    if isinstance(classified, dict) and classified.get("asset_id"):
        prior = str(classified["asset_id"])
        if prior != aid:
            return _err("预检与执行的素材身份不一致（%s ≠ %s），拒绝派发；"
                        "请重新执行预检或用 --id 明确指定。" % (prior[:12], aid[:12]))
    art["revision"] = target

    # The reservation is the VERSION root: materials/<aid>/rN[/<token>].
    # A published version's current.artifacts.dir already ends with
    # /attempts/<old_id>; stripping that segment makes a fresh attempt a
    # SIBLING of the old one instead of a nested attempts/attempts/ tree
    # (which pure v3 layout rejects).
    adir = str(art.get("dir") or "").replace("\\", "/").rstrip("/")
    seg = adir.split("/")
    if len(seg) >= 2 and seg[-2] == "attempts":
        adir = "/".join(seg[:-2])
    reservation = adir

    return {
        "ok": True, "video": v, "stem": v.stem, "source_digest": digest,
        "asset_id": aid, "lookup_key": lookup, "label": label,
        "existing": cur, "match_kind": match_kind,
        "explicit_import": explicit_import,
        "import_source": import_source,
        "pending_hint": bool((cur or {}).get("pending"))
        and match_kind == "visible",
        "visible_revision": (int(cur["revision"]) if cur else 1),
        "target_revision": target, "expected_revision": (
            int(cur["revision"]) if cur else 1),
        "expected_sha256": expected,
        "artifact_dir": art["dir"], "artifact_prefix": art["prefix"],
        # reservation_dir is the STABLE root of this version. Generation
        # attempts write into <reservation>/attempts/<attempt_id>/ and the
        # winning attempt is recorded by the completion proof; the marker
        # itself always stays at the reservation root.
        "reservation_dir": reservation or art["dir"], "attempt_id": "",
        "media": media, "needs_publish": needs_publish,
        "generation_input": generation_input,
        "generation_digest": generation_digest,
        "pending_token": token,
        "run_id": run_id or os.urandom(8).hex(),
        "artifacts": art,
    }


def job_product(home: Path, cfg: dict, job: dict, kind: str) -> Path:
    """Absolute path of ONE product for a resolved job (never guessed).

    `retained_files` carries VALIDATED file names preserved from a published
    version (e.g. a user-authored `edited.reading.html`). Discovery, the
    completion check and `build_current()` all go through this one resolver,
    so a custom name can never silently become null in the new manifest.
    """
    d = Path(home) / job["artifact_dir"]
    retained = job.get("retained_files") or {}
    name = retained.get(kind)
    if not isinstance(name, str) or not name:
        name = cfg["naming"][kind].format(stem=job["artifact_prefix"])
    return d / name


def job_relative(home: Path, job: dict, kind: str, cfg: dict) -> str:
    return safe_rel(job_product(home, cfg, job, kind), home) or ""
