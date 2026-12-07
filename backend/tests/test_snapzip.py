"""Scanning and masking the text inside a CMS snap (a zip of hourly log files, mostly .log.gz)."""
import gzip
import io
import json
import zipfile
from pathlib import Path

import pytest

from app.packaging import snapzip
from app.packaging.service import ArtifactScan
from app.packaging.snapzip import SnapRefused, scan_zip

SSN = "123-45-6789"
EMAIL = "jane.doe@example.org"


def _zip(path: Path, members: dict[str, bytes], *, gz: set[str] = frozenset()) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as z:
        for name, data in members.items():
            z.writestr(name, gzip.compress(data) if name in gz else data)
    return path


def _read(path: Path, name: str, *, gz: bool) -> bytes:
    with zipfile.ZipFile(path) as z:
        data = z.read(name)
    return gzip.decompress(data) if gz else data


LOG = f"2026-12-07 16:00:01 host1 svc ok from 10.1.2.3\n2026-12-07 16:00:02 host1 svc user {EMAIL} ssn {SSN}\n".encode()


def test_scanning_only_counts_and_leaves_the_snap_alone(tmp_path):
    src = _zip(tmp_path / "s.zip", {"a.log.gz": LOG}, gz={"a.log.gz"})
    before = src.read_bytes()
    r = scan_zip(src, None, masked=False, new_scan=ArtifactScan)
    m = r.members[0]
    assert (m.name, m.included, m.scan.scanned, m.scan.lines, m.scan.flagged_lines) == ("a.log.gz", True, True, 2, 1)
    assert m.scan.personal == {"ssn": 1, "email": 1} and m.scan.network["ip_address"] == 1
    assert src.read_bytes() == before


def test_masking_writes_a_masked_copy_with_the_same_files_and_keeps_ip_addresses(tmp_path):
    src = _zip(tmp_path / "s.zip", {"a.log.gz": LOG, "b.log": LOG}, gz={"a.log.gz"})
    out = tmp_path / "out" / "s.zip"
    r = scan_zip(src, out, masked=True, new_scan=ArtifactScan)
    assert [m.name for m in r.members] == ["a.log.gz", "b.log"] and all(m.included for m in r.members)
    for name, gz in (("a.log.gz", True), ("b.log", False)):
        text = _read(out, name, gz=gz).decode()
        assert SSN not in text and EMAIL not in text
        assert "[REDACTED:ssn]" in text and "[REDACTED:email]" in text
        assert "10.1.2.3" in text                                  # network identifiers are counted, not masked
        assert len(text.splitlines()) == 2                         # one line in, one line out
    assert SSN.encode() in _read(src, "b.log", gz=False)           # the original is untouched


def test_a_file_that_is_not_text_is_left_out_of_a_masked_copy_but_kept_in_an_unmasked_one(tmp_path):
    src = _zip(tmp_path / "s.zip", {"a.log": LOG, "dump.bin": b"\x00\x01\x02binary"})
    out = tmp_path / "o.zip"
    r = scan_zip(src, out, masked=True, new_scan=ArtifactScan)
    by = {m.name: m for m in r.members}
    assert by["a.log"].included and not by["dump.bin"].included and not by["dump.bin"].scan.scanned
    assert zipfile.ZipFile(out).namelist() == ["a.log"]
    r2 = scan_zip(src, None, masked=False, new_scan=ArtifactScan)
    d = {m.name: m for m in r2.members}["dump.bin"]
    assert d.included and not d.scan.scanned and "cannot be scanned" in d.scan.reason


def test_a_compressed_binary_and_a_nested_archive_are_not_scanned(tmp_path):
    src = _zip(tmp_path / "s.zip", {"c.gz": b"\x00\x00binary", "inner.zip": b"PK\x03\x04junk"}, gz={"c.gz"})
    r = scan_zip(src, tmp_path / "o.zip", masked=True, new_scan=ArtifactScan)
    assert [(m.name, m.included, m.scan.scanned) for m in r.members] == [("c.gz", False, False), ("inner.zip", False, False)]


