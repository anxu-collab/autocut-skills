"""Deterministic, face-aware portrait framing for every selected recap clip."""

import json
from pathlib import Path


FRAMING_VERSION = "face-aware-portrait-v1"


def _even(value):
    return max(2, int(value) // 2 * 2)


def _face_center(capture, detector, seconds):
    import cv2

    capture.set(cv2.CAP_PROP_POS_MSEC, max(0.0, seconds) * 1000.0)
    ok, frame = capture.read()
    if not ok:
        return None
    height, width = frame.shape[:2]
    shrink = min(1.0, 640.0 / width)
    small = cv2.resize(frame, None, fx=shrink, fy=shrink) if shrink < 1 else frame
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    faces = detector.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=5,
                                      minSize=(24, 24))
    if len(faces) == 0:
        return None
    # Keep the group in frame when several people share a shot.
    left = min(x for x, y, w, h in faces)
    right = max(x + w for x, y, w, h in faces)
    top = min(y for x, y, w, h in faces)
    bottom = max(y + h for x, y, w, h in faces)
    return ((left + right) / (2 * shrink), (top + bottom) / (2 * shrink))


def framing_for_clips(clips, canvas_width, canvas_height, work_dir):
    """Return one stable crop per clip and write its detection evidence.

    Missing OpenCV or its face cascade is a hard setup error. A shot with no visible
    face receives an explicit centre decision; detection is never silently claimed.
    """
    import cv2

    cascade = Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml"
    detector = cv2.CascadeClassifier(str(cascade))
    if detector.empty():
        raise RuntimeError(f"逐镜头竖屏构图需要 OpenCV 人脸检测器：{cascade}")
    captures = {}
    decisions = []
    filters = []
    try:
        for clip in clips:
            path = clip["source_path"]
            if path not in captures:
                captures[path] = cv2.VideoCapture(path)
            capture = captures[path]
            if not capture.isOpened():
                raise RuntimeError(f"逐镜头竖屏构图无法读取片源：{path}")
            width = int(capture.get(cv2.CAP_PROP_FRAME_WIDTH))
            height = int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT))
            if width < 2 or height < 2:
                raise RuntimeError(f"逐镜头竖屏构图无法读取画面尺寸：{path}")
            ratio = canvas_width / canvas_height
            crop_width = _even(min(width, height * ratio))
            crop_height = _even(min(height, width / ratio))
            start = float(clip["source_start"])
            end = float(clip["source_end"])
            times = (start + min(.3, (end-start)/4), (start+end)/2,
                     max(start, end-min(.3, (end-start)/4)))
            centers = [point for t in times if (point := _face_center(capture, detector, t))]
            if centers:
                cx = sum(point[0] for point in centers) / len(centers)
                cy = sum(point[1] for point in centers) / len(centers)
                reason = "face_group"
            else:
                cx, cy = width / 2, height / 2
                reason = "center_no_face"
            x = _even(max(0, min(width-crop_width, cx-crop_width/2)))
            y = _even(max(0, min(height-crop_height, cy-crop_height/2)))
            x = min(x, max(0, (width-crop_width)//2*2))
            y = min(y, max(0, (height-crop_height)//2*2))
            filters.append(
                f"crop={crop_width}:{crop_height}:{x}:{y},"
                f"scale={canvas_width}:{canvas_height},setsar=1,"
            )
            decisions.append({"clip_id": clip["clip_id"], "source_path": path,
                              "source_start": start, "source_end": end,
                              "crop": [x, y, crop_width, crop_height],
                              "reason": reason, "face_samples": len(centers)})
    finally:
        for capture in captures.values():
            capture.release()
    Path(work_dir, "portrait_framing.json").write_text(
        json.dumps({"version": FRAMING_VERSION, "decisions": decisions},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    return filters
