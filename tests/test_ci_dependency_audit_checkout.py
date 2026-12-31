"""The dependency audit job checks out enough history to compare with the base (#263)."""

from __future__ import annotations

import re
from pathlib import Path

CI = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"


def _job(name: str) -> str:
    """The text of one job: from its key to the next key at the same indent."""
    match = re.search(rf"^  {name}:\n(.*?)(?=^  [\w-]+:\n|\Z)", CI.read_text(), re.M | re.S)
    assert match, f"no job {name!r} in {CI}"
    return match.group(1)


def test_dependency_audit_checkout_fetches_full_history() -> None:
    checkout = re.search(
        r"^      - uses: actions/checkout@.*\n((?:        .*\n)*)", _job("security-deps"), re.M
    )
    assert checkout, "security-deps has no checkout step"
    assert re.search(r"^ +fetch-depth: 0$", checkout.group(1), re.M)
