#!/usr/bin/env python3
"""tests/test_sections_worker.py: dispatch -> worker -> health, no browser.

Worker + routing land together (plan 2026-12-12 task 5; the task-6 smoke
moved here since the e2e shape is the worker's contract). _execute_deep is
monkeypatched, so no search lane and no browser is ever touched: the deep
engine's real result shape (research_integration run) is faked with
all_scraped_pages included, the curation pass runs for real, and the run
record / digest / curation record are asserted against the landed
sections.py semantics: per-section statuses are honest, nothing is
silently dropped, and the merged payload feeds the exact
_deep_worker/_post_run_passes consumer shape.

The lane binder is faked on dispatch-level tests (the real binder writes
the cross-process slot registry); worker-level tests submit straight to
the executor exactly as a background run does.
"""
import json
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import greysearch_mcp as gm


@pytest.fixture(autouse=True)
def _digest_root_isolated(tmp_path, monkeypatch):
    """The always-digest's fallback root rides GREYSEARCH_OUT_DIR (fix
    round 1, 2026-12-13): the dispatch-level search-only/deep fakes here
    run the real digest path, and without this pin its day-dir fallback
    lands digest junk in the live guides tree. Explicit write_guide_to
    assertions in this file are unaffected."""
    monkeypatch.setenv("GREYSEARCH_OUT_DIR", str(tmp_path / "digest-root"))

_PAGE = {"url": "https://ok.test/rust", "title": "rust page",
         "decision": "accept", "relevance": {"decision": "accept",
                                             "relevance_score": 0.8}}


def _fake_execute_deep(q, categories=None, max_results=5, budget=1.0,
                       pinned=None, search_proxy=None, progress=None,
                       tier="", slot=""):
    """The real research_deep contract in miniature, keyed by question:
    the wedge question raises (a section's engine failure), the empty
    question returns zero accepted pages, everything else returns one
    accepted page + one quarantined read + one fill surplus page."""
    q = str(q)
    if callable(progress):
        progress("search_done", {"pool": 2})
        progress("scraped", {"n": 2, "url": _PAGE["url"]})
        progress("judged", {"judged_so_far": 2})
    if "fail section" in q:
        raise RuntimeError("lane wedge")
    if "empty section" in q:
        return {"pages_fetched": [], "skipped_pages": [
                    {"url": "https://skip.test/1", "reason": "403"}],
                "findings": [], "sources": [], "search_ladder":
                    ["local: nothing"],
                "run_report": {"accepted_count": 0, "quarantined_count": 0,
                               "rejected_count": 2, "candidate_count": 2,
                               "skipped_pages": []},
                "started_ts": time.time(), "judge_ran": True, "tier": tier}
    res = {
        "pages_fetched": [dict(_PAGE)],
        "all_scraped_pages": [
            dict(_PAGE),
            {"url": "https://ok.test/quarantined", "title": "q page",
             "decision": "quarantine",
             "relevance": {"decision": "quarantine", "relevance_score": 0.3}}],
        "fill_curation_surplus": [
            {"url": "https://ok.test/surplus", "title": "fill page"}],
        "skipped_pages": [{"url": "https://skip.test/1",
                           "reason": "403"}],
        "findings": [{"text": "rust needs coats", "section": 0}],
        "sources": ["https://ok.test/rust"],
        "search_ladder": ["local: delivered 2"],
        "run_report": {"accepted_count": 1, "quarantined_count": 1,
                       "rejected_count": 0, "candidate_count": 2,
                       "skipped_pages": []},
        "started_ts": time.time(), "judge_ran": True, "tier": tier,
    }
    return res


def _run_worker(secs, note="sections: caller-supplied (2)",
                tmp_path=None, monkeypatch=None, exec_deep=None,
                slot_note="", budget=1.0, **extra):
    monkeypatch.setattr(gm, "_execute_deep", exec_deep or _fake_execute_deep)
    gp = tmp_path / "MASTER-GUIDE-test-topic.md"
    rid = f"run-test-{time.time_ns()}"
    fut = gm._BROWSER_EXEC.submit(
        gm._sections_worker, rid, secs, note, None, 5, budget,
        gp, slot_note, None, "off", "", "info", **extra)
    return fut, rid, gp


