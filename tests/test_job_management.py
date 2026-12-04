from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from threading import Barrier

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.main import app
from app.models.audit import AdminAuditEvent
from app.models.classroom import Classroom, ClassroomMembership, ClassroomSettings
from app.models.financial import FinancialRequest, FinancialTransaction
from app.models.job import Job
from app.services.jobs import create_job
from app.services.classrooms import archive_classroom
from app.services.auth import (
    create_email_verification_token,
    create_user_session,
    register_user,
    verify_email_token,
)


PASSWORD = "job-management-test-password"


def _client(engine) -> tuple[TestClient, uuid.UUID]:
    with Session(engine) as db, db.begin():
        user = register_user(db, email=f"job-{uuid.uuid4()}@example.test", password=PASSWORD)
        token = create_email_verification_token(db, user_id=user.id)
        verify_email_token(db, token=token.token)
        session = create_user_session(db, user_id=user.id, user_agent="pytest")
        user_id, session_token = user.id, session.token
    client = TestClient(app, follow_redirects=False)
    client.cookies.set(settings.session_cookie_name, session_token)
    client.get("/dashboard")
    return client, user_id


def _classroom(engine, owner_id: uuid.UUID) -> uuid.UUID:
    with Session(engine) as db, db.begin():
        classroom = Classroom(
            id=uuid.uuid4(), name=f"Jobs classroom {uuid.uuid4()}",
            school_year="2026-2027",
        )
        db.add(classroom)
        db.flush()
        db.add_all([
            ClassroomSettings(classroom_id=classroom.id),
            ClassroomMembership(
                id=uuid.uuid4(), classroom_id=classroom.id,
                user_id=owner_id, role="owner", created_by_user_id=owner_id,
            ),
        ])
        return classroom.id


def _csrf(client: TestClient) -> str:
    token = client.cookies.get(settings.csrf_cookie_name)
    assert token
    return token


def _create(
    client: TestClient, classroom_id: uuid.UUID, *,
    name: str = "Class Librarian",
    wage: int = 10, notes: str = "Organizes books", **extra: str,
):
    client.get(f"/classrooms/{classroom_id}/jobs")
    return client.post(f"/classrooms/{classroom_id}/jobs/new", data={
        **extra, "name": name, "weekly_wage": str(wage),
        "notes": notes, "csrf_token": _csrf(client),
    })


def _job(engine, classroom_id: uuid.UUID, code: str = "J01") -> Job:
    with Session(engine) as db:
        job = db.scalar(select(Job).where(
            Job.classroom_id == classroom_id, Job.job_code == code,
        ))
        assert job is not None
        db.expunge(job)
        return job


def test_create_jobs_in_separate_classrooms_and_record_audit_without_money(engine) -> None:
    client, owner = _client(engine)
    a = _classroom(engine, owner)
    b = _classroom(engine, owner)
    assert _create(client, a, wage=0).status_code == 303
    assert _create(client, b, wage=25, code="LEGACY").status_code == 303

    job_a, job_b = _job(engine, a), _job(engine, b)
    assert job_a.job_code == job_b.job_code == "J01"
    assert job_a.id != job_b.id
    assert job_a.weekly_wage == 0 and job_a.active is True
    assert job_b.weekly_wage == 25

    page = client.get(f"/classrooms/{a}/jobs")
    assert page.status_code == 200
    assert "J01" not in page.text and 'name="code"' not in page.text
    assert "Class Librarian" in page.text
    assert "Create Job" in page.text
    assert f"/classrooms/{a}/jobs" in client.get(f"/classrooms/{a}").text

    with Session(engine) as db:
        event = db.scalar(select(AdminAuditEvent).where(
            AdminAuditEvent.classroom_id == a,
            AdminAuditEvent.event_type == "job_created",
        ))
        assert event is not None
        assert event.actor_user_id == owner
        assert event.target_type == "job" and event.target_id == job_a.id
        assert event.before_json is None
        assert event.after_json["weekly_wage"] == 0
        assert db.scalar(select(func.count()).select_from(FinancialTransaction).where(
            FinancialTransaction.classroom_id.in_([a, b])
        )) == 0
        assert db.scalar(select(func.count()).select_from(FinancialRequest).where(
            FinancialRequest.classroom_id.in_([a, b])
        )) == 0


