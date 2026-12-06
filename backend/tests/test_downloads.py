"""The RTI tools image is only downloadable with a ticket from a signed-in, unlocked session (SCRUM-123 review)."""
import re
import secrets
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.orm import sessionmaker

from app import auth, downloads
from app.config import settings
from app.db import get_db
from app.main import app

FILE = "/downloads/rti-tools.tar"


@pytest.fixture()
def env(engine, monkeypatch):
    creds = {"username": f"demo-{secrets.token_hex(4)}", "password": secrets.token_urlsafe(24)}
    monkeypatch.setattr(settings, "demo_auth_username", creds["username"])
    monkeypatch.setattr(settings, "demo_auth_password", SecretStr(creds["password"]))
    monkeypatch.setattr(settings, "auth_token_secret", SecretStr(secrets.token_urlsafe(32)))
    monkeypatch.setattr(settings, "auth_token_ttl_seconds", 3600)
    Session = sessionmaker(bind=engine)

    def override_db():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_db
    client = TestClient(app)
    token = client.post("/api/auth/login", json=creds).json()["access_token"]
    yield client, {"Authorization": f"Bearer {token}"}
    app.dependency_overrides.pop(get_db, None)


def _verify(client, uri):
    return client.get("/api/downloads/verify", headers={"X-Original-URI": uri}).status_code


def _ticket_url(client, h) -> str:
    r = client.post("/api/downloads/rti-tools/ticket", headers=h)
    assert r.status_code == 200
    return r.json()["url"]


def test_ticket_needs_a_signed_in_user(env):
    client, _ = env
    assert client.post("/api/downloads/rti-tools/ticket").status_code == 401


def test_unknown_file_has_no_ticket(env):
    client, h = env
    assert client.post("/api/downloads/other/ticket", headers=h).status_code == 404


def test_download_without_a_ticket_is_denied(env):
    client, _ = env
    assert _verify(client, FILE) == 403
    assert _verify(client, FILE + "?t=") == 403
    assert _verify(client, FILE + "?t=garbage") == 403
    assert client.get("/api/downloads/verify").status_code == 403    # no original URI at all


def test_a_ticket_lets_the_download_through(env):
    client, h = env
    url = _ticket_url(client, h)
    assert url.startswith(FILE + "?t=")
    assert _verify(client, url) == 204


def test_a_tampered_or_foreign_ticket_is_denied(env):
    client, h = env
    url = _ticket_url(client, h)
    ver, payload, sig = url.split("?t=")[1].split(".")
    assert _verify(client, f"{FILE}?t={ver}.{payload}.{sig[:-2]}xx") == 403
    other = downloads.make_ticket("something-else", auth.User(id="u", name="u", session_id="s"))
    assert _verify(client, f"{FILE}?t={other}") == 403
    # a ticket is for one file only
    assert _verify(client, url.replace("rti-tools.tar", "other.tar")) == 403


def test_an_expired_ticket_is_denied(env, monkeypatch):
    client, h = env
    url = _ticket_url(client, h)
    real = downloads.time.time
    monkeypatch.setattr(downloads.time, "time", lambda: real() + downloads.TICKET_TTL_SECONDS + 5)
    assert _verify(client, url) == 403


def test_a_ticket_dies_with_the_login_session(env):
    client, h = env
    url = _ticket_url(client, h)
    assert client.post("/api/auth/logout", headers=h).status_code == 204
    assert _verify(client, url) == 403


def test_nginx_checks_every_request_for_the_image_and_serves_nothing_else():
    conf = Path(__file__).resolve().parents[2].joinpath("frontend/nginx.conf").read_text()
    block = re.search(r"location = /downloads/rti-tools\.tar \{(.*?)\n    \}", conf, re.S).group(1)
    assert "auth_request /_download_auth;" in block
    assert "alias /srv/downloads/rti-tools.tar;" in block      # the one file; no directory is served
    assert re.search(r"location = /_download_auth \{[^}]*internal;[^}]*api/downloads/verify", conf, re.S)
    assert re.search(r"location /downloads/ \{ return 404; \}", conf)
    assert "autoindex" not in conf