def test_worker_records_ok_failed_and_curation(tmp_path, monkeypatch):
    fut, rid, gp = _run_worker(
        [(1, "topic one"), (2, "fail section topic")],
        tmp_path=tmp_path, monkeypatch=monkeypatch)
    fut.result(timeout=30)
    rec = gm._RUNS[rid]
    assert rec["mode"] == "sections"
    assert rec["status"] == "done"
    secs = rec["sections"]
    assert [s["status"] for s in secs] == ["ok", "failed"]
    # the failed section's error is the engine's own words, verbatim
    assert "RuntimeError: lane wedge" in secs[1]["error"]
    assert rec["pages_ok"] == 1 and rec["pages_skipped"] == 1
    assert rec["findings"] >= 1
    assert rec["sections_done"] == rec["sections_total"] == 2
    digest = tmp_path / "SECTIONS-DIGEST-MASTER-GUIDE-test-topic.md"
    assert digest.exists() and "fail section topic" in digest.read_text()
    cpath = Path(rec["curation_path"])
    data = json.loads(cpath.read_text())
    # the curation record rides the richer per-section read set (the
    # merged all_scraped_pages + fill surplus), every page tagged
    assert data["sections"][1]["status"] == "failed"
    urls = {p["url"]: p for p in data["pages"]}
    assert set(urls) == {"https://ok.test/rust", "https://ok.test/quarantined",
                         "https://ok.test/surplus"}
    assert all(p["section"] == 1 for p in urls.values())


def test_worker_plumb_falls_back_to_accepted_pages(tmp_path, monkeypatch):
    # an engine result without all_scraped_pages keeps the curation record
    # alive: the tagged accepted corpus is the fallback, never None.
    def _no_corpus(q, categories=None, max_results=5, budget=1.0,
                   pinned=None, search_proxy=None, progress=None,
                   tier="", slot=""):
        base = _fake_execute_deep(q, categories, max_results, budget,
                                  pinned, search_proxy, progress, tier, slot)
        if isinstance(base, dict) and "pages_fetched" in base:
            base.pop("all_scraped_pages", None)
            base.pop("fill_curation_surplus", None)
        return base
    fut, rid, gp = _run_worker([(1, "topic one")], tmp_path=tmp_path,
                               monkeypatch=monkeypatch, exec_deep=_no_corpus)
    fut.result(timeout=30)
    rec = gm._RUNS[rid]
    assert rec["status"] == "done" and rec["pages_ok"] == 1
    assert Path(rec["curation_path"]).exists()


def test_worker_zero_accepted_is_no_pages_honestly(tmp_path, monkeypatch):
    fut, rid, gp = _run_worker([(1, "empty section")], tmp_path=tmp_path,
                               monkeypatch=monkeypatch)
    fut.result(timeout=30)
    rec = gm._RUNS[rid]
    # honest misses only: completion, not failure (review round 1)
    assert rec["status"] == "done" and "error" not in rec
    sec = rec["sections"][0]
    assert sec["status"] == "no_pages"
    assert sec["error"] == "deep engine returned zero accepted pages"
    assert rec["pages_ok"] == 0


def test_worker_zero_ok_with_failures_is_failed(tmp_path, monkeypatch):
    # review round 1 (2026-12-12): zero accepted + >=1 real failure is a
    # FAILED run, distinguishable in health without reading sections[]
    fut, rid, gp = _run_worker(
        [(1, "fail section topic"), (2, "fail section again")],
        tmp_path=tmp_path, monkeypatch=monkeypatch)
    fut.result(timeout=30)
    rec = gm._RUNS[rid]
    assert rec["status"] == "failed"
    assert "0 of 2 section(s) accepted a page (2 failed)" in rec["error"]
    assert [s["status"] for s in rec["sections"]] == ["failed", "failed"]


