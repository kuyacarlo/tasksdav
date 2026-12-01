from __future__ import annotations

import asyncio
import hashlib
import secrets
import time
from typing import Any
from xml.etree import ElementTree as ET

from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.caldav.mapping import ensure_ical_uid, task_to_vtodo, vtodo_to_google_body
from app.core.config import get_settings
from app.core.security import decrypt_token, verify_password
from app.db.models import GoogleAccount, ListMap, TaskMap, User
from app.db.session import get_db
from app.google.client import GoogleTasksClient, cached_access_token

router = APIRouter(prefix="/caldav", tags=["caldav"])
security = HTTPBasic()

# bcrypt is intentionally slow — caching auth cuts multi-request syncs dramatically.
# key: sha256(username\0password) -> (user_id, expires_at_monotonic)
_auth_cache: dict[str, tuple[int, float]] = {}
_AUTH_TTL = 120.0

# (user_id, list_id) -> (ctag, display_name, expires_at_monotonic)
_list_meta_cache: dict[tuple[int, str], tuple[str, str, float]] = {}
_LIST_META_TTL = 45.0


def _cache_list_meta(user_id: int, list_id: str, ctag: str, name: str) -> None:
    _list_meta_cache[(user_id, list_id)] = (ctag, name, time.monotonic() + _LIST_META_TTL)

DAV = "DAV:"
CAL = "urn:ietf:params:xml:ns:caldav"
CS = "http://calendarserver.org/ns/"
ET.register_namespace("D", DAV)
ET.register_namespace("C", CAL)
ET.register_namespace("CS", CS)


def _q(tag: str, ns: str = DAV) -> str:
    return f"{{{ns}}}{tag}"


def _depth(request: Request) -> int:
    raw = (request.headers.get("Depth") or "1").strip().lower()
    if raw == "infinity":
        return 1
    try:
        return max(0, int(raw))
    except ValueError:
        return 1


def _ctag_for_tasks(tasks: list[dict[str, Any]]) -> str:
    """Stable fingerprint — random ctags forced full re-download every sync."""
    h = hashlib.sha256()
    for t in sorted(tasks, key=lambda x: x.get("id") or ""):
        h.update((t.get("id") or "").encode())
        h.update(b"\0")
        h.update((t.get("etag") or "").encode())
        h.update(b"\0")
        h.update((t.get("updated") or "").encode())
        h.update(b"\n")
    return h.hexdigest()[:16]


def _google_id_hint(object_id: str) -> str | None:
    suffix = "@tasksdav.local"
    if object_id.endswith(suffix):
        return object_id[: -len(suffix)]
    return None


def _object_href(home: str, uid: str) -> str:
    return f"{home}{quote(uid, safe='')}.ics"


def _auth_cache_key(username: str, password: str) -> str:
    return hashlib.sha256(f"{username}\0{password}".encode()).hexdigest()


async def _user_from_basic(
    credentials: HTTPBasicCredentials = Depends(security),
    db: AsyncSession = Depends(get_db),
) -> User:
    now = time.monotonic()
    key = _auth_cache_key(credentials.username, credentials.password)
    cached = _auth_cache.get(key)
    if cached and cached[1] > now:
        result = await db.execute(select(User).where(User.id == cached[0]))
        user = result.scalar_one_or_none()
        if user is not None:
            return user

    result = await db.execute(select(User).where(User.caldav_username == credentials.username))
    user = result.scalar_one_or_none()
    if not user or not verify_password(credentials.password, user.caldav_password_hash):
        _auth_cache.pop(key, None)
        raise HTTPException(
            status_code=401,
            detail="Invalid CalDAV credentials",
            headers={"WWW-Authenticate": "Basic"},
        )
    _auth_cache[key] = (user.id, now + _AUTH_TTL)
    return user


async def _tasks_client_for_token(user_id: int, refresh_token_enc: str) -> GoogleTasksClient:
    refresh = decrypt_token(refresh_token_enc)
    # Cache key includes account via distinct refresh material hashed into user slot:
    # use a synthetic id derived from token fingerprint when needed.
    access = await cached_access_token(user_id, refresh)
    return GoogleTasksClient(access)


