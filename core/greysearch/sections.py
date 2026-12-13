#!/usr/bin/env python3
"""sections.py: run-level section decomposition for the greysearch tool.

Spec: docs/superpowers/specs/2026-12-12-greysearch-section-decomposition-design.md
(owner revs 2-4). NO model calls: the calling model splits multi-topic
prompts at its layer and passes sections=[...]; this module only applies
the explicit list, rule-only marker fallback, per-section merging, and the
digest writer. Single-topic runs keep today's exact code paths."""

import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, List, Optional, Tuple

SECTION_LIMIT = max(1, int(os.environ.get("GREYSEARCH_MAX_SECTIONS", "") or 12))
# owner spec 2026-12-12: the cap is GREYSEARCH_MAX_SECTIONS; the short-prompt
# threshold is GREYSEARCH_SECTION_SHORT_TOKENS, counted as whitespace word
# tokens on the raw prompt.
_SHORT_TOKENS = max(2, int(os.environ.get("GREYSEARCH_SECTION_SHORT_TOKENS", "") or 30))

_MARKERS = (
    re.compile(r"\s*·\s*"),   # " · " midline separator
    re.compile(r"\n+"),
)


def _tok_count(q: str) -> int:
    return len([t for t in re.split(r"\s+", q.strip()) if t])


def _clean(q: str) -> List[str]:
    out = []
    for raw in _MARKERS[0].split(q):
        for line in re.split(r"\n+", raw):
            s = line.strip()
            s = re.sub(r"^(?:\d+[.)]\s*|[-*]\s*|#{1,6}\s*)", "", s)
            if s:
                out.append(s)
    return out


def split_sections(query: str, explicit: Any) -> Tuple[List[Tuple[int, str]], str]:
    # Spec revision 2 (owner 2026-12-12): caller-supplied sections win; the
    # tool never calls a model of any kind in this path. A non-list explicit
    # value (older client, typo) is ignored, not an error.
    if isinstance(explicit, (list, tuple)):
        qs = [str(x).strip() for x in explicit if str(x).strip()]
        note = f"sections: caller-supplied ({len(qs)})"
        dropped = max(0, len(qs) - SECTION_LIMIT)
        if dropped:
            qs = qs[:SECTION_LIMIT]
            note += f"; {dropped} dropped past GREYSEARCH_MAX_SECTIONS={SECTION_LIMIT}"
        return list(enumerate(qs, 1)), note
    # Spec item 2 (owner 2026-12-12): explicit structure wins second, ranked
    # above the short-token threshold — both brief marker prompts are under
    # 30 tokens and must still split, so the marker pass runs first.
    qs = _clean(str(query or ""))
    if len(qs) >= 2:
        dropped = max(0, len(qs) - SECTION_LIMIT)
        if dropped:
            qs = qs[:SECTION_LIMIT]
            note = (f"sections: rule-split by markers ({len(qs)}); "
                    f"{dropped} dropped past cap")
        else:
            note = f"sections: rule-split by markers ({len(qs)})"
        return list(enumerate(qs, 1)), note
    # Spec item 3 (owner 2026-12-12): short prompt with no marker structure
    # passes through; the run proceeds exactly as today with zero sections.
    if _tok_count(str(query or "")) <= _SHORT_TOKENS:
        return [], "single: short prompt passthrough (no sectioning)"
    # Spec item 4 (owner 2026-12-12): no LLM fallback ever. Long prose with
    # no markers runs as one topic, with a note telling the caller it can
    # resupply the split via sections=[...] on the next call.
    return [], ("single: long prose with no markers ran as one topic; the "
                "caller can split it and pass sections=[...] next time")


def tag_page(page: dict, idx: int, q: str) -> dict:
    """Tag one evidence page with its section (1-based) and section question.

    Tagging only ADDS the two section fields: a page's existing keys
    (title, lanes_tried, relevance, ...) are the lane wave's stamps and are
    never stripped."""
    page["section"] = int(idx)
    page["section_q"] = str(q)[:200]
    return page


