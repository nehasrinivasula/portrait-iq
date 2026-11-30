"""
Capture + log timeline for one run: the capture events the tshark plugin saved
(collectors/capture_timeline.py, timeline.json) next to the run's log events from
the same time window, aligned by timestamp.

The two sides come from different clocks: capture times from the capture host
(the node, or the laptop hospital IT captured on), log times from each device.
So the clocks are compared, not trusted:

  - both time ranges and how far apart they are,
  - whether they overlap at all,
  - a likely timezone mistake when shifting the capture by a whole number of
    hours would make them overlap, with that shift suggested.

The engineer can shift the capture side by offset_s seconds to line them up.
The offset only changes this response; nothing stored changes.
"""
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.collectors import capture_timeline
from app.models import NormalizedEvent
from app.orchestrator.jobs import job_output_dir, read_results
from app.storage import events as store
from app.storage.filters import MAX_LIMIT, EventFilter

MAX_OFFSET_S = 24 * 3600
MAX_LOG_EVENTS = MAX_LIMIT
TZ_HOURS = range(1, 15)          # whole-hour offsets that look like a timezone mistake


class NoTimeline(Exception):
    """This run has nothing to put on the capture side. The message is safe to show."""


@dataclass
class Window:
    start: datetime          # naive UTC
    end: datetime

    def shifted(self, seconds: float) -> "Window":
        d = timedelta(seconds=seconds)
        return Window(self.start + d, self.end + d)

    def overlaps(self, other: "Window") -> bool:
        return self.start <= other.end and other.start <= self.end


@dataclass
class Skew:
    overlap: bool
    start_difference_s: float           # log range start minus (shifted) capture start
    gap_s: float                        # 0 when they overlap, else the space between them
    suggested_offset_s: Optional[int] = None
    notes: list[str] = field(default_factory=list)


