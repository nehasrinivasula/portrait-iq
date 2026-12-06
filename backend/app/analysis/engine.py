"""
Runs every rule in rules.RULES over a collection's normalized events and writes one Signal per rule
that matched at least once, with the evidence for it: how many events, when first and last, which
devices, and the earliest and latest matching events (signal_evidence).

One pass over the events in id order, in batches, so a collection of hundreds of thousands of rows is
never held in memory, and every event is offered to every rule: an event may support more than one
finding. Running it again replaces the collection's earlier signals instead of adding duplicates.
"""
import json
from datetime import datetime, timedelta
from typing import Iterable, Optional

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.analysis.rules import RULES
from app.analysis.scan import EventRow, scan
from app.knowledge.lookup import lookup_signal
from app.models import NormalizedEvent as E
from app.models import AnalysisRun, Signal, SignalEvidence

BATCH = 5000
TOP_DEVICES = 10

# One run per collection at a time. Two runs at once (an acquisition finishing while someone clicks Run)
# would each delete "the old findings" and each add new ones, leaving the collection with both sets.
# The manual run (API process) and the automatic one (the acquisition worker is a separate process --
# see app/tasks/launcher.py) can collide, so the guard lives in the shared database, not in memory.
# A 'running' row older than this is treated as stale and reclaimed, so a killed run cannot wedge the
# collection forever (a clean failure already records "failed" and releases it).
_STALE_RUN = timedelta(minutes=15)


class AnalysisInProgress(Exception):
    """Another run already holds this collection. run_analysis raises it when it cannot claim the
    collection; callers skip (the background worker and the job pipeline) or surface a 409 (the manual
    POST /jobs/{id}/findings/run)."""


def _claim(db: Session, job_id: str) -> bool:
    """Atomically mark this collection's analysis 'running', but only if no fresh run already holds it.
    Returns True when this caller won the claim. The compare-and-set is a single UPDATE (plus an INSERT
    for a never-analysed collection), so two processes cannot both win: the database serialises the
    write, and the loser sees the row already 'running'."""
    now = datetime.utcnow()
    stale_before = now - _STALE_RUN
    won = db.query(AnalysisRun).filter(
        AnalysisRun.job_id == job_id,
        or_(AnalysisRun.status != "running", AnalysisRun.ran_at < stale_before),
    ).update(
        {"status": "running", "ran_at": now, "events_scanned": None, "error": None},
        synchronize_session=False,
    )
    if won:
        db.commit()
        return True
    # No row changed: either a fresh 'running' row holds it, or the collection has no row yet.
    if db.query(AnalysisRun.job_id).filter(AnalysisRun.job_id == job_id).first() is not None:
        db.rollback()
        return False
    try:
        db.add(AnalysisRun(job_id=job_id, status="running", ran_at=now, events_scanned=None, error=None))
        db.commit()
        return True
    except IntegrityError:          # another process inserted the first row between our check and insert
        db.rollback()
        return False


def iter_events(db: Session, job_id: str, batch: Optional[int] = None) -> Iterable[EventRow]:
    """The collection's events in id order, a batch at a time. Only the columns the rules read."""
    batch = batch or BATCH
    last_id = 0
    while True:
        rows = db.execute(
            select(E.id, E.timestamp, E.device_id, E.severity, E.message)
            .where(E.job_id == job_id, E.id > last_id).order_by(E.id).limit(batch)
        ).all()
        if not rows:
            return
        for r in rows:
            yield EventRow(r.id, r.timestamp, r.device_id, r.severity, r.message or "")
        last_id = rows[-1].id


def run_analysis(db: Session, job_id: str, rules: tuple = RULES) -> list[Signal]:
    """Run the rules over the collection and replace its findings. One run at a time per collection,
    across processes: raises AnalysisInProgress if another run already holds it. Claiming the collection
    also records it as "running", so the UI shows "analysing...", and a failure records "failed"."""
    if not _claim(db, job_id):
        raise AnalysisInProgress(job_id)
    try:
        return _run_locked(db, job_id, rules)
    except Exception as e:
        db.rollback()
        db.merge(AnalysisRun(job_id=job_id, status="failed", ran_at=datetime.utcnow(),
                             events_scanned=None, error=type(e).__name__))
        db.commit()
        raise


def _counted(rows: Iterable[EventRow], counter: list) -> Iterable[EventRow]:
    for row in rows:
        counter[0] += 1
        yield row


def _run_locked(db: Session, job_id: str, rules: tuple) -> list[Signal]:
    scanned = [0]
    found = scan(_counted(iter_events(db, job_id), scanned), rules)

    # Replace, don't append: running twice must not double every finding. Delete every current signal
    # for this collection by job_id (not a list read earlier in this call) so the clear covers whatever
    # is actually there -- a run can never leave a doubled set behind.
    sig_ids = select(Signal.id).where(Signal.job_id == job_id)
    db.query(SignalEvidence).filter(SignalEvidence.signal_id.in_(sig_ids)).delete(synchronize_session=False)
    db.query(Signal).filter(Signal.job_id == job_id).delete(synchronize_session=False)

    signals: list[Signal] = []
    for rule in rules:
        acc = found.get(rule.id)
        if acc is None:
            continue
        evidence = acc.evidence()
        top = acc.devices.most_common(TOP_DEVICES)
        signal = Signal(
            job_id=job_id,
            rule_id=rule.id,
            title=rule.title_template.format(n=acc.count),
            severity=rule.severity,
            count=acc.count,
            status="unconfirmed",
            actions_json=json.dumps(list(rule.draft_actions)),
            first_seen=evidence[0][0] if evidence else None,
            last_seen=evidence[-1][0] if evidence else None,
            devices_json=json.dumps({"total": len(acc.devices), "top": [[d, n] for d, n in top]}),
        )
        # Ask the knowledge layer if it has a real manual match. Today this always comes back
        # unconfirmed - see knowledge/lookup.py - but the call site is here so wiring in real
        # manuals later is a one-file change.
        match = lookup_signal(rule.id)
        signal.status = match.status
        signal.manual_ref = match.manual_ref
        if match.actions:
            signal.actions_json = json.dumps(match.actions)
        db.add(signal)
        db.flush()                                    # gives the signal its id
        db.add_all(SignalEvidence(signal_id=signal.id, event_id=eid, rank=i) for i, (_, eid) in enumerate(evidence))
        signals.append(signal)

    db.merge(AnalysisRun(job_id=job_id, status="ok", ran_at=datetime.utcnow(), events_scanned=scanned[0], error=None))
    db.commit()
    return signals
