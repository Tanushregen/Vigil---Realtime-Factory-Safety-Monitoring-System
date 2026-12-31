"""Enrolling staff for face recognition. Administrators only."""
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.auth.dependencies import require_admin
from app.db import StaffFace, StaffMember, get_db
from app.identity import store
from app.identity.models import models

router = APIRouter(prefix="/api/people", tags=["people"],
                   dependencies=[Depends(require_admin)])


class NewPerson(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    consent: bool


def _member(db: Session, staff_id: int) -> StaffMember:
    member = db.get(StaffMember, staff_id)
    if not member:
        raise HTTPException(status_code=404, detail="Person not found")
    return member


@router.get("")
def list_people(db: Session = Depends(get_db)):
    photos: dict[int, list[int]] = {}
    for face_id, staff_id in db.query(StaffFace.id, StaffFace.staff_id).order_by(StaffFace.id):
        photos.setdefault(staff_id, []).append(face_id)
    return {
        "models_ready": models.ready(),
        "people": [{"id": m.id, "name": m.name, "consent_by": m.consent_by,
                    "consent_at": m.consent_at.isoformat() + "Z", "photos": photos.get(m.id, [])}
                   for m in db.query(StaffMember).order_by(StaffMember.name)],
    }


@router.post("", status_code=201)
def add_person(body: NewPerson, user=Depends(require_admin), db: Session = Depends(get_db)):
    name = " ".join(body.name.split())
    if not name:
        raise HTTPException(status_code=422, detail="Enter a name.")
    if not body.consent:
        raise HTTPException(status_code=422, detail="Record the person's consent first.")
    if db.query(StaffMember).filter(StaffMember.name == name).first():
        raise HTTPException(status_code=409, detail="Someone with that name is already enrolled.")
    return {"id": store.add_member(db, name, user.name).id}


@router.post("/{staff_id}/photos", status_code=201)
async def add_photo(staff_id: int, request: Request, db: Session = Depends(get_db)):
    """The body is the picture itself."""
    member = _member(db, staff_id)
    if not models.ready():
        raise HTTPException(status_code=503, detail="The face models are still loading. "
                                                    "Try again in a minute.")
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > store.MAX_PHOTO_BYTES:
            raise HTTPException(status_code=413, detail="The photo is larger than 10 MB.")
    try:
        face = await run_in_threadpool(store.add_photo, db, member, bytes(data))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return {"id": face.id}


@router.get("/photos/{face_id}.jpg")
def get_photo(face_id: int, db: Session = Depends(get_db)):
    face = db.get(StaffFace, face_id)
    if not face:
        raise HTTPException(status_code=404, detail="Photo not found")
    return Response(store.thumbnail(face), media_type="image/jpeg",
                    headers={"Cache-Control": "no-store"})


@router.delete("/{staff_id}", status_code=204)
def delete_person(staff_id: int, db: Session = Depends(get_db)):
    store.remove_member(db, _member(db, staff_id))
