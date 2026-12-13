# tests/test_progress_cli.py: per-run progress record + CLI bar render.
# Owner order 2026-12-12 (lane-resilience task 6): an in-session bar that
# updates — render-only view (progressbar.py), run-record payload, no portal.
import json

import greysearch_mcp as gm
from progressbar import fmt


def test_render_bar_shape():
    line = fmt(42, "scraped")
    # brief drift note: the brief's assertion "%]" never matched its own
    # fmt snippet (the render puts a space after the track: "] 42%"); the
    # snippet is the binding artifact, so the shape asserted here is the
    # one that snippet renders.
    assert line.startswith("\r")
    assert "]  42%" in line and "scraped" in line


def test_render_bar_width_and_clamp():
    # the bar track is exactly `width` cells; pct clamps to 0..100 so a bad
    # stage number can never render a negative or overfull track.
    assert fmt(0, "s", width=10).count("-") == 10
    assert fmt(50, "s", width=10).count("#") == 5
    assert fmt(140, "s", width=10).count("#") == 10
    assert fmt(-9, "s", width=10).count("-") == 10
    assert "150%" not in fmt(150, "s") and "  0%" in fmt(-9, "s")
    assert "tail" in fmt(50, "s", tail="tail")


def test_render_bar_line_length_fixed():
    # label holds 24 chars and pct is a fixed 3 digits, so a long label
    # cannot push the line past the terminal it redraws in: the width is
    # 2 (\r[) + 24 (track) + 2 (] ) + 3 (%) + 2 (% ) + 24 (label) = 57.
    line = fmt(10, "x" * 80)
    assert len(line) == 57 and line.count("x") == 24