def test_worker_failed_plus_no_pages_is_failed(tmp_path, monkeypatch):
    fut, rid, gp = _run_worker(
        [(1, "empty section"), (2, "fail section topic")],
        tmp_path=tmp_path, monkeypatch=monkeypatch)
    fut.result(timeout=30)
    rec = gm._RUNS[rid]
    assert rec["status"] == "failed"
    assert "0 of 2 section(s)" in rec["error"]
    # the merged payload still exists and names its own status
    res = fut.result(timeout=1)
    assert res["status"] == "failed" and "error" in res


def test_worker_marks_lane_and_passes_tid(tmp_path, monkeypatch):
    # review round 1 (2026-12-12), _inline_deep parity: the mark is taken
    # around the loop on the tid parsed out of the registry note, and the
    # engine's slot param gets the TID, not the note string
    seen = {}

    def _capturing_deep(q, categories=None, max_results=5, budget=1.0,
                        pinned=None, search_proxy=None, progress=None,
                        tier="", slot=""):
        seen["slot_param"] = slot
        seen["active"] = dict(gm._SLOT_ACTIVE)
        return _fake_execute_deep(q, categories, max_results, budget,
                                  pinned, search_proxy, progress, tier,
                                  slot)
    fut, rid, gp = _run_worker(
        [(1, "topic one")], tmp_path=tmp_path, monkeypatch=monkeypatch,
        exec_deep=_capturing_deep,
        # the real registry note shape: the bound tid is named mid-note
        slot_note="task slot assigned: task-5 (port 9230, registry "
                  "written); skipped: slot task-3 :9353 owned by live "
                  "session (pid 1)")
    fut.result(timeout=30)
    assert seen["slot_param"] == "task-5"
    assert seen["active"].get("task-5") == 1
    rec = gm._RUNS[rid]
    assert rec["status"] == "done" and rec["mode"] == "sections"
    # the mark is released in finally: the lane is bindable again
    assert gm._SLOT_ACTIVE.get("task-5", 0) == 0


def test_worker_not_reached_past_total_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("GREYSEARCH_SECTION_TOTAL_SECONDS", "60")
    # floor patched low so the spent-wall guard (review round 2) stays
    # quiet at the 1s caller budget and this test keeps testing the cap
    # branch, not the guard
    monkeypatch.setattr(gm, "_SECTION_WALL_FLOOR_BUDGET_S", 2.0)
    real_time = time.time
    state = {"warp": False}

    def fake_time():
        # the first section runs on real time; every reading after its
        # engine call is +500s, so the second section's cap check fails
        return real_time() + (500.0 if state["warp"] else 0.0)
    monkeypatch.setattr(gm.time, "time", fake_time)

    def _warping_deep(q, categories=None, max_results=5, budget=1.0,
                      pinned=None, search_proxy=None, progress=None,
                      tier="", slot=""):
        state["warp"] = True
        return _fake_execute_deep(q, categories, max_results, budget,
                                  pinned, search_proxy, progress, tier, slot)
    fut, rid, gp = _run_worker([(1, "topic one"), (2, "topic two"),
                                (3, "topic three")], tmp_path=tmp_path,
                               monkeypatch=monkeypatch,
                               exec_deep=_warping_deep)
    fut.result(timeout=30)
    secs = gm._RUNS[rid]["sections"]
    assert secs[0]["status"] == "ok"
    assert [s["status"] for s in secs[1:]] == ["not_reached", "not_reached"]
    assert "total wall cap 60s reached" in secs[1]["error"]
    # nothing silently dropped: even the unreached sections carried a
    # page budget of zero work and a reason
    assert secs[2]["q"] == "topic three"


