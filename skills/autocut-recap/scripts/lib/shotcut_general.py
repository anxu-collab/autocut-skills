"""Shotcut 八轨导出入口，使用预处理后的画面与分轨音频。

使用：python step5_draft/shotcut_general.py <条目目录> <新mlt> <fps> <宽> <高>
优先从 timeline_map.json["files"] 读取显式素材路径，缺失时兼容同目录默认布局；
不替代正式渲染和验收。
"""
import json
import sys
import xml.etree.ElementTree as E
from fractions import Fraction
from pathlib import Path


def _resolve_media(base: Path, files_map: dict, key: str, fallback_rel: str) -> Path:
    raw = files_map.get(key) if isinstance(files_map, dict) else None
    if raw:
        cand = Path(str(raw))
        if not cand.is_absolute():
            cand = base / cand
        if cand.is_file():
            return cand
    return base / fallback_rel


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    if len(args) < 5:
        raise SystemExit("用法: shotcut_general.py <条目目录> <新mlt> <fps> <宽> <高>")
    p = Path(args[0]).resolve()
    output = Path(args[1]).resolve()
    if output.exists():
        raise SystemExit("输出文件已存在，拒绝覆盖")
    m = json.loads((p / "timeline/timeline_map.json").read_text(encoding="utf8"))
    a = json.loads((p / "timeline/track_assignments.json").read_text(encoding="utf8"))
    speed = float(m["speed"])
    fps = Fraction(args[2]).limit_denominator(1001)
    width = int(args[3])
    height = int(args[4])
    if not 0.5 <= speed <= 2 or fps <= 0 or width <= 0 or height <= 0:
        raise SystemExit("无效视频参数")
    files_map = m.get("files") or {}
    pic_path = _resolve_media(p, files_map, "picture", "picture.mp4")
    voc_path = _resolve_media(p, files_map, "shotcut_vocals", "audio/shotcut_vocals.wav")
    bg_path = _resolve_media(p, files_map, "shotcut_background", "audio/shotcut_background.wav")
    for f in (pic_path, voc_path, bg_path):
        if not f.is_file():
            raise SystemExit("缺少素材：" + str(f))
    root = E.Element("mlt", {"LC_NUMERIC": "C", "version": "7.41.0",
                             "title": "Shotcut version 26.9.27", "producer": "main_bin"})
    E.SubElement(root, "profile", {
        "description": "Shotcut", "width": str(width), "height": str(height),
        "progressive": "1", "sample_aspect_num": "1", "sample_aspect_den": "1",
        "display_aspect_num": str(width), "display_aspect_den": str(height),
        "frame_rate_num": str(fps.numerator), "frame_rate_den": str(fps.denominator),
        "colorspace": "709",
    })

    def prop(x, n, v):
        E.SubElement(x, "property", name=n).text = str(v)

    def frames(s):
        return round(float(s) * fps)

    def tc(f):
        ms = round(max(0, f) * 1000 / float(fps))
        h, ms = divmod(ms, 3600000)
        mi, ms = divmod(ms, 60000)
        sec, ms = divmod(ms, 1000)
        return f"{h:02}:{mi:02}:{sec:02}.{ms:03}"

    black = E.SubElement(root, "producer", id="black")
    prop(black, "resource", "0")
    prop(black, "mlt_service", "color")
    bg = E.SubElement(root, "playlist", id="background")
    E.SubElement(bg, "entry", {"producer": "black", "in": tc(0),
                               "out": tc(frames(m["total_target_sec"]) - 1)})

    def chain(cid, path, video):
        x = E.SubElement(root, "chain", id=cid)
        prop(x, "resource", str(path).replace("\\", "/"))
        prop(x, "mlt_service", "avformat-novalidate")
        prop(x, "seekable", 1)
        prop(x, "video_index", 0 if video else -1)
        prop(x, "audio_index", -1 if video else 0)
        prop(x, "shotcut:caption", path.name)

    chain("picture", pic_path, True)
    chain("vocals", voc_path, False)
    chain("ambient", bg_path, False)
    b = E.SubElement(root, "playlist", id="main_bin")
    prop(b, "xml_retain", 1)
    for media_id in ("picture", "vocals", "ambient"):
        E.SubElement(b, "entry", {"producer": media_id, "in": tc(0),
                                  "out": tc(frames(m["total_target_sec"]) - 1)})
    tracks = [
        ("picture", "video"),
        ("subtitle_protagonist_hidden", "video"),
        ("subtitle_supporting_hidden", "video"),
        ("subtitle_auxiliary_hidden", "video"),
        ("original_background", "audio"),
        ("dialogue_protagonist", "audio"),
        ("dialogue_supporting", "audio"),
        ("dialogue_auxiliary", "audio"),
    ]
    rows = {n: [] for n, _ in tracks}
    for seg in m["segments"]:
        s = frames(seg["target_start_sec"])
        e = frames(seg["target_end_sec"])
        rows["picture"].append((s, e, "picture", s))
        rows["original_background"].append((s, e, "ambient", s))
    for x in a["intervals"]:
        s = frames(x["start_ms"] / (1000 * speed))
        e = frames(x["end_ms"] / (1000 * speed))
        if e > s:
            rows[x["track"]].append((s, e, "vocals", s))
    for c in m["cues"]:
        s = frames(c["target_start_sec"])
        e = frames(c["target_end_sec"])
        if e <= s:
            continue
        cid = "text" + str(c["index"])
        pr = E.SubElement(root, "producer", id=cid)
        prop(pr, "resource", "#00000000")
        prop(pr, "mlt_service", "color")
        prop(pr, "mlt_image_format", "rgba")
        prop(pr, "shotcut:caption", c["text"])
        fl = E.SubElement(pr, "filter")
        prop(fl, "mlt_service", "dynamictext")
        prop(fl, "shotcut:filter", "dynamicText")
        prop(fl, "argument", c["text"])
        prop(fl, "geometry", f"0 {int(height * 0.75)} {width} {int(height * 0.1)} 1")
        prop(fl, "opacity", "0")
        prop(fl, "family", "Microsoft YaHei")
        prop(fl, "size", 48)
        prop(fl, "fgcolour", "#ffffffff")
        rows[c["track"]].append((s, e, cid, 0))
    for i, (name, kind) in enumerate(tracks):
        pl = E.SubElement(root, "playlist", id="track" + str(i))
        prop(pl, "shotcut:" + kind, 1)
        prop(pl, "shotcut:name", name)
        cursor = 0
        for s, e, cid, src in sorted(rows[name]):
            if s < cursor:
                src += cursor - s
                s = cursor
            if e <= s:
                continue
            if s > cursor:
                E.SubElement(pl, "blank", length=tc(s - cursor))
            E.SubElement(pl, "entry", {"producer": cid, "in": tc(src), "out": tc(src + e - s - 1)})
            cursor = e
    tr = E.SubElement(root, "tractor", {"id": "tractor0", "in": tc(0),
                                        "out": tc(frames(m["total_target_sec"]) - 1)})
    prop(tr, "shotcut", 1)
    prop(tr, "shotcut:projectAudioChannels", 2)
    E.SubElement(tr, "track", producer="background")
    for i, (name, kind) in enumerate(tracks):
        E.SubElement(tr, "track", {"producer": "track" + str(i),
                                   "hide": "audio" if kind == "video" else "video"})
        mix = E.SubElement(tr, "transition")
        prop(mix, "a_track", 0)
        prop(mix, "b_track", i + 1)
        prop(mix, "mlt_service", "mix")
        prop(mix, "always_active", 1)
        prop(mix, "sum", 1)
        if kind == "video":
            t = E.SubElement(tr, "transition")
            prop(t, "a_track", 0 if i == 0 else 1)
            prop(t, "b_track", i + 1)
            prop(t, "mlt_service", "frei0r.cairoblend")
            prop(t, "disable", 1 if i == 0 else 0)
    E.ElementTree(root).write(output, encoding="utf-8", xml_declaration=True)
    print(output)
    print({k: len(v) for k, v in rows.items()})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