def test_run_record_progress_field(monkeypatch, tmp_path):
    # _set_run accepts a progress payload; health passes it through
    monkeypatch.setattr(gm, "_RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(gm, "_RUNS", {})
    gm._set_run("run-progress-test", query="q", status="running",
                progress={"stage": "scraped", "pct": 42, "done": 8,
                          "total": 19, "url": "https://x.test/ab"})
    assert gm._RUNS["run-progress-test"]["progress"]["pct"] == 42


def test_run_record_progress_persisted(monkeypatch, tmp_path):
    # the run JSON on disk is what a health call in another lane reads, so
    # the record must carry the same payload it shows in-process.
    monkeypatch.setattr(gm, "_RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(gm, "_RUNS", {})
    gm._set_run("run-progress-disk", query="q", status="running",
                progress={"stage": "judged", "pct": 55, "done": 3,
                          "total": 5, "url": "https://x.test/cd"})
    data = json.loads(
        (tmp_path / "runs" / "run-progress-disk.json").read_text())
    assert data["progress"]["pct"] == 55


def test_digest_carries_progress(monkeypatch):
    # _trim_runs_for_digest swaps search_ladder for a ladder line and clips
    # the guide preview; every other field — progress with it — rides
    # through unchanged, which is how the health digest picks the bar up.
    monkeypatch.setattr(gm, "_RUNS", {
        "run-progress-digest": {"query": "q", "status": "running",
                                "started_ts": 1.0,
                                "progress": {"stage": "scraped", "pct": 42,
                                             "done": 8, "total": 19,
                                             "url": "https://x.test/ab"}}})
    out = gm._trim_runs_for_digest()
    rec = next(r for r in out if r.get("progress"))
    assert rec["progress"]["pct"] == 42
    assert rec["progress"]["stage"] == "scraped"


def test_progress_snapshot_derives_per_run_stage_events():
    # greysearch_mcp._progress_snapshot mirrors the _progress_write rules
    # (owner conky order 2026-12-07) on the same raw stage data, per run:
    # searching pins 3, search_done pins 10, scraping ramps toward 97,
    # done pins 100, and the numbers never go backwards inside a run.
    assert gm._progress_snapshot("searching", {})["pct"] == 3
    snap = gm._progress_snapshot("search_done", {"pool": 19})
    assert snap["pct"] == 10 and snap["total"] == 19
    snap = gm._progress_snapshot("scraped", {"n": 8, "url": "https://x/1"},
                                 prev=snap)
    assert snap["pct"] == 44 and snap["done"] == 8
    snap = gm._progress_snapshot("judged", {"judged_so_far": 9}, prev=snap)
    assert snap["pct"] == 48 and snap["done"] == 9
    assert gm._progress_snapshot("done", {"accepted": 4}, prev=snap)["pct"] == 100


def test_progress_snapshot_clips_url_and_survives_garbage():
    snap = gm._progress_snapshot("scraped", {"n": 1, "url": "u/" * 80})
    assert len(snap["url"]) == 90
    # a hostile or partial stage payload is view-only: it derives from prev
    # (pct 50 = 10 + 80*3/6 against the carried total) and never raises.
    prev = {"stage": "scraped", "pct": 40, "done": 3, "total": 6, "url": ""}
    assert gm._progress_snapshot(None, None, prev=prev)["pct"] == 50


def test_deep_worker_threads_progress_to_run_record(monkeypatch, tmp_path):
    # the seam end to end: _deep_worker builds the callback, _execute_deep
    # hands it to research_deep's progress_cb, engine _emit stage events
    # (owner 2026-12-12) land in the run record mid-flight and at done.
    monkeypatch.setattr(gm, "_RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(gm, "_RUNS", {})
    run_id = "run-progress-e2e"
    seen = {}

    def fake_deep(query, **kwargs):
        cb = kwargs["progress_cb"]
        seen.update(kwargs)
        cb("searching", {"question": query[:120]})
        assert gm._RUNS[run_id]["progress"]["pct"] == 3
        cb("search_done", {"pool": 19})
        cb("scraped", {"n": 8, "url": "https://x.test/ab"})
        mid = gm._RUNS[run_id]["progress"]
        assert mid["pct"] == 44 and mid["total"] == 19
        assert mid["url"].endswith("ab") and mid["done"] == 8
        cb("done", {"accepted": 3, "scraped": 8, "elapsed_s": 1.0})
        return {"pages_fetched": [{"url": f"https://x.test/{i}"}
                                  for i in range(3)],
                "skipped_pages": [], "sources": ["https://x.test/0"],
                "findings": [], "searches": [], "search_ladder": [],
                "run_report": {"quality_warnings": [], "skipped_pages": [],
                               "accepted_count": 3, "quarantined_count": 0,
                               "rejected_count": 0, "candidate_count": 3,
                               "accepted_sources": ["https://x.test/0"]},
                "fill_lane": None, "judge_ran": False}

    monkeypatch.setattr(gm, "research_deep", fake_deep)
    monkeypatch.setattr(gm, "_post_run_passes",
                        lambda result, *a, **k: result)
    gm._deep_worker(run_id, "q", None, 10, 60.0, tmp_path / "guide.md",
                    "task slot assigned: task-9 (port 9309)", pinned=None,
                    search_proxy="off", tier="deep", slot="", focus="rag")
    rec = gm._RUNS[run_id]
    assert rec["progress"]["pct"] == 100
    assert rec["progress"]["stage"] == "done"
    # seam repair regression: the watch submit used to hand the tier string
    # to progress_cb and the lane string to tier; the run must receive a
    # callable at progress_cb, the run's own slot, and the caller's focus
    # (the focus commit rode the slot positional — record showed "info").
    assert callable(seen["progress_cb"]) and seen["slot"] == ""
    assert rec["focus"] == "rag"


# ---- run events trail (realtime console seam) -----------------------------

def test_progress_events_trail_written_and_served(monkeypatch, tmp_path):
    monkeypatch.setattr(gm, "_RUNS_DIR", tmp_path / "runs")
    gm._set_run("run-ev-test", started_ts=123.0)
    gm._set_run("run-ev-test", progress={"stage": "searching", "pct": 3,
                                         "done": 0, "total": 0,
                                         "question": "passport fees"})
    gm._set_run("run-ev-test", progress={"stage": "scraped", "pct": 50,
                                         "done": 2, "total": 4,
                                         "url": "https://example.test/page"})
    p = tmp_path / "runs" / "run-ev-test.events.jsonl"
    assert p.exists()
    lines = p.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    ev0 = json.loads(lines[0])
    assert ev0["question"] == "passport fees"
    assert gm._RUNS["run-ev-test"]["events_n"] == 2
    tail = gm._run_events_tail("run-ev-test")
    assert len(tail) == 2
    assert "searching" in tail[0] and "passport fees" in tail[0]
    assert "scraped" in tail[1] and "example.test/page" in tail[1]
    digest = gm._trim_runs_for_digest()
    rec = [r for r in digest if r.get("events_path")
           and r["events_path"].endswith("run-ev-test.events.jsonl")]
    assert rec and "passport fees" in rec[-1]["events_tail"][0]


def test_events_cap_stops_appending(monkeypatch, tmp_path):
    monkeypatch.setattr(gm, "_RUNS_DIR", tmp_path / "runs")
    gm._RUNS.clear()
    gm._set_run("run-ev-cap", started_ts=1.0, events_n=gm._EVENTS_MAX_LINES + 1)
    gm._set_run("run-ev-cap", progress={"stage": "searching", "pct": 3})
    assert not (tmp_path / "runs" / "run-ev-cap.events.jsonl").exists()


def test_progress_snapshot_passes_question_and_accepted():
    snap = gm._progress_snapshot("searching", {"question": "renew a passport"})
    assert snap["question"] == "renew a passport"
    snap2 = gm._progress_snapshot("done", {"accepted": 3, "scraped": 5,
                                           "pool": 5})
    assert snap2["accepted"] == 3
    assert "question" not in snap2