async def _tasks_client(user: User) -> GoogleTasksClient:
    return await _tasks_client_for_token(user.id, user.refresh_token_enc)


async def _tasks_client_for_account(account: GoogleAccount) -> GoogleTasksClient:
    # Offset cache key so multiple accounts on one user don't share tokens.
    return await _tasks_client_for_token(account.user_id * 1_000_000 + account.id, account.refresh_token_enc)


async def _account_for_list(
    db: AsyncSession, user: User, list_id: str
) -> tuple[GoogleAccount, GoogleTasksClient]:
    result = await db.execute(
        select(ListMap).where(ListMap.user_id == user.id, ListMap.google_list_id == list_id)
    )
    row = result.scalar_one_or_none()
    if row and row.google_account_id:
        acct = (
            await db.execute(select(GoogleAccount).where(GoogleAccount.id == row.google_account_id))
        ).scalar_one_or_none()
        if acct:
            return acct, await _tasks_client_for_account(acct)
    # Fallback: primary user token (single-account / not yet mapped)
    return (
        GoogleAccount(
            id=0,
            user_id=user.id,
            google_sub=user.google_sub,
            email=user.email,
            refresh_token_enc=user.refresh_token_enc,
        ),
        await _tasks_client(user),
    )


def _multistatus(responses: list[ET.Element]) -> Response:
    root = ET.Element(_q("multistatus"))
    for resp in responses:
        root.append(resp)
    xml = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    return Response(content=xml, media_type="application/xml; charset=utf-8", status_code=207)


def _prop_response(href: str, props: dict[str, str | ET.Element | None], status: str = "HTTP/1.1 200 OK") -> ET.Element:
    resp = ET.Element(_q("response"))
    href_el = ET.SubElement(resp, _q("href"))
    href_el.text = href
    propstat = ET.SubElement(resp, _q("propstat"))
    prop = ET.SubElement(propstat, _q("prop"))
    for name, value in props.items():
        if ":" in name:
            ns, local = name.split(":", 1)
            ns_uri = {"D": DAV, "C": CAL, "CS": CS}[ns]
            el = ET.SubElement(prop, _q(local, ns_uri))
        else:
            el = ET.SubElement(prop, _q(name))
        if isinstance(value, ET.Element):
            if value.tag == el.tag:
                # value is the property element itself (e.g. resourcetype with
                # its children); merge attrs/children so we don't double-nest.
                el.attrib.update(value.attrib)
                for child in list(value):
                    el.append(child)
                if value.text and len(value) == 0:
                    el.text = value.text
            else:
                el.append(value)
        elif value is not None:
            el.text = value
    st = ET.SubElement(propstat, _q("status"))
    st.text = status
    return resp


@router.api_route("", methods=["PROPFIND", "OPTIONS"])
@router.api_route("/", methods=["PROPFIND", "OPTIONS"])
async def caldav_root(request: Request, user: User = Depends(_user_from_basic)) -> Response:
    if request.method == "OPTIONS":
        return Response(
            status_code=204,
            headers={
                "Allow": "OPTIONS, PROPFIND, REPORT, GET, PUT, DELETE",
                "DAV": "1, 2, calendar-access",
            },
        )
    base = get_settings().base_url.rstrip("/")
    home = f"{base}/caldav/{user.caldav_username}/"
    return _multistatus(
        [
            _prop_response(
                f"{base}/caldav/",
                {
                    "D:resourcetype": ET.Element(_q("collection")),
                    "D:displayname": "TasksDAV",
                    "D:current-user-principal": _href_el(f"{base}/caldav/{user.caldav_username}/principal/"),
                },
            ),
            _prop_response(
                home,
                {
                    "D:resourcetype": ET.Element(_q("collection")),
                    "D:displayname": user.email,
                    "C:calendar-home-set": _href_el(home),
                },
            ),
        ]
    )


def _href_el(href: str) -> ET.Element:
    wrap = ET.Element(_q("href"))
    wrap.text = href
    return wrap


