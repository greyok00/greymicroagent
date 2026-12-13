#!/usr/bin/env python3
"""Auto-mode routing (owner 2026-12-03): unshaped calls route by shape —
a lookup-shaped question rides the quick search lane, a research-shaped
question the deep lane; explicit arguments always win. The router never
fires when the caller already shaped the call."""
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import greysearch_mcp as gm


@pytest.fixture(autouse=True)
def _digest_root_isolated(tmp_path, monkeypatch):
    """The always-digest's fallback root rides GREYSEARCH_OUT_DIR (fix
    round 1, 2026-12-13): the deep/search fakes here run the real digest
    path, and without this pin its day-dir fallback lands digest junk in
    the live guides tree."""
    monkeypatch.setenv("GREYSEARCH_OUT_DIR", str(tmp_path / "digest-root"))


def _route(query, extra=None):
    args = {"query": str(query), "background": False}
    args.update(extra or {})
    captured = {}

    real_rr = gm.research_search
    real_ed = gm._execute_deep
    real_ag = gm._attach_guide

    def fake_search(*a, **k):
        captured["mode"] = "search-only"
        return {"ok": True, "results": [], "ladder": []}

    def fake_deep(*a, **k):
        captured["mode"] = "deep"
        return {"started_ts": 0.0,
                "pages_fetched": [{"url": "https://a.example/x",
                                   "title": "t", "links": []}],
                "skipped_pages": [], "run_report": {}, "warnings": []}

    gm.research_search = fake_search
    gm._execute_deep = fake_deep
    gm._attach_guide = lambda result, q, path, **k: result
    try:
        out = gm.dispatch("greysearch", args)
    finally:
        # every attribute this test rebinds gets restored: the raw swap
        # used to leak the routing fake on _execute_deep/_attach_guide for
        # the REST of the process (tests importing deep-run behaviour
        # afterwards silently worked against the fake).
        gm.research_search = real_rr
        gm._execute_deep = real_ed
        gm._attach_guide = real_ag
    return captured, out


def test_short_lookup_routes_quick_search():
    captured, out = _route("why financial industry compliance")
    assert captured["mode"] == "search-only"
    assert "quick search" in out.get("auto_mode", "")


def test_research_shaped_routes_deep():
    captured, out = _route(
        "Which websites publish MTG limited draft card ratings for Arena "
        "sets and which expose a public JSON API for scripted ingestion?")
    assert captured["mode"] == "deep"


def test_explicit_shape_wins_over_heuristic():
    captured, _ = _route("why financial industry compliance",
                         {"tier": "deep"})
    assert captured["mode"] == "deep"
    captured, _ = _route("why financial industry compliance",
                         {"scrape_all": True})
    assert captured["mode"] == "deep"


def test_program_engine_arguments_never_get_rerouted():
    captured, _ = _route("short topic", {"max_seconds": 600,
                                         "max_results": 14})
    assert captured["mode"] == "deep"
