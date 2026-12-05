"""Untimed story-first script and measured-audio arrangement checks for manju."""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from lib.runtime import atomic_write_json, read_json, sha256


def validate_story_script(work_dir: Path, *, available_emotions: set[str]) -> dict[str, Any]:
    root = Path(work_dir)
    doc = read_json(root / "story_script.json")
    if not isinstance(doc, dict) or doc.get("schema") != "autocut_recap_story_script_v1":
        raise ValueError("先写 story_script.json：解说故事必须早于镜头计划")
    if any(not isinstance(doc.get(key), str) or not doc[key].strip() for key in ("pov", "core_conflict")):
        raise ValueError("story_script.json 需要叙事视角和核心冲突")
    part = doc.get("part_number", 1)
    if isinstance(part, bool) or not isinstance(part, int) or part < 1:
        raise ValueError("part_number 必须是正整数")
    story = read_json(root / "recap_story_plan.json") or {}
    if any(not story.get(key) for key in ("pov", "hook", "spine", "chapters")):
        raise ValueError("配音前须先写完整的 recap_story_plan.json")
    indexed = read_json(root / "story_index.json") or {}
    manifest = read_json(root / "multi_source_manifest.json") or {}
    narrative_beats = story.get("narrative_beats") or []
    if not isinstance(narrative_beats, list) or len(narrative_beats) < 4:
        raise ValueError("配音前须先写完整的钩子、转折和兑现或悬念叙事计划")
    roles = {b.get("role") for b in narrative_beats if isinstance(b, dict)}
    if not {"hook", "turn"}.issubset(roles) or not roles.intersection({"payoff", "cliffhanger"}):
        raise ValueError("配音前须先写完整的钩子、转折和兑现或悬念叙事计划")
    indexed_ids = {b.get("id") for b in indexed.get("beats") or [] if isinstance(b, dict)}
    plan_ids: set[str] = set()
    for i, beat in enumerate(narrative_beats, 1):
        if not isinstance(beat, dict) or any(
            not isinstance(beat.get(key), str) or not beat[key].strip()
            for key in ("id", "role", "summary")
        ):
            raise ValueError(f"配音前叙事节点 {i} 缺少 id、role 或 summary")
        if beat["id"] in plan_ids:
            raise ValueError(f"配音前叙事节点 id 重复：{beat['id']}")
        refs = beat.get("index_beat_ids")
        if not isinstance(refs, list) or not refs or any(ref not in indexed_ids for ref in refs):
            raise ValueError(f"配音前叙事节点 {i} 未引用真实剧情索引")
        plan_ids.add(beat["id"])
    source_ids = {s.get("source_id") for s in manifest.get("sources") or [] if isinstance(s, dict)}
    units = doc.get("units")
    if not isinstance(units, list) or not units:
        raise ValueError("story_script.json 需要按讲述顺序排列的 units")
    ids: set[str] = set()
    kinds: set[str] = set()
    for i, unit in enumerate(units, 1):
        if not isinstance(unit, dict) or not isinstance(unit.get("id"), str) or not unit["id"].strip():
            raise ValueError(f"故事单元 {i} 缺少 id")
        if unit["id"] in ids:
            raise ValueError(f"故事单元 id 重复：{unit['id']}")
        ids.add(unit["id"])
        kind = unit.get("kind")
        if kind not in {"narration", "original_dialogue"}:
            raise ValueError(f"故事单元 {unit['id']} 的 kind 无效")
        kinds.add(kind)
        if unit.get("narrative_beat_id") not in plan_ids:
            raise ValueError(f"故事单元 {unit['id']} 未对应叙事节点")
        refs = unit.get("evidence_beat_ids")
        if not isinstance(refs, list) or not refs or any(ref not in indexed_ids for ref in refs):
            raise ValueError(f"故事单元 {unit['id']} 未引用真实剧情索引")
        if not isinstance(unit.get("visual_intent"), str) or not unit["visual_intent"].strip():
            raise ValueError(f"故事单元 {unit['id']} 缺少画面意图")
        if kind == "narration":
            if not isinstance(unit.get("text"), str) or not unit["text"].strip():
                raise ValueError(f"故事单元 {unit['id']} 缺少解说词")
            if unit.get("emotion") not in available_emotions | {"neutral"}:
                raise ValueError(f"故事单元 {unit['id']} 配音语气不支持")
        else:
            start, end = unit.get("start"), unit.get("end")
            if unit.get("source_id") not in source_ids or any(
                isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x)
                for x in (start, end)
            ) or not 0 <= start < end:
                raise ValueError(f"故事单元 {unit['id']} 原声片源或时间码无效")
            if not isinstance(unit.get("text"), str) or not unit["text"].strip():
                raise ValueError(f"故事单元 {unit['id']} 缺少原声台词")
    if kinds != {"narration", "original_dialogue"}:
        raise ValueError("story_script.json 需要解说词和至少一句选中的原声台词")
    return doc


