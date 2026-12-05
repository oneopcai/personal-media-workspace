"""Helpers: turn word/character-level timestamps into SRT/VTT cues.

A cue uses the first and last alignment unit. Corrected model timestamps
are reported separately by the transcriber.
"""
from __future__ import annotations

import math
import unicodedata


def fmt_time(seconds: float) -> str:
    ms = max(0, int(round(seconds * 1000)))
    hours, ms = divmod(ms, 3600000)
    minutes, ms = divmod(ms, 60000)
    secs, ms = divmod(ms, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def fmt_vtt(seconds: float) -> str:
    ms = max(0, int(round(seconds * 1000)))
    hours, ms = divmod(ms, 3600000)
    minutes, ms = divmod(ms, 60000)
    secs, ms = divmod(ms, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{ms:03d}"


def is_kept(ch: str) -> bool:
    """Mirror Qwen3ForceAlignProcessor.clean_token()."""
    if ch == "'":
        return True
    return unicodedata.category(ch).startswith(("L", "N"))


def is_cjk(ch: str) -> bool:
    code = ord(ch)
    return (
        0x4E00 <= code <= 0x9FFF or 0x3400 <= code <= 0x4DBF
        or 0x20000 <= code <= 0x2A6DF or 0x2A700 <= code <= 0x2B73F
        or 0x2B740 <= code <= 0x2B81F or 0x2B820 <= code <= 0x2CEAF
        or 0xF900 <= code <= 0xFAFF
    )


def count_units(text: str) -> int:
    """Number of alignment units the aligner will emit for this text."""
    units = 0
    for segment in text.split():
        cleaned = "".join(ch for ch in segment if is_kept(ch))
        if not cleaned:
            continue
        buf = ""
        for ch in cleaned:
            if is_cjk(ch):
                if buf:
                    units += 1
                    buf = ""
                units += 1
            else:
                buf += ch
        if buf:
            units += 1
    return units


def bound_alignment(items: list[dict], start: float, end: float) -> tuple[list[dict], str]:
    """Map chunk-local timestamps to the actual audio window in global seconds."""
    if not items:
        return [], ""
    if end <= start:
        raise ValueError("invalid alignment audio window")
    duration = end - start
    previous = -math.inf
    for item in items:
        left, right = item["start"], item["end"]
        if not math.isfinite(left) or not math.isfinite(right) or right < left:
            raise ValueError("non-finite or reversed alignment unit")
        if left < previous:
            raise ValueError("alignment unit starts are out of order")
        previous = left
    first = items[0]["start"]
    last = max(item["end"] for item in items)
    if last < 0 or first > duration or (first == duration and last > duration):
        raise ValueError("all alignment units are outside the audio window")

    mode = ""
    origin, anchor, scale = 0.0, 0.0, 1.0
    # The aligner can add short padding to the final unit. Clamp that
    # edge without moving the other units. Large drift needs a common scale
    # so clipping does not collapse the entire tail onto the chunk boundary.
    if first < -0.1 or last > duration + 0.1:
        origin = first
        anchor = max(0.0, first)
        scale = (duration - anchor) / (last - origin)
        mode = "rescaled"
    elif first < 0 or last > duration:
        mode = "clipped"

    def convert(value: float) -> float:
        bounded = min(duration, max(0.0, anchor + (value - origin) * scale))
        return min(end, max(start, round(start + bounded, 3)))

    result = [{**item, "start": convert(item["start"]), "end": convert(item["end"])}
              for item in items]
    if mode == "rescaled" and any(item["start"] == item["end"] for item in result):
        # Some invalid model outputs have long runs of identical timestamps.
        # Rescaling alone cannot make those cues visible. Use an explicitly
        # estimated, text-weighted timeline for this corrupt chunk only.
        weights = [max(1, len(item["text"])) for item in items]
        total = sum(weights)
        left, elapsed = result[0]["start"], 0
        estimate_start = left
        for item, weight in zip(result, weights):
            elapsed += weight
            right = min(end, round(estimate_start + (end - estimate_start) * elapsed / total, 3))
            item["start"], item["end"] = left, max(left, right)
            left = item["end"]
        mode = "redistributed"
    return result, mode


def build_cues(text: str, items: list, max_chars: int = 28):
    """Group aligned characters into subtitle lines at punctuation boundaries.

    Returns (cues, used_unit_count). `items` must already be in GLOBAL seconds.
    A `used != len(items)` result means transcript and alignment drifted.
    """
    cues = []
    cur_text = ""
    cur_start = None
    cur_end = None
    latin_buf = ""
    wi = 0

    def flush_latin():
        nonlocal latin_buf, wi, cur_start, cur_end
        if not latin_buf:
            return
        if wi < len(items):
            if cur_start is None:
                cur_start = items[wi]["start"]
            cur_end = items[wi]["end"]
            wi += 1
        latin_buf = ""

    def emit():
        nonlocal cur_text, cur_start, cur_end
        if cur_text.strip() and cur_start is not None:
            cues.append((cur_start, cur_end, cur_text.strip()))
        cur_text, cur_start, cur_end = "", None, None

    for ch in text:
        if ch.isspace():
            flush_latin()
            continue
        if not is_kept(ch):
            flush_latin()
            cur_text += ch
            if ch in "。！？!?；;" and cur_start is not None:
                emit()
            elif ch in "，,、" and cur_start is not None and len(cur_text) >= max_chars:
                emit()
            continue
        if is_cjk(ch):
            flush_latin()
            if wi < len(items):
                if cur_start is None:
                    cur_start = items[wi]["start"]
                cur_end = items[wi]["end"]
                wi += 1
            cur_text += ch
        else:
            latin_buf += ch
            cur_text += ch
    flush_latin()
    if cur_text.strip() and cur_start is not None:
        emit()
    return cues, wi


def render_srt(cues) -> str:
    lines = []
    for number, (start, end, cue) in enumerate(cues, 1):
        lines.extend([str(number), f"{fmt_time(start)} --> {fmt_time(end)}", cue, ""])
    return "\n".join(lines)


def render_vtt(cues) -> str:
    lines = ["WEBVTT", ""]
    for start, end, cue in cues:
        lines.extend([f"{fmt_vtt(start)} --> {fmt_vtt(end)}", cue, ""])
    return "\n".join(lines)


def render_timeline_md(cues, title="字级精确时间轴") -> str:
    rows = [f"# {title}", "", "| 时间 | 文本 |", "| --- | --- |"]
    for start, end, cue in cues:
        rows.append(f"| {fmt_time(start)[:-4]}–{fmt_time(end)[:-4]} | {cue.replace('|', '/')} |")
    return "\n".join(rows) + "\n"