def test_bytes_that_are_not_utf8_survive_masking_unchanged(tmp_path):
    raw = b"caf\xe9 ok\nline two " + SSN.encode() + b"\n"
    src = _zip(tmp_path / "s.zip", {"l.log": raw})
    out = tmp_path / "o.zip"
    scan_zip(src, out, masked=True, new_scan=ArtifactScan)
    data = _read(out, "l.log", gz=False)
    assert data.startswith(b"caf\xe9 ok\n") and SSN.encode() not in data


def test_a_very_long_line_is_cut_instead_of_filling_memory(tmp_path, monkeypatch):
    monkeypatch.setattr(snapzip, "LINE_CHUNK", 64)
    src = _zip(tmp_path / "s.zip", {"l.log": b"x" * 1000 + b"\nshort\n"})
    r = scan_zip(src, None, masked=False, new_scan=ArtifactScan)
    assert r.members[0].scan.lines > 2 and r.members[0].scan.scanned


@pytest.mark.parametrize("setup, message", [
    (lambda m: m.setattr(snapzip, "MAX_MEMBERS", 1), "too many"),
    (lambda m: m.setattr(snapzip, "MAX_UNPACKED_BYTES", 10), "too large"),
    (lambda m: m.setattr(snapzip, "MAX_MEMBER_BYTES", 10), "unpacks to far more"),
    (lambda m: (m.setattr(snapzip, "MAX_RATIO", 1), m.setattr(snapzip, "RATIO_SLACK", 0)), "unpacks to far more"),
])
def test_a_snap_over_a_limit_is_refused_and_no_masked_copy_is_left(tmp_path, monkeypatch, setup, message):
    src = _zip(tmp_path / "s.zip", {"a.log": LOG * 50, "b.log": LOG * 50}, gz={"a.log", "b.log"})
    setup(monkeypatch)
    out = tmp_path / "o.zip"
    with pytest.raises(SnapRefused) as e:
        scan_zip(src, out, masked=True, new_scan=ArtifactScan)
    assert message in str(e.value) and not out.exists()


def test_an_unsafe_file_name_refuses_the_snap(tmp_path):
    buf = tmp_path / "s.zip"
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("../evil.log", b"x")
    with pytest.raises(SnapRefused):
        scan_zip(buf, None, masked=False, new_scan=ArtifactScan)


def test_something_that_is_not_a_zip_is_refused(tmp_path):
    p = tmp_path / "s.zip"; p.write_bytes(b"PK not really")
    with pytest.raises(SnapRefused) as e:
        scan_zip(p, tmp_path / "o.zip", masked=True, new_scan=ArtifactScan)
    assert "not a readable zip" in str(e.value)


def test_a_damaged_gzip_member_refuses_the_snap_and_leaves_no_copy(tmp_path):
    good = gzip.compress(LOG)
    p = tmp_path / "s.zip"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("a.log.gz", good[:-8] + b"\x00" * 8)        # a wrong checksum
    out = tmp_path / "o.zip"
    with pytest.raises(SnapRefused):
        scan_zip(p, out, masked=True, new_scan=ArtifactScan)
    assert not out.exists()


def test_the_report_holds_counts_not_text(tmp_path):
    src = _zip(tmp_path / "s.zip", {"a.log": LOG})
    r = scan_zip(src, None, masked=False, new_scan=ArtifactScan)
    dumped = json.dumps({"p": dict(r.members[0].scan.personal), "n": dict(r.members[0].scan.network)})
    assert SSN not in dumped and EMAIL not in dumped


def test_a_gzip_bomb_inside_the_zip_is_stopped_while_it_unpacks(tmp_path):
    bomb = gzip.compress(b"a" * (50 * 1024 * 1024))                # 50 MB of one letter packs to about 50 KB
    src = _zip(tmp_path / "s.zip", {"bomb.log.gz": bomb})
    out = tmp_path / "o.zip"
    with pytest.raises(SnapRefused) as e:
        scan_zip(src, out, masked=True, new_scan=ArtifactScan)
    assert "unpacks to far more" in str(e.value) and not out.exists()
