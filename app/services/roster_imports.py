"""Validated, all-or-nothing imports of new enrollments."""

from __future__ import annotations

import csv
import io
import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.student import Enrollment
from app.services.classrooms import ClassroomPermissionError, require_classroom_access
from app.services.students import (
    STUDENT_MANAGER_ROLES,
    StudentValidationError,
    create_student_enrollment,
    normalize_student_code,
)


MAX_CSV_BYTES = 64 * 1024
MAX_STUDENTS = 120
MAX_NAME_LENGTH = 120


@dataclass(frozen=True)
class StudentImportRow:
    line: int
    code: str
    name: str | None


def parse_student_csv(content: bytes) -> list[StudentImportRow]:
    if len(content) > MAX_CSV_BYTES:
        raise StudentValidationError("The CSV file must be no larger than 64 KB.")
    try:
        decoded = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise StudentValidationError("Save the CSV file as UTF-8 and try again.") from None
    if "\x00" in decoded:
        raise StudentValidationError("The CSV file contains an invalid character.")
    reader = csv.reader(io.StringIO(decoded, newline=""), strict=True)
    rows: list[StudentImportRow] = []
    seen: set[str] = set()
    try:
        header = next(reader, [])
        if header not in (["student_code"], ["student_code", "display_name"]):
            raise StudentValidationError("Use the header student_code or student_code,display_name.")
        while True:
            line = reader.line_num + 1
            values = next(reader, None)
            if values is None:
                break
            if not values or all(not value.strip() for value in values):
                continue
            if len(values) != len(header):
                raise StudentValidationError(f"Line {line}: expected {len(header)} columns.")
            if len(rows) == MAX_STUDENTS:
                raise StudentValidationError(f"Import at most {MAX_STUDENTS} students at a time.")
            try:
                code = normalize_student_code(values[0])
            except StudentValidationError as exc:
                raise StudentValidationError(f"Line {line}: {exc}.") from None
            if code in seen:
                raise StudentValidationError(f"Line {line}: duplicate student code in this file.")
            name = values[1].strip() if len(values) == 2 else ""
            if len(name) > MAX_NAME_LENGTH or any(ord(char) < 32 for char in name):
                raise StudentValidationError(f"Line {line}: use a single-line name up to {MAX_NAME_LENGTH} characters.")
            rows.append(StudentImportRow(line, code, name or None))
            seen.add(code)
    except csv.Error:
        raise StudentValidationError(f"Malformed CSV near line {reader.line_num}.") from None
    if not rows:
        raise StudentValidationError("Add at least one student row.")
    return rows


def import_student_roster(
    db: Session, *, user_id: uuid.UUID, classroom_id: uuid.UUID, content: bytes
) -> int:
    access = require_classroom_access(db, user_id=user_id, classroom_id=classroom_id)
    if access.membership.role not in STUDENT_MANAGER_ROLES:
        raise ClassroomPermissionError("owner or teacher permission is required")
    rows = parse_student_csv(content)
    existing = set(db.scalars(select(Enrollment.student_code).where(
        Enrollment.classroom_id == classroom_id,
        Enrollment.student_code.in_([row.code for row in rows]),
    )))
    for row in rows:
        if row.code in existing:
            raise StudentValidationError(f"Line {row.line}: that student code is already in use.")
    # Use one code order so overlapping imports do not acquire conflicting
    # unique-key locks in opposite orders. The route commits only after all rows.
    for row in sorted(rows, key=lambda row: row.code):
        create_student_enrollment(
            db, user_id=user_id, classroom_id=classroom_id,
            student_code=row.code, display_name=row.name, notes=None,
        )
    return len(rows)
