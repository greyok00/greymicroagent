#!/usr/bin/env python3
"""tests/test_guide_shapes.py: shape-tolerant guides + every-shape digest.

The owner deep-researcher integration order 2026-12-13: focus=guide leaves
evidence for EVERY run shape — the one-URL lane leaves a single-source
Master Guide that names what actually ran (provenance header, lanes tried)
and, when the scrape never produced text, carries the failure and nothing
invented; the scrape_all=false search-only lane leaves a sources guide
under the verbatim SEARCH-ONLY EVIDENCE banner (the search lane's own rows,
no captions, no scraped-page claims); and every run shape — one-URL,
search-only, deep, any focus — leaves a small DIGEST-*.md beside the
evidence it produced. Sections runs keep their own SECTIONS-DIGEST and
write no second digest.

All engines faked at the dispatch/worker seam; nothing connects anywhere.
The digest fallback root rides GREYSEARCH_OUT_DIR so nothing lands in the
repo's live guides tree.
"""
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import greysearch_mcp as gm

_BANNER = "SEARCH-ONLY EVIDENCE; PAGES NOT SCRAPED"

_SCRAPE_OK = {"ok": True, "url": "https://vendor.test/page",
              "final_url": "https://vendor.test/page?q=1",
              "title": "Vendor page", "domain": "vendor.test",
              "text": "First paragraph about pricing.\n\n"
                      "Second paragraph about plans.",
              "chars": 49, "truncated": False,
              "transport": "browser-lane", "lanes_tried": ["cdp-slot"]}

_SCRAPE_FAILED = {"ok": False, "url": "https://vendor.test/locked",
                  "domain": "vendor.test",
                  "error": "fetch failed: HTTP 403 Forbidden",
                  "transport": "none",
                  "lanes_tried": ["cdp-slot", "http-fallback-chrome",
                                  "static-proxy-p1.test"]}


def _row(i, with_snippet=True):
    r = {"title": f"Result {i} on rust prevention",
         "url": f"https://site{i}.test/rust",
         "engine": "duckduckgo",
         "relevance": {"decision": "accept", "relevance_score": 50}}
    if with_snippet:
        r["snippet"] = f"Search lane snippet for row {i}, verbatim text."
    return r


# ---- single-source guide: focus=guide on the one-URL lane -----------------

def test_one_url_guide_focus_writes_single_source_guide(tmp_path, monkeypatch):
    monkeypatch.setenv("GREYSEARCH_OUT_DIR", str(tmp_path / "no-digest-here"))
    monkeypatch.setattr(gm, "_bind_slot", lambda tid="": ("task-9", "lane"))
    monkeypatch.setattr(gm, "_guarded_url_scrape",
                        lambda url, slot="": dict(_SCRAPE_OK))
    out = gm.dispatch("greysearch", {
        "url": "https://vendor.test/page", "focus": "guide",
        "write_guide_to": str(tmp_path)})
    gp = tmp_path / "MASTER-GUIDE-vendor-test-page.md"
    assert Path(out["single_source_guide_path"]) == gp, out
    text = gp.read_text()
    # the provenance header is the verbatim pattern: the lane the scrape
    # won on, stamped when it ran
    assert re.search(r"^single-page scrape, lane browser-lane, "
                     r"\d{4}-\d{2}-\d{2}T", text, re.M), text[:400]
    for needle in ("https://vendor.test/page",
                   "final_url: https://vendor.test/page?q=1",
                   "lanes_tried: cdp-slot"):
        assert needle in text, needle
    # the paragraphs are the page's own text, nothing composed
    assert "First paragraph about pricing." in text
    assert "Second paragraph about plans." in text


