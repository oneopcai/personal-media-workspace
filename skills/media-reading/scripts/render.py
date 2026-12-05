#!/usr/bin/env python3
"""Render a structured outline + a raw transcript into ONE offline HTML file.

No third-party packages, no CDN, no network calls. Everything (styles, charts,
scripts, both reading modes) is inlined into the output file.

Usage:
  python render.py --transcript <prefix>.txt|.md --outline outline.json \
                   [--chunks <prefix>.chunks.json] [--meta <prefix>.meta.json] \
                   --output reading.html

If --outline is omitted, a rule-based outline is generated (see quick_outline.py).
Privacy: local file paths / source file names are NEVER copied into the HTML.
"""

from __future__ import annotations

import argparse
import html
import json
import math
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

# Only these markdown metadata keys may be surfaced; values containing paths
# or file names are dropped. This is a deliberate privacy filter.
SAFE_META_KEYS = {
    "视频时长", "时长", "识别语言", "转录字数", "分块设置",
    "推理耗时", "墙钟总耗时", "识别方式",
}
PATH_LIKE = re.compile(r"[A-Za-z]:[\\/]|\\\\[^\s]+|/Users/|/home/|\.(mp4|mkv|mov|avi|wav|mp3)\b", re.I)


def esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def as_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(x) for x in value if str(x).strip()]
    return [str(value)]


def parse_md_meta(text: str) -> dict:
    meta = {}
    for line in text.splitlines():
        m = re.match(r"^\|\s*([^|]+?)\s*\|\s*([^|]*?)\s*\|\s*$", line)
        if not m:
            continue
        key, val = m.group(1).strip(), m.group(2).strip()
        if key in SAFE_META_KEYS and val and not PATH_LIKE.search(val):
            meta[key] = re.sub(r"[`*]", "", val)
    return meta


def extract_md_body(text: str) -> str:
    """Prefer the '逐字转录' section; otherwise strip front matter/headings."""
    m = re.search(r"^##\s*逐字转录[^\n]*\n(.*?)(?=^##\s|\Z)", text, re.M | re.S)
    if m and m.group(1).strip():
        # Drop the trailing separator / generation note appended by some
        # transcript exports; it is not part of the verbatim speech.
        return re.split(r"^---\s*$", m.group(1).strip(), flags=re.M)[0].strip()
    kept = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("|") or s.startswith(">"):
            continue
        if s.startswith("---"):
            continue
        kept.append(s)
    return "\n".join(kept).strip()


def load_transcript(path: Path) -> tuple[str, dict]:
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix.lower() in {".md", ".markdown"}:
        return extract_md_body(text), parse_md_meta(text)
    return text.strip(), {}


def raw_paragraphs(text: str, max_chars: int = 120, max_sentences: int = 4) -> list[str]:
    """Insert line breaks only. NOT a single character is changed."""
    flat = re.sub(r"\s+", "", text)
    if not flat:
        return []
    sentences = re.findall(r"[^。！？!?；;]*[。！？!?；;]|[^。！？!?；;]+$", flat)
    sentences = [s for s in sentences if s]
    out, buf = [], ""
    for s in sentences:
        if buf and (len(buf) + len(s) > max_chars or buf.count("。") + buf.count("！") + buf.count("？") >= max_sentences):
            out.append(buf)
            buf = ""
        buf += s
    if buf:
        out.append(buf)
    return out


def section_char_count(section: dict) -> int:
    n = sum(len(p) for p in as_list(section.get("paragraphs")))
    n += sum(len(b) for b in as_list(section.get("bullets")))
    n += len(str(section.get("quote") or ""))
    return n


