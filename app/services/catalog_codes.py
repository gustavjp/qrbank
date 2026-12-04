from __future__ import annotations

import uuid
from hashlib import sha256
from typing import Literal

from sqlalchemy import Numeric, cast, func, select, union_all
from sqlalchemy.orm import Session

from app.models.audit import AdminAuditEvent
from app.models.financial import FinancialTransaction
from app.models.job import Job
from app.models.reward import Reward
from app.models.reward_purchase import RewardPurchase


def next_catalog_code(
    db: Session, *, classroom_id: uuid.UUID, kind: Literal["job", "reward"],
) -> str | None:
    """Reserve the next code until the caller's create transaction completes."""
    # Serialize catalog creates in this classroom without blocking unrelated writes
    # or acquiring a catalog row lock ahead of the classroom archive trigger.
    digest = sha256(b"qrbank/catalog-code/" + classroom_id.bytes).digest()
    lock_key = int.from_bytes(digest[:8], "big", signed=True)
    db.execute(select(func.pg_advisory_xact_lock(lock_key)))

    audit_filter = (
        AdminAuditEvent.classroom_id == classroom_id,
        AdminAuditEvent.target_type == kind,
    )
    history = [
        select(AdminAuditEvent.before_json["code"].astext.label("code")).where(*audit_filter),
        select(AdminAuditEvent.after_json["code"].astext.label("code")).where(*audit_filter),
    ]
    if kind == "job":
        prefix = "J"
        history.extend([
            select(Job.job_code).where(Job.classroom_id == classroom_id),
            select(FinancialTransaction.job_code_snapshot).where(
                FinancialTransaction.classroom_id == classroom_id,
            ),
        ])
    else:
        prefix = "R"
        history.extend([
            select(Reward.reward_code).where(Reward.classroom_id == classroom_id),
            select(FinancialTransaction.reward_code_snapshot).where(
                FinancialTransaction.classroom_id == classroom_id,
            ),
            select(RewardPurchase.reward_code_snapshot).where(
                RewardPurchase.classroom_id == classroom_id,
            ),
        ])
    # Include inactive definitions and codes used before legacy renames. The
    # regex extracts only a bounded numeric suffix; other custom codes stay intact.
    used = union_all(*history).subquery()
    suffix = func.substring(used.c.code, f"^{prefix}([0-9]{{1,31}})$")
    highest = db.scalar(select(func.max(cast(suffix, Numeric))))
    code = f"{prefix}{int(highest or 0) + 1:02d}"
    return code if len(code) <= 32 else None
