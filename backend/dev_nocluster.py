"""Run the backend on a laptop with no Kubernetes cluster, for UI work.

    make dev-nocluster          (or: python dev_nocluster.py from backend/)

What is real and what is faked:
  - Real: login, sources, local upload and ingestion, the job state machine,
    the log search API (an empty dev database gets 420 made-up events),
    tshark "import" mode (needs tshark/editcap on PATH or WIRESHARK_BIN_DIR).
  - Faked: the tool-pod runner and, for Kubernetes diagnostics, the cluster API (a
    made-up node, pods and events). A made-up finished run with a capture
    timeline and its own logs (capture clock an hour behind) is added once, for
    the capture + log timeline page. Netshoot "runs" its checks against a stand-in
    that answers instantly, with traceroute failing so the warning path shows.
    Nothing here talks to a cluster or a device.

Never use this on the lab box: the fake runner reports success for checks that
never ran. Login for the UI is printed at startup. Not for production.
"""
import os
import secrets
import tempfile
from pathlib import Path

# Must be set before app.config is imported.
_data = Path(os.environ.get("DEV_DATA_DIR", Path(tempfile.gettempdir()) / "portrait-iq-dev"))
_data.mkdir(parents=True, exist_ok=True)


def _in_dotenv(name: str) -> bool:
    """True if backend/.env sets name. A process env var outranks .env, so
    setting a default here would silently override the engineer's own login."""
    env = Path(__file__).with_name(".env")
    return env.exists() and any(
        line.split("=", 1)[0].strip() == name for line in env.read_text().splitlines() if "=" in line
    )


_own_login = _in_dotenv("DEMO_AUTH_USERNAME") and _in_dotenv("DEMO_AUTH_PASSWORD")
if not _own_login:
    os.environ.setdefault("DEMO_AUTH_USERNAME", "demo")
    os.environ.setdefault("DEMO_AUTH_PASSWORD", "demo-password")
if not _in_dotenv("AUTH_TOKEN_SECRET"):
    os.environ.setdefault("AUTH_TOKEN_SECRET", secrets.token_urlsafe(48))
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_data / 'dev.db'}")
os.environ.setdefault("JOB_OUTPUT_DIR", str(_data / "jobs"))
os.environ.setdefault("UPLOAD_DIR", str(_data / "uploads"))
os.environ.setdefault("STAGING_DIR", str(_data / "staging"))
# Fake pods: live capture costs nothing here, and device discovery uses it.
os.environ.setdefault("TSHARK_LIVE_CAPTURE_ENABLED", "true")
os.environ.setdefault("K8S_DIAGNOSTICS_ENABLED", "true")
os.environ.setdefault("RTI_EXPORT_ENABLED", "true")   # the image-prepare flow, against a fake pod
os.environ["SWEEP_TOOL_PODS_ON_STARTUP"] = "false"   # no cluster to sweep

import time  # noqa: E402

import uvicorn  # noqa: E402

from app.collectors import k8s  # noqa: E402


# Documentation addresses (192.0.2.0/24), in the formats the bench prints.
FAKE_NODE_IP = "192.0.2.3"
FAKE_ARP = """IP address       HW type     Flags       HW address            Mask     Device
192.0.2.100      0x1         0x2         02:00:00:00:00:64     *        eth0
192.0.2.5        0x1         0x2         02:00:00:00:00:05     *        eth0
192.0.2.4        0x1         0x2         02:00:00:00:00:04     *        eth0
"""
FAKE_CONVERSATIONS = """UDP Conversations
192.0.2.100:10535          <-> 192.0.2.3:32013                6 6744 bytes     410 292 kB        416 299 kB
192.0.2.100:9160           <-> 192.0.2.3:32007                2 900 bytes       40 20 kB          42 21 kB
192.0.2.5:10700            <-> 192.0.2.3:32014                3 1000 bytes      90 50 kB          93 51 kB
TCP Conversations
192.0.2.4:51000            <-> 192.0.2.3:443                  5 2 kB            5 3 kB            10 5 kB
"""


