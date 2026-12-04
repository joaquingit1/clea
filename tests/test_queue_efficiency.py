"""A queued stage is working only while its current worker holds a valid lease."""
import pytest

from ap import console, stale


@pytest.mark.parametrize(("owner", "age", "phase"), [
    (None, 0, "waiting"),
    ("sim-worker", 10, "running"),
    ("sim-worker", 901, "waiting"),
])
def test_active_review_phase_reflects_its_lease(monkeypatch, owner, age, phase):
    now = 1_800_000_000
    monkeypatch.setattr(console, "now", lambda: now)
    monkeypatch.setattr(stale, "what_it_needs", lambda item, cache: ("progress", ""))
    item = {"status": "review_verify", "claimed_by": owner, "claimed_at": now - age if owner else None}
    assert console._phase(item, False) == phase
