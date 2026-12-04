from __future__ import annotations

import re
import uuid
from datetime import date
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import RedirectResponse, StreamingResponse
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth_context import current_user_from_request
from app.csrf import csrf_token_for_request, set_csrf_cookie, validate_csrf
from app.database import SessionLocal, get_db
from app.services.classrooms import ClassroomNotFoundError, ClassroomPermissionError
from app.services.financial import (
    FinancialCorrectionNotFoundError, FinancialCorrectionValidationError,
    FinancialIdempotencyConflictError, REVERSAL_REJECTION_MESSAGES, post_transaction_reversal,
)
from app.services.transaction_details import (
    TransactionNotFoundError, TransactionNoteConflictError, TransactionNoteValidationError,
    append_transaction_note, get_transaction_detail,
)
from app.services.transaction_exports import iter_classroom_transaction_csv
from app.services.transaction_history import (
    MANUAL_CATEGORIES,
    TRANSACTION_SOURCES,
    TRANSACTION_TYPES,
    TransactionHistoryEnrollmentNotFoundError,
    TransactionHistoryValidationError,
    list_classroom_transactions,
    select_classroom_transactions,
)
from app.web import templates


router = APIRouter(prefix="/classrooms/{classroom_id}/transactions", tags=["transactions"])


def _date_filter(raw: str, label: str) -> date | None:
    if not raw:
        return None
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", raw):
        raise TransactionHistoryValidationError(f"{label} must use YYYY-MM-DD")
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise TransactionHistoryValidationError(f"{label} must be a valid date") from exc


@router.get("")
def classroom_transactions(
    classroom_id: uuid.UUID,
    request: Request,
    enrollment_id: uuid.UUID | None = None,
    transaction_type: str = "",
    source: str = "",
    category: str = "",
    date_from: str = "",
    date_to: str = "",
    before: int | None = None,
    db: Session = Depends(get_db),
):
    user = current_user_from_request(request, db)
    if user is None:
        return RedirectResponse("/auth/login", status_code=status.HTTP_303_SEE_OTHER)

    try:
        page = list_classroom_transactions(
            db,
            user_id=user.id,
            classroom_id=classroom_id,
            enrollment_id=enrollment_id,
            transaction_type=transaction_type,
            source=source,
            category=category,
            date_from=_date_filter(date_from, "start date"),
            date_to=_date_filter(date_to, "end date"),
            before=before,
        )
    except ClassroomNotFoundError:
        raise HTTPException(status_code=404, detail="classroom not found")
    except TransactionHistoryEnrollmentNotFoundError:
        raise HTTPException(status_code=404, detail="student enrollment not found")
    except TransactionHistoryValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    selected = {
        "enrollment_id": str(enrollment_id) if enrollment_id else "",
        "transaction_type": transaction_type,
        "source": source,
        "category": category,
        "date_from": date_from,
        "date_to": date_to,
    }
    filter_query = {key: val for key, val in selected.items() if val}
    export_url = f"/classrooms/{classroom_id}/transactions/export.csv"
    if filter_query:
        export_url += "?" + urlencode(filter_query)

    next_url = None
    if page.next_before is not None:
        query = {key: val for key, val in selected.items() if val}
        query["before"] = str(page.next_before)
        next_url = (
            f"/classrooms/{classroom_id}/transactions?" + urlencode(query)
        )

    return templates.TemplateResponse(
        request=request,
        name="transaction_history.html",
        context={
            "classroom": page.access.classroom,
            "rows": page.rows,
            "roster": page.roster,
            "selected": selected,
            "transaction_types": TRANSACTION_TYPES,
            "transaction_sources": TRANSACTION_SOURCES,
            "manual_categories": MANUAL_CATEGORIES,
            "next_url": next_url,
            "export_url": export_url,
            "timezone_name": page.timezone_name,
        },
    )


