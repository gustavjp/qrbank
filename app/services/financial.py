from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.models.action import Action, QuickAction
from app.models.behavior import BehaviorEvent
from app.models.classroom import ClassroomSettings
from app.models.financial import FinancialRequest, FinancialTransaction
from app.models.automation import ScheduledPayment
from app.models.job import Job, JobAssignment
from app.models.reward import Reward
from app.models.reward_purchase import (
    RewardFulfillmentEvent, RewardInventoryEvent, RewardPurchase,
)
from app.models.student import Enrollment
from app.services.classrooms import ClassroomPermissionError, require_classroom_access
from app.services.scanner import ScanValidationError, parse_scan_command


class FinancialIdempotencyConflictError(ValueError):
    pass


class FinancialIntegrityError(RuntimeError):
    pass


class NegativeBalanceNotAllowedError(ValueError):
    pass


@dataclass(frozen=True)
class FinancialPostingResult:
    transaction: FinancialTransaction
    replayed: bool


def _fingerprint(parts: list[str]) -> bytes:
    payload = "\x1f".join(parts).encode("utf-8")
    return hashlib.sha256(payload).digest()


def _claim_request(
    db: Session,
    *,
    classroom_id: uuid.UUID,
    actor_user_id: uuid.UUID | None,
    idempotency_key: str,
    request_kind: str,
    request_fingerprint: bytes,
) -> tuple[FinancialRequest, bool]:
    request_id = uuid.uuid4()
    now = datetime.now(timezone.utc)

    inserted_id = db.scalar(
        pg_insert(FinancialRequest)
        .values(
            id=request_id,
            classroom_id=classroom_id,
            idempotency_key=idempotency_key,
            request_kind=request_kind,
            request_fingerprint=request_fingerprint,
            status="completed",
            actor_user_id=actor_user_id,
            completed_at=now,
        )
        .on_conflict_do_nothing(
            index_elements=["classroom_id", "idempotency_key"],
        )
        .returning(FinancialRequest.id)
    )

    if inserted_id is not None:
        request = db.get(FinancialRequest, inserted_id)
        if request is None:
            raise FinancialIntegrityError("financial request claim disappeared")
        return request, False

    request = db.scalar(
        select(FinancialRequest).where(
            FinancialRequest.classroom_id == classroom_id,
            FinancialRequest.idempotency_key == idempotency_key,
        )
    )
    if request is None:
        raise FinancialIntegrityError("financial request conflict could not be resolved")
    if request.request_fingerprint != request_fingerprint:
        raise FinancialIdempotencyConflictError(
            "idempotency key was reused with different financial inputs"
        )
    return request, True


def _existing_transaction_for_request(
    db: Session,
    *,
    request_id: uuid.UUID,
) -> FinancialTransaction:
    transaction = db.scalar(
        select(FinancialTransaction).where(
            FinancialTransaction.financial_request_id == request_id
        )
    )
    if transaction is None:
        raise FinancialIntegrityError(
            "completed financial request has no ledger transaction"
        )
    return transaction


