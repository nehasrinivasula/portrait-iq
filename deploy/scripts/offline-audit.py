#!/usr/bin/env python3
"""SCRUM-112: inspect bundled browser assets or a private browser HAR.

Only hostnames and counts are printed. HAR files may contain tokens and log
data; keep them under gitignored dist/ and never attach them to a PR.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import re
import sys
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse

REMOTE = re.compile(r"^(?:https?:)?//", re.I)
CSS_URL = re.compile(r"url\(\s*['\"]?([^)'\"]+)", re.I)
CSS_IMPORT = re.compile(r"@import\s+['\"]([^'\"]+)", re.I)
ATTRS = {"src", "href", "poster", "data"}
PRIVATE_V4 = tuple(ipaddress.ip_network(net) for net in
                   ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "169.254.0.0/16"))
PRIVATE_V6 = tuple(ipaddress.ip_network(net) for net in ("fc00::/7", "fe80::/10", "::1/128"))


class AssetReferences(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.refs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for key, value in attrs:
            if not value:
                continue
            if key in ATTRS:
                self.refs.append(value)
            elif key == "srcset":
                self.refs.extend(part.strip().split()[0] for part in value.split(",") if part.strip())


def asset_violations(dist: Path) -> list[str]:
    if not dist.is_dir() or not (dist / "index.html").is_file():
        raise ValueError(f"built frontend not found at {dist}; run npm run build first")
    bad: list[str] = []
    for path in sorted(dist.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix == ".html":
            parser = AssetReferences()
            parser.feed(path.read_text(encoding="utf-8"))
            refs = parser.refs
        elif path.suffix == ".css":
            css = path.read_text(encoding="utf-8")
            refs = CSS_URL.findall(css) + CSS_IMPORT.findall(css)
        else:
            continue
        for ref in refs:
            if REMOTE.match(ref):
                bad.append(f"{path.relative_to(dist)}: {ref}")
    return bad


def is_internal(host: str, allowed: set[str]) -> bool:
    host = host.lower().rstrip(".")
    if host in allowed or host == "localhost" or host.endswith((".svc", ".svc.cluster.local", ".local")):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    networks = PRIVATE_V4 if address.version == 4 else PRIVATE_V6
    return any(address in network for network in networks)


def har_violations(path: Path, allowed: set[str]) -> tuple[Counter[str], Counter[str]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    entries = data["log"]["entries"]
    seen: Counter[str] = Counter()
    bad: Counter[str] = Counter()
    for entry in entries:
        url = entry["request"]["url"]
        parsed = urlparse(url)
        host = parsed.hostname or "(missing host)"
        seen[host] += 1
        if parsed.scheme not in ("http", "https") or not is_internal(host, allowed):
            bad[host] += 1
    return seen, bad


def source_violations(registry: str, base_image: str, apt_url: str,
                      pip_url: str, netshoot_image: str, allowed: set[str]) -> list[str]:
    """Check that an offline build has no unapproved public input source."""
    bad: list[str] = []
    registry_host = urlparse("//" + registry).hostname or ""
    if not registry_host or not is_internal(registry_host, allowed):
        bad.append("registry host is not an approved internal host")
    if not base_image:
        bad.append("Ubuntu image is required")
    if not apt_url:
        bad.append("apt mirror is required")
    for label, image in (("Ubuntu", base_image), ("Netshoot", netshoot_image)):
        if image and not image.startswith(registry + "/"):
            bad.append(f"{label} image is outside the approved registry")
    for label, value in (("apt", apt_url), ("pip", pip_url)):
        if not value:
            continue
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            bad.append(f"{label} mirror URL is invalid")
        elif parsed.username or parsed.password or not is_internal(parsed.hostname, allowed):
            bad.append(f"{label} mirror has credentials or is not an approved internal host")
    return bad


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    assets = sub.add_parser("assets", help="reject external HTML/CSS asset references in a Vite build")
    assets.add_argument("dist", type=Path)
    har = sub.add_parser("har", help="reject public runtime requests in a private browser HAR")
    har.add_argument("file", type=Path)
    har.add_argument("--allow-host", action="append", default=[], help="extra approved internal hostname")
    sources = sub.add_parser("sources", help="validate offline image and package sources")
    sources.add_argument("--registry", required=True)
    sources.add_argument("--base-image", required=True)
    sources.add_argument("--apt-url", required=True)
    sources.add_argument("--pip-url", default="")
    sources.add_argument("--netshoot-image", default="")
    sources.add_argument("--allow-host", action="append", default=[], help="extra approved internal hostname")
    sources.add_argument("--allow-hosts", default="", help="comma-separated approved internal hostnames")
    args = parser.parse_args()
    try:
        if args.command == "assets":
            bad = asset_violations(args.dist)
            for item in bad:
                print(item)
            print(f"Asset audit: {'FAIL' if bad else 'PASS'} ({len(bad)} external references)")
        elif args.command == "har":
            seen, bad = har_violations(args.file, {h.lower().rstrip('.') for h in args.allow_host})
            for host, count in sorted(seen.items()):
                print(f"{host}: {count} request(s){' — PUBLIC' if host in bad else ''}")
            print(f"Runtime audit: {'FAIL' if bad else 'PASS'} ({sum(bad.values())} public requests)")
        else:
            bad = source_violations(args.registry, args.base_image, args.apt_url,
                                    args.pip_url, args.netshoot_image,
                                    {h.strip().lower().rstrip('.') for h in
                                     [*args.allow_host, *args.allow_hosts.split(',')] if h.strip()})
            for item in bad:
                print(item)
            print(f"Build-source audit: {'FAIL' if bad else 'PASS'}")
        return 1 if bad else 0
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        print(f"Audit could not run: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
