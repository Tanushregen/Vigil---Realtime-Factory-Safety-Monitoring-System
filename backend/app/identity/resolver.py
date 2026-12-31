"""Keeps one identity per person for the day, across lost tracks and cameras.

The tracker gives a new number whenever someone is hidden for a few seconds or
walks out. Here each track is tied to an identity:
    a face that matches an enrolled person names them (most trusted),
    otherwise clothes and build (OSNet) link them to someone seen earlier today,
    otherwise they are a new "Unknown".
Appearance is held in memory only and forgotten at the end of the day.
"""
import itertools
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field

import numpy as np

from app.identity import store
from app.identity.models import models

logger = logging.getLogger(__name__)

FACE_MIN = 40           # narrowest face (pixels) worth comparing
FACE_SAME = 0.40        # OpenCV suggests 0.363; a little stricter here
FACE_SURE = 0.55        # one look is enough above this
FACE_MARGIN = 0.05      # ... and this far ahead of the next person
FACE_NOT = 0.20         # clearly a different face
FACE_VOTES = 2
BODY_SAME = 0.70
BODY_MARGIN = 0.03
BODY_MIN_HEIGHT = 80
BODY_KEEP = 12
SETTLE = 3              # readings before someone new is given a number
MAX_PEOPLE = 8          # people examined per reading
LOOK_EVERY = 4          # once settled, appearance is refreshed this often
TRACK_KEEP = 60.0       # seconds a lost track is remembered


@dataclass
class Identity:
    key: int
    staff_id: int | None = None
    number: int | None = None
    by: str | None = None                   # "face" | "clothing"
    looks: deque = field(default_factory=lambda: deque(maxlen=BODY_KEEP))
    readings: int = 0
    desk: float = 0.0
    phone: float = 0.0

    def similarity(self, vector: np.ndarray) -> float:
        if not self.looks:
            return -1.0
        scores = sorted((float(v @ vector) for v in self.looks), reverse=True)[:3]
        return sum(scores) / len(scores)


def _overlap(a, b) -> float:
    """How much of box a is covered by box b."""
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    area = max(1.0, (a[2] - a[0]) * (a[3] - a[1]))
    return max(0.0, w) * max(0.0, h) / area


def body_look(engine, frame, p, people) -> np.ndarray | None:
    """The appearance vector, only from a view that is mostly this person."""
    h, w = frame.shape[:2]
    x1, y1 = max(0, int(p.box[0])), max(0, int(p.box[1]))
    x2, y2 = min(w, int(p.box[2])), min(h, int(p.box[3]))
    if y2 - y1 < BODY_MIN_HEIGHT or x2 - x1 < BODY_MIN_HEIGHT // 4:
        return None
    if any(o is not p and _overlap(p.box, o.box) > 0.35 for o in people):
        return None
    return engine.body_vector(frame[y1:y2, x1:x2])

def face_look(engine, frame, p, sharp=None) -> np.ndarray | None:
    """This person's face as numbers. sharp is the same moment from the camera's main
    stream: a face too small in frame may be large enough there."""
    h, w = frame.shape[:2]
    pad = 0.0
    if sharp is not None and sharp.shape[1] > w * 1.1:
        sx, sy = sharp.shape[1] / w, sharp.shape[0] / h
        pad = 0.2                       # the two streams are not exactly in step
    else:
        sharp, sx, sy = frame, 1.0, 1.0
    H, W = sharp.shape[:2]
    x1, y1, x2, y2 = p.box[0] * sx, p.box[1] * sy, p.box[2] * sx, p.box[3] * sy
    wide, tall = x2 - x1, y2 - y1
    left, top = max(0, int(x1 - wide * pad)), max(0, int(y1 - tall * (0.05 + pad / 2)))
    right, bottom = min(W, int(x2 + wide * pad)), min(H, int(y1 + tall * 0.6))
    if right - left < FACE_MIN or bottom - top < FACE_MIN:
        return None
    head = sharp[top:bottom, left:right]
    faces = [f for f in engine.faces(head) if f[2] >= FACE_MIN]
    if pad:                             # a face out in the margin is a neighbour's
        faces = [f for f in faces
                 if x1 - wide * 0.05 <= left + f[0] + f[2] / 2 <= x2 + wide * 0.05]
    if not faces:
        return None
    # the face nearest the top is this person's; others are people behind
    return engine.face_vector(head, min(faces, key=lambda f: f[1]))


