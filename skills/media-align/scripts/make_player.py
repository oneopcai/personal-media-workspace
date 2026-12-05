#!/usr/bin/env python3
"""Build a self-contained playback page that AUTO-LOADS local media.

Two modes:
  * --video + --subtitle [--reading] : ONE material (legacy, still supported)
  * --workspace <dir>               : ALL materials from that directory's
                                      manifest.json, regenerated as ONE shared
                                      index.html (reading page per material)

Verified on Chrome file:// with default flags:
  * <video src="relative/path.mp4">  -> WORKS, same dir and ../ both fine.
  * <script src="subtitles.js">      -> WORKS (global JS is visible).
  * fetch("./subtitle.srt")          -> BLOCKED by CORS.
So videos use RELATIVE paths and subtitle text is either inlined or loaded via
an external <script src>. No user gesture, no server, no network request.

Privacy: the generated page contains media BASENAMES + relative paths and
subtitle text; NEVER absolute paths. The built-in demo reading page is
inlined into the template itself, so no sidecar copies are produced.
"""

from __future__ import annotations

import argparse
from array import array
import filecmp
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote

import manifest

HERE = Path(__file__).resolve().parent
DEFAULT_TEMPLATE = HERE.parent / "assets" / "player.html"
DEMO_DIR = DEFAULT_TEMPLATE.parent / "demo"
DEMO_FILES = ("默认演示.mp3", "默认演示.mp4", "默认演示.srt")
VIDEO_EXT = {".mp4", ".mkv", ".webm", ".flv", ".mov", ".avi", ".mts", ".m2ts", ".ts"}
AUDIO_EXT = {".wav", ".mp3", ".m4a", ".flac"}
WAVE_BINS = 1024
SUB_EXT = {".srt", ".vtt", ".json"}
EXTERNAL_THRESHOLD = 512 * 1024   # bytes of subtitle text
EXTERNAL_COUNT = 5                # or more than this many materials


def js_json(obj) -> str:
    """JSON literal safe to embed inside an inline <script>."""
    return json.dumps(obj, ensure_ascii=False).replace("</", r"<\/")


def js_string(text: str) -> str:
    return json.dumps(text, ensure_ascii=False).replace("</", r"<\/")


def waveform(path: Path, cache: Path | None = None) -> list[int]:
    """Build a bounded, time-ordered peak envelope without holding the audio."""
    if cache and cache.is_file():
        try:
            peaks = json.loads(cache.read_text(encoding="utf-8"))
            if (isinstance(peaks, list) and 0 < len(peaks) <= WAVE_BINS
                    and all(type(n) is int and 0 <= n <= 32768 for n in peaks)):
                return peaks
        except (OSError, ValueError):
            pass
    peaks = []
    frames_per_bin = 400  # 100 ms at 4 kHz
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-vn",
           "-ac", "1", "-ar", "4000", "-f", "s16le", "pipe:1"]
    with tempfile.TemporaryFile() as errors:
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errors) as process:
            peak = used = 0
            while raw := process.stdout.read(8192):
                samples = array("h", raw)
                if sys.byteorder != "little":
                    samples.byteswap()
                start = 0
                while start < len(samples):
                    end = min(len(samples), start + frames_per_bin - used)
                    block = samples[start:end]
                    peak = max(peak, max(block), -min(block))
                    used += end - start
                    start = end
                    if used == frames_per_bin:
                        peaks.append(peak)
                        peak = used = 0
                        if len(peaks) == WAVE_BINS:
                            peaks = [max(peaks[i], peaks[i + 1]) for i in range(0, WAVE_BINS, 2)]
                            frames_per_bin *= 2
            if used:
                peaks.append(peak)
            if process.wait() or not peaks:
                errors.seek(0)
                raise ValueError("无法生成音频波形：" + errors.read(500).decode("utf-8", "replace").strip())
    if cache:
        cache.parent.mkdir(parents=True, exist_ok=True)
        atomic_text(cache, json.dumps(peaks))
    return peaks