@router.api_route("/{username}/principal/", methods=["PROPFIND", "OPTIONS"])
async def principal(username: str, request: Request, user: User = Depends(_user_from_basic)) -> Response:
    _assert_user(username, user)
    if request.method == "OPTIONS":
        return Response(status_code=204, headers={"DAV": "1, 2, calendar-access"})
    base = get_settings().base_url.rstrip("/")
    home = f"{base}/caldav/{user.caldav_username}/"
    return _multistatus(
        [
            _prop_response(
                f"{home}principal/",
                {
                    "D:resourcetype": _with_children([_q("principal")]),
                    "D:displayname": user.email,
                    "C:calendar-home-set": _href_el(home),
                },
            )
        ]
    )


def _with_children(tags: list[str]) -> ET.Element:
    root = ET.Element(_q("resourcetype"))
    for tag in tags:
        ET.SubElement(root, tag)
    return root


def _assert_user(username: str, user: User) -> None:
    if username != user.caldav_username:
        raise HTTPException(status_code=403, detail="Forbidden")


@router.api_route("/{username}/", methods=["PROPFIND", "OPTIONS"])
async def calendar_home(
    username: str,
    request: Request,
    user: User = Depends(_user_from_basic),
    db: AsyncSession = Depends(get_db),
) -> Response:
    _assert_user(username, user)
    if request.method == "OPTIONS":
        return Response(status_code=204, headers={"DAV": "1, 2, calendar-access"})

    accounts = (
        await db.execute(
            select(GoogleAccount).where(GoogleAccount.user_id == user.id).order_by(GoogleAccount.id)
        )
    ).scalars().all()
    if not accounts:
        # Pre-migration fallback
        accounts = [
            GoogleAccount(
                id=0,
                user_id=user.id,
                google_sub=user.google_sub,
                email=user.email,
                refresh_token_enc=user.refresh_token_enc,
            )
        ]

    multi = len(accounts) > 1
    base = get_settings().base_url.rstrip("/")
    home = f"{base}/caldav/{user.caldav_username}/"
    responses = [
        _prop_response(
            home,
            {
                "D:resourcetype": ET.Element(_q("collection")),
                "D:displayname": "Calendar Home",
            },
        )
    ]

    for account in accounts:
        client = (
            await _tasks_client(user)
            if account.id == 0
            else await _tasks_client_for_account(account)
        )
        lists = await client.list_tasklists()
        task_lists = await asyncio.gather(*(client.list_tasks(gl["id"]) for gl in lists))
        for gl, tasks in zip(lists, task_lists, strict=True):
            cal_id = gl["id"]
            raw_name = gl.get("title") or "Tasks"
            name = f"{account.email}: {raw_name}" if multi else raw_name
            row = await _upsert_list(db, user, cal_id, name, account.id if account.id else None)
            row.ctag = _ctag_for_tasks(tasks)
            _cache_list_meta(user.id, cal_id, row.ctag, name)
            cal_href = f"{home}{cal_id}/"
            responses.append(
                _prop_response(
                    cal_href,
                    {
                        "D:resourcetype": _calendar_rt(),
                        "D:displayname": name,
                        "CS:getctag": row.ctag,
                        "C:supported-calendar-component-set": _comp_set(["VTODO"]),
                    },
                )
            )

    await db.commit()
    return _multistatus(responses)


def _comp_set(names: list[str]) -> ET.Element:
    wrap = ET.Element(_q("supported-calendar-component-set", CAL))
    for n in names:
        el = ET.SubElement(wrap, _q("comp", CAL))
        el.set("name", n)
    return wrap


def _calendar_rt() -> ET.Element:
    rt = ET.Element(_q("resourcetype"))
    ET.SubElement(rt, _q("collection"))
    ET.SubElement(rt, _q("calendar", CAL))
    return rt


async def _upsert_list(
    db: AsyncSession,
    user: User,
    google_list_id: str,
    name: str,
    google_account_id: int | None,
) -> ListMap:
    result = await db.execute(
        select(ListMap).where(ListMap.user_id == user.id, ListMap.google_list_id == google_list_id)
    )
    row = result.scalar_one_or_none()
    if row:
        row.display_name = name
        if google_account_id is not None:
            row.google_account_id = google_account_id
        return row
    row = ListMap(
        user_id=user.id,
        google_account_id=google_account_id,
        google_list_id=google_list_id,
        caldav_calendar_id=google_list_id,
        display_name=name,
        ctag="0",
    )
    db.add(row)
    return row


