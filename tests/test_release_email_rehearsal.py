"""Connect the real teacher forms, tokens, and mail composer in an offline rehearsal."""
from __future__ import annotations

import re
import smtplib
import ssl
import uuid
from dataclasses import replace
from email import policy
from email.parser import BytesParser
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app


ORIGIN = "https://bank.example.test"
SENDER = "notifications@example.test"
SMTP_NAME = "smtp-bank-test"
SMTP_PASSWORD = "offline-only-smtp-password"


@pytest.mark.parametrize("transport, port", [("starttls", 587), ("ssl", 465)])
def test_teacher_email_links_work_through_production_mailer(engine, monkeypatch, caplog, transport, port):
    recipient = f"release-email-{uuid.uuid4()}@example.test"
    cfg = replace(
        settings, environment="production", public_base_url=ORIGIN, registration_enabled=True,
        session_cookie_secure=True, email_delivery_mode="smtp", smtp_host="smtp.example.test",
        smtp_port=port, smtp_security=transport, smtp_username=SMTP_NAME,
        smtp_password=SMTP_PASSWORD, smtp_from_address=SENDER,
    )
    for module in ("app.routes.auth", "app.csrf", "app.email_delivery"):
        monkeypatch.setattr(f"{module}.settings", cfg)
    accepted = []
    rejected = []

    class CaptureSMTP:
        """Replace only the network connection. All messages use the production mailer."""
        def __init__(self, host, actual_port, *, timeout, context=None):
            assert (host, actual_port, timeout) == (cfg.smtp_host, port, 10)
            self.events = []
            if transport == "ssl":
                assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
                self.events.append("tls")
            else:
                assert context is None

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def ehlo(self):
            self.events.append("ehlo")

        def starttls(self, *, context):
            assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
            self.events.append("tls")

        def login(self, username, password):
            assert self.events == (["tls"] if transport == "ssl" else ["ehlo", "tls", "ehlo"])
            assert (username, password) == (SMTP_NAME, SMTP_PASSWORD)
            self.events.append("auth")

        def send_message(self, message):
            assert self.events[-1:] == ["auth"]
            raw = message.as_bytes(policy=policy.SMTP)
            if not rejected:
                rejected.append(raw)
                raise smtplib.SMTPDataError(451, b"dummy temporary rejection")
            accepted.append(raw)

    def no_network(*_args, **_kwargs):
        pytest.fail("unexpected SMTP transport")

    monkeypatch.setattr("app.email_delivery.smtplib.SMTP", CaptureSMTP if transport == "starttls" else no_network)
    monkeypatch.setattr("app.email_delivery.smtplib.SMTP_SSL", CaptureSMTP if transport == "ssl" else no_network)

    with TestClient(app, base_url=ORIGIN, follow_redirects=False) as client:
        def post(path, **data):
            csrf = client.cookies.get(cfg.csrf_cookie_name)
            assert csrf
            return client.post(path, data={"csrf_token": csrf, **data})

        def message_token(raw, expected_path, expected_subject):
            email = BytesParser(policy=policy.default).parsebytes(raw)
            assert str(email["From"]) == SENDER and str(email["To"]) == recipient
            assert str(email["Subject"]) == expected_subject
            assert email.get_content_type() == "text/plain"
            urls = re.findall(r"https://[^\s]+", email.get_content())
            assert len(urls) == 1
            url = urlsplit(urls[0])
            assert (url.scheme, url.netloc, url.path) == ("https", "bank.example.test", expected_path)
            query = parse_qs(url.query)
            assert set(query) == {"token"} and len(query["token"]) == 1
            return query["token"][0]

        def open_link(path, token):
            page = client.get(path, params={"token": token})
            assert page.status_code == 200
            assert page.headers["cache-control"] == "no-store"
            assert page.headers["referrer-policy"] == "no-referrer"

        original = "original-dummy-release-password"
        new_password = "replacement-dummy-release-password"
        verify_path = "/auth/verify-email"
        reset_path = "/auth/reset-password"
        verify_subject = "Verify your QRBank email address"
        assert client.get("/auth/register").status_code == 200
        failed = post("/auth/register", email=recipient, password=original, password_confirm=original)
        assert failed.status_code == 503 and len(rejected) == 1 and not accepted
        old_token = message_token(rejected[0], verify_path, verify_subject)
        assert old_token not in failed.text and SMTP_PASSWORD not in failed.text
        assert post("/auth/login", email=recipient, password=original).status_code == 403

        monkeypatch.setattr("app.routes.auth.settings", replace(cfg, registration_enabled=False))
        assert client.get("/auth/register").status_code == 403
        assert post("/auth/resend-verification", email=recipient).headers["location"] == "/auth/check-email"
        assert len(accepted) == 1
        token = message_token(accepted[0], verify_path, verify_subject)
        assert token != old_token
        assert post(verify_path, token=old_token).status_code == 400
        open_link(verify_path, token)
        assert post(verify_path, token=token).headers["location"] == "/auth/login?verified=1"
        assert post(verify_path, token=token).status_code == 400

        unknown = post("/auth/forgot-password", email=f"unknown-{uuid.uuid4()}@example.test")
        assert len(accepted) == 1
        known = post("/auth/forgot-password", email=recipient)
        assert known.status_code == unknown.status_code == 303
        assert known.headers["location"] == unknown.headers["location"] == "/auth/reset-requested"
        assert len(accepted) == 2 and len(rejected) == 1

        reset_token = message_token(accepted[1], reset_path, "Reset your QRBank password")
        open_link(reset_path, reset_token)
        reset_form = {"token": reset_token, "password": new_password, "password_confirm": new_password}
        assert post(reset_path, **reset_form).headers["location"] == "/auth/login?reset=1"
        assert post(reset_path, **reset_form).status_code == 400
        assert post("/auth/login", email=recipient, password=original).status_code == 401
        assert post("/auth/login", email=recipient, password=new_password).headers["location"] == "/dashboard"
        assert client.get("/dashboard").status_code == 200
        for secret in (old_token, token, reset_token, SMTP_PASSWORD):
            assert secret not in caplog.text
