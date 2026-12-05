"""Animated-drama creative contracts and optional human editorial review."""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any, Dict, Optional

import yaml

from lib.runtime import atomic_write_json, read_json, sha256


REVIEW_CHECKS = (
    ("plot", "剧情主线、伏笔与结局连贯"),
    ("characters", "跨集人物称呼一致"),
    ("humor", "笑点有原片依据且语气合适"),
    ("sound_picture", "旁白与当下画面对应"),
    ("voice", "音色一致且配音情绪自然"),
    ("original_dialogue", "必保原声完整可听"),
    ("technical", "字幕、音量、衔接和主体构图合格"),
)


def validate_manju_target_minutes(minutes: float) -> None:
    """Require a usable positive target; around three minutes is advice, not a gate."""
    if not math.isfinite(float(minutes)) or float(minutes) <= 0:
        raise ValueError("漫剧解说建议目标时长必须为正数")


def validate_manju_output_seconds(seconds: float) -> None:
    """Reject only unusable durations; report pacing advice separately."""
    if not math.isfinite(float(seconds)) or float(seconds) <= 0:
        raise ValueError("漫剧解说实际剪辑时长必须为正数")


def manju_duration_advice(seconds: float) -> str:
    validate_manju_output_seconds(seconds)
    if seconds > 240:
        return "超过约四分钟；检查是否适合拆为两条各自完整的解说故事"
    if seconds > 210:
        return "略长于三分钟左右的建议目标；按故事节奏决定是否拆分"
    if seconds < 150:
        return "篇幅偏短；检查剧情转折是否交代完整"
    return "接近三分钟的建议节奏"


def validate_manju_voiceover_coverage(work_dir: Path, total_seconds: float) -> float:
    """Measure narrator coverage without forcing filler over useful original dialogue."""
    meta = read_json(Path(work_dir) / "tts_meta.json") or {}
    voiced = sum(float(s.get("audio_duration") or 0) for s in meta.get("segments") or [] if isinstance(s, dict))
    coverage = voiced / float(total_seconds) if total_seconds else 0.0
    if coverage <= 0:
        raise ValueError("漫剧解说缺少实际配音")
    return coverage


def validate_manju_plan(work_dir: Path) -> None:
    """Require both existing creative handoff files before cutting a manju task."""
    root = Path(work_dir)
    story = read_json(root / "recap_story_plan.json")
    if not isinstance(story, dict) or not all(story.get(k) for k in ("pov", "hook", "spine", "chapters")):
        raise ValueError("漫剧模式需要 recap_story_plan.json 的 pov、hook、spine 和 chapters")
    if not isinstance(story["chapters"], list) or not all(isinstance(x, str) and x.strip() for x in story["chapters"]):
        raise ValueError("recap_story_plan.json 的 chapters 必须是非空章节列表")
    indexed = read_json(root / "story_index.json") or {}
    indexed_ids = {b.get("id") for b in indexed.get("beats") or [] if isinstance(b, dict)}
    narrative = story.get("narrative_beats")
    if not isinstance(narrative, list) or len(narrative) < 4:
        raise ValueError("recap_story_plan.json 至少需要 4 个 narrative_beats 重组剧情")
    plan_ids: set[str] = set()
    roles: set[str] = set()
    for i, beat in enumerate(narrative, 1):
        if not isinstance(beat, dict) or not all(isinstance(beat.get(k), str) and beat[k].strip()
                                                  for k in ("id", "role", "summary")):
            raise ValueError(f"narrative_beats 第 {i} 段缺少 id、role 或 summary")
        if beat["id"] in plan_ids:
            raise ValueError(f"narrative_beats 重复 id：{beat['id']}")
        refs = beat.get("index_beat_ids")
        if not isinstance(refs, list) or not refs or any(r not in indexed_ids for r in refs):
            raise ValueError(f"narrative_beats 第 {i} 段未引用有效的跨集剧情节点")
        plan_ids.add(beat["id"])
        roles.add(beat["role"])
    if not {"hook", "turn"}.issubset(roles) or not roles.intersection({"payoff", "cliffhanger"}):
        raise ValueError("重组剧情需要钩子、局势转折和兑现或悬念结尾")
    board = read_json(root / "visual_audio_board.json")
    if not isinstance(board, dict) or not isinstance(board.get("clips"), list) or not board["clips"]:
        raise ValueError("漫剧模式需要包含 clips 的 visual_audio_board.json")
    for i, clip in enumerate(board["clips"], 1):
        if not isinstance(clip, dict) or any(not isinstance(clip.get(k), str) or not clip[k].strip()
                                             for k in ("source_id", "reason", "character_emotion", "emotion_evidence", "narrative_beat_id")):
            raise ValueError(f"visual_audio_board.json 第 {i} 段需要 source_id、reason、character_emotion、emotion_evidence 和 narrative_beat_id")
        if clip["narrative_beat_id"] not in plan_ids:
            raise ValueError(f"visual_audio_board.json 第 {i} 段未对应重组剧情节点")