def atomic_text(path: Path, text: str) -> None:
    """Publish one file atomically so a failed write never breaks the page."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".publish-", suffix=".tmp",
                               dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def publish_demo_assets(html: str, output: Path) -> None:
    """Keep the fixed demo paths usable beside any published player."""
    if 'id="demo-cues-data"' not in html:
        return
    files = [DEMO_DIR / name for name in DEMO_FILES]
    for src in files:
        if not src.is_file() or not src.stat().st_size:
            raise OSError(f"缺少演示素材：{src.name}")
    dest = output.parent / "demo"
    dest.mkdir(parents=True, exist_ok=True)
    for src in files:
        target = dest / src.name
        if target.is_file() and filecmp.cmp(src, target, shallow=False):
            continue
        with tempfile.NamedTemporaryFile(dir=dest, prefix=".demo-", delete=False) as f:
            stage = Path(f.name)
        try:
            shutil.copyfile(src, stage)
            os.replace(stage, target)
        finally:
            stage.unlink(missing_ok=True)


def load_cue_validator():
    """The SAME strict cue validator used by the workspace publish gate.

    `versions.parse_subtitle()` is the single source of truth for timestamp
    grammar, cue text, silence and monotonic starts. Rebuilding a player with
    a mere cue COUNT used to accept an empty non-silent SRT and reversed
    timestamps, publishing a broken page over the last good index.html.
    """
    p = (Path(__file__).resolve().parents[2] / "media-workspace"
         / "scripts" / "versions.py")
    if not p.is_file():
        raise RuntimeError(
            "找不到 media-workspace/scripts/versions.py：播放页重建必须与"
            "发布闸门共用同一份字幕校验器；请一并安装 media-workspace skill。")
    spec = importlib.util.spec_from_file_location("_media_ws_versions", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.parse_subtitle


def original_filenames(workspace: Path, materials: list[dict]) -> dict[str, str]:
    folder = Path(__file__).resolve().parents[2] / "media-workspace" / "scripts"
    source = folder / "origins.py"
    if not source.is_file():
        return {}
    spec = importlib.util.spec_from_file_location("_media_ws_origins", source)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(folder))
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path.pop(0)
    lookup = getattr(mod, "current_filenames", None)
    return lookup(workspace, materials) if lookup is not None else {}


def count_cues(text: str, suffix: str) -> int:
    if suffix.lower() == ".json":
        try:
            data = json.loads(text)
            return len(data) if isinstance(data, list) else len(data.get("cues") or [])
        except json.JSONDecodeError:
            return 0
    return len(re.findall(
        r"\d{1,3}:\d{2}:\d{2}[,.]\d{1,3}\s*-->\s*\d{1,3}:\d{2}:\d{2}[,.]\d{1,3}", text))


def inject(html: str, boot: str) -> str:
    """Append bootstrap at the END of the product's inline script."""
    i = html.rfind("</script>")
    if i < 0:
        raise RuntimeError("模板中找不到产品内联脚本")
    return html[:i] + boot + "\n" + html[i:]


def _head_meta(html: str, tag: str) -> str:
    """Insert a fixed <head> meta tag, keeping it inside the same page."""
    i = html.lower().find("</head>")
    if i >= 0:
        return html[:i] + tag + "\n" + html[i:]
    j = html.lower().find("<head>")
    if j >= 0:
        k = j + len("<head>")
        return html[:k] + "\n" + tag + html[k:]
    return tag + "\n" + html


def with_snapshot(html: str, digest: str) -> str:
    """Stamp the page with the manifest bytes it was actually built from."""
    return _head_meta(html, manifest.snapshot_meta(digest))


SIDECAR_FILE_META = "media-workspace-subtitles-file"
SIDECAR_SHA_META = "media-workspace-subtitles-sha256"


def with_sidecar_meta(html: str, name: str, digest: str) -> str:
    """Declare the EXTERNAL subtitle sidecar this page depends on.

    The manifest snapshot proves which manifest produced the page, but not
    that the separately published `subtitles-<stamp>.js` still exists or is
    intact. These two tags let the workspace's readiness check verify that
    file with ZERO model work and rebuild only when it is missing / damaged.
    Inline pages carry no such tag and therefore have no sidecar to check.
    """
    tags = ('<meta name="%s" content="%s">\n'
            '<meta name="%s" content="%s">' % (SIDECAR_FILE_META, name,
                                               SIDECAR_SHA_META, digest))
    return _head_meta(html, tags)


