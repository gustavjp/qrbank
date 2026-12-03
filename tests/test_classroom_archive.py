from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.main import app
from app.models.audit import AdminAuditEvent
from app.models.classroom import Classroom, ClassroomMembership, ClassroomSettings
from app.models.financial import FinancialTransaction
from app.models.student import Enrollment
from app.services.auth import (
    create_email_verification_token, create_user_session, register_user, verify_email_token,
)
from app.services.classrooms import archive_classroom, create_classroom_for_owner
from app.services.students import create_student_enrollment


def _teacher(engine):
    with Session(engine) as db, db.begin():
        user = register_user(db, email=f"archive-{uuid.uuid4()}@example.test", password="archive-test-password")
        verified = create_email_verification_token(db, user_id=user.id)
        verify_email_token(db, token=verified.token)
        session = create_user_session(db, user_id=user.id, user_agent="pytest")
        uid, token = user.id, session.token
    client = TestClient(app, follow_redirects=False)
    client.cookies.set(settings.session_cookie_name, token)
    client.get("/dashboard")
    return client, uid


def _classroom(engine, owner, *, teacher=None):
    with Session(engine) as db, db.begin():
        room = create_classroom_for_owner(db, owner_user_id=owner, name="Archive test class", school_year="2026–2027")
        db.get(ClassroomSettings, room.id).starting_balance = 7
        if teacher is not None:
            db.add(ClassroomMembership(id=uuid.uuid4(), classroom_id=room.id, user_id=teacher, role="teacher"))
        db.flush()
        result = create_student_enrollment(
            db, user_id=owner, classroom_id=room.id, student_code="01", display_name=None, notes=None,
        )
        return room.id, result.enrollment.id


def _archive(client, room, *, confirmed="yes", csrf=None):
    return client.post(f"/classrooms/{room}/archive", data={
        "confirmed": confirmed,
        "csrf_token": client.cookies[settings.csrf_cookie_name] if csrf is None else csrf,
    })


def test_owner_archives_and_members_keep_read_only_exports(engine):
    owner_client, owner = _teacher(engine)
    teacher_client, teacher = _teacher(engine)
    stranger_client, _ = _teacher(engine)
    room, enrollment = _classroom(engine, owner, teacher=teacher)
    active = owner_client.get(f"/classrooms/{room}")
    assert "<title>Archive test class · QRBank</title>" in active.text
    assert active.text.count(f'action="/classrooms/{room}/archive"') == 1
    assert "Archive this classroom" not in teacher_client.get(f"/classrooms/{room}").text
    assert owner_client.get(f"/classrooms/{room}/archive").status_code == 404
    assert _archive(teacher_client, room).status_code == 403
    assert _archive(stranger_client, room).status_code == 404
    assert _archive(owner_client, room, confirmed="").status_code == 400
    assert _archive(owner_client, room, csrf="incorrect").status_code == 403
    owner_client.cookies.set(settings.active_classroom_cookie_name, str(room))

    response = _archive(owner_client, room)
    assert response.status_code == 303
    assert "Max-Age=0" in response.headers["set-cookie"]
    assert response.headers["location"] == f"/classrooms/{room}/archive"
    assert _archive(owner_client, room).status_code == 404
    assert owner_client.get(f"/classrooms/{room}/students").status_code == 404
    assert owner_client.get(f"/classrooms/{room}/scan").status_code == 404
    assert "Archived classrooms" in owner_client.get("/dashboard").text

    history = teacher_client.get(f"/classrooms/{room}/archive")
    assert history.status_code == 200 and "Total balance across enrollments: 7" in history.text
    assert history.headers["Cache-Control"] == "private, no-store"
    roster = teacher_client.get(f"/classrooms/{room}/students/export.csv")
    ledger = teacher_client.get(f"/classrooms/{room}/transactions/export.csv")
    assert roster.status_code == 200 and "01" in roster.text
    assert ledger.status_code == 200 and "opening_balance" in ledger.text
    assert stranger_client.get(f"/classrooms/{room}/archive").status_code == 404
    assert stranger_client.get(f"/classrooms/{room}/students/export.csv").status_code == 404
    assert stranger_client.get(f"/classrooms/{room}/transactions/export.csv").status_code == 404
    with Session(engine) as db:
        assert db.get(Enrollment, enrollment).current_balance == 7
        assert db.get(Classroom, room).archived_at is not None
        audit = db.scalar(select(AdminAuditEvent).where(
            AdminAuditEvent.classroom_id == room, AdminAuditEvent.event_type == "classroom_archived"
        ))
        assert audit.actor_user_id == owner and audit.before_json == {"archived_at": None}
        assert db.scalar(select(FinancialTransaction.amount).where(FinancialTransaction.classroom_id == room)) == 7

    with Session(engine) as db, db.begin():
        membership = db.scalar(select(ClassroomMembership).where(
            ClassroomMembership.classroom_id == room, ClassroomMembership.user_id == teacher
        ))
        membership.ended_at = db.get(Classroom, room).archived_at
    assert teacher_client.get(f"/classrooms/{room}/archive").status_code == 404
    assert teacher_client.get(f"/classrooms/{room}/transactions/export.csv").status_code == 404


def test_archive_waits_for_in_flight_write_and_database_rejects_later_write(engine):
    _, owner = _teacher(engine)
    room, enrollment = _classroom(engine, owner)
    started = Event()

    def archive():
        with Session(engine) as db, db.begin():
            started.set()
            archive_classroom(db, user_id=owner, classroom_id=room)

    with ThreadPoolExecutor(max_workers=1) as worker:
        with engine.begin() as before:
            before.execute(update(Enrollment).where(Enrollment.id == enrollment).values(notes="Before archive"))
            pending = worker.submit(archive)
            assert started.wait(3)
            with pytest.raises(TimeoutError):
                pending.result(timeout=0.2)
        pending.result(timeout=5)

    with pytest.raises(IntegrityError) as exc:
        with engine.begin() as after:
            after.execute(update(Enrollment).where(Enrollment.id == enrollment).values(notes="After archive"))
    assert exc.value.orig.diag.constraint_name == "classroom_archived"
    with Session(engine) as db:
        assert db.get(Enrollment, enrollment).notes == "Before archive"
