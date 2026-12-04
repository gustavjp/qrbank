"""Read a posted transaction and append separate, attributable follow-up notes."""
from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models.audit import AdminAuditEvent
from app.models.auth import User
from app.models.financial import FinancialTransaction
from app.models.reward_purchase import RewardPurchase
from app.models.student import Enrollment, Student
from app.services.classrooms import (
    ClassroomAccess, ClassroomPermissionError, require_classroom_access,
)
from app.services.financial import REVERSIBLE_TRANSACTION_TYPES


NOTE_EVENT = "transaction_followup_note_added"
NOTE_TARGET = "financial_transaction"
MANAGER_ROLES = {"owner", "teacher"}


class TransactionNotFoundError(LookupError):
    pass


class TransactionNoteValidationError(ValueError):
    pass


class TransactionNoteConflictError(ValueError):
    pass


@dataclass(frozen=True)
class TransactionDetail:
    access: ClassroomAccess
    transaction: FinancialTransaction
    student_name: str | None
    original: FinancialTransaction | None
    reversed_by: FinancialTransaction | None
    reward_purchase_id: uuid.UUID | None
    notes: list[tuple[AdminAuditEvent, str | None]]

    @property
    def can_manage(self) -> bool:
        return self.access.classroom.archived_at is None and self.access.membership.role in MANAGER_ROLES

    @property
    def can_reverse(self) -> bool:
        tx = self.transaction
        return (
            self.can_manage
            and self.reversed_by is None
            and tx.transaction_type in REVERSIBLE_TRANSACTION_TYPES
            and -(2**31 - 1) <= -tx.amount <= 2**31 - 1
            and not (tx.transaction_type == "reversal" and self.original is not None
                     and self.original.transaction_type == "reward_purchase")
        )


def _scope(classroom_id: uuid.UUID, transaction_id: uuid.UUID):
    return (
        AdminAuditEvent.classroom_id == classroom_id,
        AdminAuditEvent.target_type == NOTE_TARGET,
        AdminAuditEvent.target_id == transaction_id,
        AdminAuditEvent.event_type == NOTE_EVENT,
    )


def get_transaction_detail(
    db: Session, *, user_id: uuid.UUID, classroom_id: uuid.UUID, transaction_id: uuid.UUID,
) -> TransactionDetail:
    access = require_classroom_access(db, user_id=user_id, classroom_id=classroom_id, include_archived=True)
    tx_table = FinancialTransaction
    row = db.execute(
        select(tx_table, Student.display_name)
        .join(Enrollment, (Enrollment.id == tx_table.enrollment_id)
                          & (Enrollment.classroom_id == tx_table.classroom_id))
        .join(Student, Student.id == Enrollment.student_id)
        .where(tx_table.classroom_id == classroom_id, tx_table.id == transaction_id)
    ).one_or_none()
    if row is None:
        raise TransactionNotFoundError
    tx, student_name = row
    same_ledger = (tx_table.classroom_id == classroom_id, tx_table.enrollment_id == tx.enrollment_id)
    original = db.scalar(select(tx_table).where(
        *same_ledger, tx_table.id == tx.reverses_transaction_id,
    )) if tx.reverses_transaction_id is not None else None
    reversed_by = db.scalar(select(tx_table).where(
        *same_ledger, tx_table.reverses_transaction_id == tx.id,
    ).limit(1))
    purchase_id = db.scalar(select(RewardPurchase.id).where(
        RewardPurchase.classroom_id == classroom_id,
        RewardPurchase.enrollment_id == tx.enrollment_id,
        RewardPurchase.purchase_transaction_id == tx.id,
    )) if tx.transaction_type == "reward_purchase" else None
    notes = db.execute(
        select(AdminAuditEvent, User.email)
        .outerjoin(User, User.id == AdminAuditEvent.actor_user_id)
        .where(*_scope(classroom_id, tx.id))
        .order_by(AdminAuditEvent.occurred_at, AdminAuditEvent.id)
    ).all()
    return TransactionDetail(access, tx, student_name, original, reversed_by, purchase_id,
                             [(event, email) for event, email in notes])


def append_transaction_note(
    db: Session, *, user_id: uuid.UUID, classroom_id: uuid.UUID, transaction_id: uuid.UUID,
    request_id: uuid.UUID, note: str,
) -> None:
    access = require_classroom_access(db, user_id=user_id, classroom_id=classroom_id)
    if access.membership.role not in MANAGER_ROLES:
        raise ClassroomPermissionError("owner or teacher permission is required")
    tx_id = db.scalar(select(FinancialTransaction.id).where(
        FinancialTransaction.classroom_id == classroom_id,
        FinancialTransaction.id == transaction_id,
    ))
    if tx_id is None:
        raise TransactionNotFoundError
    cleaned = note.strip()
    if not 1 <= len(cleaned) <= 500 or "\x00" in cleaned:
        raise TransactionNoteValidationError("Enter a follow-up note of 1–500 characters.")
    # Reuse the existing archive-guarded administrative audit log. A
    # repeated form submission never edits either a note or its ledger row.
    payload = {"note": cleaned}
    created = db.scalar(
        insert(AdminAuditEvent).values(
            id=request_id, classroom_id=classroom_id, actor_user_id=user_id,
            event_type=NOTE_EVENT, target_type=NOTE_TARGET, target_id=tx_id,
            after_json=payload,
        ).on_conflict_do_nothing(index_elements=[AdminAuditEvent.id])
        .returning(AdminAuditEvent.id)
    )
    if created is None:
        old = db.scalar(select(AdminAuditEvent).where(
            *_scope(classroom_id, tx_id), AdminAuditEvent.id == request_id,
            AdminAuditEvent.actor_user_id == user_id,
        ))
        if old is None or old.after_json != payload:
            raise TransactionNoteConflictError("This form was already used. Check the notes before trying again.")