def test_worker_wall_cap_shrinks_budget_to_reach_all_sections(
        tmp_path, monkeypatch):
    # wall-aware budgets (owner order 2026-12-13, live verification
    # run-20261213-024416): ten sections plus a wall cap the caller's full
    # budget cannot fit means the worker shrinks every pending section's
    # budget instead of recording the tail not_reached — the whole split
    # still reaches, the engine actually receives the shrunk budget, and
    # one knobs_note + ladder line state the shrink out loud (the
    # not_reached gate itself never moves).
    monkeypatch.setenv("GREYSEARCH_SECTION_TOTAL_SECONDS", "100")
    monkeypatch.setattr(gm, "_SECTION_WALL_FLOOR_BUDGET_S", 2.0)
    seen = []

    def _budget_spy(q, categories=None, max_results=5, budget=1.0,
                    pinned=None, search_proxy=None, progress=None,
                    tier="", slot=""):
        seen.append((str(q), budget))
        return _fake_execute_deep(q, categories, max_results, budget,
                                  pinned, search_proxy, progress, tier,
                                  slot)
    secs = [(i, f"topic {i}") for i in range(1, 11)]
    fut, rid, gp = _run_worker(secs, tmp_path=tmp_path,
                               monkeypatch=monkeypatch,
                               exec_deep=_budget_spy, budget=100.0)
    fut.result(timeout=30)
    rec = gm._RUNS[rid]
    # nothing dropped: all ten sections have a real record, none
    # not_reached, and their budgets are not the caller's full 100s
    assert [s["status"] for s in rec["sections"]] == ["ok"] * 10
    assert "not_reached" not in json.dumps(rec["sections"])
    assert rec["sections_done"] == rec["sections_total"] == 10
    assert rec["status"] == "done"
    assert len(seen) == 10
    assert all(b < 100.0 for _q, b in seen)
    assert all(b >= 2.0 for _q, b in seen)
    # the first shrink is the honest one: at loop start remaining was
    # ~100s for 10 sections, so the caller's 100s budget becomes
    # (100 - 30 grace) / 10 ≈ 7s for the first section in line
    _q0, _b0 = seen[0]
    assert 6.0 < _b0 <= 7.0
    # one knobs_note line + the ladder line: same sentence, shrink named
    _note = rec.get("knobs_note", "")
    assert "auto-shrunk to 7s/section to fit the 100s wall cap" in _note
    ladder = list(rec.get("search_ladder") or [])
    assert "auto-shrunk to 7s/section to fit the 100s wall cap" in ladder[-1]
    assert sum("auto-shrunk" in line for line in
               "\n".join(ladder).split("\n")) == 1


def test_worker_generous_wall_cap_leaves_budget_alone(
        tmp_path, monkeypatch):
    # the generous side of the same law: a cap the full caller budgets fit
    # inside never shrinks — no knobs_note, no ladder line, and the engine
    # receives the caller's budget verbatim.
    monkeypatch.setenv("GREYSEARCH_SECTION_TOTAL_SECONDS", "3600")
    seen = []

    def _budget_spy(q, categories=None, max_results=5, budget=1.0,
                    pinned=None, search_proxy=None, progress=None,
                    tier="", slot=""):
        seen.append((str(q), budget))
        return _fake_execute_deep(q, categories, max_results, budget,
                                  pinned, search_proxy, progress, tier,
                                  slot)
    secs = [(i, f"topic {i}") for i in range(1, 11)]
    fut, rid, gp = _run_worker(secs, tmp_path=tmp_path,
                               monkeypatch=monkeypatch,
                               exec_deep=_budget_spy, budget=90.0)
    fut.result(timeout=30)
    rec = gm._RUNS[rid]
    assert [s["status"] for s in rec["sections"]] == ["ok"] * 10
    assert rec["sections_done"] == rec["sections_total"] == 10
    assert rec["status"] == "done"
    assert [b for _q, b in seen] == [90.0] * 10
    assert rec.get("knobs_note", "") == ""
    assert "auto-shrunk" not in json.dumps(rec)


