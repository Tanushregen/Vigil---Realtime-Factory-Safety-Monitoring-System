"""Industrial sites: "Person #n", the same number on every camera. No names.

A new track is compared with everyone seen recently, by face when one is large
enough and otherwise by clothes and build. If nobody fits, the person gets the
next number. What is kept (encrypted appearance numbers and a short clip per
camera) is deleted once a person has not been seen for TAG_KEEP_HOURS.
"""
import copy
import io
import logging
import os
import subprocess
import tempfile
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import cv2
import numpy as np

from app import site
from app.crypto import fernet
from app.db import PersonSighting, PersonTag, SessionLocal, ZoneVisit
from app.detector import config
from app.identity import hires
from app.identity.models import models
from app.identity.resolver import (BODY_KEEP, BODY_MARGIN, BODY_MIN_HEIGHT, BODY_SAME,
                                   FACE_MARGIN, FACE_NOT, FACE_SAME, FACE_SURE, LOOK_EVERY,
                                   MAX_PEOPLE, SETTLE, TRACK_KEEP, _overlap, body_look,
                                   face_look)

logger = logging.getLogger(__name__)

FACE_KEEP = 8
SWAP = 0.45                 # a followed track that suddenly looks this different ...
SWAP_READINGS = 3           # ... this many times running is now somebody else
SAVE_EVERY = 10.0
SIGHTING_GAP = 60.0         # back on the same camera within this: same sighting
PURGE_EVERY = 300.0
INTERVAL = 0.5              # seconds between readings per camera
CLIP_FRAMES = 12
CLIP_STEP = 0.25
CLIP_SIZE = (192, 384)


def enabled() -> bool:
    return site.site_type() == "industrial" and bool(config.PERSON_TAGS)


def _utc(ts: float) -> datetime:
    return datetime.utcfromtimestamp(ts)


def _ts(moment: datetime) -> float:
    return (moment - datetime(1970, 1, 1)).total_seconds()


def _pack(vectors) -> str | None:
    if not vectors:
        return None
    data = io.BytesIO()
    np.save(data, np.stack(list(vectors)).astype(np.float32), allow_pickle=False)
    return fernet.encrypt(data.getvalue()).decode()


def _unpack(text: str | None) -> list:
    if not text:
        return []
    return list(np.load(io.BytesIO(fernet.decrypt(text.encode())), allow_pickle=False))


class Tag:
    def __init__(self, no: int, looks=(), faces=(), last_seen: float = 0.0):
        self.no = no
        self.looks = deque(looks, maxlen=BODY_KEEP)
        self.faces = deque(faces, maxlen=FACE_KEEP)
        self.last_seen = last_seen
        self.saved_at = 0.0
        self.apart: set[int] = set()        # seen in one picture together: never the same

    def body(self, vector) -> float:
        if not self.looks:
            return -1.0
        scores = sorted((float(v @ vector) for v in self.looks), reverse=True)[:3]
        return sum(scores) / len(scores)

    def face(self, vector) -> float | None:
        return max(float(v @ vector) for v in self.faces) if self.faces else None


class Pending:
    """A track that has not been given a number yet."""

    def __init__(self):
        self.looks: list = []
        self.faces: list = []