SINGLE_BOOT = r"""
/* ===== AUTOLOAD BOOTSTRAP · SINGLE MATERIAL ===== */
(function () {
  var parsed = __IS_JSON__ ? parseCueJSON(__SUBTITLE_TEXT__) : parseSubtitleText(__SUBTITLE_TEXT__);
  var list = normalizeCues(parsed);
  if (!list.length) { console.warn("自动加载字幕为空"); return; }
  var src = {
    id: "single:1", label: __LABEL__, videoUrl: __VIDEO_REL__, videoName: __VIDEO_NAME__,
    originalFilename: __VIDEO_NAME__,
    audioPeaks: __AUDIO_PEAKS__,
    cues: list, cueLabel: __SUBTITLE_NAME__,
    duration: list[list.length - 1].end, lastTime: 0, reading: __READING_REL__
  };
  sources.push(src);
  renderSourceOptions();
  switchSource(src.id);
})();
"""

MULTI_BOOT = r"""
/* ===== AUTOLOAD BOOTSTRAP · ALL MATERIALS IN WORKSPACE =====
   Injected INSIDE the product script so it can reuse sources / renderSourceOptions /
   switchSource / parseSubtitleText / normalizeCues. Each material keeps its own
   video relative path, cue list and remembered playback position. */
(function () {
  var DEFS = __DEFS__;
  var EXTERNAL = __EXTERNAL__;
  var WORKSPACE = __WORKSPACE__;
  var workspacePath = displayDirectory(WORKSPACE.relativeUrl, WORKSPACE.name);
  var SUBS = window.__AV_SUBS || {};
  var first = null;
  DEFS.forEach(function (d) {
    var raw = EXTERNAL ? SUBS[d.id] : d.raw;
    var list;
    if (!raw) {
      // A signed no-speech material has an empty subtitle. Show it as a
      // STATE (dropdown label + cue-source label), never as a synthetic cue.
      if (!d.noSpeech && !d.alignmentPending) { console.warn("缺少字幕数据：" + d.id); return; }
      list = [];
    } else {
      try {
        list = normalizeCues(d.isJson ? parseCueJSON(raw) : parseSubtitleText(raw));
      } catch (err) {
        console.error("字幕解析失败：" + d.id, err); return;
      }
      if (!list.length) {
        if (!d.noSpeech) { console.warn("字幕为空：" + d.id); return; }
        list = [];
      }
    }
    var isSilent = Boolean(d.noSpeech);
    var src = {
      id: d.id,
      label: isSilent ? d.label + "（未检测到语音）" : d.label,
      videoUrl: d.video, videoName: d.videoName, originalFilename: d.originalFilename,
      workspacePath: workspacePath, managedPath: d.managedPath, subtitlePath: d.subtitlePath,
      audioPeaks: d.audioPeaks,
      cues: list,
      cueLabel: d.alignmentPending ? "字幕待生成" : isSilent ? "此素材未检测到语音" : d.subtitleName,
      alignmentPending: Boolean(d.alignmentPending),
      noSpeech: isSilent,
      duration: (typeof d.duration === "number" && d.duration > 0)
                ? d.duration : (list.length ? list[list.length - 1].end : 1),
      lastTime: 0, reading: d.reading
    };
    sources.push(src);
    if (!first) first = src.id;
  });
  renderSourceOptions();
  if (first) switchSource(first);
})();
"""


