from __future__ import annotations

import uuid

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.models.classroom import ClassroomSettings
from app.models.student import Enrollment
from app.services.auth import register_user
from app.services.classrooms import create_classroom_for_owner
from app.services.students import create_student_enrollment
from app.tasks import integrity_audit


def _enroll(engine, starting_balance):
    with Session(engine) as db, db.begin():
        owner = register_user(
            db, email=f"audit-{uuid.uuid4()}@example.test", password="long-audit-password",
        )
        classroom = create_classroom_for_owner(
            db, owner_user_id=owner.id, name="Integrity audit", school_year="2026-2027",
        )
        db.get(ClassroomSettings, classroom.id).starting_balance = starting_balance
        db.flush()
        result = create_student_enrollment(
            db, user_id=owner.id, classroom_id=classroom.id, student_code="01",
            display_name=None, notes=None,
        )
        return classroom.id, result.enrollment.id


def test_audit_clean_and_detects_drift_without_repair(engine, monkeypatch, capsys):
    monkeypatch.setattr(integrity_audit, "engine", engine)
    suspect, enrollment = _enroll(engine, 10)
    healthy, _ = _enroll(engine, 0)
    assert integrity_audit.main(["--classroom-id", str(suspect)]) == 0
    assert "balance_mismatches: 0" in capsys.readouterr().out

    try:
        with engine.begin() as db:
            db.execute(update(Enrollment).where(Enrollment.id == enrollment).values(current_balance=11))
        assert integrity_audit.main(["--classroom-id", str(suspect)]) == 1
        assert "balance_mismatches: 1" in capsys.readouterr().out
        assert integrity_audit.main(["--classroom-id", str(healthy)]) == 0
        assert "balance_mismatches: 0" in capsys.readouterr().out
        with Session(engine) as db:
            assert db.get(Enrollment, enrollment).current_balance == 11
    finally:
        with engine.begin() as db:
            db.execute(update(Enrollment).where(Enrollment.id == enrollment).values(current_balance=10))


def test_unknown_classroom_is_not_reported_as_clean(engine, monkeypatch, capsys):
    monkeypatch.setattr(integrity_audit, "engine", engine)
    assert integrity_audit.main(["--classroom-id", str(uuid.uuid4())]) == 2
    assert "classroom not found" in capsys.readouterr().err
