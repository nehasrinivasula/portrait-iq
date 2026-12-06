"""SCRUM-126: SSH capture stays read-only and enters the normal artifact path."""

import os
import subprocess
from pathlib import Path

import pytest

from app.collectors.base import PluginConfigError, PluginError, ResourceLimits
from app.collectors.firewall import FirewallCollector
from app.config import settings


def collector(tmp_path):
    plugin = FirewallCollector(ResourceLimits(cpu_pct=50, mem_mb=512, max_output_mb=1))
    plugin.configure({})
    plugin.bind_job("job-1", tmp_path / "firewall")
    return plugin


def test_capture_external_zone_as_text(tmp_path, monkeypatch):
    key = tmp_path / "FIREWALL_SSH_KEY"
    key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nfake\n")
    key.chmod(0o440)   # as in the pod: group-readable secret file
    monkeypatch.setattr(settings, "firewall_ssh_identity_file", str(key))
    monkeypatch.setattr(settings, "firewall_ssh_host_key", "ssh-ed25519 AAAAFAKEHOSTKEY")
    seen = {}

    def fake_run(argv, **kwargs):
        copy = argv[argv.index("-i") + 1]
        known = [a for a in argv if a.startswith("UserKnownHostsFile=")][0].split("=", 1)[1]
        seen.update(argv=argv, kwargs=kwargs, copy=copy, mode=os.stat(copy).st_mode & 0o777,
                    key_text=Path(copy).read_text(), known_text=Path(known).read_text())
        return subprocess.CompletedProcess(argv, 0, b"external (active)\n  services: ssh\n", b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    result = collector(tmp_path).run("192.0.2.10")
    argv = seen["argv"]
    assert argv[-6:] == ["gehc@192.0.2.10", "sudo", "-n", "firewall-cmd", "--zone=external", "--list-all"]
    assert "BatchMode=yes" in argv and "StrictHostKeyChecking=yes" in argv and "IdentitiesOnly=yes" in argv
    assert seen["kwargs"]["timeout"] == 30
    # ssh refuses a key others can read: it gets a private copy, which is gone after the run
    assert seen["copy"] != str(key) and seen["mode"] == 0o600
    assert seen["key_text"] == key.read_text()
    assert not os.path.exists(seen["copy"])
    # only the pinned host key is trusted, for the host we are connecting to
    assert seen["known_text"] == "192.0.2.10 ssh-ed25519 AAAAFAKEHOSTKEY\n"
    assert "GlobalKnownHostsFile=/dev/null" in argv
    assert result.artifact_paths == [str(tmp_path / "firewall" / "firewall-info.txt")]
    assert (tmp_path / "firewall" / "firewall-info.txt").read_text() == "external (active)\n  services: ssh\n"


def test_start_says_what_is_missing_instead_of_failing_mid_run(tmp_path, monkeypatch):
    plugin = FirewallCollector(ResourceLimits(cpu_pct=50, mem_mb=512, max_output_mb=1))
    monkeypatch.setattr(settings, "firewall_ssh_identity_file", str(tmp_path / "absent"))
    with pytest.raises(PluginConfigError, match="FIREWALL_SSH_KEY"):
        plugin.configure({})
    key = tmp_path / "k"
    key.write_text("x")
    monkeypatch.setattr(settings, "firewall_ssh_identity_file", str(key))
    monkeypatch.setattr(settings, "firewall_ssh_host_key", None)
    with pytest.raises(PluginConfigError, match="FIREWALL_SSH_HOST_KEY"):
        plugin.configure({})
    monkeypatch.setattr(settings, "firewall_ssh_host_key", "ssh-ed25519 AAAA")
    plugin.configure({})


def test_without_a_configured_key_ssh_uses_its_defaults(tmp_path, monkeypatch):
    # Developer machines: no key setting, the agent / default identities apply.
    monkeypatch.setattr(settings, "firewall_ssh_identity_file", None)
    monkeypatch.setattr(settings, "firewall_ssh_host_key", None)
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: calls.append(argv) or
                        subprocess.CompletedProcess(argv, 0, b"external\n", b""))
    collector(tmp_path).run("192.0.2.10")
    assert "-i" not in calls[0] and not any(a.startswith("UserKnownHostsFile=") for a in calls[0])


@pytest.mark.parametrize("response", [
    subprocess.CompletedProcess([], 255, b"", b"private host detail"),
    subprocess.CompletedProcess([], 0, b"", b""),
    subprocess.CompletedProcess([], 0, b"x" * (1024 * 1024 + 1), b""),
])
def test_failure_does_not_leave_stale_artifact(tmp_path, monkeypatch, response):
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: response)
    plugin = collector(tmp_path)
    plugin.require_output_dir().mkdir()
    artifact = plugin.require_output_dir() / "firewall-info.txt"
    artifact.write_text("old capture")
    with pytest.raises(PluginError) as error:
        plugin.run("192.0.2.10")
    assert "private host detail" not in str(error.value)
    assert not artifact.exists()


@pytest.mark.parametrize("target", ["192.0.2.10", "2001:db8::10", "miniedge.example.local"])
def test_accepts_shared_host_targets(tmp_path, monkeypatch, target):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, b"external\n", b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    collector(tmp_path).run(target)
    assert f"gehc@{target}" in calls[0]


def test_rejects_invalid_host_without_running_ssh(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail("SSH ran"))
    with pytest.raises(PluginError, match="valid IP address or host name"):
        collector(tmp_path).run("host; echo unsafe")