def normalize_outline(data: dict, raw_text: str, meta: dict, chunks: list) -> dict:
    d = dict(data or {})
    d["title"] = str(d.get("title") or "音视频转写稿 · 整理阅读")
    d["subtitle"] = str(d.get("subtitle") or "本地转写 · 结构化整理 · 原文对照")
    d["summary"] = as_list(d.get("summary"))
    d["highlights"] = as_list(d.get("highlights"))
    d["keywords"] = [k if isinstance(k, dict) else {"label": str(k), "weight": 1}
                     for k in (d.get("keywords") or [])]
    d["conclusion"] = str(d.get("conclusion") or "")
    sections = []
    for i, s in enumerate(d.get("sections") or []):
        s = dict(s)
        s["id"] = str(s.get("id") or ("sec-%d" % (i + 1)))
        s["heading"] = str(s.get("heading") or ("第 %d 部分" % (i + 1)))
        s["time"] = str(s.get("time") or "")
        s["paragraphs"] = as_list(s.get("paragraphs"))
        s["bullets"] = as_list(s.get("bullets"))
        s["quote"] = str(s.get("quote") or "")
        s["table"] = s.get("table") if isinstance(s.get("table"), dict) else None
        s["chart"] = s.get("chart") if isinstance(s.get("chart"), dict) else None
        sections.append(s)
    d["sections"] = sections

    total_chars = len(re.sub(r"\s+", "", raw_text))
    total_words = sum(section_char_count(s) for s in sections)
    stats = [
        {"label": "原文字符", "value": "{:,}".format(total_chars)},
        {"label": "整理章节", "value": str(len(sections))},
        {"label": "整理版字符", "value": "{:,}".format(total_words)},
        {"label": "要点条目", "value": str(sum(len(s["bullets"]) for s in sections))},
    ]
    if meta:
        for k in ("视频时长", "时长"):
            if k in meta:
                stats.append({"label": "音视频时长", "value": meta[k]})
                break
    d["stats"] = stats
    d["meta"] = meta
    d["chunks"] = chunks or []
    return d


def validate_outline(data: dict) -> None:
    """Check submitted outlines before replacing any published file."""
    def expect(value, matches, field, description):
        if not matches(value):
            raise ValueError(f"{field} 应为{description}。")

    def check_fields(item, field, scalar=(), lists=()):
        expect(item, lambda value: isinstance(value, dict), field, "对象")
        for key in scalar:
            if key in item:
                expect(item[key], lambda value: isinstance(value, str), f"{field}.{key}", "文本")
        for key in lists:
            if key in item:
                expect(item[key], lambda value: isinstance(value, list)
                       and all(isinstance(cell, str) for cell in value), f"{field}.{key}", "文本数组")

    def objects(item, key, field):
        values = item.get(key, [])
        expect(values, lambda value: isinstance(value, list), f"{field}.{key}", "数组")
        return enumerate(values, 1)

    def number(value):
        try:
            return type(value) in (int, float) and math.isfinite(value)
        except OverflowError:
            return False

    check_fields(data, "大纲", ("title", "subtitle", "conclusion"), ("summary", "highlights"))
    for i, keyword in objects(data, "keywords", "大纲"):
        if isinstance(keyword, str):
            continue
        field = f"keywords[{i}]"
        check_fields(keyword, field, ("label",))
        if "weight" in keyword:
            expect(keyword["weight"], lambda value: number(value) and 0 <= value <= 1,
                   f"{field}.weight", "0 到 1 之间的数字")
    ids = set()
    for i, section in objects(data, "sections", "大纲"):
        field = f"sections[{i}]"
        check_fields(section, field, ("id", "heading", "time", "quote"), ("paragraphs", "bullets"))
        anchor = section.get("id") or f"sec-{i}"
        if anchor in ids:
            raise ValueError(f"{field}.id 重复。")
        ids.add(anchor)
        if "table" in section:
            table = section["table"]
            check_fields(table, f"{field}.table", lists=("headers",))
            for j, row in objects(table, "rows", f"{field}.table"):
                expect(row, lambda value: isinstance(value, list) and all(isinstance(cell, str) for cell in value),
                       f"{field}.table.rows[{j}]", "文本数组")
        if "chart" in section:
            chart = section["chart"]
            check_fields(chart, f"{field}.chart", ("title", "unit"))
            for j, bar in objects(chart, "items", f"{field}.chart"):
                name = f"{field}.chart.items[{j}]"
                check_fields(bar, name, ("label",))
                expect(bar.get("value"), number, f"{name}.value", "有限数字")


class OutlineTimeError(ValueError):
    """A chapter timestamp contradicts the source timeline."""