@router.api_route("/{username}/{list_id}/", methods=["PROPFIND", "REPORT", "OPTIONS"])
async def calendar_collection(
    username: str,
    list_id: str,
    request: Request,
    user: User = Depends(_user_from_basic),
    db: AsyncSession = Depends(get_db),
) -> Response:
    _assert_user(username, user)
    if request.method == "OPTIONS":
        return Response(
            status_code=204,
            headers={"DAV": "1, 2, calendar-access", "Allow": "OPTIONS, PROPFIND, REPORT, GET, PUT, DELETE"},
        )

    base = get_settings().base_url.rstrip("/")
    home = f"{base}/caldav/{user.caldav_username}/{list_id}/"
    depth = _depth(request)

    # Depth:0 PROPFIND is the cheap "did this list change?" check — serve stored
    # ctag without hitting Google Tasks (Errands does this every sync).
    if request.method == "PROPFIND" and depth == 0:
        hit = _list_meta_cache.get((user.id, list_id))
        if hit and hit[2] > time.monotonic():
            ctag, name, _ = hit
        else:
            result = await db.execute(
                select(ListMap).where(ListMap.user_id == user.id, ListMap.google_list_id == list_id)
            )
            row = result.scalar_one_or_none()
            name = row.display_name if row else list_id
            ctag = row.ctag if row else "0"
            _cache_list_meta(user.id, list_id, ctag, name)
        return _multistatus(
            [
                _prop_response(
                    home,
                    {
                        "D:resourcetype": _calendar_rt(),
                        "D:displayname": name,
                        "CS:getctag": ctag,
                        "C:supported-calendar-component-set": _comp_set(["VTODO"]),
                    },
                )
            ]
        )

    _acct, client = await _account_for_list(db, user, list_id)
    tasks = await client.list_tasks(list_id)
    ctag = _ctag_for_tasks(tasks)

    # Prefer deterministic UIDs on the read path so we don't hit Neon per-task.
    id_to_uid = {t["id"]: f"{t['id']}@tasksdav.local" for t in tasks}

    result = await db.execute(
        select(ListMap).where(ListMap.user_id == user.id, ListMap.google_list_id == list_id)
    )
    row = result.scalar_one_or_none()
    display = row.display_name if row else list_id
    if row is None:
        row = ListMap(
            user_id=user.id,
            google_list_id=list_id,
            caldav_calendar_id=list_id,
            display_name=display,
            ctag=ctag,
        )
        db.add(row)
        await db.commit()
    elif row.ctag != ctag:
        row.ctag = ctag
        await db.commit()
    _cache_list_meta(user.id, list_id, ctag, display)

    if request.method == "PROPFIND":
        responses = [
            _prop_response(
                home,
                {
                    "D:resourcetype": _calendar_rt(),
                    "D:displayname": display,
                    "CS:getctag": ctag,
                    "C:supported-calendar-component-set": _comp_set(["VTODO"]),
                },
            )
        ]
        if depth >= 1:
            for t in tasks:
                href = _object_href(home, id_to_uid[t["id"]])
                responses.append(
                    _prop_response(
                        href,
                        {
                            "D:getetag": t.get("etag") or "",
                            "D:getcontenttype": "text/calendar; charset=utf-8; component=VTODO",
                        },
                    )
                )
        return _multistatus(responses)

    # REPORT calendar-query / multiget → return calendar-data
    responses = []
    for t in tasks:
        uid = id_to_uid[t["id"]]
        parent_uid = id_to_uid.get(t["parent"]) if t.get("parent") else None
        ics = task_to_vtodo(t, ical_uid=uid, list_id=list_id, parent_uid=parent_uid)
        href = _object_href(home, uid)
        resp = ET.Element(_q("response"))
        href_el = ET.SubElement(resp, _q("href"))
        href_el.text = href
        propstat = ET.SubElement(resp, _q("propstat"))
        prop = ET.SubElement(propstat, _q("prop"))
        etag_el = ET.SubElement(prop, _q("getetag"))
        etag_el.text = t.get("etag") or ""
        caldata = ET.SubElement(prop, _q("calendar-data", CAL))
        caldata.text = ics.decode("utf-8")
        st = ET.SubElement(propstat, _q("status"))
        st.text = "HTTP/1.1 200 OK"
        responses.append(resp)
    return _multistatus(responses)


