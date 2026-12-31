"""Code rule engine, compiler routing, threshold tuning, samples and the model gate.

    python -m unittest discover -s tests            (from backend/)

No camera, model download or API call. The database is a temporary file.
"""
import json
import shutil
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import cv2
import numpy as np
from sqlalchemy import create_engine

from app import activity, db, rule_compiler, settings_store, site
from app.detector import config, engine, judge, rules, worker
from app.detector.engine import Detection
from app.identity import resolver, store, tags
from app.learning import auto, autolabel, dataset, registry, safety, thresholds, train
from app.zones import Zone

FRAME = np.zeros((1000, 1000, 3), np.uint8)
LEFT = Zone(1, "bay", "area", ((0, 0), (0.5, 0), (0.5, 1), (0, 1)))


def person(tid, x, posture="standing", score=0.9):
    return SimpleNamespace(track_id=tid, box=(x, 300, x + 100, 700), score=score,
                           posture=posture, keypoints=np.zeros((17, 3)))


def run_rule(checks, people, objects=(), zone=None):
    return engine.evaluate(7, engine.plan(checks), people, list(objects), zone, FRAME.shape)


class Plan(unittest.TestCase):
    def test_what_code_may_decide(self):
        self.assertIsNotNone(engine.plan([{"primitive": "zone_containment", "zone": "bay"}]))
        self.assertIsNotNone(engine.plan([{"primitive": "presence", "object": "fire"}]))

    def test_what_the_model_must_judge(self):
        absent = {"primitive": "object_overlap", "object": "helmet", "negate": True}
        state = {"primitive": "state", "object": "door", "expected": "unchanged"}
        self.assertIsNone(engine.plan([absent]))
        self.assertIsNone(engine.plan([state]))
        self.assertIsNone(engine.plan([{"primitive": "presence", "object": "fire"}], "Is it real?"))
        self.assertIsNone(engine.plan([{"primitive": "time_window"}]))
        self.assertIsNone(engine.plan([]))


class Evaluate(unittest.TestCase):
    def test_zone(self):
        checks = [{"primitive": "zone_containment", "zone": "bay"}]
        hits = run_rule(checks, [person(1, 100), person(2, 800)], zone=LEFT)
        self.assertEqual([(h.target_id, h.by) for h in hits], [(1, "code")])

    def test_posture(self):
        checks = [{"primitive": "posture", "value": "horizontal", "sustained_sec": 5}]
        hits = run_rule(checks, [person(1, 100), person(2, 400, "fallen")])
        self.assertEqual([h.target_id for h in hits], [2])

    def test_count(self):
        checks = [{"primitive": "count", "object": "person", "op": "more_than", "limit": 1}]
        self.assertEqual(run_rule(checks, [person(1, 100)]), [])
        hits = run_rule(checks, [person(1, 100), person(2, 400)])
        self.assertEqual([h.target_id for h in hits], [None])

    def test_proximity(self):
        checks = [{"primitive": "proximity", "object": "forklift", "max_distance": 1.0}]
        truck = Detection("forklift", (350, 300, 500, 700), 0.5)
        hits = run_rule(checks, [person(1, 100), person(2, 950)], [truck])
        self.assertEqual([(h.target_id, h.confidence) for h in hits], [(1, 50)])

    def test_item_on_the_right_part_of_the_body(self):
        checks = [{"primitive": "object_overlap", "object": "phone", "region": "head",
                   "negate": False}]
        at_head = Detection("phone", (130, 320, 160, 350), 0.7)
        at_feet = Detection("phone", (130, 660, 160, 690), 0.7)
        self.assertEqual(len(run_rule(checks, [person(1, 100)], [at_head])), 1)
        self.assertEqual(run_rule(checks, [person(1, 100)], [at_feet]), [])

    def test_unproven_objects_are_double_checked(self):
        p = engine.plan([{"primitive": "presence", "object": "fire"}])
        self.assertTrue(engine.needs_check(p, [Detection("fire", (0, 0, 1, 1), 0.9)]))
        self.assertFalse(engine.needs_check(p, [Detection("fire", (0, 0, 1, 1), 0.9, True)]))


