"""Decide rules in code, from what the local detectors see.

A confirmed compiled rule is checked here when geometry can answer it:

    a person inside a zone / during a time window
    a person lying down (pose)
    how many of something there are
    a person close to an object          (approximate: measured in the picture)
    an object being there at all         (the model double-checks these)
    a forbidden item on a person         (the model double-checks these)

Everything else goes to the model: plain rules, visual questions, "has it changed"
checks, and anything that depends on an object being ABSENT - a detector that
misses a helmet must never be read as "no helmet".

Pure logic: no database, camera or model, so it can be tested on its own.
"""
from dataclasses import dataclass

from app.detector.judge import Hit
from app.zones import feet_point

PERSON = "person"


def phrase(name: str) -> str:
    """"safety_helmet" -> "safety helmet" (what a detector is asked to find)."""
    return name.replace("_", " ").strip()


@dataclass(frozen=True)
class Detection:
    name: str                                   # object name, as in the rule
    box: tuple[float, float, float, float]      # x1, y1, x2, y2 in pixels
    score: float                                # 0-1
    trusted: bool = False                       # from a model that may alert on its own


@dataclass(frozen=True)
class Plan:
    """How one compiled rule is decided in code."""
    objects: frozenset[str]                     # what the object detector must find
    checks: tuple[dict, ...]


def plan(checks, fallback_question=None) -> Plan | None:
    """The code plan for a rule's checks, or None when the model has to judge it."""
    if fallback_question or not checks:
        return None
    objects: set[str] = set()
    decisive = zoned = False
    for c in checks:
        kind = c.get("primitive")
        if kind in ("time_window", "zone_containment"):
            zoned = zoned or kind == "zone_containment"
        elif kind == "posture":
            decisive = True
        elif kind in ("count", "proximity", "presence"):
            objects.add(c["object"])
            decisive = True
        elif kind == "object_overlap" and not c.get("negate"):
            objects.add(c["object"])
            decisive = True
        else:                                   # state, absence, anything unknown
            return None
    if not decisive and not zoned:              # a time window alone says nothing
        return None
    objects.discard(PERSON)                     # people come from the pose tracker
    return Plan(frozenset(objects), tuple(checks))


def _center(box):
    return (box[0] + box[2]) / 2, (box[1] + box[3]) / 2


def _region(person_box, region: str):
    """The part of a person's box an item would be on."""
    x1, y1, x2, y2 = person_box
    h, w = y2 - y1, x2 - x1
    top, bottom = {
        "head": (0.0, 0.3), "face": (0.0, 0.3), "torso": (0.15, 0.65),
        "hand": (0.25, 0.85), "feet": (0.8, 1.05),
    }.get(region, (0.0, 1.0))
    return x1 - 0.15 * w, y1 + top * h - 0.05 * h, x2 + 0.15 * w, y1 + bottom * h + 0.05 * h


def _inside(point, box) -> bool:
    return box[0] <= point[0] <= box[2] and box[1] <= point[1] <= box[3]


def _gap(a, b) -> float:
    """Shortest distance between two boxes, in pixels (0 when they overlap)."""
    dx = max(a[0] - b[2], b[0] - a[2], 0)
    dy = max(a[1] - b[3], b[1] - a[3], 0)
    return (dx * dx + dy * dy) ** 0.5


def _norm(box, width: int, height: int) -> dict:
    def clip(v):
        return int(max(0, min(1000, round(v))))
    return {"xmin": clip(box[0] / width * 1000), "ymin": clip(box[1] / height * 1000),
            "xmax": clip(box[2] / width * 1000), "ymax": clip(box[3] / height * 1000)}


def evaluate(rule_id: int, p: Plan, people, objects: list[Detection], zone, shape) -> list[Hit]:
    """What breaks this rule right now. `zone` is the rule's zone on this camera
    (None = the whole picture). `people` have .track_id, .box, .score, .posture."""
    height, width = shape[:2]

    def in_zone(box) -> bool:
        return zone is None or zone.contains(*feet_point(box, width, height))

    kinds = {c["primitive"]: c for c in p.checks}
    here = [x for x in people if in_zone(x.box)]
    found: dict[str, list[Detection]] = {}
    for d in objects:
        found.setdefault(d.name, []).append(d)

    def hit(target, score, text, box):
        return Hit(rule_id, target, int(round(max(0.0, min(1.0, score)) * 100)), text,
                   _norm(box, width, height), by="code")

    # --- counting: a fact about the scene -------------------------------------
    if "count" in kinds:
        c = kinds["count"]
        if c["object"] == PERSON:
            things = [(x.box, x.score) for x in here]
        else:
            things = [(d.box, d.score) for d in found.get(c["object"], []) if in_zone(d.box)]
        n = len(things)
        broken = n > c["limit"] if c["op"] == "more_than" else n < c["limit"]
        if not broken:
            return []
        boxes = [b for b, _ in things] or [(0, 0, width, height)]
        around = (min(b[0] for b in boxes), min(b[1] for b in boxes),
                  max(b[2] for b in boxes), max(b[3] for b in boxes))
        score = min((s for _, s in things), default=1.0)
        return [hit(None, score, f"{n} {phrase(c['object'])} counted, the rule allows "
                    f"{'at most' if c['op'] == 'more_than' else 'no fewer than'} {c['limit']}",
                    around)]

    # --- an object that should not be there (not tied to one person) -----------
    presence = kinds.get("presence")
    if presence:
        things = [d for d in found.get(presence["object"], []) if in_zone(d.box)]
        if not things:
            return []
        best = max(things, key=lambda d: d.score)
        return [hit(None, best.score, f"{phrase(best.name)} detected", best.box)]

    # --- everything else is about people --------------------------------------
    posture = kinds.get("posture")
    near = kinds.get("proximity")
    item = kinds.get("object_overlap")
    hits: list[Hit] = []
    for x in here:
        score, parts = x.score, []
        if posture:
            if x.posture != "fallen":
                continue
            parts.append("lying down")
        if near:
            height_px = max(1.0, x.box[3] - x.box[1])
            close = [d for d in found.get(near["object"], [])
                     if _gap(x.box, d.box) / height_px <= near["max_distance"]]
            if not close:
                continue
            best = max(close, key=lambda d: d.score)
            score = best.score
            parts.append(f"close to a {phrase(best.name)} (judged from the picture)")
        if item:
            area = _region(x.box, item.get("region", "any"))
            on = [d for d in found.get(item["object"], []) if _inside(_center(d.box), area)]
            if not on:
                continue
            score = max(d.score for d in on)
            parts.append(f"with a {phrase(item['object'])}")
        if zone is not None:
            parts.append(f"inside {zone.name}")
        hits.append(hit(x.track_id, score, "Person " + ", ".join(parts or ["present"]), x.box))
    return hits


def needs_check(p: Plan, objects: list[Detection]) -> bool:
    """True when a code hit must be confirmed by the model before it alerts:
    it rests on an object found by a model that was never tested on this site."""
    if not p.objects:
        return False                            # people and pose only
    return not all(d.trusted for d in objects if d.name in p.objects)