class Registry:
    def __init__(self, engine=models):
        self.engine = engine
        self.lock = threading.RLock()
        self.clear()

    def clear(self) -> None:
        self.people: dict[int, Tag] = {}
        self.tracks: dict[tuple[int, int], int] = {}      # (camera, track) -> number
        self.pending: dict[tuple[int, int], Pending] = {}
        self.doubts: dict[tuple[int, int], int] = {}
        self.readings: dict[tuple[int, int], int] = {}
        self.seen: dict[tuple[int, int], float] = {}
        self.sightings: dict[tuple[int, int], list] = {}  # (number, camera) -> [row, last, saved]
        self._loaded = False
        self._purged_at = 0.0

    # ------------------------------------------------------------------ storage
    def _load(self) -> None:
        if self._loaded:
            return
        db = SessionLocal()
        try:
            for row in db.query(PersonTag).all():
                try:
                    self.people[row.id] = Tag(row.id, _unpack(row.looks),
                                              _unpack(row.faces), _ts(row.last_seen))
                except Exception:                       # the encryption key changed
                    logger.warning("[tags] could not read person %s", row.id)
            self._loaded = True
        finally:
            db.close()

    def _save(self, tag: Tag, now: float) -> None:
        tag.saved_at = now
        db = SessionLocal()
        try:
            db.query(PersonTag).filter(PersonTag.id == tag.no).update(
                {"looks": _pack(tag.looks), "faces": _pack(tag.faces), "last_seen": _utc(now)})
            db.commit()
        finally:
            db.close()

    def _create(self, pending: Pending, now: float) -> Tag:
        db = SessionLocal()
        try:
            row = PersonTag(first_seen=_utc(now), last_seen=_utc(now))
            db.add(row)
            db.commit()
            tag = Tag(row.id, pending.looks, pending.faces, now)
        finally:
            db.close()
        self.people[tag.no] = tag
        self._save(tag, now)
        return tag

    def purge(self, now: float | None = None, force: bool = False) -> None:
        """Forget people not seen for TAG_KEEP_HOURS, with their clips."""
        now = now or time.time()
        with self.lock:
            if not force and now - self._purged_at < PURGE_EVERY:
                return
            self._purged_at = now
            db = SessionLocal()
            try:
                cutoff = _utc(now) - timedelta(hours=max(1, config.TAG_KEEP_HOURS))
                gone = [r.id for r in db.query(PersonTag.id).filter(PersonTag.last_seen < cutoff)]
            finally:
                db.close()
            for no in gone:
                self.delete(no)

    def delete(self, no: int) -> None:
        with self.lock:
            db = SessionLocal()
            try:
                db.query(PersonSighting).filter(PersonSighting.tag_id == no).delete()
                db.query(PersonTag).filter(PersonTag.id == no).delete()
                db.commit()
            finally:
                db.close()
            self.people.pop(no, None)
            for track in [t for t, n in self.tracks.items() if n == no]:
                del self.tracks[track]
            for key in [k for k in self.sightings if k[0] == no]:
                del self.sightings[key]

    def _merge(self, old: Tag, into: Tag, now: float) -> None:
        """Two numbers turned out to be one person: the earlier number stays."""
        into.looks.extend(old.looks)
        into.faces.extend(old.faces)
        into.apart |= old.apart - {into.no}
        db = SessionLocal()
        try:
            db.query(PersonSighting).filter(PersonSighting.tag_id == old.no).update(
                {"tag_id": into.no})
            db.query(ZoneVisit).filter(ZoneVisit.person_no == old.no).update(
                {"person_no": into.no})
            db.query(PersonTag).filter(PersonTag.id == old.no).delete()
            db.commit()
        finally:
            db.close()
        self.people.pop(old.no, None)
        for track, no in list(self.tracks.items()):
            if no == old.no:
                self.tracks[track] = into.no
        for key in [k for k in self.sightings if k[0] == old.no]:
            del self.sightings[key]
        self._save(into, now)
        logger.info("[tags] person #%d is person #%d (same face)", old.no, into.no)

    # ------------------------------------------------------------------ one reading
    def resolve(self, camera_id: int, frame: np.ndarray, people: list,
                now: float | None = None, sharp: np.ndarray | None = None) -> dict:
        """-> {track id: person number, or None while not yet known}."""
        now = now or time.time()
        ready = self.engine.ready()
        with self.lock:
            self._load()
            self.purge(now)
            present = {(camera_id, p.track_id) for p in people}
            self._prune(present, now)
            if not ready:
                return {p.track_id: self.tracks.get((camera_id, p.track_id)) for p in people}

            # the ones without a number first, they need the time most
            ordered = sorted(people, key=lambda p: (camera_id, p.track_id) in self.tracks)
            for p in ordered[:MAX_PEOPLE]:
                track = (camera_id, p.track_id)
                if self.tracks.get(track) in self.people:
                    self._follow(track, frame, p, people, present, now, sharp)
                if self.tracks.get(track) not in self.people:
                    self.tracks.pop(track, None)
                    self._identify(track, frame, p, people, present, now, sharp)

            here = {self.tracks[t] for t in present if t in self.tracks}
            out = {}
            for p in people:
                no = self.tracks.get((camera_id, p.track_id))
                out[p.track_id] = no
                tag = self.people.get(no)
                if tag is None:
                    continue
                tag.apart |= here - {no}
                tag.last_seen = now
                if now - tag.saved_at >= SAVE_EVERY:
                    self._save(tag, now)
            return out

    def _taken(self, track, present) -> set:
        return {self.tracks[t] for t in present if t != track and t in self.tracks}

    def _by_face(self, vector, exclude: set):
        """(tag, score) of the one clear face match, or (None, 0)."""
        scores = sorted(((s, t.no) for t in self.people.values() if t.no not in exclude
                         and (s := t.face(vector)) is not None), reverse=True)
        if not scores or scores[0][0] < FACE_SAME:
            return None, 0.0
        if len(scores) > 1 and scores[0][0] - scores[1][0] < FACE_MARGIN:
            return None, 0.0
        return self.people[scores[0][1]], scores[0][0]

    def _follow(self, track, frame, p, people, present, now, sharp) -> None:
        tag = self.people[self.tracks[track]]
        self.readings[track] = self.readings.get(track, 0) + 1
        face = face_look(self.engine, frame, p, sharp)
        if face is not None:
            own = tag.face(face)
            other, score = self._by_face(face, self._taken(track, present) | tag.apart | {tag.no})
            if other is not None and score >= FACE_SURE and (own is None or own < FACE_SAME):
                if own is None:                         # first sight of this face: one person
                    first, second = sorted((tag, other), key=lambda t: t.no)
                    self._merge(second, first, now)
                    tag = first
                else:                                   # the tracker swapped people
                    self.tracks[track] = other.no
                    return
            elif own is not None and own < FACE_NOT:
                self._doubt(track)
                return
            tag.faces.append(face)
        if self.readings[track] % LOOK_EVERY:
            return
        look = body_look(self.engine, frame, p, people)
        if look is None:
            return
        own = tag.body(look) if tag.looks else 1.0
        if face is None and (own < SWAP or self._looks_like_other(tag, look, track, present, own)):
            self._doubt(track)
        else:
            self.doubts.pop(track, None)
            tag.looks.append(look)

    def _looks_like_other(self, tag, look, track, present, own: float) -> bool:
        """The tracker moved on to someone already known: their clothes must not be
        saved under this number."""
        if own >= BODY_SAME:
            return False
        taken = self._taken(track, present)
        return any(t.body(look) >= BODY_SAME for t in self.people.values()
                   if t is not tag and t.no not in taken)

    def _doubt(self, track) -> None:
        self.doubts[track] = self.doubts.get(track, 0) + 1
        if self.doubts[track] >= SWAP_READINGS:
            del self.tracks[track]
            self.doubts.pop(track, None)

    def _identify(self, track, frame, p, people, present, now, sharp) -> None:
        pending = self.pending.setdefault(track, Pending())
        look = body_look(self.engine, frame, p, people)
        face = face_look(self.engine, frame, p, sharp)
        if look is not None:
            pending.looks = (pending.looks + [look])[-BODY_KEEP:]
        if face is not None:
            pending.faces = (pending.faces + [face])[-FACE_KEEP:]
        taken = self._taken(track, present)

        match = None
        if face is not None:
            match, score = self._by_face(face, taken)
            if match is not None and score < FACE_SURE and len(pending.faces) < 2:
                return                                  # look once more
        if match is None:
            # a number without a single clear look could never be matched again
            if len(pending.looks) < SETTLE:
                return
            scores = []
            for tag in self.people.values():
                if tag.no in taken:
                    continue
                if any((s := tag.face(f)) is not None and s < FACE_NOT for f in pending.faces):
                    continue                            # same clothes, another face
                scores.append((sum(tag.body(v) for v in pending.looks) / len(pending.looks),
                               tag.no))
            scores.sort(reverse=True)
            if scores and scores[0][0] >= BODY_SAME:
                # when several numbers fit about equally, the earliest one is kept:
                # another new number would only add one more that fits
                match = self.people[min(no for score, no in scores
                                        if score >= BODY_SAME
                                        and scores[0][0] - score < BODY_MARGIN)]

        if match is None:
            match = self._create(pending, now)
        else:
            match.looks.extend(pending.looks)
            match.faces.extend(pending.faces)
            self._save(match, now)
        self.tracks[track] = match.no
        self.pending.pop(track, None)

    def _prune(self, present: set, now: float) -> None:
        self.seen.update(dict.fromkeys(present, now))
        for track in [t for t, at in self.seen.items() if now - at > TRACK_KEEP]:
            for table in (self.seen, self.tracks, self.pending, self.doubts, self.readings):
                table.pop(track, None)

    # ------------------------------------------------------------------ for the rest of the app
    def numbers(self, camera_id: int) -> dict[int, int]:
        """{track id: person number} for one camera."""
        with self.lock:
            return {t[1]: n for t, n in self.tracks.items() if t[0] == camera_id}

    def number(self, camera_id: int, track_id: int) -> int | None:
        with self.lock:
            return self.tracks.get((camera_id, track_id))

    def sighting(self, no: int, camera_id: int, now: float) -> tuple[int, bool]:
        """Notes that the person is on this camera. -> (sighting id, has a clip)."""
        with self.lock:
            key = (no, camera_id)
            state = self.sightings.get(key)
            db = SessionLocal()
            try:
                if state is None or now - state[1] > SIGHTING_GAP:
                    row = PersonSighting(tag_id=no, camera_id=camera_id,
                                         first_seen=_utc(now), last_seen=_utc(now))
                    db.add(row)
                    db.commit()
                    state = self.sightings[key] = [row.id, now, now, False]
                elif now - state[2] >= 5.0:
                    db.query(PersonSighting).filter(PersonSighting.id == state[0]).update(
                        {"last_seen": _utc(now)})
                    db.commit()
                    state[2] = now
                state[1] = now
                return state[0], state[3]
            finally:
                db.close()

    def set_clip(self, no: int, camera_id: int, mp4: bytes) -> None:
        with self.lock:
            state = self.sightings.get((no, camera_id))
            if state is None:
                return
            db = SessionLocal()
            try:
                db.query(PersonSighting).filter(PersonSighting.id == state[0]).update(
                    {"clip": fernet.encrypt(mp4).decode()})
                db.commit()
                state[3] = True
            finally:
                db.close()

    def forget_camera(self, camera_id: int) -> None:
        with self.lock:
            for table in (self.seen, self.tracks, self.pending, self.doubts, self.readings):
                for track in [t for t in table if t[0] == camera_id]:
                    del table[track]


