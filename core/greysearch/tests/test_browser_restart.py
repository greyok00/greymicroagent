#!/usr/bin/env python3
"""tests/test_browser_restart.py: restart primitive + wedge classifier.

Owner lane-resilience order 2026-12-12: a WEDGED slot browser must be
classifiable from its error text and restartable by its own driver before
the run starves (test_slot_self_claim permits self-restart; only blind reaps
of OTHER lanes are the ban). All seams are stubbed; nothing real launches.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import browser_ports
from browser_session import is_wedge_error, WEDGE_MARKERS


def test_wedge_classifier_matches_incident_shapes():
    assert is_wedge_error("TimeoutError: BrowserType.connect_over_cdp: Timeout 30000ms exceeded.")
    assert is_wedge_error("BrowserType.connect_over_cdp: Connection closed while ...")
    assert is_wedge_error("Target page crashed")  # TargetClosedError text (target-death class)
    assert not is_wedge_error("HTTP 403 Forbidden")


def test_restart_reports_false_for_missing_slot(monkeypatch):
    monkeypatch.setattr(browser_ports, "_kill", lambda *a, **k: True)
    monkeypatch.setattr(browser_ports, "ensure", lambda *a, **k: {"ok": False})
    assert browser_ports.restart("task-9", 9399) is False


def test_restart_relaunches_and_reports_health(monkeypatch):
    killed, ensured = [], []
    monkeypatch.setattr(
        browser_ports, "_kill",
        lambda tid, port: killed.append((tid, port)) or True)
    monkeypatch.setattr(
        browser_ports, "ensure",
        lambda cfg, **k: ensured.append(dict(cfg)) or True)
    monkeypatch.setattr(browser_ports, "_healthy", lambda port: True)
    assert browser_ports.restart("task-2", 9352) is True
    assert killed == [("task-2", 9352)]
    assert ensured and ensured[0]["port"] == 9352


def test_restart_never_relaunches_when_wedge_keeps_answering(monkeypatch):
    ensured = []
    monkeypatch.setattr(browser_ports, "_kill", lambda *a, **k: False)
    monkeypatch.setattr(
        browser_ports, "ensure",
        lambda *a, **k: ensured.append(a) or True)
    monkeypatch.setattr(browser_ports, "_healthy", lambda port: True)
    assert browser_ports.restart("task-4", 9354) is False
    assert not ensured, "a relaunch was attempted while the wedge still answered"


def test_wedge_marker_tuple_carries_the_incident_vocabulary():
    for marker in ("connect_over_cdp", "Connection closed while",
                   "TargetClosedError"):
        assert marker in WEDGE_MARKERS


def test_fetch_text_wedge_connect_surfaces_verbatim_fail(monkeypatch):
    """A wedged connect at the birthplace surfaces through the SAME fail
    shape as today with the error retained VERBATIM (no [:N] cut): the
    'class: text' form is the exception arm's recorded shape and keeps the
    classifier's wording; the run loop must never see it rewritten."""
    import browser_session as bs

    class _FakeCdpTimeout(Exception):
        """patchright's wedged-connect error shape."""

    def _wedged():
        raise _FakeCdpTimeout("BrowserType.connect_over_cdp: "
                              "Timeout 30000ms exceeded.")

    monkeypatch.setattr(bs, "_connection", _wedged)
    rec = bs.fetch_text("https://vendor.test/pricing.html")
    assert rec["ok"] is False
    assert rec["lane"] == "cdp-slot"
    assert rec["error"] == ("_FakeCdpTimeout: BrowserType.connect_over_cdp: "
                            "Timeout 30000ms exceeded.")
    assert is_wedge_error(rec["error"])


def test_fetch_text_target_death_record_keeps_the_recovery_marker(monkeypatch):
    """A TargetClosedError at tab birth records the class name it carries
    today, so the deep loop's TargetClosedError recovery block still sees
    it until the lane-resilience wiring consumes the classifier."""
    import browser_session as bs

    class TargetClosedError(Exception):
        """message today: 'Target page, context or browser has been closed'.
        The class name, not the message, is what the recovery block keys on."""

    def _died():
        raise TargetClosedError("Target page, context or browser has been "
                                "closed")

    monkeypatch.setattr(bs, "_connection", _died)
    rec = bs.fetch_text("https://vendor.test/pricing.html")
    assert "TargetClosedError" in rec["error"]
    assert is_wedge_error(rec["error"])


def test_fetch_text_non_wedge_connection_failure_still_raises(monkeypatch):
    import browser_session as bs

    def _dead():
        raise RuntimeError("the task-3 greysearch browser is not reachable "
                           "and could not be launched")

    monkeypatch.setattr(bs, "_connection", _dead)
    with pytest.raises(RuntimeError):
        bs.fetch_text("https://vendor.test/pricing.html")
