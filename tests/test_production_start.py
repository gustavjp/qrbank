from __future__ import annotations


import pytest

from deploy import start_production


@pytest.fixture()
def production(monkeypatch):
    values = {
        "QRBANK_ENVIRONMENT": "production",
        "QRBANK_DATABASE_URL": "postgresql+psycopg://qrbank:fake-secret@127.0.0.1:5432/test",
        "QRBANK_PUBLIC_BASE_URL": "https://bank.example.test",
        "QRBANK_EMAIL_DELIVERY_MODE": "smtp",
        "QRBANK_SMTP_HOST": "smtp.example.test",
        "QRBANK_SMTP_USERNAME": "qrbank",
        "QRBANK_SMTP_PASSWORD": "test-secret",
        "QRBANK_SMTP_FROM_ADDRESS": "no-reply@example.test",
        "QRBANK_SMTP_SECURITY": "starttls",
        "QRBANK_SMTP_PORT": "587",
        "QRBANK_SESSION_COOKIE_SECURE": "true",
        "QRBANK_AUTH_RATE_LIMIT_SECRET": "abcdefghijklmnopqrstuvwxyz0123456789",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    return values


@pytest.mark.parametrize("origin", [
    "https://user:private-secret@bank.example.test",
    "https://bank.example.test/path",
    "https://bank.example.test/",
    "https://bank.example.test:bad",
    "https://[::bad",
])
def test_preflight_accepts_only_usable_origins(production, origin):
    production["QRBANK_PUBLIC_BASE_URL"] = origin
    results = start_production.validate_environment(production)
    if origin == "https://bank.example.test/":
        assert results == []
    else:
        assert any("absolute http(s) origin" in result for result in results)
        assert "private-secret" not in str(results)


def test_bad_configuration_never_connects_or_listens(monkeypatch, production):
    monkeypatch.setenv("QRBANK_SESSION_COOKIE_SECURE", "typo")

    def unexpected(*args, **kwargs):
        pytest.fail("should not connect or listen with invalid settings")

    monkeypatch.setattr(start_production, "database_is_at_release_head", unexpected)
    monkeypatch.setattr(start_production.uvicorn, "run", unexpected)
    assert start_production.main([]) == 1


def test_check_only_does_not_launch_and_stale_schema_blocks(monkeypatch, production, engine):
    monkeypatch.setattr(start_production.uvicorn, "run", lambda *a, **k: pytest.fail("web server started"))
    assert start_production.database_is_at_release_head(engine.url.render_as_string(hide_password=False))
    monkeypatch.setattr(start_production, "database_is_at_release_head", lambda _: True)
    assert start_production.main(["--check-only"]) == 0
    monkeypatch.setattr(start_production, "database_is_at_release_head", lambda _: False)
    assert start_production.main([]) == 1


def test_production_web_settings_avoid_exposing_tokens(monkeypatch, production):
    seen = []

    def run(application, **kwargs):
        seen.append((application, kwargs))

    monkeypatch.setattr(start_production.uvicorn, "run", run)
    monkeypatch.setattr(start_production, "database_is_at_release_head", lambda _: True)
    assert start_production.main([]) == 1
    assert seen == [("app.main:app", {
        "host": "127.0.0.1", "port": 8001, "proxy_headers": True,
        "forwarded_allow_ips": "127.0.0.1", "access_log": False,
    })]
