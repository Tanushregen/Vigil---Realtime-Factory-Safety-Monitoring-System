"""Enrolled staff. Face numbers and thumbnails are encrypted in the database.

Only people an administrator adds here, with their consent recorded, are ever
named. The uploaded photo itself is not kept.
"""
import base64
import threading
from datetime import datetime

import cv2
import numpy as np

from app.crypto import fernet
from app.db import SessionLocal, StaffFace, StaffMember
from app.identity.models import models

MAX_PHOTO_BYTES = 10 * 1024 * 1024
MAX_PHOTOS = 10
ENROL_MIN_FACE = 80         # pixels wide
LOOKALIKE = 0.5             # a new photo this close to someone else is refused

_cache: dict | None = None
_lock = threading.Lock()


def _seal(data: bytes) -> str:
    return fernet.encrypt(data).decode()


def _open(text: str) -> bytes:
    return fernet.decrypt(text.encode())


def invalidate() -> None:
    global _cache
    with _lock:
        _cache = None


def gallery() -> dict[int, tuple[str, np.ndarray]]:
    """staff id -> (name, one face vector per photo). Only people with a photo."""
    global _cache
    with _lock:
        if _cache is None:
            db = SessionLocal()
            try:
                names = {m.id: m.name for m in db.query(StaffMember).all()}
                vectors: dict[int, list] = {}
                for face in db.query(StaffFace).all():
                    if face.staff_id in names:
                        vectors.setdefault(face.staff_id, []).append(
                            np.frombuffer(_open(face.vector), np.float32))
                _cache = {k: (names[k], np.stack(v)) for k, v in vectors.items()}
            finally:
                db.close()
        return _cache


def add_member(db, name: str, consent_by: str) -> StaffMember:
    member = StaffMember(name=name, consent_by=consent_by, consent_at=datetime.utcnow())
    db.add(member)
    db.commit()
    db.refresh(member)
    return member


def add_photo(db, member: StaffMember, data: bytes) -> StaffFace:
    """Raises ValueError with a sentence for the person uploading."""
    if len(data) > MAX_PHOTO_BYTES:
        raise ValueError("The photo is larger than 10 MB.")
    image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR) if data else None
    if image is None:
        raise ValueError("That file is not a picture this app can read (use JPG or PNG).")
    if db.query(StaffFace).filter(StaffFace.staff_id == member.id).count() >= MAX_PHOTOS:
        raise ValueError(f"{MAX_PHOTOS} photos is the most one person can have.")

    scale = 1000 / max(image.shape[:2])
    if scale < 1:
        image = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    faces = models.faces(image)
    if not faces:
        raise ValueError("No face found. Use a clear, front-facing photo.")
    if len(faces) > 1:
        raise ValueError("More than one face in the photo. Use a photo of one person.")
    x, y, w, h = (int(v) for v in faces[0][:4])
    if w < ENROL_MIN_FACE:
        raise ValueError("The face is too small. Use a closer photo.")

    vector = models.face_vector(image, faces[0])
    for other_id, (other_name, vectors) in gallery().items():
        if other_id != member.id and float(np.max(vectors @ vector)) >= LOOKALIKE:
            raise ValueError(f"This face looks like {other_name}, who is already enrolled.")

    crop = image[max(0, y):y + h, max(0, x):x + w]
    ok, jpeg = cv2.imencode(".jpg", cv2.resize(crop, (96, 96)))
    face = StaffFace(staff_id=member.id, vector=_seal(vector.astype(np.float32).tobytes()),
                     thumbnail=_seal(base64.b64encode(jpeg.tobytes())))
    db.add(face)
    db.commit()
    db.refresh(face)
    invalidate()
    return face


def thumbnail(face: StaffFace) -> bytes:
    return base64.b64decode(_open(face.thumbnail))


def remove_member(db, member: StaffMember) -> None:
    db.query(StaffFace).filter(StaffFace.staff_id == member.id).delete()
    db.delete(member)
    db.commit()
    invalidate()
