"""
Files a field engineer hands to Portrait IQ instead of letting it collect
them (SCRUM-39): a capture hospital IT already made, for tshark's import
mode; a hub log pulled by hand (hub_import); and RTI GUI exports the operator
saves from the RTI tools for the UMF RTI import mode (SCRUM-123) -- an Admin
Console discovery data export (rti_admin) or a Monitor saved session (rti_monitor).

Each upload is stored as <upload_dir>/<id>.<kind>, where id is a random
token: nothing from the client's file name reaches a path, a log line or
the audit log (a file name can name a patient). The content must start
like its kind, and the size limit is checked while the file is written.
Files are owner-only, since a capture can contain PHI/PII.
"""
import os
import re
import secrets
from pathlib import Path
from typing import BinaryIO

from app.messages import UPLOAD_GONE
from app.config import settings

ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
CHUNK_BYTES = 1024 * 1024

# First bytes of each accepted format (compared against the file's first 4
# bytes, so each prefix is at most 4 bytes long).
KINDS: dict[str, tuple[bytes, ...]] = {
    "pcap": (
        b"\xd4\xc3\xb2\xa1", b"\xa1\xb2\xc3\xd4",   # pcap, microsecond timestamps
        b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\x3c\x4d",   # pcap, nanosecond timestamps
        b"\x0a\x0d\x0d\x0a",                        # pcapng
    ),
    # RTI Admin Console discovery data export (File > Export Discovery Data):
    # XML. Admin Console 6.1.2 starts it with a "<!-- This is a discovery data
    # file ..." comment and no XML declaration (bench export, 2026-11-24); a
    # declaration or a UTF-8 BOM is accepted too (SCRUM-123, the UMF RTI GUI route).
    "rti_admin": (b"<!--", b"<?xm", b"\xef\xbb\xbf"),
    # RTI Monitor saved session: a Java-serialized object stream
    # (STREAM_MAGIC 0xACED + version 0x0005). Only RTI Monitor can read it.
    "rti_monitor": (b"\xac\xed\x00\x05",),
}


class UploadError(Exception):
    """A rejected upload, with a message safe to show the user."""


def is_valid_id(value) -> bool:
    return isinstance(value, str) and bool(ID_PATTERN.match(value))


def path_for(upload_id: str, kind: str) -> Path:
    if not is_valid_id(upload_id) or kind not in KINDS:
        raise UploadError(UPLOAD_GONE)
    return Path(settings.upload_dir) / f"{upload_id}.{kind}"


def exists(upload_id: str, kind: str) -> bool:
    try:
        return path_for(upload_id, kind).is_file()
    except UploadError:
        return False


def save(stream: BinaryIO, kind: str, *, checked: bool = False) -> tuple[str, int]:
    """Store the stream as a new upload; returns (upload_id, size). `checked`
    means the caller already validated the content (detect_rti), so the
    first-bytes check is skipped: detection allows leading whitespace and the
    prefix check does not, and the two must not disagree."""
    if kind not in KINDS:
        raise UploadError(f"unsupported upload kind {kind!r}; supported: {sorted(KINDS)}")
    limit = settings.upload_max_mb * 1024 * 1024
    upload_id = secrets.token_hex(16)
    dest = path_for(upload_id, kind)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    size = 0
    try:
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(fd, "wb") as f:
            while chunk := stream.read(CHUNK_BYTES):
                if size == 0 and not checked and not chunk[:4].startswith(KINDS[kind]):
                    raise UploadError(f"this file is not a {kind} file")
                size += len(chunk)
                if size > limit:
                    raise UploadError(f"the file is larger than the {settings.upload_max_mb} MB limit")
                f.write(chunk)
        if size == 0:
            raise UploadError("the file is empty")
        part.replace(dest)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    return upload_id, size


# --- RTI export detection (SCRUM-123) -------------------------------------
# The field engineer drops both RTI exports in one box and we work out which
# is which, so nobody has to pick a type first (and a mix-up gets a clear
# message instead of a confusing failure later).

SNIFF_BYTES = 64 * 1024
_XML_LEADING = re.compile(rb"\A(?:\s|<!--.*?-->|<\?.*?\?>)*<([A-Za-z_][\w.:-]*)", re.DOTALL)
_COMPRESSED = (b"PK\x03\x04", b"\x1f\x8b", b"7z\xbc\xaf", b"BZh")

ADMIN_HELP = "In RTI Admin Console choose File ▸ Export Discovery Data and upload that .xml file."
MONITOR_HELP = "In RTI Monitor choose File ▸ Save and upload that .ser file."


def detect_rti(head: bytes) -> str:
    """Which RTI export this is, from its first bytes: 'rti_admin' (Admin
    Console discovery export) or 'rti_monitor' (Monitor saved session). Raises
    UploadError, with a message for the field engineer, for anything else."""
    if not head:
        raise UploadError("The file is empty. Check that the export finished saving, then upload it again.")
    if head.startswith(KINDS["rti_monitor"]):
        if b"com.rti.dds.monitor" not in head[:SNIFF_BYTES]:
            raise UploadError(
                "This is a Java data file, but not an RTI Monitor saved session. " + MONITOR_HELP
            )
        return "rti_monitor"
    if head.startswith(KINDS["pcap"]):
        raise UploadError(
            "This is a packet capture (.pcap), not an RTI export. Upload it under "
            "Wireshark / tshark ▸ Import a capture file. For UMF RTI you need the Admin Console .xml "
            "and the RTI Monitor .ser."
        )
    if head.startswith(_COMPRESSED):
        raise UploadError("This looks like a compressed archive. Unzip it and upload the .xml or .ser file inside.")
    m = _XML_LEADING.match(head.removeprefix(b"\xef\xbb\xbf"))
    if m:
        tag = m.group(1).decode("ascii", "replace")
        if tag == "system":
            return "rti_admin"
        raise UploadError(
            f"This XML file isn't an Admin Console discovery export (its top element is <{tag}>). " + ADMIN_HELP
        )
    raise UploadError(
        "This file isn't recognized as an RTI export. Expected the Admin Console discovery export (.xml) "
        "or the RTI Monitor saved session (.ser). " + ADMIN_HELP + " " + MONITOR_HELP
    )


def save_rti(stream: BinaryIO) -> tuple[str, str, int]:
    """Detect which RTI export the stream is, then store it under that kind.
    Returns (upload_id, kind, size)."""
    kind = detect_rti(stream.read(SNIFF_BYTES))
    stream.seek(0)
    upload_id, size = save(stream, kind, checked=True)
    return upload_id, kind, size
