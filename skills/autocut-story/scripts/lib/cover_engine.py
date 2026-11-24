"""Agent-driven cover prompt builder, reference extractor, and local layout_v2 visual deviation validator.

IMPORTANT: Image generation is strictly provided by the host Agent's image generation tool/model.
This module performs zero remote API calls.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import subprocess
import uuid
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from PIL import Image, ImageOps

from lib.runtime import atomic_write_json

LOG = logging.getLogger("autocut_skill.cover")

DEFAULT_MEDIUM = "cel"
DEFAULT_GENRE = "neutral"

MEDIUMS = {
    "cel": {
        "label": "漫画赛璐璐",
        "direction": (
            "Cel-shaded 2D comic illustration: clean ink outlines around every figure, flat color fills, "
            "hard-edged two-tone cel shadows, subtle screentone texture, graphic shapes and simplified "
            "backgrounds. Strictly no photographic texture, no 3D render, no painterly blur."
        ),
        "lettering": "hand-inked bold Chinese comic lettering with a crisp outline",
    },
    "painterly": {
        "label": "厚涂国漫",
        "direction": (
            "Painterly Chinese animation key art: thick visible brush strokes, dramatic rim light, rich "
            "color blocking and confident shapes. Illustrated, never photographic or 3D."
        ),
        "lettering": "bold painted Chinese display lettering",
    },
    "watercolor": {
        "label": "水彩绘本",
        "direction": (
            "Watercolor picture-book illustration: soft pigment washes, visible paper grain, airy negative "
            "space and delicate line work. Illustrated, never photographic or 3D."
        ),
        "lettering": "soft hand-drawn Chinese brush lettering",
    },
    "guofeng": {
        "label": "国潮工笔",
        "direction": (
            "Chinese fine-line (gongbi) illustration: crisp even outlines, mineral pigment colors, gold "
            "accents and decorative patterns. Illustrated, never photographic or 3D."
        ),
        "lettering": "traditional Chinese calligraphy with gold edging",
    },
}

GENRES = {
    "neutral": {
        "label": "沿用参考图题材",
        "direction": (
            "Keep the story setting and era shown in the reference, but design a new palette, framing and "
            "staging instead of copying them."
        ),
    },
    "modern": {
        "label": "现代都市",
        "direction": "Contemporary urban setting: modern clothing, city interiors and props, teal and warm amber accents.",
    },
    "historical": {
        "label": "古风传奇",
        "direction": "Historical Chinese setting: silk robes, traditional architecture and ornaments, jade and gold palette.",
    },
    "suspense": {
        "label": "悬疑推理",
        "direction": "Suspense setting: night interiors, narrow light shafts, restrained cool blue with crimson accents.",
    },
    "romance": {
        "label": "甜宠治愈",
        "direction": "Romantic setting: soft warm light, airy framing and a pastel palette.",
    },
    "action": {
        "label": "热血冒险",
        "direction": "Action setting: dynamic diagonal framing, energetic light, warm red and gold accents.",
    },
}

CANVAS = (1080, 1920)
LAYOUT_VERSION = "model_title_v2"
METRIC_VERSION = "layout_v2"
MIN_DEVIATION = 0.5
ACCEPTED = "candidate_requires_review"
REJECTED = "rejected_low_deviation"
VIDEO_SUFFIX = (".mp4", ".mkv", ".mov", ".avi")

DEFAULT_PROMPT = (
    "Create a clear vertical short-drama cover for a mobile screen. Keep the reference characters recognizable, "
    "preserve their number and apparent identity, and keep the setting consistent with the reference. "
    "Establish a distinct layout with a prominent main face, clear silhouettes, a simple background and a new palette. "
    "Use the selected visual direction. Reserve clean space for the exact supplied title, away from faces. "
    "Keep heads and title within the frame; avoid duplicated people, malformed hands, logos and watermarks."
)

DIFFERENTIATION = (
    " Create a new poster layout, not an illustration tracing of the reference shot. Show the main person in a "
    "waist-up medium shot positioned in the left third, with a changed head angle and a new natural pose. "
    "Place the supporting cast at a different scale and different locations, keeping their identities and roles. "
    "Do not copy the reference's gesture, crop, silhouette, background geometry, lighting or dominant colors. "
    "Redesign the clothing and backdrop in a palette different from the reference while keeping the same era "
    "and recognizable faces. Use a strong asymmetrical composition with clear negative space for the title."
)

STRONGER = (
    " The previous attempt still looked like the same poster with the same styling. Design a genuinely new poster: "
    "dress and style every character differently (new hair, new clothes, new makeup), use a different vantage point and "
    "crop, arrange the characters in a different order with new poses, and replace the environment, light scheme and "
    "title lettering with new designs — no underline, flourish or decorative bar copied from the reference. "
    "Keep only the faces and identity."
)


def _pick(table: dict, value: Any, default: str, what: str) -> str:
    name = str(value or default).strip() or default
    if name not in table:
        raise ValueError(f"Unknown cover {what}: {name} (allowed: {', '.join(sorted(table))})")
    return name


def get_style(genre: str = DEFAULT_GENRE, medium: str = DEFAULT_MEDIUM) -> Dict[str, str]:
    genre_name = _pick(GENRES, genre, DEFAULT_GENRE, "genre")
    medium_name = _pick(MEDIUMS, medium, DEFAULT_MEDIUM, "medium")
    drawing, theme = MEDIUMS[medium_name], GENRES[genre_name]
    return {
        "medium": medium_name,
        "genre": genre_name,
        "label": f"{theme['label']} · {drawing['label']}",
        "direction": f"{drawing['direction']} Story setting: {theme['direction']}",
        "lettering": drawing["lettering"],
    }


def _clean_title(title: str) -> str:
    title = str(title).strip()
    if not title or len(title) > 80 or "\n" in title or "\r" in title:
        raise ValueError("Series title must be a single line of 1-80 characters")
    return title


def _title_lines(title: str) -> list[str]:
    title = _clean_title(title)
    parts = [part for part in re.split(r"(?<=[，,。！？!?；;：:、])", title) if part]
    if 1 < len(parts) <= 3 and all(len(part.strip("，,。！？!?；;：:、 ")) >= 2 for part in parts):
        return parts
    count = min(3, max(1, math.ceil(len(title) / 9)))
    return [title[len(title) * i // count:len(title) * (i + 1) // count] for i in range(count)]


def _title_clause(title: str, position: str, preset: Dict[str, str]) -> Tuple[str, list[str]]:
    lines = _title_lines(title)
    title_lines = "; ".join(f"line {i + 1}: {json.dumps(line, ensure_ascii=False)}" for i, line in enumerate(lines))
    clause = (
        f" Title design: Render exactly one copy of the Chinese series title directly into the finished artwork, "
        f"centered within the {position} third of the cover. The full title is {json.dumps(title, ensure_ascii=False)}. "
        f"Use these exact lines in order: {title_lines}. Preserve every character and punctuation exactly as provided: "
        "no substitutions, omissions, additions, repeated characters or decorative pseudo-characters. "
        "Follow the line breaks; keep each line balanced and do not isolate a single character when the title has multiple characters. "
        f"Design the lettering as {preset['lettering']}, matching the selected visual direction and the story's mood. "
        "Make it a prominent, cohesive cover title rather than dialogue subtitles: bold, legible strokes, clear contrast, "
        "controlled outline or shadow, balanced spacing and restrained highlights that do not obscure the strokes. "
        "Do not copy the reference's existing title lettering, underline stroke, brush flourish or decorative bar; "
        "design fresh lettering and keep every character clean and unobstructed. "
        "Keep the full title and its effects inside the image margins, avoid faces and important character details, "
        "and ensure it remains readable at mobile thumbnail size. Remove all existing title text from the reference; "
        "do not add a second title, captions, season numbers, logos, watermarks, or any other text."
    )
    return clause, lines


def parse_canvas(value: Any) -> Tuple[int, int]:
    text = str(value or "%dx%d" % CANVAS).lower().replace("*", "x")
    try:
        width, height = (int(part) for part in text.split("x"))
    except (ValueError, TypeError):
        raise ValueError("Cover canvas must be WxH, e.g. 1080x1920")
    if width < 320 or height < 180:
        raise ValueError("Cover canvas too small")
    return width, height


def _threshold(value: Any) -> float:
    try:
        number = float(value if value is not None else MIN_DEVIATION)
    except (TypeError, ValueError):
        raise ValueError("Cover min_deviation must be a number")
    if not 0.0 <= number <= 1.0:
        raise ValueError("Cover min_deviation must be between 0.0 and 1.0")
    return number


# ---- Local deterministic layout_v2 visual deviation ------------------------

def _grid(image: Image.Image) -> list[int]:
    return list(ImageOps.fit(image.convert("L"), (8, 8), method=Image.Resampling.LANCZOS).tobytes())


def _palette(image: Image.Image) -> list[float]:
    small = ImageOps.fit(image.convert("RGB"), (64, 64), method=Image.Resampling.LANCZOS)
    data = small.tobytes()
    total = 64 * 64
    hist = [[0] * 16 for _ in range(3)]
    for index in range(0, len(data), 3):
        for channel in range(3):
            hist[channel][min(15, data[index + channel] // 16)] += 1
    return [count / total for row in hist for count in row]


def _edge_profile(image: Image.Image) -> list[float]:
    data = ImageOps.fit(image.convert("L"), (32, 32), method=Image.Resampling.LANCZOS).tobytes()
    cells = [0.0] * 64
    for y in range(32):
        row = y * 32
        for x in range(32):
            index = row + x
            dx = abs(data[index + 1] - data[index]) if x < 31 else 0
            dy = abs(data[index + 32] - data[index]) if y < 31 else 0
            cells[(y // 4) * 8 + x // 4] += dx + dy
    total = sum(cells)
    return [value / total for value in cells] if total else cells


def _corr_distance(left: list[float], right: list[float]) -> float:
    size = len(left)
    mean_l, mean_r = sum(left) / size, sum(right) / size
    var_l = math.sqrt(sum((v - mean_l) ** 2 for v in left))
    var_r = math.sqrt(sum((v - mean_r) ** 2 for v in right))
    if var_l < 1e-6 or var_r < 1e-6:
        return 0.5
    corr = sum((x - mean_l) * (y - mean_r) for x, y in zip(left, right)) / (var_l * var_r)
    return min(1.0, max(0.0, 1.0 - corr))


def deviation_images(reference: Image.Image, cover: Image.Image) -> Dict[str, float]:
    """Compute layout_v2 visual deviation in [0, 1]. Higher = more distinct from reference."""
    composition = _corr_distance(_grid(reference), _grid(cover))
    edges = _corr_distance(_edge_profile(reference), _edge_profile(cover))
    left, right = _palette(reference), _palette(cover)
    palette = sum(abs(a - b) for a, b in zip(left, right)) / 6.0
    score = round(0.45 * composition + 0.35 * edges + 0.20 * palette, 3)
    return {
        "deviation": score,
        "composition": round(composition, 3),
        "edges": round(edges, 3),
        "palette": round(palette, 3),
    }


def deviation(reference: Path, cover: Path) -> float:
    with Image.open(reference) as ref, Image.open(cover) as gen:
        return deviation_images(ref, gen)["deviation"]


def extract_reference(source_dir: Path, work_dir: Path, ffmpeg: str = "ffmpeg",
                      video_path: Optional[Path] = None, ss_sec: float = 2.0) -> Path:
    """Extract a reference frame from episode 1 (or specified video) via FFmpeg."""
    work = Path(work_dir)
    if video_path and Path(video_path).is_file():
        video = Path(video_path)
    else:
        source = Path(source_dir)
        videos = sorted((p for p in source.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_SUFFIX),
                        key=lambda p: p.name) if source.is_dir() else []
        if not videos:
            raise FileNotFoundError(f"No video files found in {source} to extract reference frame")
        video = videos[0]
    target = work / "series" / "reference_frame.png"
    if target.is_file() and target.stat().st_mtime_ns > video.stat().st_mtime_ns:
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    pending = target.with_name(target.stem + ".part.png")
    try:
        subprocess.run(
            [str(ffmpeg), "-hide_banner", "-loglevel", "error", "-y",
             "-ss", str(ss_sec), "-i", str(video), "-frames:v", "1", str(pending)],
            check=True, capture_output=True, timeout=60,
        )
        pending.replace(target)
    except (OSError, subprocess.SubprocessError) as exc:
        pending.unlink(missing_ok=True)
        raise RuntimeError(f"Failed to extract reference frame: {exc}") from exc
    return target


def review_cover(image_path: Path, min_deviation: float = MIN_DEVIATION,
                 title_revision: Optional[int] = None) -> Tuple[bool, Dict[str, Any], str]:
    image_path = Path(image_path)
    if not image_path.is_file():
        return False, {}, "missing"
    try:
        record = json.loads(image_path.with_suffix(".json").read_text(encoding="utf8"))
    except (OSError, ValueError):
        record = {}
    if not record.get("reference"):
        return False, record, "no_reference"
    if record.get("status") == REJECTED:
        return False, record, "rejected"
    stored = record.get("title_revision")
    if title_revision is not None and stored is not None and int(stored) != int(title_revision):
        return False, record, "stale_title"
    value = record.get("deviation")
    if value is None or record.get("deviation_metric") != METRIC_VERSION:
        try:
            value = deviation(Path(record["reference"]), image_path)
        except OSError:
            return False, record, "unreadable"
        record["deviation"] = value
    if float(value) < float(min_deviation):
        return False, record, "low_deviation"
    return True, record, ""


def prepare_cover_brief(
    *,
    title: str,
    reference: Path,
    work_dir: Path,
    cover_cfg: Dict[str, Any],
    title_revision: Optional[int] = None,
    reference_source: str = "user",
    style_source: str = "explicit_or_default",
    regenerate: bool = False,
) -> Dict[str, Any]:
    """Assemble the complete cover generation brief for the host Agent's image generation tool."""
    title = _clean_title(title)
    reference = Path(reference).resolve()
    if not reference.is_file():
        raise FileNotFoundError(f"Cover reference image not found: {reference}")
    cover_cfg = dict(cover_cfg or {})
    prompt = str(cover_cfg.get("prompt") or DEFAULT_PROMPT).strip()
    canvas = parse_canvas(cover_cfg.get("canvas"))
    size = str(cover_cfg.get("size") or "1440x2560")
    genre = str(cover_cfg.get("genre") or cover_cfg.get("style") or DEFAULT_GENRE)
    medium = str(cover_cfg.get("medium") or DEFAULT_MEDIUM)
    preset = get_style(genre, medium)
    position = str(cover_cfg.get("title_position") or "bottom")
    if position not in ("top", "bottom"):
        raise ValueError("title_position must be 'top' or 'bottom'")
    min_dev = _threshold(cover_cfg.get("min_deviation"))

    lettering, lines = _title_clause(title, position, preset)
    base_prompt = prompt + f" Visual direction: {preset['direction']} " + DIFFERENTIATION + lettering
    stronger_prompt = base_prompt + STRONGER
    ref_sha = hashlib.sha256(reference.read_bytes()).hexdigest()
    identity = hashlib.sha256("|".join([
        title, ref_sha, base_prompt, "agent-image-model", size, str(canvas), position,
        LAYOUT_VERSION, genre, medium, str(title_revision or ""), style_source, str(min_dev),
        uuid.uuid4().hex if regenerate else "",
    ]).encode("utf8")).hexdigest()[:12]

    brief = {
        "schema": "cover_brief_v1",
        "identity": identity,
        "title": title,
        "title_lines": lines,
        "title_revision": int(title_revision) if title_revision is not None else None,
        "reference": str(reference),
        "reference_sha256": ref_sha,
        "reference_source": str(reference_source or "user"),
        "style": genre,
        "medium": medium,
        "style_label": preset["label"],
        "style_source": style_source,
        "title_position": position,
        "size": size,
        "canvas": f"{canvas[0]}x{canvas[1]}",
        "aspect_ratio": "9:16",
        "min_deviation": min_dev,
        "deviation_metric": METRIC_VERSION,
        "prompt": base_prompt,
        "stronger_prompt": stronger_prompt,
    }
    brief_path = Path(work_dir) / "series" / f"cover_brief_{identity}.json"
    atomic_write_json(brief_path, brief)
    brief["brief_path"] = str(brief_path.resolve())
    return brief


