"""The three local models, downloaded into backend/models/identity on first use.

YuNet finds faces, SFace turns a face into numbers (both from OpenCV's model
zoo). OSNet turns a whole person (clothes, build) into numbers; its published
PyTorch weights are exported to ONNX once. Loading happens in the background:
ready() says no until everything is there.
"""
import hashlib
import logging
import threading
import time
from pathlib import Path

import cv2
import httpx
import numpy as np

from app.learning import registry

logger = logging.getLogger(__name__)

MODEL_DIR = registry.MODELS_DIR / "identity"
RETRY_SECONDS = 600.0
_HF = "https://huggingface.co/{}/resolve/main/{}"
# file name -> (download address, sha256): a changed or cut-off download is refused
FILES = {
    "face_detection_yunet_2023mar.onnx": (
        _HF.format("opencv/face_detection_yunet", "face_detection_yunet_2023mar.onnx"),
        "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4"),
    "face_recognition_sface_2021dec.onnx": (
        _HF.format("opencv/face_recognition_sface", "face_recognition_sface_2021dec.onnx"),
        "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79"),
    "osnet_ain_x1_0_msmt17.pth": (
        _HF.format("kaiyangzhou/osnet",
                   "osnet_ain_x1_0_msmt17_256x128_amsgrad_ep50_lr0.0015_coslr_b64_fb10_"
                   "softmax_labsmth_flip_jitter.pth"),
        "8a07e8da38946f7cee37f4561617bf8b6d2fe8f3a4027852893ea092e46d919f"),
}
OSNET_ONNX = "osnet_ain_x1_0_msmt17.onnx"
_MEAN = np.array([0.485, 0.456, 0.406], np.float32)
_STD = np.array([0.229, 0.224, 0.225], np.float32)


def _unit(vector: np.ndarray) -> np.ndarray:
    vector = np.asarray(vector, np.float32).reshape(-1)
    return vector / max(float(np.linalg.norm(vector)), 1e-9)


def fetch(name: str) -> Path:
    path = MODEL_DIR / name
    url, digest = FILES[name]
    if path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() == digest:
        return path
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(path.suffix + ".part")
    seen = hashlib.sha256()
    logger.info("[identity] downloading %s", name)
    with httpx.stream("GET", url, follow_redirects=True, timeout=120.0) as response:
        response.raise_for_status()
        with part.open("wb") as out:
            for chunk in response.iter_bytes():
                seen.update(chunk)
                out.write(chunk)
    if seen.hexdigest() != digest:
        part.unlink(missing_ok=True)
        raise ValueError(f"{name}: the download does not match the expected file")
    part.replace(path)
    return path


def _export_osnet() -> Path:
    path = MODEL_DIR / OSNET_ONNX
    if path.exists():
        return path
    import torch

    from app.identity.osnet_arch import osnet_ain_x1_0

    # An old-format file that the weights_only loader cannot read. fetch() accepts only the
    # pinned sha256, and that file references nothing but OrderedDict and tensor types.
    weights = torch.load(fetch("osnet_ain_x1_0_msmt17.pth"), map_location="cpu",
                         weights_only=False)
    weights = weights.get("state_dict", weights)
    weights = {k.removeprefix("module."): v for k, v in weights.items()
               if not k.removeprefix("module.").startswith("classifier.")}
    model = osnet_ain_x1_0()
    missing, unexpected = model.load_state_dict(weights, strict=False)
    if unexpected or any(not k.startswith("classifier.") for k in missing):
        raise ValueError("OSNet weights do not fit the network")
    part = path.with_suffix(".part")
    torch.onnx.export(model.eval(), torch.zeros(1, 3, 256, 128), str(part),
                      input_names=["image"], output_names=["features"],
                      opset_version=17, dynamo=False)
    part.replace(path)
    return path


def _providers(onnxruntime) -> list[str]:
    """OSNet is the slow model: use the GPU when this machine has one."""
    if "CUDAExecutionProvider" not in onnxruntime.get_available_providers():
        return ["CPUExecutionProvider"]
    if hasattr(onnxruntime, "preload_dlls"):
        onnxruntime.preload_dlls()
    return ["CUDAExecutionProvider", "CPUExecutionProvider"]


class Models:
    def __init__(self):
        self._lock = threading.Lock()               # the OpenCV models are not thread-safe
        self._state = threading.Lock()
        self._loaded = False
        self._loading = False
        self._failed_at = 0.0

    def ready(self) -> bool:
        """True when faces and people can be compared; starts loading if not."""
        with self._state:
            if self._loaded:
                return True
            if not self._loading and time.time() - self._failed_at >= RETRY_SECONDS:
                self._loading = True
                threading.Thread(target=self.load, daemon=True, name="identity-load").start()
        return False

    def load(self) -> None:
        try:
            import onnxruntime

            detector = cv2.FaceDetectorYN.create(
                str(fetch("face_detection_yunet_2023mar.onnx")), "", (320, 320), 0.8)
            recogniser = cv2.FaceRecognizerSF.create(
                str(fetch("face_recognition_sface_2021dec.onnx")), "")
            options = onnxruntime.SessionOptions()
            options.intra_op_num_threads = 2
            body = onnxruntime.InferenceSession(str(_export_osnet()), options,
                                                providers=_providers(onnxruntime))
            self._detector, self._recogniser, self._body = detector, recogniser, body
            with self._state:
                self._loaded = True
            logger.info("[identity] face and re-identification models ready")
        except Exception:
            logger.exception("[identity] could not prepare the models; "
                             "people stay numbered by the tracker")
            with self._state:
                self._failed_at = time.time()
        finally:
            with self._state:
                self._loading = False

    def faces(self, image: np.ndarray) -> list[np.ndarray]:
        """Each face as YuNet's row: x, y, w, h, five landmarks, score."""
        h, w = image.shape[:2]
        with self._lock:
            self._detector.setInputSize((w, h))
            found = self._detector.detect(image)[1]
        return [] if found is None else list(found)

    def face_vector(self, image: np.ndarray, face: np.ndarray) -> np.ndarray:
        with self._lock:
            return _unit(self._recogniser.feature(self._recogniser.alignCrop(image, face)))

    def body_vector(self, crop: np.ndarray) -> np.ndarray:
        rgb = cv2.cvtColor(cv2.resize(crop, (128, 256)), cv2.COLOR_BGR2RGB)
        data = ((rgb.astype(np.float32) / 255.0 - _MEAN) / _STD).transpose(2, 0, 1)[None]
        return _unit(self._body.run(None, {"image": data})[0])


models = Models()
