"""Range selection and chart geometry for a classroom-scoped student."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from math import ceil
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.behavior import BehaviorEvent
from app.models.classroom import ClassroomSettings
from app.services.students import EnrollmentRecord


MAX_RANGE_DAYS = 366
DAILY_MAX_DAYS = 31


class TrendRangeError(ValueError):
    pass


@dataclass(frozen=True)
class TrendPoint:
    starts_on: date
    ends_on: date
    positive: int
    negative: int
    x: int
    y_positive: float
    y_negative: float
    positive_url: str
    negative_url: str
    show_label: bool

    @property
    def label(self) -> str:
        if self.starts_on == self.ends_on:
            return self.starts_on.strftime("%b %d")
        return f"{self.starts_on:%b %d} to {self.ends_on:%b %d}"


@dataclass(frozen=True)
class StudentBehaviorTrend:
    points: tuple[TrendPoint, ...]
    starts_on: date
    ends_on: date
    weekly: bool
    timezone_name: str
    peak: int
    width: int

    @property
    def positive_line(self) -> str:
        return " ".join(f"{p.x - 6},{p.y_positive:g}" for p in self.points)

    @property
    def negative_line(self) -> str:
        return " ".join(f"{p.x + 6},{p.y_negative:g}" for p in self.points)


def behavior_range(period: str, start_raw: str, end_raw: str, today: date) -> tuple[date, date]:
    if period == "week":
        return today - timedelta(days=today.weekday()), today
    if period == "month":
        return today - timedelta(days=29), today
    if period != "custom":
        raise TrendRangeError("Choose This week, Last 30 days, or Custom dates.")
    if not all(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", v) for v in (start_raw, end_raw)):
        raise TrendRangeError("Choose both a start date and an end date.")
    try:
        start, end = date.fromisoformat(start_raw), date.fromisoformat(end_raw)
        if start.year < 2 or end.year > 9998:
            raise ValueError
    except ValueError as exc:
        raise TrendRangeError("Choose valid dates within the supported range.") from exc
    if start > end:
        raise TrendRangeError("The start date must be on or before the end date.")
    if (end - start).days >= MAX_RANGE_DAYS:
        raise TrendRangeError("Choose a date range of 366 days or fewer.")
    return start, end


def bucket_dates(start: date, end: date, *, weekly: bool) -> list[tuple[date, date]]:
    dates = []
    day = start
    while day <= end:
        last = min(end, day + timedelta(days=(6 - day.weekday() if weekly else 0)))
        dates.append((day, last))
        day = last + timedelta(days=1)
    return dates


def student_behavior_trend(
    db: Session, *, record: EnrollmentRecord, period: str = "week",
    start_raw: str = "", end_raw: str = "", today: date | None = None,
) -> StudentBehaviorTrend:
    # The caller obtains this record with get_enrollment, which verifies active
    # classroom membership and the student's enrollment within that classroom.
    classroom_id = record.access.classroom.id
    settings = db.get(ClassroomSettings, classroom_id)
    zone = ZoneInfo(settings.timezone if settings else "UTC")
    start, end = behavior_range(period, start_raw, end_raw, today or datetime.now(zone).date())
    weekly = (end - start).days >= DAILY_MAX_DAYS
    unit = "week" if weekly else "day"
    sql_bucket = func.date_trunc(unit, func.timezone(zone.key, BehaviorEvent.occurred_at)).label("bucket")
    lower = datetime.combine(start, time.min, tzinfo=zone).astimezone(timezone.utc)
    upper = datetime.combine(end + timedelta(days=1), time.min, tzinfo=zone).astimezone(timezone.utc)
    stmt = select(sql_bucket, BehaviorEvent.behavior_type, func.count()).where(
        BehaviorEvent.classroom_id == classroom_id,
        BehaviorEvent.enrollment_id == record.enrollment.id,
        BehaviorEvent.occurred_at >= lower, BehaviorEvent.occurred_at < upper,
    ).group_by(sql_bucket, BehaviorEvent.behavior_type)
    counts = {(day.date(), kind): count for day, kind, count in db.execute(stmt)}
    peak = max((1, *counts.values()))
    dates = bucket_dates(start, end, weekly=weekly)
    spacing = 58 if len(dates) <= 8 else 40
    width = max(220, 104 + spacing * (len(dates) - 1))
    label_step = max(1, ceil(len(dates) / 8))
    root = f"/classrooms/{classroom_id}/behavior?"
    points = []
    for i, (first, last) in enumerate(dates):
        key = first - timedelta(days=first.weekday()) if weekly else first
        positive, negative = (counts.get((key, kind), 0) for kind in ("positive", "negative"))

        def link(kind: str) -> str:
            return root + urlencode({
                "enrollment_id": record.enrollment.id, "behavior_type": kind,
                "date_from": first.isoformat(), "date_to": last.isoformat(),
            }) + "#behavior-entries"

        x = width // 2 if len(dates) == 1 else 52 + spacing * i
        points.append(TrendPoint(
            first, last, positive, negative, x,
            round(154 - 126 * positive / peak, 2), round(154 - 126 * negative / peak, 2),
            link("positive"), link("negative"), i % label_step == 0,
        ))
    return StudentBehaviorTrend(tuple(points), start, end, weekly, zone.key, peak, width)
