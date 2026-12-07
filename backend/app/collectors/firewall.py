"""Read the target node's external-zone firewalld rules over SSH (SCRUM-126)."""

import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from app.collectors.base import Collector, CollectorResult, PluginConfigError, PluginError
from app.collectors.netshoot import is_host
from app.config import settings


class FirewallCollector(Collector):
    name = "firewall"
    display_name = "Firewall settings"
    description = "Captures the target node's external-zone firewalld rules as a text file."

    def configure(self, options: dict[str, Any]) -> None:
        super().configure(options)
        # Fail at start with a plain reason, not mid-run with a generic SSH error.
        key = settings.firewall_ssh_identity_file
        if key and not os.access(key, os.R_OK):
            raise PluginConfigError(
                "Firewall settings can't run: the SSH key (FIREWALL_SSH_IDENTITY_FILE) can't be read. "
                "Add FIREWALL_SSH_KEY to the secrets folder and run make secrets.")
        if key and not settings.firewall_ssh_host_key:
            raise PluginConfigError(
                "Firewall settings can't run: FIREWALL_SSH_HOST_KEY is not set. Put the node's SSH "
                "host key in deploy/lab.mk so the connection can be verified.")

    def run(self, target_ip: str) -> CollectorResult:
        if not is_host(target_ip):
            raise PluginError("Firewall settings require a valid IP address or host name.")

        out_dir = self.require_output_dir()
        out_dir.mkdir(parents=True, exist_ok=True)
        artifact = out_dir / "firewall-info.txt"
        artifact.unlink(missing_ok=True)  # A retry must never export an older capture.
        # A private scratch dir holds the key copy and known_hosts for this one run.
        # Mounted secret files are group-readable and ssh refuses such a key, so the
        # key is copied to a 0600 file here; the dir is removed afterwards.
        with tempfile.TemporaryDirectory(prefix="fw-ssh-") as scratch:
            argv = self._ssh_argv(Path(scratch), target_ip)
            argv += [f"gehc@{target_ip}", "sudo", "-n", "firewall-cmd", "--zone=external", "--list-all"]
            result = self._run_ssh(argv)
        if result.returncode != 0:
            # SSH and sudo output may contain host details; never put it in results.json.
            raise PluginError("Firewall settings could not be collected over SSH.")
        if not result.stdout.strip():
            raise PluginError("Firewall command returned no settings.")
        if len(result.stdout) > self.limits.max_output_mb * 1024 * 1024:
            raise PluginError("Firewall settings exceeded the configured output limit.")
        try:
            text = result.stdout.decode("utf-8")
        except UnicodeDecodeError:
            raise PluginError("Firewall command returned non-text output.") from None
        artifact.write_text(text, encoding="utf-8")
        return CollectorResult(
            tool=self.name,
            artifact_paths=[str(artifact)],
            summary="External-zone firewall settings captured.",
        )

    def _ssh_argv(self, scratch: Path, target_ip: str) -> list[str]:
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                "-o", "ConnectTimeout=10"]
        key = settings.firewall_ssh_identity_file
        if key:
            try:
                copy = scratch / "id"
                fd = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as out:
                    out.write(Path(key).read_bytes())
            except OSError:
                raise PluginError("Firewall SSH key could not be read.",
                                  safe_reason="Firewall settings could not be collected over SSH. Check that the node is reachable and the firewall SSH key is set up, then run it again.") from None
            argv += ["-i", str(copy), "-o", "IdentitiesOnly=yes"]
        if settings.firewall_ssh_host_key:
            known = scratch / "known_hosts"
            known.write_text(f"{target_ip} {settings.firewall_ssh_host_key.strip()}\n", encoding="utf-8")
            argv += ["-o", f"UserKnownHostsFile={known}", "-o", "GlobalKnownHostsFile=/dev/null"]
        return argv

    @staticmethod
    def _run_ssh(argv: list[str]) -> "subprocess.CompletedProcess[bytes]":
        try:
            return subprocess.run(argv, capture_output=True, timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise PluginError(
                f"Firewall SSH command failed ({type(exc).__name__}).",
                safe_reason="Firewall settings could not be collected over SSH. Check that the node is reachable and the firewall SSH key is set up, then run it again.",
            ) from None

    def cleanup(self) -> None:
        """The read-only SSH command leaves no managed resources behind."""