def outline_summary(data: dict, duration: float | None = None, transcript: str | None = None) -> dict:
    """Summarize an already validated outline without rendering or writing files."""
    try:
        duration = float(duration) if duration is not None else None
    except (TypeError, ValueError, OverflowError):
        duration = None
    if duration is not None and (not math.isfinite(duration) or duration <= 0):
        duration = None
    def clock_seconds(value):
        total = 0
        for part in value.split(":"):
            total = total * 60 + int(part)
        return total

    sections = data.get("sections", [])
    clock = r"(\d{1,8}(?::[0-5]\d){1,2})"
    times, warnings = [], []
    for index, section in enumerate(sections, 1):
        value = section.get("time", "").strip()
        if not value:
            continue
        match = re.fullmatch(clock + r"(?:\s*[–—~～至-]\s*" + clock + r")?", value)
        if match is None:
            warnings.append(f"sections[{index}].time 格式无法核对，建议使用 00:12–03:40。")
            continue
        start, end = (clock_seconds(part) for part in (match[1], match[2] or match[1]))
        if end < start:
            raise OutlineTimeError(f"sections[{index}].time 结束时间早于开始时间。")
        if duration is not None and end > math.ceil(duration):
            raise OutlineTimeError(f"sections[{index}].time 超出素材时长（{duration:.1f} 秒）。")
        times.append((start, end))
    outline_chars = sum(section_char_count(section) for section in sections)
    transcript_chars = len(re.sub(r"\s+", "", transcript)) if transcript is not None else None
    ratio = round(outline_chars / transcript_chars, 3) if transcript_chars else None
    if sections and ratio is not None and ratio < .4:
        warnings.append("章节篇幅少于原文的 40%，请结合素材长度核对要点；篇幅比仅供参考。")
    return {"sections": len(sections), "timed_sections": len(times),
            "time_range_seconds": [min(start for start, _ in times), max(end for _, end in times)] if times else None,
            "media_duration_seconds": duration, "outline_chars": outline_chars,
            "transcript_chars": transcript_chars, "outline_to_transcript_ratio": ratio, "warnings": warnings}


def render_bars(items: list[dict], label: str = "字数") -> str:
    if not items:
        return ""
    peak = max((float(i.get("value") or 0) for i in items), default=1) or 1
    rows = []
    for it in items:
        val = float(it.get("value") or 0)
        pct = max(2.0, val / peak * 100)
        rows.append(
            '<div class="barRow"><span class="barLabel" title="{l}">{l}</span>'
            '<div class="barTrack"><div class="barFill" style="width:{p:.1f}%"></div></div>'
            '<span class="barValue">{v:,} {unit}</span></div>'.format(
                l=esc(it.get("label")), p=pct, v=int(val), unit=esc(label)
            )
        )
    return '<div class="bars">' + "".join(rows) + "</div>"