def test_worker_spent_wall_records_unstartable_not_reached(tmp_path,
                                                           monkeypatch):
    # review round 2 (2026-12-13): once the remaining wall is under the
    # floor budget for every pending section, the floor-clamped shrink
    # would still spend floor x pending past the cap — so the wall is
    # treated as spent: the unstartable sections are recorded not_reached
    # before any shrink, and the shrink keeps applying only to the
    # genuinely pending sections that still fit inside the wall.
    monkeypatch.setenv("GREYSEARCH_SECTION_TOTAL_SECONDS", "400")
    real_time = time.time
    state = {"warp": 0.0}

    def fake_time():
        return real_time() + state["warp"]
    monkeypatch.setattr(gm.time, "time", fake_time)
    seen = []

    def _drifting_deep(q, categories=None, max_results=5, budget=1.0,
                       pinned=None, search_proxy=None, progress=None,
                       tier="", slot=""):
        seen.append((str(q), budget))
        # each engine call eats a chunk of the wall: the first leaves
        # ~150s for 2 sections (inside the caller budget, outside it), the
        # second leaves ~30s — under the 60s floor for the one still
        # pending section
        state["warp"] += 250.0 if len(seen) == 1 else 120.0
        return _fake_execute_deep(q, categories, max_results, budget,
                                  pinned, search_proxy, progress, tier,
                                  slot)
    fut, rid, gp = _run_worker(
        [(1, "topic one"), (2, "topic two"), (3, "topic three")],
        tmp_path=tmp_path, monkeypatch=monkeypatch,
        exec_deep=_drifting_deep, budget=100.0)
    fut.result(timeout=30)
    rec = gm._RUNS[rid]
    secs = rec["sections"]
    # (a) the later shrink (s2's floor-clamped 60s) applied only to the
    # genuinely pending sections: s3 never reached the engine at all
    assert seen == [("topic one", 100.0), ("topic two", 60.0)]
    # (b) the spent-wall record carries the honest reason with the count
    assert secs[2]["status"] == "not_reached"
    assert secs[2]["error"] == ("wall spent: remaining wall below floor "
                                "budget for 1 section(s)")
    assert secs[2]["elapsed_s"] == 0.0
    assert "result" not in secs[2]
    # nothing silently dropped: all three carry a record, the run finishes
    # done (the two ok sections are real), and the shrink is stated once
    assert rec["sections_done"] == rec["sections_total"] == 3
    assert rec["status"] == "done"
    _note = rec.get("knobs_note", "")
    assert "auto-shrunk to 60s/section to fit the 400s wall cap" in _note
    assert "not_reached" not in secs[0]["status"] + secs[1]["status"]


def test_watchdog_reaps_wedged_section_and_continues(tmp_path, monkeypatch):
    # final review fix wave (2026-12-12): a wedged CDP thread cannot be
    # stopped by the engine's internal deadlines, so each section rides a
    # one-shot executor watched at budget + grace; on timeout the orphan
    # slot browser is reaped, the section is recorded failed, and the
    # remaining sections still run.
    monkeypatch.setattr(gm, "_SECTION_WATCHDOG_GRACE_S", 0.1)
    reaps = []
    monkeypatch.setattr(gm, "_reap_orphan_browser",
                        lambda tid, port: reaps.append((tid, port)) or True)
    import browser_ports as _bp
    monkeypatch.setattr(_bp, "resolve", lambda task, **k: {"port": 9230})
    # the event only ends the leaked worker thread's life quickly (the
    # unreapable executor thread outlives the run, same as deepwatch)
    _release = threading.Event()

    def _wedging_deep(q, categories=None, max_results=5, budget=1.0,
                      pinned=None, search_proxy=None, progress=None,
                      tier="", slot=""):
        if "wedge section" in str(q):
            _release.wait(timeout=30)  # wedged CDP thread, never returns
            return {}
        return _fake_execute_deep(q, categories, max_results, budget,
                                  pinned, search_proxy, progress, tier,
                                  slot)
    fut, rid, gp = _run_worker(
        [(1, "wedge section"), (2, "fail section topic"),
         (3, "topic one")],
        tmp_path=tmp_path, monkeypatch=monkeypatch, exec_deep=_wedging_deep,
        slot_note="task slot assigned: task-5 (port 9230, registry written)")
    fut.result(timeout=60)
    _release.set()  # end the leaked wedge thread's life promptly
    secs = gm._RUNS[rid]["sections"]
    assert [s["status"] for s in secs] == ["failed", "failed", "ok"]
    # the wedged section's verbatim watchdog error, with the effective grace
    assert "watchdog: section over budget+0s (lane wedged); orphan " \
           "browser reaped" in secs[0]["error"]
    # the reap used the bound tid + the resolve()d port, once
    assert reaps == [("task-5", 9230)]
    # remaining sections recorded after the wedge (nothing left unrecorded)
    assert secs[2]["status"] == "ok"
    assert gm._RUNS[rid]["sections_done"] == gm._RUNS[rid]["sections_total"] == 3
    # the record is bindable again after the run
    assert gm._SLOT_ACTIVE.get("task-5", 0) == 0
    # completion with one ok section: the failed rule only fires at zero ok
    _status = gm._RUNS[rid]["status"]
    assert _status == "done"