def emotion_preset_info(cosyvoice_root: Path) -> tuple[set[str], str]:
    """Read local preset names and identity without loading the GPU model."""
    path = Path(cosyvoice_root) / "app" / "emotion_presets.yaml"
    if not path.is_file():
        raise FileNotFoundError(f"缺少本地情绪模板：{path}")
    doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    presets = doc.get("emotion_presets")
    if not isinstance(presets, dict) or not presets:
        raise ValueError(f"本地情绪模板为空：{path}")
    return set(presets), sha256(path)


def validate_manju_narration(narration: Any, *, available_emotions: set[str], narrative_beat_ids: Optional[set[str]] = None) -> int:
    """Require grounded acting labels outside spoken text and short instruct2 takes."""
    if not isinstance(narration, list) or not narration:
        raise ValueError("漫剧解说需要非空的 narration.json")
    expressive = 0
    for i, segment in enumerate(narration, 1):
        if not isinstance(segment, dict):
            raise ValueError(f"第 {i} 段 narration 必须是对象")
        emotion = segment.get("emotion")
        if not isinstance(emotion, str) or not emotion:
            raise ValueError(f"第 {i} 段缺少 emotion 情绪标签")
        if emotion != "neutral" and emotion not in available_emotions:
            raise ValueError(f"第 {i} 段 emotion={emotion!r} 不支持；可用：{sorted(available_emotions)}、neutral")
        text = segment.get("narration")
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"第 {i} 段旁白为空")
        if narrative_beat_ids is not None and segment.get("narrative_beat_id") not in narrative_beat_ids:
            raise ValueError(f"第 {i} 段旁白未对应重组剧情节点")
        if re.search(r"[（(【\[]\s*(?:震惊|惊讶|激动|无奈|笑|叹气|哭|愤怒|调侃|紧张)[^）)】\]]{0,12}[）)】\]]", text):
            raise ValueError(f"第 {i} 段把舞台指令写进了旁白文本")
        if emotion != "neutral":
            start, end = segment.get("start"), segment.get("end")
            if not isinstance(start, (int, float)) or not isinstance(end, (int, float)) or end - start > 18:
                raise ValueError(f"第 {i} 段情绪配音窗口过长；请拆成不超过 18 秒的短段")
            expressive += 1
    if not expressive:
        raise ValueError("漫剧解说至少一段需要非 neutral 的 emotion 情绪标签")
    return expressive


