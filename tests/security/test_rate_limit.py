from http import HTTPStatus

from fastapi.testclient import TestClient

from src.api.app import create_app


def test_rate_limit_per_ip_triggers(monkeypatch, tmp_path):
    """Rate limiter middleware is active and deterministically returns 429 when exceeded."""
    per_ip_limit = 5
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'ratelimit.db'}")
    monkeypatch.setenv("RATE_LIMIT_PER_IP_PER_MINUTE", str(per_ip_limit))
    monkeypatch.setenv("RATE_LIMIT_GLOBAL_PER_MINUTE", "100")

    isolated_client = TestClient(create_app())
    statuses = [isolated_client.get("/healthz").status_code for _ in range(per_ip_limit + 5)]
    assert HTTPStatus.OK in statuses
    assert HTTPStatus.TOO_MANY_REQUESTS in statuses

    limited_resp = isolated_client.get("/healthz")
    assert limited_resp.status_code == HTTPStatus.TOO_MANY_REQUESTS
    assert limited_resp.json() == {"detail": "rate_limited", "scope": "per_ip"}