def build_single(video: Path, subtitle: Path, output: Path,
                 template: Path, label: str, reading: Path | None) -> tuple[int, str]:
    html = template.read_text(encoding="utf-8")
    rel_video = os.path.relpath(video, output.parent).replace("\\", "/")
    if reading and reading.is_file():
        rel_reading = os.path.relpath(reading, output.parent).replace("\\", "/")
    else:
        rel_reading = ""
    sub_text = subtitle.read_text(encoding="utf-8", errors="replace")
    is_json = subtitle.suffix.lower() == ".json"
    boot = (SINGLE_BOOT
            .replace("__IS_JSON__", "true" if is_json else "false")
            .replace("__LABEL__", js_string(label))
            .replace("__VIDEO_REL__", js_string(rel_video))
            .replace("__VIDEO_NAME__", js_string(video.name))
            .replace("__AUDIO_PEAKS__", js_json(waveform(video) if video.suffix.lower() in AUDIO_EXT else None))
            .replace("__SUBTITLE_NAME__", js_string(subtitle.name))
            .replace("__READING_REL__", js_string(rel_reading))
            .replace("__SUBTITLE_TEXT__", js_string(sub_text)))
    publish_demo_assets(html, output)
    atomic_text(output, inject(html, boot))
    return count_cues(sub_text, subtitle.suffix), rel_video