@router.get("/{username}/{list_id}/{object_id}.ics")
async def get_object(
    username: str,
    list_id: str,
    object_id: str,
    user: User = Depends(_user_from_basic),
    db: AsyncSession = Depends(get_db),
) -> Response:
    _assert_user(username, user)
    _acct, client = await _account_for_list(db, user, list_id)
    result = await db.execute(
        select(TaskMap).where(TaskMap.user_id == user.id, TaskMap.ical_uid == object_id)
    )
    tm = result.scalar_one_or_none()
    google_id = tm.google_task_id if tm else _google_id_hint(object_id) or object_id
    task = await client.get_task(list_id, google_id)
    uid = (tm.ical_uid if tm else None) or ensure_ical_uid(None, task["id"])
    parent_uid = None
    if task.get("parent"):
        parent_uid = f"{task['parent']}@tasksdav.local"
    ics = task_to_vtodo(task, ical_uid=uid, list_id=list_id, parent_uid=parent_uid)
    return Response(
        content=ics,
        media_type="text/calendar; charset=utf-8",
        headers={"ETag": task.get("etag") or ""},
    )


@router.put("/{username}/{list_id}/{object_id}.ics")
async def put_object(
    username: str,
    list_id: str,
    object_id: str,
    request: Request,
    user: User = Depends(_user_from_basic),
    db: AsyncSession = Depends(get_db),
) -> Response:
    _assert_user(username, user)
    raw = await request.body()
    body, uid, parent_hint = vtodo_to_google_body(raw)
    _acct, client = await _account_for_list(db, user, list_id)

    result = await db.execute(select(TaskMap).where(TaskMap.user_id == user.id, TaskMap.ical_uid == object_id))
    tm = result.scalar_one_or_none()
    if not tm and body.get("id"):
        result = await db.execute(
            select(TaskMap).where(TaskMap.user_id == user.id, TaskMap.google_task_id == body["id"])
        )
        tm = result.scalar_one_or_none()

    google_id = body.pop("id", None) or _google_id_hint(object_id)
    if tm or google_id:
        gid = tm.google_task_id if tm else google_id
        assert gid is not None
        task = await client.patch_task(list_id, gid, body)
        if parent_hint is not None:
            await client.move_task(list_id, gid, parent=parent_hint or None)
        if not tm:
            db.add(
                TaskMap(
                    user_id=user.id,
                    google_task_id=task["id"],
                    google_list_id=list_id,
                    ical_uid=uid or object_id,
                    etag=task.get("etag"),
                )
            )
        else:
            tm.etag = task.get("etag")
            tm.ical_uid = uid or tm.ical_uid
        await db.commit()
        return Response(status_code=204, headers={"ETag": task.get("etag") or ""})

    parent = parent_hint
    task = await client.insert_task(list_id, body, parent=parent)
    db.add(
        TaskMap(
            user_id=user.id,
            google_task_id=task["id"],
            google_list_id=list_id,
            ical_uid=uid or object_id,
            etag=task.get("etag"),
        )
    )
    await db.commit()
    return Response(status_code=201, headers={"ETag": task.get("etag") or ""})


@router.delete("/{username}/{list_id}/{object_id}.ics")
async def delete_object(
    username: str,
    list_id: str,
    object_id: str,
    user: User = Depends(_user_from_basic),
    db: AsyncSession = Depends(get_db),
) -> Response:
    _assert_user(username, user)
    _acct, client = await _account_for_list(db, user, list_id)
    result = await db.execute(select(TaskMap).where(TaskMap.user_id == user.id, TaskMap.ical_uid == object_id))
    tm = result.scalar_one_or_none()
    google_id = tm.google_task_id if tm else _google_id_hint(object_id)
    if not google_id:
        raise HTTPException(status_code=404, detail="Not found")
    await client.delete_task(list_id, google_id)
    if tm:
        await db.delete(tm)
        await db.commit()
    return Response(status_code=204)
