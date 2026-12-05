"""
SCRUM-131 TSDB viewer HTTP surface.

Two routers, on deliberately distinct paths so they never collide:

  * control  (/api/tsdb-viewer/...)  -- start/stop/status, Bearer-authed like the
    rest of the API.
  * proxy    (/api/tsdb-view/<job>/...) -- reverse-proxy to the viewer pod's
    Grafana. The iframe's own sub-requests (Grafana assets + API) cannot carry
    the SPA's Bearer header, so the proxy is guarded by a short-lived **signed
    cookie** that `start` sets, scoped to the proxy path. The cookie is signed
    with the same secret as the access token, and only ever authorises the one
    active viewer -- an arbitrary job id or a stale cookie gets 403.

Nothing here reaches outside the active viewer pod: the proxy target is that
pod's own IP, read when it started.
"""
from __future__ import annotations

import hmac
import json
import time

import httpx
from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy.orm import Session

from app.auth import (User, _b64decode, _b64encode, _configured_demo_credentials,
                      _sign, get_active_user, is_locked)
from app.collectors.base import PluginConfigError, PluginError
from app.config import settings
from app.db import get_db
from app.models import Job
from app.orchestrator.jobs import read_results
from app.viewer import tsdb_viewer

control_router = APIRouter()        # mounted at /api/tsdb-viewer
proxy_router = APIRouter()          # mounted at /api/tsdb-view

_COOKIE = "tsdb_view"
# Headers a reverse proxy must not forward (hop-by-hop + ones httpx/Starlette
# recompute from the body).
_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
        "te", "trailers", "transfer-encoding", "upgrade", "content-length",
        "content-encoding", "host"}


def _secret() -> str | None:
    c = _configured_demo_credentials()
    return c[2] if c else None


def _make_cookie(job_id: str, user: User) -> str:
    """Bound to the login session that started the viewer ("sid"), so signing
    out or locking that session also ends access to the viewer's data."""
    secret = _secret() or ""
    exp = int(time.time()) + settings.tsdb_viewer_deadline_seconds
    payload = _b64encode(json.dumps({"job": job_id, "exp": exp, "sid": user.session_id, "uid": user.id},
                                    separators=(",", ":")).encode())
    return f"v1.{payload}.{_sign(payload, secret)}"