_EMPTY_RUN_REPORT = {"accepted_count": 0, "quarantined_count": 0,
                     "rejected_count": 0, "candidate_count": 0,
                     "skipped_pages": []}


def merge_results(records: List[dict], tier: str = "") -> dict:
    """One result dict in the exact shape _deep_worker/_post_run_passes
    consume. Section records ride top-level 'sections'; counts are honest
    sums; a section's failure never inflates another's numbers.

    Element shapes mirror the real research_deep result (research_integration
    run_report build): findings and skipped_pages stay the same list-of-dicts
    the guide/curation passes iterate; every dict gains a section tag via
    setdefault, so a lanes_tried stamp already present on any record
    survives. run_report.skipped_pages is merged as a LIST of dicts — the
    reader site (greysearch_mcp _set_run) indexes s.get("reason") on dicts.

    Count sources (review 2026-12-12: no double count): accepted_count is
    the number of pages actually tagged into the merged corpus (the same
    number _refresh_run_report recomputes from pages_fetched after the
    merge); quarantined_count, rejected_count and candidate_count are sums
    of each section's own run_report — the only honest source, since a
    section's rejections never appear in its accepted corpus. A section
    with no result still owns one candidate: its question was attempted.
    """
    pages: List[dict] = []
    skipped: List[dict] = []
    findings: List[dict] = []
    sources: List[str] = []
    ladder: List[str] = []
    rr = {k: v for k, v in _EMPTY_RUN_REPORT.items()}
    started = None
    judge = False
    secs_out = []
    for rec in records:
        idx, q, status, err = rec["idx"], rec["q"], rec["status"], rec.get("error") or ""
        secs_out.append({"idx": idx, "q": q, "status": status,
                         "elapsed_s": round(float(rec.get("elapsed_s") or 0.0), 1),
                         "error": err})
        res = rec.get("result")
        if not isinstance(res, dict):
            rr["candidate_count"] += 1 if status == "failed" else 0
            continue
        started = res.get("started_ts") if started is None else min(started, res.get("started_ts") or started)
        for p in (res.get("pages_fetched") or []):
            if isinstance(p, dict):
                pages.append(tag_page(p, idx, q))
        for sp in (res.get("skipped_pages") or []):
            if isinstance(sp, dict):
                sp.setdefault("section", idx)
                skipped.append(sp)
        r2 = res.get("run_report") or {}
        if isinstance(r2, dict):
            for k in ("quarantined_count", "rejected_count", "candidate_count"):
                try:
                    rr[k] += int(r2.get(k) or 0)
                except (TypeError, ValueError):
                    pass
            for s in (r2.get("skipped_pages") or []):
                rr["skipped_pages"].append(s)
        for f in (res.get("findings") or []):
            if isinstance(f, dict):
                f.setdefault("section", idx)
                findings.append(f)
        for s in (res.get("sources") or []):
            sources.append(str(s))
        for line in (res.get("search_ladder") or []):
            ladder.append(f"[section {idx}] {line}")
        if res.get("judge_ran"):
            judge = True
    rr["accepted_count"] = len(pages)
    return {"mode": "sections", "sections": secs_out,
            "pages_fetched": pages, "skipped_pages": skipped,
            "findings": findings, "sources": sources,
            "search_ladder": ladder, "run_report": rr,
            "started_ts": started if started is not None else 0.0,
            "tier": tier, "judge_ran": judge}


_DIGEST_PAGE_LINES = 12
# owner spec 2026-12-12: the digest lists at most 12 page lines per section so
# a fat section cannot bury the next section's evidence; the dropped remainder
# rides an explicit count line, never a silent cut.
_DIGEST_LANES_STAMP = 60


def _lanes_stamp(lanes: Any) -> str:
    """Compact "lane+lane" render of a page's lanes_tried stamp (owner order
    2026-12-12), hard-capped so one page's lane list cannot bloat the digest.
    Anything unlistable renders as empty."""
    try:
        raw = [str(x).strip() for x in (list(lanes) if lanes else [])]
    except TypeError:
        return ""
    return "+".join([s for s in raw if s])[:_DIGEST_LANES_STAMP]