class Day:
    """Everyone seen today, shared by all cameras."""

    def __init__(self, engine=models, staff=store.gallery):
        self.engine = engine
        self.staff = staff
        self.lock = threading.Lock()
        self.day = ""
        self._reset()

    def _reset(self) -> None:
        self.people: dict[int, Identity] = {}
        self.tracks: dict[tuple[int, int], int] = {}        # (camera, track) -> identity
        self.votes: dict[tuple[int, int], tuple[int, int]] = {}
        self.strangers: dict[tuple[int, int], int] = {}
        self.seen: dict[tuple[int, int], float] = {}
        self._keys = itertools.count(1)
        self._numbers = itertools.count(1)

    def _new(self) -> Identity:
        person = Identity(next(self._keys))
        self.people[person.key] = person
        return person

    def name(self, person: Identity) -> str:
        if person.staff_id is not None:
            known = self.staff().get(person.staff_id)
            if known:
                return known[0]
            person.staff_id, person.by = None, None         # removed from the list since
        return f"Unknown {person.number}" if person.number else "Identifying"

    # ------------------------------------------------------------------ one reading
    def resolve(self, day: str, camera_id: int, frame: np.ndarray, people: list,
                sharp: np.ndarray | None = None) -> dict:
        """-> {track id: Identity} for the people given."""
        with self.lock:
            if day != self.day:
                self.day = day
                self._reset()
            ready = self.engine.ready()
            staff = self.staff() if ready else {}
            present = {(camera_id, p.track_id) for p in people}
            self._prune(present)
            out: dict[int, Identity] = {}
            for index, p in enumerate(people):
                track = (camera_id, p.track_id)
                person = self.people.get(self.tracks.get(track, 0))
                look = None
                if ready and index < MAX_PEOPLE:
                    # appearance is the slow part: every reading only until it is settled
                    if (person is None or len(person.looks) < SETTLE
                            or person.readings % LOOK_EVERY == 0):
                        look = body_look(self.engine, frame, p, people)
                    if staff:
                        person = self._by_face(track, person, frame, p, staff, present, sharp)
                if person is None or (person.staff_id is None and person.number is None):
                    person = self._by_look(track, person, look, present)
                if person is None:
                    person = self._new()
                self.tracks[track] = person.key
                if look is not None:
                    person.looks.append(look)
                person.readings += 1
                # someone never clearly seen waits longer: a number without a look can
                # never be matched again
                if (person.staff_id is None and person.number is None
                        and person.readings >= (SETTLE if person.looks else SETTLE * 4)):
                    person.number = next(self._numbers)
                out[p.track_id] = person
            return out

    def _prune(self, present: set) -> None:
        """Drop tracks long gone, and passers-by who never became anyone."""
        now = time.monotonic()
        self.seen.update(dict.fromkeys(present, now))
        gone = [t for t, at in self.seen.items() if now - at > TRACK_KEEP]
        for track in gone:
            for table in (self.seen, self.tracks, self.votes, self.strangers):
                table.pop(track, None)
        if gone:
            bound = set(self.tracks.values())
            self.people = {k: v for k, v in self.people.items()
                           if k in bound or v.number or v.staff_id is not None}

    def _by_face(self, track, person, frame, p, staff, present, sharp=None):
        vector = face_look(self.engine, frame, p, sharp)
        if vector is None:
            return person
        scores = sorted(((float(np.max(v @ vector)), sid) for sid, (_, v) in staff.items()),
                        reverse=True)
        best, staff_id = scores[0]
        second = scores[1][0] if len(scores) > 1 else -1.0

        if person is not None and person.staff_id is not None and person.by == "clothing":
            own = next((s for s, sid in scores if sid == person.staff_id), -1.0)
            self.strangers[track] = self.strangers.get(track, 0) + 1 if own < FACE_NOT else 0
            if self.strangers[track] >= FACE_VOTES:         # clothes misled us
                person = self._new()
                # numbered at once, so clothing cannot hand back the same wrong name
                person.number = next(self._numbers)
                self.tracks[track] = person.key

        if best < FACE_SAME or best - second < FACE_MARGIN:
            return person
        last_id, count = self.votes.get(track, (None, 0))
        count = count + 1 if last_id == staff_id else 1
        self.votes[track] = (staff_id, count)
        if person is not None and person.staff_id == staff_id:
            person.by = "face"
            return person
        if best < FACE_SURE and count < FACE_VOTES:
            return person

        named = next((i for i in self.people.values() if i.staff_id == staff_id), None)
        if named is None:
            named = person if person is not None and person.staff_id is None else self._new()
        elif person is not None and person is not named and person.staff_id is None:
            self._merge(person, named)
        # the same person cannot be twice in one picture: the face wins
        for other, key in list(self.tracks.items()):
            if key == named.key and other != track and other in present:
                self.tracks[other] = self._new().key
        named.staff_id, named.by = staff_id, "face"
        return named

    def _by_look(self, track, person, look, present):
        if look is None:
            return person
        taken = {key for other, key in self.tracks.items() if other in present and other != track}
        scores = sorted(((other.similarity(look), other.key) for other in self.people.values()
                         if other is not person and other.key not in taken
                         and (other.number or other.staff_id)), reverse=True)
        if not scores or scores[0][0] < BODY_SAME:
            return person
        if len(scores) > 1 and scores[0][0] - scores[1][0] < BODY_MARGIN:
            return person                                   # two people look alike
        match = self.people[scores[0][1]]
        if person is not None:
            self._merge(person, match)
        if match.staff_id is not None:
            match.by = "clothing"
        return match

    def _merge(self, old: Identity, into: Identity) -> None:
        into.desk += old.desk
        into.phone += old.phone
        into.looks.extend(old.looks)
        into.readings += old.readings
        for track, key in list(self.tracks.items()):
            if key == old.key:
                self.tracks[track] = into.key
        self.people.pop(old.key, None)

    def forget_camera(self, camera_id: int) -> None:
        with self.lock:
            for table in (self.seen, self.tracks, self.votes, self.strangers):
                for track in [t for t in table if t[0] == camera_id]:
                    del table[track]


day = Day()