def _cookie_user(raw: str | None, job_id: str) -> User | None:
    """The user a valid cookie for this job was issued to, else None."""
    secret = _secret()
    if not raw or not secret:
        return None
    try:
        ver, payload, sig = raw.split(".")
        if ver != "v1" or not hmac.compare_digest(sig, _sign(payload, secret)):
            return None
        d = json.loads(_b64decode(payload))
        if not (d.get("job") == job_id and isinstance(d.get("exp"), int) and d["exp"] >= int(time.time())):
            return None
        sid, uid = d.get("sid"), d.get("uid")
        if not isinstance(sid, str) or not sid or not isinstance(uid, str):
            return None   # a cookie from before sessions were bound is not honoured
        return User(id=uid, name=uid, session_id=sid)
    except (ValueError, TypeError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def clear_cookie(response: Response) -> None:
    response.delete_cookie(_COOKIE, path=settings.tsdb_viewer_route_prefix.rstrip("/"))


def _handle_err(e: Exception) -> Response:
    code = status.HTTP_409_CONFLICT if isinstance(e, PluginConfigError) else status.HTTP_502_BAD_GATEWAY
    safe = getattr(e, "safe_reason", None) or "The TSDB viewer could not start."
    return Response(content=json.dumps({"detail": safe}), status_code=code,
                    media_type="application/json")


# -- control -----------------------------------------------------------------

@control_router.post("/start/{job_id}")
def start_viewer(job_id: str, response: Response, user: User = Depends(get_active_user)):
    try:
        handle = tsdb_viewer.start(job_id)
    except (PluginConfigError, PluginError) as e:
        return _handle_err(e)
    prefix = settings.tsdb_viewer_route_prefix.rstrip("/")
    response.set_cookie(
        _COOKIE, _make_cookie(job_id, user), path=prefix, httponly=True,
        samesite="lax", max_age=settings.tsdb_viewer_deadline_seconds,
    )
    return {"job_id": job_id, "view_url": f"{prefix}/{job_id}/",
            "from_ms": handle.from_ms, "to_ms": handle.to_ms}


@control_router.post("/stop")
def stop_viewer(response: Response, user: User = Depends(get_active_user)):
    try:
        tsdb_viewer.stop()
    except (PluginConfigError, PluginError) as e:
        return _handle_err(e)   # the viewer may still be running: say so, keep the cookie and the handle
    clear_cookie(response)
    return {"stopped": True}


@control_router.get("/exports")
def list_exports(limit: int = 30, db: Session = Depends(get_db), user: User = Depends(get_active_user)):
    """Runs that have a finished Prometheus TSDB export, newest first, so the
    viewer can be opened without finding the run's results page first."""
    limit = max(1, min(limit, 100))
    out = []
    for job in db.query(Job).order_by(Job.created_at.desc()).limit(500):
        try:
            mine = next((r for r in read_results(job.id)
                         if r.get("tool") == "prometheus_tsdb" and "error" not in r), None)
        except (OSError, ValueError):
            continue
        if mine is not None:
            out.append({"job_id": job.id, "created_at": job.created_at.isoformat() if job.created_at else None,
                        "summary": mine.get("summary", "")})
            if len(out) >= limit:
                break
    return out


@control_router.get("/status")
def viewer_status(user: User = Depends(get_active_user)):
    h = tsdb_viewer.current()
    if h is None:
        return {"active": False}
    prefix = settings.tsdb_viewer_route_prefix.rstrip("/")
    return {"active": True, "job_id": h.job_id, "view_url": f"{prefix}/{h.job_id}/",
            "from_ms": h.from_ms, "to_ms": h.to_ms}


# -- proxy -------------------------------------------------------------------

async def _proxy(job_id: str, request: Request, tail: str, db: Session) -> Response:
    handle = tsdb_viewer.current()
    if handle is None or handle.job_id != job_id:
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    owner = _cookie_user(request.cookies.get(_COOKIE), job_id)
    # The login session that opened the viewer must still be valid and unlocked
    # (checked, not counted as activity: the iframe loads by itself).
    if owner is None or is_locked(db, owner):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    # Grafana runs with serve_from_sub_path, so it expects the FULL sub-path.
    target = f"{handle.grafana_base()}{request.url.path}"
    if request.url.query:
        target += f"?{request.url.query}"
    fwd_headers = {k: v for k, v in request.headers.items() if k.lower() not in _HOP}
    body = await request.body()
    # Buffer the upstream response and return it whole. Grafana's UI responses
    # (HTML, JS bundles, JSON) are small enough, and streaming it back with
    # aiter_raw() after client.request() has already read the body truncates the
    # response (ERR_INCOMPLETE_CHUNKED_ENCODING -> blank page).
    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            upstream = await client.request(request.method, target, headers=fwd_headers,
                                            content=body, follow_redirects=False)
        except httpx.HTTPError:
            return Response(status_code=status.HTTP_502_BAD_GATEWAY)
        content = upstream.content
    # Drop hop-by-hop + length/encoding headers; Starlette recomputes them, and
    # content-type is preserved from the upstream headers.
    resp_headers = {k: v for k, v in upstream.headers.items() if k.lower() not in _HOP}
    return Response(content=content, status_code=upstream.status_code, headers=resp_headers)


@proxy_router.api_route("/{job_id}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
async def proxy_root(job_id: str, request: Request, db: Session = Depends(get_db)):
    return await _proxy(job_id, request, "", db)


@proxy_router.api_route("/{job_id}/{tail:path}",
                        methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
async def proxy_path(job_id: str, tail: str, request: Request, db: Session = Depends(get_db)):
    return await _proxy(job_id, request, tail, db)