def commit_agent_cover(
    *,
    generated_image: Path,
    brief: Dict[str, Any],
    output_dir: Path,
    agent_model: str = "agent-image-model",
    attempt: int = 1,
    used_stronger_prompt: bool = False,
) -> Dict[str, Any]:
    """Fit Agent-generated cover to target canvas, run local layout_v2 deviation check, and write sidecar JSON."""
    generated_image = Path(generated_image).resolve()
    if not generated_image.is_file():
        raise FileNotFoundError(f"Generated cover image not found: {generated_image}")
    reference = Path(brief["reference"]).resolve()
    if not reference.is_file():
        raise FileNotFoundError(f"Reference image not found: {reference}")

    canvas = parse_canvas(brief.get("canvas"))
    min_dev = _threshold(brief.get("min_deviation"))
    identity = str(brief["identity"])
    output_dir = Path(output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    image_path = output_dir / f"series_cover_{identity}.jpg"
    record_path = output_dir / f"series_cover_{identity}.json"

    with Image.open(reference) as ref_handle, Image.open(generated_image) as gen_handle:
        ref_rgb = ref_handle.convert("RGB")
        picture = ImageOps.fit(gen_handle.convert("RGB"), canvas, method=Image.Resampling.LANCZOS)
        metrics = deviation_images(ref_rgb, picture)

    value = metrics["deviation"]
    accepted = value >= min_dev
    part_img = image_path.with_name(image_path.name + ".part.jpg")
    picture.save(part_img, format="JPEG", quality=95)
    with Image.open(part_img) as probe:
        probe.verify()
    part_img.replace(image_path)

    record = {
        "title": brief["title"],
        "reference": str(reference),
        "reference_sha256": brief["reference_sha256"],
        "model": str(agent_model or "agent-image-model"),
        "size": brief["size"],
        "canvas": brief["canvas"],
        "title_position": brief["title_position"],
        "title_lines": brief["title_lines"],
        "title_style": LAYOUT_VERSION,
        "title_rendering": "agent_image_model",
        "style": brief["style"],
        "medium": brief["medium"],
        "style_label": brief["style_label"],
        "title_revision": brief.get("title_revision"),
        "reference_source": brief.get("reference_source", "user"),
        "style_source": brief.get("style_source", "explicit_or_default"),
        "prompt": brief["stronger_prompt"] if used_stronger_prompt else brief["prompt"],
        "endpoint": "agent-provided",
        "cover": str(image_path),
        "deviation": value,
        "deviation_breakdown": metrics,
        "min_deviation": min_dev,
        "deviation_metric": METRIC_VERSION,
        "attempts": int(attempt),
        "status": ACCEPTED if accepted else REJECTED,
        "note": "Generated by Agent image model and verified by local layout_v2 deviation metric.",
    }
    atomic_write_json(record_path, record)
    return {
        "accepted": accepted,
        "status": record["status"],
        "cover": str(image_path),
        "record_path": str(record_path),
        "deviation": value,
        "min_deviation": min_dev,
        "deviation_breakdown": metrics,
        "stronger_prompt": None if accepted else brief["stronger_prompt"],
    }
