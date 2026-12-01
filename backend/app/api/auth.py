from __future__ import annotations

import secrets

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.security import (
    encrypt_token,
    hash_password,
    new_caldav_password,
    new_caldav_username,
)
from app.db.models import GoogleAccount, User
from app.db.session import get_db
from app.google.client import authorization_url, exchange_code, fetch_userinfo

router = APIRouter(tags=["auth"])


class GoogleAccountOut(BaseModel):
    id: int
    email: str


class MeResponse(BaseModel):
    email: str
    caldav_url: str
    caldav_username: str
    caldav_password: str | None = None
    connected: bool = True
    google_accounts: list[GoogleAccountOut] = []


async def _accounts_for(db: AsyncSession, user: User) -> list[GoogleAccountOut]:
    result = await db.execute(
        select(GoogleAccount).where(GoogleAccount.user_id == user.id).order_by(GoogleAccount.id)
    )
    return [GoogleAccountOut(id=a.id, email=a.email) for a in result.scalars()]


def _me_payload(
    user: User,
    accounts: list[GoogleAccountOut],
    *,
    password: str | None = None,
) -> MeResponse:
    settings = get_settings()
    return MeResponse(
        email=user.email,
        caldav_url=f"{settings.base_url.rstrip('/')}/caldav/{user.caldav_username}/",
        caldav_username=user.caldav_username,
        caldav_password=password,
        connected=True,
        google_accounts=accounts,
    )


@router.get("/auth/google")
async def google_start(request: Request) -> RedirectResponse:
    settings = get_settings()
    if not settings.google_client_id or not settings.google_client_secret:
        raise HTTPException(status_code=500, detail="Google OAuth is not configured")
    state = secrets.token_urlsafe(16)
    request.session["oauth_state"] = state
    # link=1 while logged in → attach another Google account to this CalDAV user
    request.session["oauth_link"] = request.query_params.get("link") == "1"
    return RedirectResponse(authorization_url(state))


@router.get("/auth/google/callback")
async def google_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    db: AsyncSession = Depends(get_db),
) -> RedirectResponse:
    if error:
        raise HTTPException(status_code=400, detail=error)
    if not code or state != request.session.get("oauth_state"):
        raise HTTPException(
            status_code=400,
            detail="Invalid OAuth state — start again from Connect Google Tasks",
        )

    try:
        tokens = await exchange_code(code)
    except Exception as exc:  # noqa: BLE001 — surface Google errors to the client
        raise HTTPException(
            status_code=400,
            detail=f"Google token exchange failed (code may be reused). Click Connect again. ({exc})",
        ) from exc

    access = tokens["access_token"]
    refresh = tokens.get("refresh_token")
    info = await fetch_userinfo(access)
    sub = info["sub"]
    email = info.get("email") or f"{sub}@users.noreply.google.com"
    linking = bool(request.session.pop("oauth_link", False))
    session_uid = request.session.get("user_id")

    existing_acct = (
        await db.execute(select(GoogleAccount).where(GoogleAccount.google_sub == sub))
    ).scalar_one_or_none()
    legacy_user = (
        await db.execute(select(User).where(User.google_sub == sub))
    ).scalar_one_or_none()

    plain_password: str | None = None

    if linking and session_uid:
        user = (
            await db.execute(select(User).where(User.id == session_uid))
        ).scalar_one_or_none()
        if not user:
            raise HTTPException(status_code=401, detail="Not connected")
        if existing_acct and existing_acct.user_id != user.id:
            raise HTTPException(
                status_code=400,
                detail=f"{email} is already linked to another TasksDAV user",
            )
        if existing_acct:
            existing_acct.email = email
            if refresh:
                existing_acct.refresh_token_enc = encrypt_token(refresh)
        else:
            if refresh:
                token_enc = encrypt_token(refresh)
            elif legacy_user and legacy_user.id == user.id:
                token_enc = legacy_user.refresh_token_enc
            else:
                raise HTTPException(
                    status_code=400,
                    detail="Google did not return a refresh token; revoke app access for this account and retry",
                )
            db.add(
                GoogleAccount(
                    user_id=user.id,
                    google_sub=sub,
                    email=email,
                    refresh_token_enc=token_enc,
                )
            )
        await db.commit()
        request.session["user_id"] = user.id
        return RedirectResponse("/")

    # Fresh connect / reconnect
    user = legacy_user
    if user is None and existing_acct is not None:
        user = (
            await db.execute(select(User).where(User.id == existing_acct.user_id))
        ).scalar_one_or_none()

    if user is None:
        if not refresh:
            raise HTTPException(
                status_code=400,
                detail="Google did not return a refresh token; revoke app access and retry",
            )
        plain_password = new_caldav_password()
        token_enc = encrypt_token(refresh)
        user = User(
            google_sub=sub,
            email=email,
            caldav_username=new_caldav_username(email),
            caldav_password_hash=hash_password(plain_password),
            refresh_token_enc=token_enc,
        )
        db.add(user)
        await db.flush()
        db.add(
            GoogleAccount(
                user_id=user.id,
                google_sub=sub,
                email=email,
                refresh_token_enc=token_enc,
            )
        )
    else:
        user.email = email
        user.google_sub = sub
        if refresh:
            user.refresh_token_enc = encrypt_token(refresh)
        if existing_acct is None:
            db.add(
                GoogleAccount(
                    user_id=user.id,
                    google_sub=sub,
                    email=email,
                    refresh_token_enc=user.refresh_token_enc,
                )
            )
        else:
            existing_acct.email = email
            if refresh:
                existing_acct.refresh_token_enc = encrypt_token(refresh)

    await db.commit()
    await db.refresh(user)

    request.session["user_id"] = user.id
    if plain_password:
        request.session["caldav_password_once"] = plain_password
    return RedirectResponse("/")


@router.get("/api/me", response_model=MeResponse)
async def me(request: Request, db: AsyncSession = Depends(get_db)) -> MeResponse:
    user_id = request.session.get("user_id")
    if not user_id:
        raise HTTPException(status_code=401, detail="Not connected")
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=401, detail="Not connected")

    once = request.session.pop("caldav_password_once", None)
    accounts = await _accounts_for(db, user)
    return _me_payload(user, accounts, password=once)


@router.post("/api/me/rotate-password", response_model=MeResponse)
async def rotate_password(request: Request, db: AsyncSession = Depends(get_db)) -> MeResponse:
    user_id = request.session.get("user_id")
    if not user_id:
        raise HTTPException(status_code=401, detail="Not connected")
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=401, detail="Not connected")

    plain = new_caldav_password()
    user.caldav_password_hash = hash_password(plain)
    await db.commit()
    accounts = await _accounts_for(db, user)
    return _me_payload(user, accounts, password=plain)


@router.post("/api/logout")
async def logout(request: Request) -> Response:
    request.session.clear()
    return Response(status_code=204)


def attach_session(app, secret_key: str) -> None:
    from starlette.middleware.sessions import SessionMiddleware

    settings = get_settings()
    app.add_middleware(
        SessionMiddleware,
        secret_key=secret_key,
        same_site="lax",
        https_only=settings.session_https_only,
    )
