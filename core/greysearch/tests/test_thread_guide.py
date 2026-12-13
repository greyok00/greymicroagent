#!/usr/bin/env python3
"""tests/test_thread_guide.py: thread continuity (owner deep-researcher
integration order 2026-12-13, spec §4).

The optional `thread` tool param: calls sharing a thread id append to ONE
evolving guide (THREAD-<id>-guide.md + THREAD-<id>-curation.json), deduped
by url + content hash of the entry body, capped by GREYSEARCH_THREAD_CAP_KB
(512 KB; rotation to -2.md, never silent truncation), under a sidecar flock
so two concurrent calls cannot lose an append. Evidence is only what a run
produced: deep/sections accepted pages (url, title, decision, first
paragraph, lanes_tried), one-URL scraped pages, search-only ranked rows
marked "[snippet]" under the honesty banner.

All engines faked at the dispatch/worker seam; nothing connects anywhere.
GREYSEARCH_OUT_DIR is pinned in every dispatch-level test so nothing lands
in the repo's live guides tree (same fixture pattern as test_guide_shapes).
"""
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import greysearch_mcp as gm

_BANNER = ("thread evidence may include search-only rows "
           "(snippets; pages not scraped)")


def _thread_file(base: Path, name: str) -> Path:
    d = base / "guides" / f"{datetime.now(timezone.utc):%Y-%m-%d}"
    return d / name


def _thread_paths(base: Path, tid: str) -> dict:
    d = base / "guides" / f"{datetime.now(timezone.utc):%Y-%m-%d}"
    return {"guide": d / f"THREAD-{tid}-guide.md",
            "curation": d / f"THREAD-{tid}-curation.json"}


# ---- evidence fixtures ------------------------------------------------------

_DEEP_PAGE = {"url": "https://a.test/rust", "title": "Rust page",
              "clean": {"body_text": "The first paragraph about coating.\n\n"
                                     "The second paragraph."},
              "relevance": {"decision": "accept", "relevance_score": 0.9},
              "lanes_tried": ["cdp-slot"]}
_DEEP_QUAR = {"url": "https://q.test/leaked", "title": "Quarantined",
              "clean": {"body_text": "Quarantine paragraph."},
              "relevance": {"decision": "quarantine"}}


def _fake_deep(*a, **k):
    return {"question": "rust prevention systems for coastal steel panels",
            "pages_fetched": [dict(_DEEP_PAGE)],
            "all_scraped_pages": [dict(_DEEP_PAGE), dict(_DEEP_QUAR)],
            "skipped_pages": [],
            "findings": [], "sources": ["https://a.test/rust"],
            "run_report": {"accepted_count": 1, "quarantined_count": 1,
                           "rejected_count": 0, "candidate_count": 2,
                           "skipped_pages": []},
            "search_ladder": ["local: delivered 2"],
            "started_ts": time.time(), "judge_ran": True}


_SECTIONS_RECORD = {"mode": "sections",
                    "pages_fetched": [dict(_DEEP_PAGE)],
                    "all_scraped_pages": [dict(_DEEP_PAGE), dict(_DEEP_QUAR)],
                    "skipped_pages": [], "findings": [], "sources": [],
                    "search_ladder": [],
                    "run_report": {"accepted_count": 1,
                                   "quarantined_count": 1,
                                   "rejected_count": 0,
                                   "candidate_count": 2,
                                   "skipped_pages": []}}
_ONE_URL = {"ok": True, "url": "https://vendor.test/page", "domain":
            "vendor.test", "title": "Vendor page",
            "text": "First paragraph about pricing.\n\nSecond paragraph.",
            "chars": 49, "transport": "browser-lane",
            "lanes_tried": ["cdp-slot"]}
_ONE_URL_FAILED = {"ok": False, "url": "https://vendor.test/locked",
                   "domain": "vendor.test", "title": "",
                   "error": "fetch failed: HTTP 403 Forbidden",
                   "chars": 0, "transport": "none",
                   "lanes_tried": ["cdp-slot", "static-proxy-p1.test"]}
_ROWS = [{"title": f"Row {i} on rust", "url": f"https://site{i}.test/r",
          "snippet": f"Lane snippet {i}, verbatim."} for i in (1, 2)]