def test_single_source_guide_records_the_failed_scrape(tmp_path, monkeypatch):
    monkeypatch.setenv("GREYSEARCH_OUT_DIR", str(tmp_path / "no-digest-here"))
    monkeypatch.setattr(gm, "_bind_slot", lambda tid="": ("task-9", "lane"))
    monkeypatch.setattr(gm, "_guarded_url_scrape",
                        lambda url, slot="": dict(_SCRAPE_FAILED))
    out = gm.dispatch("greysearch", {
        "url": "https://vendor.test/locked", "focus": "guide",
        "write_guide_to": str(tmp_path)})
    gp = Path(out["single_source_guide_path"])
    text = gp.read_text()
    # fix round 1 (review minor, 2026-12-13): the title says the page is
    # empty instead of dressing a no-text guide
    assert text.splitlines()[0].endswith(" (no page text)")
    assert "single-page scrape, lane none," in text
    assert "lanes_tried: cdp-slot, http-fallback-chrome, " \
           "static-proxy-p1.test" in text
    assert "fetch failed: HTTP 403 Forbidden" in text
    # NO scraping claims beyond what ran: a scrape without text carries no
    # page-text section and no invented content
    assert "## Page text" not in text
    assert "First paragraph" not in text


def test_real_digest_write_failure_surfaces_a_warning(tmp_path, monkeypatch):
    """FIX ROUND 1 (review Important 1, 2026-12-13): the swallow never hides
    a REAL write failure — the digest target rendered undeliverable (the
    path a directory now stands on) still names the failure on the run and
    leaves digest_path honestly unset, while the run itself completes."""
    monkeypatch.setattr(gm, "_execute_deep", _fake_deep)
    monkeypatch.setattr(gm, "_bind_slot", lambda tid="": ("task-9", "lane"))
    wp = tmp_path / "MASTER-GUIDE-blocked.md"
    # pre-occupy the digest destination with a DIRECTORY: Path.write_text
    # raises IsADirectoryError exactly as a blocked real disk would
    digtarget = tmp_path / "DIGEST-MASTER-GUIDE-blocked.md"
    digtarget.mkdir(parents=True)
    out = gm.dispatch("greysearch", {
        "query": "rust prevention systems for coastal steel panels",
        "scrape_all": True, "background": False, "focus": "info",
        "write_guide_to": str(wp)})
    assert out.get("digest_path") is None, out
    assert any("run digest failed" in str(w)
               for w in out.get("warnings", [])), out.get("warnings")
    assert out["curation_path"]


def test_single_source_guide_honors_explicit_md_write_path(tmp_path,
                                                           monkeypatch):
    monkeypatch.setenv("GREYSEARCH_OUT_DIR", str(tmp_path / "no-digest-here"))
    monkeypatch.setattr(gm, "_bind_slot", lambda tid="": ("task-9", "lane"))
    monkeypatch.setattr(gm, "_guarded_url_scrape",
                        lambda url, slot="": dict(_SCRAPE_OK))
    target = tmp_path / "PAGE-GUIDE.md"
    out = gm.dispatch("greysearch", {
        "url": "https://vendor.test/page", "focus": "guide",
        "write_guide_to": str(target)})
    assert Path(out["single_source_guide_path"]) == target


# ---- sources guide: focus=guide on the scrape_all=false lane --------------

def test_sources_guide_banner_rows_and_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("GREYSEARCH_OUT_DIR", str(tmp_path / "no-digest-here"))
    monkeypatch.setattr(
        gm, "research_search",
        lambda *a, **k: {"ok": True, "query": "rust prevention",
                         "results": [_row(i, i < 25) for i in range(30)],
                         "ladder": ["local: 30"]})
    out = gm.dispatch("greysearch", {
        "query": "rust prevention", "scrape_all": False, "focus": "guide",
        "write_guide_to": str(tmp_path)})
    gp = Path(out["sources_guide_path"])
    assert gp.exists()
    text = gp.read_text()
    lines = text.splitlines()
    assert lines[2] == _BANNER, lines[:6]
    # the row cap is honest: 25 shown, the rest counted, never invented
    assert "Result 24 on rust prevention" in text
    assert "Result 25 on rust prevention" not in text
    assert "5 more ranked rows past the 25-row cap" in text
    # snippets ride exactly as the search lane provided them
    assert "Search lane snippet for row 5, verbatim text." in text
    # and a row whose snippet never arrived shows none — no invented text
    assert "Search lane snippet for row 29" not in text


