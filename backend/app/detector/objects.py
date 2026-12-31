"""Local object detectors on ONNX Runtime, shared by every camera.

For each object a rule names, in this order:
    a model trained on this site and passed by the gate   (app/learning/train.py)
    YOLO26, for everyday objects it already knows         (COCO)
    YOLOE, for anything else by name                      (open vocabulary)

The first use of a model downloads and exports it, which takes a while, so that
happens in the background. Until it is ready `ready()` says no and the rule is
left to the cloud model - a rule is never silently unchecked.
"""
import hashlib
import logging
import os
import shutil
import threading
import time
from pathlib import Path

import numpy as np

from app.detector import config
from app.detector.engine import Detection, phrase
from app.learning import registry, safety

logger = logging.getLogger(__name__)

ONNX_DIR = registry.MODELS_DIR / "onnx"
RETRY_SECONDS = 600.0

COCO_ALIASES = {"phone": "cell phone", "mobile_phone": "cell phone", "cellphone": "cell phone",
                "bike": "bicycle", "motorbike": "motorcycle"}
COCO = {
    "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck", "boat", "bench",
    "bird", "cat", "dog", "horse", "sheep", "cow", "backpack", "umbrella", "handbag",
    "suitcase", "bottle", "cup", "fork", "knife", "spoon", "bowl", "chair", "couch", "bed",
    "dining table", "toilet", "tv", "laptop", "mouse", "remote", "keyboard", "cell phone",
    "microwave", "oven", "sink", "refrigerator", "book", "clock", "vase", "scissors",
}


def coco_name(name: str) -> str | None:
    word = COCO_ALIASES.get(name, phrase(name))
    return word if word in COCO else None


class _Loaded:
    def __init__(self, path: Path, wanted: dict[str, str], trusted: bool):
        from ultralytics import YOLO
        task = "segment" if "seg" in path.name else "detect"
        self.model = YOLO(str(path), task=task)
        self.wanted = wanted            # the model's class name -> the rule's object name
        self.trusted = trusted
        self.lock = threading.Lock()

    def detect(self, frame: np.ndarray, conf: float | None = None) -> list[Detection]:
        with self.lock:
            result = self.model.predict(frame, imgsz=config.OBJECT_IMGSZ,
                                        conf=conf or config.OBJECT_CONF,
                                        verbose=False)[0]
        if result.boxes is None:
            return []
        out = []
        for box, score, cls in zip(result.boxes.xyxy.cpu().numpy(),
                                   result.boxes.conf.cpu().numpy(),
                                   result.boxes.cls.cpu().numpy()):
            name = self.wanted.get(result.names[int(cls)])
            if name:
                out.append(Detection(name, tuple(float(v) for v in box), float(score),
                                     self.trusted))
        return out


class ObjectDetectors:
    def __init__(self):
        self._models: dict[tuple, _Loaded] = {}
        self._loading: set[tuple] = set()
        self._failed: dict[tuple, float] = {}
        self._lock = threading.Lock()
        self._build_lock = threading.Lock()         # one export at a time

    def _keys(self, names) -> list[tuple]:
        """Which models are needed for these objects, as cache keys."""
        keys: list[tuple] = []
        coco, open_vocab = [], []
        for name in sorted(names):
            trained = registry.active(safety.canonical(name))
            if trained is not None:
                keys.append(("trained", name, str(trained)))
            elif coco_name(name):
                coco.append(name)
            else:
                open_vocab.append(name)
        if coco:
            keys.append(("coco", tuple(coco)))
        if open_vocab:
            keys.append(("open", tuple(open_vocab)))
        return keys

    def ready(self, names) -> bool:
        """True when every object can be looked for now; starts loading if not."""
        ok = True
        for key in self._keys(names):
            with self._lock:
                if key in self._models:
                    continue
                ok = False
                if key in self._loading or time.time() - self._failed.get(key, 0) < RETRY_SECONDS:
                    continue
                self._loading.add(key)
            threading.Thread(target=self._load, args=(key,), daemon=True,
                             name="detector-load").start()
        return ok

    def detect(self, frame: np.ndarray, names) -> list[Detection]:
        out: list[Detection] = []
        for key in self._keys(names):
            model = self._models.get(key)
            if model is not None:
                out.extend(model.detect(frame))
        return out

    def _load(self, key: tuple) -> None:
        try:
            with self._build_lock:
                model = self._build(key)
            with self._lock:
                self._models[key] = model
                self._failed.pop(key, None)
            logger.info("[objects] ready: %s", key[1])
        except Exception:
            logger.exception("[objects] could not prepare a detector for %s; those rules "
                             "stay with the cloud model", key[1])
            with self._lock:
                self._failed[key] = time.time()
        finally:
            with self._lock:
                self._loading.discard(key)

    def _build(self, key: tuple) -> _Loaded:
        os.environ.setdefault("YOLO_AUTOINSTALL", "False")
        from ultralytics import settings
        settings.update({"weights_dir": str(registry.MODELS_DIR)})   # downloads are kept
        ONNX_DIR.mkdir(parents=True, exist_ok=True)

        kind = key[0]
        if kind == "trained":
            # a trained model has one class, named after the object
            return _Loaded(Path(key[2]), {safety.canonical(key[1]): key[1]}, trusted=True)

        if kind == "coco":
            path = ONNX_DIR / f"{Path(config.COCO_MODEL).stem}-{config.OBJECT_IMGSZ}.onnx"
            if not path.exists():
                from ultralytics import YOLO
                weights = registry.MODELS_DIR / config.COCO_MODEL
                exported = YOLO(str(weights)).export(format="onnx", imgsz=config.OBJECT_IMGSZ)
                shutil.move(exported, path)
            return _Loaded(path, {coco_name(n): n for n in key[1]}, trusted=True)

        phrases = [phrase(n) for n in key[1]]
        stem = Path(config.OPEN_MODEL).stem
        digest = hashlib.sha1("|".join(phrases).encode()).hexdigest()[:10]
        path = ONNX_DIR / f"{stem}-{digest}-{config.OBJECT_IMGSZ}.onnx"
        if not path.exists():
            from ultralytics import YOLOE
            model = YOLOE(str(registry.MODELS_DIR / config.OPEN_MODEL))
            model.set_classes(phrases)
            exported = model.export(format="onnx", imgsz=config.OBJECT_IMGSZ)
            shutil.move(exported, path)
        return _Loaded(path, dict(zip(phrases, key[1])), trusted=False)


detectors = ObjectDetectors()