def build_workspace(workspace: Path, output: Path, template: Path,
                    threshold: int, external_count: int = EXTERNAL_COUNT
                    ) -> tuple[int, int, str]:
    data, digest = manifest.load_with_digest(workspace)
    materials = data["materials"]
    if not materials:
        # Empty state is published atomically too: a failed write must never
        # leave a truncated entry page behind. Empty pages are stamped too.
        html = template.read_text(encoding="utf-8")
        publish_demo_assets(html, output)
        atomic_text(output, with_snapshot(html, digest))
        return 0, 0, "empty"

    parse_sub = load_cue_validator()
    source_names = original_filenames(workspace, materials)
    defs, external_map, total_bytes, total_cues = [], {}, 0, 0
    for m in materials:
        # Version consistency: read the COMPLETE current-version description.
        # A v3 entry whose `current` is missing / inconsistent is skipped, so
        # a newer media revision can never be paired with an older subtitle
        # or reading page merely because both carry the same version number.
        view = manifest.current_view(m)
        # v3 only: a structural / version inconsistency raises and the whole
        # build aborts, keeping the previously published index.html intact.
        d_rel = view["dir"]
        base = workspace / d_rel if d_rel else workspace
        sub_name = str(view["files"].get("subtitle") or "")
        sub_path = base / sub_name
        video_abs = (workspace / view["video"]).resolve()
        # A structurally valid manifest is not proof of a playable material.
        # Broken KEY references must fail the whole build so the last good
        # index.html stays in place (reading pages remain an optional link).
        if not video_abs.is_file():
            raise manifest.ManifestFormatError(
                "素材 %s 的媒体文件缺失：%s。已保留原播放页，未写入任何文件；"
                "请用 relink 修复或移除该素材。" %
                (manifest.player_key(m), view["video"]))
        awaiting = view["alignment_pending"]
        if awaiting:
            if not all((base / view["files"][kind]).is_file() for kind in ("transcript", "chunks")):
                raise manifest.ManifestFormatError("字幕待生成的素材缺少逐字稿或分块：%s" % manifest.player_key(m))
            raw, fmt = "", {"cues": 0}
        else:
            if not sub_path.is_file():
                raise manifest.ManifestFormatError(
                    "素材 %s 的字幕文件缺失：%s。已保留原播放页，未写入任何文件；"
                    "请补齐字幕或移除该素材。" %
                    (manifest.player_key(m), sub_name))
            try:
                raw = sub_path.read_text(encoding="utf-8", errors="replace")
                fmt = parse_sub(raw, sub_path.suffix)
            except (OSError, UnicodeError, ValueError, TypeError) as exc:
                raise manifest.ManifestFormatError(
                    "素材 %s 的字幕无法校验：%s（%s）。已保留原播放页，"
                    "未写入任何文件。" %
                    (manifest.player_key(m), sub_name, type(exc).__name__)) from exc
            if not fmt["valid"]:
                raise manifest.ManifestFormatError(
                    "素材 %s 的字幕校验未通过（%s）：%s。已保留原播放页，"
                    "未写入任何文件。" %
                    (manifest.player_key(m), fmt.get("reason") or "格式无效", sub_name))
            if fmt.get("silent") and not view["silent"]:
                raise manifest.ManifestFormatError(
                    "素材 %s 的字幕为空但清单未声明静音（current.silent）。"
                    "已保留原播放页，未写入任何文件。" % manifest.player_key(m))
        total_bytes += len(raw.encode("utf-8"))
        total_cues += int(fmt.get("cues") or 0)
        reading_name = str(view["files"].get("reading") or "")
        reading_abs = (base / reading_name) if reading_name else None
        reading_rel = (os.path.relpath(reading_abs.resolve(), output.parent.resolve())
                      .replace("\\", "/")
                      if reading_abs and reading_abs.is_file() else "")
        d = {
            "id": manifest.player_key(m),
            # Display name comes from `label` ONLY. The deprecated top-level
            # mirrors (video_name / id) are rejected by the shared v3 layout
            # validator and must never be read here. The media filename is a
            # pure fallback, not a second identity source.
            "label": (str(m.get("label") or Path(view["video"]).name)
                      + ("（新版待处理）" if m.get("pending") else "")),
            "video": os.path.relpath(video_abs, output.parent.resolve()).replace("\\", "/"),
            "videoName": Path(view["video"]).name,
            "managedPath": view["video"].replace("\\", "/"),
            "subtitleName": sub_name,
            "subtitlePath": (Path(d_rel) / sub_name).as_posix() if sub_name else "",
            "isJson": sub_path.suffix.lower() == ".json",
            "reading": reading_rel,
            "duration": view["duration"],
            "noSpeech": bool(view["silent"]),
            "alignmentPending": awaiting,
        }
        if m["asset_id"] in source_names:
            d["originalFilename"] = source_names[m["asset_id"]]
        if video_abs.suffix.lower() in AUDIO_EXT:
            sha = view["media"].get("content_sha256")
            cache = (workspace / "cache" / "audio-waveform-v1" / (sha + ".json")
                     if isinstance(sha, str) and re.fullmatch("[0-9a-f]{64}", sha) else None)
            d["audioPeaks"] = waveform(video_abs, cache)
        external_map[d["id"]] = raw
        defs.append(d)

    external = total_bytes > threshold or len(defs) > external_count
    if not external:
        for d in defs:
            d["raw"] = external_map[d["id"]]

    html = template.read_text(encoding="utf-8")
    if external:
        # CONTENT-ADDRESSED sidecar. The filename hashes the FULL serialized
        # payload, not just the id list: the same collection with a new
        # revision / re-aligned subtitles gets a DIFFERENT immutable file.
        # Publish it FIRST, then atomically switch the entry page. Older
        # sidecars are deliberately kept: an older index.html (or a failed
        # write that left the old entry in place) may still reference them.
        payload = "window.__AV_SUBS = " + js_json(external_map) + ";\n"
        payload_sha = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        stamp = payload_sha[:16]
        js_path = output.parent / ("subtitles-%s.js" % stamp)
        try:
            already = js_path.is_file() and js_path.read_text(
                encoding="utf-8") == payload
        except (OSError, UnicodeError):
            already = False
        if not already:
            atomic_text(js_path, payload)
        # Declare the ON-DISK bytes, not the in-memory string: atomic_text()
        # opens in text mode and Windows may translate \n to \r\n. Hashing the
        # string would make a healthy sidecar look permanently corrupted.
        try:
            sidecar_sha = hashlib.sha256(js_path.read_bytes()).hexdigest()
        except OSError as exc:
            raise RuntimeError("外置字幕 sidecar 无法校验：%s" % exc) from exc
        rel_js = os.path.relpath(js_path, output.parent).replace("\\", "/")
        if not rel_js.startswith("."):
            rel_js = "./" + rel_js
        html = html.replace("</head>",
                            '<script src="%s"></script>\n</head>' % rel_js, 1)
        html = with_sidecar_meta(html, js_path.name, sidecar_sha)
    # Legacy `subtitles.js` and previous `subtitles-*.js` are NEVER removed
    # here: deleting them would break an older entry page that still points
    # at them. Reclamation is an explicit, separate operator action.

    # The snapshot tag travels WITH the HTML in the single atomic publish.
    # Sidecars are already written above; a failed entry write leaves the old
    # entry (and the sidecar it references) completely untouched.
    html = with_snapshot(html, digest)
    workspace_rel = os.path.relpath(workspace.resolve(), output.parent.resolve()).replace("\\", "/")
    workspace_info = {"name": workspace.resolve().name or "工作台根目录",
                      "relativeUrl": quote(workspace_rel, safe="/") + "/"}
    boot = (MULTI_BOOT
            .replace("__WORKSPACE__", js_json(workspace_info))
            .replace("__EXTERNAL__", "true" if external else "false")
            .replace("__DEFS__", js_json(defs)))
    publish_demo_assets(html, output)
    atomic_text(output, inject(html, boot))
    return len(defs), total_cues, ("external" if external else "inline")


