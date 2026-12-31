"""One detector worker per camera.

FAST loop (this thread, a few times a second, local):
    latest frame -> pose model -> ByteTrack -> posture
SLOW path (shared thread pool, one scan in flight per camera):
    frame + crops + this camera's rules -> Claude -> confirm -> record violation

The slow path never blocks the fast loop, and a camera's rules, tracker,
confirmation state and cooldowns are private to its worker.
"""
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import cv2
import numpy as np

from app import frames, metrics
from app import activity, site
from app.identity import tags
from app.detector import config, engine, judge, llm_client, objects, trail, verify
from app.detector.confirm import Confirmed, Confirmer
from app.detector.rules import Rule, resolve_rules
from app.detector.scene import SceneTracker
from app.rule_compiler import normalize_name
from app.zones import feet_point, load_zones
from app.learning import dataset, safety, shadow, thresholds
from app.detector.tracking import CameraTracker, Person

logger = logging.getLogger(__name__)

# Shared by all cameras; the real API concurrency limit is in llm_client.
_verify_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="vigil-verify")
_scan_pool = ThreadPoolExecutor(max_workers=max(4, config.LLM_MAX_PARALLEL * 2),
                                thread_name_prefix="detector-scan")

RULES_CACHE_SECONDS = 5.0
POSTURE_EVENT_GAP = 5.0
HEARTBEAT_SECONDS = 15.0     # how often a worker says what state it is in


def _snapshot(people: list[Person]) -> list[Person]:
    return [replace(p, keypoints=p.keypoints.copy()) for p in people]


def _renumber(text: str | None, numbers: dict, target: int | None) -> str | None:
    """The model knows people by tracker number; alerts must use the person number."""
    if not text or not tags.enabled():
        return text
    text = re.sub(r"(?:[Pp]erson |[Tt]rack )?#(\d+)",
                  lambda m: (f"Person #{numbers[int(m[1])]}" if int(m[1]) in numbers
                             else "a person"), text)
    if target in numbers and f"Person #{numbers[target]}" not in text:
        text = f"Person #{numbers[target]}: {text}"
    return text