def test_sources_guide_row_lines_carry_only_lane_facts(tmp_path, monkeypatch):
    monkeypatch.setenv("GREYSEARCH_OUT_DIR", str(tmp_path / "no-digest-here"))
    monkeypatch.setattr(
        gm, "research_search",
        lambda *a, **k: {"ok": True, "query": "rust prevention",
                         "results": [_row(1, False)], "ladder": []})
    out = gm.dispatch("greysearch", {
        "query": "rust prevention", "scrape_all": False, "focus": "guide",
        "write_guide_to": str(tmp_path / "SOURCES.md")})
    gp = Path(out["sources_guide_path"])
    assert gp == tmp_path / "SOURCES.md", gp
    body = gp.read_text().splitlines()
    assert _BANNER in body
    row_line = [ln for ln in body if ln.startswith("1. ")][0]
    assert row_line == ("1. Result 1 on rust prevention — "
                        "https://site1.test/rust")
    # no snippet in the lane's row -> no trailing content in the guide
    assert not body[body.index(row_line) + 1].strip()


# ---- always-digest --------------------------------------------------------

def _fake_deep(*a, **k):
    page = {"url": "https://a.test/rust", "title": "Rust page",
            "decision": "accept",
            "relevance": {"decision": "accept", "relevance_score": 0.8}}
    return {"question": "rust prevention systems for coastal steel panels",
            "pages_fetched": [dict(page)],
            "all_scraped_pages": [dict(page)],
            "skipped_pages": [{"url": "https://skip.test/1",
                               "reason": "403"}],
            "findings": [{"text": "coats matter"}],
            "sources": ["https://a.test/rust"],
            "run_report": {"accepted_count": 1, "quarantined_count": 0,
                           "rejected_count": 0, "candidate_count": 2,
                           "skipped_pages": []},
            "search_ladder": ["local: delivered 2",
                              "searx_fallback merge: +3 (source: instance)"],
            "started_ts": time.time(), "judge_ran": True}


