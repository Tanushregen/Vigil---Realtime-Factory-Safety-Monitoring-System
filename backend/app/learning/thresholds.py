"""Choose the score an alert needs, per camera and rule, from people's reviews.

A Thompson sampling bandit over a few candidate thresholds. Every reviewed alert
has a known score, so it teaches every candidate at once:

    real alert   a threshold at or under its score would have caught it (success),
                 one above would have lost it (failure)
    false alert  a threshold above its score would have stopped it (success),
                 one at or under would have raised it (failure)
    missed event counts against the stricter thresholds

It is worked out from the database each time, so changing or clearing a verdict
simply changes the result. With fewer than MIN_REVIEWS verdicts the default is
used. Scores under the threshold in force are never alerted, so never reviewed:
report missed events, or the loop cannot see them.
"""
import random
import time
from datetime import date

from app.detector import config

ARMS = {"code": (25, 35, 45, 55, 65, 75), "model": (50, 60, 70, 80, 90)}
CACHE_SECONDS = 300.0

_cache: dict[tuple, tuple[float, int]] = {}


def posteriors(reviews, misses: int, arms, default: int) -> dict[int, tuple[float, float]]:
    """{threshold: (successes, failures)}; `reviews` is [(score, is_real)]."""
    out = {}
    for rank, t in enumerate(arms):
        a, b = (2.0, 1.0) if t == default else (1.0, 1.0)     # lean to the default
        for score, real in reviews:
            if (score >= t) == bool(real):
                a += 1
            else:
                b += 1
        b += misses * rank / max(1, len(arms) - 1)
        out[t] = (a, b)
    return out


def choose(reviews, misses: int, arms, default: int, seed) -> int:
    if len(reviews) + misses < config.BANDIT_MIN_REVIEWS:
        return default
    rng = random.Random(str(seed))
    drawn = {t: rng.betavariate(a, b)
             for t, (a, b) in posteriors(reviews, misses, arms, default).items()}
    return max(drawn, key=drawn.get)


def history(camera_id: int, rule_id: int, title: str, by: str):
    """([(score, is_real)], missed count) for one rule on one camera."""
    from app import storage
    from app.db import MissedEvent, SessionLocal, Violation

    db = SessionLocal()
    try:
        rows = (db.query(Violation.score, Violation.confidence, Violation.review)
                .filter(Violation.camera_id == camera_id, Violation.prompt_id == rule_id,
                        Violation.review.isnot(None),
                        Violation.decided_by == by)
                .all())
        misses = (db.query(MissedEvent)
                  .filter(MissedEvent.camera_id == camera_id,
                          MissedEvent.violation_type.in_([title, storage.slugify(title)]))
                  .count())
    finally:
        db.close()
    reviews = [(s if s is not None else c, review == "true")
               for s, c, review in rows if s is not None or c is not None]
    return reviews, misses


def default_for(by: str) -> int:
    return int(round(config.CODE_MIN_SCORE * 100)) if by == "code" else config.MIN_CONFIDENCE


def threshold(camera_id: int, rule, by: str) -> int:
    """The score an alert of this rule needs right now (re-drawn once a day, or
    when a new verdict arrives)."""
    default = default_for(by)
    if not config.BANDIT:
        return default
    key = (camera_id, rule.id, by)
    cached = _cache.get(key)
    if cached and time.time() - cached[0] < CACHE_SECONDS:
        return cached[1]
    reviews, misses = history(camera_id, rule.id, rule.title, by)
    arms = ARMS[by]
    value = choose(reviews, misses, arms, default,
                   (camera_id, rule.id, by, date.today(), sorted(reviews), misses))
    _cache[key] = (time.time(), value)
    return value
