"""Frames kept for labelling and training.

    backend/data/learning/samples/<id>.jpg   the picture
                                   <id>.json  camera, rule, proposed and corrected boxes

Kept on this machine only. A frame is saved when an alert is raised for a rule
that names an object, and now and then without an alert, so that what was missed
can be labelled too. Boxes are fractions of the picture: [x1, y1, x2, y2].
"""
import json
import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path

import cv2

from app.detector import config

logger = logging.getLogger(__name__)

SAMPLES = Path(__file__).resolve().parents[2] / "data" / "learning" / "samples"
_ID = re.compile(r"^[0-9a-f]{12}$")
_lock = threading.Lock()


def _paths(sample_id: str) -> tuple[Path, Path]:
    if not _ID.match(sample_id or ""):
        raise KeyError(sample_id)
    return SAMPLES / f"{sample_id}.jpg", SAMPLES / f"{sample_id}.json"


def _write(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


def save(frame, camera_id: int, rule_id: int | None, objects, detections=(),
         reason: str = "alert") -> str | None:
    """Keep this frame. Never raises: a full disk must not cost an alert."""
    if not config.COLLECT_SAMPLES or not objects:
        return None
    try:
        with _lock:
            SAMPLES.mkdir(parents=True, exist_ok=True)
            _trim()
            sample_id = uuid.uuid4().hex[:12]
            image, meta = _paths(sample_id)
            height, width = frame.shape[:2]
            if not cv2.imwrite(str(image), frame, [cv2.IMWRITE_JPEG_QUALITY, 90]):
                return None
            _write(meta, {
                "id": sample_id, "camera_id": camera_id, "rule_id": rule_id,
                "created": time.time(), "reason": reason, "objects": sorted(objects),
                "proposed": [{"object": d.name, "score": round(d.score, 3),
                              "box": [d.box[0] / width, d.box[1] / height,
                                      d.box[2] / width, d.box[3] / height]}
                             for d in detections],
                "labels": None,             # None = not looked at; [] = nothing there
            })
        return sample_id
    except Exception:
        logger.exception("[learning] could not keep a sample frame")
        return None


def _trim() -> None:
    """Stay under MAX_SAMPLES by dropping the oldest frames nobody has labelled."""
    metas = sorted(SAMPLES.glob("*.json"), key=lambda p: p.stat().st_mtime)
    excess = len(metas) - config.MAX_SAMPLES + 1
    for meta in metas:
        if excess <= 0:
            break
        data = _read(meta)
        if data is None or data.get("labels") is None:
            delete(meta.stem)
            excess -= 1


def _read(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def all_samples() -> list[dict]:
    if not SAMPLES.is_dir():
        return []
    rows = [d for d in (_read(p) for p in SAMPLES.glob("*.json")) if d]
    return sorted(rows, key=lambda d: d.get("created", 0), reverse=True)


def get(sample_id: str) -> dict:
    _, meta = _paths(sample_id)
    data = _read(meta)
    if data is None:
        raise KeyError(sample_id)
    return data


def image_path(sample_id: str) -> Path:
    image, _ = _paths(sample_id)
    if not image.exists():
        raise KeyError(sample_id)
    return image


def set_labels(sample_id: str, labels: list[dict] | None, objects) -> dict:
    """`objects`: every object the person looked for, so that a picture with no
    box for one of them counts as an example without it."""
    with _lock:
        data = get(sample_id)
        data["labels"] = labels
        data["objects"] = sorted(set(data.get("objects") or []) | set(objects)
                                 | {b["object"] for b in labels or []})
        _write(_paths(sample_id)[1], data)
    return data


def delete(sample_id: str) -> None:
    for path in _paths(sample_id):
        path.unlink(missing_ok=True)


def delete_camera(camera_id: int) -> None:
    for row in all_samples():
        if row.get("camera_id") == camera_id:
            delete(row["id"])
