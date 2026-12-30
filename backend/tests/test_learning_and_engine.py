"""Code rule engine, compiler routing, threshold tuning, samples and the model gate.

    python -m unittest discover -s tests            (from backend/)

No camera, model download or API call. The database is a temporary file.
"""
import json
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np
from sqlalchemy import create_engine

from app import db, rule_compiler, settings_store, site
from app.detector import config, engine, judge, rules, worker
from app.detector.engine import Detection
from app.learning import dataset, registry, thresholds, train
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


if __name__ == "__main__":
    unittest.main()