def test_edit_and_toggle_are_audited_without_changing_financial_data(engine) -> None:
    client, owner = _client(engine)
    classroom_id = _classroom(engine, owner)
    assert _create(client, classroom_id).status_code == 303
    job_id = _job(engine, classroom_id).id

    response = client.get(f"/classrooms/{classroom_id}/jobs/{job_id}/edit")
    assert response.status_code == 200
    assert "Class Librarian" in response.text
    assert 'name="code"' not in response.text
    edit_data = {
        "code": "j15", "name": "Library Manager",
        "weekly_wage": "75", "notes": "New duties", "csrf_token": _csrf(client),
    }
    assert client.post(f"/classrooms/{classroom_id}/jobs/{job_id}/edit",
                       data=edit_data).status_code == 303
    assert client.post(f"/classrooms/{classroom_id}/jobs/{job_id}/active", data={
        "active": "false", "csrf_token": _csrf(client),
    }).status_code == 303
    assert client.post(f"/classrooms/{classroom_id}/jobs/{job_id}/active", data={
        "active": "true", "csrf_token": _csrf(client),
    }).status_code == 303

    with Session(engine) as db:
        job = db.get(Job, job_id)
        assert job is not None
        assert job.job_code == "J01" and job.name == "Library Manager"
        assert job.weekly_wage == 75 and job.active is True
        events = list(db.scalars(select(AdminAuditEvent).where(
            AdminAuditEvent.classroom_id == classroom_id,
            AdminAuditEvent.target_id == job_id,
        ).order_by(AdminAuditEvent.occurred_at, AdminAuditEvent.id)))
        assert len(events) == 4
        updates = [event for event in events if event.event_type == "job_updated"]
        assert len(updates) == 1
        assert updates[0].before_json["code"] == updates[0].after_json["code"] == "J01"
        assert updates[0].before_json["weekly_wage"] == 10
        assert updates[0].after_json["weekly_wage"] == 75
        assert {event.event_type for event in events} == {
            "job_created", "job_updated", "job_deactivated", "job_reactivated",
        }
        assert db.scalar(select(func.count()).select_from(FinancialTransaction).where(
            FinancialTransaction.classroom_id == classroom_id
        )) == 0

    assert client.post(f"/classrooms/{classroom_id}/jobs/{job_id}/edit",
                       data={**edit_data, "name": "Bad edit", "weekly_wage": "-2"}).status_code == 400
    assert _job(engine, classroom_id).name == "Library Manager"

    # Unchanged edits and redundant status requests must not create fake audit entries.
    assert client.post(f"/classrooms/{classroom_id}/jobs/{job_id}/edit",
                       data=edit_data).status_code == 303
    assert client.post(f"/classrooms/{classroom_id}/jobs/{job_id}/active", data={
        "active": "true", "csrf_token": _csrf(client),
    }).status_code == 303
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(AdminAuditEvent).where(
            AdminAuditEvent.target_id == job_id
        )) == 4


def test_bad_values_and_csrf_fail_without_partial_writes(engine) -> None:
    client, owner = _client(engine)
    classroom_id = _classroom(engine, owner)
    assert _create(client, classroom_id).status_code == 303
    assert _create(client, classroom_id, name="  ").status_code == 400
    assert _create(client, classroom_id, wage=-1).status_code == 400
    assert _create(client, classroom_id, wage=2**31).status_code == 400
    assert _create(client, classroom_id, notes="x" * 1001).status_code == 400
    assert _create(client, classroom_id, name="x" * 121).status_code == 400
    assert client.post(f"/classrooms/{classroom_id}/jobs/new", data={
        "code": "J02", "name": "Bad CSRF", "weekly_wage": "10",
        "csrf_token": "invalid",
    }).status_code == 403
    assert client.post(f"/classrooms/{classroom_id}/jobs/new", data={
        "code": "J02", "name": "Not integer", "weekly_wage": "1.5",
        "csrf_token": _csrf(client),
    }).status_code == 422

    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(Job).where(
            Job.classroom_id == classroom_id,
        )) == 1
        assert db.scalar(select(func.count()).select_from(AdminAuditEvent).where(
            AdminAuditEvent.classroom_id == classroom_id,
            AdminAuditEvent.event_type == "job_created",
        )) == 1


def test_cross_classroom_id_guessing_cannot_read_or_modify_jobs(engine) -> None:
    first_client, first_owner = _client(engine)
    second_client, second_owner = _client(engine)
    first_classroom = _classroom(engine, first_owner)
    second_classroom = _classroom(engine, second_owner)
    assert _create(first_client, first_classroom).status_code == 303
    assert _create(second_client, second_classroom).status_code == 303
    first_job_id = _job(engine, first_classroom).id
    second_job_id = _job(engine, second_classroom).id

    assert second_client.get(f"/classrooms/{first_classroom}/jobs").status_code == 404
    assert second_client.get(f"/classrooms/{first_classroom}/jobs/{first_job_id}/edit").status_code == 404
    assert _create(second_client, first_classroom).status_code == 404

    # Even an owner of one classroom cannot target a job from another classroom.
    assert first_client.get(f"/classrooms/{first_classroom}/jobs/{second_job_id}/edit").status_code == 404
    assert first_client.post(f"/classrooms/{first_classroom}/jobs/{second_job_id}/edit", data={
        "code": "HACK", "name": "Foreign", "weekly_wage": "999",
        "csrf_token": _csrf(first_client),
    }).status_code == 404
    assert first_client.post(f"/classrooms/{first_classroom}/jobs/{second_job_id}/active", data={
        "active": "false", "csrf_token": _csrf(first_client),
    }).status_code == 404
    assert _job(engine, second_classroom).weekly_wage == 10


