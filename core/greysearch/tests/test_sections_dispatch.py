#!/usr/bin/env python3
"""tests/test_sections_dispatch.py: dispatch accepts + validates sections.

The sections param is a list of short questions. A wrong-typed sections
argument returns an honest error dict BEFORE any lane is bound, any engine
is touched, or any run is created (spec 2026-12-12: the caller does the
semantic split; the handler only checks the shape). Single-topic calls
route exactly as they did before the param existed.

Curation pass-through: a page tagged by the section merge (int section +
str section_q) keeps those two keys in its curation record, pages without
the tags stay tag-free, and the curation payload carries top-level
sections metadata only when the result really came out of sections mode.
"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import greysearch_mcp as gm


@pytest.fixture(autouse=True)
def _digest_root_isolated(tmp_path, monkeypatch):
    """The always-digest's fallback root rides GREYSEARCH_OUT_DIR (fix
    round 1, 2026-12-13): a file-scoped fakes test still runs the real
    search-only/one-URL digest path, and without this pin its day-dir
    fallback lands digest junk in the live guides tree."""
    monkeypatch.setenv("GREYSEARCH_OUT_DIR", str(tmp_path / "digest-root"))

# research-shaped (7+ content tokens -> auto mode routes it to the deep
# lane): reaching the deep path pre-validation would hit the sentinel lane
# binder with ValueError and return a busy dict WITHOUT the word sections.
_DEEP_QUERY = ("big topic covering the complete history of rust prevention "
               "methods used in coastal climates")


def _dispatch(args):
    """dispatch() against fakes: search/deep engines raise if reached, the
    lane binder counts and never yields a real lane, and every attribute
    this test rebinds is restored (the raw-swap leak pattern the mcp_modes
    tests fixed)."""
    captured = {"bind_calls": 0, "search_calls": 0}
    real = (gm.research_search, gm._execute_deep, gm._attach_guide,
            gm._bind_slot)

    def fake_search(*a, **k):
        captured["search_calls"] += 1
        return {"ok": True, "results": [], "ladder": []}

    def fake_deep(*a, **k):
        raise AssertionError("deep engine must not run in this test")

    def sentinel_bind(*a, **k):
        captured["bind_calls"] += 1
        raise ValueError("test sentinel: lane must not be bound here")

    gm.research_search = fake_search
    gm._execute_deep = fake_deep
    gm._attach_guide = lambda result, q, path, **k: result
    gm._bind_slot = sentinel_bind
    try:
        out = gm.dispatch("greysearch", args)
    finally:
        (gm.research_search, gm._execute_deep,
         gm._attach_guide, gm._bind_slot) = real
    return captured, out


def test_single_topic_unchanged_routing():
    # no sections, short query, explicit scrape_all=false, no browser bind
    captured, r = _dispatch({"query": "why do cars rust",
                             "scrape_all": False, "max_results": 5})
    assert r.get("mode", "").startswith("search-only") or r.get("ok") is not False
    assert captured["search_calls"] == 1
    assert captured["bind_calls"] == 0


def test_sections_with_background_false_errors_clearly_without_lane():
    # sections given but zero page fetch path is exercised: handler must
    # validate BEFORE binding a lane. bad type -> honest error, no run.
    # The research-shaped query + background=false shape routes deep, so a
    # missing/too-late validation lands on the sentinel binder and returns
    # a busy dict that never names sections.
    captured, r = _dispatch({"query": _DEEP_QUERY, "sections": "nope",
                             "background": False})
    assert r.get("ok") is False and "sections" in str(r.get("error", "")).lower()
    assert captured["bind_calls"] == 0


def test_sections_bad_type_never_reaches_the_search_only_run():
    # the brief's literal shape: even a lookup-shaped query auto-routed to
    # the search-only lane must stop at the sections validation instead of
    # running the search and discovering the bad type afterwards.
    captured, r = _dispatch({"query": "big topic", "sections": "nope",
                             "background": False})
    assert r.get("ok") is False and "sections" in str(r.get("error", "")).lower()
    assert captured["search_calls"] == 0
    assert captured["bind_calls"] == 0


_PAGE_BODY = "Rust forms on bare steel panels when coastal salt spray sits over night."
_TAGGED_PAGE = {"url": "https://a.example/rust-and-salt",
                "title": "Rust and salt", "domain": "a.example",
                "clean": {"body_text": _PAGE_BODY, "title": "Rust and salt"}}


def test_curation_page_carries_section_tags_when_tagged():
    rec = gm._curation_page(dict(_TAGGED_PAGE, section=2,
                                 section_q="how big"), "pg0")
    assert rec["section"] == 2
    assert rec["section_q"] == "how big"


def test_curation_page_omits_section_tags_when_absent_or_wrong_type():
    rec = gm._curation_page(dict(_TAGGED_PAGE), "pg0")
    assert "section" not in rec and "section_q" not in rec
    rec = gm._curation_page(dict(_TAGGED_PAGE, section="2",
                                 section_q=2), "pg0")
    assert "section" not in rec and "section_q" not in rec


def test_write_curation_sections_metadata_in_sections_mode(tmp_path):
    # merge_results (sections.py) is the real producer: mode == "sections",
    # sections[] carries per-section status, pages keep their section tags.
    secs = [{"idx": 1, "q": "how big", "status": "ok", "elapsed_s": 1.0,
             "error": "", "result": {"pages_fetched": []}}]
    res = {"mode": "sections", "sections": secs,
           "all_scraped_pages": [dict(_TAGGED_PAGE, section=1,
                                      section_q="how big")],
           "searches": [], "run_report": {"skipped_pages": []}}
    cpath = gm._write_curation(res, "rust topics", tmp_path / "guide.md")
    data = json.loads(cpath.read_text())
    assert data["sections"] == secs
    assert data["pages"][0]["section"] == 1
    assert data["pages"][0]["section_q"] == "how big"


def test_write_curation_has_no_sections_key_outside_sections_mode(tmp_path):
    res = {"all_scraped_pages": [dict(_TAGGED_PAGE)], "searches": [],
           "run_report": {"skipped_pages": []}}
    cpath = gm._write_curation(res, "rust topics", tmp_path / "guide.md")
    assert "sections" not in json.loads(cpath.read_text())
    # mode matches but the merge produced nothing: the empty list is
    # dropped, never written as an empty promise.
    res = {"mode": "sections", "sections": [],
           "all_scraped_pages": [dict(_TAGGED_PAGE)], "searches": [],
           "run_report": {"skipped_pages": []}}
    cpath = gm._write_curation(res, "rust topics", tmp_path / "guide2.md")
    assert "sections" not in json.loads(cpath.read_text())
