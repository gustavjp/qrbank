"""Run both weekly classroom payment jobs from one external scheduler."""

from __future__ import annotations

import argparse
import sys
import uuid
from datetime import datetime, timezone

from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError

from app.database import SessionLocal
from app.models.classroom import Classroom, ClassroomSettings
from app.services.weekly_allowances import run_due_weekly_allowances
from app.services.weekly_wages import run_due_weekly_wages


def enabled_schedule_counts(classroom_id: uuid.UUID | None) -> tuple[int, int]:
    stmt = (
        select(
            func.count().filter(ClassroomSettings.weekly_allowance_enabled.is_(True)),
            func.count().filter(ClassroomSettings.weekly_wages_enabled.is_(True)),
        )
        .select_from(Classroom)
        .join(ClassroomSettings, ClassroomSettings.classroom_id == Classroom.id)
        .where(Classroom.archived_at.is_(None))
    )
    if classroom_id is not None:
        stmt = stmt.where(Classroom.id == classroom_id)
    with SessionLocal() as db, db.begin():
        db.execute(text("SET TRANSACTION READ ONLY"))
        allowance_count, wage_count = db.execute(stmt).one()
    return allowance_count, wage_count


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--classroom-id", type=uuid.UUID, help="Limit both jobs to one classroom.")
    parser.add_argument("--check-only", action="store_true", help="Read enabled counts; never post payments.")
    args = parser.parse_args(argv)
    if args.check_only:
        try:
            allowances, wages = enabled_schedule_counts(args.classroom_id)
        except SQLAlchemyError:
            print("Could not check weekly payment schedules: check database access.", file=sys.stderr)
            return 1
        print(f"No payments posted. Allowance-enabled classrooms: {allowances}; wage-enabled classrooms: {wages}.")
        return 0

    # Both services evaluate the same point in time, even if one takes longer.
    now = datetime.now(timezone.utc)
    failed = False
    for label, run in (("Allowances", run_due_weekly_allowances), ("Wages", run_due_weekly_wages)):
        try:
            summary = run(now=now, classroom_id=args.classroom_id)
        except Exception as exc:
            # Don't emit bearer credentials, URLs, or classroom/student values.
            print(f"{label}: job failed ({type(exc).__name__}).", file=sys.stderr)
            failed = True
            continue
        print(
            f"{label}: due classrooms: {summary.classrooms_due}; "
            f"posted: {summary.payments_posted}; replayed: {summary.payments_replayed}; "
            f"skipped: {summary.payments_skipped}; failed: {summary.payments_failed}"
        )
        failed = failed or bool(summary.payments_failed)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
