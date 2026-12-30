"""Labelling frames, and seeing what the learning loop has changed."""
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from app.db import Camera, SafetyPrompt, Violation, get_db
from app.detector import config
from app.learning import dataset, registry, thresholds, train
from app.rule_compiler import normalize_name

router = APIRouter(prefix="/api/learning", tags=["learning"])


class Box(BaseModel):
    object: str = Field(min_length=1, max_length=60)
    box: list[float] = Field(min_length=4, max_length=4)

    @field_validator("object")
    @classmethod
    def _name(cls, value):
        name = normalize_name(value)
        if not name:
            raise ValueError("object needs a name")
        return name

    @field_validator("box")
    @classmethod
    def _inside(cls, b):
        if not (all(0 <= v <= 1 for v in b) and b[2] > b[0] and b[3] > b[1]):
            raise ValueError("box must be [x1, y1, x2, y2] fractions with x2 > x1 and y2 > y1")
        return b


class Labels(BaseModel):
    labels: list[Box] = Field(max_length=200)
    objects: list[str] = Field(default=[], max_length=20)   # everything that was looked for


def _missing():
    return HTTPException(status_code=404, detail="Sample not found")


@router.get("/samples")
def list_samples(state: str = "unlabelled", limit: int = 30, db: Session = Depends(get_db)):
    reviews = dict(db.query(Violation.sample_id, Violation.review)
                   .filter(Violation.sample_id.isnot(None)).all())
    rows = dataset.all_samples()
    want_labelled = state == "labelled"
    rows = [dict(r, review=reviews.get(r["id"])) for r in rows
            if (r.get("labels") is not None) == want_labelled]
    # false alerts teach the most, then frames nobody has judged
    rows.sort(key=lambda r: 0 if r["review"] == "false" else 1)
    cameras = dict(db.query(Camera.id, Camera.name).all())
    for r in rows:
        r["camera_name"] = cameras.get(r.get("camera_id"))
    return {"total": len(rows), "items": rows[:max(1, min(limit, 100))]}


@router.get("/samples/{sample_id}/image")
def sample_image(sample_id: str):
    try:
        return FileResponse(dataset.image_path(sample_id), media_type="image/jpeg")
    except KeyError:
        raise _missing()


@router.put("/samples/{sample_id}/labels")
def label_sample(sample_id: str, body: Labels):
    try:
        return dataset.set_labels(sample_id, [b.model_dump() for b in body.labels],
                                  [n for n in (normalize_name(o) for o in body.objects) if n])
    except KeyError:
        raise _missing()


@router.delete("/samples/{sample_id}")
def delete_sample(sample_id: str):
    try:
        dataset.delete(sample_id)
    except KeyError:
        raise _missing()
    return {"message": "Deleted"}


@router.get("/status")
def status(db: Session = Depends(get_db)):
    rows = dataset.all_samples()
    models = registry.load()
    names = sorted({o for r in rows for o in r.get("objects") or []} | set(models))
    objects = []
    for name in names:
        found = train.examples(rows, name)
        with_it = [i for i, boxes in found if boxes]
        test = sum(1 for i in with_it if train.is_test(i))
        entry = models.get(name) or {}
        objects.append({"object": name, "labelled": len(found),
                        "train": len(with_it) - test, "test": test,
                        "need_train": config.MIN_TRAIN, "need_test": config.MIN_TEST,
                        "model": entry.get("active"), "score": entry.get("score")})

    tuned = []
    cameras = dict(db.query(Camera.id, Camera.name).all())
    prompts = {p.id: p.title for p in db.query(SafetyPrompt).all()}
    pairs = (db.query(Violation.camera_id, Violation.prompt_id, Violation.decided_by)
             .filter(Violation.review.isnot(None), Violation.decided_by.isnot(None),
                     Violation.prompt_id.isnot(None))
             .distinct().all())
    for camera_id, rule_id, by in pairs:
        if camera_id not in cameras or rule_id not in prompts or by not in thresholds.ARMS:
            continue
        reviews, misses = thresholds.history(camera_id, rule_id, prompts[rule_id], by)
        default = thresholds.default_for(by)
        current = thresholds.threshold(camera_id, _RuleRef(rule_id, prompts[rule_id]), by)
        tuned.append({"camera": cameras[camera_id], "rule": prompts[rule_id], "decided_by": by,
                      "reviews": len(reviews), "false": sum(1 for _, real in reviews if not real),
                      "missed": misses, "default": default, "threshold": current,
                      "needed": config.BANDIT_MIN_REVIEWS})
    return {"objects": objects, "thresholds": tuned}


class _RuleRef:
    def __init__(self, rule_id, title):
        self.id, self.title = rule_id, title
