"""
Authenticated downloads of large files nginx serves (SCRUM-123: GE's RTI tools image).

The ~10 GB image is served by nginx straight off disk (the backend has one worker
that a stream like that would tie up), but nginx cannot check a Portrait IQ login:
the browser's download link carries no Bearer header. So the gate is a ticket:

  1. The signed-in app asks POST /api/downloads/rti-tools/ticket (Bearer, session
     unlocked) and gets a short-lived URL carrying a signed ticket in `?t=`.
  2. nginx runs `auth_request` against GET /api/downloads/verify for every request
     to /downloads/rti-tools.tar. The ticket must be genuine, unexpired, for that
     file, and the login session that asked for it must still be unlocked.

A request without a valid ticket never reaches the file, so the lab NodePort does
not expose the image to anyone who is not signed in.
"""
from __future__ import annotations

import hmac
import json
import threading
import time
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Depends, Header, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.auth import (User, _b64decode, _b64encode, _configured_demo_credentials,
                      _sign, get_active_user, is_locked)
from app import rti_image
from app.audit import log_action
from app.config import settings
from app.db import get_db

router = APIRouter()

FILES = {"rti-tools": "/downloads/rti-tools.tar"}
TICKET_TTL_SECONDS = 600   # long enough to start the download; resuming asks for a new ticket


def _secret() -> str | None:
    c = _configured_demo_credentials()
    return c[2] if c else None


def make_ticket(file_id: str, user: User) -> str:
    payload = _b64encode(json.dumps(
        {"f": file_id, "exp": int(time.time()) + TICKET_TTL_SECONDS, "sid": user.session_id, "uid": user.id},
        separators=(",", ":")).encode())
    return f"d1.{payload}.{_sign(payload, _secret() or '')}"


def ticket_user(raw: str | None, file_id: str) -> User | None:
    """The user a valid, unexpired ticket for this file was issued to, else None."""
    secret = _secret()
    if not raw or not secret:
        return None
    try:
        ver, payload, sig = raw.split(".")
        if ver != "d1" or not hmac.compare_digest(sig, _sign(payload, secret)):
            return None
        d = json.loads(_b64decode(payload))
        if d.get("f") != file_id or not isinstance(d.get("exp"), int) or d["exp"] < int(time.time()):
            return None
        sid, uid = d.get("sid"), d.get("uid")
        if not isinstance(sid, str) or not sid or not isinstance(uid, str):
            return None
        return User(id=uid, name=uid, session_id=sid)
    except (ValueError, TypeError, json.JSONDecodeError, UnicodeDecodeError):
        return None


@router.post("/{file_id}/ticket")
def issue_ticket(file_id: str, user: User = Depends(get_active_user)):
    path = FILES.get(file_id)
    if path is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    if file_id == "rti-tools" and settings.rti_export_enabled:
        # The image only exists while a prepared copy does (app/rti_image.py): no ticket for nothing.
        current = rti_image.status_dict()
        if current["state"] != "ready":
            return JSONResponse(status_code=status.HTTP_409_CONFLICT, content={"detail": current["message"], "state": current["state"]})
    return {"url": f"{path}?t={make_ticket(file_id, user)}", "expires_in": TICKET_TTL_SECONDS}


@router.get("/verify")
def verify(x_original_uri: str = Header(default=""), db: Session = Depends(get_db)):
    """nginx auth_request target: 204 lets the download through, 403 stops it.
    nginx sends the original request URI; the file and the ticket come from it
    (never from anything the client can set separately)."""
    parts = urlsplit(x_original_uri)
    file_id = next((k for k, v in FILES.items() if v == parts.path), None)
    ticket = (parse_qs(parts.query).get("t") or [None])[0]
    owner = ticket_user(ticket, file_id) if file_id else None
    # Check only: a download is not user activity, but a locked or signed-out session is refused.
    if owner is None or is_locked(db, owner):
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _whole_file_sent(status_code: str, completion: str, content_range: str, method: str = "GET") -> bool:
    """True when nginx finished a GET that delivered the END of the file: a complete 200, or a
    resumed (206) range that reached the last byte. A dropped connection never counts, and neither
    does a HEAD (a download manager, a link scanner, `curl -I`): it answers 200 with no body."""
    if method != "GET" or completion != "OK":
        return False
    if status_code == "200":
        return True
    if status_code == "206":
        try:
            span, total = content_range.removeprefix("bytes ").split("/")
            return int(span.split("-")[1]) == int(total) - 1
        except (ValueError, IndexError):
            return False
    return False


@router.get("/done")
def download_done(x_original_uri: str = Header(default=""), x_completion: str = Header(default=""),
                  x_status: str = Header(default=""), x_content_range: str = Header(default=""),
                  x_method: str = Header(default=""), db: Session = Depends(get_db)):
    """nginx post_action target, called when a download request has finished. Once the whole prepared
    image has been delivered, remove it from the system (app/rti_image.py) rather than keep ~10 GB
    for the rest of the keep time. Anything else (a dropped connection, someone else's request, a
    forged call without a valid ticket) does nothing. Always 204: nginx ignores the answer."""
    parts = urlsplit(x_original_uri)
    file_id = next((k for k, v in FILES.items() if v == parts.path), None)
    ticket = (parse_qs(parts.query).get("t") or [None])[0]
    owner = ticket_user(ticket, file_id) if file_id else None
    if (owner is not None and file_id == "rti-tools" and settings.rti_export_enabled
            and _whole_file_sent(x_status, x_completion, x_content_range, x_method)):
        log_action(db, owner.id, "rti_image_remove", "reason=downloaded", session_id=owner.session_id)
        threading.Thread(target=rti_image.remove_quietly, daemon=True).start()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
