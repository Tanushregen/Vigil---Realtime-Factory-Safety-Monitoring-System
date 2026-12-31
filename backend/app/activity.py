"""Desk activity for offices: who is at a desk, who is on a phone, which areas are empty.

Runs only when the site type is Office, and only inside zones of kind "desk"
("Office area" on the screen). Everything is worked out on this server: people
from the pose model, phones from the local object detector. Nothing goes to the
cloud. A person is named only if an administrator enrolled them (app/identity);
everyone else is "Unknown". Saved daily totals are per area, never per person.
"""
import copy
import logging
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from zoneinfo import ZoneInfo

import cv2

from app import site
from app.db import DeskActivity, SessionLocal
from app.detector import config, objects
from app.identity import hires, resolver
from app.zones import feet_point

logger = logging.getLogger(__name__)

KIND = "desk"
PHONE = "cell_phone"
INTERVAL = 1.0          # seconds between readings
PHONE_HOLD = 3.0        # a phone stays "in use" this long after it was last seen
MAX_GAP = 5.0           # longest stretch one reading may account for
STALE = 15.0            # a live view older than this is not shown
FLUSH = 10.0
MAX_PEOPLE = 6          # phone checks per reading
NOSE, L_EYE, R_EYE, L_EAR, R_EAR, L_WRIST, R_WRIST = 0, 1, 2, 3, 4, 9, 10

_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vigil-desk")
_live: dict[int, dict] = {}
_lock = threading.Lock()


def desk_zones(zones) -> list:
    if site.site_type() != "office":
        return []
    return [z for z in zones or [] if z.kind == KIND]


def holding_phone(box, keypoints, phones) -> bool:
    """A phone counts when it is by a hand or the head, not merely lying nearby."""
    reach = 0.18 * max(1.0, box[3] - box[1])
    points = [keypoints[i] for i in (NOSE, L_EYE, R_EYE, L_EAR, R_EAR, L_WRIST, R_WRIST)
              if keypoints[i][2] >= 0.3]
    for x1, y1, x2, y2 in phones:
        cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
        if any(math.hypot(cx - p[0], cy - p[1]) <= reach for p in points):
            return True
    return False


def _phones_near(frame, person) -> list[tuple]:
    """Phones around one person, looked for in a close-up so small ones are found."""
    h, w = frame.shape[:2]
    x1, y1, x2, y2 = person.box
    px, py = (x2 - x1) * 0.25, (y2 - y1) * 0.1
    left, top = int(max(0, x1 - px)), int(max(0, y1 - py))
    right, bottom = int(min(w, x2 + px)), int(min(h, y2 + py))
    if right - left < 16 or bottom - top < 16:
        return []
    found = objects.detectors.detect(frame[top:bottom, left:right], [PHONE])
    return [(d.box[0] + left, d.box[1] + top, d.box[2] + left, d.box[3] + top) for d in found]


def _today() -> str:
    try:
        return datetime.now(ZoneInfo(config.LOCAL_TZ)).date().isoformat()
    except Exception:
        return datetime.now().date().isoformat()


def _text(seconds: float) -> str:
    minutes, secs = divmod(int(seconds), 60)
    return f"{minutes // 60}h {minutes % 60:02d}m" if minutes >= 60 else f"{minutes}m {secs:02d}s"


