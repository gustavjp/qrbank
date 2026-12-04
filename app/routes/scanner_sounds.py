from __future__ import annotations

import re
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile

from app.auth_context import current_user_from_request
from app.csrf import csrf_token_for_request, set_csrf_cookie, validate_csrf
from app.database import get_db
from app.models.audit import AdminAuditEvent
from app.models.scan_sound import ClassroomScanSound, ClassroomScanSoundPreset
from app.services.classrooms import ClassroomNotFoundError, require_classroom_access
from app.services.scan_sounds import (
    CUES, DEFAULT_NOTES, MAX_SOUND_BYTES, PRESETS, default_sound, validate_sound,
)
from app.web import templates


router = APIRouter(prefix="/classrooms/{classroom_id}/scanner-sounds", tags=["scanner sounds"])


def _access(request: Request, db: Session, classroom_id: uuid.UUID, *, owner: bool = False):
    user = current_user_from_request(request, db)
    if user is None:
        raise HTTPException(status_code=401, detail="sign in required")
    try:
        access = require_classroom_access(db, user_id=user.id, classroom_id=classroom_id)
    except ClassroomNotFoundError:
        raise HTTPException(status_code=404, detail="classroom not found") from None
    if owner and access.membership.role != "owner":
        raise HTTPException(status_code=403, detail="owner permission is required")
    return user, access


def _page(request: Request, db: Session, classroom, *, saved=False, error=None):
    uploads = set(db.scalars(select(ClassroomScanSound.cue).where(
        ClassroomScanSound.classroom_id == classroom.id,
    )))
    selected = dict(db.execute(select(ClassroomScanSoundPreset.cue, ClassroomScanSoundPreset.preset).where(
        ClassroomScanSoundPreset.classroom_id == classroom.id,
    )).tuples().all())
    current = {cue: selected.get(cue, "custom" if cue in uploads else "classic") for cue in CUES}
    token = csrf_token_for_request(request)
    response = templates.TemplateResponse(
        request=request, name="scanner_sounds.html",
        context={"classroom": classroom, "cues": CUES, "current": current,
                 "uploads": uploads, "presets": PRESETS,
                 "csrf_token": token, "saved": saved, "error": error},
        status_code=400 if error else 200,
    )
    set_csrf_cookie(response, token)
    response.headers["Cache-Control"] = "private, no-store"
    return response


@router.get("")
def sound_settings(classroom_id: uuid.UUID, request: Request, saved: bool = False,
                   db: Session = Depends(get_db)):
    _, access = _access(request, db, classroom_id, owner=True)
    return _page(request, db, access.classroom, saved=saved)


@router.api_route("/{cue}.wav", methods=["GET", "HEAD"])
def sound_audio(classroom_id: uuid.UUID, cue: str, request: Request, builtin: bool = False,
                preview: str | None = None, db: Session = Depends(get_db)):
    _access(request, db, classroom_id, owner=preview == "custom")
    if cue not in DEFAULT_NOTES:
        raise HTTPException(status_code=404, detail="sound not found")
    if preview is not None and (cue not in CUES or preview not in {*PRESETS, "custom"}):
        raise HTTPException(status_code=404, detail="sound not found")
    if cue == "neutral" or builtin:
        data = default_sound(cue)
    elif preview in PRESETS:
        data = default_sound(cue, preview)
    elif preview == "custom":
        custom = db.get(ClassroomScanSound, (classroom_id, cue))
        if custom is None:
            raise HTTPException(status_code=404, detail="no custom sound saved")
        data = custom.wav_bytes
    else:
        selection = db.get(ClassroomScanSoundPreset, (classroom_id, cue))
        if selection is not None:
            data = default_sound(cue, selection.preset)
        else:
            custom = db.get(ClassroomScanSound, (classroom_id, cue))
            data = custom.wav_bytes if custom else default_sound(cue)
    headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
               "Accept-Ranges": "bytes"}
    # Mobile audio controls commonly probe the first two bytes before playback.
    matched = re.fullmatch(r"bytes=([0-9]{0,12})-([0-9]{0,12})", request.headers.get("range", ""))
    if matched and any(matched.groups()) and request.method == "GET":
        start, end = matched.groups()
        size = len(data)
        first = int(start) if start else max(0, size - int(end))
        last = min(size - 1, int(end)) if start and end else size - 1
        if first > last:
            return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{size}"})
        headers["Content-Range"] = f"bytes {first}-{last}/{size}"
        return Response(data[first:last + 1], status_code=206, media_type="audio/wav", headers=headers)
    return Response(data, media_type="audio/wav", headers=headers)


