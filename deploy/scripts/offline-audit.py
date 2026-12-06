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
JS_NETWORK_URL = re.compile(
    r"(?:\b(?:fetch|WebSocket|EventSource|Worker|SharedWorker|importScripts|import|URL|sendBeacon|"
    r"axios\.(?:get|post|put|delete|request))|\.open)\s*\(\s*['\"`]((?:https?:)?//[^'\"`]+)", re.I)
JS_IMPORT_URL = re.compile(r"\bimport\s+(?:[^;\n]*?\sfrom\s+)?['\"]((?:https?:)?//[^'\"]+)", re.I)
JS_XHR_URL = re.compile(r"\.open\s*\(\s*['\"`][^'\"`]+['\"`]\s*,\s*['\"`]((?:https?:)?//[^'\"`]+)", re.I)
CSS_URL = re.compile(r"url\(\s*['\"]?([^)'\"]+)", re.I)
CSS_IMPORT = re.compile(r"@import\s+['\"]([^'\"]+)", re.I)
RESOURCE_ATTRS = {"src", "poster", "data"}
PRIVATE_V4 = tuple(ipaddress.ip_network(net) for net in
                   ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "169.254.0.0/16"))
PRIVATE_V6 = tuple(ipaddress.ip_network(net) for net in ("fc00::/7", "fe80::/10", "::1/128"))


class AssetReferences(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.refs: list[str] = []
        self.inline_tag: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag in {"script", "style"}:
            self.inline_tag = tag
        for key, value in attrs:
            if not value:
                continue
            if key in RESOURCE_ATTRS or (key == "href" and tag == "link") or (key == "action" and tag == "form"):
                self.refs.append(value)
            elif key == "srcset":
                self.refs.extend(part.strip().split()[0] for part in value.split(",") if part.strip())
        if tag == "meta" and (values.get("http-equiv") or "").lower() == "refresh":
            content = values.get("content") or ""
            match = re.search(r"(?:^|;)\s*url\s*=\s*['\"]?([^'\";\s]+)", content, re.I)
            if match:
                self.refs.append(match.group(1))

    def handle_endtag(self, tag: str) -> None:
        if tag == self.inline_tag:
            self.inline_tag = None

    def handle_data(self, data: str) -> None:
        if self.inline_tag == "script":
            self.refs.extend(JS_NETWORK_URL.findall(data) + JS_IMPORT_URL.findall(data) + JS_XHR_URL.findall(data))
        elif self.inline_tag == "style":
            self.refs.extend(CSS_URL.findall(data) + CSS_IMPORT.findall(data))


def json_strings(value: object) -> list[str]:
    """Find URL-valued fields in emitted JSON and web manifests."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [item for child in value for item in json_strings(child)]
    if isinstance(value, dict):
        return [item for child in value.values() for item in json_strings(child)]
    return []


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
        elif path.suffix in {".js", ".mjs"}:
            js = path.read_text(encoding="utf-8")
            refs = JS_NETWORK_URL.findall(js) + JS_IMPORT_URL.findall(js) + JS_XHR_URL.findall(js)
        elif path.suffix in {".json", ".webmanifest"}:
            refs = json_strings(json.loads(path.read_text(encoding="utf-8")))
        else:
            continue
        for ref in refs:
            if REMOTE.match(ref):
                parsed_ref = ref if not ref.startswith("//") else "https:" + ref
                authority = parsed_ref.split("://", 1)[1].split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
                if "${" in authority:
                    prefix = authority.split("${", 1)[0]
                    if not prefix.strip("[.:"):
                        continue  # fully dynamic host (including bracketed IPv6)
                    # A fixed host prefix can still reach a public address. Fail closed
                    # without printing the template expression or URL path.
                    bad.append(f"{path.relative_to(dist)}: {prefix.rstrip('.')}")
                    continue
                try:
                    host = urlparse(parsed_ref).hostname or "(missing host)"
                except ValueError:
                    host = "(invalid host)"
                if host != "(invalid host)" and is_internal(host, set()):
                    continue
                bad.append(f"{path.relative_to(dist)}: {host}")
    return bad


def is_internal(host: str, allowed: set[str]) -> bool:
    host = host.lower().rstrip(".")
    if host in allowed or host == "localhost" or host.endswith((".localhost", ".svc.cluster.local")):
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
    if not entries:
        raise ValueError("HAR has no requests; record the complete browser workflow and export it again")
    seen: Counter[str] = Counter()
    bad: Counter[str] = Counter()
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("request"), dict):
            continue
        url = entry["request"].get("url")
        if not isinstance(url, str) or not url:
            continue
        try:
            parsed = urlparse(url)
            if parsed.scheme not in {"http", "https", "ws", "wss"}:
                continue  # browser-local and other non-network schemes cannot egress
            host = parsed.hostname or "(missing host)"
        except ValueError:
            seen["(invalid host)"] += 1
            bad["(invalid host)"] += 1
            continue
        seen[host] += 1
        if not is_internal(host, allowed):
            bad[host] += 1
    if not seen:
        raise ValueError("HAR has no auditable requests; record the complete browser workflow and export it again")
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


def image_source_violations(registry: str, images: list[str], npm_url: str,
                            allowed: set[str]) -> list[str]:
    """Validate additional image and npm inputs before an offline Docker build."""
    host = urlparse("//" + registry).hostname or ""
    bad = []
    if not host or not is_internal(host, allowed):
        bad.append("registry host is not an approved internal host")
    for image in images:
        if not image.startswith(registry + "/"):
            bad.append("image is outside the approved registry")
    if npm_url:
        parsed = urlparse(npm_url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username or parsed.password or not is_internal(parsed.hostname, allowed)):
            bad.append("npm registry has credentials or is not an approved internal host")
    return bad


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    assets = sub.add_parser("assets", help="reject external HTML/CSS/JS references in a Vite build")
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
    images = sub.add_parser("image-sources", help="validate offline frontend/viewer image and npm sources")
    images.add_argument("--registry", required=True)
    images.add_argument("--image", action="append", required=True)
    images.add_argument("--npm-url", default="")
    images.add_argument("--allow-hosts", default="")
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
        elif args.command == "sources":
            bad = source_violations(args.registry, args.base_image, args.apt_url,
                                    args.pip_url, args.netshoot_image,
                                    {h.strip().lower().rstrip('.') for h in
                                     [*args.allow_host, *args.allow_hosts.split(',')] if h.strip()})
            for item in bad:
                print(item)
            print(f"Build-source audit: {'FAIL' if bad else 'PASS'}")
        else:
            bad = image_source_violations(args.registry, args.image, args.npm_url,
                                          {h.strip().lower().rstrip('.') for h in
                                           args.allow_hosts.split(',') if h.strip()})
            for item in bad:
                print(item)
            print(f"Image-source audit: {'FAIL' if bad else 'PASS'}")
        return 1 if bad else 0
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        print(f"Audit could not run: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
