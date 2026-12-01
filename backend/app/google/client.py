from __future__ import annotations

import time
from typing import Any

import httpx

from app.core.config import get_settings

GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO = "https://www.googleapis.com/oauth2/v3/userinfo"
TASKS_BASE = "https://tasks.googleapis.com/tasks/v1"
SCOPE = "https://www.googleapis.com/auth/tasks openid email profile"

# Reuse one client — opening a new TLS session per CalDAV request was a major sync tax.
_http: httpx.AsyncClient | None = None

# user_id -> (access_token, expires_at_monotonic)
_access_token_cache: dict[int, tuple[str, float]] = {}

# (access_token, list_id) -> (items, expires_at_monotonic)
_list_tasks_cache: dict[tuple[str, str], tuple[list[dict[str, Any]], float]] = {}
_LIST_TASKS_TTL = 45.0


def _client() -> httpx.AsyncClient:
    global _http
    if _http is None or _http.is_closed:
        _http = httpx.AsyncClient(timeout=30)
    return _http


def authorization_url(state: str) -> str:
    s = get_settings()
    params = httpx.QueryParams(
        {
            "client_id": s.google_client_id,
            "redirect_uri": s.google_redirect_uri,
            "response_type": "code",
            "scope": SCOPE,
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
        }
    )
    return f"{GOOGLE_AUTH}?{params}"


async def exchange_code(code: str) -> dict[str, Any]:
    s = get_settings()
    r = await _client().post(
        GOOGLE_TOKEN,
        data={
            "code": code,
            "client_id": s.google_client_id,
            "client_secret": s.google_client_secret,
            "redirect_uri": s.google_redirect_uri,
            "grant_type": "authorization_code",
        },
    )
    r.raise_for_status()
    return r.json()


async def refresh_access_token(refresh_token: str) -> dict[str, Any]:
    s = get_settings()
    r = await _client().post(
        GOOGLE_TOKEN,
        data={
            "refresh_token": refresh_token,
            "client_id": s.google_client_id,
            "client_secret": s.google_client_secret,
            "grant_type": "refresh_token",
        },
    )
    r.raise_for_status()
    return r.json()


async def cached_access_token(user_id: int, refresh_token: str) -> str:
    """Avoid a Google token round-trip on every CalDAV request."""
    now = time.monotonic()
    cached = _access_token_cache.get(user_id)
    if cached and cached[1] > now:
        return cached[0]
    tokens = await refresh_access_token(refresh_token)
    access = tokens["access_token"]
    # Google access tokens last ~3600s; refresh a minute early.
    ttl = max(60, int(tokens.get("expires_in", 3600)) - 60)
    _access_token_cache[user_id] = (access, now + ttl)
    return access


async def fetch_userinfo(access_token: str) -> dict[str, Any]:
    r = await _client().get(
        GOOGLE_USERINFO,
        headers={"Authorization": f"Bearer {access_token}"},
    )
    r.raise_for_status()
    return r.json()


def invalidate_list_tasks_cache(access_token: str, list_id: str | None = None) -> None:
    if list_id is None:
        dead = [k for k in _list_tasks_cache if k[0] == access_token]
        for k in dead:
            _list_tasks_cache.pop(k, None)
        return
    _list_tasks_cache.pop((access_token, list_id), None)


class GoogleTasksClient:
    def __init__(self, access_token: str) -> None:
        self._token = access_token
        self._headers = {"Authorization": f"Bearer {access_token}"}

    async def list_tasklists(self) -> list[dict[str, Any]]:
        r = await _client().get(f"{TASKS_BASE}/users/@me/lists", headers=self._headers)
        r.raise_for_status()
        return r.json().get("items", [])

    async def list_tasks(
        self,
        list_id: str,
        show_completed: bool = True,
        *,
        use_cache: bool = True,
    ) -> list[dict[str, Any]]:
        cache_key = (self._token, list_id)
        now = time.monotonic()
        if use_cache:
            hit = _list_tasks_cache.get(cache_key)
            if hit and hit[1] > now:
                return hit[0]

        params = {
            "showCompleted": str(show_completed).lower(),
            "showHidden": "false",
            "maxResults": "100",
        }
        items: list[dict[str, Any]] = []
        page_token: str | None = None
        while True:
            q = dict(params)
            if page_token:
                q["pageToken"] = page_token
            r = await _client().get(
                f"{TASKS_BASE}/lists/{list_id}/tasks",
                headers=self._headers,
                params=q,
            )
            r.raise_for_status()
            body = r.json()
            items.extend(body.get("items", []))
            page_token = body.get("nextPageToken")
            if not page_token:
                break

        _list_tasks_cache[cache_key] = (items, now + _LIST_TASKS_TTL)
        return items

    async def get_task(self, list_id: str, task_id: str) -> dict[str, Any]:
        r = await _client().get(
            f"{TASKS_BASE}/lists/{list_id}/tasks/{task_id}",
            headers=self._headers,
        )
        r.raise_for_status()
        return r.json()

    async def insert_task(self, list_id: str, body: dict[str, Any], parent: str | None = None) -> dict[str, Any]:
        params = {"parent": parent} if parent else None
        r = await _client().post(
            f"{TASKS_BASE}/lists/{list_id}/tasks",
            headers=self._headers,
            params=params,
            json=body,
        )
        r.raise_for_status()
        invalidate_list_tasks_cache(self._token, list_id)
        return r.json()

    async def patch_task(self, list_id: str, task_id: str, body: dict[str, Any]) -> dict[str, Any]:
        r = await _client().patch(
            f"{TASKS_BASE}/lists/{list_id}/tasks/{task_id}",
            headers=self._headers,
            json=body,
        )
        r.raise_for_status()
        invalidate_list_tasks_cache(self._token, list_id)
        return r.json()

    async def move_task(
        self, list_id: str, task_id: str, parent: str | None = None, previous: str | None = None
    ) -> dict[str, Any]:
        params: dict[str, str] = {}
        if parent:
            params["parent"] = parent
        if previous:
            params["previous"] = previous
        r = await _client().post(
            f"{TASKS_BASE}/lists/{list_id}/tasks/{task_id}/move",
            headers=self._headers,
            params=params or None,
        )
        r.raise_for_status()
        invalidate_list_tasks_cache(self._token, list_id)
        return r.json()

    async def delete_task(self, list_id: str, task_id: str) -> None:
        r = await _client().delete(
            f"{TASKS_BASE}/lists/{list_id}/tasks/{task_id}",
            headers=self._headers,
        )
        r.raise_for_status()
        invalidate_list_tasks_cache(self._token, list_id)
