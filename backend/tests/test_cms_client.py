import json
from datetime import datetime

import httpx
import pytest

from app.sources.base import SourceError
from app.sources.cms_client import CmsClient, newest


def test_lists_and_downloads_a_snap(tmp_path):
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/cms/sprsnap/list":
            return httpx.Response(200, json=[{"filename": "b.tar"}, "a.tar", "../evil"])
        assert req.url.path == "/cms/sprsnap/download/b.tar"
        return httpx.Response(200, content=b"TAR")
    c = CmsClient("http://cms", transport=httpx.MockTransport(handler))
    assert c.list_snaps() == ["a.tar", "b.tar"]
    assert c.download("b.tar", tmp_path / "b.tar").read_bytes() == b"TAR"


def _client(handler):
    return CmsClient("http://cms", transport=httpx.MockTransport(handler))


def test_earliest_reads_the_start_date():
    c = _client(lambda req: httpx.Response(200, text="2026-09-28T17:28:19.371364"))
    assert c.earliest() == datetime(2026, 9, 28, 17, 28, 19, 371364)


def test_generate_sends_the_cms_time_format_and_returns_the_snap_name():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["method"], seen["path"], seen["body"] = req.method, req.url.path, json.loads(req.content)
        return httpx.Response(200, text="Sprsnap generation request submitted successfully: "
                                        "SerialUnknown_2026-12-06_2026-12-06_2026-12-06_22-37-54.zip")
    name = _client(handler).generate(datetime(2026, 12, 6, 20, 0), datetime(2026, 12, 6, 20, 5, 0, 123000))
    assert name == "SerialUnknown_2026-12-06_2026-12-06_2026-12-06_22-37-54.zip"
    assert (seen["method"], seen["path"]) == ("POST", "/cms/sprsnap/generate")
    assert seen["body"] == {"startdatetime": "2026-12-06T20:00:00.000", "enddatetime": "2026-12-06T20:05:00.123"}


@pytest.mark.parametrize("text", ["", "ok", "submitted: ../../etc/passwd.zip", "failed: no snap"])
def test_generate_rejects_an_answer_that_does_not_name_a_snap(text):
    with pytest.raises(SourceError):
        _client(lambda req: httpx.Response(200, text=text)).generate(datetime(2026, 12, 6, 20), datetime(2026, 12, 6, 21))


def test_generate_reports_an_http_error_without_the_body():
    with pytest.raises(SourceError) as e:
        _client(lambda req: httpx.Response(500, text="secret internals")).generate(datetime(2026, 12, 6, 20), datetime(2026, 12, 6, 21))
    assert "secret" not in str(e.value)


def test_generate_explains_a_window_the_cms_has_no_logs_for():
    body = {"code": "CMS_1011", "message": "Sprsnap logfile not found", "details": "No log files present in the given period"}
    with pytest.raises(SourceError) as e:
        _client(lambda req: httpx.Response(404, json=body)).generate(datetime(2026, 12, 6, 20), datetime(2026, 12, 6, 21))
    assert "no log files for that window yet" in str(e.value) and "at least 30 minutes ago" in str(e.value)
    assert "CMS_1011" not in str(e.value)        # only our own wording is passed on


def test_a_404_with_another_code_is_the_plain_error():
    with pytest.raises(SourceError) as e:
        _client(lambda req: httpx.Response(404, json={"code": "OTHER", "details": "secret internals"})).generate(
            datetime(2026, 12, 6, 20), datetime(2026, 12, 6, 21))
    assert "did not accept" in str(e.value) and "secret" not in str(e.value)


def test_wait_for_polls_until_the_snap_is_listed():
    lists = [[], [], ["a.zip"]]
    c = _client(lambda req: httpx.Response(200, json=lists.pop(0)))
    sleeps = []
    c.wait_for("a.zip", timeout_s=60, poll_s=5, sleep=sleeps.append)
    assert sleeps == [5, 5]


def test_wait_for_gives_up_with_a_message_that_says_it_may_still_be_building():
    c = _client(lambda req: httpx.Response(200, json=[]))
    with pytest.raises(SourceError, match="may still be building"):
        c.wait_for("a.zip", timeout_s=10, poll_s=5, sleep=lambda _: None)


def test_newest_uses_the_made_at_time_not_the_name_order():
    old_window_made_later = "SerialUnknown_2026-09-01_2026-09-01_2026-12-06_22-37-54.zip"
    new_window_made_earlier = "SerialUnknown_2026-12-05_2026-12-05_2026-12-05_10-00-00.zip"
    assert newest([old_window_made_later, new_window_made_earlier]) == old_window_made_later
    assert newest(["a.tar", "b.tar"]) == "b.tar"
    assert newest([]) is None


def test_delete_calls_the_cms_delete_endpoint():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["method"], seen["path"] = req.method, req.url.path
        return httpx.Response(204)
    _client(handler).delete("a.zip")
    assert seen == {"method": "DELETE", "path": "/cms/sprsnap/delete/a.zip"}


@pytest.mark.parametrize("name", ["", "../x.zip", "a/b.zip", "a\\b.zip"])
def test_delete_refuses_a_path_instead_of_a_file_name(name):
    called = []
    with pytest.raises(SourceError):
        _client(lambda req: called.append(1) or httpx.Response(204)).delete(name)
    assert called == []


def test_delete_reports_an_http_error_without_the_body():
    with pytest.raises(SourceError) as e:
        _client(lambda req: httpx.Response(500, text="secret internals")).delete("a.zip")
    assert "secret" not in str(e.value)


def test_earliest_with_a_zone_is_turned_into_naive_utc():
    c = _client(lambda req: httpx.Response(200, text="2026-09-28T12:28:19-05:00"))
    assert c.earliest() == datetime(2026, 9, 28, 17, 28, 19)
