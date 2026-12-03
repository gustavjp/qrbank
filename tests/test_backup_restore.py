"""Exercise custom-format PostgreSQL backups using only synthetic data."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from contextlib import ExitStack
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.audit import AdminAuditEvent
from app.models.classroom import Classroom, ClassroomSettings
from app.models.financial import FinancialTransaction
from app.models.student import Enrollment
from app.services.auth import register_user
from app.services.classrooms import archive_classroom, create_classroom_for_owner, list_accessible_classrooms
from app.services.students import create_student_enrollment
from app.tasks.integrity_audit import audit_integrity


def _postgres_client(program, url, *args, **streams):
    # CI uses the client from its service container so client and server have
    # the same major version. Local runs can use PostgreSQL tools on PATH.
    container = os.environ.get("QRBANK_TEST_PG_CONTAINER")
    prefix = []
    port = str(url.port or 5432)
    if container:
        assert re.fullmatch(r"[0-9a-f]{12,64}", container)
        prefix = ["docker", "exec", "-i", "-e", "PGPASSWORD", container]
        port = "5432"
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    env["PGPASSWORD"] = url.password or ""
    subprocess.run(
        [
            *prefix, program, "--host=127.0.0.1", f"--port={port}",
            f"--username={url.username}", f"--dbname={url.database}",
            "--no-password", *args,
        ],
        check=True, timeout=60, env=env, **streams,
    )


def _upgrade(url, revision):
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", revision],
        check=True, timeout=60,
        env={**os.environ, "QRBANK_DATABASE_URL": url.render_as_string(hide_password=False)},
    )


def _seed_legacy_ledger(source):
    """Before revision 0011 there was no manual_category column."""
    ids = {name: uuid4() for name in ("room", "student", "enrollment", "request", "entry")}
    with source.begin() as conn:
        conn.execute(text("""
            INSERT INTO classrooms (id, name, school_year)
            VALUES (:room, 'Legacy test classroom', '2026-2027')
        """), ids)
        conn.execute(text("INSERT INTO students (id) VALUES (:student)"), ids)
        conn.execute(text("""
            INSERT INTO enrollments (id, classroom_id, student_id, student_code, current_balance)
            VALUES (:enrollment, :room, :student, '01', 11)
        """), ids)
        conn.execute(text("""
            INSERT INTO financial_requests
                (id, classroom_id, idempotency_key, request_kind, request_fingerprint, status, completed_at)
            VALUES (:request, :room, 'legacy-synthetic', 'manual', decode('00', 'hex'), 'completed', CURRENT_TIMESTAMP)
        """), ids)
        conn.execute(text("""
            INSERT INTO financial_transactions
                (id, classroom_id, enrollment_id, financial_request_id, transaction_type, source,
                 amount, balance_before, balance_after, student_code_snapshot, note)
            VALUES (:entry, :room, :enrollment, :request, 'manual', 'manual', 11, 0, 11, '01', 'Original note')
        """), ids)
    return ids


def _seed(source):
    result = []
    with Session(source) as db, db.begin():
        for label, balance in (("Archived", 7), ("Active", 13)):
            owner = register_user(db, email=f"{label.lower()}@example.test", password="test-only-password")
            room = create_classroom_for_owner(
                db, owner_user_id=owner.id, name=f"{label} sample classroom", school_year="2026-2027",
            )
            db.get(ClassroomSettings, room.id).starting_balance = balance
            db.flush()
            enrollment = create_student_enrollment(
                db, user_id=owner.id, classroom_id=room.id, student_code="01", display_name=None, notes=None,
            ).enrollment
            if label == "Archived":
                archive_classroom(db, user_id=owner.id, classroom_id=room.id)
            result.append((owner.id, room.id, enrollment.id, balance))
    return result


@pytest.mark.skipif(os.environ.get("QRBANK_TEST_BACKUP_RESTORE") != "1", reason="requires disposable PostgreSQL")
def test_populated_legacy_database_upgrades_and_restores(tmp_path):
    # Refuse non-test targets before creating connections. The base test DB is
    # only a maintenance connection; no backup or restore runs against it.
    base = make_url(os.environ["QRBANK_DATABASE_URL"])
    assert base.drivername == "postgresql+psycopg"
    assert base.host == "127.0.0.1" and base.database == "qrbank_test" and not base.query
    suffix = uuid4().hex
    source_url = base.set(database=f"qrbank_test_source_{suffix}")
    restore_url = base.set(database=f"qrbank_test_restore_{suffix}")

    with ExitStack() as cleanup:
        admin = create_engine(base, isolation_level="AUTOCOMMIT")
        cleanup.callback(admin.dispose)
        maintenance = cleanup.enter_context(admin.connect())
        for url in (source_url, restore_url):
            # These identifiers consist only of fixed prefixes and UUID hex.
            maintenance.execute(text(f"CREATE DATABASE {url.database}"))
            cleanup.callback(maintenance.execute, text(f"DROP DATABASE {url.database}"))

        source = create_engine(source_url)
        restored = create_engine(restore_url)
        cleanup.callback(restored.dispose)
        cleanup.callback(source.dispose)
        _upgrade(source_url, "0010_financial_hardening")
        legacy = _seed_legacy_ledger(source)
        _upgrade(source_url, "head")
        archived, active = _seed(source)
        dump = tmp_path / "synthetic.dump"
        with dump.open("wb") as output:
            _postgres_client("pg_dump", source_url, "--format=custom", stdout=output)
        with dump.open("rb") as data:
            _postgres_client(
                "pg_restore", restore_url, "--exit-on-error", "--single-transaction",
                "--no-owner", "--no-privileges", stdin=data,
            )

        assert not any(audit_integrity(restored).values())
        with Session(restored) as db:
            legacy_entry = db.get(FinancialTransaction, legacy["entry"])
            assert legacy_entry.manual_category == "general"
            assert (legacy_entry.amount, legacy_entry.balance_before, legacy_entry.balance_after) == (11, 0, 11)
            assert legacy_entry.note == "Original note"
            assert db.get(Enrollment, legacy["enrollment"]).current_balance == 11
            for owner_id, room_id, enrollment_id, balance in (archived, active):
                room = db.get(Classroom, room_id)
                is_archived = room_id == archived[1]
                assert (room.archived_at is not None) == is_archived
                assert db.get(Enrollment, enrollment_id).current_balance == balance
                entry = db.scalars(select(FinancialTransaction).where(
                    FinancialTransaction.enrollment_id == enrollment_id,
                )).one()
                assert (entry.classroom_id, entry.transaction_type, entry.amount) == (room_id, "opening_balance", balance)
                visible = list_accessible_classrooms(db, user_id=owner_id, archived=is_archived)
                assert [access.classroom.id for access in visible] == [room_id]
                assert not list_accessible_classrooms(db, user_id=owner_id, archived=not is_archived)
            event = db.scalars(select(AdminAuditEvent).where(
                AdminAuditEvent.classroom_id == archived[1],
                AdminAuditEvent.event_type == "classroom_archived",
            )).one()
            assert event.actor_user_id == archived[0]

        with pytest.raises(IntegrityError) as exc, restored.begin() as conn:
            conn.execute(update(Enrollment).where(Enrollment.id == archived[2]).values(notes="Not permitted"))
        assert exc.value.orig.diag.constraint_name == "classroom_archived"
        with restored.begin() as conn:
            result = conn.execute(update(Enrollment).where(Enrollment.id == active[2]).values(notes="Permitted"))
            assert result.rowcount == 1
