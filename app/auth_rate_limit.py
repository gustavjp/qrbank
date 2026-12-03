"""Shared production authentication quotas; no raw IP addresses or emails are stored."""

from __future__ import annotations

import hmac
import ipaddress
import secrets
from dataclasses import dataclass
from time import time

from fastapi import HTTPException, Request
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal


@dataclass(frozen=True)
class RequestQuota:
    name: str
    max_attempts: int
    window_seconds: int = 300


CREDENTIALS = RequestQuota("credentials", 20)
ACCOUNT_EMAIL = RequestQuota("account_email", 8)

_RESERVE = text("""
    INSERT INTO auth_request_buckets (bucket_key, window_start, attempts)
    VALUES (:key, :window_start, 1)
    ON CONFLICT (bucket_key) DO UPDATE
    SET window_start = EXCLUDED.window_start,
        attempts = CASE WHEN auth_request_buckets.window_start < EXCLUDED.window_start
                        THEN 1 ELSE auth_request_buckets.attempts + 1 END
    WHERE auth_request_buckets.window_start < EXCLUDED.window_start
       OR (auth_request_buckets.window_start = EXCLUDED.window_start
           AND auth_request_buckets.attempts < :limit)
    RETURNING attempts
""")

_PRUNE = text("""
    DELETE FROM auth_request_buckets WHERE bucket_key IN (
        SELECT bucket_key FROM auth_request_buckets WHERE window_start < :before
        ORDER BY window_start LIMIT 256 FOR UPDATE SKIP LOCKED
    )
""")


def bucket_key(secret: str, host: str, quota: RequestQuota) -> bytes:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        client = "unknown"
    else:
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        client = (
            str(ipaddress.ip_network((address, 64), strict=False))
            if address.version == 6 else str(address)
        )
    return hmac.digest(secret.encode(), f"{quota.name}:{client}".encode(), "sha256")


def reserve(db: Session, *, key: bytes, quota: RequestQuota, now: int) -> int:
    """Return zero if allowed; otherwise return retry seconds."""
    start = now - now % quota.window_seconds
    row = db.execute(_RESERVE, {
        "key": key, "window_start": start, "limit": quota.max_attempts,
    }).scalar_one_or_none()
    return 0 if row is not None else start + quota.window_seconds - now


def _guard(request: Request, quota: RequestQuota) -> None:
    if settings.environment.strip().lower() != "production":
        return
    secret = settings.auth_rate_limit_secret
    if len(secret) < 32:
        raise HTTPException(status_code=503, detail="Account services are temporarily unavailable.")
    # Uvicorn sets request.client from the connection or a configured trusted proxy.
    # Do not read Forwarded or X-Forwarded-For here.
    host = request.client.host if request.client else ""
    key = bucket_key(secret, host, quota)
    now = int(time())
    try:
        # This commits separately: a rejected password or invalid form must still count.
        with SessionLocal() as db, db.begin():
            if secrets.randbelow(64) == 0:
                db.execute(_PRUNE, {"before": now - 3600})
            wait = reserve(db, key=key, quota=quota, now=now)
    except SQLAlchemyError:
        raise HTTPException(
            status_code=503, detail="Account services are temporarily unavailable."
        ) from None
    if wait:
        raise HTTPException(
            status_code=429, detail="Too many requests. Please try again shortly.",
            headers={"Retry-After": str(wait), "Cache-Control": "no-store"},
        )


def limit_credentials(request: Request) -> None:
    _guard(request, CREDENTIALS)


def limit_account_email(request: Request) -> None:
    _guard(request, ACCOUNT_EMAIL)
