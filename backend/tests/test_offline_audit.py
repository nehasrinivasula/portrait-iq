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


def test_bundled_assets_scan_js_inline_code_forms_and_redirects(tmp_path):
    (tmp_path / "index.html").write_text(
        '<a href="https://docs.example.test/help">Help</a>'
        '<form action="https://forms.example.test/send"></form>'
        '<meta http-equiv="refresh" content="0; url=https://redirect.example.test/">'
        '<style>@import url(https://fonts.example.test/a.css)</style>'
        '<script>fetch("https://inline.example.test/api")</script>'
    )
    (tmp_path / "app.js").write_text('fetch("https://runtime.example.test/api")')
    bad = audit.asset_violations(tmp_path)
    assert len(bad) == 5
    assert all("docs.example.test" not in item for item in bad)
    assert all("/send" not in item for item in bad)  # no URL path or query output
    assert {item.split(": ")[1] for item in bad} == {
        "forms.example.test", "redirect.example.test", "fonts.example.test",
        "inline.example.test", "runtime.example.test",
    }


def test_bundled_assets_scan_other_literal_network_calls(tmp_path):
    (tmp_path / "index.html").write_text("<main></main>")
    (tmp_path / "app.js").write_text(
        'xhr.open("GET", "https://dynamic.example.test/x");'
        'new Worker(`https://worker.example.test/w.js`);'
        'axios.get("https://api.example.test/v1");'
        'import "https://module.example.test/mod.js";'
    )
    bad = audit.asset_violations(tmp_path)
    assert {item.split(": ")[1] for item in bad} == {
        "dynamic.example.test", "worker.example.test", "api.example.test", "module.example.test",
    }


def test_template_path_still_reports_fixed_external_host(tmp_path):
    (tmp_path / "index.html").write_text("<main></main>")
    (tmp_path / "app.js").write_text(
        'fetch(`https://cdn.example.test/${version}.js`);'
        'fetch(`https://${internalHost}/api`);'
        'fetch(`http://[${ipv6}]/api`);'
    )
    assert audit.asset_violations(tmp_path) == ["app.js: cdn.example.test"]


def test_template_suffix_cannot_hide_fixed_public_host_prefix(tmp_path):
    (tmp_path / "index.html").write_text("<main></main>")
    (tmp_path / "app.js").write_text('fetch(`https://cdn.evil.test${region}.net/x`);')
    assert audit.asset_violations(tmp_path) == ["app.js: cdn.evil.test"]


def test_json_and_webmanifest_references_are_audited(tmp_path):
    (tmp_path / "index.html").write_text("<main></main>")
    (tmp_path / "config.json").write_text('{"api": {"url": "https://api.example.test/v1"}}')
    (tmp_path / "site.webmanifest").write_text('{"icons": [{"src": "https://cdn.example.test/icon.png"}]}')
    assert set(audit.asset_violations(tmp_path)) == {
        "config.json: api.example.test", "site.webmanifest: cdn.example.test",
    }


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


def test_runtime_audit_accepts_internal_websocket_and_local_urls(tmp_path):
    import json

    har = tmp_path / "network.har"
    har.write_text(json.dumps({"log": {"entries": [
        {"request": {"url": "wss://miniedge.svc.cluster.local/ws"}},
        {"request": {"url": "data:text/plain,hello"}},
        {"request": {"url": "blob:http://localhost/abc"}},
        {"request": {"url": "chrome-extension://example/panel.html"}},
        {"request": {"url": "file:///tmp/local.html"}},
        {"request": {"url": "wss://public.example.test/ws"}},
    ]}}))
    seen, bad = audit.har_violations(har, set())
    assert sum(seen.values()) == 2
    assert bad == {"public.example.test": 1}


def test_host_policy_requires_explicit_approval_for_other_local_names():
    assert audit.is_internal("axone.pm.svc.cluster.local", set())
    assert audit.is_internal("api.localhost", set())
    assert not audit.is_internal("telemetry.evil.local", set())
    assert not audit.is_internal("exfil.svc", set())
    assert audit.is_internal("registry.lab.local", {"registry.lab.local"})


def test_runtime_audit_skips_malformed_entries_but_requires_valid_requests(tmp_path):
    import json
    import pytest

    har = tmp_path / "network.har"
    malformed = [{}, {"request": {}}, {"request": {"url": None}}, None]
    har.write_text(json.dumps({"log": {"entries": malformed + [
        {"request": {"url": "http://api.localhost/logs"}},
        {"request": {"url": "https://telemetry.evil.local/collect"}},
    ]}}))
    seen, bad = audit.har_violations(har, set())
    assert sum(seen.values()) == 2
    assert bad == {"telemetry.evil.local": 1}

    har.write_text(json.dumps({"log": {"entries": malformed}}))
    with pytest.raises(ValueError, match="no auditable requests"):
        audit.har_violations(har, set())


def test_empty_har_fails_instead_of_claiming_runtime_passed(tmp_path):
    import json
    import pytest

    har = tmp_path / "network.har"
    har.write_text(json.dumps({"log": {"entries": []}}))
    with pytest.raises(ValueError, match="no requests"):
        audit.har_violations(har, set())


def test_missing_build_fails_closed(tmp_path):
    import pytest

    with pytest.raises(ValueError, match="built frontend not found"):
        audit.asset_violations(tmp_path)


def test_offline_build_sources_require_internal_mirrors_and_registry():
    assert audit.source_violations(
        "registry.lab.local:5000", "registry.lab.local:5000/ubuntu:22.04",
        "http://apt.lab.local/ubuntu", "http://pypi.lab.local/simple",
        "registry.lab.local:5000/netshoot:v0.13",
        {"registry.lab.local", "apt.lab.local", "pypi.lab.local"},
    ) == []
    bad = audit.source_violations(
        "docker.io", "ubuntu:22.04", "https://archive.ubuntu.com/ubuntu",
        "https://user:password@pypi.org/simple", "nicolaka/netshoot:v0.13", set(),
    )
    assert len(bad) == 5
    assert all("password" not in item for item in bad)


def test_additional_images_and_npm_registry_are_internal():
    assert audit.image_source_violations(
        "registry.lab.local:5000",
        ["registry.lab.local:5000/node:22-alpine", "registry.lab.local:5000/nginx:1.27.3-alpine"],
        "http://npm.lab.local/", {"registry.lab.local", "npm.lab.local"},
    ) == []
    bad = audit.image_source_violations(
        "registry.lab.local:5000", ["docker.io/node:22-alpine"],
        "https://registry.npmjs.org/", {"registry.lab.local"},
    )
    assert len(bad) == 2
