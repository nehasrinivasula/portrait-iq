"""Scan, and when asked mask, the text inside a CMS log snap.

A snap is a zip of hourly log files, most of them .log.gz (measured on the lab 2026-12-07: one hour was 16.8 MB
zipped, 233.6 MB of text, 175,526 lines, and scanned in 51 s). Everything here is streamed, one line at a time:
the node has little free memory, so no file is ever read whole.

What is masked is what the rest of the export masks: personal data (names, emails, record numbers, ...). IP and
MAC addresses are counted as network identifiers but left in, as they are everywhere else.

Safety limits come first. A snap that breaks one (too many files, too much text, a file that unpacks to far more
than it should, an unsafe name) is refused whole, so a hostile or corrupt zip cannot fill the disk or the memory.
A member that is not text (a binary file, an archive inside the zip) cannot be scanned: a masked export leaves it
out and says so; an unmasked export keeps the zip as it came and lists it as not scanned.

Counts only, never the matched text, go in the report."""
from __future__ import annotations

import gzip
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Callable, Optional

from app.privacy.scanner import mask_text, scan_text

MAX_MEMBERS = 500
MAX_UNPACKED_BYTES = 4 * 1024 ** 3        # all text in one snap
MAX_MEMBER_BYTES = 2 * 1024 ** 3          # one file, as the zip says
MAX_RATIO = 400                           # unpacked : packed, per file (the lab's snaps were 11x to 29x)
RATIO_SLACK = 1 << 20                     # a small file may exceed the ratio by this much
LINE_CHUNK = 1 << 20                      # a line longer than this is cut here, so one huge line cannot fill memory
HEAD = 8192                               # how much of a file is looked at to tell text from binary
_NESTED = (".zip", ".tar", ".bz2", ".xz", ".zst", ".7z", ".rar")


class SnapRefused(Exception):
    """The snap breaks a safety limit or is not a readable zip. The message is safe to show."""


@dataclass
class Member:
    name: str                       # the file's name inside the snap
    scan: object                    # an ArtifactScan (counts only)
    included: bool                  # is it in the output (always True when nothing is masked)
    reason: Optional[str] = None    # why it could not be scanned


@dataclass
class SnapResult:
    members: list[Member] = field(default_factory=list)
    unpacked_bytes: int = 0


def _safe_name(name: str) -> bool:
    p = PurePosixPath(name)
    return bool(name) and not p.is_absolute() and ".." not in p.parts and "\\" not in name and "\x00" not in name


def _lines(stream):
    """Byte lines from a stream, never longer than LINE_CHUNK."""
    while b := stream.readline(LINE_CHUNK):
        yield b


def _process(stream, out, scan, masked: bool, budget: list[int], name: str, cap: int) -> None:
    """Scan every line of stream. When masked, write each line, masked, to out. budget is [bytes still allowed for
    the whole snap]; cap is what this one file may unpack to (a gzip bomb sits inside a stored zip entry, so the
    zip's own sizes cannot show it)."""
    seen = 0
    for raw in _lines(stream):
        seen += len(raw)
        if seen > cap:
            raise SnapRefused(f"{name} unpacks to far more than it should, so the snap was not used.")
        budget[0] -= len(raw)
        if budget[0] < 0:
            raise SnapRefused(f"The snap holds more than {MAX_UNPACKED_BYTES // 1024 ** 3} GB of text: too large to scan.")
        line = raw.decode("utf-8", "surrogateescape")
        personal = scan.add_line(scan_text(line))
        if out is not None:
            out.write((mask_text(line, personal, "message") or line).encode("utf-8", "surrogateescape"))


def _check(zin: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    infos = [i for i in zin.infolist() if not i.is_dir()]
    if len(infos) > MAX_MEMBERS:
        raise SnapRefused(f"The snap has more than {MAX_MEMBERS} files: too many to scan.")
    for i in infos:
        if not _safe_name(i.filename):
            raise SnapRefused("The snap has a file with an unsafe name, so it was not used.")
        if i.flag_bits & 0x1:
            raise SnapRefused("The snap has an encrypted file, so it cannot be scanned.")
        if i.file_size > MAX_MEMBER_BYTES or (i.compress_size and i.file_size / i.compress_size > MAX_RATIO):
            raise SnapRefused(f"{i.filename} unpacks to far more than it should, so the snap was not used.")
    return infos


def scan_zip(src: Path, dest: Optional[Path], *, masked: bool, new_scan: Callable[[], object]) -> SnapResult:
    """Scan the zip at src. If masked, write the masked copy to dest (a file that is not text is left out of it);
    otherwise dest is not written and the caller keeps src as it is. Raises SnapRefused for a limit or a bad zip."""
    result = SnapResult()
    budget = [MAX_UNPACKED_BYTES]
    try:
        zin = zipfile.ZipFile(src)
    except (zipfile.BadZipFile, OSError):
        raise SnapRefused("The snap is not a readable zip, so it cannot be scanned.") from None
    zout = None
    try:
        infos = _check(zin)
        if masked:
            if dest is None:
                raise ValueError("a masked scan needs somewhere to write")
            dest.parent.mkdir(parents=True, exist_ok=True)
            zout = zipfile.ZipFile(dest, "w", zipfile.ZIP_STORED, allowZip64=True)
        for info in infos:
            scan = new_scan()
            try:
                with zin.open(info) as raw:
                    gz = raw.peek(2)[:2] == b"\x1f\x8b"
                    stream = gzip.GzipFile(fileobj=raw) if gz else raw
                    head = stream.peek(HEAD)[:HEAD]
                    if b"\x00" in head or (not gz and info.filename.lower().endswith(_NESTED)):
                        scan.scanned = False
                        scan.reason = "an archive or binary file inside the snap: it cannot be scanned or masked"
                        result.members.append(Member(info.filename, scan, not masked, scan.reason))
                        continue
                    scan.scanned = True
                    cap = min(MAX_MEMBER_BYTES, MAX_RATIO * max(info.compress_size, 1) + RATIO_SLACK)
                    if zout is None:
                        _process(stream, None, scan, False, budget, info.filename, cap)
                    else:
                        zi = zipfile.ZipInfo(info.filename, info.date_time)
                        with zout.open(zi, "w", force_zip64=True) as w:
                            if gz:
                                with gzip.GzipFile(fileobj=w, mode="wb") as gw:
                                    _process(stream, gw, scan, True, budget, info.filename, cap)
                            else:
                                _process(stream, w, scan, True, budget, info.filename, cap)
            except (OSError, EOFError, zlib.error) as e:
                raise SnapRefused(f"{info.filename} could not be read ({type(e).__name__}), so the snap was not used.") from None
            result.members.append(Member(info.filename, scan, True))
        result.unpacked_bytes = MAX_UNPACKED_BYTES - budget[0]
        return result
    except BaseException:
        if zout is not None:
            zout.close()
            zout = None
        if dest is not None:
            dest.unlink(missing_ok=True)       # never leave a half-written masked copy behind
        raise
    finally:
        if zout is not None:
            zout.close()
        zin.close()