def test_teacher_can_manage_assistant_read_only_and_ended_membership_denied(engine) -> None:
    owner_client, owner = _client(engine)
    teacher_client, teacher = _client(engine)
    assistant_client, assistant = _client(engine)
    classroom_id = _classroom(engine, owner)
    with Session(engine) as db, db.begin():
        db.add_all([
            ClassroomMembership(id=uuid.uuid4(), classroom_id=classroom_id,
                                user_id=teacher, role="teacher", created_by_user_id=owner),
            ClassroomMembership(id=uuid.uuid4(), classroom_id=classroom_id,
                                user_id=assistant, role="assistant", created_by_user_id=owner),
        ])

    assert _create(teacher_client, classroom_id).status_code == 303
    job_id = _job(engine, classroom_id).id
    assert assistant_client.get(f"/classrooms/{classroom_id}/jobs").status_code == 200
    assert "Class Librarian" in assistant_client.get(f"/classrooms/{classroom_id}/jobs").text
    assert "Create Job" not in assistant_client.get(f"/classrooms/{classroom_id}/jobs").text
    assert assistant_client.get(f"/classrooms/{classroom_id}/jobs/{job_id}/edit").status_code == 403
    assert _create(assistant_client, classroom_id).status_code == 403
    assert assistant_client.post(f"/classrooms/{classroom_id}/jobs/{job_id}/active", data={
        "active": "false", "csrf_token": _csrf(assistant_client),
    }).status_code == 403

    with Session(engine) as db, db.begin():
        member = db.scalar(select(ClassroomMembership).where(
            ClassroomMembership.classroom_id == classroom_id,
            ClassroomMembership.user_id == teacher,
            ClassroomMembership.ended_at.is_(None),
        ))
        assert member is not None
        member.ended_at = datetime.now(timezone.utc)

    assert teacher_client.get(f"/classrooms/{classroom_id}/jobs").status_code == 404
    assert teacher_client.post(f"/classrooms/{classroom_id}/jobs/{job_id}/active", data={
        "active": "false", "csrf_token": _csrf(teacher_client),
    }).status_code == 404
    assert _job(engine, classroom_id).active is True


def test_anonymous_job_routes_require_login(engine) -> None:
    owner_client, owner = _client(engine)
    classroom_id = _classroom(engine, owner)
    assert _create(owner_client, classroom_id).status_code == 303
    job_id = _job(engine, classroom_id).id

    stranger = TestClient(app, follow_redirects=False)
    assert stranger.get(f"/classrooms/{classroom_id}/jobs").status_code == 401
    assert stranger.get(f"/classrooms/{classroom_id}/jobs/{job_id}/edit").status_code == 401
    assert stranger.post(f"/classrooms/{classroom_id}/jobs/new", data={
        "code": "J99", "name": "No session", "weekly_wage": "0",
        "csrf_token": "missing",
    }).status_code == 401


def test_job_codes_include_disabled_rows_and_history_under_concurrent_creates(engine):
    client, owner = _client(engine)
    classroom = _classroom(engine, owner)
    foreign = _classroom(engine, owner)
    retired_id = uuid.uuid4()
    with Session(engine) as db, db.begin():
        db.add_all([
            Job(
                id=retired_id, classroom_id=classroom, job_code="J09",
                name="Inactive definition", active=False, weekly_wage=0,
            ),
            Job(
                id=uuid.uuid4(), classroom_id=classroom, job_code="LEGACY",
                name="Legacy definition", active=True, weekly_wage=0,
            ),
            Job(
                id=uuid.uuid4(), classroom_id=foreign, job_code="J50",
                name="Foreign definition", active=True, weekly_wage=0,
            ),
        ])
    assert _create(client, classroom).status_code == 303
    assert _job(engine, classroom, "J10").active
    with Session(engine) as db, db.begin():
        db.add(AdminAuditEvent(
            id=uuid.uuid4(), classroom_id=classroom, actor_user_id=owner,
            event_type="job_updated", target_type="job", target_id=retired_id,
            before_json={"code": "J019"}, after_json={"code": "J09"},
        ))

    start = Barrier(4)

    def create(index):
        with Session(engine) as db, db.begin():
            start.wait(timeout=10)
            row = create_job(
                db, user_id=owner, classroom_id=classroom, name=f"New {index}", weekly_wage=0, notes=None,
            )
            return row.job_code

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sorted(pool.map(create, range(4))) == ["J20", "J21", "J22", "J23"]

    assert _job(engine, classroom, "J09").id == retired_id
    assert not _job(engine, classroom, "J09").active
    assert _job(engine, classroom, "LEGACY").name == "Legacy definition"
    assert _job(engine, foreign, "J50").name == "Foreign definition"

    with Session(engine) as db, db.begin():
        archive_classroom(db, user_id=owner, classroom_id=classroom)
    assert _create(client, classroom).status_code == 404
