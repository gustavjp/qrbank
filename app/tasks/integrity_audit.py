"""Report financial consistency problems without changing any data."""

from __future__ import annotations

import argparse
import sys
import uuid

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from app.database import engine


# The scope filter, when used, always follows the audited row, not a joined row
# that could be missing or refer to a different classroom.
_CHECKS = {
    "balance_mismatches": """
        SELECT count(*) FROM enrollments e
        LEFT JOIN (
            SELECT classroom_id, enrollment_id, sum(amount) AS total
            FROM financial_transactions GROUP BY classroom_id, enrollment_id
        ) ledger ON (ledger.classroom_id, ledger.enrollment_id) = (e.classroom_id, e.id)
        WHERE e.current_balance <> coalesce(ledger.total, 0) {scope}
    """,
    "invalid_ledger_references": """
        SELECT count(*) FROM financial_transactions e
        LEFT JOIN enrollments n ON (n.classroom_id, n.id) = (e.classroom_id, e.enrollment_id)
        LEFT JOIN financial_requests r ON (r.classroom_id, r.id) =
            (e.classroom_id, e.financial_request_id)
        WHERE (n.id IS NULL OR r.status IS DISTINCT FROM 'completed') {scope}
    """,
    "invalid_reversals": """
        SELECT count(*) FROM financial_transactions e
        LEFT JOIN financial_transactions original ON original.id = e.reverses_transaction_id
        WHERE (
            (e.transaction_type = 'reversal' AND (
                original.id IS NULL OR original.classroom_id <> e.classroom_id
                OR original.enrollment_id <> e.enrollment_id
                OR original.display_number >= e.display_number
                OR original.amount::bigint + e.amount <> 0
            )) OR (e.transaction_type <> 'reversal' AND e.reverses_transaction_id IS NOT NULL)
        ) {scope}
    """,
    "duplicate_reversal_targets": """
        SELECT count(*) FROM (
            SELECT e.classroom_id, e.reverses_transaction_id FROM financial_transactions e
            WHERE e.reverses_transaction_id IS NOT NULL {scope}
            GROUP BY e.classroom_id, e.reverses_transaction_id HAVING count(*) > 1
        ) duplicates
    """,
    "invalid_scheduled_payment_links": """
        SELECT count(*) FROM scheduled_payments e
        LEFT JOIN financial_transactions t ON t.id = e.financial_transaction_id
        WHERE (
            (e.amount_snapshot = 0 AND e.financial_transaction_id IS NOT NULL)
            OR (e.amount_snapshot <> 0 AND (
                t.id IS NULL OR t.classroom_id <> e.classroom_id
                OR t.enrollment_id <> e.enrollment_id
                OR t.transaction_type <> e.payment_type OR t.source <> 'automatic'
                OR t.amount <> e.amount_snapshot
                OR t.job_assignment_id IS DISTINCT FROM e.job_assignment_id
            ))
        ) {scope}
    """,
    "unlinked_scheduled_ledger_entries": """
        SELECT count(*) FROM financial_transactions e
        WHERE e.transaction_type IN ('allowance', 'job_wage') AND NOT EXISTS (
            SELECT 1 FROM scheduled_payments p
            WHERE p.financial_transaction_id = e.id AND p.classroom_id = e.classroom_id
        ) {scope}
    """,
    "duplicate_scheduled_payments": """
        SELECT count(*) FROM (
            SELECT e.classroom_id, e.payment_type, e.enrollment_id, e.job_assignment_id, e.period_key
            FROM scheduled_payments e WHERE true {scope}
            GROUP BY e.classroom_id, e.payment_type, e.enrollment_id, e.job_assignment_id, e.period_key
            HAVING count(*) > 1
        ) duplicates
    """,
    "duplicate_active_job_assignments": """
        SELECT count(*) FROM (
            SELECT e.classroom_id, e.enrollment_id, e.job_id FROM job_assignments e
            WHERE e.ended_on IS NULL {scope}
            GROUP BY e.classroom_id, e.enrollment_id, e.job_id HAVING count(*) > 1
        ) duplicates
    """,
}


def audit_integrity(db: Engine, *, classroom_id: uuid.UUID | None = None) -> dict[str, int]:
    scope = "AND e.classroom_id = :classroom_id" if classroom_id is not None else ""
    params = {"classroom_id": classroom_id} if classroom_id is not None else {}
    with db.connect().execution_options(isolation_level="REPEATABLE READ") as connection:
        with connection.begin():
            connection.execute(text("SET TRANSACTION READ ONLY"))
            if classroom_id is not None:
                exists = connection.execute(
                    text("SELECT 1 FROM classrooms WHERE id = :classroom_id"), params
                ).scalar_one_or_none()
                if exists is None:
                    raise ValueError("classroom not found")
            return {
                name: connection.execute(text(sql.format(scope=scope)), params).scalar_one()
                for name, sql in _CHECKS.items()
            }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--classroom-id", type=uuid.UUID, help="Limit the audit to one classroom.")
    args = parser.parse_args(argv)
    try:
        counts = audit_integrity(engine, classroom_id=args.classroom_id)
    except ValueError:
        print("QRBank integrity audit could not run: classroom not found.", file=sys.stderr)
        return 2
    except SQLAlchemyError:
        print("QRBank integrity audit could not run: check database access and schema.", file=sys.stderr)
        return 2
    for name, count in counts.items():
        print(f"{name}: {count}")
    return 1 if any(counts.values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