def write_voice_probe(work_dir: Path, story: dict[str, Any]) -> Path:
    """Give each untimed text a generous virtual window; TTS cache ignores position."""
    lines = []
    for unit in story["units"]:
        if unit["kind"] != "narration":
            continue
        start = len(lines) * 120.0
        lines.append({
            "start": start,
            "end": start + 120.0,
            "narration": unit["text"],
            "emotion": unit["emotion"],
            "narrative_beat_id": unit["narrative_beat_id"],
            "story_unit_id": unit["id"],
            "overlaps_speech": False,
            "pause_after_ms": 120,
        })
    path = Path(work_dir) / "story_voice_probe.json"
    atomic_write_json(path, lines)
    return path


def validate_story_arrangement(work_dir: Path, plan: dict[str, Any]) -> dict[str, Any]:
    """Bind final dialogue, narrator windows and their order to the measured story."""
    root = Path(work_dir)
    story = read_json(root / "story_script.json") or {}
    measured = read_json(root / "story_voice_measurement.json") or {}
    if measured.get("story_script_sha256") != sha256(root / "story_script.json"):
        raise ValueError("故事文案已变更；请重新测量实际配音时长")
    narration = read_json(root / "narration.json")
    if not isinstance(narration, list):
        raise ValueError("先按实测配音写 narration.json，再锁定镜头")
    narrator_units = [u for u in story.get("units") or [] if u.get("kind") == "narration"]
    measured_rows = measured.get("segments") or []
    if len(narration) != len(narrator_units) or len(measured_rows) != len(narrator_units):
        raise ValueError("解说段数与故事文案或配音测量不一致")
    positions: dict[str, float] = {}
    for i, (unit, line, timing) in enumerate(zip(narrator_units, narration, measured_rows), 1):
        if (line.get("story_unit_id") != unit["id"] or line.get("narration") != unit["text"]
                or line.get("emotion") != unit["emotion"]
                or line.get("narrative_beat_id") != unit["narrative_beat_id"]
                or timing.get("story_unit_id") != unit["id"]):
            raise ValueError(f"第 {i} 段旁白与已测量的故事文案不一致")
        duration = float(timing.get("audio_duration") or 0)
        start, end = float(line["start"]), float(line["end"])
        if duration <= 0 or end - start < duration + 0.10:
            raise ValueError(f"第 {i} 段旁白窗口短于实际配音；请动态调整镜头后再锁定")
        positions[unit["id"]] = start

    raw_nodes = (read_json(root / "clip_plan.json") or {}).get("required_evidence", {}).get("nodes") or []
    expected_dialogue_ids = {u["id"] for u in story.get("units") or [] if u.get("kind") == "original_dialogue"}
    actual_dialogue_ids = {node.get("id") for node in raw_nodes if isinstance(node, dict) and node.get("track") == "audio"}
    if actual_dialogue_ids != expected_dialogue_ids:
        raise ValueError("必保原声必须与故事文案选中的对白一一对应")
    nodes = {node.get("id"): node for node in raw_nodes if isinstance(node, dict)}
    checked_nodes = {node.get("id"): node for node in (plan.get("qc") or {}).get("required_evidence", {}).get("nodes") or []}
    for unit in story.get("units") or []:
        if unit["kind"] != "original_dialogue":
            continue
        node = nodes.get(unit["id"])
        checked = checked_nodes.get(unit["id"])
        if not node or node.get("track") != "audio" or node.get("source_id") != unit["source_id"]:
            raise ValueError(f"原声故事单元 {unit['id']} 未进入必保对白计划")
        if float(node["start"]) > unit["start"] or float(node["end"]) < unit["end"]:
            raise ValueError(f"原声故事单元 {unit['id']} 未保留完整台词")
        occurrences = (checked or {}).get("occurrences") or []
        if not occurrences:
            raise ValueError(f"原声故事单元 {unit['id']} 未落到剪后时间轴")
        positions[unit["id"]] = float(occurrences[0]["start"])
    ordered = [positions[unit["id"]] for unit in story["units"]]
    if any(right < left - 0.05 for left, right in zip(ordered, ordered[1:])):
        raise ValueError("解说与原声的实际顺序偏离了先写好的故事")
    return {"story_units": len(story["units"]), "narration_seconds": sum(float(row["audio_duration"]) for row in measured_rows)}
