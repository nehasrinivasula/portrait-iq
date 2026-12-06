"""
Capture events for the capture + log timeline (tshark plugin, timeline page).

Reads only packet header fields from the stored capture with `tshark -T fields`:
time, addresses, ports and two TCP flags. Payload is never read or stored. Turns
them into a short list of events an engineer can line up with log events:

  first_packet / last_packet   the capture's span (capture host's clock)
  retransmits                  TCP retransmissions, grouped per conversation into bursts
  reset                        TCP resets, grouped the same way
  dds_start / dds_stop         RTPS (DDS/UMF) traffic from one host on one domain starts or stops
  dds_gap                      that traffic goes quiet for GAP_S seconds or more, then resumes

plus packet-rate buckets for drawing the lane. DDS traffic is recognised by port, as
the capture filter presets do (collectors/rti.rtps_port_range), so the result does
not depend on tshark's RTPS dissector or on the payload.

The output (timeline.json) holds IP addresses and ports, which are equipment
identifiers, and nothing else from the packets.
"""
import json
import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from app.collectors.rti import rtps_port_range

VERSION = 1
MAX_PACKETS = 2_000_000     # rows read; a headers-only capture under the job limit is far smaller
MAX_EVENTS = 2000
MAX_BUCKETS = 1800
BURST_S = 2.0               # retransmits or resets this close together are one burst
GAP_S = 5.0                 # DDS silence at least this long is a gap
DDS_DOMAINS = {7: "logging", 12: "source pod", 13: "view pod"}

FIELDS = ["frame.number", "frame.time_epoch", "ip.src", "ip.dst",
          "tcp.srcport", "tcp.dstport", "udp.srcport", "udp.dstport", "tcp.flags.reset",
          "ipv6.src", "ipv6.dst"]     # the last two fill the address columns for IPv6 packets
BASE_FIELDS = 9                     # rows with only the first nine columns (no IPv6 columns) still parse
RETRANSMISSION_FILTER = "tcp.analysis.retransmission"


def fields_args(capture: Path) -> list[str]:
    """tshark arguments that print one tab-separated row of header fields per packet."""
    args = ["-n", "-r", str(capture), "-T", "fields", "-E", "separator=/t", "-E", "occurrence=f"]
    for f in FIELDS:
        args += ["-e", f]
    return args


def retransmission_args(capture: Path) -> list[str]:
    """tshark arguments that print the frame number of every TCP retransmission."""
    return ["-n", "-r", str(capture), "-Y", RETRANSMISSION_FILTER, "-T", "fields", "-e", "frame.number"]


@dataclass
class Packet:
    number: int
    time: float
    src: str
    dst: str
    sport: Optional[int]
    dport: Optional[int]
    proto: str            # "tcp" | "udp" | "other"
    reset: bool


def _port(text: str) -> Optional[int]:
    return int(text) if text.isdigit() else None


def _true(text: str) -> bool:
    return text.strip().lower() in ("1", "true")


def parse_fields(text: str) -> list[Packet]:
    """Rows from fields_args(). Lines that aren't a packet row are skipped."""
    return parse_fields_cut(text)[0]


def parse_fields_cut(text: str) -> tuple[list[Packet], bool]:
    """Like parse_fields, and whether more packet rows followed the MAX_PACKETS that were kept."""
    packets: list[Packet] = []
    for line in text.splitlines():
        cols = line.split("\t")
        if len(cols) < BASE_FIELDS:
            continue
        number, epoch, src, dst, tsp, tdp, usp, udp_, rst = cols[:BASE_FIELDS]
        if len(cols) >= BASE_FIELDS + 2:
            src, dst = src or cols[9], dst or cols[10]      # an IPv6 packet has no ip.src / ip.dst
        try:
            n, t = int(number), float(epoch)
        except ValueError:
            continue
        if not math.isfinite(t):
            continue
        if tsp or tdp:
            proto, sport, dport = "tcp", _port(tsp), _port(tdp)
        elif usp or udp_:
            proto, sport, dport = "udp", _port(usp), _port(udp_)
        else:
            proto, sport, dport = "other", None, None
        if len(packets) >= MAX_PACKETS:
            return packets, True
        packets.append(Packet(n, t, src or "?", dst or "?", sport, dport, proto, _true(rst)))
    return packets, False


def parse_frame_numbers(text: str) -> set[int]:
    return {int(line.strip()) for line in text.splitlines() if line.strip().isdigit()}


def dds_domain(port: Optional[int]) -> Optional[int]:
    if port is None:
        return None
    for domain in DDS_DOMAINS:
        first, last = rtps_port_range(domain)
        if first <= port <= last:
            return domain
    return None


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _endpoint(ip: str, port: Optional[int]) -> str:
    if port is None:
        return ip
    return f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"      # IPv6 addresses hold colons


def _conversation(p: Packet) -> str:
    a, b = _endpoint(p.src, p.sport), _endpoint(p.dst, p.dport)
    return " <-> ".join(sorted((a, b)))


