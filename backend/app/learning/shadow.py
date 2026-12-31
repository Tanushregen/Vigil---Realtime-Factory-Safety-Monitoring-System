"""A new model runs silently beside the one in use. It never raises an alert.

What the two see differently is counted, for the person who decides whether to
switch.
"""
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from app.detector import config
from app.learning import dataset, registry

logger = logging.getLogger(__name__)

_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vigil-shadow")
_lock = threading.Lock()
_models: dict[str, object] = {}
_busy = False
_last: dict[int, float] = {}


def _path():
    return dataset.SAMPLES.parent / "shadow.json"


def stats() -> dict:
    try:
        return json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def record(name: str, model: str, current: int, candidate: int) -> None:
    with _lock:
        data = stats()
        row = data.get(name)
        if not row or row.get("model") != model:        # a newer candidate starts afresh
            row = data[name] = {"model": model, "frames": 0, "same": 0,
                                "more": 0, "fewer": 0}
        row["frames"] += 1
        row["same" if candidate == current else "more" if candidate > current else "fewer"] += 1
        _path().parent.mkdir(parents=True, exist_ok=True)
        _path().write_text(json.dumps(data), encoding="utf-8")


def observe(camera_id: int, frame, people) -> None:
    """Called by the detector worker with every frame; does real work now and then."""
    global _busy
    now = time.time()
    if _busy or not people or now - _last.get(camera_id, 0) < config.SHADOW_SECONDS:
        return
    _last[camera_id] = now
    waiting = registry.candidates()
    if not waiting:
        return
    _busy = True
    _pool.submit(_run, frame.copy(), waiting)


def _run(frame, waiting: dict) -> None:
    global _busy
    try:
        from app.detector.objects import _Loaded, detectors
        for name, entry in waiting.items():
            if not detectors.ready([name]):
                continue
            model = entry["model"]
            if model not in _models:
                _models[model] = _Loaded(registry.MODELS_DIR / model, {name: name}, True)
            count = lambda found: sum(1 for d in found if d.score >= config.CODE_MIN_SCORE)
            record(name, model, count(detectors.detect(frame, [name])),
                   count(_models[model].detect(frame)))
    except Exception:
        logger.exception("[shadow] could not compare a new model")
    finally:
        _busy = False