@router.get("/export.csv")
def classroom_transactions_csv(
    classroom_id: uuid.UUID,
    request: Request,
    enrollment_id: uuid.UUID | None = None,
    transaction_type: str = "",
    source: str = "",
    category: str = "",
    date_from: str = "",
    date_to: str = "",
    db: Session = Depends(get_db),
):
    user = current_user_from_request(request, db)
    if user is None:
        return RedirectResponse("/auth/login", status_code=status.HTTP_303_SEE_OTHER)

    filters = {
        "user_id": user.id,
        "classroom_id": classroom_id,
        "include_archived_classroom": True,
        "enrollment_id": enrollment_id,
        "transaction_type": transaction_type,
        "source": source,
        "category": category,
    }
    try:
        filters["date_from"] = _date_filter(date_from, "start date")
        filters["date_to"] = _date_filter(date_to, "end date")
        # Validate membership and filters before returning streaming headers.
        select_classroom_transactions(db, **filters)
    except ClassroomNotFoundError:
        raise HTTPException(status_code=404, detail="classroom not found")
    except TransactionHistoryEnrollmentNotFoundError:
        raise HTTPException(status_code=404, detail="student enrollment not found")
    except TransactionHistoryValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    def generate_csv():
        # Own the session inside the streaming iterator; request dependencies may
        # have closed by the time Starlette consumes a streaming response.
        with SessionLocal() as export_db, export_db.begin():
            export_db.execute(text(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
            ))
            # Recheck membership in the export session. The transaction snapshot
            # holds a consistent, read-only ledger view for the full download.
            selection = select_classroom_transactions(export_db, **filters)
            yield from iter_classroom_transaction_csv(export_db, selection)

    return StreamingResponse(
        generate_csv(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": (
                f'attachment; filename="qrbank-classroom-{classroom_id}-transactions.csv"'
            ),
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _transaction_path(classroom_id: uuid.UUID, transaction_id: uuid.UUID) -> str:
    return f"/classrooms/{classroom_id}/transactions/{transaction_id}"


def _load_detail(db: Session, user_id: uuid.UUID, classroom_id: uuid.UUID, transaction_id: uuid.UUID):
    try:
        return get_transaction_detail(
            db, user_id=user_id, classroom_id=classroom_id, transaction_id=transaction_id,
        )
    except (ClassroomNotFoundError, TransactionNotFoundError) as exc:
        raise HTTPException(status_code=404, detail="transaction not found") from exc


def _detail_response(request: Request, detail, *, status_code=200, error=None, result=None):
    token = csrf_token_for_request(request)
    response = templates.TemplateResponse(
        request=request, name="transaction_detail.html", status_code=status_code,
        context={"detail": detail, "csrf_token": token, "error": error, "result": result,
                 "note_request_id": uuid.uuid4(), "reversal_request_id": uuid.uuid4()},
        headers={"Cache-Control": "private, no-store"},
    )
    set_csrf_cookie(response, token)
    return response


@router.get("/{transaction_id}")
def transaction_detail(
    classroom_id: uuid.UUID, transaction_id: uuid.UUID, request: Request,
    result: str = "", db: Session = Depends(get_db),
):
    user = current_user_from_request(request, db)
    if user is None:
        return RedirectResponse("/auth/login", status_code=303)
    return _detail_response(request, _load_detail(db, user.id, classroom_id, transaction_id), result=result)


@router.post("/{transaction_id}/notes")
def add_transaction_note(
    classroom_id: uuid.UUID, transaction_id: uuid.UUID, request: Request,
    note: str = Form(...), request_id: uuid.UUID = Form(...),
    csrf_token: str = Form(...), db: Session = Depends(get_db),
):
    validate_csrf(request, csrf_token)
    user = current_user_from_request(request, db)
    if user is None:
        return RedirectResponse("/auth/login", status_code=303)
    try:
        append_transaction_note(
            db, user_id=user.id, classroom_id=classroom_id, transaction_id=transaction_id,
            request_id=request_id, note=note,
        )
        db.commit()
    except (ClassroomNotFoundError, TransactionNotFoundError):
        db.rollback()
        raise HTTPException(status_code=404, detail="transaction not found")
    except ClassroomPermissionError:
        db.rollback()
        raise HTTPException(status_code=403, detail="owner or teacher permission is required")
    except (TransactionNoteValidationError, TransactionNoteConflictError) as exc:
        db.rollback()
        return _detail_response(
            request, _load_detail(db, user.id, classroom_id, transaction_id),
            status_code=409 if isinstance(exc, TransactionNoteConflictError) else 400, error=str(exc),
        )
    except IntegrityError as exc:
        db.rollback()
        if getattr(getattr(exc.orig, "diag", None), "constraint_name", None) != "classroom_archived":
            raise
        raise HTTPException(status_code=409, detail="Archived classrooms are read-only.") from exc
    return RedirectResponse(_transaction_path(classroom_id, transaction_id) + "?result=note", status_code=303)


@router.post("/{transaction_id}/reverse")
def reverse_transaction_from_detail(
    classroom_id: uuid.UUID, transaction_id: uuid.UUID, request: Request,
    note: str = Form(...), request_id: uuid.UUID = Form(...), confirm: bool = Form(False),
    csrf_token: str = Form(...), db: Session = Depends(get_db),
):
    validate_csrf(request, csrf_token)
    user = current_user_from_request(request, db)
    if user is None:
        return RedirectResponse("/auth/login", status_code=303)
    detail = _load_detail(db, user.id, classroom_id, transaction_id)
    if not detail.can_manage:
        raise HTTPException(status_code=403, detail="An owner or teacher of an active classroom is required.")
    if not confirm:
        return _detail_response(request, detail, status_code=400, error="Confirm the reversal before posting it.")
    try:
        outcome = post_transaction_reversal(
            db, actor_user_id=user.id, classroom_id=classroom_id,
            enrollment_id=detail.transaction.enrollment_id, target_transaction_id=transaction_id,
            note=note, request_id=request_id,
        )
        db.commit()
    except (ClassroomNotFoundError, FinancialCorrectionNotFoundError):
        db.rollback()
        raise HTTPException(status_code=404, detail="transaction not found")
    except ClassroomPermissionError:
        db.rollback()
        raise HTTPException(status_code=403, detail="owner or teacher permission is required")
    except FinancialIdempotencyConflictError:
        db.rollback()
        return _detail_response(
            request, _load_detail(db, user.id, classroom_id, transaction_id),
            status_code=409, error="This form was already used. Check the transaction before trying again.",
        )
    except FinancialCorrectionValidationError as exc:
        db.rollback()
        return _detail_response(request, detail, status_code=400, error=str(exc))
    except IntegrityError as exc:
        db.rollback()
        if getattr(getattr(exc.orig, "diag", None), "constraint_name", None) != "classroom_archived":
            raise
        raise HTTPException(status_code=409, detail="Archived classrooms are read-only.") from exc
    except Exception:
        db.rollback()
        raise
    if outcome.rejection_code:
        message = REVERSAL_REJECTION_MESSAGES.get(outcome.rejection_code,
                                                  "Reversal rejected; no points were changed.")
        return _detail_response(
            request, _load_detail(db, user.id, classroom_id, transaction_id), status_code=422, error=message,
        )
    path = _transaction_path(classroom_id, transaction_id)
    return RedirectResponse(path + ("?result=replayed" if outcome.replayed else "?result=reversed"), status_code=303)