def _bursts(times_by_key: dict[str, list[float]]) -> list[tuple[str, float, float, int]]:
    """(key, start, end, count) for runs of times no more than BURST_S apart."""
    out = []
    for key, times in times_by_key.items():
        times.sort()
        start = prev = times[0]
        count = 1
        for t in times[1:]:
            if t - prev > BURST_S:
                out.append((key, start, prev, count))
                start, count = t, 0
            prev = t
            count += 1
        out.append((key, start, prev, count))
    return out


def _event(kind: str, start: float, label: str, *, end: Optional[float] = None, **extra) -> dict:
    e = {"time": iso(start), "kind": kind, "label": label}
    if end is not None and end > start:
        e["end"] = iso(end)
    e.update({k: v for k, v in extra.items() if v is not None})
    return e


def build(packets: list[Packet], retransmitted: set[int], cut: bool = False) -> dict:
    """The timeline.json content for a list of packets."""
    if not packets:
        return {"version": VERSION, "clock": "capture host", "packets": 0, "first_packet": None,
                "last_packet": None, "bucket_s": 1, "buckets": [], "events": [], "events_total": 0,
                "truncated": False, "packets_truncated": False, "gap_s": GAP_S}
    packets = sorted(packets, key=lambda p: p.time)
    first, last = packets[0].time, packets[-1].time
    events = [_event("first_packet", first, "First packet in the capture"),
              _event("last_packet", last, "Last packet in the capture")]

    retrans, resets = defaultdict(list), defaultdict(list)
    flows: dict[tuple[int, str], list[float]] = defaultdict(list)
    for p in packets:
        if p.proto == "tcp" and p.number in retransmitted:
            retrans[_conversation(p)].append(p.time)
        if p.proto == "tcp" and p.reset:
            resets[_conversation(p)].append(p.time)
        if p.proto == "udp":
            domain = dds_domain(p.dport) or dds_domain(p.sport)
            if domain is not None:
                flows[(domain, p.src)].append(p.time)

    for conv, start, end, count in _bursts(retrans):
        events.append(_event("retransmits", start, f"{count} TCP retransmission{'s' if count != 1 else ''}",
                             end=end, conversation=conv, count=count))
    for conv, start, end, count in _bursts(resets):
        events.append(_event("reset", start, f"TCP reset{f' x{count}' if count > 1 else ''}",
                             end=end, conversation=conv, count=count))

    for (domain, host), times in flows.items():
        name = f"DDS domain {domain} ({DDS_DOMAINS[domain]})"
        times.sort()
        if times[0] - first >= GAP_S:
            events.append(_event("dds_start", times[0], f"{name} traffic starts", host=host, domain=domain))
        for a, b in zip(times, times[1:]):
            if b - a >= GAP_S:
                events.append(_event("dds_gap", a, f"{name} quiet for {b - a:.1f}s", end=b, host=host,
                                     domain=domain, duration_s=round(b - a, 3)))
        if last - times[-1] >= GAP_S:
            events.append(_event("dds_stop", times[-1], f"{name} traffic stops", host=host, domain=domain))

    events.sort(key=lambda e: e["time"])
    total = len(events)
    if total > MAX_EVENTS:
        # Keep the span markers, then the earliest of the rest.
        ends = [e for e in events if e["kind"] in ("first_packet", "last_packet")]
        rest = [e for e in events if e["kind"] not in ("first_packet", "last_packet")][:MAX_EVENTS - len(ends)]
        events = sorted(ends + rest, key=lambda e: e["time"])

    span = last - first
    bucket_s = max(1, math.ceil(span / MAX_BUCKETS)) if span > 0 else 1
    counts: dict[int, list[int]] = {}
    for p in packets:
        i = int((p.time - first) // bucket_s)
        c = counts.setdefault(i, [0, 0])
        c[0] += 1
        if p.proto == "udp" and (dds_domain(p.dport) or dds_domain(p.sport)):
            c[1] += 1
    buckets = [{"time": iso(first + i * bucket_s), "packets": c[0], "dds": c[1]} for i, c in sorted(counts.items())]

    return {"version": VERSION, "clock": "capture host", "packets": len(packets), "first_packet": iso(first),
            "last_packet": iso(last), "bucket_s": bucket_s, "buckets": buckets, "events": events,
            "events_total": total, "truncated": total > len(events),
            # Only the first MAX_PACKETS rows are read: the picture then covers part of a larger capture.
            "packets_truncated": cut, "gap_s": GAP_S}


def write(capture: Path, dest: Path, run_tool: Callable[[str, list[str], int], str], timeout_s: int) -> dict:
    """Read the capture's header fields with tshark and write timeline.json. Returns its content."""
    packets, cut = parse_fields_cut(run_tool("tshark", fields_args(capture), timeout_s))
    retransmitted = parse_frame_numbers(run_tool("tshark", retransmission_args(capture), timeout_s)) if packets else set()
    timeline = build(packets, retransmitted, cut)
    dest.write_text(json.dumps(timeline, indent=1))
    return timeline


def read(path: Path) -> Optional[dict]:
    """A stored timeline.json, or None when it is missing or not one we wrote."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("version") == VERSION else None
