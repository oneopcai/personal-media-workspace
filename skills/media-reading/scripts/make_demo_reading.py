#!/usr/bin/env python3
"""Regenerate the demo transcript and embedded reading page from 默认演示.srt."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from render import build_html, normalize_outline

HERE = Path(__file__).resolve().parent
ASSETS = HERE.parent / "assets"
ALIGN = HERE.parents[1] / "media-align"
TEMPLATE = ALIGN / "assets" / "player.html"
DEMO = TEMPLATE.parent / "demo"
OUTLINE = ASSETS / "demo-outline.json"
TRANSCRIPT = ASSETS / "demo-transcript.txt"
CHUNKS = ASSETS / "demo-chunks.json"
READING = ASSETS / "demo-reading.html"


def seconds(timestamp: str) -> float:
    clock, *fraction = re.split(r"[,\.]", timestamp.strip(), maxsplit=1)
    total = 0
    for part in clock.split(":"):
        total = total * 60 + int(part)
    return total + (int(fraction[0]) / 10 ** len(fraction[0]) if fraction else 0)


def demo_chunks(text: str) -> list[dict]:
    chunks = []
    for block in re.split(r"\n[ \t]*\n", text.strip()):
        rows = block.splitlines()
        start, end = rows[1].split("-->", 1)
        chunks.append({
            "start": seconds(start),
            "end": seconds(end),
            "text": "\n".join(rows[2:]).strip(),
        })
    return chunks


def inline_json(html: str, element_id: str, data) -> str:
    pattern = rf'(<script id="{element_id}" type="application/json">).*?(</script>)'
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", r"<\/")
    html, count = re.subn(pattern, lambda m: m[1] + payload + m[2], html, count=1, flags=re.S)
    if not count:
        raise ValueError(f"播放页模板缺少 {element_id}")
    return html


def transcript_blocks(chunks: list[dict], outline: dict) -> list[str]:
    chapter_starts = [seconds(section["time"].split("–", 1)[0]) for section in outline["sections"][1:]]
    blocks = [[] for _ in range(len(chapter_starts) + 1)]
    for cue in chunks:
        chapter = sum(start <= cue["start"] for start in chapter_starts)
        blocks[chapter].append(cue["text"])
    return ["\n".join(block) for block in blocks if block]


def main() -> int:
    sys.path.insert(0, str(ALIGN / "scripts"))
    from make_player import load_cue_validator, waveform

    try:
        subtitles = (DEMO / "默认演示.srt").read_text(encoding="utf-8-sig")
        status = load_cue_validator()(subtitles, ".srt")
        if not status["valid"] or status["silent"]:
            raise ValueError("演示字幕无效：" + (status["reason"] or "字幕为空"))
        chunks = demo_chunks(subtitles)
        if len(chunks) != status["cues"]:
            raise ValueError("演示字幕条数与解析结果不一致。")
        peaks = waveform(DEMO / "默认演示.mp3")
        html = TEMPLATE.read_text(encoding="utf-8")
        html = inline_json(html, "demo-cues-data", {"cues": chunks, "audioPeaks": peaks})

        raw_text = "\n".join(cue["text"] for cue in chunks)
        outline = json.loads(OUTLINE.read_text(encoding="utf-8"))
        reading = build_html(normalize_outline(outline, raw_text, {}, chunks), raw_text,
                             raw_blocks=transcript_blocks(chunks, outline),
                             raw_notice="原文取自默认演示字幕，按主题分段。字词和顺序保持与字幕一致。")
        html = inline_json(html, "demo-reading-data", reading)

        TRANSCRIPT.write_text(raw_text + "\n", encoding="utf-8")
        CHUNKS.write_text(json.dumps(chunks, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        READING.write_text(reading, encoding="utf-8")
        TEMPLATE.write_text(html, encoding="utf-8")
    except (OSError, ValueError, IndexError, KeyError) as exc:
        print(f"ERROR: 演示素材生成失败：{exc}", file=sys.stderr)
        return 2
    print(f"OK cues={len(chunks)} audio_waveform_bins={len(peaks)} reading={READING.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
