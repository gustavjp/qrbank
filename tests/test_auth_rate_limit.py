from __future__ import annotations

import hashlib
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from app import auth_rate_limit
from app.config import settings
from app.main import app
from app.services.auth import InvalidCredentialsError


SECRET = "abcdefghijklmnopqrstuvwxyz0123456789"


def test_client_keys_ignore_ipv6_address_rotation_and_do_not_include_accounts():
    key = auth_rate_limit.bucket_key
    q = auth_rate_limit.ACCOUNT_EMAIL
    assert key(SECRET, "2001:db8:3:10::1", q) == key(SECRET, "2001:db8:3:10::99", q)
    assert key(SECRET, "2001:db8:3:10::1", q) != key(SECRET, "2001:db8:3:11::1", q)
    assert key(SECRET, "::ffff:192.0.2.3", q) == key(SECRET, "192.0.2.3", q)
    assert key(SECRET, "192.0.2.3", q) != key(SECRET, "192.0.2.3", auth_rate_limit.CREDENTIALS)


def test_postgresql_quota_is_atomic_across_sessions_and_resets_at_next_window(engine):
    quota = auth_rate_limit.RequestQuota("test", 4, 60)
    key = hashlib.sha256(uuid.uuid4().bytes).digest()
    now = int(time.time()) // 60 * 60

    def call(offset):
        with Session(engine) as db, db.begin():
            return auth_rate_limit.reserve(db, key=key, quota=quota, now=now + offset)

    with ThreadPoolExecutor(max_workers=8) as workers:
        results = list(workers.map(call, [1] * 12))
    assert results.count(0) == 4
    assert results.count(59) == 8
    assert call(60) == 0
    assert call(1) == 59
    with Session(engine) as db:
        assert db.execute(text("SELECT attempts FROM auth_request_buckets WHERE bucket_key=:key"),
                          {"key": key}).scalar_one() == 1


def test_production_routes_share_email_budget_and_do_not_trust_raw_forwarded_headers(engine, monkeypatch):
    monkeypatch.setattr(
        auth_rate_limit, "settings",
        replace(settings, environment="production", auth_rate_limit_secret=uuid.uuid4().hex),
    )
    monkeypatch.setattr(auth_rate_limit, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(auth_rate_limit, "ACCOUNT_EMAIL", auth_rate_limit.RequestQuota("email", 2))
    monkeypatch.setattr(auth_rate_limit, "CREDENTIALS", auth_rate_limit.RequestQuota("login", 1))
    now = int(time.time()) // 300 * 300 + 30
    monkeypatch.setattr(auth_rate_limit, "time", lambda: now)
    calls: list[str] = []

    def fake_auth(*args, **kwargs):
        calls.append(kwargs["email"])
        raise InvalidCredentialsError

    monkeypatch.setattr("app.routes.auth.authenticate_user", fake_auth)
    client = TestClient(app, follow_redirects=False, client=("192.0.2.123", 12345))
    client.get("/auth/login")
    csrf = client.cookies[settings.csrf_cookie_name]

    payload = {"email": "nobody@example.test", "csrf_token": csrf}
    assert client.post("/auth/forgot-password", data=payload).status_code == 303
    assert client.post("/auth/resend-verification", data=payload).status_code == 303
    response = client.post("/auth/forgot-password", data=payload, headers={"X-Forwarded-For": "203.0.113.8"})
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "270"
    assert response.headers["Cache-Control"] == "no-store"

    assert client.post("/auth/login", data={**payload, "password": "bad"}).status_code == 401
    assert client.post("/auth/login", data={**payload, "password": "bad"}).status_code == 429
    assert calls == [payload["email"]]

    other = TestClient(app, follow_redirects=False, client=("192.0.2.124", 12345))
    other.get("/auth/login")
    response = other.post("/auth/login", data={
        **payload, "password": "bad", "csrf_token": other.cookies[settings.csrf_cookie_name],
    })
    assert response.status_code == 401


def test_production_without_rate_limit_secret_stops_signin_before_authentication(monkeypatch):
    monkeypatch.setattr(
        auth_rate_limit, "settings",
        replace(settings, environment="production", auth_rate_limit_secret=""),
    )
    with TestClient(app, follow_redirects=False) as client:
        response = client.post(
            "/auth/login", data={"email": "test@example.test", "password": "bad", "csrf_token": "bad"},
        )
    assert response.status_code == 503


def test_verification_form_does_not_cache_or_leak_token_to_referrers():
    with TestClient(app) as client:
        response = client.get("/auth/verify-email", params={"token": "synthetic"})
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Referrer-Policy"] == "no-referrer"