class CameraWorker(threading.Thread):
    def __init__(self, camera_id: int):
        super().__init__(daemon=True, name=f"detector-cam{camera_id}")
        self.camera_id = camera_id
        self.stop_event = threading.Event()

        self._tracker = CameraTracker()
        self._confirmer = Confirmer()               # the model's answers
        self._code_confirmer = Confirmer()          # rules decided in code
        self._next_code_at = 0.0
        self._next_sweep_at = 0.0
        self._next_sample_at = time.time() + 60.0
        self._next_safety_at = time.time() + 10.0
        self._sampled_tracks: set[int] = set()
        self._last_detections: list = []
        self._scene = SceneTracker(camera_id)
        self._desks = activity.DeskMonitor(camera_id)
        self._tags = tags.TagMonitor(camera_id)
        self._zones: list = []
        self._zones_at = 0.0
        self._lock = threading.Lock()          # guards the scan state below

        self._rules: list[Rule] = []
        self._rules_at = 0.0
        self._inflight = False
        self._next_scan_at = 0.0
        self._last_scan_started = 0.0
        self._known_postures: dict[int, str] = {}
        self._last_posture_event = 0.0
        self._last_scanned_gray: np.ndarray | None = None
        self._fall_cooldown: dict[int, float] = {}
        self._next_heartbeat = 0.0
        self._seen_frame = False
        self._pose_ready = False

        # status, shown by GET /api/cameras/{id}/detector
        self.status = {
            "people": 0, "rules": 0, "scans_ok": 0, "scans_failed": 0,
            "consecutive_failures": 0, "last_error": None, "last_scan_at": None,
            "last_summary": None, "violations_raised": 0, "code_rules": 0,
        }

    # ------------------------------------------------------------------ fast loop
    def run(self):
        logger.info("[detector] cam%s: started", self.camera_id)
        last_ts = 0.0
        min_gap = 1.0 / max(0.5, config.DETECT_FPS)
        last_detect = 0.0

        while not self.stop_event.is_set():
            try:
                rules = self._current_rules()
                zones = self._current_zones()
                self._heartbeat(rules)
                if not rules and not zones and not config.FALL_DETECTION and not tags.enabled():
                    self.stop_event.wait(1.0)       # nothing to check: skip the pose model
                    continue

                item = frames.get_latest_raw(self.camera_id)
                if item is None or item[1] == last_ts or time.time() - last_detect < min_gap:
                    self.stop_event.wait(0.05)
                    continue
                frame, last_ts = item
                last_detect = time.time()
                if not self._seen_frame:
                    self._seen_frame = True
                    logger.info("[detector] cam%s: first frame received %dx%d",
                                self.camera_id, frame.shape[1], frame.shape[0])

                people = self._tracker.update(frame)
                trail.record(self.camera_id, last_ts, people,
                             frame.shape[1], frame.shape[0])
                for event in self._scene.update(last_ts, people, frame.shape[1],
                                                frame.shape[0], zones):
                    self._raise_scene_alert(event, last_ts)
                self._desks.submit(last_ts, frame, people, zones)
                self._tags.submit(last_ts, frame, people)
                if not self._pose_ready:
                    self._pose_ready = True
                    logger.info("[detector] cam%s: pose model loaded, tracking people",
                                self.camera_id)
                self.status["people"] = len(people)

                if config.FALL_DETECTION:
                    self._check_falls(people)
                code_rules, model_rules = self._split_rules(rules, zones)
                self.status["code_rules"] = len(code_rules)
                if code_rules:
                    self._check_code(frame, people, code_rules, last_ts, zones)
                self._maybe_sample(frame, rules)
                self._maybe_safety_sample(frame, people)
                shadow.observe(self.camera_id, frame, people)
                sweep = (code_rules if config.SWEEP_SECONDS > 0
                         and time.time() >= self._next_sweep_at else [])
                if model_rules or sweep or site.scan_needed_for(zones):
                    self._maybe_scan(frame, people, model_rules, last_ts, zones, sweep)
            except Exception:
                logger.exception("[detector] cam%s: loop error", self.camera_id)
                self.stop_event.wait(2.0)
        self._scene.close_all()
        self._desks.close()
        self._tags.close()
        trail.forget(self.camera_id)
        logger.info("[detector] cam%s: stopped", self.camera_id)

    def _heartbeat(self, rules: list[Rule]):
        """Say what this worker is doing every HEARTBEAT_SECONDS, so silence never
        has to be guessed at (no frames, no rules and 'all fine' look alike otherwise)."""
        now = time.time()
        if now < self._next_heartbeat:
            return
        first = self._next_heartbeat == 0.0
        self._next_heartbeat = now + HEARTBEAT_SECONDS
        if first:
            return                      # the 'started' line just covers this moment

        item = frames.get_latest_raw(self.camera_id)
        if item is None:
            stream = ("no frames from the camera stream (is go2rtc/the stream up?)"
                      + (" - frames had arrived before" if self._seen_frame else ""))
        else:
            stream = "frames OK - last frame %.0fs ago" % (now - item[1])
        if not rules and self._zones:
            rule_txt = "no rules, scene log for %d zone(s)" % len(self._zones)
        elif not rules:
            rule_txt = ("no rules, following people" if tags.enabled()
                        else "no enabled rules apply to this camera - idle")
        else:
            rule_txt = "%d rule(s) apply" % len(rules)
        st = self.status
        logger.info("[detector] cam%s: alive - %s; %s; %d people tracked; scans ok=%d "
                    "failed=%d; violations raised=%d; scan %s", self.camera_id, stream,
                    rule_txt, st["people"], st["scans_ok"], st["scans_failed"],
                    st["violations_raised"],
                    "in flight" if self._inflight else "not running")

    def _current_rules(self) -> list[Rule]:
        now = time.time()
        if now - self._rules_at > RULES_CACHE_SECONDS:
            try:
                self._rules = resolve_rules(self.camera_id)
            except Exception:
                logger.exception("[detector] cam%s: could not read rules", self.camera_id)
            self._rules_at = now
        # a rule with a schedule only applies inside its time window
        active = [r for r in self._rules if r.in_schedule()]
        self.status["rules"] = len(active)
        return active

    def _current_zones(self) -> list:
        now = time.time()
        if now - self._zones_at > RULES_CACHE_SECONDS:
            try:
                self._zones = load_zones(self.camera_id)
            except Exception:
                logger.exception("[detector] cam%s: could not read zones", self.camera_id)
            self._zones_at = now
            self.status["zones"] = len(self._zones)
        return self._zones

    # ------------------------------------------------------------------ code rules
    def _split_rules(self, rules: list[Rule], zones: list):
        """(decided in code, sent to the model). A code rule goes to the model while
        its detector is not ready, or when its zone is not drawn on this camera."""
        drawn = {normalize_name(z.name) for z in zones}
        code, model = [], []
        for r in rules:
            ok = (r.plan is not None
                  and (not r.zone or normalize_name(r.zone) in drawn)
                  and (not r.plan.objects or objects.detectors.ready(r.plan.objects)))
            (code if ok else model).append(r)
        return code, model

    def _check_code(self, frame: np.ndarray, people: list[Person], rules: list[Rule],
                    frame_ts: float, zones: list):
        now = time.time()
        if now < self._next_code_at:
            return
        self._next_code_at = now + 1.0 / max(0.05, config.OBJECT_FPS)
        wanted = frozenset().union(*(r.plan.objects for r in rules))
        found = objects.detectors.detect(frame, wanted) if wanted else []
        self._last_detections = found

        by_name = {normalize_name(z.name): z for z in zones}
        hits = []
        for r in rules:
            zone = by_name.get(normalize_name(r.zone)) if r.zone else None
            hits.extend(engine.evaluate(r.id, r.plan, people, found, zone, frame.shape))

        confirmed = self._code_confirmer.update(
            rules, [p.track_id for p in people], hits,
            floor=lambda r: thresholds.threshold(self.camera_id, r, "code"))
        raised = set()
        for c in confirmed:
            if c.rule.id in raised and c.target_id is not None:
                continue
            raised.add(c.rule.id)
            needed = thresholds.threshold(self.camera_id, c.rule, "code")
            others = [h for h in hits
                      if h.rule_id == c.rule.id and h.target_id is not None
                      and h.target_id != c.target_id and h.confidence >= needed]
            doubtful = engine.needs_check(c.rule.plan, found) or (
                bool(c.rule.plan.objects)
                and c.hit.confidence < config.CODE_CLEAR_SCORE * 100)
            if doubtful and config.VERIFY:
                _verify_pool.submit(self._verify_then_raise, c, frame, people,
                                    frame_ts, others)
            else:
                self._raise_violation(c, frame, people, frame_ts, others)

    def _maybe_sample(self, frame: np.ndarray, rules: list[Rule]):
        """Now and then keep a frame with no alert, so misses can be labelled."""
        if not config.SAMPLE_SECONDS or time.time() < self._next_sample_at:
            return
        self._next_sample_at = time.time() + config.SAMPLE_SECONDS
        named = {o for r in rules for o in r.objects}
        dataset.save(frame, self.camera_id, None, named,
                     [d for d in self._last_detections if d.name in named], "background")

    def _maybe_safety_sample(self, frame: np.ndarray, people: list[Person]):
        """Industrial sites: a frame whenever someone new is detected, to learn from.
        With nobody new, only now and then: the same scene teaches nothing twice."""
        if (not people or not config.SAFETY_SAMPLE_SECONDS or time.time() < self._next_safety_at
                or site.site_type() != "industrial"):
            return
        here = {p.track_id for p in people}
        if (here <= self._sampled_tracks
                and time.time() < self._next_safety_at + 15 * config.SAFETY_SAMPLE_SECONDS):
            return
        self._sampled_tracks = here
        self._next_safety_at = time.time() + config.SAFETY_SAMPLE_SECONDS
        dataset.save(frame, self.camera_id, None, safety.ITEMS, (), "safety")

    # ------------------------------------------------------------------ gate
    def _maybe_scan(self, frame: np.ndarray, people: list[Person], rules: list[Rule],
                    frame_ts: float, zones: list, sweep: list = ()):
        if not rules and not sweep and not people \
                and not any(z.kind in ("gate", "exit") for z in zones):
            return                      # no rule to judge and nothing for the scene log
        now = time.time()
        with self._lock:
            if self._inflight:
                return
            due = now >= self._next_scan_at

            # an event: someone new appeared, or someone changed posture
            # (a posture change only counts every few seconds, so a person
            # flickering between standing/sitting cannot cause a burst of API calls)
            event = False
            current = {p.track_id: p.posture for p in people}
            for tid, posture in current.items():
                known = self._known_postures.get(tid)
                if known is None:
                    event = True
                elif known != posture and now - self._last_posture_event >= POSTURE_EVENT_GAP:
                    event = True
                    self._last_posture_event = now
            self._known_postures = current

            if sweep:
                go = due
            elif people:
                go = due or (event and now - self._last_scan_started >= config.EVENT_MIN_GAP)
            else:
                go = due and self._scene_changed(frame)
                if due and not go:
                    self._next_scan_at = now + config.IDLE_INTERVAL
                    metrics.record_scan(self.camera_id, True, skipped=True)
            if not go:
                return

            self._inflight = True
            if sweep:
                self._next_sweep_at = now + config.SWEEP_SECONDS
            self._last_scan_started = now
            self._next_scan_at = now + (config.SCAN_INTERVAL if people else config.IDLE_INTERVAL)

        _scan_pool.submit(self._scan, frame, _snapshot(people), list(rules), frame_ts,
                          list(zones), list(sweep))

    def _scene_changed(self, frame: np.ndarray) -> bool:
        gray = cv2.cvtColor(cv2.resize(frame, (96, 54)), cv2.COLOR_BGR2GRAY)
        previous, self._last_scanned_gray = self._last_scanned_gray, gray
        if previous is None:
            return True
        return float(np.mean(cv2.absdiff(gray, previous))) >= config.IDLE_MOTION_THRESHOLD

    # ------------------------------------------------------------------ slow path
    def _scan(self, frame: np.ndarray, people: list[Person], rules: list[Rule],
              frame_ts: float, zones: list, sweep: list = ()):
        started = time.time()
        llm_client.reset_usage()        # so a failure never counts an earlier scan's tokens
        try:
            result = judge.judge(frame, people, rules + list(sweep), zones)
        except (llm_client.LLMError, ValueError, KeyError) as e:
            metrics.record_scan(self.camera_id, False, time.time() - started,
                                llm_client.last_usage())
            self._scan_failed(e)
            return
        except Exception as e:
            logger.exception("[detector] cam%s: scan crashed", self.camera_id)
            metrics.record_scan(self.camera_id, False, time.time() - started,
                                llm_client.last_usage())
            self._scan_failed(e)
            return
        metrics.record_scan(self.camera_id, True, time.time() - started, result.usage)

        try:
            hits = self._zone_filter(result.hits, rules + list(sweep), people, zones,
                                     frame.shape)
            self._sweep_hits(hits, sweep, frame, people, frame_ts)
            hits = [h for h in hits if h.rule_id not in {r.id for r in sweep}]
            floor = lambda r: thresholds.threshold(self.camera_id, r, "model")
            confirmed = self._confirmer.update(rules, [p.track_id for p in people], hits,
                                               judged=result.targets, floor=floor)
            raised_rules = set()
            for c in confirmed:
                if c.rule.id in raised_rules and c.target_id is not None:
                    continue    # already tagged in this rule's alert for this scan
                raised_rules.add(c.rule.id)
                # tag everyone the model saw breaking the same rule in this scan
                others = [h for h in hits
                          if h.rule_id == c.rule.id and h.target_id is not None
                          and h.target_id != c.target_id
                          and h.confidence >= floor(c.rule)]
                if verify.is_borderline(c.hit.confidence):
                    _verify_pool.submit(self._verify_then_raise, c, frame, people,
                                        frame_ts, others)
                else:
                    self._raise_violation(c, frame, people, frame_ts, others)
            if result.observations:
                for event in self._scene.apply_observations(result.observations):
                    self._raise_scene_alert(event, frame_ts)

            now = time.time()
            self.status.update(
                scans_ok=self.status["scans_ok"] + 1, consecutive_failures=0,
                last_error=None, last_scan_at=now, last_summary=result.summary)
            logger.info("[detector] cam%s: scan ok in %.1fs - %d people, %d rules, "
                        "%d hits, %d confirmed; judged %s; hits %s",
                        self.camera_id, now - started, len(people), len(rules),
                        len(hits), len(confirmed),
                        ",".join(f"#{t}" for t in result.targets) or "none",
                        ", ".join(f"#{h.target_id}:R{h.rule_id}:{h.confidence}%"
                                  for h in hits) or "none")
            if self._confirmer.pending():
                with self._lock:
                    self._next_scan_at = min(self._next_scan_at, now + config.CONFIRM_RESCAN)
        except Exception:
            # the pool would otherwise swallow this without a word
            logger.exception("[detector] cam%s: could not handle the scan's answer",
                             self.camera_id)
        finally:
            with self._lock:
                self._inflight = False

    def _sweep_hits(self, hits, sweep, frame, people, frame_ts):
        """The model saw a code rule being broken that code has not alerted on:
        check it on the clip before raising it."""
        by_id = {r.id: r for r in sweep}
        for h in hits:
            rule = by_id.get(h.rule_id)
            if rule is None or h.confidence < thresholds.threshold(self.camera_id, rule, "model"):
                continue
            if self._code_confirmer.claim(rule.id, h.target_id):
                _verify_pool.submit(self._verify_then_raise, Confirmed(rule, h, h.target_id),
                                    frame, people, frame_ts, [])

    @staticmethod
    def _zone_filter(hits, rules, people, zones, shape):
        """Drop a person's hit for a rule that names a zone when the person is not
        standing in it. Scene-level hits and rules whose zone is not drawn on this
        camera are left alone."""
        wanted = {r.id: normalize_name(r.zone) for r in rules if r.zone}
        if not wanted:
            return hits
        by_name = {normalize_name(z.name): z for z in zones}
        by_track = {p.track_id: p for p in people}
        height, width = shape[:2]
        kept = []
        for h in hits:
            zone = by_name.get(wanted.get(h.rule_id, ""))
            person = by_track.get(h.target_id) if h.target_id is not None else None
            if zone is not None and person is not None:
                if not zone.contains(*feet_point(person.box, width, height)):
                    continue
            kept.append(h)
        return kept

    def _scan_failed(self, error: Exception):
        failures = self.status["consecutive_failures"] + 1
        self.status.update(scans_failed=self.status["scans_failed"] + 1,
                           consecutive_failures=failures, last_error=str(error)[:300])
        if failures == 1 or failures % 10 == 0:
            logger.warning("[detector] cam%s: scan FAILED (%d in a row, treated as "
                           "unknown, not as clear): %s", self.camera_id, failures, error)
        with self._lock:
            self._next_scan_at = time.time() + min(30.0, config.SCAN_INTERVAL * (1 + failures))
            self._inflight = False

    def _verify_then_raise(self, c, frame, people, frame_ts, others):
        """A borderline hit: look at the seconds around it first, then raise or drop it."""
        try:
            llm_client.reset_usage()
            v = verify.verify(self.camera_id, c.rule, c.hit, frame_ts)
            metrics.record_verify_usage(self.camera_id, llm_client.last_usage())
            if v.state == "rejected":
                metrics.record_check(self.camera_id, True)
                logger.info("[detector] cam%s: '%s' (%d%%) track=%s REJECTED on the clip - %s",
                            self.camera_id, c.rule.title, c.hit.confidence, c.target_id,
                            v.explanation)
                return
            if v.state == "unavailable":
                if not config.VERIFY_FAIL_OPEN:
                    logger.info("[detector] cam%s: '%s' dropped, the clip check was not "
                                "available", self.camera_id, c.rule.title)
                    return
                self._raise_violation(c, frame, people, frame_ts, others,
                                      verified="unavailable")
                return
            metrics.record_check(self.camera_id, False)
            logger.info("[detector] cam%s: '%s' confirmed on the clip (%d%%)",
                        self.camera_id, c.rule.title, v.confidence)
            hit = replace(c.hit, confidence=max(c.hit.confidence, v.confidence),
                          score=c.hit.confidence,
                          explanation=(v.explanation or c.hit.explanation))
            self._raise_violation(replace(c, hit=hit), frame, people, frame_ts, others,
                                  verified="confirmed")
        except Exception:
            logger.exception("[detector] cam%s: clip check crashed", self.camera_id)

    def _raise_scene_alert(self, e: dict, frame_ts: float):
        """An alert from the scene log: the zone is shaded on the clip and the person boxed."""
        from app.violations import record_violation_async    # avoid import cycles

        logger.info("[detector] cam%s: SCENE ALERT %s in '%s' track=%s - %s",
                    self.camera_id, e["kind"], e["zone_name"], e["track_id"], e["description"])
        self.status["violations_raised"] += 1
        record_violation_async(
            self.camera_id, e["violation_type"],
            confidence=None,
            description=e["description"],
            extra={"source": "scene", "scene_event": e["kind"], "zone": e["zone_name"],
                   "zone_id": e["zone_id"], "track_id": e["track_id"]},
            occurred_ts=frame_ts,
            scene_ref={"zone_id": e["zone_id"], "visit_id": e.get("visit_id")},
            annotation=self._with_numbers(
                {"track_id": e["track_id"], "label": e["label"], "box": None, "also": [],
                 "at": frame_ts, "zone": e["polygon"], "zone_name": e["zone_name"],
                 "style": "scene"}),
        )

    def _raise_violation(self, c, frame: np.ndarray, people: list[Person],
                         frame_ts: float, others=(), verified: str | None = None):
        from app.violations import record_violation_async    # avoid import cycles

        posture = next((p.posture for p in people if p.track_id == c.target_id), None)
        logger.info("[detector] cam%s: VIOLATION '%s' (%d%%) track=%s - %s",
                    self.camera_id, c.rule.title, c.hit.confidence, c.target_id,
                    c.hit.explanation)
        self.status["violations_raised"] += 1
        by_code = c.hit.by == "code"
        sample = dataset.save(
            frame, self.camera_id, c.rule.id, c.rule.objects,
            [d for d in self._last_detections if d.name in c.rule.objects])
        numbers = tags.registry.numbers(self.camera_id) if tags.enabled() else {}
        record_violation_async(
            self.camera_id, c.rule.title,
            confidence=float(c.hit.confidence),
            description=_renumber(c.hit.explanation, numbers, c.target_id),
            prompt_id=c.rule.id,
            extra={"source": "detector" if by_code else "claude_vlm",
                   "model": None if by_code else config.SCAN_MODEL,
                   "decided_by": c.hit.by, "sample_id": sample,
                   "score": c.hit.score if c.hit.score is not None else c.hit.confidence,
                   "rule_scope": c.rule.scope, "rule_text": c.rule.text,
                   "track_id": c.target_id, "person": numbers.get(c.target_id),
                   "posture": posture, "box2d": c.hit.box,
                   "verified_on_clip": verified},
            # the clip is centred on the frame the model judged, not on the
            # moment its (slow) answer came back
            occurred_ts=frame_ts,
            annotation=self._with_numbers(
                {"track_id": c.target_id,
                 "label": f"{c.rule.title} {c.hit.confidence}%",
                 "box": c.hit.box if c.target_id is None else None,
                 "also": [{"track_id": h.target_id,
                           "label": f"{c.rule.title} {h.confidence}%"} for h in others],
                 "at": frame_ts}),
        )

    def _with_numbers(self, annotation: dict) -> dict:
        """Industrial sites: the clip is labelled with person numbers, not tracker ones."""
        if tags.enabled():
            annotation["names"] = {t: f"Person #{n}"
                                   for t, n in tags.registry.numbers(self.camera_id).items()}
        return annotation

    # ------------------------------------------------------------------ local fall alert
    def _check_falls(self, people: list[Person]):
        from app.violations import record_violation_async

        now = time.time()
        for p in people:
            if p.fallen_since and now - p.fallen_since >= config.FALL_SECONDS \
                    and self._fall_cooldown.get(p.track_id, 0) < now:
                self._fall_cooldown[p.track_id] = now + config.COOLDOWN_SECONDS
                logger.info("[detector] cam%s: FALL track=%s", self.camera_id, p.track_id)
                self.status["violations_raised"] += 1
                record_violation_async(
                    self.camera_id, "fall_detected", confidence=90.0,
                    description="Person on the ground (pose keypoints)",
                    extra={"source": "pose", "track_id": p.track_id},
                    annotation=self._with_numbers(
                        {"track_id": p.track_id, "label": "Fall detected", "box": None,
                         "at": now}))