class FakePodRunner:
    """Same surface the plugins use (create / wait_running / exec / delete)."""

    DELAY_S = float(os.environ.get("DEV_FAKE_DELAY_S", "0.6"))

    def create(self, **kw):
        time.sleep(self.DELAY_S)

    def wait_running(self, name, timeout_s):
        time.sleep(self.DELAY_S)
        return FAKE_NODE_IP

    def exec(self, name, argv, timeout_s):
        time.sleep(self.DELAY_S / 2)
        # Device discovery: a synthetic ARP table and conversation summary.
        if argv[:2] == ["cat", "/proc/net/arp"]:
            return k8s.ExecResult(0, FAKE_ARP, "")
        if argv[0] == "tshark" and "-r" in argv:
            return k8s.ExecResult(0, FAKE_CONVERSATIONS, "")
        if argv[0] == "traceroute":
            return k8s.ExecResult(1, "", "traceroute: simulated failure (dev_nocluster)")
        return k8s.ExecResult(0, f"{' '.join(argv)}: simulated ok\n", "")

    def delete(self, name, grace_period_seconds=0):
        time.sleep(self.DELAY_S / 2)
        self.IMAGE_PODS.pop(name, None)

    # The RTI tools image export pod (SCRUM-123): kept in the class so it outlives each
    # get_pod_runner() call, and "ready" a few seconds after it is created. No file is written.
    IMAGE_PODS: dict = {}
    IMAGE_READY_AFTER_S = float(os.environ.get("DEV_FAKE_IMAGE_READY_S", "8"))

    def create_manifest(self, *, name, tool, job_id, spec, deadline_s):
        self.IMAGE_PODS[name] = (tool, time.monotonic())

    def _image_state(self, name):
        _tool, born = self.IMAGE_PODS[name]
        ready = time.monotonic() - born >= self.IMAGE_READY_AFTER_S
        return k8s.PodState("Running" if ready else "Pending", ready, None, "2026-12-08T10:00:00")

    def list_tool_pods(self):
        return [k8s.PodInfo(name=n, tool=t, job_id="adhoc", phase=self._image_state(n).phase, created_at="2026-12-08T10:00:00")
                for n, (t, _b) in self.IMAGE_PODS.items()]

    def read_state(self, name):
        return self._image_state(name) if name in self.IMAGE_PODS else None

    def wait_gone(self, name, timeout_s):
        return name not in self.IMAGE_PODS


k8s.get_pod_runner = lambda *_a, **_k: FakePodRunner()   # callers pass a namespace


class FakeCoreApi:
    """A small made-up cluster for Kubernetes diagnostics: one node, a few pods
    (one restarting, one not ready) and some events. Read calls only."""

    def __init__(self):
        from datetime import datetime, timedelta, timezone
        from types import SimpleNamespace as NS
        self._ns, now = NS, datetime.now(timezone.utc)
        self._now, self._ago = now, lambda m: now - timedelta(minutes=m)

    def _list(self, items):
        return self._ns(items=items, metadata=self._ns(_continue=None))

    def _pod(self, ns, name, restarts=0, ready=True, last=None):
        NS = self._ns
        last_state = NS(terminated=NS(reason=last, exit_code=137, finished_at=self._ago(12))) if last else NS(terminated=None)
        return NS(metadata=NS(name=name, namespace=ns, labels={"app": name.rsplit("-", 1)[0]},
                              creation_timestamp=self._ago(600)),
                  spec=NS(node_name="edge-dev", containers=[NS(name="main", image=f"example/{name}:dev",
                                                              resources=NS(requests={"cpu": "100m"}, limits=None))]),
                  status=NS(phase="Running", reason=None, message=None, start_time=self._ago(600),
                            conditions=[NS(type="Ready", status="True" if ready else "False")],
                            container_statuses=[NS(name="main", image=f"example/{name}:dev", ready=ready,
                                                   restart_count=restarts, last_state=last_state,
                                                   state=NS(running=NS(), waiting=None, terminated=None))]))

    def _event(self, ns, obj, reason, minutes, type_="Warning", message="", count=1):
        NS = self._ns
        return NS(metadata=NS(namespace=ns, creation_timestamp=self._ago(minutes)), type=type_, reason=reason,
                  count=count, involved_object=NS(kind="Pod", name=obj), message=message,
                  last_timestamp=self._ago(minutes), event_time=None, first_timestamp=None)

    def list_node(self, **_kw):
        NS = self._ns
        return self._list([NS(
            metadata=NS(name="edge-dev", labels={"node-role.kubernetes.io/control-plane": "true"},
                        creation_timestamp=self._ago(60 * 24 * 40)),
            status=NS(conditions=[NS(type="Ready", status="True", reason="KubeletReady", message="kubelet is ready")],
                      capacity={"cpu": "16", "memory": "64Gi"}, allocatable={"cpu": "15", "memory": "62Gi"},
                      node_info=NS(kubelet_version="v1.34.2+k3s1", os_image="Example Linux",
                                   container_runtime_version="containerd://2.1.5")))])

    def list_namespaced_pod(self, ns, **_kw):
        if ns == "pm":
            return self._list([self._pod(ns, "axonerouter-0", restarts=4, last="OOMKilled"),
                               self._pod(ns, "configservice-0", ready=False),
                               self._pod(ns, "hl7-outbound-0")])
        return self._list([self._pod(ns, "portrait-iq-0")])

    def list_namespaced_event(self, ns, **_kw):
        if ns != "pm":
            return self._list([])
        return self._list([self._event(ns, "axonerouter-0", "BackOff", 3, message="Back-off restarting failed container", count=9),
                           self._event(ns, "configservice-0", "Unhealthy", 1, message="Readiness probe failed: HTTP 503"),
                           self._event(ns, "hl7-outbound-0", "Pulled", 30, type_="Normal", message="Container image already present")])


from app.collectors import k8s_diagnostics  # noqa: E402
k8s_diagnostics.get_core_api = FakeCoreApi

