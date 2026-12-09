import logging
import os

from fastapi.testclient import TestClient

from app.main import app

TOKEN = os.environ["API_ACCESS_TOKEN"]
client = TestClient(app)


def test_every_response_gets_a_request_id():
    response = client.get("/health")
    assert response.headers["X-Request-ID"]


def test_safe_supplied_request_id_is_echoed():
    response = client.get("/health", headers={"X-Request-ID": "trace-1234567890"})
    assert response.headers["X-Request-ID"] == "trace-1234567890"


def test_unsafe_supplied_request_id_is_replaced():
    for bad in ("short", "has space in it 123", "x" * 200, "evil\\nINFO fake line"):
        # (Literal CR/LF cannot be sent as an HTTP header; see the unit test below.)
        response = client.get("/health", headers={"X-Request-ID": bad})
        assert response.headers["X-Request-ID"] != bad
        assert len(response.headers["X-Request-ID"]) == 32


def test_request_id_validation_rejects_control_characters():
    from app.observability import resolve_request_id

    for bad in ("abcdefgh\n", "abcdefgh\r\nINFO forged", "abc\tdefgh12"):
        assert resolve_request_id(bad) != bad
    assert resolve_request_id("abcdefgh") == "abcdefgh"
    assert resolve_request_id(None) and resolve_request_id("")


def test_cors_allows_and_exposes_request_id():
    response = client.options(
        "/tasks",
        headers={
            "Origin": "http://localhost:8501",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "x-request-id",
        },
    )
    assert response.status_code == 200
    assert "x-request-id" in response.headers["access-control-allow-headers"].lower()
    simple = client.get("/health", headers={"Origin": "http://localhost:8501"})
    assert "x-request-id" in simple.headers["access-control-expose-headers"].lower()


def test_rejected_requests_are_also_tagged():
    response = client.get("/tasks")  # no bearer token
    assert response.status_code == 401
    assert response.headers["X-Request-ID"]


def test_access_log_has_request_id_and_omits_query_string(caplog):
    with caplog.at_level(logging.INFO, logger="app.access"):
        client.get(
            "/tasks?secret=hunter2",
            headers={"Authorization": f"Bearer {TOKEN}", "X-Request-ID": "trace-abcdef123456"},
        )
    lines = [r for r in caplog.records if r.name == "app.access"]
    assert lines, "expected an access-log line"
    assert "/tasks" in lines[0].getMessage()
    assert "hunter2" not in lines[0].getMessage()
    assert lines[0].request_id == "trace-abcdef123456"


def test_probe_paths_are_not_logged(caplog):
    with caplog.at_level(logging.INFO, logger="app.access"):
        client.get("/health")
        client.get("/ready")
    assert not [r for r in caplog.records if r.name == "app.access"]
