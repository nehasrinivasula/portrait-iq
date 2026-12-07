"""Client for the CMS log-snap API (/cms/sprsnap/*): list, earliest date, download and, only when asked,
generate and delete. delete() removes the one snap it is told to; the app only names snaps it built itself.

Checked against the lab's axone-compute-management service on 2026-12-06: the endpoints need no login, the list
is a JSON array of filenames, startdate is plain text, and generate answers at once with plain text naming the
new snap ("... submitted successfully: <name>.zip"); the snap shows up in the list a few seconds later. A snap is
a ZIP (not a tar), about 63 MB for 5 minutes of logs.

Checked again on 2026-12-07: a snap holds whole hourly files (.log.gz: kube-apiserver audit, infra/axone/compute
pods, edge host, systemd, kernel), so a window that crosses an hour has two of each and size follows the hours
touched, not the minutes (49 MB for a 5-minute window across 15:00 and 16:00). A window ending in the last ~10
minutes answered 404 CMS_1011 "No log files present in the given period"; one ending 30 minutes ago was fine."""
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import httpx

from app.sources.base import SourceError

# The text generate answers with ends in the new snap's file name.
_GENERATED_NAME = re.compile(r":\s*([^\s/\\]+\.(?:zip|tar|tgz|tar\.gz))\s*$")
# Snap names end in the time the snap was made: ..._2026-12-06_22-37-54.zip
_MADE_AT = re.compile(r"(\d{4}-\d{2}-\d{2})_(\d{2}-\d{2}-\d{2})\.[A-Za-z.]+$")


def _stamp(dt: datetime) -> str:
    """The CMS time format: 2026-11-18T23:30:00.000 (milliseconds, no zone)."""
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}"


def newest(snaps: list[str]) -> str | None:
    """The most recently made snap. Names start with the window, so plain name order is not time order; use the
    made-at time in the name when there is one, and fall back to the name."""
    if not snaps:
        return None
    return max(snaps, key=lambda n: ((m.group(1), m.group(2)) if (m := _MADE_AT.search(n)) else ("", ""), n))


def _no_logs_in_window(resp: httpx.Response) -> bool:
    """The CMS's own "nothing to package for that period" answer (404, code CMS_1011). Only that known code is
    recognised; no other part of an error body is ever passed on."""
    try:
        return resp.status_code == 404 and resp.json().get("code") == "CMS_1011"
    except (ValueError, AttributeError):
        return False


class CmsClient:
    def __init__(self, base_url: str, *, timeout: float = 60, transport: httpx.BaseTransport | None = None):
        self._http = httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout, transport=transport)

    def list_snaps(self) -> list[str]:
        try:
            resp = self._http.get("/cms/sprsnap/list")
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPError, ValueError) as e:
            raise SourceError(f"The CMS snap list could not be read ({type(e).__name__}).") from None
        names = [x if isinstance(x, str) else x.get("filename") or x.get("name") for x in data] \
            if isinstance(data, list) else []
        return sorted(n for n in names if isinstance(n, str) and n and "/" not in n and ".." not in n)

    def earliest(self) -> datetime | None:
        """The earliest date the CMS has logs for, or None if it did not say in a form we can read."""
        try:
            resp = self._http.get("/cms/sprsnap/startdate")
            resp.raise_for_status()
            first = datetime.fromisoformat(resp.text.strip())
            # Compared with naive UTC times everywhere else: a zone, if the CMS ever sends one, is applied here.
            return first.astimezone(timezone.utc).replace(tzinfo=None) if first.tzinfo else first
        except (httpx.HTTPError, ValueError) as e:
            raise SourceError(f"The CMS earliest log date could not be read ({type(e).__name__}).") from None

    def generate(self, start: datetime, end: datetime) -> str:
        """Ask the CMS to build a snap of [start, end] and return the new snap's file name. This WRITES to the
        live CMS: it creates a file there. The caller checks the window and that this is allowed."""
        try:
            resp = self._http.post("/cms/sprsnap/generate",
                                   json={"startdatetime": _stamp(start), "enddatetime": _stamp(end)})
            resp.raise_for_status()
            text = resp.text.strip()
        except httpx.HTTPStatusError as e:
            if _no_logs_in_window(e.response):
                raise SourceError(
                    "The CMS has no log files for that window yet. Its newest logs are not ready for a while "
                    "(a window ending 10 minutes ago had none; one ending 30 minutes ago did). "
                    "Choose a window that ended at least 30 minutes ago.") from None
            raise SourceError(f"The CMS did not accept the snap request ({type(e).__name__}).") from None
        except httpx.HTTPError as e:
            raise SourceError(f"The CMS did not accept the snap request ({type(e).__name__}).") from None
        m = _GENERATED_NAME.search(text)
        if not m or ".." in m.group(1):
            raise SourceError("The CMS answered, but did not name the new snap, so it cannot be followed.")
        return m.group(1)

    def wait_for(self, name: str, *, timeout_s: float, poll_s: float = 5.0,
                 sleep: Callable[[float], None] = time.sleep,
                 on_wait: Callable[[float], None] | None = None) -> None:
        """Poll the list until `name` is in it. Raises SourceError if it is not there after timeout_s."""
        waited = 0.0
        while True:
            if name in self.list_snaps():
                return
            if waited >= timeout_s:
                raise SourceError(
                    f"The CMS accepted the request, but the snap did not appear within {int(timeout_s)} seconds. "
                    "It may still be building; check the CMS before asking again.")
            sleep(poll_s)
            waited += poll_s
            if on_wait:
                on_wait(waited)

    def delete(self, filename: str) -> None:
        """Delete one snap from the live CMS. This WRITES to it: the caller must only name a snap it built."""
        if not filename or "/" in filename or "\\" in filename or ".." in filename:
            raise SourceError("That is not a snap file name.")
        try:
            self._http.delete(f"/cms/sprsnap/delete/{filename}").raise_for_status()
        except httpx.HTTPError as e:
            raise SourceError(f"The CMS snap could not be deleted ({type(e).__name__}).") from None

    def download(self, filename: str, out: Path) -> Path:
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(out.name + ".part")
        try:
            with self._http.stream("GET", f"/cms/sprsnap/download/{filename}") as resp:
                resp.raise_for_status()
                with tmp.open("wb") as f:
                    for chunk in resp.iter_bytes(1 << 20):
                        f.write(chunk)
            tmp.replace(out)
        except httpx.HTTPError as e:
            tmp.unlink(missing_ok=True)
            raise SourceError(f"The CMS snap could not be downloaded ({type(e).__name__}).") from None
        return out
