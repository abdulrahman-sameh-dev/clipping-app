"""API access token: off by default, required for /api/* when configured."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from clipping_ai.api.token_auth import COOKIE, install_token_auth

TOKEN = "x" * 30


def make(token: str | None) -> TestClient:
    app = FastAPI()

    @app.get("/api/data")
    def data() -> dict[str, int]:
        return {"n": 1}

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    install_token_auth(app, token)
    return TestClient(app)


def test_off_without_token():
    assert make(None).get("/api/data").status_code == 200


def test_requires_token_but_not_for_health():
    client = make(TOKEN)
    assert client.get("/health").status_code == 200
    denied = client.get("/api/data")
    assert denied.status_code == 401 and denied.json()["error"]["code"] == "api_token_required"
    assert client.get("/api/data", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/api/data", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200


def test_login_sets_httponly_cookie_and_wrong_token_is_refused():
    client = make(TOKEN)
    assert client.post("/api/auth/login", json={"token": "nope"}).status_code == 401
    ok = client.post("/api/auth/login", json={"token": TOKEN})
    assert ok.status_code == 200
    assert "httponly" in ok.headers["set-cookie"].lower()
    assert client.cookies.get(COOKIE) == TOKEN
    assert client.get("/api/data").status_code == 200
    assert client.get("/api/auth/status").json() == {"required": True, "authenticated": True}