@router.post("/{cue}")
async def save_sound(classroom_id: uuid.UUID, cue: str, request: Request,
                     db: Session = Depends(get_db)):
    user, access = _access(request, db, classroom_id, owner=True)
    if cue not in CUES:
        raise HTTPException(status_code=404, detail="sound not found")
    try:
        # Browser forms specify a length; limit the entire request before multipart parsing.
        length = int(request.headers.get("content-length", "0"))
    except ValueError:
        length = 0
    if not 0 < length <= MAX_SOUND_BYTES + 4096:
        return _page(request, db, access.classroom, error="Choose a WAV file no larger than 256 KB.")
    remaining = MAX_SOUND_BYTES + 4096
    preset_filter = (
        ClassroomScanSoundPreset.classroom_id == classroom_id,
        ClassroomScanSoundPreset.cue == cue,
    )
    upload_filter = (ClassroomScanSound.classroom_id == classroom_id, ClassroomScanSound.cue == cue)

    async def bounded_receive():
        nonlocal remaining
        message = await request.receive()
        remaining -= len(message.get("body", b""))
        if remaining < 0:
            raise HTTPException(status_code=413, detail="sound upload is too large")
        return message

    try:
        bounded = Request(request.scope, receive=bounded_receive)
        async with bounded.form(max_files=1, max_fields=3, max_part_size=4096) as form:
            token = form.get("csrf_token")
            validate_csrf(request, token if isinstance(token, str) else "")
            operation = form.get("operation")
            if operation == "upload":
                uploaded = form.get("sound")
                if not isinstance(uploaded, UploadFile):
                    raise ValueError("Choose a WAV file to upload.")
                data = validate_sound(await uploaded.read(MAX_SOUND_BYTES + 1))
                db.execute(delete(ClassroomScanSoundPreset).where(*preset_filter))
                choice = "custom"
                stmt = insert(ClassroomScanSound).values(
                    classroom_id=classroom_id, cue=cue, wav_bytes=data,
                )
                db.execute(stmt.on_conflict_do_update(
                    index_elements=[ClassroomScanSound.classroom_id, ClassroomScanSound.cue],
                    set_={"wav_bytes": stmt.excluded.wav_bytes},
                ))
            elif operation in ("select", "reset"):
                choice = "classic" if operation == "reset" else form.get("choice")
                if not isinstance(choice, str) or choice not in {*PRESETS, "custom"}:
                    raise ValueError("Choose an available scanner sound.")
                if choice == "custom":
                    if db.scalar(select(ClassroomScanSound.cue).where(*upload_filter)) is None:
                        raise ValueError("Upload a custom sound first.")
                    db.execute(delete(ClassroomScanSoundPreset).where(*preset_filter))
                else:
                    stmt = insert(ClassroomScanSoundPreset).values(
                        classroom_id=classroom_id, cue=cue, preset=choice,
                    )
                    db.execute(stmt.on_conflict_do_update(
                        index_elements=[ClassroomScanSoundPreset.classroom_id, ClassroomScanSoundPreset.cue],
                        set_={"preset": stmt.excluded.preset},
                    ))
            elif operation == "remove":
                db.execute(delete(ClassroomScanSound).where(*upload_filter))
                choice = None
            else:
                raise ValueError("Choose a sound, upload a clip, or remove a saved upload.")
        db.add(AdminAuditEvent(
            id=uuid.uuid4(), classroom_id=classroom_id, actor_user_id=user.id,
            event_type="scanner_sound_updated", target_type="classroom", target_id=classroom_id,
            after_json={"cue": cue, "operation": operation, "choice": choice},
        ))
        db.commit()
    except ValueError as exc:
        db.rollback()
        return _page(request, db, access.classroom, error=str(exc))
    except IntegrityError as exc:
        db.rollback()
        if getattr(getattr(exc.orig, "diag", None), "constraint_name", None) == "classroom_archived":
            raise HTTPException(status_code=404, detail="classroom not found") from None
        raise
    return RedirectResponse(f"/classrooms/{classroom_id}/scanner-sounds?saved=1", status_code=303)
