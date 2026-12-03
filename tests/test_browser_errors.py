from uuid import uuid4

import pytest
from fastapi import FastAPI, Form, HTTPException
from fastapi.testclient import TestClient

from app.database import get_db
from app.main import app


HTML = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}


def test_browser_errors_preserve_status_headers_and_escape_details():
    test_app = FastAPI(exception_handlers=app.exception_handlers)

    @test_app.post("/limit")
    def limited():
        raise HTTPException(429, "<strong>Try again later.</strong>", headers={"Retry-After": "60"})

    with TestClient(test_app) as client:
        html = client.post("/limit", headers=HTML)
        assert html.status_code == 429
        assert html.headers["retry-after"] == "60"
        assert html.headers["cache-control"] == "no-store"
        assert "Accept" in html.headers["vary"]
        assert "&lt;strong&gt;" in html.text and "<strong>Try again" not in html.text
        machine = client.post("/limit", headers={"Accept": "application/json, text/html;q=0.5"})
        assert machine.status_code == 429
        assert machine.json() == {"detail": "<strong>Try again later.</strong>"}


@pytest.mark.parametrize("path", [
    "job-assignments/new", "job-assignments/00000000-0000-4000-8000-000000000000/end",
    "jobs/new", "rewards/new", "actions/new", "actions/quick/new", "settings",
    "students/new", "students/import", "behavior/reasons/new", "scan/confirm",
    "rewards/00000000-0000-4000-8000-000000000000/purchase",
])
def test_browser_mutation_missing_required_fields_renders_html(path, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: None)
    classroom = uuid4()
    with TestClient(app) as client:
        response = client.post(f"/classrooms/{classroom}/{path}", headers={
            **HTML, "Referer": "https://unrelated.example/path",
        })
        assert response.status_code == 422
        assert response.headers["content-type"].startswith("text/html")
        assert "Some required information is missing or invalid" in response.text
        assert f'href="/classrooms/{classroom}/' in response.text
        assert "unrelated.example" not in response.text


def test_http_errors_and_validation_never_echo_submitted_sensitive_data():
    test_app = FastAPI(exception_handlers=app.exception_handlers)

    @test_app.post("/demo")
    def invalid(password: int = Form(...)):
        return password

    @test_app.post("/failed")
    def failed():
        raise RuntimeError("sensitive configuration")

    with TestClient(test_app, raise_server_exceptions=False) as client:
        invalid_response = client.post("/demo", data={"password": "a-private-value"}, headers=HTML)
        assert invalid_response.status_code == 422
        assert "a-private-value" not in invalid_response.text
        failed_response = client.post("/failed", headers=HTML)
        assert failed_response.status_code == 500
        assert "Check whether your change was saved" in failed_response.text
        assert "sensitive configuration" not in failed_response.text


def test_read_only_system_endpoint_still_uses_its_json_contract():
    import app.main as main

    with pytest.MonkeyPatch.context() as mp, TestClient(app) as client:
        mp.setattr(main, "database_is_ready", lambda: False)
        response = client.get("/ready", headers=HTML)
        assert response.status_code == 503
        assert response.json() == {"detail": "database unavailable"}
