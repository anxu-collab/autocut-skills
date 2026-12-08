"""Load and validate authoring.yaml (design-v2/04) without rewriting authored content."""
from __future__ import annotations

import copy
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import yaml

from lib.task_state import read_yaml

VALID_PLACEMENTS = {"before_narration", "after_narration"}


def _range_ok(value: Any) -> bool:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return False
    if any(isinstance(x, bool) or not isinstance(x, (int, float)) for x in value):
        return False
    start, end = float(value[0]), float(value[1])
    return math.isfinite(start) and math.isfinite(end) and 0 <= start < end


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _id_set(rows: Any, key: str) -> set:
    return {row.get(key) for row in rows or [] if isinstance(row, dict) and row.get(key)}


def validate_authoring(
    doc: Any,
    *,
    materials: Optional[Dict[str, Any]] = None,
    available_emotions: Optional[set] = None,
) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """Return (normalized copy, errors). Structural errors must block the orchestrator."""
    errors: List[str] = []
    if not isinstance(doc, dict):
        return None, ["authoring.yaml 根节点必须是对象"]
    if doc.get("schema_version") != 1:
        errors.append("schema_version 必须为 1")
    for key in ("series_id", "task_id"):
        if not _text(doc.get(key)):
            errors.append(f"{key} 必须是非空字符串")
    revision = doc.get("revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        errors.append("revision 必须是正整数")

    normalized = copy.deepcopy(doc)
    story_ranges = doc.get("story_ranges")
    if not isinstance(story_ranges, list) or not story_ranges:
        errors.append("story_ranges 必须是非空列表（跨集各写一条）")
    else:
        for index, row in enumerate(story_ranges, 1):
            if not isinstance(row, dict):
                errors.append(f"story_ranges[{index}] 必须是对象")
                continue
            # Raw-input sources legitimately have no canonical episode id (materials.yaml
            # records episode_id: null); source_id alone identifies the input timeline.
            if not _text(row.get("source_id")):
                errors.append(f"story_ranges[{index}] 缺少 source_id")
            if not _range_ok(row.get("source_range_sec")):
                errors.append(f"story_ranges[{index}].source_range_sec 必须是 [start,end) 正数区间")
            else:
                normalized["story_ranges"][index - 1]["source_range_sec"] = [
                    float(row["source_range_sec"][0]), float(row["source_range_sec"][1])
                ]
            if not _text(row.get("summary")):
                errors.append(f"story_ranges[{index}].summary 不能为空")

    # 故事方案：先定主线与取舍，再拆单元。beats 是整稿与配镜之间的唯一锚点。
    outline = doc.get("story_outline")
    beat_ids: set = set()
    if not isinstance(outline, dict):
        errors.append("story_outline 必须是对象（perspective/core_question/beats/ending）")
        outline = {}
    else:
        for key in ("perspective", "core_question", "ending"):
            if not _text(outline.get(key)):
                errors.append(f"story_outline.{key} 不能为空")
        beats = outline.get("beats")
        if not isinstance(beats, list) or not beats:
            errors.append("story_outline.beats 必须是非空列表")
            beats = []
        for index, beat in enumerate(beats, 1):
            if not isinstance(beat, dict):
                errors.append(f"story_outline.beats[{index}] 必须是对象")
                continue
            bid = beat.get("beat_id")
            if not _text(bid):
                errors.append(f"story_outline.beats[{index}].beat_id 不能为空")
                continue
            if bid in beat_ids:
                errors.append(f"story_outline.beats 中 beat_id 重复：{bid}")
            beat_ids.add(bid)
            if not _text(beat.get("intent")):
                errors.append(f"story_outline.beats[{bid}].intent 不能为空")
            if beat.get("coverage") not in (None, "detail", "compress", "skip"):
                errors.append(
                    f"story_outline.beats[{bid}].coverage 只能是 detail/compress/skip"
                )

    units = doc.get("units")
    unit_ids: set = set()
    if not isinstance(units, list) or not units:
        errors.append("units 必须是非空列表")
        units = []
    for index, unit in enumerate(units, 1):
        label = f"units[{index}]"
        if not isinstance(unit, dict):
            errors.append(f"{label} 必须是对象")
            continue
        uid = unit.get("unit_id")
        if not _text(uid):
            errors.append(f"{label}.unit_id 不能为空")
            continue
        if uid in unit_ids:
            errors.append(f"unit_id 重复：{uid}")
        unit_ids.add(uid)
        if not _text(unit.get("narrative_goal")):
            errors.append(f"{uid}.narrative_goal 不能为空")
        beat_id = unit.get("beat_id")
        if not _text(beat_id):
            errors.append(f"{uid}.beat_id 不能为空（必须归属一个故事段落）")
        elif beat_id not in beat_ids:
            errors.append(f"{uid}.beat_id 引用不存在的段落：{beat_id}")
        if not _text(unit.get("narration")):
            errors.append(f"{uid}.narration 不能为空")
        emotion = unit.get("emotion")
        if not _text(emotion):
            errors.append(f"{uid}.emotion 不能为空")
        elif available_emotions is not None and emotion not in available_emotions:
            errors.append(f"{uid}.emotion={emotion!r} 不在本地情绪模板中")

        shot_plan = unit.get("shot_plan")
        if not isinstance(shot_plan, dict):
            errors.append(f"{uid}.shot_plan 必须是对象")
            continue
        if not isinstance(shot_plan.get("allow_reorder"), bool):
            errors.append(f"{uid}.shot_plan.allow_reorder 必须是布尔值")
        slots = shot_plan.get("slots")
        if not isinstance(slots, list) or not slots:
            errors.append(f"{uid}.shot_plan.slots 必须是非空列表")
            continue
        slot_ids: set = set()
        for sidx, slot in enumerate(slots, 1):
            slabel = f"{uid}.slots[{sidx}]"
            if not isinstance(slot, dict):
                errors.append(f"{slabel} 必须是对象")
                continue
            sid = slot.get("slot_id")
            if not _text(sid):
                errors.append(f"{slabel}.slot_id 不能为空")
            elif sid in slot_ids:
                errors.append(f"{uid} 中 slot_id 重复：{sid}")
            slot_ids.add(sid)
            if not isinstance(slot.get("required"), bool):
                errors.append(f"{slabel}.required 必须是布尔值")
            alternatives = slot.get("alternatives")
            if not isinstance(alternatives, list) or not alternatives:
                errors.append(f"{slabel}.alternatives 必须是非空候选列表")
                continue
            for aidx, alt in enumerate(alternatives, 1):
                alabel = f"{slabel}.alternatives[{aidx}]"
                if not isinstance(alt, dict):
                    errors.append(f"{alabel} 必须是对象")
                    continue
                if not _text(alt.get("shot_id")):
                    errors.append(f"{alabel}.shot_id 不能为空")
                if not _text(alt.get("reason")):
                    errors.append(f"{alabel}.reason 不能为空")
                if not _range_ok(alt.get("allowed_source_range_sec")):
                    errors.append(f"{alabel}.allowed_source_range_sec 无效")
                else:
                    normalized["units"][index - 1]["shot_plan"]["slots"][sidx - 1]["alternatives"][aidx - 1]["allowed_source_range_sec"] = [
                        float(alt["allowed_source_range_sec"][0]),
                        float(alt["allowed_source_range_sec"][1]),
                    ]
                for key in ("allow_trim", "allow_speed_change"):
                    if not isinstance(alt.get(key), bool):
                        errors.append(f"{alabel}.{key} 必须是布尔值")

        evidence = unit.get("required_visual_evidence")
        if not isinstance(evidence, list) or any(not _text(item) for item in evidence):
            errors.append(f"{uid}.required_visual_evidence 必须是 ID 字符串列表")
        elif materials is not None:
            known = _id_set(materials.get("visual_evidence"), "evidence_id")
            for item in evidence:
                if item not in known:
                    errors.append(f"{uid}.required_visual_evidence 引用不存在的证据 ID：{item}")

        keep = unit.get("keep_original_audio", [])
        if not isinstance(keep, list):
            errors.append(f"{uid}.keep_original_audio 必须是列表")
        else:
            known_dialogues = _id_set(materials.get("dialogues"), "dialogue_id") if materials is not None else None
            for cidx, row in enumerate(keep, 1):
                clabel = f"{uid}.keep_original_audio[{cidx}]"
                if not isinstance(row, dict):
                    errors.append(f"{clabel} 必须是对象")
                    continue
                if not _text(row.get("dialogue_id")):
                    errors.append(f"{clabel}.dialogue_id 不能为空")
                elif known_dialogues is not None and row["dialogue_id"] not in known_dialogues:
                    errors.append(f"{clabel} 引用不存在的 dialogue_id：{row['dialogue_id']}")
                if row.get("placement") not in VALID_PLACEMENTS:
                    errors.append(f"{clabel}.placement 只能是 before_narration/after_narration")
                for key in ("preserve_complete_dialogue", "preserve_lip_sync"):
                    if key in row and not isinstance(row[key], bool):
                        errors.append(f"{clabel}.{key} 必须是布尔值")

    covered_beats = {
        unit.get("beat_id") for unit in units if isinstance(unit, dict) and unit.get("beat_id")
    }
    for bid in sorted(beat_ids):
        if bid not in covered_beats:
            errors.append(f"story_outline.beats[{bid}] 没有任何 unit 承载")

    # 本期跨集理解：人物与分集事件必须落到系列记录，供下一期复用。
    understanding = doc.get("series_understanding")
    if not isinstance(understanding, dict):
        errors.append("series_understanding 必须是对象（characters/episode_summaries）")
        understanding = {}
    else:
        characters = understanding.get("characters")
        if not isinstance(characters, list) or not characters:
            errors.append("series_understanding.characters 必须是非空列表")
            characters = []
        for index, row in enumerate(characters, 1):
            label = f"series_understanding.characters[{index}]"
            if not isinstance(row, dict):
                errors.append(f"{label} 必须是对象")
                continue
            if not _text(row.get("name")):
                errors.append(f"{label}.name 不能为空")
            if not _text(row.get("role")):
                errors.append(f"{label}.role 不能为空")
            evidence = row.get("evidence")
            if not isinstance(evidence, list) or not evidence:
                errors.append(f"{label}.evidence 必须是非空列表")
                continue
            for eidx, item in enumerate(evidence, 1):
                elabel = f"{label}.evidence[{eidx}]"
                if not isinstance(item, dict):
                    errors.append(f"{elabel} 必须是对象")
                    continue
                if not _text(item.get("source_id")):
                    errors.append(f"{elabel}.source_id 不能为空")
                if not _range_ok(item.get("source_range_sec")):
                    errors.append(f"{elabel}.source_range_sec 必须是正数区间")

        episodes = understanding.get("episode_summaries")
        if not isinstance(episodes, list) or not episodes:
            errors.append("series_understanding.episode_summaries 必须是非空列表")
            episodes = []
        summarized: set = set()
        for index, row in enumerate(episodes, 1):
            label = f"series_understanding.episode_summaries[{index}]"
            if not isinstance(row, dict):
                errors.append(f"{label} 必须是对象")
                continue
            episode_id = str(row.get("episode_id") or "").strip()
            if not episode_id:
                errors.append(f"{label}.episode_id 不能为空")
            else:
                summarized.add(episode_id)
            if not _text(row.get("summary")):
                errors.append(f"{label}.summary 不能为空")
            events = row.get("key_events", [])
            if not isinstance(events, list) or any(not _text(item) for item in events):
                errors.append(f"{label}.key_events 必须是字符串列表")
        needed = {
            str(row.get("episode_id") or "").strip()
            for row in doc.get("story_ranges") or [] if isinstance(row, dict)
        }
        missing = sorted(item for item in needed if item and item not in summarized)
        if missing:
            errors.append(f"series_understanding.episode_summaries 缺少本期剧集：{missing}")

    continuity = doc.get("planned_continuity")
    if not isinstance(continuity, dict):
        errors.append("planned_continuity 必须是对象")
    else:
        for key in ("audience_known_additions", "new_unresolved_hooks"):
            rows = continuity.get(key, [])
            if not isinstance(rows, list):
                errors.append(f"planned_continuity.{key} 必须是列表")
                continue
            for idx, row in enumerate(rows, 1):
                if not isinstance(row, dict):
                    errors.append(f"planned_continuity.{key}[{idx}] 必须是对象")
                    continue
                refs = row.get("supported_by_units")
                if not isinstance(refs, list) or not refs:
                    errors.append(f"planned_continuity.{key}[{idx}].supported_by_units 必须是非空列表")
                elif any(ref not in unit_ids for ref in refs):
                    missing = [ref for ref in refs if ref not in unit_ids]
                    errors.append(f"planned_continuity.{key}[{idx}] 引用不存在的 unit_id：{missing}")
        next_pos = continuity.get("next_position")
        if not isinstance(next_pos, dict):
            errors.append("planned_continuity.next_position 必须是对象")
        else:
            refs = next_pos.get("supported_by_units")
            if not isinstance(refs, list) or not refs:
                errors.append("planned_continuity.next_position.supported_by_units 必须是非空列表")
            elif any(ref not in unit_ids for ref in refs):
                missing = [ref for ref in refs if ref not in unit_ids]
                errors.append(f"planned_continuity.next_position 引用不存在的 unit_id：{missing}")
            if not _text(next_pos.get("source_id")):
                errors.append("planned_continuity.next_position 缺少 source_id")
            time = next_pos.get("source_time_sec")
            if isinstance(time, bool) or not isinstance(time, (int, float)) or not math.isfinite(float(time)) or time < 0:
                errors.append("planned_continuity.next_position.source_time_sec 无效")

    return (normalized, errors)


def load_authoring(
    path: Path,
    *,
    materials_path: Optional[Path] = None,
    available_emotions: Optional[set] = None,
) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    path = Path(path)
    if not path.is_file():
        return None, [f"authoring.yaml 不存在：{path}"]
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except yaml.YAMLError as exc:
        return None, [f"authoring.yaml 解析失败：{exc}"]
    materials = read_yaml(materials_path) if materials_path else None
    return validate_authoring(doc, materials=materials, available_emotions=available_emotions)
