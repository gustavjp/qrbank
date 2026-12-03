from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.models.classroom import ClassroomSettings
from app.models.financial import FinancialTransaction
from app.services.auth import register_user
from app.services.classrooms import archive_classroom, create_classroom_for_owner
from app.tasks import weekly_payments


def _summary(*, failed=0):
    return SimpleNamespace(
        classrooms_due=1, payments_posted=0, payments_replayed=0,
        payments_skipped=0, payments_failed=failed,
    )


def test_combined_runner_does_not_skip_wages_if_allowance_job_errors(monkeypatch, capsys):
    calls = []

    def allowances(**kwargs):
        calls.append(kwargs)
        raise RuntimeError("dummy private value")

    def wages(**kwargs):
        calls.append(kwargs)
        return _summary()

    monkeypatch.setattr(weekly_payments, "run_due_weekly_allowances", allowances)
    monkeypatch.setattr(weekly_payments, "run_due_weekly_wages", wages)
    classroom_id = uuid4()
    assert weekly_payments.main(["--classroom-id", str(classroom_id)]) == 1
    assert len(calls) == 2 and calls[0] == calls[1]
    assert calls[0]["classroom_id"] == classroom_id
    out = capsys.readouterr()
    assert "Wages:" in out.out and "Allowances:" in out.err
    assert "dummy private value" not in out.err


def test_check_only_is_read_only_and_excludes_archived_schedules(engine, monkeypatch, capsys):
    with Session(engine) as db, db.begin():
        teacher = register_user(db, email=f"weekly-check-{uuid4()}@example.test", password="weekly-test-secret")
        room = create_classroom_for_owner(db, owner_user_id=teacher.id, name="Schedule check", school_year="2026-2027")
        config = db.get(ClassroomSettings, room.id)
        config.weekly_allowance_enabled = True
        config.weekly_wages_enabled = True
        classroom_id, teacher_id = room.id, teacher.id

    monkeypatch.setattr(weekly_payments, "SessionLocal", sessionmaker(bind=engine))

    def should_not_run(**_kwargs):
        raise AssertionError("Check-only tried to run a payment")

    monkeypatch.setattr(weekly_payments, "run_due_weekly_allowances", should_not_run)
    monkeypatch.setattr(weekly_payments, "run_due_weekly_wages", should_not_run)
    assert weekly_payments.main(["--check-only", "--classroom-id", str(classroom_id)]) == 0
    assert "Allowance-enabled classrooms: 1; wage-enabled classrooms: 1" in capsys.readouterr().out

    with Session(engine) as db, db.begin():
        archive_classroom(db, user_id=teacher_id, classroom_id=classroom_id)
    assert weekly_payments.main(["--check-only", "--classroom-id", str(classroom_id)]) == 0
    assert "Allowance-enabled classrooms: 0; wage-enabled classrooms: 0" in capsys.readouterr().out
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(FinancialTransaction).where(
            FinancialTransaction.classroom_id == classroom_id
        )) == 0


def test_combined_runner_succeeds_when_both_jobs_are_healthy(monkeypatch):
    monkeypatch.setattr(weekly_payments, "run_due_weekly_allowances", lambda **kwargs: _summary())
    monkeypatch.setattr(weekly_payments, "run_due_weekly_wages", lambda **kwargs: _summary())
    assert weekly_payments.main([]) == 0


def test_combined_runner_posts_each_payment_once_on_retry(engine, monkeypatch):
    from datetime import datetime, timezone

    from app.models.student import Enrollment
    from app.services.job_assignments import create_job_assignment
    from app.services.jobs import create_job
    from app.services.students import create_student_enrollment

    with Session(engine) as db, db.begin():
        teacher = register_user(db, email=f"payday-{uuid4()}@example.test", password="weekly-test-secret")
        room = create_classroom_for_owner(db, owner_user_id=teacher.id, name="Combined payday", school_year="2030-2031")
        config = db.get(ClassroomSettings, room.id)
        config.weekly_allowance_enabled = True
        config.weekly_allowance_amount = 5
        config.weekly_wages_enabled = True
        db.flush()
        student = create_student_enrollment(
            db, user_id=teacher.id, classroom_id=room.id, student_code="01", display_name=None, notes=None,
        )
        job = create_job(
            db, user_id=teacher.id, classroom_id=room.id, code="TEST",
            name="Synthetic job", weekly_wage=3, notes=None,
        )
        create_job_assignment(
            db, user_id=teacher.id, classroom_id=room.id,
            enrollment_id=student.enrollment.id, job_id=job.id,
        )
        classroom_id, enrollment_id = room.id, student.enrollment.id

    class Payday(datetime):
        @classmethod
        def now(cls, zone=None):
            return datetime(2031, 1, 6, 12, tzinfo=timezone.utc).astimezone(zone)

    monkeypatch.setattr(weekly_payments, "datetime", Payday)
    args = ["--classroom-id", str(classroom_id)]
    assert weekly_payments.main(args) == 0
    assert weekly_payments.main(args) == 0
    with Session(engine) as db:
        assert db.get(Enrollment, enrollment_id).current_balance == 8
        payments = db.execute(select(FinancialTransaction.transaction_type, FinancialTransaction.amount).where(
            FinancialTransaction.enrollment_id == enrollment_id,
        )).all()
        assert sorted(payments) == [("allowance", 5), ("job_wage", 3)]
