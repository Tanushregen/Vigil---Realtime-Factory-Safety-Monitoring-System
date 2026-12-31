"""Frames kept for labelling and training.

    backend/data/learning/samples/<id>.jpg   the picture
                                   <id>.json  camera, rule, proposed and corrected boxes

Kept on this machine only. A frame is saved when an alert is raised for a rule
that names an object, and now and then without an alert, so that what was missed
can be labelled too. Boxes are fractions of the picture: [x1, y1, x2, y2].
"""
import hashlib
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
from app.learning import safety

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
                "created": time.time(), "reason": reason,
                "objects": sorted({safety.canonical(o) for o in objects}),
                "proposed": [{"object": safety.canonical(d.name), "score": round(d.score, 3),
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
    # frames Claude has labelled are worth more than ones nobody has looked at
    metas.sort(key=lambda p: (_read(p) or {}).get("auto") is not None)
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
        if data.get("auto") and "audit" not in data and is_audit(sample_id) and labels is not None:
            data["audit"] = _compare(data["auto"], labels)
        data["labels"] = labels
        data["objects"] = sorted(set(data.get("objects") or []) | set(objects)
                                 | {b["object"] for b in labels or []})
        _write(_paths(sample_id)[1], data)
    return data


def is_audit(sample_id: str) -> bool:
    """One Claude-labelled frame in five is also labelled blind by a person."""
    return int(hashlib.sha1(f"audit{sample_id}".encode()).hexdigest(), 16) % 5 == 0


def set_auto(sample_id: str, labels: list[dict], objects) -> None:
    """Claude's suggestion. Kept apart from "labels", which only a person writes."""
    with _lock:
        data = get(sample_id)
        data["auto"] = {"labels": labels, "objects": sorted(objects)}
        _write(_paths(sample_id)[1], data)


def _overlap(a, b) -> float:
    w = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    h = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - w * h
    return w * h / union if union > 0 else 0.0


def _compare(auto: dict, labels: list[dict]) -> dict:
    """{item: did Claude and the person box the same things}, where either saw any."""
    out = {}
    for name in auto["objects"]:
        mine = [b["box"] for b in auto["labels"] if b["object"] == name]
        theirs = [b["box"] for b in labels if safety.canonical(b["object"]) == name]
        if not mine and not theirs:
            continue
        same = len(mine) == len(theirs)
        for box in theirs if same else []:
            match = max(mine, key=lambda m: _overlap(m, box))
            same = same and _overlap(match, box) >= 0.5
            if same:
                mine.remove(match)
        out[name] = same
    return out


def agreement() -> dict[str, tuple[int, int]]:
    """{item: (blind checks that agreed, blind checks)}"""
    out: dict[str, list] = {}
    for row in all_samples():
        for name, same in (row.get("audit") or {}).items():
            tally = out.setdefault(name, [0, 0])
            tally[0] += bool(same)
            tally[1] += 1
    return {n: (a, b) for n, (a, b) in out.items()}


def trusted() -> set[str]:
    """Items whose Claude labels people have checked often enough to train on."""
    return {n for n, (agreed, checks) in agreement().items()
            if checks >= config.MIN_AUDITS and agreed / checks >= config.MIN_AGREEMENT}


def delete(sample_id: str) -> None:
    for path in _paths(sample_id):
        path.unlink(missing_ok=True)


def delete_camera(camera_id: int) -> None:
    for row in all_samples():
        if row.get("camera_id") == camera_id:
            delete(row["id"])