def test_watchdog_wedge_completing_zero_ok_is_failed(tmp_path, monkeypatch):
    # the failed rule after a wedge: every section failed (one wedged, one
    # wedged for real), zero accepted -> run failed, not done
    monkeypatch.setattr(gm, "_SECTION_WATCHDOG_GRACE_S", 0.1)
    monkeypatch.setattr(gm, "_reap_orphan_browser", lambda tid, port: True)
    import browser_ports as _bp
    monkeypatch.setattr(_bp, "resolve", lambda task, **k: {"port": 9230})
    _release = threading.Event()

    def _wedging_deep(q, categories=None, max_results=5, budget=1.0,
                      pinned=None, search_proxy=None, progress=None,
                      tier="", slot=""):
        if "fail section" in str(q):
            _release.wait(timeout=30)
            return {}
        raise RuntimeError("lane wedge")
    fut, rid, gp = _run_worker(
        [(1, "wedge section"), (2, "fail section topic")],
        tmp_path=tmp_path, monkeypatch=monkeypatch, exec_deep=_wedging_deep,
        slot_note="task slot assigned: task-5 (port 9230, registry written)")
    fut.result(timeout=60)
    _release.set()
    rec = gm._RUNS[rid]
    assert [s["status"] for s in rec["sections"]] == ["failed", "failed"]
    assert rec["status"] == "failed"
    assert "0 of 2 section(s) accepted a page (2 failed)" in rec["error"]


def test_concurrency_request_beyond_one_recorded_honestly(tmp_path,
                                                          monkeypatch):
    monkeypatch.setenv("GREYSEARCH_SECTION_CONCURRENCY", "3")
    fut, rid, gp = _run_worker([(1, "topic one"), (2, "topic two")],
                               tmp_path=tmp_path, monkeypatch=monkeypatch)
    fut.result(timeout=30)
    note = gm._RUNS[rid].get("knobs_note", "")
    assert "clamped to 1" in note and "process-wide lane" in note
    assert gm._RUNS[rid]["status"] == "done"


def test_worker_progress_seam_rides_each_section(tmp_path, monkeypatch):
    seen = []
    fut, rid, gp = _run_worker([(1, "topic one"), (2, "fail section topic")],
                               tmp_path=tmp_path, monkeypatch=monkeypatch,
                               progress_cb=lambda s, d: seen.append(s))
    fut.result(timeout=30)
    rec = gm._RUNS[rid]
    # engine events forwarded AND the run record's live bar carries the
    # section prefix from the same seam _deep_worker uses
    assert "search_done" in seen and "judged" in seen
    assert rec["progress"]["pct"] == 100
    assert rec["progress"]["stage"] == "s2/2 failed"
    assert rec["current_section"]["idx"] == 2
    assert rec["sections_done"] == 2


def test_dispatch_routes_sections_background(tmp_path, monkeypatch):
    monkeypatch.setattr(gm, "_execute_deep", _fake_execute_deep)
    monkeypatch.setattr(gm, "_bind_slot", lambda tid="": ("task-7", "lane note"))
    out = gm.dispatch("greysearch", {
        "query": "outer question",
        "sections": ["topic one", "fail section topic"],
        "write_guide_to": str(tmp_path / "MASTER-GUIDE-topic.md"),
        "search_proxy": "off"})
    assert out["ok"] is True and out["mode"] == "sections"
    assert out["splitter"] == "sections: caller-supplied (2)"
    assert "sections[]" in out["how_to_check"]
    assert out["slot"] == "lane note"
    rid = out["run_id"]
    deadline = time.time() + 20
    while time.time() < deadline and gm._RUNS[rid].get("status") == "running":
        time.sleep(0.05)
    rec = gm._RUNS[rid]
    assert rec["status"] == "done"
    assert [s["status"] for s in rec["sections"]] == ["ok", "failed"]
    assert rec["splitter"] == "sections: caller-supplied (2)"
    # health passthrough: the trimmed digest serves the whole record, so
    # mode + sections[] reach greysearch_health untouched (trimmed rows
    # carry the record fields, keyed by their query here)
    trimmed = [r for r in gm._trim_runs_for_digest()
               if r.get("query") == "outer question"
               and r.get("splitter") == "sections: caller-supplied (2)"]
    assert trimmed and trimmed[0]["mode"] == "sections"
    assert [s["status"] for s in trimmed[0]["sections"]] == ["ok", "failed"]