def digest_path_for(write_path) -> Path:
    """Digest destination for a sectioned run's write_path (owner spec
    2026-12-12, SECTIONS-DIGEST always written). A .md write target — every
    path _guide_output_path/_resolve_guide_path produce, including the -2/-3
    names _unique_derived_target derives — puts the digest beside it as
    SECTIONS-DIGEST-<stem>.md; a directory (or bare name without suffix,
    which _resolve_guide_path would treat as a dir) carries it as
    SECTIONS-DIGEST.md inside."""
    wp = Path(str(write_path or ""))
    if wp.suffix == ".md":
        return wp.parent / f"SECTIONS-DIGEST-{wp.stem}.md"
    return wp / "SECTIONS-DIGEST.md"


def write_sections_digest(records: List[dict], note: str,
                          digest_path) -> Optional[Path]:
    """ALWAYS written in sections mode, including info focus (spec rev 2/3
    fix for the counts-only gap: the caller could not judge per-topic
    coverage from research's findings count alone). Per section: question,
    status+elapsed, error, page/findings/skip counts and up to
    _DIGEST_PAGE_LINES page lines — plus an honest rest-count line when more
    pages exist than the cap shows. A section with no result (failed,
    not_reached, no_pages) renders its zeros and its error, it never
    vanishes.

    Page 'decision' falls back to the nested relevance stamp the real
    accepted corpus carries (research_integration 1469: pages_fetched has
    decision == "accept" under page["relevance"], the top-level key in
    tests/fixtures wins when present). pages_fetched is the accepted corpus
    only, so the page count IS the section's accepted count.

    Returns the written path, or None when the write fails: the digest is
    evidence, not load-bearing — a blocked write must never fail the run
    (merge_results' payload stays the source of truth)."""
    try:
        dp = Path(str(digest_path))
        dp.parent.mkdir(parents=True, exist_ok=True)
        lines = [f"# SECTIONS DIGEST — {len(records or [])} section(s)",
                 "",
                 f"splitter: {note}",
                 "",
                 f"generated: "
                 f"{datetime.now(timezone.utc).isoformat(timespec='seconds')}",
                 ""]
        for rec in records or []:
            res = rec.get("result") if isinstance(rec, dict) else None
            res = res if isinstance(res, dict) else {}
            pages = [p for p in (res.get("pages_fetched") or [])
                     if isinstance(p, dict)]
            finds = [f for f in (res.get("findings") or []) if isinstance(f, dict)]
            skipped = [s for s in (res.get("skipped_pages") or [])
                       if isinstance(s, dict)]
            err = str(rec.get("error") or "")
            try:
                elapsed = round(float(rec.get("elapsed_s") or 0.0), 1)
            except (TypeError, ValueError):
                elapsed = 0.0
            lines += [f"## Section {rec.get('idx')}: "
                      f"{rec.get('q') or '(no question)'}",
                      "",
                      f"status: {rec.get('status')} ({elapsed}s)"
                      + (f" — error: {err}" if err else ""),
                      "",
                      f"pages: {len(pages)} page(s), {len(finds)} finding(s), "
                      f"{len(skipped)} skip(s)",
                      ""]
            for p in pages[:_DIGEST_PAGE_LINES]:
                title = str(p.get("title") or "") or p.get("url") or "(untitled)"
                rel = p.get("relevance") if isinstance(p.get("relevance"), dict) \
                    else {}
                dec = p.get("decision") or (rel.get("decision") or "")
                stamp = _lanes_stamp(p.get("lanes_tried"))
                lines.append(
                    f"- {title} — {p.get('url')}"
                    + (f" [{dec}]" if dec else "")
                    + (f" (lanes_tried: {stamp})" if stamp else ""))
            if len(pages) > _DIGEST_PAGE_LINES:
                lines.append(f"- ... {len(pages) - _DIGEST_PAGE_LINES} more "
                             f"page(s) hidden past the "
                             f"{_DIGEST_PAGE_LINES}-line cap")
            if err:
                lines.append(f"- raw error: {err}")
            lines.append("")
        dp.write_text("\n".join(lines), encoding="utf-8")
        return dp
    except Exception:
        return None
