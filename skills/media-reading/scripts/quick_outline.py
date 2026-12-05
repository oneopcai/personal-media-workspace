#!/usr/bin/env python3
"""Rule-based fallback outline for a raw transcript.

This produces a *structural* outline only (headings from first sentences,
paragraph grouping, keyword frequency). It does NOT do semantic summarisation.
The primary path of this skill is an agent-authored outline.json; use this
script when no agent is available, or as a starting point to edit by hand.

Usage:
  python quick_outline.py --transcript <prefix>.txt|.md --output outline.json
                          [--sections 6] [--title "..."]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

STOP_BIGRAMS = {
    "我们", "你们", "他们", "这个", "那个", "这些", "那些", "可以", "就是", "还是",
    "一个", "一种", "一下", "自己", "什么", "怎么", "因为", "所以", "但是", "然后",
    "已经", "还有", "这样", "那样", "时候", "里面", "出来", "起来", "不是", "没有",
    "如果", "现在", "大家", "其实", "而且", "或者", "一些", "很多", "比较", "可能",
    "直接", "开始", "之后", "之前", "这里", "那里", "东西", "地方", "看到", "知道",
    "觉得", "应该", "需要", "使用", "进行", "通过", "把它", "把它", "再把", "这就",
}


def sentences(text: str) -> list[str]:
    flat = re.sub(r"\s+", "", text)
    parts = re.findall(r"[^。！？!?；;]*[。！？!?；;]|[^。！？!?；;]+$", flat)
    return [p for p in parts if p.strip()]


def group(items: list[str], limit: int) -> list[list[str]]:
    out, buf, size = [], [], 0
    for it in items:
        if buf and size + len(it) > limit:
            out.append(buf)
            buf, size = [], 0
        buf.append(it)
        size += len(it)
    if buf:
        out.append(buf)
    return out


def keywords(text: str, top: int = 10) -> list[dict]:
    counts: dict[str, int] = {}
    for m in re.finditer(r"[\u4e00-\u9fff]+", text):
        s = m.group()
        for i in range(len(s) - 1):
            bg = s[i:i + 2]
            if bg in STOP_BIGRAMS:
                continue
            counts[bg] = counts.get(bg, 0) + 1
    for m in re.finditer(r"[A-Za-z][A-Za-z0-9_-]{1,}", text):
        w = m.group().lower()
        if len(w) >= 2:
            counts[w] = counts.get(w, 0) + 2
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:top]
    if not ranked:
        return []
    peak = ranked[0][1] or 1
    return [{"label": w, "weight": round(c / peak, 2)} for w, c in ranked]


def heading_for(sents: list[str], index: int) -> str:
    if not sents:
        return "第 %d 部分" % (index + 1)
    first = re.sub(r"^[，,、：:；;]", "", sents[0]).strip("。！？!?；;，, ")
    core = first[:22]
    return "第 %d 部分 · %s" % (index + 1, core + ("…" if len(first) > 22 else ""))


def build_outline(raw_text: str, chunks: list | None = None, sections: int = 0,
                  title: str = "") -> dict:
    sents = sentences(raw_text)
    if not raw_text.strip():
        return {
            "title": title or "音视频转写稿 · 整理阅读",
            "summary": ["没有可整理的转写原文。可在工作台中播放原素材。"],
            "highlights": [],
            "keywords": [],
            "sections": [],
        }
    if not sents:
        sents = [raw_text.strip()]
    total = sum(len(s) for s in sents)
    if sections <= 0:
        sections = max(3, min(9, round(total / 700) or 3))
    sections = max(1, min(sections, len(sents)))

    # Split by cumulative character count so sections are balanced.
    target = total / sections
    buckets, buf, size = [], [], 0
    for s in sents:
        if buf and len(buckets) < sections - 1 and size >= target:
            buckets.append(buf)
            buf, size = [], 0
        buf.append(s)
        size += len(s)
    if buf:
        buckets.append(buf)

    out_sections = []
    for i, bucket in enumerate(buckets):
        paras = ["".join(g) for g in group(bucket, 130)]
        longest = sorted(bucket, key=len, reverse=True)[:2]
        bullets = []
        for s in longest:
            t = s.strip("。！？!?；; ")
            bullets.append(t[:56] + ("…" if len(t) > 56 else ""))
        item = {
            "id": "sec-%d" % (i + 1),
            "heading": heading_for(bucket, i + 1),
            "paragraphs": paras,
            "bullets": bullets,
        }
        if chunks:
            # Attach a coarse time range when chunk timestamps are available.
            try:
                starts = [float(c.get("start", 0)) for c in chunks]
                ends = [float(c.get("end", 0)) for c in chunks]
                if starts and ends:
                    dur = max(ends)
                    a = dur * i / len(buckets)
                    b = dur * (i + 1) / len(buckets)
                    item["time"] = "%02d:%02d–%02d:%02d" % (
                        int(a // 60), int(a % 60), int(b // 60), int(b % 60))
            except (TypeError, ValueError):
                pass
        out_sections.append(item)

    head = "".join(sents[:2])[:180]
    tail = "".join(sents[-2:])[:180]
    return {
        "title": title or "音视频转写稿 · 整理阅读",
        "subtitle": "本地转写 · 结构化整理 · 原文对照（规则版大纲）",
        "summary": [
            "本稿共 {:,} 字符，按内容篇幅均衡划分为 {} 个章节，便于分段阅读。".format(total, len(out_sections)),
            head,
        ],
        "highlights": [
            "章节标题取自各段首句，可在 outline.json 中替换为语义化小标题。",
            "要点为各章节中信息量较高的句子，建议由人工或 AI 复核。",
        ],
        "keywords": keywords(raw_text),
        "sections": out_sections,
        "conclusion": tail,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="从逐字稿生成规则版结构化大纲 JSON")
    ap.add_argument("--transcript", required=True)
    ap.add_argument("--chunks", help="可选：上游 chunks.json，用于给章节标注时间段")
    ap.add_argument("--output", required=True)
    ap.add_argument("--sections", type=int, default=0)
    ap.add_argument("--title", default="")
    args = ap.parse_args()

    p = Path(args.transcript)
    if not p.is_file():
        print("ERROR: transcript not found: %s" % p, file=sys.stderr)
        return 2
    sys.path.insert(0, str(HERE))
    from render import load_transcript  # noqa: E402
    raw, _meta = load_transcript(p)
    chunks = []
    if args.chunks and Path(args.chunks).is_file():
        try:
            chunks = json.loads(Path(args.chunks).read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            chunks = []
    data = build_outline(raw, chunks, args.sections, args.title)
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print("OK outline=%s sections=%d" % (out, len(data["sections"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
