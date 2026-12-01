"""SCRUM-112: the offline audit catches external assets and runtime calls."""
import importlib.util
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "scripts" / "offline-audit.py"
spec = importlib.util.spec_from_file_location("offline_audit", SCRIPT)
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)


def test_bundled_assets_allow_relative_paths_and_data_urls(tmp_path):
    (tmp_path / "index.html").write_text(
        '<link href="/assets/app.css" rel="stylesheet"><script src="/assets/app.js"></script>'
    )
    (tmp_path / "app.css").write_text('body { background: url("data:image/svg+xml,abc"); }')
    assert audit.asset_violations(tmp_path) == []


def test_bundled_assets_reject_cdn_and_css_import(tmp_path):
    (tmp_path / "index.html").write_text('<script src="https://cdn.example.test/app.js"></script>')
    (tmp_path / "app.css").write_text('@import "//fonts.example.test/font.css";')
    bad = audit.asset_violations(tmp_path)
    assert len(bad) == 2
    assert any("cdn.example.test" in item for item in bad)
    assert any("fonts.example.test" in item for item in bad)


def test_runtime_audit_allows_only_internal_hosts(tmp_path):
    import json

    urls = [
        "http://192.168.0.3:30080/api/logs?token=private",
        "http://axone-log-export-tcp.pm.svc.cluster.local:9200/getAllDeviceLogsInCSV",
        "https://cdn.example.test/app.js",
    ]
    har = tmp_path / "network.har"
    har.write_text(json.dumps({"log": {"entries": [{"request": {"url": url}} for url in urls]}}))
    seen, bad = audit.har_violations(har, set())
    assert sum(seen.values()) == 3
    assert bad == {"cdn.example.test": 1}


def test_runtime_audit_accepts_approved_internal_dns_only(tmp_path):
    import json

    har = tmp_path / "network.har"
    har.write_text(json.dumps({"log": {"entries": [
        {"request": {"url": "https://miniedge.hospital.internal/api/logs"}},
        {"request": {"url": "https://public.example.test/"}},
    ]}}))
    _, bad = audit.har_violations(har, {"miniedge.hospital.internal"})
    assert bad == {"public.example.test": 1}


def test_missing_build_fails_closed(tmp_path):
    import pytest

    with pytest.raises(ValueError, match="built frontend not found"):
        audit.asset_violations(tmp_path)


def test_offline_build_sources_require_internal_mirrors_and_registry():
    assert audit.source_violations(
        "registry.lab.local:5000", "registry.lab.local:5000/ubuntu:22.04",
        "http://apt.lab.local/ubuntu", "http://pypi.lab.local/simple",
        "registry.lab.local:5000/netshoot:v0.13", set(),
    ) == []
    bad = audit.source_violations(
        "docker.io", "ubuntu:22.04", "https://archive.ubuntu.com/ubuntu",
        "https://user:password@pypi.org/simple", "nicolaka/netshoot:v0.13", set(),
    )
    assert len(bad) == 5
    assert all("password" not in item for item in bad)
