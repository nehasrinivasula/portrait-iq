"""The list of runs the Grafana viewer can open (SCRUM-131): only finished TSDB exports, newest first."""
import json
from datetime import datetime, timedelta

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import User, get_current_user
from app.config import settings
from app.db import Base, get_db
from app.main import app
from app.models import Job


@pytest.fixture
def env(monkeypatch, tmp_path):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def override_db():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: User(id="eng", name="Eng", session_id="s")
    monkeypatch.setattr("app.auth.is_locked", lambda *_: False)
    seed = Session()
    yield TestClient(app), seed
    seed.close()
    app.dependency_overrides.clear()


def _job(db, job_id, results, minutes_ago):
    db.add(Job(id=job_id, status="done", created_at=datetime.utcnow() - timedelta(minutes=minutes_ago)))
    db.commit()
    if results is not None:
        d = f"{settings.job_output_dir}/{job_id}"
        import os
        os.makedirs(d, exist_ok=True)
        open(f"{d}/results.json", "w").write(json.dumps(results))


def test_lists_only_finished_tsdb_exports_newest_first(env):
    client, db = env
    ok = {"tool": "prometheus_tsdb", "summary": "30 days", "warnings": [], "artifact_paths": []}
    _job(db, "old", [ok], 30)
    _job(db, "new", [ok], 5)
    _job(db, "failed", [{"tool": "prometheus_tsdb", "error": "boom"}], 10)
    _job(db, "other", [{"tool": "netshoot", "summary": "x", "warnings": [], "artifact_paths": []}], 8)
    _job(db, "noresults", None, 2)
    res = client.get("/api/tsdb-viewer/exports")
    assert res.status_code == 200
    assert [r["job_id"] for r in res.json()] == ["new", "old"]
    assert res.json()[0]["summary"] == "30 days"