def validate_manju_tts_output(work_dir: Path, narration: list[dict], *, emotion_presets_sha256: str = "") -> int:
    """Reject missing or mismatched emotional takes before rendering a manju delivery."""
    meta = read_json(Path(work_dir) / "tts_meta.json")
    if not isinstance(meta, dict) or meta.get("failures"):
        raise ValueError("漫剧配音缺少完整的 tts_meta.json 或有失败段")
    narration_path = Path(work_dir) / "narration.json"
    if not narration_path.is_file() or meta.get("autocut_narration_sha256") != sha256(narration_path):
        raise ValueError("解说文案已变更，需重新运行配音后再合成")
    if emotion_presets_sha256 and meta.get("autocut_emotion_presets_sha256") != emotion_presets_sha256:
        raise ValueError("情绪模板已变更，需重新运行配音后再合成")
    segments = meta.get("segments")
    if not isinstance(segments, list) or len(segments) != len(narration):
        raise ValueError("漫剧配音段数与解说文案不一致")
    by_index = {item.get("index"): item for item in segments if isinstance(item, dict)}
    for i, authored in enumerate(narration):
        voiced = by_index.get(i)
        if not voiced or voiced.get("emotion") != authored.get("emotion"):
            raise ValueError(f"第 {i + 1} 段配音情绪标签与解说文案不一致")
        path = Path(voiced.get("audio_path") or "")
        if not path.is_file() or path.stat().st_size == 0 or float(voiced.get("audio_duration") or 0) <= 0:
            raise ValueError(f"第 {i + 1} 段配音音频缺失或时长无效")
    return len(segments)


def _check_evidence(row: Any, source_ids: set[str], label: str) -> None:
    if not isinstance(row, dict):
        raise ValueError(f"{label} 必须是对象")
    sid = row.get("source_id")
    if sid not in source_ids:
        raise ValueError(f"{label} 的 source_id={sid!r} 不在片源中")
    start, end = row.get("start"), row.get("end")
    if any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) for x in (start, end)) or not 0 <= start < end:
        raise ValueError(f"{label} 的时间范围无效")


def validate_story_index(work_dir: Path, *, selected_source_ids: Optional[set[str]] = None) -> Dict[str, Any]:
    """Require a source-grounded character and plot index for animated-drama recaps."""
    root = Path(work_dir)
    path = root / "story_index.json"
    if not path.is_file():
        raise FileNotFoundError(f"漫剧解说必须先建立 story_index.json 人物与剧情索引：{path}")
    doc = read_json(path)
    manifest = read_json(root / "multi_source_manifest.json") or {}
    source_ids = {s.get("source_id") for s in manifest.get("sources") or [] if isinstance(s, dict)}
    if not isinstance(doc, dict) or doc.get("schema") != "autocut_recap_story_index_v1":
        raise ValueError("story_index.json 的 schema 必须为 autocut_recap_story_index_v1")
    if (not isinstance(doc.get("characters"), list) or not doc["characters"]
            or not isinstance(doc.get("beats"), list) or not doc["beats"]):
        raise ValueError("story_index.json 需要非空的 characters 和 beats 数组")
    names: set[str] = set()
    for i, char in enumerate(doc["characters"], 1):
        if not isinstance(char, dict) or not isinstance(char.get("name"), str) or not char["name"].strip():
            raise ValueError(f"第 {i} 个人物缺少称呼")
        aliases = char.get("aliases", [])
        if not isinstance(aliases, list) or any(not isinstance(a, str) or not a.strip() for a in aliases):
            raise ValueError(f"第 {i} 个人物的别称无效")
        for name in [char["name"], *aliases]:
            key = name.strip().casefold()
            if key in names:
                raise ValueError(f"人物称呼重复或冲突：{name}")
            names.add(key)
        evidence = char.get("evidence", [])
        if not isinstance(evidence, list) or not evidence:
            raise ValueError(f"人物 {char['name']} 缺少来源证据")
        for j, row in enumerate(evidence, 1):
            _check_evidence(row, source_ids, f"人物 {char['name']} 证据 {j}")
    beat_ids: set[str] = set()
    for i, beat in enumerate(doc["beats"], 1):
        _check_evidence(beat, source_ids, f"剧情节点 {i}")
        if not isinstance(beat.get("id"), str) or not beat["id"].strip() or beat["id"] in beat_ids:
            raise ValueError(f"剧情节点 {i} 缺少唯一 id")
        beat_ids.add(beat["id"])
        if not isinstance(beat.get("summary"), str) or not beat["summary"].strip():
            raise ValueError(f"剧情节点 {i} 缺少 summary")
    if selected_source_ids:
        indexed = {beat["source_id"] for beat in doc["beats"]}
        missing = (source_ids | selected_source_ids) - indexed
        if missing:
            raise ValueError(f"story_index.json 缺少入选原集的剧情节点：{sorted(missing)}")
    return doc


