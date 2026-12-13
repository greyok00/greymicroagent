"""tests/test_sections_digest.py: the always-written SECTIONS digest.

Records are merge_results' shape (task 2, e8331c6): idx/q/status/elapsed_s/
error/result per record, where result is the real research_deep result —
pages_fetched is the accepted corpus only (research_integration 3430), so the
digest's page count is the section's accepted count. A result-less section
(failed / not_reached / no_pages) still renders its zeros honestly.
"""

from pathlib import Path
from sections import write_sections_digest, digest_path_for

RECORDS = [
    {"idx": 1, "q": "Arizona process server fees", "status": "ok",
     "elapsed_s": 200.0, "error": "",
     "result": {"pages_fetched": [
         {"url": "https://azcourts.gov/x.pdf", "title": "ACJA 7-204",
          "decision": "accept"},
         {"url": "https://apse.test/ce", "title": "CE hours",
          "decision": "accept"}],
        "skipped_pages": [{"url": "https://blocked.test", "reason": "403"}],
        "findings": [{"text": "fee unpublished", "section": 1},
                     {"text": "10 CE hours", "section": 1}]}},
    {"idx": 2, "q": "Iowa PI license", "status": "failed",
     "elapsed_s": 300.0, "error": "watchdog: over budget+240s", "result": None},
]


def test_digest_path_for_md_target(tmp_path: Path):
    wp = tmp_path / "MASTER-GUIDE-some-topic.md"
    assert digest_path_for(wp) == \
        tmp_path / "SECTIONS-DIGEST-MASTER-GUIDE-some-topic.md"


def test_digest_path_for_dir_target(tmp_path: Path):
    wp = tmp_path / "customdir"
    wp.mkdir()
    assert digest_path_for(wp) == wp / "SECTIONS-DIGEST.md"


def test_digest_path_for_bare_name_without_suffix():
    # a bare name (no .md) rides the dir branch: write_guide_to strings that
    # _resolve_guide_path would turn into <name>/MASTER-GUIDE-<slug>.md
    assert digest_path_for("myguide") == Path("myguide/SECTIONS-DIGEST.md")


def test_digest_written_and_sections_visible(tmp_path: Path):
    p = write_sections_digest(
        RECORDS, "sections: caller-supplied (2)",
        tmp_path / "SECTIONS-DIGEST-x.md")
    body = Path(p).read_text(encoding="utf-8")
    assert "SECTIONS DIGEST" in body and "caller-supplied (2)" in body
    assert "Arizona process server fees" in body
    assert "https://azcourts.gov/x.pdf" in body
    assert "status: failed" in body and "watchdog" in body
    assert "2 page(s), 2 finding(s)" in body
    assert "0 page(s), 0 finding(s)" in body  # the failed section, honestly


def test_not_reached_and_no_pages_render_zeros(tmp_path: Path):
    recs = [
        {"idx": 1, "q": "wall capped topic", "status": "not_reached",
         "elapsed_s": 0.0, "error": "total wall cap 300.0s reached",
         "result": None},
        {"idx": 2, "q": "thin topic", "status": "no_pages", "elapsed_s": 45.0,
         "error": "deep engine returned zero accepted pages", "result": None},
    ]
    p = write_sections_digest(recs, "sections: markers (2)",
                              tmp_path / "SECTIONS-DIGEST-zeros.md")
    body = Path(p).read_text(encoding="utf-8")
    assert "status: not_reached" in body and "total wall cap 300.0s reached" in body
    assert "status: no_pages" in body \
        and "deep engine returned zero accepted pages" in body
    assert body.count("pages: 0 page(s), 0 finding(s)") == 2


def test_page_lines_capped_at_12_with_omission_marker(tmp_path: Path):
    pages = [{"url": f"https://p.test/{i}", "title": f"p{i}",
              "decision": "accept"} for i in range(15)]
    recs = [{"idx": 1, "q": "fat topic", "status": "ok", "elapsed_s": 1.0,
             "error": "", "result": {"pages_fetched": pages, "findings": [],
                                     "skipped_pages": []}}]
    p = write_sections_digest(recs, "sections: cap",
                              tmp_path / "SECTIONS-DIGEST-cap.md")
    body = Path(p).read_text(encoding="utf-8")
    assert body.count("https://p.test/") == 12
    assert "3 more page(s) hidden past the 12-line cap" in body
    assert "https://p.test/14" not in body


def test_lanes_tried_compact_at_end_of_page_line(tmp_path: Path):
    recs = [{"idx": 1, "q": "laned topic", "status": "ok", "elapsed_s": 1.0,
             "error": "",
             "result": {"pages_fetched": [
                 {"url": "https://x.test/1", "title": "T1",
                  "lanes_tried": ["searxng-local", "searx-space"]}],
                 "findings": [], "skipped_pages": []}}]
    p = write_sections_digest(recs, "sections: lanes",
                              tmp_path / "SECTIONS-DIGEST-lanes.md")
    body = Path(p).read_text(encoding="utf-8")
    assert "T1 — https://x.test/1 (lanes_tried: searxng-local+searx-space)" in body


def test_long_lanes_tried_capped_at_60_chars(tmp_path: Path):
    recs = [{"idx": 1, "q": "long lanes", "status": "ok", "elapsed_s": 1.0,
             "error": "",
             "result": {"pages_fetched": [
                 {"url": "https://x.test/2", "title": "T2",
                  "lanes_tried": [f"lane-{i}-very-long-name-part" for i in range(4)]}],
                 "findings": [], "skipped_pages": []}}]
    p = write_sections_digest(recs, "sections: long lanes",
                              tmp_path / "SECTIONS-DIGEST-longlanes.md")
    body = Path(p).read_text(encoding="utf-8")
    line = [ln for ln in body.split("\n") if "lanes_tried: " in ln and "T2" in ln][0]
    stamp = line.split("lanes_tried: ", 1)[1].rstrip(")")
    assert len(stamp) == 60


def test_decision_from_real_relevance_stamp(tmp_path: Path):
    # real pages_fetched entries carry decision inside the nested relevance
    # dict (research_integration 1469), not top-level; both shapes render
    recs = [{"idx": 1, "q": "real shape", "status": "ok", "elapsed_s": 1.0,
             "error": "",
             "result": {"pages_fetched": [
                 {"url": "https://real.test/1", "title": "R1",
                  "relevance": {"decision": "accept", "relevance_score": 90}}],
                 "findings": [], "skipped_pages": []}}]
    p = write_sections_digest(recs, "sections: real shape",
                              tmp_path / "SECTIONS-DIGEST-real.md")
    body = Path(p).read_text(encoding="utf-8")
    assert "R1 — https://real.test/1 [accept]" in body


def test_digest_write_failure_returns_none(tmp_path: Path):
    blocker = tmp_path / "notadir"
    blocker.write_text("regular file blocks the digest parent", encoding="utf-8")
    p = write_sections_digest(RECORDS, "sections: blocked",
                              blocker / "SECTIONS-DIGEST.md")
    assert p is None
