"""Optional access token for the local API.

The API has no login of its own and is meant for localhost. Before it is reachable from anywhere
else (a Cloudflare Tunnel with Access in front, for example) set `CLIPPING_AI_API_TOKEN` to a
long random secret (at least 24 characters). Every `/api/*` request then needs the token, either
as `Authorization: Bearer <token>` or as the HttpOnly cookie that `POST /api/auth/login` sets.
Without the variable nothing changes. The token is never logged or returned.

Exempt: `/health`, the static UI files (they hold no data) and the Google/Facebook redirect
callbacks, which only save a token when their one-time `state` matches.
"""

from __future__ import annotations

import hmac
import os
from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

ENV_NAME = "CLIPPING_AI_API_TOKEN"
COOKIE = "clipping_api_token"
MIN_LENGTH = 24
_EXEMPT = {"/api/auth/login", "/api/auth/status", "/api/google/callback", "/api/facebook/callback"}


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=1, max_length=500)


def configured_token() -> str | None:
    value = os.environ.get(ENV_NAME, "").strip()
    if not value:
        return None
    if len(value) < MIN_LENGTH:
        raise ValueError(f"{ENV_NAME} must be at least {MIN_LENGTH} characters.")
    return value


def _matches(candidate: str | None, token: str) -> bool:
    return bool(candidate) and hmac.compare_digest(candidate.encode(), token.encode())


def _bearer(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    return header[7:].strip() if header.lower().startswith("bearer ") else None


def _denied() -> JSONResponse:
    return JSONResponse(
        status_code=401,
        content={
            "error": {
                "category": "authentication_failed",
                "code": "api_token_required",
                "message": "This API needs its access token. Sign in with the token.",
                "retryable": False,
            }
        },
    )


def install_token_auth(app: FastAPI, token: str | None = None) -> bool:
    """Enable the token check when a token is configured. Returns True when it is on."""
    secret = token if token is not None else configured_token()
    if not secret:
        return False

    @app.middleware("http")
    async def require_token(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        path = request.url.path
        if (
            not path.startswith("/api/")
            or path in _EXEMPT
            or request.method == "OPTIONS"
            or _matches(_bearer(request), secret)
            or _matches(request.cookies.get(COOKIE), secret)
        ):
            return await call_next(request)
        return _denied()

    @app.post("/api/auth/login")
    def login(body: LoginBody, response: Response) -> dict[str, bool]:
        if not _matches(body.token, secret):
            raise_denied()
        response.set_cookie(
            COOKIE,
            secret,
            httponly=True,
            samesite="lax",
            secure=False,  # localhost is plain http; the tunnel adds https in front
            max_age=60 * 60 * 24 * 30,
        )
        return {"ok": True}

    @app.get("/api/auth/status")
    def status(request: Request) -> dict[str, bool]:
        ok = _matches(_bearer(request), secret) or _matches(request.cookies.get(COOKIE), secret)
        return {"required": True, "authenticated": ok}

    return True


def raise_denied() -> None:
    from fastapi import HTTPException

    raise HTTPException(status_code=401, detail="Wrong token.")