def main() -> int:
    ap = argparse.ArgumentParser(description="生成自动加载播放页（单素材或工作目录聚合）")
    ap.add_argument("--video", help="单素材模式：本地音视频文件")
    ap.add_argument("--subtitle", help="单素材模式：SRT / VTT / cues JSON")
    ap.add_argument("--reading", help="单素材模式：配套的阅读版 HTML（相对路径写入播放页）")
    ap.add_argument("--workspace", help="聚合模式：读该目录的 manifest.json，生成含全部素材的播放页")
    ap.add_argument("--output", required=True, help="输出 HTML 路径")
    ap.add_argument("--template", default=str(DEFAULT_TEMPLATE), help="播放页模板")
    ap.add_argument("--label", default="", help="单素材模式下的下拉显示名")
    ap.add_argument("--external-threshold", type=int, default=EXTERNAL_THRESHOLD,
                    help="字幕总字节数超过此值改为外置 subtitles.js")
    ap.add_argument("--external-count", type=int, default=EXTERNAL_COUNT,
                    help="素材数超过此值改为外置 subtitles.js")
    args = ap.parse_args()

    out, tpl = Path(args.output), Path(args.template)
    if not tpl.is_file():
        print("ERROR: 模板不存在：%s" % tpl, file=sys.stderr)
        return 2

    if args.workspace:
        if args.video or args.subtitle or args.reading:
            print("ERROR: --workspace 与 --video/--subtitle/--reading 互斥", file=sys.stderr)
            return 2
        ws = Path(args.workspace).expanduser()
        if not ws.is_dir():
            print("ERROR: 工作目录不存在：%s" % ws, file=sys.stderr)
            return 2
        try:
            n, cues, mode = build_workspace(ws, out, tpl, args.external_threshold,
                                            args.external_count)
        except (manifest.ManifestFormatError, ValueError, OSError) as exc:
            # Never publish an empty/broken page over the last good one.
            print("ERROR: " + str(exc), file=sys.stderr)
            return 2
        print("OK output=%s materials=%d cues=%d subtitles=%s" % (out, n, cues, mode))
        print("提示：聚合页含各素材相对视频路径与字幕数据，不含绝对路径；请保持目录关系。")
        return 0

    if not args.video or not args.subtitle:
        print("ERROR: 需要 --workspace，或同时提供 --video 与 --subtitle", file=sys.stderr)
        return 2
    video, sub = Path(args.video), Path(args.subtitle)
    for p, name in ((video, "视频"), (sub, "字幕")):
        if not p.is_file():
            print("ERROR: %s文件不存在：%s" % (name, p), file=sys.stderr)
            return 2
    if video.suffix.lower() not in VIDEO_EXT | AUDIO_EXT or sub.suffix.lower() not in SUB_EXT:
        print("ERROR: 不支持的文件格式", file=sys.stderr)
        return 2
    try:
        cues, rel = build_single(video, sub, out, tpl, args.label or video.name,
                                 Path(args.reading) if args.reading else None)
    except (OSError, ValueError) as exc:
        print("ERROR: " + str(exc), file=sys.stderr)
        return 2
    print("OK output=%s subtitle_cues=%d video_rel=%s reading=%s" %
          (out, cues, rel, (args.reading or "none")))
    print("提示：HTML 内含视频相对路径与字幕全文，不含绝对路径；请与视频保持目录关系。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