def _wait_run(rid, timeout=60.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        st = (gm._RUNS.get(rid) or {}).get("status")
        if st in ("done", "failed"):
            return gm._RUNS[rid]
        time.sleep(0.05)
    return gm._RUNS.get(rid) or {}


# ---- thread_append: dedup, shapes, rotation, lock ---------------------------

def test_two_appends_deduped_and_guide_is_byte_stable(tmp_path):
    """The second append of the SAME run evidence appends nothing: the
    return says deduped, the guide file is byte-identical, and the
    curation record still stamps the attempt in its history."""
    base = tmp_path / "tree"
    res = _fake_deep()
    first = gm.thread_append("alpha", res, base, run_id="run-first")
    p = _thread_paths(base, "alpha")
    assert first["appended"] == 1 and first["deduped"] == 0, first
    guide_before = p["guide"].read_bytes()
    second = gm.thread_append("alpha", res, base, run_id="run-second")
    assert second["appended"] == 0, second
    assert second["deduped"] == 1, second
    assert second["rotated"] is False, second
    assert p["guide"].read_bytes() == guide_before
    cur = json.loads(p["curation"].read_text())
    assert [h["run"] for h in cur["history"]] == ["run-first", "run-second"]
    assert len(cur["entries"]) == 1, cur["entries"]
    # stamps live on the entry, so the guide says which call appended it
    assert "run-first" in p["guide"].read_text()


def test_deep_shape_appends_accepted_pages_only(tmp_path):
    base = tmp_path / "tree"
    out = gm.thread_append("shdeep", _fake_deep(), base)
    p = _thread_paths(base, "shdeep")
    assert out["appended"] == 1, out
    text = p["guide"].read_text()
    # the header carries the honesty banner once
    assert text.count(_BANNER) == 1, text[:300]
    # accepted page: url, title, decision, first paragraph
    for needle in ("### Rust page", "- url: https://a.test/rust",
                   "- decision: accept", "The first paragraph about coating."):
        assert needle in text, needle
    # quarantined/rejected pages never append as accepted evidence
    assert "https://q.test/leaked" not in text
    assert "Quarantined" not in text
    cur = json.loads(p["curation"].read_text())
    assert [e["url"] for e in cur["entries"]] == ["https://a.test/rust"]


def test_sections_merged_shape_appends_through_the_accept_filter(tmp_path):
    base = tmp_path / "tree"
    out = gm.thread_append("shsect", _SECTIONS_RECORD, base)
    p = _thread_paths(base, "shsect")
    assert out["appended"] == 1, out
    text = p["guide"].read_text()
    assert "The first paragraph about coating." in text
    assert "https://q.test/leaked" not in text


def test_one_url_shape_appends_the_scraped_page(tmp_path):
    base = tmp_path / "tree"
    out = gm.thread_append("shurl", dict(_ONE_URL), base)
    p = _thread_paths(base, "shurl")
    assert out["appended"] == 1, out
    text = p["guide"].read_text()
    for needle in ("### Vendor page", "- url: https://vendor.test/page",
                   "- chars: 49", "- transport: browser-lane"):
        assert needle in text, needle


def test_one_url_failure_records_the_no_text_scrape(tmp_path):
    base = tmp_path / "tree"
    out = gm.thread_append("shurlf", dict(_ONE_URL_FAILED), base)
    p = _thread_paths(base, "shurlf")
    assert out["appended"] == 1, out
    text = p["guide"].read_text()
    assert "the scrape returned no page text" in text
    assert "HTTP 403 Forbidden" in text
    assert "## Page text" not in text and "### Vendor page" not in text


def test_search_only_rows_are_snippet_marked(tmp_path):
    base = tmp_path / "tree"
    res = {"mode": "search-only (scrape_all=false)",
           "query": "rust prevention", "results": [dict(r) for r in _ROWS]}
    out = gm.thread_append("shrows", res, base)
    p = _thread_paths(base, "shrows")
    assert out["appended"] == 2, out
    text = p["guide"].read_text()
    assert text.count(_BANNER) == 1, text[:300]
    for i in (1, 2):
        assert f"### [snippet] Row {i} on rust" in text, text
        assert f"Lane snippet {i}, verbatim." in text
    cur = json.loads(p["curation"].read_text())
    assert all(e.get("snippet") for e in cur["entries"])


def test_rotation_at_tiny_cap_keeps_every_entry(tmp_path, monkeypatch):
    """GREYSEARCH_THREAD_CAP_KB override: the guide that grew past the cap
    reports the rotated path and rolls to -2.md; the curation record keeps
    every entry regardless (with the rotation marker); never truncated."""
    base = tmp_path / "tree"
    r1 = gm.thread_append("rot", dict(_ONE_URL), base)
    p = _thread_paths(base, "rot")
    assert r1["rotated"] is False, r1
    # cap set to EXACTLY the first guide's size: the next append (any
    # bytes past it) must exceed the cap and rotate; the cap is read per
    # call, so the override rides this call and the ones after
    monkeypatch.setenv("GREYSEARCH_THREAD_CAP_KB",
                       str(p["guide"].stat().st_size / 1024))
    second = dict(_ONE_URL)
    second["url"] = "https://vendor.test/page-two"
    second["title"] = "Second page"
    second["text"] = "Second paragraph block."
    second["chars"] = len(second["text"])
    r2 = gm.thread_append("rot", second, base)
    g2 = base / "guides" / p["guide"].parent.name / "THREAD-rot-guide-2.md"
    assert r2["rotated"] is True, r2
    assert r2["guide_path"] == str(g2), r2
    assert g2.exists()
    assert _BANNER in g2.read_text()
    # the old guide carries the rotation marker; no entry was dropped
    g1_text = p["guide"].read_text()
    assert "THREAD-rot-guide-2.md" in g1_text
    assert "### Vendor page" in g1_text
    cur = json.loads(p["curation"].read_text())
    assert len(cur["entries"]) == 2, cur["entries"]
    assert cur["rotations"] == 1, cur
    assert cur["active_guide"] == "THREAD-rot-guide-2.md", cur
    # a third append continues on the rotated file (the override is
    # lifted: the 512 KB default can no longer rotate a fresh header)
    monkeypatch.delenv("GREYSEARCH_THREAD_CAP_KB", raising=False)
    third = dict(second)
    third["url"] = "https://vendor.test/page-three"
    third["text"] = "Third paragraph block."
    third["chars"] = len(third["text"])
    r3 = gm.thread_append("rot", third, base)
    assert r3["guide_path"] == str(g2), r3
    assert "https://vendor.test/page-three" in g2.read_text()


def test_concurrent_appends_both_survive(tmp_path):
    """flock around read-modify-write: two concurrent thread calls with
    different evidence both land — neither append is lost."""
    base = tmp_path / "tree"
    a = dict(_ONE_URL)
    b = dict(_ONE_URL)
    b["url"] = "https://vendor.test/other"
    b["title"] = "Other page"
    b["text"] = "Other paragraph about plans."
    b["chars"] = 27

    def _append(rec):
        return gm.thread_append("lock", rec, base, run_id="run-x")

    with ThreadPoolExecutor(max_workers=2) as ex:
        outs = list(ex.map(_append, [a, b]))
    assert sum(o["appended"] for o in outs) == 2, outs
    p = _thread_paths(base, "lock")
    text = p["guide"].read_text()
    cur = json.loads(p["curation"].read_text())
    urls = {e["url"] for e in cur["entries"]}
    assert urls == {"https://vendor.test/page",
                    "https://vendor.test/other"}, urls
    assert "### Other page" in text
    assert "### Vendor page" in text
    assert len(cur["history"]) == 2, cur["history"]


def test_empty_evidence_creates_no_files(tmp_path):
    base = tmp_path / "tree"
    out = gm.thread_append("void", {"question": "q", "pages_fetched": []},
                           base)
    assert out["appended"] == 0 and out["deduped"] == 0, out
    assert not (base / "guides").exists() or \
        not list((base / "guides").glob("*/THREAD-void-*"))


def test_header_notes_date_scoping_and_prior_day_ledger(tmp_path):
    """FIX ROUND 1 (review boundary, 2026-12-13): threads are date-scoped
    (guides/<date>/) so a thread crossing UTC midnight restarts without
    cross-day dedup. Every guide header says so (with the curation ledger
    named), and a guide created where a PRIOR day's ledger exists names
    it, so a cross-midnight thread stays discoverable both ways."""
    base = tmp_path / "tree"
    out = gm.thread_append("cd", dict(_ONE_URL), base)
    text = Path(out["guide_path"]).read_text()
    assert "date-scoped" in text, text[:400]
    assert "THREAD-cd-curation.json" in text
    # a prior day's ledger, found by the next day's first append
    past = base / "guides" / "2020-01-01"
    past.mkdir(parents=True)
    (past / "THREAD-cd2-curation.json").write_text(
        json.dumps({"thread_id": "cd2", "entries": [], "history": []}))
    out2 = gm.thread_append("cd2", dict(_ONE_URL), base)
    text2 = Path(out2["guide_path"]).read_text()
    assert "guides/2020-01-01" in text2, text2[:500]
    assert "no cross-day dedup" in text2


def test_undecisioned_pages_render_unjudged(tmp_path):
    """FIX ROUND 1 (review minor, 2026-12-13): a page the judge never
    scored is UNJUDGED in the thread guide — never dressed as 'accept'.
    The dedup hash keys the body, so the wording change only shifts the
    hash boundary for undecisioned shapes; accepted-page entries are
    byte-unchanged (the dedup tests below still pass unchanged)."""
    base = tmp_path / "tree"
    res = {"question": "q",
           "pages_fetched": [{"url": "https://b.test/plain",
                              "title": "Plain page",
                              "clean": {"body_text": "A plain paragraph."}}]}
    out = gm.thread_append("uj", res, base)
    p = _thread_paths(base, "uj")
    assert out["appended"] == 1, out
    text = p["guide"].read_text()
    assert "- decision: unjudged" in text, text
    assert "- decision: accept" not in text


# ---- dispatch + worker wiring ----------------------------------------------

def test_dispatch_one_url_reply_carries_thread_fields(tmp_path, monkeypatch):
    monkeypatch.setenv("GREYSEARCH_OUT_DIR", str(tmp_path / "out"))
    monkeypatch.setattr(gm, "_bind_slot", lambda tid="": ("task-9", "lane"))
    monkeypatch.setattr(gm, "_guarded_url_scrape",
                        lambda url, slot="": dict(_ONE_URL))
    out = gm.dispatch("greysearch", {"url": "https://vendor.test/page",
                                     "thread": "t1"})
    assert out["thread"] == "t1", out
    tr = out["thread_result"]
    assert tr["appended"] == 1 and tr["deduped"] == 0, tr
    assert out["thread_guide_path"].endswith("THREAD-t1-guide.md"), out
    # the append honors the pinned tree (GREYSEARCH_OUT_DIR)
    assert Path(out["thread_guide_path"]).is_file()
    # a second identical call dedups through the SAME dispatch seam
    out2 = gm.dispatch("greysearch", {"url": "https://vendor.test/page",
                                      "thread": "t1"})
    assert out2["thread_result"]["deduped"] == 1, out2["thread_result"]


def test_dispatch_search_only_reply_carries_thread_fields(tmp_path,
                                                          monkeypatch):
    monkeypatch.setenv("GREYSEARCH_OUT_DIR", str(tmp_path / "out"))
    monkeypatch.setattr(gm, "research_search",
                        lambda *a, **k: {"ok": True, "query": "rust",
                                         "results": [dict(r) for r in _ROWS]})
    out = gm.dispatch("greysearch", {"query": "rust", "scrape_all": False,
                                     "thread": "t2"})
    assert out["thread"] == "t2", out
    assert out["thread_result"]["appended"] == 2, out
    guide = Path(out["thread_guide_path"])
    assert guide.is_file()
    text = guide.read_text()
    assert "### [snippet] Row 1 on rust" in text
    assert _BANNER in text


def test_thread_independent_of_focus(tmp_path, monkeypatch):
    monkeypatch.setenv("GREYSEARCH_OUT_DIR", str(tmp_path / "out"))
    monkeypatch.setattr(gm, "_bind_slot", lambda tid="": ("task-9", "lane"))
    monkeypatch.setattr(gm, "_guarded_url_scrape",
                        lambda url, slot="": dict(_ONE_URL))
    out = gm.dispatch("greysearch", {"url": "https://vendor.test/page",
                                     "focus": "info", "thread": "tf"})
    assert out["thread"] == "tf" and "thread_guide_path" in out, out
    out2 = gm.dispatch("greysearch", {"url": "https://vendor.test/page",
                                      "focus": "guide", "thread": "tf",
                                      "write_guide_to": str(tmp_path)})
    assert out2["thread"] == "tf", out2
    assert out2["thread_result"]["deduped"] == 1, out2["thread_result"]


def test_deep_sync_reply_and_bad_thread_type(tmp_path, monkeypatch):
    monkeypatch.setenv("GREYSEARCH_OUT_DIR", str(tmp_path / "out"))
    monkeypatch.setattr(gm, "_execute_deep", _fake_deep)
    binds = []
    monkeypatch.setattr(gm, "_bind_slot",
                        lambda tid="": (binds.append(tid) or
                                        (None, "lane")))
    out = gm.dispatch("greysearch", {
        "query": "rust prevention systems for coastal steel panels",
        "scrape_all": True, "background": False, "thread": "tsync"})
    assert out["thread"] == "tsync", out
    assert out["thread_result"]["appended"] == 1, out
    assert out["thread_guide_path"].endswith("THREAD-tsync-guide.md")

    # the type check is honest and PRE-BINDING: no lane was bound for it
    binds.clear()
    bad = gm.dispatch("greysearch", {"query": "rust", "thread": 7})
    assert bad["ok"] is False and "thread" in str(bad.get("error")), bad
    bad_url = gm.dispatch("greysearch",
                          {"url": "https://x.test/p", "thread": 7})
    assert bad_url["ok"] is False and "thread" in str(bad_url.get("error"))
    assert binds == [], binds


def test_deep_background_run_record_gains_thread_fields(tmp_path,
                                                        monkeypatch):
    monkeypatch.setenv("GREYSEARCH_OUT_DIR", str(tmp_path / "out"))
    monkeypatch.setattr(gm, "_execute_deep", _fake_deep)
    gp = tmp_path / "MASTER-GUIDE-thread.md"
    rid = f"run-thread-{time.time_ns()}"
    fut = gm._BROWSER_EXEC.submit(
        gm._deep_worker, rid, "rust prevention systems for coastal panels",
        None, 5, 1.0, gp, "lane note", None, "off", "", "task-9",
        focus="info", thread_id="trec")
    fut.result(timeout=60)
    rec = _wait_run(rid)
    assert rec.get("status") == "done", rec
    assert rec.get("thread") == "trec", rec
    assert str(rec.get("thread_guide_path") or "").endswith(
        "THREAD-trec-guide.md"), rec
    # health passes the fields through to the digest record
    trimmed = [r for r in gm._trim_runs_for_digest()
               if r.get("thread") == "trec"]
    assert trimmed, gm._trim_runs_for_digest()[-1]
    assert trimmed[-1]["thread_guide_path"].endswith("THREAD-trec-guide.md")
    # fix round 1 (review IMPORTANT, 2026-12-13): a health-polling caller
    # sees the append counts too, not just the path
    assert rec.get("thread_result") == {
        "appended": 1, "deduped": 0, "rotated": False,
        "guide_path": rec["thread_guide_path"]}, rec.get("thread_result")
    assert trimmed[-1]["thread_result"]["appended"] == 1


def test_sections_worker_thread_appends_via_merged_result(tmp_path,
                                                          monkeypatch):
    monkeypatch.setenv("GREYSEARCH_OUT_DIR", str(tmp_path / "out"))
    monkeypatch.setattr(gm, "_execute_deep", _fake_deep)
    gp = tmp_path / "MASTER-GUIDE-sect.md"
    rid = f"run-sect-thread-{time.time_ns()}"
    fut = gm._BROWSER_EXEC.submit(
        gm._sections_worker, rid, [(1, "topic one")],
        "sections: caller-supplied (1)", None, 5, 1.0, gp, "", None, "off",
        "", "info", thread_id="tsect")
    fut.result(timeout=30)
    rec = _wait_run(rid)
    assert rec.get("status") == "done", rec
    assert rec.get("thread") == "tsect", rec
    assert str(rec.get("thread_guide_path") or "").endswith(
        "THREAD-tsect-guide.md"), rec
    tr = rec.get("thread_result") or {}
    assert tr.get("appended") == 1 and tr.get("deduped") == 0, tr
    assert tr.get("guide_path") == rec["thread_guide_path"], tr
    text = Path(rec["thread_guide_path"]).read_text()
    assert "The first paragraph about coating." in text
    assert "https://q.test/leaked" not in text


def test_thread_append_failure_never_fails_the_run(tmp_path, monkeypatch):
    monkeypatch.setattr(gm, "_execute_deep", _fake_deep)
    monkeypatch.setattr(gm, "_bind_slot", lambda tid="": ("task-9", "lane"))
    monkeypatch.setattr(gm, "thread_append",
                        lambda *a, **k: (_ for _ in ()).throw(
                            OSError("disk gone")))
    out = gm.dispatch("greysearch", {
        "query": "rust prevention systems for coastal steel panels",
        "scrape_all": True, "background": False, "thread": "brok",
        "write_guide_to": str(tmp_path / "MASTER-GUIDE-b.md")})
    assert out["curation_path"]
    assert any("thread append failed" in w
               for w in out.get("warnings", [])), out.get("warnings")