def _wait_run(rid, timeout=30.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        st = (gm._RUNS.get(rid) or {}).get("status")
        if st in ("done", "failed"):
            return gm._RUNS[rid]
        time.sleep(0.05)
    return gm._RUNS.get(rid) or {}


def test_deep_info_focus_leaves_digest_beside_curation(tmp_path, monkeypatch):
    monkeypatch.setattr(gm, "_execute_deep", _fake_deep)
    monkeypatch.setattr(gm, "_bind_slot", lambda tid="": ("task-9", "lane"))
    out = gm.dispatch("greysearch", {
        "query": "rust prevention systems for coastal steel panels",
        "scrape_all": True, "background": False, "focus": "info",
        "write_guide_to": str(tmp_path / "MASTER-GUIDE-d.md")})
    # the curation record is the run's evidence base; the digest sits beside
    cpath = Path(out["curation_path"])
    assert cpath.exists(), out
    dig = tmp_path / "DIGEST-MASTER-GUIDE-d.md"
    dtext = dig.read_text()
    assert "pages accepted: 1" in dtext
    assert "pages skipped: 1" in dtext
    # the lifted-lane summary names the lanes the run was served by
    assert "local: delivered 2" in dtext
    assert "searx_fallback merge: +3 (source: instance)" in dtext
    assert out["digest_path"] == str(dig), out.get("digest_path")


def test_deep_digest_carries_the_fetch_proxy_note(tmp_path, monkeypatch):
    note = ("fetch proxies: no providers (proxy file missing at "
            f"{tmp_path / 'absent.env'})")
    res = _fake_deep()
    res["fetch_proxy_note"] = note

    # worker-level: the _execute_deep result carries the note; the
    # completion record keeps it (review Important (a) 2026-12-13) and
    # the always-digest beside the curation record carries it too
    monkeypatch.setattr(gm, "_execute_deep", lambda *a, **k: res)
    gp = tmp_path / "MASTER-GUIDE-proxy.md"
    rid = f"run-digest-{time.time_ns()}"
    fut = gm._BROWSER_EXEC.submit(
        gm._deep_worker, rid, "rust prevention systems for coastal panels",
        None, 5, 1.0, gp, "lane note", None, "off", "", "task-9",
        focus="info")
    fut.result(timeout=60)
    rec = _wait_run(rid)
    assert rec.get("status") == "done", rec
    assert rec.get("fetch_proxy_note") == note, rec
    # the health digest serves every record field, so the note rides it
    trimmed = [r for r in gm._trim_runs_for_digest()
               if r.get("fetch_proxy_note") == note]
    assert trimmed, gm._trim_runs_for_digest()[-1]
    dtext = (tmp_path / "DIGEST-MASTER-GUIDE-proxy.md").read_text()
    assert f"fetch_proxy_note: {note}" in dtext


def test_one_url_info_focus_leaves_digest(tmp_path, monkeypatch):
    out_root = tmp_path / "out"
    monkeypatch.setenv("GREYSEARCH_OUT_DIR", str(out_root))
    monkeypatch.setattr(gm, "_bind_slot", lambda tid="": ("task-9", "lane"))
    monkeypatch.setattr(gm, "_guarded_url_scrape",
                        lambda url, slot="": dict(_SCRAPE_OK))
    out = gm.dispatch("greysearch", {"url": "https://vendor.test/page"})
    dig = out_root / "DIGEST-MASTER-GUIDE-vendor-test-page.md"
    dtext = dig.read_text()
    assert out["digest_path"] == str(dig)
    assert "url: https://vendor.test/page" in dtext
    assert "transport: browser-lane" in dtext
    assert "lanes_tried: cdp-slot" in dtext
    assert "chars: 49" in dtext


def test_search_only_info_focus_leaves_digest_with_the_note(
        tmp_path, monkeypatch):
    note = "fetch proxies: no providers (proxy file missing)"
    out_root = tmp_path / "out"
    monkeypatch.setenv("GREYSEARCH_OUT_DIR", str(out_root))
    monkeypatch.setattr(
        gm, "research_search",
        lambda *a, **k: {"ok": True, "query": "rust prevention",
                         "results": [_row(1), _row(2)], "ladder": [],
                         "fetch_proxy_note": note})
    out = gm.dispatch("greysearch", {"query": "rust prevention",
                                     "scrape_all": False})
    dig = out_root / "DIGEST-MASTER-GUIDE-rust-prevention.md"
    dtext = dig.read_text()
    assert out["digest_path"] == str(dig)
    assert "query: rust prevention" in dtext
    assert "result rows: 2" in dtext
    assert f"fetch_proxy_note: {note}" in dtext


def test_sections_run_writes_no_second_digest(tmp_path, monkeypatch):
    monkeypatch.setattr(gm, "_execute_deep", _fake_deep)
    gp = tmp_path / "MASTER-GUIDE-topic.md"
    rid = f"run-sect-{time.time_ns()}"
    fut = gm._BROWSER_EXEC.submit(
        gm._sections_worker, rid, [(1, "topic one")],
        "sections: caller-supplied (1)", None, 5, 1.0, gp, "", None, "off",
        "", "info")
    fut.result(timeout=30)
    rec = _wait_run(rid)
    assert rec.get("status") == "done", rec
    # the SECTIONS digest is the run's digest: the always-digest skips
    assert (tmp_path / "SECTIONS-DIGEST-MASTER-GUIDE-topic.md").exists()
    assert not list(tmp_path.glob("DIGEST-*.md")), list(tmp_path.glob("*"))


def test_failed_digest_write_never_fails_the_run(tmp_path, monkeypatch):
    monkeypatch.setattr(gm, "_execute_deep", _fake_deep)
    monkeypatch.setattr(gm, "_bind_slot", lambda tid="": ("task-9", "lane"))
    monkeypatch.setattr(gm, "write_run_digest",
                        lambda result: (_ for _ in ()).throw(
                            OSError("disk gone")))
    out = gm.dispatch("greysearch", {
        "query": "rust prevention systems for coastal steel panels",
        "scrape_all": True, "background": False, "focus": "info",
        "write_guide_to": str(tmp_path / "MASTER-GUIDE-d2.md")})
    assert out["curation_path"]
    assert any("run digest failed" in w for w in out.get("warnings", [])), \
        out.get("warnings")