def post_opening_balance(
    db: Session,
    *,
    actor_user_id: uuid.UUID,
    classroom_id: uuid.UUID,
    enrollment_id: uuid.UUID,
    amount: int,
    student_code_snapshot: str,
) -> FinancialPostingResult | None:
    if amount == 0:
        return None

    access = require_classroom_access(
        db,
        user_id=actor_user_id,
        classroom_id=classroom_id,
    )
    if access.membership.role not in {"owner", "teacher"}:
        raise ClassroomPermissionError(
            "owner or teacher permission is required for opening balances"
        )

    idempotency_key = f"opening-balance:{enrollment_id}"
    request_fingerprint = _fingerprint(
        [
            "opening_balance",
            str(classroom_id),
            str(enrollment_id),
            str(amount),
            student_code_snapshot,
        ]
    )

    request, replayed = _claim_request(
        db,
        classroom_id=classroom_id,
        actor_user_id=actor_user_id,
        idempotency_key=idempotency_key,
        request_kind="opening_balance",
        request_fingerprint=request_fingerprint,
    )

    if replayed:
        return FinancialPostingResult(
            transaction=_existing_transaction_for_request(
                db,
                request_id=request.id,
            ),
            replayed=True,
        )

    enrollment = db.scalar(
        select(Enrollment)
        .where(
            Enrollment.id == enrollment_id,
            Enrollment.classroom_id == classroom_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if enrollment is None:
        raise FinancialIntegrityError("enrollment not found for opening balance")

    settings = db.get(ClassroomSettings, classroom_id)
    if settings is None:
        raise FinancialIntegrityError("classroom settings not found")

    balance_before = enrollment.current_balance
    balance_after = balance_before + amount

    if balance_after < 0 and not settings.allow_negative_balance:
        raise NegativeBalanceNotAllowedError(
            "opening balance would create a negative balance"
        )

    transaction = FinancialTransaction(
        id=uuid.uuid4(),
        classroom_id=classroom_id,
        enrollment_id=enrollment_id,
        financial_request_id=request.id,
        transaction_type="opening_balance",
        source="system",
        amount=amount,
        balance_before=balance_before,
        balance_after=balance_after,
        actor_user_id=actor_user_id,
        note="Opening balance",
        student_code_snapshot=student_code_snapshot,
    )
    db.add(transaction)
    enrollment.current_balance = balance_after
    db.flush()

    request.response_json = {
        "transaction_id": str(transaction.id),
        "display_number": transaction.display_number,
        "balance_before": balance_before,
        "balance_after": balance_after,
    }

    return FinancialPostingResult(
        transaction=transaction,
        replayed=False,
    )


# Authoritative financial service for QR action scans; caller commits atomically.
@dataclass(frozen=True)
class ScanPostingResult:
    transaction: FinancialTransaction | None
    replayed: bool
    rejection_code: str | None
    amount: int
    balance_after: int
    action_name: str


def _scan_posting_result(
    db: Session, request: FinancialRequest, *, replayed: bool,
) -> ScanPostingResult:
    response = request.response_json
    if response is None:
        raise FinancialIntegrityError("scan request has no persisted result")
    transaction_id = response.get("transaction_id")
    transaction = db.get(FinancialTransaction, uuid.UUID(transaction_id)) if transaction_id else None
    if transaction_id and (
        transaction is None or transaction.financial_request_id != request.id
        or transaction.classroom_id != request.classroom_id
    ):
        raise FinancialIntegrityError("scan request ledger result is missing or mismatched")
    return ScanPostingResult(
        transaction=transaction, replayed=replayed,
        rejection_code=request.rejection_code,
        amount=response["amount"], balance_after=response["balance_after"],
        action_name=response["action_name"],
    )


def post_scanned_action(
    db: Session,
    *,
    actor_user_id: uuid.UUID,
    classroom_id: uuid.UUID,
    enrollment_id: uuid.UUID,
    payload: str,
    request_id: uuid.UUID,
    expected_action_id: uuid.UUID | None = None,
    expected_quick_action_id: uuid.UUID | None = None,
    expected_amount: int | None = None,
) -> ScanPostingResult:
    """Post one QR action in caller-owned transaction; never trust browser amounts."""
    access = require_classroom_access(db, user_id=actor_user_id, classroom_id=classroom_id)
    if access.membership.role not in {"owner", "teacher"}:
        raise ClassroomPermissionError("owner or teacher permission is required to post points")

    command, code = parse_scan_command(payload)
    if command == "STUDENT":
        raise ScanValidationError("student scans select a student; they cannot post points")

    request, replayed = _claim_request(
        db, classroom_id=classroom_id, actor_user_id=actor_user_id,
        idempotency_key=str(request_id), request_kind="scan_action",
        request_fingerprint=_fingerprint([
            "scan_action", str(classroom_id), str(actor_user_id),
            str(enrollment_id), command, code,
        ]),
    )
    if replayed:
        if request.request_kind != "scan_action" or request.actor_user_id != actor_user_id:
            raise FinancialIdempotencyConflictError("idempotency key belongs to another request")
        return _scan_posting_result(db, request, replayed=True)

    # Serialize all writers for this enrollment, independent of request IDs.
    enrollment = db.scalar(select(Enrollment).where(
        Enrollment.id == enrollment_id, Enrollment.classroom_id == classroom_id,
        Enrollment.active.is_(True),
    ).with_for_update().execution_options(populate_existing=True))
    if enrollment is None:
        raise ScanValidationError("selected student is not active in this classroom")
    settings = db.get(ClassroomSettings, classroom_id)
    if settings is None:
        raise FinancialIntegrityError("classroom settings not found")

    quick: QuickAction | None = None
    if command == "QUICK":
        quick = db.scalar(select(QuickAction).where(
            QuickAction.classroom_id == classroom_id,
            QuickAction.quick_action_code == code, QuickAction.active.is_(True),
        ).with_for_update().execution_options(populate_existing=True))
        if quick is None:
            raise ScanValidationError("Quick Action is unknown or inactive in this classroom")
        action = db.scalar(select(Action).where(
            Action.id == quick.action_id, Action.classroom_id == classroom_id,
            Action.active.is_(True),
        ).with_for_update().execution_options(populate_existing=True))
    else:
        action = db.scalar(select(Action).where(
            Action.classroom_id == classroom_id, Action.action_code == code,
            Action.active.is_(True),
        ).with_for_update().execution_options(populate_existing=True))
    if action is None:
        raise ScanValidationError("action is unknown or inactive in this classroom")

    amount = action.amount
    if type(amount) is not int or not -(2**31 - 1) <= amount <= 2**31 - 1:
        raise FinancialIntegrityError("action amount is outside the supported integer range")

    def reject(reason: str) -> ScanPostingResult:
        request.status = "rejected"
        request.rejection_code = reason
        request.response_json = {
            "transaction_id": None, "amount": amount,
            "balance_after": enrollment.current_balance, "action_name": action.name,
        }
        db.flush()
        return _scan_posting_result(db, request, replayed=False)

    # Confirmation is bound to the exact mapping and amount previously shown.
    if (
        (expected_action_id is not None and expected_action_id != action.id)
        or (expected_quick_action_id is not None and
            (quick is None or expected_quick_action_id != quick.id))
        or (expected_amount is not None and expected_amount != amount)
    ):
        return reject("configuration_changed")

    if settings.duplicate_scan_seconds > 0 and amount != 0:
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=settings.duplicate_scan_seconds)
        recent = db.scalar(select(FinancialTransaction.id).where(
            FinancialTransaction.classroom_id == classroom_id,
            FinancialTransaction.enrollment_id == enrollment_id,
            FinancialTransaction.action_id == action.id,
            FinancialTransaction.quick_action_id == (quick.id if quick else None),
            FinancialTransaction.actor_user_id == actor_user_id,
            FinancialTransaction.source == "scanner",
            FinancialTransaction.occurred_at >= cutoff,
        ).limit(1))
        if recent is not None:
            return reject("duplicate_scan")

    before = enrollment.current_balance
    after = before + amount
    if after < 0 and not settings.allow_negative_balance:
        return reject("insufficient_balance")
    if not -(2**31) <= after <= 2**31 - 1:
        return reject("balance_out_of_range")

    transaction: FinancialTransaction | None = None
    if amount != 0:
        transaction = FinancialTransaction(
            id=uuid.uuid4(), classroom_id=classroom_id,
            enrollment_id=enrollment_id, financial_request_id=request.id,
            transaction_type="action", source="scanner",
            amount=amount, balance_before=before, balance_after=after,
            actor_user_id=actor_user_id, action_id=action.id,
            quick_action_id=quick.id if quick else None,
            student_code_snapshot=enrollment.student_code,
            action_code_snapshot=action.action_code,
            action_name_snapshot=action.name,
            action_kind_snapshot=action.action_kind,
            quick_action_code_snapshot=quick.quick_action_code if quick else None,
        )
        db.add(transaction)
        enrollment.current_balance = after
        db.flush()

    behavior_event_id: uuid.UUID | None = None
    if action.action_kind in {"behavior_positive", "behavior_negative"}:
        behavior_event_id = uuid.uuid4()
        db.add(BehaviorEvent(
            id=behavior_event_id, classroom_id=classroom_id,
            enrollment_id=enrollment_id,
            behavior_type="positive" if action.action_kind == "behavior_positive" else "negative",
            financial_transaction_id=transaction.id if transaction else None,
            action_id=action.id, action_code_snapshot=action.action_code,
            action_name_snapshot=action.name, created_by_user_id=actor_user_id,
        ))
        db.flush()

    request.response_json = {
        "transaction_id": str(transaction.id) if transaction else None,
        "behavior_event_id": str(behavior_event_id) if behavior_event_id else None,
        "amount": amount, "balance_after": after, "action_name": action.name,
    }
    db.flush()
    return _scan_posting_result(db, request, replayed=False)


class ManualTransactionValidationError(ValueError):
    pass


class ManualEnrollmentNotFoundError(LookupError):
    pass


MANUAL_CATEGORIES = frozenset({"general", "behavior_positive", "behavior_negative"})


@dataclass(frozen=True)
class ManualPostingResult:
    transaction: FinancialTransaction | None
    replayed: bool
    rejection_code: str | None
    balance_after: int


def _manual_posting_result(
    db: Session, request: FinancialRequest, *, replayed: bool,
) -> ManualPostingResult:
    response = request.response_json
    if response is None:
        raise FinancialIntegrityError("manual request has no persisted result")
    transaction_id = response.get("transaction_id")
    transaction = (
        _existing_transaction_for_request(db, request_id=request.id)
        if transaction_id else None
    )
    if transaction is not None and (
        str(transaction.id) != transaction_id
        or transaction.classroom_id != request.classroom_id
        or transaction.transaction_type != "manual"
    ):
        raise FinancialIntegrityError("manual request ledger result is mismatched")
    if (request.status == "completed") != (transaction is not None):
        raise FinancialIntegrityError("manual financial request/ledger state is inconsistent")
    return ManualPostingResult(
        transaction=transaction, replayed=replayed,
        rejection_code=request.rejection_code,
        balance_after=response["balance_after"],
    )


def post_manual_transaction(
    db: Session,
    *,
    actor_user_id: uuid.UUID,
    classroom_id: uuid.UUID,
    enrollment_id: uuid.UUID,
    direction: str,
    points: int,
    category: str,
    note: str,
    request_id: uuid.UUID,
) -> ManualPostingResult:
    """Post an auditable manual entry in the caller's transaction.

    Amount/sign, category and note are validated server-side. The enrollment
    row lock serializes this writer with QR and opening-balance writers.
    """
    if direction not in {"credit", "debit"}:
        raise ManualTransactionValidationError("choose add or subtract")
    if type(points) is not int or not 1 <= points <= 2**31 - 1:
        raise ManualTransactionValidationError("points must be a positive whole number within the supported range")
    if category not in MANUAL_CATEGORIES:
        raise ManualTransactionValidationError("choose a valid category")
    if category == "behavior_positive" and direction != "credit":
        raise ManualTransactionValidationError("positive behavior must add points")
    if category == "behavior_negative" and direction != "debit":
        raise ManualTransactionValidationError("negative behavior must subtract points")
    if not isinstance(note, str) or not 1 <= len(note.strip()) <= 500:
        raise ManualTransactionValidationError("enter a reason of 1–500 characters")
    note = note.strip()

    access = require_classroom_access(
        db, user_id=actor_user_id, classroom_id=classroom_id,
    )
    if access.membership.role not in {"owner", "teacher"}:
        raise ClassroomPermissionError("owner or teacher permission is required to post points")

    amount = points if direction == "credit" else -points
    request, replayed = _claim_request(
        db, classroom_id=classroom_id, actor_user_id=actor_user_id,
        idempotency_key=str(request_id), request_kind="manual",
        request_fingerprint=_fingerprint([
            "manual", str(classroom_id), str(actor_user_id),
            str(enrollment_id), str(amount), category, note,
        ]),
    )
    if replayed:
        if request.request_kind != "manual" or request.actor_user_id != actor_user_id:
            raise FinancialIdempotencyConflictError("request ID belongs to another operation")
        return _manual_posting_result(db, request, replayed=True)

    enrollment = db.scalar(
        select(Enrollment).where(
            Enrollment.id == enrollment_id,
            Enrollment.classroom_id == classroom_id,
            Enrollment.active.is_(True),
        ).with_for_update().execution_options(populate_existing=True)
    )
    if enrollment is None:
        raise ManualEnrollmentNotFoundError("active student enrollment not found")

    settings = db.get(ClassroomSettings, classroom_id)
    if settings is None:
        raise FinancialIntegrityError("classroom settings not found")

    before = enrollment.current_balance
    after = before + amount

    def reject(code: str) -> ManualPostingResult:
        request.status = "rejected"
        request.rejection_code = code
        request.response_json = {"transaction_id": None, "balance_after": before}
        db.flush()
        return _manual_posting_result(db, request, replayed=False)

    if after < 0 and not settings.allow_negative_balance:
        return reject("insufficient_balance")
    if not -(2**31) <= after <= 2**31 - 1:
        return reject("balance_out_of_range")

    transaction = FinancialTransaction(
        id=uuid.uuid4(),
        classroom_id=classroom_id,
        enrollment_id=enrollment_id,
        financial_request_id=request.id,
        transaction_type="manual",
        source="manual",
        amount=amount,
        balance_before=before,
        balance_after=after,
        actor_user_id=actor_user_id,
        note=note,
        manual_category=category,
        student_code_snapshot=enrollment.student_code,
    )
    db.add(transaction)
    enrollment.current_balance = after
    db.flush()

    if category in {"behavior_positive", "behavior_negative"}:
        db.add(BehaviorEvent(
            id=uuid.uuid4(), classroom_id=classroom_id,
            enrollment_id=enrollment_id,
            behavior_type="positive" if category == "behavior_positive" else "negative",
            financial_transaction_id=transaction.id,
            created_by_user_id=actor_user_id,
        ))
        db.flush()

    request.response_json = {
        "transaction_id": str(transaction.id),
        "balance_after": after,
    }
    db.flush()
    return _manual_posting_result(db, request, replayed=False)


class FinancialCorrectionValidationError(ValueError):
    pass


class FinancialCorrectionNotFoundError(LookupError):
    pass


# Rewards, wages, allowances and batches require coordinated domain-specific undo.
REVERSIBLE_TRANSACTION_TYPES = frozenset({
    "opening_balance", "action", "manual", "adjustment", "reversal",
})


REVERSAL_REJECTION_MESSAGES = {
    "already_reversed": "This transaction has already been directly reversed.",
    "unsupported_transaction_type": "This transaction needs a domain-specific refund or correction workflow.",
    "amount_out_of_range": "The reversal amount exceeds the supported integer range.",
    "insufficient_balance": "Insufficient balance to reverse this transaction.",
    "balance_out_of_range": "The resulting balance exceeds the supported integer range.",
}


@dataclass(frozen=True)
class CorrectionPostingResult:
    transaction: FinancialTransaction | None
    replayed: bool
    rejection_code: str | None
    balance_after: int


def _correction_note(note: str) -> str:
    if not isinstance(note, str) or not 1 <= len(note.strip()) <= 500:
        raise FinancialCorrectionValidationError("enter a reason of 1–500 characters")
    return note.strip()


def _correction_result(
    db: Session, request: FinancialRequest, *, kind: str, replayed: bool,
) -> CorrectionPostingResult:
    response = request.response_json
    if response is None:
        raise FinancialIntegrityError("correction request has no persisted result")
    transaction_id = response.get("transaction_id")
    transaction = (
        _existing_transaction_for_request(db, request_id=request.id)
        if transaction_id else None
    )
    if transaction is not None and (
        str(transaction.id) != transaction_id
        or transaction.classroom_id != request.classroom_id
        or transaction.transaction_type != kind
    ):
        raise FinancialIntegrityError("correction ledger result is mismatched")
    if (request.status == "completed") != (transaction is not None):
        raise FinancialIntegrityError("correction request/ledger state is inconsistent")
    return CorrectionPostingResult(
        transaction=transaction, replayed=replayed,
        rejection_code=request.rejection_code,
        balance_after=response["balance_after"],
    )


def _require_correction_permission(
    db: Session, *, actor_user_id: uuid.UUID, classroom_id: uuid.UUID,
) -> None:
    access = require_classroom_access(
        db, user_id=actor_user_id, classroom_id=classroom_id,
    )
    if access.membership.role not in {"owner", "teacher"}:
        raise ClassroomPermissionError("owner or teacher permission is required")


def post_balance_adjustment(
    db: Session,
    *,
    actor_user_id: uuid.UUID,
    classroom_id: uuid.UUID,
    enrollment_id: uuid.UUID,
    target_balance: int,
    note: str,
    request_id: uuid.UUID,
) -> CorrectionPostingResult:
    """Set an active enrollment to a target by posting the locked difference."""
    if type(target_balance) is not int or not -(2**31) <= target_balance <= 2**31 - 1:
        raise FinancialCorrectionValidationError("target must be a supported whole-number balance")
    note = _correction_note(note)
    _require_correction_permission(
        db, actor_user_id=actor_user_id, classroom_id=classroom_id,
    )
    request, replayed = _claim_request(
        db, classroom_id=classroom_id, actor_user_id=actor_user_id,
        idempotency_key=str(request_id), request_kind="balance_adjustment",
        request_fingerprint=_fingerprint([
            "balance_adjustment", str(classroom_id), str(actor_user_id),
            str(enrollment_id), str(target_balance), note,
        ]),
    )
    if replayed:
        if request.request_kind != "balance_adjustment" or request.actor_user_id != actor_user_id:
            raise FinancialIdempotencyConflictError("request ID belongs to another operation")
        return _correction_result(db, request, kind="adjustment", replayed=True)

    enrollment = db.scalar(
        select(Enrollment).where(
            Enrollment.id == enrollment_id,
            Enrollment.classroom_id == classroom_id,
            Enrollment.active.is_(True),
        ).with_for_update().execution_options(populate_existing=True)
    )
    if enrollment is None:
        raise FinancialCorrectionNotFoundError("active enrollment not found")
    settings = db.get(ClassroomSettings, classroom_id)
    if settings is None:
        raise FinancialIntegrityError("classroom settings not found")

    before = enrollment.current_balance
    amount = target_balance - before

    def reject(code: str) -> CorrectionPostingResult:
        request.status = "rejected"
        request.rejection_code = code
        request.response_json = {"transaction_id": None, "balance_after": before}
        db.flush()
        return _correction_result(db, request, kind="adjustment", replayed=False)

    if amount == 0:
        return reject("already_at_target")
    if target_balance < 0 and not settings.allow_negative_balance:
        return reject("negative_balance_disabled")
    if not -(2**31 - 1) <= amount <= 2**31 - 1:
        return reject("amount_out_of_range")

    transaction = FinancialTransaction(
        id=uuid.uuid4(), classroom_id=classroom_id,
        enrollment_id=enrollment_id, financial_request_id=request.id,
        transaction_type="adjustment", source="manual",
        amount=amount, balance_before=before, balance_after=target_balance,
        actor_user_id=actor_user_id, note=note,
        adjustment_target_balance=target_balance,
        student_code_snapshot=enrollment.student_code,
    )
    db.add(transaction)
    enrollment.current_balance = target_balance
    db.flush()
    request.response_json = {
        "transaction_id": str(transaction.id), "balance_after": target_balance,
    }
    db.flush()
    return _correction_result(db, request, kind="adjustment", replayed=False)


def post_transaction_reversal(
    db: Session,
    *,
    actor_user_id: uuid.UUID,
    classroom_id: uuid.UUID,
    enrollment_id: uuid.UUID,
    target_transaction_id: uuid.UUID,
    note: str,
    request_id: uuid.UUID,
) -> CorrectionPostingResult:
    """Append an exact opposite ledger entry; never edit the target transaction."""
    note = _correction_note(note)
    _require_correction_permission(
        db, actor_user_id=actor_user_id, classroom_id=classroom_id,
    )
    request, replayed = _claim_request(
        db, classroom_id=classroom_id, actor_user_id=actor_user_id,
        idempotency_key=str(request_id), request_kind="reversal",
        request_fingerprint=_fingerprint([
            "reversal", str(classroom_id), str(actor_user_id),
            str(enrollment_id), str(target_transaction_id), note,
        ]),
    )
    if replayed:
        if request.request_kind != "reversal" or request.actor_user_id != actor_user_id:
            raise FinancialIdempotencyConflictError("request ID belongs to another operation")
        return _correction_result(db, request, kind="reversal", replayed=True)

    # Also permit authorized historical corrections for inactive enrollments.
    enrollment = db.scalar(
        select(Enrollment).where(
            Enrollment.id == enrollment_id,
            Enrollment.classroom_id == classroom_id,
        ).with_for_update().execution_options(populate_existing=True)
    )
    if enrollment is None:
        raise FinancialCorrectionNotFoundError("enrollment not found")

    target = db.scalar(select(FinancialTransaction).where(
        FinancialTransaction.id == target_transaction_id,
        FinancialTransaction.classroom_id == classroom_id,
        FinancialTransaction.enrollment_id == enrollment_id,
    ))
    if target is None:
        raise FinancialCorrectionNotFoundError("transaction not found for this enrollment")
    settings = db.get(ClassroomSettings, classroom_id)
    if settings is None:
        raise FinancialIntegrityError("classroom settings not found")

    before = enrollment.current_balance
    amount = -target.amount
    after = before + amount

    def reject(code: str) -> CorrectionPostingResult:
        request.status = "rejected"
        request.rejection_code = code
        request.response_json = {"transaction_id": None, "balance_after": before}
        db.flush()
        return _correction_result(db, request, kind="reversal", replayed=False)

    if target.transaction_type not in REVERSIBLE_TRANSACTION_TYPES:
        return reject("unsupported_transaction_type")
    # A reward refund is already a coordinated reversal. Undoing that reversal
    # through the generic path would debit points without restoring the reward
    # purchase/fulfillment/inventory state. It needs its own future workflow.
    if target.transaction_type == "reversal" and target.reverses_transaction_id is not None:
        original_type = db.scalar(select(FinancialTransaction.transaction_type).where(
            FinancialTransaction.id == target.reverses_transaction_id,
            FinancialTransaction.classroom_id == classroom_id,
            FinancialTransaction.enrollment_id == enrollment_id,
        ))
        if original_type == "reward_purchase":
            return reject("unsupported_transaction_type")
    reversed_already = db.scalar(select(FinancialTransaction.id).where(
        FinancialTransaction.classroom_id == classroom_id,
        FinancialTransaction.enrollment_id == enrollment_id,
        FinancialTransaction.reverses_transaction_id == target.id,
    ).limit(1))
    if reversed_already is not None:
        return reject("already_reversed")
    if not -(2**31 - 1) <= amount <= 2**31 - 1:
        return reject("amount_out_of_range")
    if after < 0 and not settings.allow_negative_balance:
        return reject("insufficient_balance")
    if not -(2**31) <= after <= 2**31 - 1:
        return reject("balance_out_of_range")

    transaction = FinancialTransaction(
        id=uuid.uuid4(), classroom_id=classroom_id,
        enrollment_id=enrollment_id, financial_request_id=request.id,
        transaction_type="reversal", source="manual",
        amount=amount, balance_before=before, balance_after=after,
        actor_user_id=actor_user_id, note=note,
        reverses_transaction_id=target.id,
        student_code_snapshot=enrollment.student_code,
    )
    db.add(transaction)
    enrollment.current_balance = after
    db.flush()
    request.response_json = {
        "transaction_id": str(transaction.id), "balance_after": after,
    }
    db.flush()
    return _correction_result(db, request, kind="reversal", replayed=False)

@dataclass(frozen=True)
class ScheduledWageResult:
    payment: ScheduledPayment
    transaction: FinancialTransaction | None
    amount: int
    replayed: bool


def post_weekly_job_wage(
    db: Session,
    *,
    classroom_id: uuid.UUID,
    assignment_id: uuid.UUID,
    period_key: str,
    due_at: datetime,
    local_due_date: date,
    automation_run_id: uuid.UUID | None = None,
) -> ScheduledWageResult | None:
    """Authoritative job-wage writer; caller owns the database transaction.

    Lock the enrollment before the job assignment and job. The durable logical
    identity is assignment + classroom-local week, independent of job renames
    or wage edits after an earlier completed payment. A zero wage records the
    consumed scheduled period, but never creates a zero-value ledger row.
    """
    enrollment = db.scalar(
        select(Enrollment)
        .join(JobAssignment, JobAssignment.enrollment_id == Enrollment.id)
        .where(
            JobAssignment.id == assignment_id,
            JobAssignment.classroom_id == classroom_id,
            Enrollment.classroom_id == classroom_id,
        )
        .with_for_update(of=Enrollment)
        .execution_options(populate_existing=True)
    )
    if enrollment is None or not enrollment.active:
        return None
    assignment = db.scalar(
        select(JobAssignment).where(
            JobAssignment.id == assignment_id,
            JobAssignment.classroom_id == classroom_id,
            JobAssignment.enrollment_id == enrollment.id,
        ).with_for_update().execution_options(populate_existing=True)
    )
    if assignment is None or assignment.ended_on is not None:
        return None
    job = db.scalar(
        select(Job).where(
            Job.id == assignment.job_id,
            Job.classroom_id == classroom_id,
        ).with_for_update().execution_options(populate_existing=True)
    )
    if job is None or not job.active:
        return None
    if (
        assignment.started_on > local_due_date
        or assignment.created_at > due_at
        or enrollment.created_at > due_at
        or (enrollment.started_on is not None and enrollment.started_on > local_due_date)
    ):
        # Joining a class/job after the week's payout deadline cannot earn a
        # retroactive payment for that week.
        return None

    settings = db.scalar(
        select(ClassroomSettings).where(
            ClassroomSettings.classroom_id == classroom_id
        ).with_for_update().execution_options(populate_existing=True)
    )
    if settings is None:
        raise FinancialIntegrityError("classroom settings not found")
    if not settings.weekly_wages_enabled:
        return None
    # A teacher can edit the schedule while a runner is processing candidates.
    # Never post from an obsolete snapshot of the weekly due time.
    expected_due = datetime.combine(
        local_due_date, settings.weekly_wage_time,
        tzinfo=ZoneInfo(settings.timezone),
    ).astimezone(timezone.utc)
    expected_period = (local_due_date - timedelta(days=local_due_date.weekday())).isoformat()
    if (
        settings.weekly_wage_day != local_due_date.weekday()
        or expected_due != due_at
        or expected_period != period_key
    ):
        return None

    amount = job.weekly_wage
    if type(amount) is not int or not 0 <= amount <= 2**31 - 1:
        raise FinancialIntegrityError("job wage is outside the supported integer range")

    request, replayed = _claim_request(
        db, classroom_id=classroom_id, actor_user_id=None,
        idempotency_key=f"job-wage:{assignment_id}:{period_key}",
        request_kind="job_wage",
        request_fingerprint=_fingerprint([
            "job_wage", str(classroom_id), str(assignment_id), period_key,
        ]),
    )
    if replayed:
        if request.request_kind != "job_wage":
            raise FinancialIdempotencyConflictError("wage key belongs to another operation")
        payment = db.scalar(select(ScheduledPayment).where(
            ScheduledPayment.classroom_id == classroom_id,
            ScheduledPayment.payment_type == "job_wage",
            ScheduledPayment.job_assignment_id == assignment_id,
            ScheduledPayment.period_key == period_key,
        ))
        if payment is None or request.response_json is None:
            raise FinancialIntegrityError("completed wage request has no scheduled payment")
        transaction = (
            db.get(FinancialTransaction, payment.financial_transaction_id)
            if payment.financial_transaction_id else None
        )
        if (payment.financial_transaction_id is not None and transaction is None):
            raise FinancialIntegrityError("completed wage ledger transaction is missing")
        if request.response_json.get("scheduled_payment_id") != str(payment.id):
            raise FinancialIntegrityError("wage request/payment identity mismatch")
        return ScheduledWageResult(
            payment=payment, transaction=transaction,
            amount=payment.amount_snapshot, replayed=True,
        )

    before = enrollment.current_balance
    after = before + amount
    if not -(2**31) <= after <= 2**31 - 1:
        raise FinancialIntegrityError("wage would exceed the supported balance range")

    transaction = None
    if amount:
        transaction = FinancialTransaction(
            id=uuid.uuid4(), classroom_id=classroom_id,
            enrollment_id=enrollment.id, financial_request_id=request.id,
            transaction_type="job_wage", source="automatic", amount=amount,
            balance_before=before, balance_after=after, actor_user_id=None,
            note=f"Weekly wage: {job.name} (week of {period_key})",
            job_assignment_id=assignment.id, job_code_snapshot=job.job_code,
            job_name_snapshot=job.name, job_wage_snapshot=amount,
            student_code_snapshot=enrollment.student_code,
        )
        db.add(transaction)
        enrollment.current_balance = after
        db.flush()

    payment = ScheduledPayment(
        id=uuid.uuid4(), classroom_id=classroom_id,
        payment_type="job_wage", enrollment_id=enrollment.id,
        job_assignment_id=assignment.id, period_key=period_key,
        amount_snapshot=amount, automation_run_id=automation_run_id,
        financial_transaction_id=transaction.id if transaction else None,
    )
    db.add(payment)
    db.flush()
    request.response_json = {
        "scheduled_payment_id": str(payment.id),
        "transaction_id": str(transaction.id) if transaction else None,
        "amount": amount, "balance_after": after,
    }
    db.flush()
    return ScheduledWageResult(
        payment=payment, transaction=transaction, amount=amount, replayed=False,
    )


@dataclass(frozen=True)
class ScheduledAllowanceResult:
    payment: ScheduledPayment
    transaction: FinancialTransaction | None
    amount: int
    replayed: bool


def post_weekly_allowance(
    db: Session,
    *,
    classroom_id: uuid.UUID,
    enrollment_id: uuid.UUID,
    period_key: str,
    due_at: datetime,
    local_due_date: date,
    automation_run_id: uuid.UUID | None = None,
) -> ScheduledAllowanceResult | None:
    """Post exactly one allowance per enrollment and classroom-local week.

    The caller commits the ledger, cached balance, request, and payment together.
    Locking the enrollment serializes all financial writers for this student.
    """
    enrollment = db.scalar(
        select(Enrollment).where(
            Enrollment.id == enrollment_id,
            Enrollment.classroom_id == classroom_id,
        ).with_for_update().execution_options(populate_existing=True)
    )
    if enrollment is None or not enrollment.active:
        return None
    if (
        enrollment.created_at > due_at
        or (enrollment.started_on is not None and enrollment.started_on > local_due_date)
        or (enrollment.ended_on is not None and enrollment.ended_on < local_due_date)
    ):
        # Do not pay retroactively for enrollments that joined after payday.
        return None

    settings = db.scalar(
        select(ClassroomSettings).where(
            ClassroomSettings.classroom_id == classroom_id,
        ).with_for_update().execution_options(populate_existing=True)
    )
    if settings is None:
        raise FinancialIntegrityError("classroom settings not found")
    if not settings.weekly_allowance_enabled:
        return None

    # Settings can change while a scheduler is reading classrooms/students.
    expected_due = datetime.combine(
        local_due_date, settings.weekly_allowance_time,
        tzinfo=ZoneInfo(settings.timezone),
    ).astimezone(timezone.utc)
    expected_week = (
        local_due_date - timedelta(days=local_due_date.weekday())
    ).isoformat()
    if (
        due_at.tzinfo is None
        or settings.weekly_allowance_day != local_due_date.weekday()
        or expected_due != due_at.astimezone(timezone.utc)
        or expected_week != period_key
    ):
        return None

    amount = settings.weekly_allowance_amount
    if type(amount) is not int or not 0 <= amount <= 2**31 - 1:
        raise FinancialIntegrityError("weekly allowance is outside the supported integer range")

    request, replayed = _claim_request(
        db, classroom_id=classroom_id, actor_user_id=None,
        idempotency_key=f"allowance:{enrollment_id}:{period_key}",
        request_kind="allowance",
        request_fingerprint=_fingerprint([
            "allowance", str(classroom_id), str(enrollment_id), period_key,
        ]),
    )
    if replayed:
        if request.request_kind != "allowance":
            raise FinancialIdempotencyConflictError("allowance key belongs to another operation")
        payment = db.scalar(select(ScheduledPayment).where(
            ScheduledPayment.classroom_id == classroom_id,
            ScheduledPayment.payment_type == "allowance",
            ScheduledPayment.enrollment_id == enrollment_id,
            ScheduledPayment.period_key == period_key,
        ))
        if payment is None or request.response_json is None:
            raise FinancialIntegrityError("completed allowance request has no scheduled payment")
        transaction = (
            db.get(FinancialTransaction, payment.financial_transaction_id)
            if payment.financial_transaction_id else None
        )
        if (
            request.response_json.get("scheduled_payment_id") != str(payment.id)
            or request.response_json.get("transaction_id")
            != (str(transaction.id) if transaction else None)
            or (payment.financial_transaction_id is not None and transaction is None)
            or (transaction is not None and (
                transaction.financial_request_id != request.id
                or transaction.classroom_id != classroom_id
                or transaction.enrollment_id != enrollment_id
                or transaction.transaction_type != "allowance"
            ))
        ):
            raise FinancialIntegrityError("allowance request/payment/ledger mismatch")
        return ScheduledAllowanceResult(
            payment=payment, transaction=transaction,
            amount=payment.amount_snapshot, replayed=True,
        )

    before = enrollment.current_balance
    after = before + amount
    if not -(2**31) <= after <= 2**31 - 1:
        raise FinancialIntegrityError("allowance would exceed the supported balance range")

    transaction = None
    if amount:
        transaction = FinancialTransaction(
            id=uuid.uuid4(), classroom_id=classroom_id,
            enrollment_id=enrollment.id, financial_request_id=request.id,
            transaction_type="allowance", source="automatic", amount=amount,
            balance_before=before, balance_after=after, actor_user_id=None,
            note=f"Weekly allowance (week of {period_key})",
            student_code_snapshot=enrollment.student_code,
        )
        db.add(transaction)
        enrollment.current_balance = after
        db.flush()

    payment = ScheduledPayment(
        id=uuid.uuid4(), classroom_id=classroom_id,
        payment_type="allowance", enrollment_id=enrollment.id,
        job_assignment_id=None, period_key=period_key,
        amount_snapshot=amount, automation_run_id=automation_run_id,
        financial_transaction_id=transaction.id if transaction else None,
    )
    db.add(payment)
    db.flush()
    request.response_json = {
        "scheduled_payment_id": str(payment.id),
        "transaction_id": str(transaction.id) if transaction else None,
        "amount": amount, "balance_after": after,
    }
    db.flush()
    return ScheduledAllowanceResult(
        payment=payment, transaction=transaction, amount=amount, replayed=False,
    )


class RewardPurchaseNotFoundError(LookupError):
    pass


class RewardPurchaseValidationError(ValueError):
    pass


@dataclass(frozen=True)
class RewardPurchaseResult:
    purchase: RewardPurchase | None
    transaction: FinancialTransaction | None
    replayed: bool
    rejection_code: str | None
    balance_after: int


def _reward_purchase_result(
    db: Session, request: FinancialRequest, *, replayed: bool,
) -> RewardPurchaseResult:
    response = request.response_json
    if response is None:
        raise FinancialIntegrityError("reward purchase request is missing its result")
    transaction_id = response.get("transaction_id")
    purchase_id = response.get("purchase_id")
    if request.status == "rejected":
        if transaction_id is not None or purchase_id is not None or not request.rejection_code:
            raise FinancialIntegrityError("rejected reward purchase has inconsistent result")
        return RewardPurchaseResult(
            purchase=None, transaction=None, replayed=replayed,
            rejection_code=request.rejection_code,
            balance_after=response["balance_after"],
        )
    if request.status != "completed" or not transaction_id or not purchase_id:
        raise FinancialIntegrityError("completed reward purchase is missing ledger or purchase")
    transaction = _existing_transaction_for_request(db, request_id=request.id)
    purchase = db.get(RewardPurchase, uuid.UUID(purchase_id))
    if (
        str(transaction.id) != transaction_id
        or transaction.classroom_id != request.classroom_id
        or transaction.transaction_type != "reward_purchase"
        or transaction.source != "reward_store"
        or purchase is None
        or purchase.purchase_transaction_id != transaction.id
        or purchase.classroom_id != transaction.classroom_id
        or purchase.enrollment_id != transaction.enrollment_id
        or purchase.reward_id != transaction.reward_id
        or purchase.price_snapshot != -transaction.amount
        or response.get("balance_after") != transaction.balance_after
    ):
        raise FinancialIntegrityError("reward purchase ledger and purchase records disagree")
    return RewardPurchaseResult(
        purchase=purchase, transaction=transaction, replayed=replayed,
        rejection_code=None, balance_after=transaction.balance_after,
    )


def post_reward_purchase(
    db: Session,
    *,
    actor_user_id: uuid.UUID,
    classroom_id: uuid.UUID,
    enrollment_id: uuid.UUID,
    reward_id: uuid.UUID,
    expected_price: int,
    request_id: uuid.UUID,
    now: datetime | None = None,
) -> RewardPurchaseResult:
    """Buy one reward in the caller's transaction, using server-owned prices.

    The same service is called by both the student page and classroom store.
    All balance writers lock Enrollment first, then Reward for stock changes.
    A completed or rejected request is immutable and idempotently replayed.
    """
    if type(expected_price) is not int or not 1 <= expected_price <= 2**31 - 1:
        raise RewardPurchaseValidationError("expected price must be a positive whole number")
    if type(request_id) is not uuid.UUID:
        raise RewardPurchaseValidationError("request ID must be a UUID")
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None or now.utcoffset() is None:
        raise RewardPurchaseValidationError("purchase clock must be timezone-aware")

    access = require_classroom_access(
        db, user_id=actor_user_id, classroom_id=classroom_id,
    )
    if access.membership.role not in {"owner", "teacher"}:
        raise ClassroomPermissionError("owner or teacher permission is required")

    request, replayed = _claim_request(
        db, classroom_id=classroom_id, actor_user_id=actor_user_id,
        idempotency_key=str(request_id), request_kind="reward_purchase",
        request_fingerprint=_fingerprint([
            "reward_purchase", str(classroom_id), str(actor_user_id),
            str(enrollment_id), str(reward_id), str(expected_price),
        ]),
    )
    if replayed:
        if request.request_kind != "reward_purchase" or request.actor_user_id != actor_user_id:
            raise FinancialIdempotencyConflictError("request ID belongs to another operation")
        return _reward_purchase_result(db, request, replayed=True)

    enrollment = db.scalar(select(Enrollment).where(
        Enrollment.id == enrollment_id,
        Enrollment.classroom_id == classroom_id,
    ).with_for_update().execution_options(populate_existing=True))
    if enrollment is None:
        raise RewardPurchaseNotFoundError("student enrollment not found in classroom")
    reward = db.scalar(select(Reward).where(
        Reward.id == reward_id, Reward.classroom_id == classroom_id,
    ).with_for_update().execution_options(populate_existing=True))
    if reward is None:
        raise RewardPurchaseNotFoundError("reward not found in classroom")

    before = enrollment.current_balance

    def reject(code: str) -> RewardPurchaseResult:
        request.status = "rejected"
        request.rejection_code = code
        request.response_json = {
            "transaction_id": None, "purchase_id": None,
            "balance_after": before,
        }
        db.flush()
        return _reward_purchase_result(db, request, replayed=False)

    if not enrollment.active:
        return reject("inactive_student")
    if not reward.active:
        return reject("inactive_reward")
    if reward.available_from is not None and now < reward.available_from:
        return reject("not_yet_available")
    if reward.available_until is not None and now >= reward.available_until:
        return reject("no_longer_available")

    price = reward.price_points
    if type(price) is not int or not 1 <= price <= 2**31 - 1:
        raise FinancialIntegrityError("reward has an invalid integer price")
    if price != expected_price:
        return reject("price_changed")
    if reward.inventory_tracking and (
        reward.quantity_available is None or reward.quantity_available < 1
    ):
        return reject("out_of_stock")

    # Purchases require sufficient points regardless of the classroom's
    # separate allow-negative-balance setting for other transactions.
    if before < price:
        return reject("insufficient_balance")
    after = before - price
    if not -(2**31) <= after <= 2**31 - 1:
        raise FinancialIntegrityError("purchase balance exceeds supported integer range")

    transaction = FinancialTransaction(
        id=uuid.uuid4(), classroom_id=classroom_id,
        enrollment_id=enrollment.id, financial_request_id=request.id,
        transaction_type="reward_purchase", source="reward_store",
        amount=-price, balance_before=before, balance_after=after,
        actor_user_id=actor_user_id,
        note=f"Reward purchase: {reward.name}",
        reward_id=reward.id, reward_code_snapshot=reward.reward_code,
        reward_name_snapshot=reward.name, reward_price_snapshot=price,
        student_code_snapshot=enrollment.student_code,
    )
    db.add(transaction)
    enrollment.current_balance = after
    db.flush()

    purchase = RewardPurchase(
        id=uuid.uuid4(), classroom_id=classroom_id,
        enrollment_id=enrollment.id, reward_id=reward.id,
        purchase_transaction_id=transaction.id,
        reward_code_snapshot=reward.reward_code,
        reward_name_snapshot=reward.name,
        reward_type_snapshot=reward.reward_type,
        price_snapshot=price, fulfillment_status="unused",
        purchased_by_user_id=actor_user_id,
    )
    db.add(purchase)
    db.flush()
    db.add(RewardFulfillmentEvent(
        id=uuid.uuid4(), reward_purchase_id=purchase.id,
        from_status=None, to_status="unused", actor_user_id=actor_user_id,
    ))

    if reward.inventory_tracking:
        quantity_before = reward.quantity_available
        quantity_after = quantity_before - 1
        reward.quantity_available = quantity_after
        reward.updated_at = datetime.now(timezone.utc)
        db.add(RewardInventoryEvent(
            id=uuid.uuid4(), classroom_id=classroom_id,
            reward_id=reward.id, reward_purchase_id=purchase.id,
            financial_transaction_id=transaction.id,
            event_type="purchase_decrement", delta=-1,
            quantity_before=quantity_before, quantity_after=quantity_after,
            actor_user_id=actor_user_id,
        ))

    request.response_json = {
        "transaction_id": str(transaction.id),
        "purchase_id": str(purchase.id),
        "balance_after": after,
    }
    db.flush()
    return RewardPurchaseResult(
        purchase=purchase, transaction=transaction, replayed=False,
        rejection_code=None, balance_after=after,
    )


@dataclass(frozen=True)
class RewardRefundResult:
    purchase: RewardPurchase | None
    transaction: FinancialTransaction | None
    replayed: bool
    rejection_code: str | None
    balance_after: int


def _reward_refund_result(
    db: Session, request: FinancialRequest, *, replayed: bool,
) -> RewardRefundResult:
    response = request.response_json
    if response is None:
        raise FinancialIntegrityError("reward refund has no stored result")
    transaction_id = response.get("transaction_id")
    purchase_id = response.get("purchase_id")
    if request.status == "rejected":
        if transaction_id is not None or not request.rejection_code:
            raise FinancialIntegrityError("rejected reward refund has an inconsistent result")
        return RewardRefundResult(
            purchase=None, transaction=None, replayed=replayed,
            rejection_code=request.rejection_code,
            balance_after=response["balance_after"],
        )
    if request.status != "completed" or not transaction_id or not purchase_id:
        raise FinancialIntegrityError("completed reward refund has no reversal or purchase")
    transaction = _existing_transaction_for_request(db, request_id=request.id)
    purchase = db.get(RewardPurchase, uuid.UUID(purchase_id))
    if (
        purchase is None
        or str(transaction.id) != transaction_id
        or transaction.classroom_id != request.classroom_id
        or transaction.transaction_type != "reversal"
        or transaction.reverses_transaction_id != purchase.purchase_transaction_id
        or transaction.enrollment_id != purchase.enrollment_id
        or transaction.reward_id != purchase.reward_id
        or transaction.amount != purchase.price_snapshot
        or purchase.classroom_id != request.classroom_id
        or purchase.fulfillment_status != "cancelled"
        or response.get("balance_after") != transaction.balance_after
    ):
        raise FinancialIntegrityError("reward refund and reversal ledger disagree")
    return RewardRefundResult(
        purchase=purchase, transaction=transaction, replayed=replayed,
        rejection_code=None, balance_after=transaction.balance_after,
    )


def post_reward_refund(
    db: Session,
    *,
    actor_user_id: uuid.UUID,
    classroom_id: uuid.UUID,
    enrollment_id: uuid.UUID,
    purchase_id: uuid.UUID,
    note: str,
    request_id: uuid.UUID,
) -> RewardRefundResult:
    """Append an exact reversal of an unused reward purchase, atomically.

    Never delete or overwrite financial entries. A refund also cancels the
    purchase, appends a fulfillment event and, if the purchase consumed stock,
    restores one unit with an inventory event. The caller commits or rolls back.
    """
    if any(type(x) is not uuid.UUID for x in (enrollment_id, purchase_id, request_id)):
        raise RewardPurchaseValidationError("enrollment, purchase, and request IDs must be UUIDs")
    note = _correction_note(note)
    _require_correction_permission(
        db, actor_user_id=actor_user_id, classroom_id=classroom_id,
    )

    request, replayed = _claim_request(
        db, classroom_id=classroom_id, actor_user_id=actor_user_id,
        idempotency_key=str(request_id), request_kind="reward_refund",
        request_fingerprint=_fingerprint([
            "reward_refund", str(classroom_id), str(actor_user_id),
            str(enrollment_id), str(purchase_id), note,
        ]),
    )
    if replayed:
        if request.request_kind != "reward_refund" or request.actor_user_id != actor_user_id:
            raise FinancialIdempotencyConflictError("request ID belongs to another operation")
        return _reward_refund_result(db, request, replayed=True)

    # Resolve the immutable purchase account without taking a lock. Acquire
    # locks in the same order as buying: enrollment first, then reward, then
    # purchase. Even refunds of different purchases serialize per student.
    record = db.scalar(select(RewardPurchase).where(
        RewardPurchase.id == purchase_id,
        RewardPurchase.classroom_id == classroom_id,
        RewardPurchase.enrollment_id == enrollment_id,
    ))
    if record is None:
        raise RewardPurchaseNotFoundError("reward purchase not found in classroom")
    enrollment = db.scalar(select(Enrollment).where(
        Enrollment.id == record.enrollment_id,
        Enrollment.classroom_id == classroom_id,
    ).with_for_update().execution_options(populate_existing=True))
    if enrollment is None:
        raise FinancialIntegrityError("reward purchase enrollment is missing")
    reward = db.scalar(select(Reward).where(
        Reward.id == record.reward_id,
        Reward.classroom_id == classroom_id,
    ).with_for_update().execution_options(populate_existing=True))
    if reward is None:
        raise FinancialIntegrityError("purchased reward is missing")
    purchase = db.scalar(select(RewardPurchase).where(
        RewardPurchase.id == purchase_id,
        RewardPurchase.classroom_id == classroom_id,
        RewardPurchase.enrollment_id == enrollment.id,
        RewardPurchase.reward_id == reward.id,
    ).with_for_update().execution_options(populate_existing=True))
    if purchase is None:
        raise FinancialIntegrityError("reward purchase changed while being refunded")

    before = enrollment.current_balance

    def reject(code: str) -> RewardRefundResult:
        request.status = "rejected"
        request.rejection_code = code
        request.response_json = {
            "transaction_id": None, "purchase_id": str(purchase.id),
            "balance_after": before,
        }
        db.flush()
        return _reward_refund_result(db, request, replayed=False)

    if purchase.fulfillment_status == "cancelled":
        return reject("already_refunded")
    if purchase.fulfillment_status != "unused":
        return reject("already_redeemed")

    original = db.scalar(select(FinancialTransaction).where(
        FinancialTransaction.id == purchase.purchase_transaction_id,
        FinancialTransaction.classroom_id == classroom_id,
        FinancialTransaction.enrollment_id == enrollment.id,
        FinancialTransaction.reward_id == reward.id,
    ))
    if (
        original is None
        or original.transaction_type != "reward_purchase"
        or original.source != "reward_store"
        or original.amount != -purchase.price_snapshot
        or original.reward_price_snapshot != purchase.price_snapshot
        or original.reward_code_snapshot != purchase.reward_code_snapshot
        or original.reward_name_snapshot != purchase.reward_name_snapshot
    ):
        raise FinancialIntegrityError("original reward purchase ledger is inconsistent")
    previously_reversed = db.scalar(select(FinancialTransaction.id).where(
        FinancialTransaction.classroom_id == classroom_id,
        FinancialTransaction.enrollment_id == enrollment.id,
        FinancialTransaction.reverses_transaction_id == original.id,
    ).limit(1))
    if previously_reversed is not None:
        raise FinancialIntegrityError("uncancelled reward purchase already has a reversal")

    amount = purchase.price_snapshot
    after = before + amount
    if after > 2**31 - 1:
        return reject("balance_out_of_range")

    decrement = db.scalar(select(RewardInventoryEvent).where(
        RewardInventoryEvent.classroom_id == classroom_id,
        RewardInventoryEvent.reward_id == reward.id,
        RewardInventoryEvent.reward_purchase_id == purchase.id,
        RewardInventoryEvent.financial_transaction_id == original.id,
        RewardInventoryEvent.event_type == "purchase_decrement",
    ))
    if decrement is not None and (
        decrement.delta != -1
        or not reward.inventory_tracking
        or reward.quantity_available is None
        or reward.quantity_available < 0
    ):
        raise FinancialIntegrityError("inventory tracking changed after the purchase")
    if decrement is not None and reward.quantity_available == 2**31 - 1:
        return reject("stock_limit_exceeded")

    reversal = FinancialTransaction(
        id=uuid.uuid4(), classroom_id=classroom_id,
        enrollment_id=enrollment.id, financial_request_id=request.id,
        transaction_type="reversal", source="manual",
        amount=amount, balance_before=before, balance_after=after,
        actor_user_id=actor_user_id, note=f"Reward refund: {note}",
        reverses_transaction_id=original.id,
        reward_id=reward.id,
        reward_code_snapshot=purchase.reward_code_snapshot,
        reward_name_snapshot=purchase.reward_name_snapshot,
        reward_price_snapshot=amount,
        student_code_snapshot=enrollment.student_code,
    )
    db.add(reversal)
    enrollment.current_balance = after
    purchase.fulfillment_status = "cancelled"
    db.flush()
    db.add(RewardFulfillmentEvent(
        id=uuid.uuid4(), reward_purchase_id=purchase.id,
        from_status="unused", to_status="cancelled",
        actor_user_id=actor_user_id, note=note,
    ))
    if decrement is not None:
        quantity_before = reward.quantity_available
        quantity_after = quantity_before + 1
        reward.quantity_available = quantity_after
        reward.updated_at = datetime.now(timezone.utc)
        db.add(RewardInventoryEvent(
            id=uuid.uuid4(), classroom_id=classroom_id,
            reward_id=reward.id, reward_purchase_id=purchase.id,
            financial_transaction_id=reversal.id,
            event_type="refund_restore", delta=1,
            quantity_before=quantity_before, quantity_after=quantity_after,
            actor_user_id=actor_user_id, note=note,
        ))

    request.response_json = {
        "transaction_id": str(reversal.id), "purchase_id": str(purchase.id),
        "balance_after": after,
    }
    db.flush()
    return RewardRefundResult(
        purchase=purchase, transaction=reversal, replayed=False,
        rejection_code=None, balance_after=after,
    )