def test_dispatch_background_false_blocks_and_shapes(tmp_path, monkeypatch):
    monkeypatch.setattr(gm, "_execute_deep", _fake_execute_deep)
    monkeypatch.setattr(gm, "_bind_slot", lambda tid="": ("task-8", "lane note"))
    out = gm.dispatch("greysearch", {
        "query": "outer question",
        "sections": ["topic one", "empty section"],
        "write_guide_to": str(tmp_path / "MASTER-GUIDE-topic.md"),
        "search_proxy": "off", "background": False})
    # the blocking lane answers with the shaped merged payload
    assert out["mode"] == "sections"
    assert [s["status"] for s in out["sections"]] == ["ok", "no_pages"]
    assert out["pages_fetched"][0]["section"] == 1
    assert gm._RUNS[out["run_id"]]["status"] == "done"


def test_dispatch_bad_section_entries_error_without_binding(monkeypatch):
    def sentinel_bind(tid=""):
        raise AssertionError("a lane must never be bound on this error")
    monkeypatch.setattr(gm, "_bind_slot", sentinel_bind)
    monkeypatch.setattr(gm, "_execute_deep", _fake_execute_deep)
    r = gm.dispatch("greysearch", {"query": "outer question",
                                   "sections": ["good", 7]})
    assert r.get("ok") is False
    assert r["error"] == "sections entries must be strings"
    r = gm.dispatch("greysearch", {"query": "outer question",
                                   "sections": ["  ", ""]})
    assert r.get("ok") is False
    assert "at least one" in r["error"]


def test_search_only_with_sections_says_what_happened(monkeypatch):
    # review round 1 (2026-12-12): explicit scrape_all=false wins over a
    # supplied split, and the search-only return says so — it never
    # pretends the sections ran.
    monkeypatch.setattr(gm, "_bind_slot",
                        lambda tid="": (_ for _ in ()).throw(
                            AssertionError("a lane must never be bound")))
    monkeypatch.setattr(gm, "_execute_deep",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("deep must not run")))
    monkeypatch.setattr(gm, "research_search",
                        lambda *a, **k: {"ok": True, "results": []})
    out = gm.dispatch("greysearch", {"query": "outer question",
                                     "sections": ["topic one"],
                                     "scrape_all": False})
    assert str(out.get("mode", "")).startswith("search-only")
    assert "was not executed as sections" in out.get("sections_note", "")
    # no sections arg, no warning key: single-topic search-only today
    out2 = gm.dispatch("greysearch", {"query": "outer question",
                                      "scrape_all": False})
    assert "sections_note" not in out2


def test_dispatch_splits_marker_prompt_without_sections_key(tmp_path,
                                                            monkeypatch):
    # no sections arg, no other shape: an explicitly marked prompt
    # rule-splits (no model, no call) instead of running one deep topic
    monkeypatch.setattr(gm, "_execute_deep", _fake_execute_deep)
    monkeypatch.setattr(gm, "_bind_slot", lambda tid="": ("task-9", "lane note"))
    out = gm.dispatch("greysearch", {
        "query": "Arizona process server fees · Iowa PI license",
        "scrape_all": True,
        "write_guide_to": str(tmp_path / "MASTER-GUIDE-az.md"),
        "background": False})
    assert out["mode"] == "sections"
    assert "rule-split by markers (2)" in out["splitter"]
    assert [s["q"] for s in out["sections"]] == \
        ["Arizona process server fees", "Iowa PI license"]
