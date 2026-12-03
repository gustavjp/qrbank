from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.main import app
from app.models.classroom import ClassroomMembership, ClassroomSettings
from app.models.financial import FinancialTransaction
from app.models.student import Enrollment
from app.services.auth import (
    create_email_verification_token,
    create_user_session,
    register_user,
    verify_email_token,
)
from app.services.classrooms import create_classroom_for_owner
from app.services.roster_imports import MAX_CSV_BYTES, parse_student_csv
from app.services.students import StudentValidationError, create_student_enrollment


def _teacher(engine):
    with Session(engine) as db, db.begin():
        user = register_user(
            db, email=f"roster-{uuid.uuid4()}@example.test", password="long-import-password",
        )
        verification = create_email_verification_token(db, user_id=user.id)
        verify_email_token(db, token=verification.token)
        session = create_user_session(db, user_id=user.id, user_agent="pytest")
        user_id, token = user.id, session.token
    client = TestClient(app, follow_redirects=False)
    client.cookies.set(settings.session_cookie_name, token)
    client.get("/dashboard")
    return client, user_id


def _classroom(engine, owner_id, starting_balance=0):
    with Session(engine) as db, db.begin():
        room = create_classroom_for_owner(
            db, owner_user_id=owner_id, name="Roster import", school_year="2026-2027",
        )
        db.get(ClassroomSettings, room.id).starting_balance = starting_balance
        return room.id


def _upload(client, room, csv, *, csrf=None):
    return client.post(
        f"/classrooms/{room}/students/import",
        data={"csrf_token": csrf if csrf is not None else client.cookies[settings.csrf_cookie_name]},
        files={"roster": ("roster.csv", csv, "text/csv")},
    )


@pytest.mark.parametrize("csv,expected", [
    (b"", "header"),
    (b"student_code,balance\n01,100\n", "header"),
    (b"student_code\nabc\nABC\n", "Line 3"),
    (b"student_code\n001\nnot valid\n", "Line 3"),
    (b'student_code,display_name\n01,"unterminated', "Malformed CSV"),
    (b"student_code\n", "at least one"),
    (b"student_code\n\xff\n", "UTF-8"),
    (b"x" * (MAX_CSV_BYTES + 1), "64 KB"),
    (("student_code\n" + "\n".join(f"S{x}" for x in range(121))).encode(), "120 students"),
])
def test_invalid_rosters_are_rejected(csv, expected):
    with pytest.raises(StudentValidationError, match=expected):
        parse_student_csv(csv)


def test_web_import_uses_classroom_opening_balance_and_keeps_codes(engine):
    client, owner = _teacher(engine)
    room = _classroom(engine, owner, starting_balance=7)
    assert client.get(f"/classrooms/{room}/students/import").status_code == 200
    response = _upload(client, room, b'\xef\xbb\xbfstudent_code,display_name\r\n01,"Student, A"\r\n02,\r\n')
    assert response.status_code == 303
    assert "Imported 2 students." in client.get(response.headers["location"]).text
    with Session(engine) as db:
        rows = db.scalars(select(Enrollment).where(Enrollment.classroom_id == room)).all()
        transactions = db.scalars(select(FinancialTransaction).where(
            FinancialTransaction.classroom_id == room
        )).all()
        assert sorted((row.student_code, row.current_balance) for row in rows) == [("01", 7), ("02", 7)]
        assert sorted((t.student_code_snapshot, t.transaction_type, t.amount) for t in transactions) == [
            ("01", "opening_balance", 7), ("02", "opening_balance", 7),
        ]
    assert _upload(client, room, b"student_code\n01\n03\n").status_code == 400
    with Session(engine) as db:
        assert set(db.scalars(select(Enrollment.student_code).where(
            Enrollment.classroom_id == room
        ))) == {"01", "02"}


def test_web_import_rejects_cross_classroom_assistant_and_bad_csrf(engine):
    owner_client, owner = _teacher(engine)
    other_client, other = _teacher(engine)
    room = _classroom(engine, owner)
    roster = b"student_code\n01\n"
    assert _upload(other_client, room, roster).status_code == 404
    assert _upload(owner_client, room, roster, csrf="wrong").status_code == 403
    with Session(engine) as db, db.begin():
        db.add(ClassroomMembership(id=uuid.uuid4(), classroom_id=room, user_id=other, role="assistant"))
    assert _upload(other_client, room, roster).status_code == 403
    with Session(engine) as db:
        assert db.scalar(select(Enrollment).where(Enrollment.classroom_id == room)) is None


def test_web_import_rolls_back_enrollment_and_opening_ledger_on_failed_row(engine, monkeypatch):
    client, owner = _teacher(engine)
    room = _classroom(engine, owner, starting_balance=5)

    def fail_second(db, **kwargs):
        if kwargs["student_code"] == "02":
            raise StudentValidationError("Second row failed.")
        return create_student_enrollment(db, **kwargs)

    monkeypatch.setattr("app.services.roster_imports.create_student_enrollment", fail_second)
    response = _upload(client, room, b"student_code\n01\n02\n")
    assert response.status_code == 400
    assert "Second row failed" in response.text
    with Session(engine) as db:
        assert db.scalar(select(Enrollment).where(Enrollment.classroom_id == room)) is None
        assert db.scalar(select(FinancialTransaction).where(FinancialTransaction.classroom_id == room)) is None