def _naive(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(timezone.utc).replace(tzinfo=None)


def _iso(ts: datetime) -> str:
    return ts.replace(tzinfo=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def load_capture(job_id: str) -> dict:
    """The run's saved capture timeline, or NoTimeline saying why there is none."""
    results = [r for r in read_results(job_id) if r.get("tool") == "tshark"]
    if not results:
        raise NoTimeline("This run has no packet capture. Run Wireshark / tshark (capture or import) to get one.")
    ok = [r for r in results if not r.get("error")]
    if not ok:
        raise NoTimeline("The packet capture in this run failed, so there is nothing to line up.")
    root = job_output_dir(job_id)
    for r in ok:
        for p in r.get("artifact_paths") or []:
            path = Path(p)
            if path.name == "timeline.json" and _inside(path, root):
                data = capture_timeline.read(path)
                if data is not None:
                    return data
    raise NoTimeline("This capture has no timeline: it was made before the timeline existed, "
                     "or the timeline could not be built. Run the capture again to get one.")


def log_range(db: Session, job_id: str) -> Optional[Window]:
    first, last = db.execute(
        select(func.min(NormalizedEvent.timestamp), func.max(NormalizedEvent.timestamp))
        .where(NormalizedEvent.job_id == job_id)
    ).one()
    return Window(first, last) if first is not None else None


def _gap(a: Window, b: Window) -> float:
    if a.overlaps(b):
        return 0.0
    return (b.start - a.end).total_seconds() if a.end < b.start else (a.start - b.end).total_seconds()


def _hours(seconds: float) -> str:
    s = abs(seconds)
    if s < 60:
        return f"{s:.0f} s"
    if s < 3600:
        return f"{s / 60:.0f} min"
    return f"{s / 3600:.1f} h".replace(".0 h", " h")


def analyse_skew(capture: Window, logs: Optional[Window], offset_s: float) -> Skew:
    """Compare the capture's range (after offset_s) with the run's log range."""
    shifted = capture.shifted(offset_s)
    if logs is None:
        return Skew(overlap=False, start_difference_s=0.0, gap_s=0.0,
                    notes=["This run has no stored logs, so there is nothing to line the capture up with."])
    overlap = shifted.overlaps(logs)
    skew = Skew(overlap=overlap, start_difference_s=round((logs.start - shifted.start).total_seconds(), 3),
                gap_s=round(_gap(shifted, logs), 3))
    if overlap:
        if offset_s:
            skew.notes.append(f"Capture times are shifted by {offset_s:+g} s to line up with the logs.")
        return skew

    if shifted.end < logs.start:
        skew.notes.append(f"The capture ends {_hours(skew.gap_s)} before the run's logs start.")
    else:
        skew.notes.append(f"The capture starts {_hours(skew.gap_s)} after the run's logs end.")
    # A whole-hour shift that makes them overlap usually means one clock is on local time, or a
    # timezone was set wrong. Prefer the smallest one.
    for h in TZ_HOURS:
        for sign in (1, -1):
            extra = sign * h * 3600
            if shifted.shifted(extra).overlaps(logs):
                skew.suggested_offset_s = int(round(offset_s + extra))
                skew.notes.append(
                    f"Shifting the capture by {sign * h:+d} h makes them overlap, which looks like a timezone "
                    f"mistake on the capture host or a device. Try an offset of {skew.suggested_offset_s:+d} s.")
                return skew
    skew.notes.append("No whole-hour shift lines them up: check that the capture and the logs cover the same time.")
    return skew


def build(db: Session, job_id: str, f: EventFilter, *, offset_s: float = 0.0, margin_s: int = 60,
          event_out=None) -> dict:
    """Everything the timeline page shows. event_out turns a stored event into its (masked) API shape."""
    if abs(offset_s) > MAX_OFFSET_S:
        raise ValueError(f"offset_s must be within ±{MAX_OFFSET_S} seconds")
    cap = load_capture(job_id)
    logs = log_range(db, job_id)
    shift = timedelta(seconds=offset_s)

    events = [dict(e, time=_iso(_naive(e["time"]) + shift),
                   **({"end": _iso(_naive(e["end"]) + shift)} if e.get("end") else {}))
              for e in cap.get("events", [])]
    buckets = [dict(b, time=_iso(_naive(b["time"]) + shift)) for b in cap.get("buckets", [])]

    out = {
        "job_id": job_id, "offset_s": offset_s, "margin_s": margin_s,
        "capture": {
            "packets": cap.get("packets", 0), "clock": cap.get("clock", "capture host"),
            "first_packet": None, "last_packet": None, "first_packet_raw": cap.get("first_packet"),
            "last_packet_raw": cap.get("last_packet"), "bucket_s": cap.get("bucket_s", 1),
            "buckets": buckets, "events": events, "events_total": cap.get("events_total", len(events)),
            "truncated": bool(cap.get("truncated")), "gap_s": cap.get("gap_s"),
        },
        "logs": {"first": _iso(logs.start) if logs else None, "last": _iso(logs.end) if logs else None,
                 "items": [], "total": 0, "shown": 0},
        "window": None,
        "skew": None,
    }
    if not cap.get("first_packet"):
        out["skew"] = Skew(overlap=False, start_difference_s=0.0, gap_s=0.0,
                           notes=["The capture has no packets, so there is nothing to line up."]).__dict__
        return out

    capture = Window(_naive(cap["first_packet"]), _naive(cap["last_packet"]))
    shifted = capture.shifted(offset_s)
    out["capture"]["first_packet"], out["capture"]["last_packet"] = _iso(shifted.start), _iso(shifted.end)
    window = Window(shifted.start - timedelta(seconds=margin_s), shifted.end + timedelta(seconds=margin_s))
    out["window"] = {"start": _iso(window.start), "end": _iso(window.end)}
    out["skew"] = analyse_skew(capture, logs, offset_s).__dict__

    # until is exclusive: add a millisecond so an event on the window's last instant is kept.
    page = store.search_events(db, replace(f, job_id=job_id, since=window.start,
                                           until=window.end + timedelta(milliseconds=1)),
                               limit=MAX_LOG_EVENTS, order="asc")
    out["logs"]["items"] = [event_out(e) if event_out else e for e in page.items]
    out["logs"]["total"], out["logs"]["shown"] = page.total or 0, len(page.items)
    return out