class Compiler(unittest.TestCase):
    def compile(self, checks, question=None):
        reply = json.dumps({"interpretation_note": "n", "requires_zone": False, "checks": checks,
                            "fallback_question": question, "duration_sec": 2})
        with mock.patch.object(rule_compiler.llm_client, "is_configured", return_value=True), \
                mock.patch.object(rule_compiler.llm_client, "chat_compiler", return_value=reply):
            return rule_compiler.compile_text("a rule")

    def test_routing(self):
        fire = self.compile([{"primitive": "presence", "object": "fire"}])
        self.assertEqual((fire["decided_by"], fire["objects"]), ("code", ["fire"]))
        self.assertEqual(self.compile([], "Is someone smoking?")["decided_by"], "model")

    def test_bad_checks_are_refused(self):
        with self.assertRaises(rule_compiler.CompileError):
            self.compile([{"primitive": "count", "object": "person", "op": "over", "limit": 1}])

    def test_rules_confirmed_before_stay_with_the_model(self):
        row = SimpleNamespace(id=1, title="t", text="x", prompt_type="universal", compiled=None)
        old = {"status": "active", "source_text": "x",
               "checks": [{"primitive": "zone_containment", "zone": "bay"}], "zone": "bay"}
        row.compiled = json.dumps(old)
        self.assertIsNone(rules._from_row(row).plan)
        row.compiled = json.dumps(dict(old, decided_by="code"))
        self.assertIsNotNone(rules._from_row(row).plan)


class Thresholds(unittest.TestCase):
    ARMS = thresholds.ARMS["model"]

    def test_default_until_enough_verdicts(self):
        self.assertEqual(thresholds.choose([(60, False)] * 3, 0, self.ARMS, 60, 1), 60)

    def test_false_alerts_raise_it_and_keep_the_real_ones(self):
        reviews = [(65, False)] * 40 + [(92, True)] * 40
        picks = [thresholds.choose(reviews, 0, self.ARMS, 60, seed) for seed in range(50)]
        self.assertGreaterEqual(sum(70 <= p <= 90 for p in picks), 48)

    def test_missed_events_count_against_strict_thresholds(self):
        post = thresholds.posteriors([], 20, self.ARMS, 60)
        self.assertGreater(post[90][1], post[50][1])


class Gate(unittest.TestCase):
    def test_average_precision(self):
        box = [0.1, 0.1, 0.5, 0.5]
        self.assertEqual(train.ap50([[(0.9, box)]], [[box]]), 1.0)
        self.assertEqual(train.ap50([[(0.9, [0.6, 0.6, 0.9, 0.9])]], [[box]]), 0.0)
        self.assertEqual(train.ap50([[]], [[box]]), 0.0)
        # a false detection ranked above the true one halves the precision
        self.assertEqual(train.ap50([[(0.9, [0.6, 0.6, 0.9, 0.9]), (0.5, box)]], [[box]]), 0.5)

    def test_test_frames_never_move(self):
        ids = [f"{i:012x}" for i in range(500)]
        first = [train.is_test(i) for i in ids]
        self.assertEqual(first, [train.is_test(i) for i in ids])
        self.assertTrue(60 < sum(first) < 140)

    def test_promote_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            with mock.patch.object(registry, "MODELS_DIR", base), \
                    mock.patch.object(registry, "PATH", base / "registry.json"):
                for name in ("a.onnx", "b.onnx"):
                    (base / name).write_bytes(b"x")
                    registry.promote("helmet", base / name, 0.8, 0.5)
                self.assertEqual(registry.active("helmet").name, "b.onnx")
                self.assertEqual(registry.rollback("helmet"), "a.onnx")
                self.assertIsNone(registry.rollback("helmet"))
                self.assertIsNone(registry.active("helmet"))


