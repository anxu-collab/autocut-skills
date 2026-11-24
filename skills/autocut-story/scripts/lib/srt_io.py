"""SRT parsing and formatting with millisecond precision."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import List

_SRT_TIME = re.compile(
    r"(\d{1,3}):(\d{1,2}):(\d{1,2})[,.](\d{1,3})\s*-->\s*(\d{1,3}):(\d{1,2}):(\d{1,2})[,.](\d{1,3})"
)


@dataclass(frozen=True)
class SrtCue:
    """Single SRT cue with millisecond timestamps."""

    index: int
    start_ms: int
    end_ms: int
    text: str

    @property
    def duration_ms(self) -> int:
        return self.end_ms - self.start_ms


def ms_to_srt(ms: int) -> str:
    """Convert milliseconds to HH:MM:SS,mmm."""
    ms = max(0, int(ms))
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, milli = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{milli:03d}"


def parse_srt_text(text: str) -> List[SrtCue]:
    """Parse SRT content into millisecond-precision SrtCue list."""
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    cues: List[SrtCue] = []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = [ln for ln in block.split("\n") if ln.strip()]
        if not lines:
            continue
        time_idx = None
        for i, ln in enumerate(lines):
            if _SRT_TIME.search(ln):
                time_idx = i
                break
        if time_idx is None:
            continue
        match = _SRT_TIME.search(lines[time_idx])
        if match is None:
            continue
        g = [int(x) for x in match.groups()]
        milli_start = g[3] * (10 ** (3 - len(match.group(4))))
        milli_end = g[7] * (10 ** (3 - len(match.group(8))))
        start_ms = ((g[0] * 3600 + g[1] * 60 + g[2]) * 1000) + milli_start
        end_ms = ((g[4] * 3600 + g[5] * 60 + g[6]) * 1000) + milli_end
        body = "\n".join(lines[time_idx + 1:]).strip()
        if end_ms <= start_ms or not body:
            continue
        cues.append(SrtCue(index=len(cues) + 1, start_ms=start_ms, end_ms=end_ms, text=body))
    return cues


def parse_srt_file(path: Path) -> List[SrtCue]:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"Subtitle file not found: {path}")
    return parse_srt_text(path.read_text(encoding="utf-8-sig", errors="replace"))


def write_srt_cues(path: Path, cues) -> Path:
    """Write dict-like or SrtCue sequence to an SRT file atomically."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    for i, c in enumerate(cues, 1):
        if isinstance(c, dict):
            idx = int(c.get("idx", c.get("index", i)))
            start_ms = int(c["start_ms"])
            end_ms = int(c["end_ms"])
            text = str(c["text"])
        else:
            idx, start_ms, end_ms, text = c.index, c.start_ms, c.end_ms, c.text
        rows.append(f"{idx}\n{ms_to_srt(start_ms)} --> {ms_to_srt(end_ms)}\n{text}")
    body = ("\n\n".join(rows) + "\n") if rows else ""
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(body, encoding="utf8")
    tmp.replace(path)
    return path
