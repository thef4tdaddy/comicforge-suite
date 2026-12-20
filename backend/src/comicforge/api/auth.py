"""Local administrator enrollment and cookie-authenticated API access."""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from comicforge.core.admin_auth import REMEMBER_SECONDS, AdminAuth, RateLimited

_COOKIE = "comicforge_session"
_ACTION_HEADER = "X-ComicForge-Request"


def _auth(request: Request) -> AdminAuth:
    return request.app.state.get_admin_auth()


def _browser_action(request: Request) -> None:
    # A cross-origin HTML form cannot set this header. Do not allow credentialed CORS.
    if request.headers.get(_ACTION_HEADER) != "1":
        raise HTTPException(403, "Missing same-origin action header")


def _session(request: Request) -> str:
    session_id = request.cookies.get(_COOKIE, "")
    if not _auth(request).session(session_id):
        raise HTTPException(401, "Sign in required")
    return session_id


def authorize_admin(request: Request) -> None:
    try:
        authorization = request.headers.get("authorization", "")
        if authorization.startswith("Bearer ") and _auth(request).bearer(authorization[7:]):
            return
        _session(request)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            _browser_action(request)
    except (OSError, ValueError, sqlite3.Error):
        raise HTTPException(503, "Administrator storage unavailable") from None


class _Login(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    username: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
    password: str = Field(min_length=1, max_length=128)
    remember: bool = False


class _Enroll(_Login):
    password: str = Field(min_length=12, max_length=128)
    bootstrap: str = Field(min_length=1, max_length=256)


class _PasswordChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=12, max_length=128)


class _Key(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    label: str = Field(min_length=1, max_length=80)


async def _input[T: BaseModel](request: Request, model: type[T]) -> T:
    _browser_action(request)
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > 8192:
            raise HTTPException(413, "Request too large")
    try:
        return model.model_validate_json(raw)
    except (ValidationError, ValueError):
        raise HTTPException(422, "Invalid account form") from None


def _response(data: dict) -> JSONResponse:
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


def _session_response(request: Request, session_id: str, remember: bool) -> JSONResponse:
    result = _response({"authenticated": True})
    result.set_cookie(
        _COOKIE,
        session_id,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="strict",
        max_age=REMEMBER_SECONDS if remember else None,
    )
    return result


def _caller_bucket(request: Request) -> str:
    host = request.client.host if request.client and request.client.host else "unknown"
    return f"ip:{host}"


async def _authenticate(action, *args, **kwargs):
    try:
        return await run_in_threadpool(lambda: action(*args, **kwargs))
    except RateLimited:
        raise HTTPException(429, "Too many attempts. Wait five minutes and retry.") from None
    except PermissionError:
        raise HTTPException(401, "Credentials not accepted") from None
    except FileExistsError:
        raise HTTPException(409, "Administrator already enrolled. Sign in instead.") from None
    except ValueError:
        raise HTTPException(422, "Choose a new password") from None


def admin_auth_router() -> APIRouter:
    router = APIRouter(prefix="/api/auth", tags=["auth"])

    @router.get("/session")
    def status(request: Request):
        auth = _auth(request)
        username = auth.account()
        signed_in = auth.session(request.cookies.get(_COOKIE, ""))
        return _response(
            {
                "enrolled": username is not None,
                "authenticated": signed_in,
                "username": username if signed_in else None,
            }
        )

    @router.post("/enroll")
    async def enroll(request: Request):
        body = await _input(request, _Enroll)
        auth = _auth(request)
        session_id = await _authenticate(
            auth.enroll,
            body.username,
            body.password,
            body.bootstrap,
            body.remember,
            bucket=_caller_bucket(request),
        )
        return _session_response(request, session_id, body.remember)

    @router.post("/login")
    async def login(request: Request):
        body = await _input(request, _Login)
        session_id = await _authenticate(
            _auth(request).login,
            body.username,
            body.password,
            body.remember,
            bucket=_caller_bucket(request),
        )
        return _session_response(request, session_id, body.remember)

    @router.post("/logout")
    def logout(request: Request):
        _browser_action(request)
        _auth(request).logout(request.cookies.get(_COOKIE, ""))
        response = _response({"authenticated": False})
        response.delete_cookie(
            _COOKIE, httponly=True, secure=request.url.scheme == "https", samesite="strict"
        )
        return response

    @router.post("/password")
    async def change_password(request: Request):
        body = await _input(request, _PasswordChange)
        current_session_id = _session(request)
        session_id, remembered = await _authenticate(
            _auth(request).change_password,
            current_session_id,
            body.current_password,
            body.new_password,
        )
        return _session_response(request, session_id, remembered)

    @router.get("/keys")
    def list_keys(request: Request):
        _session(request)
        return _response({"keys": _auth(request).keys()})

    @router.post("/keys")
    async def create_key(request: Request):
        body = await _input(request, _Key)
        session_id = _session(request)
        try:
            key = _auth(request).create_key(
                body.label.strip() or "Automation", session_id=session_id
            )
        except PermissionError:
            raise HTTPException(401, "Sign in required") from None
        except ValueError:
            raise HTTPException(409, "Revoke an existing API key first") from None
        return _response({"key": key})

    @router.delete("/keys/{key_id}")
    def revoke_key(key_id: str, request: Request):
        _browser_action(request)
        session_id = _session(request)
        try:
            _auth(request).revoke_key(key_id, session_id=session_id)
        except PermissionError:
            raise HTTPException(401, "Sign in required") from None
        return _response({"revoked": True})

    return router