registry = Registry()


# ---------------------------------------------------------------------- the camera side
_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vigil-tags")
_live: dict[int, dict] = {}
_live_lock = threading.Lock()


def _tile(crop: np.ndarray) -> np.ndarray:
    width, height = CLIP_SIZE
    scale = min(width / crop.shape[1], height / crop.shape[0])
    small = cv2.resize(crop, (max(1, int(crop.shape[1] * scale)), max(1, int(crop.shape[0] * scale))))
    tile = np.zeros((height, width, 3), np.uint8)
    top, left = (height - small.shape[0]) // 2, (width - small.shape[1]) // 2
    tile[top:top + small.shape[0], left:left + small.shape[1]] = small
    return tile


def encode_clip(frames: list) -> bytes | None:
    ffmpeg = os.getenv("FFMPEG_BIN", "ffmpeg")
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "person.mp4"
        command = [ffmpeg, "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24",
                   "-s", f"{CLIP_SIZE[0]}x{CLIP_SIZE[1]}", "-r", str(round(1 / CLIP_STEP)),
                   "-i", "-", "-c:v", "libx264", "-preset", "veryfast", "-threads", "1",
                   "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(path)]
        done = subprocess.run(command, input=b"".join(f.tobytes() for f in frames),
                              capture_output=True, timeout=30)
        if done.returncode != 0 or not path.exists():
            logger.warning("[tags] ffmpeg could not write a clip: %s", done.stderr[-200:])
            return None
        return path.read_bytes()


class TagMonitor:
    """One camera. submit() is called by the detector worker with every frame."""

    def __init__(self, camera_id: int, people_registry: Registry = registry):
        self.camera_id = camera_id
        self.registry = people_registry
        self._busy = False
        self._last = 0.0
        self._shots: dict[int, list] = {}           # track -> small pictures for its clip
        self._shot_at: dict[int, float] = {}

    def submit(self, ts: float, frame, people) -> None:
        if not enabled():
            clear(self.camera_id)
            return
        self._collect(ts, frame, people)
        if self._busy or ts - self._last < INTERVAL or not people:
            return
        self._busy = True
        self._last = ts
        sharp = hires.frame_for(self.camera_id, ts)        # never modified, so not copied
        # the tracker moves these boxes on with every frame: keep the ones that match
        # this picture, or someone else gets cut out of it
        _pool.submit(self._run, ts, frame.copy(), [copy.copy(p) for p in people], sharp)

    def _collect(self, ts, frame, people) -> None:
        h, w = frame.shape[:2]
        for p in people:
            shots = self._shots.setdefault(p.track_id, [])
            if len(shots) >= CLIP_FRAMES or ts - self._shot_at.get(p.track_id, 0) < CLIP_STEP:
                continue
            x1, y1 = max(0, int(p.box[0])), max(0, int(p.box[1]))
            x2, y2 = min(w, int(p.box[2])), min(h, int(p.box[3]))
            if (y2 - y1 < BODY_MIN_HEIGHT or x2 <= x1
                    or any(o is not p and _overlap(p.box, o.box) > 0.35 for o in people)):
                continue
            shots.append(_tile(frame[y1:y2, x1:x2]))
            self._shot_at[p.track_id] = ts
        here = {p.track_id for p in people}
        for track in [t for t, at in self._shot_at.items() if t not in here and ts - at > 30]:
            self._shots.pop(track, None)
            self._shot_at.pop(track, None)

    def _run(self, ts, frame, people, sharp) -> None:
        try:
            self.read(ts, frame, people, sharp)
        except Exception:
            logger.exception("[tags] cam%s: could not identify people", self.camera_id)
        finally:
            self._busy = False

    def read(self, ts: float, frame, people, sharp=None) -> None:
        numbers = self.registry.resolve(self.camera_id, frame, people, ts, sharp)
        rows = []
        for p in people:
            no = numbers.get(p.track_id)
            x1, y1, x2, y2 = (int(v) for v in p.box)
            cv2.rectangle(frame, (x1, y1), (x2, y2), (200, 120, 40), 2)
            _label(frame, f"Person #{no}" if no else "identifying", x1, y1)
            if not no:
                continue
            _, has_clip = self.registry.sighting(no, self.camera_id, ts)
            shots = self._shots.get(p.track_id, [])
            if not has_clip and len(shots) >= CLIP_FRAMES:
                mp4 = encode_clip(list(shots))
                if mp4:
                    self.registry.set_clip(no, self.camera_id, mp4)
            rows.append({"person": no})
        ok, jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
        if ok:
            with _live_lock:
                _live[self.camera_id] = {"at": ts, "people": rows, "jpeg": jpeg.tobytes()}

    def close(self) -> None:
        hires.stop(self.camera_id)
        self.registry.forget_camera(self.camera_id)
        clear(self.camera_id)


def _label(img, text: str, x: int, y: int) -> None:
    font, scale = cv2.FONT_HERSHEY_SIMPLEX, max(0.45, img.shape[1] / 2200)
    (tw, th), base = cv2.getTextSize(text, font, scale, 1)
    x = max(0, min(x, img.shape[1] - tw - 6))
    y = max(th + base + 4, y)
    cv2.rectangle(img, (x, y - th - base - 4), (x + tw + 6, y), (200, 120, 40), -1)
    cv2.putText(img, text, (x + 3, y - base - 1), font, scale, (255, 255, 255), 1, cv2.LINE_AA)


def latest(camera_id: int) -> dict | None:
    with _live_lock:
        state = _live.get(camera_id)
    return state if state and time.time() - state["at"] <= 15.0 else None


def clear(camera_id: int) -> None:
    with _live_lock:
        _live.pop(camera_id, None)
