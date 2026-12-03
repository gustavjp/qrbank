from app.config import load_settings


def test_production_defaults_to_secure_session_cookie(monkeypatch) -> None:
    monkeypatch.setenv("QRBANK_ENVIRONMENT", "production")
    monkeypatch.delenv("QRBANK_SESSION_COOKIE_SECURE", raising=False)

    production = load_settings()

    assert production.session_cookie_secure is True


def test_development_defaults_to_nonsecure_cookie_for_local_http(monkeypatch) -> None:
    monkeypatch.setenv("QRBANK_ENVIRONMENT", "development")
    monkeypatch.delenv("QRBANK_SESSION_COOKIE_SECURE", raising=False)

    development = load_settings()

    assert development.session_cookie_secure is False


def test_password_reset_link_default_expiration(monkeypatch) -> None:
    monkeypatch.delenv("QRBANK_PASSWORD_RESET_TOKEN_TTL_SECONDS", raising=False)

    assert load_settings().password_reset_token_ttl_seconds == 30 * 60


def test_registration_defaults_closed_in_production_but_can_be_explicitly_enabled(monkeypatch):
    monkeypatch.delenv("QRBANK_REGISTRATION_ENABLED", raising=False)
    monkeypatch.setenv("QRBANK_ENVIRONMENT", "production")
    assert load_settings().registration_enabled is False
    monkeypatch.setenv("QRBANK_REGISTRATION_ENABLED", "true")
    assert load_settings().registration_enabled is True


def test_registration_defaults_open_only_in_development(monkeypatch):
    monkeypatch.delenv("QRBANK_REGISTRATION_ENABLED", raising=False)
    monkeypatch.setenv("QRBANK_ENVIRONMENT", "development")
    assert load_settings().registration_enabled is True
    monkeypatch.setenv("QRBANK_REGISTRATION_ENABLED", "false")
    assert load_settings().registration_enabled is False
