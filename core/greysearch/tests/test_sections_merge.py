"""tests/test_sections_merge.py: merged result shape _deep_worker consumes.

The test record mirrors the REAL research_deep result (research_integration
3438): findings is a list of fact dicts, run_report.skipped_pages is a list
of {url, decision, reason} dicts, pages carry the lane wave's lanes_tried
stamps. tag_page may only ADD section fields; merge never strips keys.
"""

from sections import merge_results, tag_page


def _res(i, q, pages=1, findings=2, ok=True, err=""):
    r = {
        "pages_fetched": [
            {"url": f"https://e{i}.com/{j}", "title": f"p{i}",
             "lanes_tried": [f"task-{i}"]} for j in range(pages)],
        "skipped_pages": [
            {"url": f"https://s{i}.com", "decision": "quarantined",
             "reason": "x"}],
        "findings": [
            {"text": f"f{i}-{j}", "lanes_tried": [f"task-{i}"]}
            for j in range(findings)],
        "sources": [f"src{i}"], "search_ladder": [f"sec{i}: local delivered"],
        "run_report": {
            "accepted_count": pages, "quarantined_count": 0,
            "rejected_count": 2, "candidate_count": pages + 1,
            "skipped_pages": [
                {"url": f"https://s{i}.com", "decision": "quarantined",
                 "reason": "x"}],
        },
        "started_ts": 100.0 + i, "judge_ran": ok, "tier": "deep",
    }
    if not ok:
        r = _res(i, q) | {"failed": True, "error": err}
    return r


def test_tag_and_field_shape():
    p = {"url": "https://a.com"}
    tag_page(p, 2, "Iowa PI license")
    assert p["section"] == 2 and p["section_q"] == "Iowa PI license"


def test_tag_preserves_existing_keys():
    # the lane wave stamps lanes_tried on pages; tagging must never strip it
    p = {"url": "https://a.com", "lanes_tried": ["task-1"], "title": "t"}
    tag_page(p, 1, "q")
    assert p["lanes_tried"] == ["task-1"] and p["title"] == "t"


def test_merge_honest_sums_and_status():
    records = [
        {"idx": 1, "q": "q one", "status": "ok", "elapsed_s": 10.0,
         "error": "", "result": _res(0, "q one", pages=2, findings=3)},
        {"idx": 2, "q": "q two", "status": "failed", "elapsed_s": 5.0,
         "error": "watchdog", "result": None},
        {"idx": 3, "q": "q three", "status": "not_reached", "elapsed_s": 0.0,
         "error": "total wall cap", "result": None},
    ]
    m = merge_results(records, tier="deep")
    assert m["mode"] == "sections"
    assert len(m["pages_fetched"]) == 2
    assert len(m["findings"]) == 3
    assert m["run_report"]["accepted_count"] == 2
    assert m["run_report"]["quarantined_count"] == 0
    assert m["run_report"]["rejected_count"] == 2
    # candidate = 3 from section 1's pool + the failed section's own attempt
    assert m["run_report"]["candidate_count"] == 4
    assert m["judge_ran"] is True
    assert len(m["sections"]) == 3
    assert m["sections"][1]["status"] == "failed"
    assert m["sections"][2]["status"] == "not_reached"
    assert m["tier"] == "deep"
    assert m["started_ts"] == 100.0
    # evidence pages keep their lane stamps and gain section tags
    assert m["pages_fetched"][0]["lanes_tried"] == ["task-0"]
    assert m["pages_fetched"][0]["section"] == 1
    assert m["pages_fetched"][0]["section_q"] == "q one"
    assert m["findings"][0]["lanes_tried"] == ["task-0"]
    assert m["findings"][0]["section"] == 1
    # top-level skipped (list of dicts, real shape) is preserved + tagged
    assert m["skipped_pages"][0]["section"] == 1
    assert m["skipped_pages"][0]["reason"] == "x"


def test_merge_all_failed_is_zero_not_crash():
    records = [{"idx": 1, "q": "q", "status": "failed", "elapsed_s": 1.0,
                "error": "e", "result": None}]
    m = merge_results(records, tier="deep")
    assert m["pages_fetched"] == [] and len(m["findings"]) == 0
    assert m["run_report"]["accepted_count"] == 0
    assert m["run_report"]["candidate_count"] == 1
    assert m["started_ts"] == 0.0 and m["judge_ran"] is False
    assert m["sections"][0]["status"] == "failed"