def render_timeline(chunks: list) -> str:
    if not chunks:
        return ""
    valid = []
    for c in chunks:
        try:
            valid.append((float(c.get("start", 0)), float(c.get("end", 0)),
                          len(str(c.get("text") or ""))))
        except (TypeError, ValueError):
            continue
    if not valid:
        return ""
    peak = max(n for _, _, n in valid) or 1
    bars = []
    for start, _end, n in valid:
        h = max(3.0, n / peak * 100)
        bars.append('<div class="tlBar" style="height:{:.1f}%" title="{:02d}:{:02d} · {} 字"></div>'.format(
            h, int(start // 60), int(start % 60), n))
    last = max(e for _s, e, _n in valid)
    return (
        '<div class="timelineWrap"><div class="timelineScroll" role="region" tabindex="0" aria-label="内容密度时间轴">'
        '<div class="timelineTrack"><div class="timeline">' + "".join(bars) + "</div>"
        '<div class="tlAxis"><span>00:00</span><span>{:02d}:{:02d}</span><span>{:02d}:{:02d}</span></div>'
        '</div></div>'
        '<p class="chartNote">按上游 <code>chunks.json</code> 的每个分块统计字符数，反映内容密度随时间的变化。</p></div>'
    ).format(int(last / 2 // 60), int(last / 2 % 60), int(last // 60), int(last % 60))


def render_table(table: dict) -> str:
    headers = as_list(table.get("headers"))
    rows = table.get("rows") or []
    if not headers and not rows:
        return ""
    head = "".join("<th>{}</th>".format(esc(h)) for h in headers)
    body = ""
    for row in rows:
        cells = as_list(row) if not isinstance(row, (list, tuple)) else [str(x) for x in row]
        body += "<tr>" + "".join("<td>{}</td>".format(esc(c)) for c in cells) + "</tr>"
    return '<div class="tableWrap"><table><thead><tr>{}</tr></thead><tbody>{}</tbody></table></div>'.format(head, body)


def render_section(s: dict, index: int) -> str:
    parts = ['<section class="chapter" id="{}">'.format(esc(s["id"]))]
    parts.append('<div class="chapterHead"><span class="chapterNo">{:02d}</span><h2>{}</h2>'.format(index + 1, esc(s["heading"])))
    if s["time"]:
        parts.append('<span class="timeChip">{}</span>'.format(esc(s["time"])))
    parts.append("</div>")
    for p in s["paragraphs"]:
        parts.append("<p>{}</p>".format(esc(p)))
    if s["bullets"]:
        parts.append('<ul class="points">' + "".join("<li>{}</li>".format(esc(b)) for b in s["bullets"]) + "</ul>")
    if s["quote"]:
        parts.append('<blockquote>{}</blockquote>'.format(esc(s["quote"])))
    if s["table"]:
        parts.append(render_table(s["table"]))
    if s["chart"]:
        ch = s["chart"]
        items = [it if isinstance(it, dict) else {"label": str(it), "value": 1}
                 for it in (ch.get("items") or [])]
        parts.append('<figure class="chartCard"><figcaption>{}</figcaption>{}</figure>'.format(
            esc(ch.get("title") or "数据对比"), render_bars(items, ch.get("unit") or "")))
    parts.append("</section>")
    return "".join(parts)





def build_html(d: dict, raw_text: str, *, raw_blocks: list[str] | None = None,
               raw_notice: str = "") -> str:
    title = esc(d["title"])
    sections = d["sections"]

    stat_html = "".join(
        '<div class="stat"><b>{}</b><span>{}</span></div>'.format(esc(s["value"]), esc(s["label"]))
        for s in d["stats"]
    )

    toc = "".join(
        '<a href="#{}" title="{}">{:02d} · {}</a>'.format(
            esc(s["id"]), esc(s["heading"]), i + 1, esc(s["heading"]))
        for i, s in enumerate(sections)
    )
    # 摘要与要点 / 结构概览 置于章节目录上方；总结保持在底部。
    toc_head = '<div class="tocHead"><a href="#summary">摘要与要点</a><a href="#overview">结构概览</a></div>'
    toc_tail = ""
    if d["conclusion"]:
        toc_tail = '<div class="tocTail"><a href="#conclusion">总结</a></div>'

    summary_card = ""
    if d["summary"] or d["highlights"]:
        summary_card = '<section class="card summary" id="summary"><p class="eyebrow">EXECUTIVE SUMMARY</p><h2>摘要</h2>'
        summary_card += "".join("<p>{}</p>".format(esc(p)) for p in d["summary"])
        if d["highlights"]:
            summary_card += '<div class="highlights">' + "".join(
                '<div class="highlight">{}</div>'.format(esc(h)) for h in d["highlights"]) + "</div>"
        summary_card += "</section>"

    bar_items = [{"label": s["heading"], "value": section_char_count(s)} for s in sections]
    overview = '<section class="card" id="overview"><p class="eyebrow">STRUCTURE</p><h2>结构概览</h2>'
    if bar_items:
        overview += '<h3>各章节篇幅</h3>' + render_bars(bar_items, "字")
    overview += render_timeline(d["chunks"])
    if d["keywords"]:
        weights = [float(k.get("weight") or 1) for k in d["keywords"]] or [1]
        top = max(weights) or 1
        overview += '<h3 style="margin-top:18px">关键词</h3><div class="keywords">' + "".join(
            '<span class="kw{}">{}</span>'.format(
                " hot" if float(k.get("weight") or 1) >= top * 0.7 else "", esc(k.get("label")))
            for k in d["keywords"]) + "</div>"
    if d["meta"]:
        overview += '<h3 style="margin-top:18px">来源信息</h3><div class="tableWrap"><table><thead><tr><th>项</th><th>值</th></tr></thead><tbody>'
        overview += "".join("<tr><td>{}</td><td>{}</td></tr>".format(esc(k), esc(v))
                            for k, v in d["meta"].items()) + "</tbody></table></div>"
    overview += "</section>"

    chapters = "".join(render_section(s, i) for i, s in enumerate(sections))
    conclusion = ""
    if d["conclusion"]:
        conclusion = '<section class="card conclusion" id="conclusion"><p class="eyebrow">TAKEAWAY</p><h2>总结</h2><p>{}</p></section>'.format(
            esc(d["conclusion"]))

    paras = raw_paragraphs(raw_text) if raw_blocks is None else raw_blocks
    raw_body = "".join(
        '<p><span class="pno">{:02d}</span>{}</p>'.format(i + 1, esc(p).replace("\n", "<br>"))
        for i, p in enumerate(paras)
    )
    notice = raw_notice or ("以下为语音识别的原始输出。专有名词、数字、英文缩写可能有同音误识，建议对照音视频校对；整理阅读版仅做结构化归纳，不改动此处字词。"
                            if paras else "没有可显示的转写原文。可在工作台中播放原素材。")
    raw_view = (
        '<section class="rawTools"><span class="rawCount">逐字稿 · {} 段 · {:,} 字符（仅断行，未改动任何字词）</span>'
        '<button class="iconBtn" id="copyRaw" title="复制逐字稿" style="width:auto;padding:0 14px;font-size:12px">复制原文</button></section>'
        '<div class="notice">{}</div>'
        '<div class="rawText" id="rawBody">{}</div>'
    ).format(len(paras), len(re.sub(r"\s+", "", raw_text)), esc(notice), raw_body)

    template_path = Path(__file__).resolve().parent.parent / "assets" / "reading-template.html"
    template = template_path.read_text(encoding="utf-8")
    slots = {
        "TITLE": title,
        "SUBTITLE": esc(d["subtitle"]),
        "STATS": stat_html,
        "TOC_HEAD": toc_head,
        "TOC": toc,
        "TOC_TAIL": toc_tail,
        "SUMMARY": summary_card,
        "OVERVIEW": overview,
        "CHAPTERS": chapters,
        "CONCLUSION": conclusion,
        "RAW": raw_view,
    }
    for key, value in slots.items():
        template = template.replace("<!--@SLOT:%s-->" % key, value)
    return template



def main() -> int:
    ap = argparse.ArgumentParser(description="把转写稿与结构化大纲渲染成离线双模式 HTML")
    ap.add_argument("--transcript", required=True, help="逐字稿 .txt 或上游输出的 .md")
    ap.add_argument("--outline", help="结构化大纲 JSON；省略则自动生成规则版大纲")
    ap.add_argument("--chunks", help="可选：上游 chunks.json，用于生成时间轴密度图")
    ap.add_argument("--meta", help="可选：上游 meta.json，仅取聚合指标")
    ap.add_argument("--output", required=True, help="输出 HTML 路径")
    ap.add_argument("--title", help="覆盖大纲中的标题")
    args = ap.parse_args()

    tpath = Path(args.transcript)
    if not tpath.is_file():
        print("ERROR: transcript not found: %s" % tpath, file=sys.stderr)
        return 2
    raw_text, md_meta = load_transcript(tpath)

    chunks = []
    if args.chunks and Path(args.chunks).is_file():
        try:
            chunks = json.loads(Path(args.chunks).read_text(encoding="utf-8"))
            if isinstance(chunks, dict):
                chunks = chunks.get("chunks") or []
        except (json.JSONDecodeError, OSError):
            chunks = []

    extra_meta = {}
    if args.meta and Path(args.meta).is_file():
        try:
            m = json.loads(Path(args.meta).read_text(encoding="utf-8"))
            for k, v in (m.items() if isinstance(m, dict) else []):
                if isinstance(v, (int, float, str)) and not PATH_LIKE.search(str(v)):
                    extra_meta[str(k)] = str(v)
        except (json.JSONDecodeError, OSError):
            pass

    if args.outline:
        opath = Path(args.outline)
        if not opath.is_file():
            print("ERROR: outline not found: %s" % opath, file=sys.stderr)
            return 2
        try:
            outline = json.loads(opath.read_text(encoding="utf-8"))
        except json.JSONDecodeError as err:
            print("ERROR: invalid outline JSON: %s" % err, file=sys.stderr)
            return 2
    else:
        sys.path.insert(0, str(HERE))
        from quick_outline import build_outline  # noqa: E402
        outline = build_outline(raw_text, chunks)

    if args.title:
        outline["title"] = args.title
    merged_meta = dict(extra_meta)
    merged_meta.update(md_meta)
    d = normalize_outline(outline, raw_text, merged_meta, chunks)

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(build_html(d, raw_text), encoding="utf-8")
    print("OK output=%s chars=%d sections=%d raw_paragraphs=%d" % (
        out, len(re.sub(r"\s+", "", raw_text)), len(d["sections"]), len(raw_paragraphs(raw_text))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