class TempData(unittest.TestCase):
    """A temporary database and sample folder."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        temp = create_engine(f"sqlite:///{Path(tmp.name) / 't.db'}",
                             connect_args={"check_same_thread": False})
        self.addCleanup(temp.dispose)           # runs before the folder is removed
        real = db.engine
        db.engine = temp
        db.SessionLocal.configure(bind=temp)
        self.addCleanup(lambda: (setattr(db, "engine", real),
                                 db.SessionLocal.configure(bind=real)))
        db.init_db()
        patch = mock.patch.object(dataset, "SAMPLES", Path(tmp.name) / "samples")
        patch.start()
        self.addCleanup(patch.stop)
        thresholds._cache.clear()


class Samples(TempData):
    def test_save_label_and_delete(self):
        found = [Detection("helmet", (100, 100, 200, 200), 0.6)]
        sample = dataset.save(FRAME, 1, 2, ["helmet"], found)
        self.assertEqual(dataset.get(sample)["proposed"][0]["box"], [0.1, 0.1, 0.2, 0.2])
        self.assertEqual(train.examples(dataset.all_samples(), "helmet"), [])   # not labelled
        dataset.set_labels(sample, [], ["helmet"])
        self.assertEqual(train.examples(dataset.all_samples(), "helmet"), [(sample, [])])
        dataset.delete_camera(1)
        self.assertEqual(dataset.all_samples(), [])

    def test_ids_cannot_reach_other_files(self):
        with self.assertRaises(KeyError):
            dataset.get("../../.env")

    def test_history_comes_from_reviewed_alerts(self):
        session = db.SessionLocal()
        for score, verdict in ((55, "false"), (90, "true"), (70, None)):
            session.add(db.Violation(camera_id=1, violation_type="t", prompt_id=2, score=score,
                                     confidence=score, decided_by="model", review=verdict,
                                     occurred_at=datetime.now(), clip_key="c",
                                     metadata_key="m"))
        session.commit()
        session.close()
        reviews, misses = thresholds.history(1, 2, "t", "model")
        self.assertEqual((sorted(reviews), misses), ([(55, False), (90, True)], 0))


class CodeRulesInTheWorker(TempData):
    """The camera worker raising alerts for code rules, with the detector stubbed."""

    def rule(self, checks, duration=0, zone=None):
        return rules.Rule(5, "No fire", "No fire.", "universal", None, zone, duration,
                          engine.plan(checks), ("fire",))

    def drive(self, rule, objects, ticks=4, zones=()):
        cam = worker.CameraWorker(1)
        raised, checked = [], []
        with mock.patch.object(worker.objects.detectors, "ready", return_value=True), \
                mock.patch.object(worker.objects.detectors, "detect", return_value=objects), \
                mock.patch.object(cam, "_raise_violation",
                                  side_effect=lambda c, *a, **k: raised.append(c)), \
                mock.patch.object(worker._verify_pool, "submit",
                                  side_effect=lambda fn, c, *a: checked.append(c)):
            code, model = cam._split_rules([rule], list(zones))
            for _ in range(ticks):
                cam._next_code_at = 0
                if code:
                    cam._check_code(FRAME, [], code, time.time(), list(zones))
        return code, model, raised, checked

    def test_a_tested_model_alerts_without_the_cloud_once(self):
        fire = [Detection("fire", (10, 10, 50, 50), 0.9, trusted=True)]
        _, _, raised, checked = self.drive(
            self.rule([{"primitive": "presence", "object": "fire"}]), fire)
        self.assertEqual((len(raised), len(checked)), (1, 0))

    def test_a_general_model_is_double_checked(self):
        fire = [Detection("fire", (10, 10, 50, 50), 0.9)]
        _, _, raised, checked = self.drive(
            self.rule([{"primitive": "presence", "object": "fire"}]), fire)
        self.assertEqual((len(raised), len(checked)), (0, 1))

    def test_duration_is_waited_for(self):
        fire = [Detection("fire", (10, 10, 50, 50), 0.9, trusted=True)]
        _, _, raised, _ = self.drive(
            self.rule([{"primitive": "presence", "object": "fire"}], duration=30), fire)
        self.assertEqual(raised, [])

    def test_undrawn_zone_goes_to_the_model(self):
        code, model, _, _ = self.drive(
            self.rule([{"primitive": "zone_containment", "zone": "bay"}], zone="bay"), [])
        self.assertEqual((len(code), len(model)), (0, 1))

    def test_a_detector_that_is_not_ready_leaves_the_rule_to_the_model(self):
        cam = worker.CameraWorker(1)
        rule = self.rule([{"primitive": "presence", "object": "fire"}])
        with mock.patch.object(worker.objects.detectors, "ready", return_value=False):
            self.assertEqual(cam._split_rules([rule], []), ([], [rule]))


class SiteTypeTest(unittest.TestCase):
    def setUp(self):
        self.before = config.SITE_TYPE

    def tearDown(self):
        config.SITE_TYPE = self.before

    def test_office_checks_no_ppe_and_words_the_models_for_an_office(self):
        config.SITE_TYPE = "office"
        self.assertEqual(site.ppe_items(), [])
        self.assertIn("office CCTV", judge.system_prompt())
        self.assertIn("watch an office", rule_compiler._system_prompt())

    def test_industrial_keeps_ppe(self):
        config.SITE_TYPE = "industrial"
        self.assertEqual(site.ppe_items(), config.SCENE_PPE)
        self.assertIn("factory CCTV", judge.system_prompt())

    def test_office_areas_alone_need_no_model_scan_but_gates_do(self):
        config.SITE_TYPE = "office"
        area, gate = SimpleNamespace(kind="area"), SimpleNamespace(kind="exit")
        self.assertFalse(site.scan_needed_for([area]))
        self.assertTrue(site.scan_needed_for([area, gate]))
        self.assertFalse(site.scan_needed_for([]))

    def test_unknown_choice_is_refused(self):
        with self.assertRaises(settings_store.SettingError):
            settings_store.coerce(settings_store.BY_KEY["site_type"], "moon base")


class DeskActivityTest(unittest.TestCase):
    def setUp(self):
        self.before = config.SITE_TYPE
        config.SITE_TYPE = "office"
        self.zone = Zone(1, "desks", "desk", ((0, 0), (1, 0), (1, 1), (0, 1)))

    def tearDown(self):
        config.SITE_TYPE = self.before

    def test_only_office_areas_on_an_office_site(self):
        area = Zone(2, "lobby", "area", self.zone.polygon)
        self.assertEqual(activity.desk_zones([self.zone, area]), [self.zone])
        config.SITE_TYPE = "industrial"
        self.assertEqual(activity.desk_zones([self.zone]), [])

    def test_phone_must_be_at_a_hand_or_the_head(self):
        keypoints = np.zeros((17, 3))
        keypoints[activity.R_WRIST] = (100, 200, 0.9)
        box = (50, 50, 250, 450)
        self.assertTrue(activity.holding_phone(box, keypoints, [(90, 190, 110, 215)]))
        self.assertFalse(activity.holding_phone(box, keypoints, [(200, 420, 230, 440)]))

    def test_time_is_split_between_desk_phone_and_away(self):
        person = SimpleNamespace(track_id=5, box=(10, 10, 60, 90), keypoints=np.zeros((17, 3)))
        frame = np.zeros((100, 100, 3), np.uint8)
        monitor = activity.DeskMonitor(99)
        no_models = resolver.Day(engine=FakeFaces(ready=False), staff=dict)
        with mock.patch.object(activity.resolver, "day", no_models), \
                mock.patch.object(activity.objects.detectors, "ready", return_value=True), \
                mock.patch.object(activity, "_phones_near", return_value=[]), \
                mock.patch.object(activity, "holding_phone", side_effect=[False, False, True]):
            now = time.time()
            for i in range(3):
                monitor.read(now - 6 + i * 2, frame, [person], [self.zone])
            monitor.read(now + 2, frame, [], [self.zone])
        desk, phone, away = next(iter(monitor._pending.values()))
        self.assertEqual((desk, phone), (2, 2))
        self.assertGreater(away, 0)


def unit(i):
    v = np.zeros(8, np.float32)
    v[i] = 1.0
    return v


class FakeFaces:
    """Stands in for the three models: the picture's colours say who and what is seen.
    Blue channel = clothes (0-7), green channel = face (1-7, 0 = no face visible)."""

    def __init__(self, ready=True):
        self.is_ready = ready

    def ready(self):
        return self.is_ready

    def body_vector(self, crop):
        return unit(int(crop[-1, 0, 0]))

    def faces(self, head):
        if not head[0, 0, 1]:
            return []
        return [np.array([0, 0, 60, 60] + [0] * 11, np.float32)]

    def face_vector(self, head, face):
        return unit(int(head[0, 0, 1]))


class IdentityTest(unittest.TestCase):
    def setUp(self):
        self.staff = {}
        self.day = resolver.Day(engine=FakeFaces(), staff=lambda: self.staff)

    def see(self, *who, day="d1", camera=1):
        """who = (track id, clothes, face). -> {track id: name shown}"""
        frame = np.zeros((400, 1200, 3), np.uint8)
        people = []
        for slot, (track, clothes, face) in enumerate(who):
            x = slot * 200
            frame[0:400, x:x + 100] = (clothes, face, 0)
            people.append(SimpleNamespace(track_id=track, box=(x, 40, x + 100, 340)))
        found = self.day.resolve(day, camera, frame, people)
        return {t: self.day.name(i) for t, i in found.items()}

    def settle(self, *who, **kw):
        for _ in range(resolver.SETTLE):
            names = self.see(*who, **kw)
        return names

    def test_a_new_track_in_the_same_clothes_is_the_same_person(self):
        self.assertEqual(self.settle((1, 3, 0))[1], "Unknown 1")
        self.see()                                          # walks out
        self.assertEqual(self.see((9, 3, 0))[9], "Unknown 1")
        self.assertEqual(self.see((9, 3, 0), camera=2)[9], "Unknown 1")

    def test_different_clothes_are_someone_else(self):
        self.settle((1, 3, 0))
        self.assertEqual(self.settle((2, 4, 0))[2], "Unknown 2")

    def test_two_people_in_one_picture_never_share_an_identity(self):
        self.settle((1, 3, 0))
        names = self.settle((1, 3, 0), (2, 3, 0))
        self.assertNotEqual(names[1], names[2])

    def test_a_face_names_someone_and_clothes_carry_the_name(self):
        self.staff = {7: ("Asha", np.stack([unit(2)]))}
        self.assertEqual(self.see((1, 3, 2))[1], "Asha")    # an exact match needs one look
        self.see()
        self.assertEqual(self.see((8, 3, 0))[8], "Asha")    # back turned, new track
        self.assertEqual(next(iter(self.day.people.values())).by, "clothing")

    def test_an_unknown_who_shows_their_face_takes_the_name(self):
        self.staff = {7: ("Asha", np.stack([unit(2)]))}
        self.assertEqual(self.settle((1, 3, 0))[1], "Unknown 1")
        self.assertEqual(self.see((1, 3, 2))[1], "Asha")
        self.assertEqual(len(self.day.people), 1)

    def test_a_face_overrules_matching_clothes(self):
        self.staff = {7: ("Asha", np.stack([unit(2)]))}
        self.see((1, 3, 2))
        self.see()
        self.assertEqual(self.see((8, 3, 0))[8], "Asha")    # same jacket ...
        for _ in range(resolver.FACE_VOTES):
            names = self.see((8, 3, 5))                     # ... but another face
        self.assertTrue(names[8].startswith("Unknown"), names)
        self.assertTrue(self.see((8, 3, 5))[8].startswith("Unknown"))

    def test_someone_removed_from_the_list_is_no_longer_named(self):
        self.staff = {7: ("Asha", np.stack([unit(2)]))}
        self.see((1, 3, 2))
        self.staff = {}
        self.assertNotEqual(self.see((1, 3, 0))[1], "Asha")

    def test_passers_by_who_never_became_anyone_are_dropped(self):
        self.settle((1, 3, 0))
        self.see((2, 4, 0))                                 # one glimpse
        with mock.patch.object(resolver.time, "monotonic",
                               return_value=time.monotonic() + resolver.TRACK_KEEP + 1):
            self.see()
        self.assertEqual([i.number for i in self.day.people.values()], [1])

    def test_a_new_day_forgets_everyone(self):
        self.settle((1, 3, 0))
        self.settle((2, 4, 0))
        self.assertEqual(self.settle((5, 4, 0), day="d2")[5], "Unknown 1")


class EnrolmentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = create_engine(f"sqlite:///{Path(self.tmp.name) / 't.db'}")
        db.Base.metadata.create_all(self.engine)
        self.old_bind = db.SessionLocal.kw["bind"]
        db.SessionLocal.configure(bind=self.engine)
        store.invalidate()
        self.session = db.SessionLocal()
        ok, png = cv2.imencode(".png", np.full((200, 200, 3), 120, np.uint8))
        self.photo = png.tobytes()

    def tearDown(self):
        self.session.close()
        db.SessionLocal.configure(bind=self.old_bind)
        store.invalidate()
        self.engine.dispose()
        self.tmp.cleanup()

    def add(self, member, faces, vector=None):
        with mock.patch.object(store.models, "faces", return_value=faces), \
                mock.patch.object(store.models, "face_vector", return_value=vector):
            return store.add_photo(self.session, member, self.photo)

    def test_only_one_clear_face_is_accepted_and_it_is_stored_encrypted(self):
        member = store.add_member(self.session, "Asha", "admin")
        face = np.array([10, 10, 100, 100] + [0] * 11, np.float32)
        small = np.array([10, 10, 40, 40] + [0] * 11, np.float32)
        for faces in ([], [face, face], [small]):
            with self.assertRaises(ValueError):
                self.add(member, faces)
        row = self.add(member, [face], unit(2))
        self.assertNotEqual(row.vector.encode(), unit(2).tobytes())
        name, vectors = store.gallery()[member.id]
        self.assertEqual(name, "Asha")
        np.testing.assert_array_equal(vectors[0], unit(2))

        other = store.add_member(self.session, "Ravi", "admin")
        with self.assertRaises(ValueError):                 # Asha's face again
            self.add(other, [face], unit(2))

        store.remove_member(self.session, member)
        self.assertEqual(store.gallery(), {})
        self.assertEqual(self.session.query(db.StaffFace).count(), 0)


class SafetyLabelTest(TempData):
    """Claude labels safety equipment; people hold it to account."""

    PERSON = (100, 50, 200, 350)
    HELMET = (120, 50, 180, 90)

    def sample(self, test=False, audit=False):
        while True:
            sid = dataset.save(np.zeros((400, 400, 3), np.uint8), 1, None, safety.ITEMS)
            if train.is_test(sid) == test and dataset.is_audit(sid) == audit:
                return sid
            dataset.delete(sid)

    def reply(self, candidate="yes", **person):
        worn = {name: "not_worn" for name in safety.ITEMS}
        worn.update(person)
        return {"candidates": {"C1": candidate}, "people": {"P1": worn}}

    def judged(self, reply, found=None):
        found = [("safety_helmet", self.HELMET)] if found is None else found
        accepted, complete = autolabel.judge_answers(reply, [self.PERSON], found)
        return accepted, set(safety.ITEMS) - set(complete)

    def test_only_clear_and_fully_boxed_items_are_finished(self):
        accepted, open_ = self.judged(self.reply(safety_helmet="worn"))
        self.assertEqual((len(accepted), open_), (1, set()))
        self.assertEqual(self.judged(self.reply("unsure"))[1], {"safety_helmet"})
        # worn but the detector never proposed it: not "nothing there"
        self.assertEqual(self.judged(self.reply(safety_vest="worn"))[1], {"safety_vest"})
        one_glove = [("safety_gloves", (110, 200, 130, 220))]
        self.assertEqual(self.judged(self.reply(safety_gloves="worn"), one_glove)[1],
                         {"safety_gloves"})
        self.assertEqual(self.judged({})[1], set(safety.ITEMS))         # no answer: unsure

    def test_test_frames_are_never_sent_and_the_daily_limit_holds(self):
        self.sample(test=True)
        ids = {self.sample() for _ in range(3)}
        self.assertEqual(set(autolabel.waiting()), ids)
        with mock.patch.object(config, "LABELS_PER_DAY", 2), \
                mock.patch.object(autolabel, "propose", return_value=([self.PERSON], [])), \
                mock.patch.object(autolabel, "_ask", return_value=self.reply()) as ask:
            autolabel.run(autolabel.waiting())
        self.assertEqual((ask.call_count, autolabel.used_today()), (2, 2))

    def test_claudes_labels_train_only_after_blind_checks_agree(self):
        box = [{"object": "safety_helmet", "box": [0.3, 0.1, 0.45, 0.2]}]
        other = self.sample()
        dataset.set_auto(other, box, ["safety_helmet"])
        self.assertEqual(train.examples(dataset.all_samples(), "helmet"), [])
        with mock.patch.object(config, "MIN_AUDITS", 2):
            for _ in range(2):
                sid = self.sample(audit=True)
                dataset.set_auto(sid, box, ["safety_helmet"])
                dataset.set_labels(sid, box, ["safety_helmet"])
            self.assertEqual(dataset.trusted(), {"safety_helmet"})
            self.assertIn(other, dict(train.examples(dataset.all_samples(), "helmet")))
            sid = self.sample(audit=True)
            dataset.set_auto(sid, box, ["safety_helmet"])
            dataset.set_labels(sid, [], ["safety_helmet"])      # the person saw no helmet
            self.assertEqual(dataset.trusted(), set())

    def test_training_starts_only_on_enough_new_labels(self):
        def labelled(test):
            sid = self.sample(test=test)
            dataset.set_labels(sid, [{"object": "safety_vest", "box": [0.1, 0.1, 0.5, 0.5]}],
                               ["safety_vest"])
        with mock.patch.object(config, "MIN_TRAIN", 2), mock.patch.object(config, "MIN_TEST", 1), \
                mock.patch.object(config, "RETRAIN_EVERY", 2), \
                mock.patch.object(registry, "candidates", return_value={}):
            labelled(False)
            labelled(False)
            self.assertIsNone(auto.due())                       # no test frame yet
            labelled(True)
            self.assertEqual(auto.due(), ("safety_vest", 2))
            auto._state_path().write_text('{"safety_vest": 2}', encoding="utf-8")
            labelled(False)
            self.assertIsNone(auto.due())                       # only one new frame
            labelled(False)
            self.assertEqual(auto.due(), ("safety_vest", 4))

    def test_a_new_model_waits_for_approval(self):
        self.assertTrue(train.passes((0.5, 0.6, 3), (0.6, 0.6, 3)))
        self.assertFalse(train.passes((0.5, 0.6, 3), (0.9, 0.5, 0)))       # finds fewer
        self.assertFalse(train.passes((0.5, 0.6, 3), (0.9, 0.9, 4)))       # imagines more
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder)
        with mock.patch.object(registry, "MODELS_DIR", folder), \
                mock.patch.object(registry, "PATH", folder / "registry.json"):
            (folder / "new.onnx").write_bytes(b"x")
            registry.set_candidate("safety_helmet", folder / "new.onnx", 0.8, 0.5)
            self.assertIsNone(registry.active("safety_helmet"))
            registry.approve("safety_helmet")
            self.assertEqual(registry.active("safety_helmet").name, "new.onnx")
            self.assertEqual(registry.candidates(), {})


class PersonTagTest(TempData):
    """Industrial sites: one unnamed number per person on every camera."""

    def setUp(self):
        super().setUp()
        for name, value in (("SITE_TYPE", "industrial"), ("PERSON_TAGS", True),
                            ("TAG_KEEP_HOURS", 24)):
            patch = mock.patch.object(config, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.registry = tags.Registry(engine=FakeFaces())
        self.now = time.time()

    def see(self, *who, camera=1, times=1):
        """who = (track id, clothes, face). -> {track id: person number}"""
        frame = np.zeros((400, 1200, 3), np.uint8)
        people = []
        for slot, (track, clothes, face) in enumerate(who):
            x = slot * 200
            frame[0:400, x:x + 100] = (clothes, face, 0)
            people.append(SimpleNamespace(track_id=track, box=(x, 40, x + 100, 340)))
        for _ in range(times):
            self.now += 0.5
            found = self.registry.resolve(camera, frame, people, self.now)
        return found

    def settle(self, *who, camera=1):
        return self.see(*who, camera=camera, times=resolver.SETTLE)

    def test_one_number_across_tracks_and_cameras_and_a_restart(self):
        self.assertIsNone(self.see((1, 3, 0))[1])           # not from one glimpse
        self.assertEqual(self.settle((1, 3, 0))[1], 1)
        self.see()
        self.assertEqual(self.settle((9, 3, 0))[9], 1)
        self.assertEqual(self.settle((4, 3, 0), camera=2)[4], 1)
        self.assertEqual(self.settle((2, 4, 0), camera=2)[2], 2)
        self.registry = tags.Registry(engine=FakeFaces())   # the server restarted
        self.assertEqual(self.settle((7, 4, 0), camera=3)[7], 2)

    def test_two_people_in_one_picture_get_two_numbers(self):
        found = self.settle((1, 3, 0), (2, 3, 0))
        self.assertEqual(sorted(found.values()), [1, 2])

    def test_two_numbers_that_fit_equally_never_make_a_third(self):
        self.settle((1, 3, 0), (2, 3, 0))
        self.see()
        self.assertEqual(self.settle((9, 3, 0), camera=2)[9], 1)
        self.assertEqual(len(self.registry.people), 2)

    def test_a_face_joins_two_numbers_and_the_first_one_stays(self):
        self.settle((1, 3, 2))
        self.settle((2, 4, 0), camera=2)                    # other clothes, face unseen
        self.registry.sighting(2, 2, self.now)
        self.assertEqual(self.see((2, 4, 2), camera=2)[2], 1)
        session = db.SessionLocal()
        self.assertEqual([r.tag_id for r in session.query(db.PersonSighting)], [1])
        self.assertEqual(session.query(db.PersonTag).count(), 1)
        session.close()

    def test_records_are_encrypted_and_expire_and_numbers_are_not_reused(self):
        self.settle((1, 3, 0))
        self.registry.sighting(1, 1, self.now)
        self.registry.set_clip(1, 1, b"not really a clip")
        session = db.SessionLocal()
        self.assertNotIn("not really", session.query(db.PersonSighting).one().clip)
        session.close()
        self.registry.purge(self.now + 25 * 3600, force=True)
        session = db.SessionLocal()
        self.assertEqual((session.query(db.PersonTag).count(),
                          session.query(db.PersonSighting).count()), (0, 0))
        session.close()
        self.assertEqual(self.settle((5, 3, 0))[5], 2)

    def test_alert_texts_use_person_numbers(self):
        text = worker._renumber("Person #7 has no helmet, unlike #8", {7: 2}, 7)
        self.assertEqual(text, "Person #2 has no helmet, unlike a person")

    def test_a_face_too_small_in_the_sub_stream_is_read_from_the_main_one(self):
        small = np.zeros((200, 300, 3), np.uint8)
        sharp = np.zeros((800, 1200, 3), np.uint8)
        sharp[:, :, 1] = 4                                  # a face only the sharp picture has
        p = SimpleNamespace(track_id=1, box=(100, 20, 150, 180))
        seen = SimpleNamespace(
            faces=lambda head: ([np.array([head.shape[1] / 2 - 30, 10, 60, 60] + [0] * 11)]
                                if head[0, 0, 1] else []),
            face_vector=lambda head, face: unit(int(head[0, 0, 1])))
        self.assertIsNone(resolver.face_look(seen, small, p))
        np.testing.assert_array_equal(resolver.face_look(seen, small, p, sharp), unit(4))
        seen.faces = lambda head: [np.array([0, 10, 45, 45] + [0] * 11)]    # a neighbour
        self.assertIsNone(resolver.face_look(seen, small, p, sharp))

    def test_not_on_an_office_site(self):
        config.SITE_TYPE = "office"
        self.assertFalse(tags.enabled())


if __name__ == "__main__":
    unittest.main()
