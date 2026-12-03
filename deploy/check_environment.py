"""Fail-closed configuration checks for a QRBank deployment preview.

This script makes no network or database connections and never prints credentials.
Run from the repository root: python deploy/check_environment.py
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from urllib.parse import urlsplit


DEMO_DATABASE_URL = "postgresql+psycopg://qrbank:qrbank@localhost:5432/qrbank"


def validate_environment(env: Mapping[str, str]) -> list[str]:
    problems: list[str] = []

    database_url = env.get("QRBANK_DATABASE_URL", "").strip()
    if not database_url:
        problems.append("Set QRBANK_DATABASE_URL explicitly; the application has a demo default.")
    elif database_url == DEMO_DATABASE_URL:
        problems.append("Replace the documented demo database credentials before running.")
    else:
        try:
            parsed = urlsplit(database_url)
            if (
                parsed.scheme != "postgresql+psycopg"
                or not parsed.hostname
                or not parsed.path.strip("/")
                or not parsed.username
                or not parsed.password
            ):
                problems.append("QRBANK_DATABASE_URL must be a PostgreSQL psycopg URL with a database, user, and password.")
        except ValueError:
            problems.append("QRBANK_DATABASE_URL is not a valid URL; check encoding of special characters.")

    environment = env.get("QRBANK_ENVIRONMENT", "").strip()
    if environment not in {"development", "production"}:
        problems.append("Set QRBANK_ENVIRONMENT explicitly to development or production.")

    base_url = env.get("QRBANK_PUBLIC_BASE_URL", "").strip()
    if not base_url:
        problems.append("Set QRBANK_PUBLIC_BASE_URL explicitly.")
    else:
        try:
            parsed_base = urlsplit(base_url)
            valid_origin = (
                parsed_base.scheme in {"http", "https"}
                and bool(parsed_base.hostname)
                and parsed_base.port != 0
                and parsed_base.path in {"", "/"}
                and parsed_base.username is None
                and parsed_base.password is None
                and not any(character.isspace() for character in base_url)
                and not any(marker in base_url for marker in ("?", "#", "\\"))
            )
        except ValueError:
            valid_origin = False
        if not valid_origin:
            problems.append("QRBANK_PUBLIC_BASE_URL must be an absolute http(s) origin, with no path or credentials.")
        elif environment == "production" and parsed_base.scheme != "https":
            problems.append("Production requires an HTTPS QRBANK_PUBLIC_BASE_URL.")

    email_mode = env.get("QRBANK_EMAIL_DELIVERY_MODE", "console").strip().lower()
    if environment == "production":
        if len(env.get("QRBANK_AUTH_RATE_LIMIT_SECRET", "").strip()) < 32:
            problems.append("Set a private QRBANK_AUTH_RATE_LIMIT_SECRET of at least 32 characters.")
        cookie_setting = env.get("QRBANK_SESSION_COOKIE_SECURE", "").strip().lower()
        if "QRBANK_SESSION_COOKIE_SECURE" in env and cookie_setting not in {"1", "true", "yes", "on"}:
            problems.append("Production session cookies cannot be marked insecure.")
    if email_mode not in {"console", "smtp"}:
        problems.append("QRBANK_EMAIL_DELIVERY_MODE must be console or smtp.")
    elif environment == "production" and email_mode != "smtp":
        problems.append("Production requires a configured SMTP provider; console delivery is development-only.")

    if email_mode == "smtp":
        for variable in (
            "QRBANK_SMTP_HOST",
            "QRBANK_SMTP_USERNAME",
            "QRBANK_SMTP_PASSWORD",
            "QRBANK_SMTP_FROM_ADDRESS",
        ):
            if not env.get(variable, "").strip():
                problems.append(f"Set {variable} for SMTP delivery.")
        security = env.get("QRBANK_SMTP_SECURITY", "starttls").strip().lower()
        if security not in {"starttls", "ssl"}:
            problems.append("QRBANK_SMTP_SECURITY must be starttls or ssl; unencrypted SMTP is not supported.")
        port = env.get("QRBANK_SMTP_PORT", "465" if security == "ssl" else "587")
        if not port.isdigit() or not 1 <= int(port) <= 65535:
            problems.append("QRBANK_SMTP_PORT must be a valid TCP port number.")

    return problems


def main() -> int:
    problems = validate_environment(os.environ)
    if problems:
        print("QRBank preflight: NOT READY")
        for issue in problems:
            print(f"- {issue}")
        return 1

    print("QRBank preflight: configuration checks passed.")
    print("This does not verify database connectivity, SMTP deliverability, or HTTPS setup.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