def _seed_sample_events() -> None:
    """Synthetic events, only into an empty dev database, so the log page has
    something to filter. Made-up text, never real log content."""
    from datetime import datetime, timedelta

    from app.db import SessionLocal, init_db
    from app.models import NormalizedEvent

    init_db()
    with SessionLocal() as db:
        if db.query(NormalizedEvent).first() is not None:
            return
        levels = ["INFO", "INFO", "INFO", "DEBUG", "WARN", "ERROR"]
        devices = ["viewer-01", "hub-01", "server-01"]
        processes = ["vitals-svc", "alarm-svc", "gateway", "kubelet"]
        messages = [
            "Heartbeat received from device", "Configuration reloaded",
            "Connection to gateway timed out after 30s", "Alarm limits updated for bed assignment",
            "Retrying upload of waveform batch (attempt 2)", "Certificate expires in 12 days",
        ]
        now = datetime.utcnow().replace(microsecond=0)
        db.add_all(
            NormalizedEvent(
                timestamp=now - timedelta(seconds=97 * i), device_id=devices[i % 3],
                source="kubernetes" if i % 5 == 0 else "portrait", source_file="dev-sample.csv", source_line=i + 1,
                category="PerfData" if i % 3 == 0 else "General", severity=levels[(i * 7) % 6],
                process=processes[i % 4], message=f"{messages[(i * 3) % 6]} (#{i + 1})",
            )
            for i in range(420)
        )
        db.commit()


DEMO_JOB = "dev-timeline-demo"


def _seed_timeline_demo() -> None:
    """A finished run with a capture timeline and its own logs, so the capture + log timeline page has
    something to show without tshark or a cluster. The capture's clock is an hour behind the logs, so the
    clock-skew warning and its suggested offset show. Made-up addresses (192.0.2.0/24) and text only."""
    import json
    from datetime import datetime, timedelta, timezone

    from app.collectors import capture_timeline as ct
    from app.db import SessionLocal
    from app.models import Job, NormalizedEvent
    from app.orchestrator.jobs import _record, job_output_dir

    with SessionLocal() as db:
        if db.get(Job, DEMO_JOB) is not None:
            return
        start = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=15)
        e0 = start.timestamp() - 3600          # the capture host's clock, an hour behind
        dds = 7400 + 250 * 12
        packets, n = [], 0

        def add(s, src, dst, proto, sport, dport, reset=False):
            nonlocal n
            n += 1
            packets.append(ct.Packet(n, e0 + s, src, dst, sport, dport, proto, reset))

        for i in range(0, 120):                                  # DDS from the source pod, quiet 50-68 s
            if not 50 <= i < 68:
                add(i + 0.2, "192.0.2.20", "239.255.0.1", "udp", 40000, dds)
        for i in range(0, 120, 2):
            add(i + 0.5, "192.0.2.4", "192.0.2.3", "tcp", 51000, 443)
        retrans = set()
        for s in (52.0, 52.4, 53.1, 54.0):                        # retransmits while DDS is quiet
            add(s, "192.0.2.4", "192.0.2.3", "tcp", 51000, 443)
            retrans.add(n)
        add(58.0, "192.0.2.3", "192.0.2.4", "tcp", 443, 51000, reset=True)

        folder = job_output_dir(DEMO_JOB) / "tshark"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "timeline.json").write_text(json.dumps(ct.build(packets, retrans), indent=1))
        (folder / "summary.txt").write_text("Made-up capture summary (dev_nocluster)\n")

        db.add(Job(id=DEMO_JOB, status="done", tools=json.dumps(["tshark"]), requested_by="dev",
                   finished_at=datetime.utcnow()))
        lines = [(5, "INFO", "Heartbeat received from device"), (30, "INFO", "Configuration reloaded"),
                 (49, "WARN", "No samples from source pod for 1s"), (55, "ERROR", "Connection to gateway timed out after 5s"),
                 (58, "WARN", "Gateway connection reset, reconnecting"), (69, "INFO", "Samples from source pod resumed"),
                 (100, "INFO", "Heartbeat received from device")]
        naive = start.replace(tzinfo=None)
        db.add_all(NormalizedEvent(job_id=DEMO_JOB, timestamp=naive + timedelta(seconds=s), device_id="hub-01",
                                   source="portrait", source_file="dev-timeline.csv", source_line=i + 1,
                                   category="General", severity=sev, process="gateway", message=msg)
                   for i, (s, sev, msg) in enumerate(lines))
        db.commit()
        _record(DEMO_JOB, [], {"tool": "tshark", "summary": f"{len(packets)} packets imported, headers only (made up)",
                               "warnings": [], "artifact_paths": [str(folder / "summary.txt"), str(folder / "timeline.json")]})


if __name__ == "__main__":
    from app.main import app

    _seed_sample_events()
    _seed_timeline_demo()

    print(f"\nPortrait IQ backend, NO CLUSTER (fake tool pods). Data in {_data}")
    if _own_login:
        print("Sign in with the DEMO_AUTH_USERNAME / DEMO_AUTH_PASSWORD from backend/.env\n")
    else:
        print(f"No login in backend/.env; sign in with {os.environ['DEMO_AUTH_USERNAME']} / {os.environ['DEMO_AUTH_PASSWORD']}\n")
    print(f"Capture + log timeline demo: /jobs/{DEMO_JOB}/timeline\n")
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("PORT", "8000")), access_log=False)