def validate_manju_edit_plan(clip_plan: Dict[str, Any], *, narrative_beat_ids: Optional[set[str]] = None) -> None:
    """Reject long continuous excerpts that amount to joining episodes with narration."""
    clips = clip_plan.get("clips") if isinstance(clip_plan, dict) else None
    if not isinstance(clips, list) or not clips:
        raise ValueError("漫剧解说需要非空的 clip_plan.json clips")
    total = 0.0
    run_source = None
    run_end = 0.0
    run_length = 0.0
    for i, clip in enumerate(clips, 1):
        if not isinstance(clip, dict) or not isinstance(clip.get("reason"), str) or not clip["reason"].strip():
            raise ValueError(f"第 {i} 个漫剧镜头缺少剧情取舍 reason")
        if narrative_beat_ids is not None and clip.get("narrative_beat_id") not in narrative_beat_ids:
            raise ValueError(f"第 {i} 个镜头未对应重组剧情节点")
        start, end = float(clip["start"]), float(clip["end"])
        duration = end - start
        total += duration
        if duration > 18.0 + 1e-6:
            raise ValueError(f"第 {i} 个镜头连续保留 {duration:.2f}s；漫剧解说需剪成不超过 18s 的叙事镜头")
        if clip["source_id"] == run_source and 0 <= start - run_end <= 0.5:
            run_length += end - run_end
        else:
            run_length = duration
        if run_length > 18.0 + 1e-6:
            raise ValueError(f"第 {i} 个镜头与前镜头连续取自原片 {run_length:.2f}s，不能靠拆行伪装剪辑")
        run_source = clip["source_id"]
        run_end = end
    min_clips = max(3, math.ceil(total / 12.0))
    if len(clips) < min_clips:
        raise ValueError(f"漫剧解说选镜过疏：{total:.1f}s 仅 {len(clips)} 段，至少需要 {min_clips} 段有剧情取舍的镜头")


def prepare_editorial_review(work_dir: Path, *, video_path: Path, video_sha256: str = "") -> Path:
    """Create an opt-in review sheet; never overwrite a reviewer-filled sheet."""
    suffix = f"-{video_sha256[:12]}" if video_sha256 else ""
    path = Path(work_dir) / f"editorial_review{suffix}.json"
    if path.is_file():
        existing = read_json(path)
        if (not isinstance(existing, dict) or existing.get("video_path") != str(Path(video_path).resolve())
                or (video_sha256 and existing.get("video_sha256") != video_sha256)):
            raise ValueError("已有 editorial_review.json 对应其他成片，请另建复核记录")
        return path
    atomic_write_json(path, {
        "schema": "autocut_recap_editorial_review_v1",
        "video_path": str(Path(video_path).resolve()),
        "video_sha256": video_sha256,
        "status": "pending",
        "checks": [{"id": key, "label": label, "result": "pending", "note": ""} for key, label in REVIEW_CHECKS],
        "issues": [],
    })
    return path


def validate_editorial_review(path: Path) -> Dict[str, Any]:
    """Only a fully completed review can be reported as passing."""
    doc = read_json(path)
    if not isinstance(doc, dict) or doc.get("schema") != "autocut_recap_editorial_review_v1":
        raise ValueError("editorial_review.json 格式无效")
    checks = doc.get("checks")
    if not isinstance(checks, list) or {c.get("id") for c in checks if isinstance(c, dict)} != {k for k, _ in REVIEW_CHECKS}:
        raise ValueError("editorial_review.json 检查项不完整")
    if any(c.get("result") not in {"pass", "fail"} or not str(c.get("note") or "").strip() for c in checks):
        raise ValueError("人工复核未完成：每项需填 pass/fail 和说明")
    if any(c["result"] == "fail" for c in checks):
        raise ValueError("人工复核未通过，请记录问题并返修")
    return {**doc, "status": "pass"}
