"""Labelling frames, and seeing what the learning loop has changed."""
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from app.db import Camera, SafetyPrompt, Violation, get_db
from app.detector import config
from app.learning import autolabel, dataset, registry, safety, shadow, thresholds, train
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


def _state_of(row: dict) -> str:
    """labelled (by a person), claude (finished by Claude, open to correction) or unlabelled."""
    if row.get("labels") is not None:
        return "labelled"
    auto = row.get("auto")
    wanted = {safety.canonical(o) for o in row.get("objects") or []}
    if auto and wanted <= set(auto["objects"]) and not dataset.is_audit(row["id"]):
        return "claude"
    return "unlabelled"


@router.post("/autolabel")
def autolabel_start():
    return autolabel.start()


@router.post("/candidates/{name}/approve")
def approve_model(name: str, force: bool = False):
    found = registry.candidates().get(name)
    if not found:
        raise HTTPException(status_code=404, detail="No new model for this item")
    seen = shadow.stats().get(name) or {}
    frames = seen.get("frames", 0) if seen.get("model") == found["model"] else 0
    if frames < config.SHADOW_FRAMES and not force:
        raise HTTPException(status_code=409, detail=f"Tried on {frames} of {config.SHADOW_FRAMES} "
                                                    "live frames so far")
    return {"model": registry.approve(name)}


@router.post("/candidates/{name}/reject")
def reject_model(name: str):
    try:
        registry.reject(name)
    except KeyError:
        raise HTTPException(status_code=404, detail="No new model for this item")
    return {"message": "Removed"}


@router.get("/samples")
def list_samples(state: str = "unlabelled", limit: int = 30, db: Session = Depends(get_db)):
    reviews = dict(db.query(Violation.sample_id, Violation.review)
                   .filter(Violation.sample_id.isnot(None)).all())
    rows = dataset.all_samples()
    rows = [dict(r, review=reviews.get(r["id"]),
                 blind=train.is_test(r["id"]) or (bool(r.get("auto")) and dataset.is_audit(r["id"])))
            for r in rows if _state_of(r) == state]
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
    checks, trusted = dataset.agreement(), dataset.trusted()
    waiting, seen = registry.candidates(), shadow.stats()
    names = sorted({safety.canonical(n) for n in names} | set(safety.ITEMS))
    objects = []
    for name in names:
        found = train.examples(rows, name)
        with_it = [i for i, boxes in found if boxes]
        test = sum(1 for i in with_it if train.is_test(i))
        entry = models.get(name) or {}
        objects.append({"object": name, "labelled": len(found),
                        "train": len(with_it) - test, "test": test,
                        "need_train": config.MIN_TRAIN, "need_test": config.MIN_TEST,
                        "model": entry.get("active"), "score": entry.get("score"),
                        "agreed": checks.get(name, (0, 0))[0], "checks": checks.get(name, (0, 0))[1],
                        "trusted": name in trusted,
                        "candidate": _candidate(name, waiting, seen)})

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
    return {"objects": objects, "thresholds": tuned, "labelling": autolabel.progress(),
            "need_checks": config.MIN_AUDITS, "need_shadow": config.SHADOW_FRAMES}


def _candidate(name: str, waiting: dict, seen: dict) -> dict | None:
    found = waiting.get(name)
    if not found:
        return None
    row = seen.get(name) or {}
    if row.get("model") != found["model"]:
        row = {}
    return {"score": found["score"], "beat": found["beat"],
            **{k: row.get(k, 0) for k in ("frames", "same", "more", "fewer")}}


class _RuleRef:
    def __init__(self, rule_id, title):
        self.id, self.title = rule_id, title
