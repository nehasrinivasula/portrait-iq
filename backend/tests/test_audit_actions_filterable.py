"""The audit page's Action filter offers exactly the actions the page shows (app.audit.TRACKED):
every one is selectable, and nothing it hides is offered. Read from the frontend source, so a
change to TRACKED that is not mirrored in ACTION_LABELS (auditApi.ts) fails here."""
import re
from pathlib import Path

from app.audit import TRACKED

LABELS = Path(__file__).resolve().parents[2] / "frontend" / "src" / "features" / "audit" / "auditApi.ts"


def offered_actions() -> set[str]:
    text = LABELS.read_text(encoding="utf-8")
    block = text[text.index("const ACTION_LABELS"):]
    block = block[: block.index("\n};")]
    return set(re.findall(r"^\s{2}([a-z_]+):", block, flags=re.M))


def test_the_filter_offers_exactly_the_tracked_actions():
    assert offered_actions() == set(TRACKED)