class DeskMonitor:
    """One camera's readings. submit() is called by the detector worker."""

    def __init__(self, camera_id: int):
        self.camera_id = camera_id
        self._busy = False
        self._closed = False
        self._last = 0.0
        self._flushed = time.time()
        self._people: dict[int, dict] = {}
        self._pending: dict[tuple[int, str], list[float]] = {}    # [at desk, phone, away]

    def submit(self, ts: float, frame, people, zones) -> None:
        desks = desk_zones(zones)
        if not desks:
            clear(self.camera_id)
            self._last = 0.0
            return
        if self._busy or ts - self._last < INTERVAL:
            return
        self._busy = True
        sharp = hires.frame_for(self.camera_id, ts) if people else None
        # copies: the tracker moves the boxes on with every frame
        _pool.submit(self._run, ts, frame.copy(), [copy.copy(p) for p in people], desks, sharp)

    def _run(self, ts, frame, people, desks, sharp) -> None:
        try:
            self.read(ts, frame, people, desks, sharp)
        except Exception:
            logger.exception("[activity] cam%s: could not read desk activity", self.camera_id)
        finally:
            self._busy = False

    def read(self, ts: float, frame, people, desks, sharp=None) -> None:
        h, w = frame.shape[:2]
        step = min(MAX_GAP, ts - self._last) if self._last else 0.0
        self._last = ts
        phones_ready = objects.detectors.ready([PHONE])
        day = _today()
        rows, occupied, checked = [], {z.id: 0 for z in desks}, 0

        inside = []                                  # (person, area): office areas only
        for person in people:
            fx, fy = feet_point(person.box, w, h)
            # a seated person's feet are often hidden by the desk: the middle counts too
            cx = (person.box[0] + person.box[2]) / 2 / w
            cy = (person.box[1] + person.box[3]) / 2 / h
            zone = next((z for z in desks if z.contains(fx, fy) or z.contains(cx, cy)), None)
            if zone is not None:
                inside.append((person, zone))
        identities = resolver.day.resolve(day, self.camera_id, frame, [p for p, _ in inside], sharp)

        for person, zone in inside:
            who = identities[person.track_id]
            state = self._people.setdefault(person.track_id, {"phone_at": 0.0})
            state["seen"] = ts
            if phones_ready and checked < MAX_PEOPLE:
                checked += 1
                if holding_phone(person.box, person.keypoints, _phones_near(frame, person)):
                    state["phone_at"] = ts
            on_phone = bool(state["phone_at"]) and ts - state["phone_at"] <= PHONE_HOLD
            if on_phone:
                who.phone += step
            else:
                who.desk += step
            self._add(zone.id, day, 1 if on_phone else 0, step)
            occupied[zone.id] += 1
            rows.append({"id": who.key, "name": resolver.day.name(who),
                         "by": who.by if who.staff_id is not None else None,
                         "area": zone.name,
                         "status": "On phone" if on_phone else "At desk",
                         "desk_seconds": round(who.desk),
                         "phone_seconds": round(who.phone), "box": person.box})

        for zone in desks:
            if not occupied[zone.id]:
                self._add(zone.id, day, 2, step)
        self._people = {k: v for k, v in self._people.items() if ts - v["seen"] <= 30}
        if time.time() - self._flushed >= FLUSH:
            self.flush()
        self._publish(ts, frame, rows, desks, occupied, phones_ready)

    def _add(self, zone_id: int, day: str, column: int, seconds: float) -> None:
        self._pending.setdefault((zone_id, day), [0.0, 0.0, 0.0])[column] += seconds

    def flush(self) -> None:
        pending, self._pending = self._pending, {}
        self._flushed = time.time()
        if not pending:
            return
        db = SessionLocal()
        try:
            for (zone_id, day), (desk, phone, away) in pending.items():
                row = (db.query(DeskActivity)
                       .filter(DeskActivity.zone_id == zone_id, DeskActivity.day == day).first())
                if row is None:
                    row = DeskActivity(camera_id=self.camera_id, zone_id=zone_id, day=day,
                                       desk_seconds=0.0, phone_seconds=0.0, away_seconds=0.0)
                    db.add(row)
                row.desk_seconds += desk
                row.phone_seconds += phone
                row.away_seconds += away
            db.commit()
        except Exception:
            db.rollback()
            logger.warning("[activity] cam%s: could not save totals", self.camera_id, exc_info=True)
        finally:
            db.close()

    def _publish(self, ts, frame, rows, desks, occupied, phones_ready) -> None:
        h, w = frame.shape[:2]
        for z in desks:
            points = [(int(x * w), int(y * h)) for x, y in z.polygon]
            for a, b in zip(points, points[1:] + points[:1]):
                cv2.line(frame, a, b, (200, 160, 60), 1, cv2.LINE_AA)
            label = f"{z.name}: {'occupied' if occupied[z.id] else 'Away'}"
            _label(frame, label, points[0], (200, 160, 60) if occupied[z.id] else (110, 110, 110))
        for row in rows:
            x1, y1, x2, y2 = (int(v) for v in row.pop("box"))
            colour = (40, 140, 240) if row["status"] == "On phone" else (70, 160, 40)
            seconds = row["phone_seconds" if row["status"] == "On phone" else "desk_seconds"]
            cv2.rectangle(frame, (x1, y1), (x2, y2), colour, 2)
            _label(frame, f"{row['name']} - {row['status']} {_text(seconds)}", (x1, y1), colour)
        ok, jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
        if ok and not self._closed:
            with _lock:
                _live[self.camera_id] = {"at": ts, "people": rows, "jpeg": jpeg.tobytes(),
                                         "phones_ready": phones_ready}

    def close(self) -> None:
        self._closed = True
        hires.stop(self.camera_id)
        resolver.day.forget_camera(self.camera_id)
        self.flush()
        clear(self.camera_id)


def _label(img, text: str, corner, colour) -> None:
    font, scale = cv2.FONT_HERSHEY_SIMPLEX, max(0.45, img.shape[1] / 2200)
    (tw, th), base = cv2.getTextSize(text, font, scale, 1)
    x = max(0, min(int(corner[0]), img.shape[1] - tw - 6))
    y = max(th + base + 4, int(corner[1]))
    cv2.rectangle(img, (x, y - th - base - 4), (x + tw + 6, y), colour, -1)
    cv2.putText(img, text, (x + 3, y - base - 1), font, scale, (255, 255, 255), 1, cv2.LINE_AA)


def latest(camera_id: int) -> dict | None:
    with _lock:
        state = _live.get(camera_id)
    return state if state and time.time() - state["at"] <= STALE else None


def clear(camera_id: int) -> None:
    with _lock:
        _live.pop(camera_id, None)


def today_totals(camera_id: int) -> dict[int, dict]:
    db = SessionLocal()
    try:
        rows = (db.query(DeskActivity)
                .filter(DeskActivity.camera_id == camera_id, DeskActivity.day == _today()).all())
        return {r.zone_id: {"desk_seconds": round(r.desk_seconds),
                            "phone_seconds": round(r.phone_seconds),
                            "away_seconds": round(r.away_seconds)} for r in rows}
    finally:
        db.close()
