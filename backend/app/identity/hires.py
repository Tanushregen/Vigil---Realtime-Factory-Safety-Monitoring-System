"""Sharper frames for face recognition: the main stream of DVR/NVR cameras.

Everything else runs on the low-resolution sub-stream, where faces are often too
small to compare. The main stream is read only while people are in view and is
closed again after IDLE seconds. A camera added by hand has a single address,
so there is nothing sharper to read.
"""
import logging
import threading
import time
from collections import deque

import cv2

from app.crypto import decrypt_password
from app.db import Camera, SessionLocal
from app.detector import config
from app.go2rtc import GO2RTC_RTSP, register_stream
from app.rtsp import build_urls

logger = logging.getLogger(__name__)

IDLE = 30.0             # seconds without anyone asking before the stream is closed
STEP = 0.25             # seconds between kept frames
KEEP = 6                # ... so about 1.5 s of them
MAX_APART = 0.6         # a main-stream frame further in time than this is another moment
RETRY = 60.0


def stream_name(camera_id: int) -> str:
    return f"cam{camera_id}_main"


def main_source(camera_id: int) -> str | None:
    """The camera's main stream address (holds a password: never log it)."""
    db = SessionLocal()
    try:
        camera = db.get(Camera, camera_id)
        if camera is None or camera.dvr is None:
            return None
        dvr = camera.dvr
        return build_urls(brand=dvr.brand.lower().strip(), ip=dvr.ip, port=dvr.port,
                          user=dvr.username, pwd=decrypt_password(dvr.password_encrypted),
                          ch=camera.channel)[0]
    finally:
        db.close()


class _Reader(threading.Thread):
    def __init__(self, camera_id: int):
        super().__init__(daemon=True, name=f"main-stream-cam{camera_id}")
        self.camera_id = camera_id
        self.wanted_at = time.time()
        self.frames: deque = deque(maxlen=KEEP)

    def run(self) -> None:
        capture = None
        try:
            source = main_source(self.camera_id)
            if source is None:
                _failed[self.camera_id] = time.time()
                return
            register_stream(stream_name(self.camera_id), source)
            capture = cv2.VideoCapture(f"{GO2RTC_RTSP}/{stream_name(self.camera_id)}",
                                       cv2.CAP_FFMPEG)
            kept = 0.0
            while time.time() - self.wanted_at < IDLE:
                if not capture.grab():
                    _failed[self.camera_id] = time.time()
                    logger.warning("[identity] cam%s: cannot read the main stream; faces are "
                                   "taken from the sub-stream", self.camera_id)
                    break
                if time.time() - kept < STEP:
                    continue
                ok, frame = capture.retrieve()
                if ok:
                    kept = time.time()
                    self.frames.append((kept, frame))
        except Exception as e:
            _failed[self.camera_id] = time.time()
            logger.warning("[identity] cam%s: main stream unavailable (%s)",
                           self.camera_id, type(e).__name__)
        finally:
            if capture is not None:
                capture.release()
            self.frames.clear()


_readers: dict[int, _Reader] = {}
_failed: dict[int, float] = {}
_lock = threading.Lock()


def frame_for(camera_id: int, ts: float):
    """The main-stream frame nearest to ts, or None. Asking keeps the stream open."""
    if not config.FACE_MAIN_STREAM:
        return None
    with _lock:
        reader = _readers.get(camera_id)
        if reader is None or not reader.is_alive():
            if time.time() - _failed.get(camera_id, 0.0) < RETRY:
                return None
            reader = _readers[camera_id] = _Reader(camera_id)
            reader.start()
        reader.wanted_at = time.time()
        frames = list(reader.frames)
    if not frames:
        return None
    at, frame = min(frames, key=lambda item: abs(item[0] - ts))
    return frame if abs(at - ts) <= MAX_APART else None


def stop(camera_id: int) -> None:
    with _lock:
        reader = _readers.pop(camera_id, None)
        _failed.pop(camera_id, None)
    if reader is not None:
        reader.wanted_at = 0.0
