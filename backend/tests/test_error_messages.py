"""Error wording: a "not found" says why and what to do, a switched-off feature says who to ask."""
import ast
from pathlib import Path

import pytest

from app import messages
from app.collectors.base import PluginConfigError

APP = Path(__file__).resolve().parents[1] / "app"


def test_not_found_messages_say_the_data_goes_when_the_session_ends_and_what_to_do():
    for text in (messages.RUN_GONE, messages.EXPORT_GONE, messages.TASK_GONE, messages.LOGS_GONE):
        assert "sign out" in text and "session times out" in text
    assert "again" in messages.UPLOAD_GONE and "again" in messages.DEVICE_GONE
    assert all(not t.islower() for t in (messages.RUN_GONE, messages.EXPORT_GONE))


def test_no_route_answers_404_with_a_bare_not_found():
    """Use the shared wording in app/messages.py instead of "job not found" and the like."""
    bad = []
    for path in APP.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == "HTTPException":
                detail = node.args[1] if len(node.args) > 1 else next((k.value for k in node.keywords if k.arg == "detail"), None)
                if isinstance(detail, ast.Constant) and isinstance(detail.value, str) and detail.value.lower().rstrip(".").endswith("not found"):
                    bad.append(f"{path.relative_to(APP)}:{node.lineno} {detail.value!r}")
    assert bad == []


@pytest.mark.parametrize("make", [
    lambda s: __import__("app.collectors.k8s_diagnostics", fromlist=["x"]).KubernetesCollector(
        __import__("app.collectors.base", fromlist=["x"]).ResourceLimits(cpu_pct=25, mem_mb=256, max_output_mb=64)).configure({}),
])
def test_a_feature_that_is_off_says_who_to_ask_and_that_the_rest_still_works(make, monkeypatch):
    monkeypatch.setattr("app.config.settings.k8s_diagnostics_enabled", False)
    with pytest.raises(PluginConfigError) as e:
        make(None)
    text = str(e.value)
    assert "K8S_DIAGNOSTICS_ENABLED" in text and "Ask whoever looks after Portrait IQ" in text and "still work" in text


def test_pod_and_viewer_failures_end_with_something_to_do(monkeypatch):
    src = (APP / "collectors" / "k8s.py").read_text() + (APP / "viewer" / "tsdb_viewer.py").read_text()
    reasons = [n.value for n in ast.walk(ast.parse(src)) if isinstance(n, ast.keyword) and n.arg == "safe_reason"
               and isinstance(n.value, ast.Constant)]
    assert reasons
    for r in reasons:
        assert any(w in r.value.lower() for w in ("again", "wait", "try", "can remove it")), r.value


def test_ingestion_failures_say_what_is_wrong_in_words_and_what_to_do(tmp_path):
    from app.ingestion.parsers.base import describe_rejects
    from collections import Counter
    text = describe_rejects(Counter({"bad_timestamp": 12, "wrong_field_count": 3, "something_new": 1}))
    assert "a time that could not be read (12 rows)" in text and "the wrong number of columns (3 rows)" in text
    assert "something new (1 row)" in text and "_" not in text
    assert describe_rejects(Counter()) == ""


def test_an_unreadable_file_message_says_what_is_supported():
    from app.ingestion.registry import unrecognised_message
    m = unrecognised_message("x.bin")
    assert m.startswith("x.bin:") and "Portrait log export CSV" in m and "choose a different one" in m


def test_tool_option_errors_use_the_label_on_the_page_and_keep_the_field_name():
    from app.collectors.base import ResourceLimits
    from app.collectors.netshoot import NetshootCollector
    from app.collectors.tshark import TsharkCollector
    limits = ResourceLimits(cpu_pct=25, mem_mb=256, max_output_mb=64)
    with pytest.raises(PluginConfigError) as e:
        NetshootCollector(limits).configure({"check_interval_seconds": 999})
    assert "Network check interval (check_interval_seconds)" in str(e.value)
    t = TsharkCollector(limits)
    with pytest.raises(PluginConfigError) as e:
        t.configure({"mode": "import", "upload_id": "nope"})
    assert "upload_id" in str(e.value)
