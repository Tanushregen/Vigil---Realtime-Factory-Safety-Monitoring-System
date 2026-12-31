"""Industrial sites: the unnamed people followed across cameras (app/identity/tags.py)."""
from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.orm import Session

from app.auth.dependencies import require_admin
from app.crypto import fernet
from app.db import Camera, PersonSighting, PersonTag, get_db
from app.detector import config
from app.identity import tags
from app.identity.models import models

router = APIRouter(tags=["person tags"])


def _iso(moment):
    return moment.isoformat() + "Z"


@router.get("/api/tags", dependencies=[Depends(require_admin)])
def list_tags(db: Session = Depends(get_db)):
    tags.registry.purge()
    cameras = dict(db.query(Camera.id, Camera.name).all())
    people = db.query(PersonTag).order_by(PersonTag.last_seen.desc()).limit(100).all()
    seen: dict[int, list] = {}
    rows = (db.query(PersonSighting.id, PersonSighting.tag_id, PersonSighting.camera_id,
                     PersonSighting.first_seen, PersonSighting.last_seen,
                     PersonSighting.clip.isnot(None))
            .filter(PersonSighting.tag_id.in_([p.id for p in people]))
            .order_by(PersonSighting.first_seen.desc()))
    for sid, tag_id, camera_id, first, last, has_clip in rows:
        seen.setdefault(tag_id, []).append(
            {"id": sid, "camera": cameras.get(camera_id, "Deleted camera"),
             "from": _iso(first), "to": _iso(last), "clip": bool(has_clip)})
    return {
        "enabled": tags.enabled(),
        "models_ready": models.ready() if tags.enabled() else True,
        "keep_hours": config.TAG_KEEP_HOURS,
        "total": db.query(PersonTag).count(),
        "people": [{"person": p.id, "first_seen": _iso(p.first_seen),
                    "last_seen": _iso(p.last_seen), "sightings": seen.get(p.id, [])[:12]}
                   for p in people],
    }


@router.get("/api/tags/clips/{sighting_id}.mp4", dependencies=[Depends(require_admin)])
def get_clip(sighting_id: int, db: Session = Depends(get_db)):
    row = db.get(PersonSighting, sighting_id)
    if not row or not row.clip:
        raise HTTPException(status_code=404, detail="Clip not found")
    return Response(fernet.decrypt(row.clip.encode()), media_type="video/mp4",
                    headers={"Cache-Control": "no-store"})


@router.delete("/api/tags/{person}", status_code=204, dependencies=[Depends(require_admin)])
def delete_tag(person: int):
    tags.registry.delete(person)


@router.delete("/api/tags", status_code=204, dependencies=[Depends(require_admin)])
def delete_all(db: Session = Depends(get_db)):
    for (person,) in db.query(PersonTag.id).all():
        tags.registry.delete(person)


@router.get("/api/cameras/{camera_id}/people")
def live_people(camera_id: int, db: Session = Depends(get_db)):
    camera = db.get(Camera, camera_id)
    if not camera:
        raise HTTPException(status_code=404, detail="Camera not found")
    state = tags.latest(camera_id)
    reason = None
    if not tags.enabled():
        reason = "Following people across cameras is switched off."
    elif not camera.analysis_enabled:
        reason = "Turn analysis on for this camera to follow people."
    elif not models.ready():
        reason = "The models are loading."
    elif state is None:
        reason = "Nobody in view."
    return {"live": reason is None, "reason": reason,
            "people": state["people"] if state and reason is None else []}


@router.get("/api/cameras/{camera_id}/people/frame.jpg")
def live_frame(camera_id: int):
    state = tags.latest(camera_id)
    if state is None:
        raise HTTPException(status_code=404, detail="No live picture")
    return Response(state["jpeg"], media_type="image/jpeg", headers={"Cache-Control": "no-store"})
