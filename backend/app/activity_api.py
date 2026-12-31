"""Live desk activity and today's totals for one camera (see app/activity.py)."""
from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.orm import Session

from app import activity, site
from app.db import Camera, get_db
from app.zones import load_zones

router = APIRouter(prefix="/api/cameras", tags=["activity"])


@router.get("/{camera_id}/activity")
def get_activity(camera_id: int, db: Session = Depends(get_db)):
    camera = db.query(Camera).filter(Camera.id == camera_id).first()
    if not camera:
        raise HTTPException(status_code=404, detail="Camera not found")
    desks = activity.desk_zones(load_zones(camera_id))
    state = activity.latest(camera_id)

    reason = None
    if site.site_type() != "office":
        reason = "Desk activity is only available when the site type is Office."
    elif not desks:
        reason = "Draw a zone of type Office area to start desk activity."
    elif not camera.analysis_enabled:
        reason = "Turn analysis on for this camera to see live activity."
    elif state is None:
        reason = "Waiting for the first reading from the camera."

    totals = activity.today_totals(camera_id)
    empty = {"desk_seconds": 0, "phone_seconds": 0, "away_seconds": 0}
    return {
        "live": reason is None,
        "reason": reason,
        "phones_ready": bool(state and state["phones_ready"]),
        "people": state["people"] if state and reason is None else [],
        "areas": [{"id": z.id, "name": z.name, **totals.get(z.id, empty)} for z in desks],
    }


@router.get("/{camera_id}/activity/frame.jpg")
def get_activity_frame(camera_id: int):
    state = activity.latest(camera_id)
    if state is None:
        raise HTTPException(status_code=404, detail="No live picture")
    return Response(state["jpeg"], media_type="image/jpeg", headers={"Cache-Control": "no-store"})
