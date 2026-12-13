#!/usr/bin/env python3
"""
greysearch - the one web researcher MCP server, usable from any MCP client.

Exposes exactly two tools:

- greysearch          the researcher: deep search + scrape + Master Guide by
                      default (background-task behaviour: the call returns
                      run_id + guide path immediately, the run continues in a
                      thread, greysearch_health reports the finished digest);
                      one-URL scrape via url=; ranked search-only via
                      scrape_all=false. Every deep run is auto-assigned a
                      conflict-free browser task slot; a slot another live
                      client holds is never taken.
- greysearch_health   diagnostics + background-run status/digests + slot map.

Removed tool names (greyscrape, greysearch_engines, research_search,
research_scrape, research_deep, research_sites, research_task_registry) are
NOT listed in TOOLS any more; calling one returns a dict naming the exact
greysearch(...) call to use instead, so stale habits self-heal on the first
try instead of looping.

The search lane ladder is automatic inside one call: local SearXNG (:8888)
first, then searx.space public instances, then direct keyless lanes.
Scraping always runs through the ONE browser assigned to the caller's task
slot; standing behavior rules live in this repo's configuration, never in
this file.

MCP name: greysearch
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, TimeoutError as _FutTimeout
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).parent))

_BANNED_SEARCH_MARKERS = (
    "chatgpt.com", "api.openai.com", "openai.azure.com", ":13200",
    "g4f", "tavily", "serper", "brave-search", "brave_search",
    "api.firecrawl.dev", "firecrawl-mcp",
)

def _guard_search_lane() -> None:
    """Refuse to start if a banned search endpoint is reachable in env/config.

    Checks env vars for banned endpoints. The greysearch MCP itself never
    calls these; this is a tripwire so a future edit or env var that
    re-introduces a banned lane crashes at import."""
    for var in ("FIRECRAWL_API_KEY", "TAVILY_API_KEY",
                "SERPER_API_KEY", "BRAVE_API_KEY", "OPENAI_API_KEY",
                "GREYSEARCH_URL", "SEARXNG_URL"):
        val = (os.environ.get(var) or "").lower()
        if not val:
            continue
        for marker in _BANNED_SEARCH_MARKERS:
            if marker in val:
                raise RuntimeError(
                    f"greysearch AUDIT GUARD: banned search endpoint in "
                    f"{var}={val!r} (marker {marker!r}). greysearch is the "
                    f"ONLY researcher; general model-client lanes "
                    f"(OpenAI/g4f/ChatGPT) and paid search lanes "
                    f"(Tavily/Serper/Brave/Firecrawl) are forbidden by "
                    f"design.")

_guard_search_lane()

import research_integration as research_bridge
from research_integration import (
    get_bridge, research_scrape, research_search, research_deep)
from searxng_integrated import SearXNGEngineManager
import proxy_mode as _proxy_mode
try:
    import keys as research_keys
except Exception:
    research_keys = None

import pipeline_sites as pipeline

DEFAULT_MAX_RESULTS = 10
MAX_RESULTS_HARD_CAP = 40
_TIER_CAPS = {"brief": (5, 300.0), "standard": (6, 420.0),
              "deep": (9, 540.0), "report": (16, 900.0)}
_LINKS_PER_PAGE_IN_RESPONSE = 150
_THIN_FILL_LIMIT = 5
_THIN_FILL_BUDGET_S = 90.0
# spec §Orchestrator (2026-12-12): the per-section watchdog window is the
# section's budget + this grace, the same posture as _deep_worker's
# budget+240s. A module constant on purpose — only tests and the operator
# ever move it (bad env falls back to the default at import).
try:
    _SECTION_WATCHDOG_GRACE_S = max(0.1, float(os.environ.get(
        "GREYSEARCH_SECTION_WATCHDOG_GRACE_S", "") or 240.0))
except (TypeError, ValueError):
    _SECTION_WATCHDOG_GRACE_S = 240.0
# wall-aware section budgets (owner order 2026-12-13, after the live
# sections verification run-20261213-024416 spent the 3600s cap on 7 of 10
# deep sections and recorded the rest not_reached — a run that knows both
# its remaining wall and its pending section count can always shrink
# instead). When the remaining wall time cannot cover every pending
# section at the caller's full budget, each section runs on
# (remaining - 30s grace) / pending, never below this floor and never
# above the caller budget. Same posture as _SECTION_WATCHDOG_GRACE_S: a
# module constant on purpose, bad env falls back to the default at import.
try:
    _SECTION_WALL_FLOOR_BUDGET_S = max(1.0, float(os.environ.get(
        "GREYSEARCH_WALL_MIN_SECTION_BUDGET_S", "") or 60.0))
except (TypeError, ValueError):
    _SECTION_WALL_FLOOR_BUDGET_S = 60.0
_RUNS_KEEP = 25
_RUNS_DIR = Path(__file__).resolve().parent / "runs"

_LANE_NOTE_KEYS = ("proxy mode off", "search proxy")
_LANE_KEY_CAP = 40

_PROBE_CACHE_S_DEFAULT = 600.0
_PROBE_CACHE = {"at": 0.0, "instances": None}
_PROBE_CACHE_LOCK = threading.Lock()

def _probe_cache_seconds() -> float:
    """How long a greysearch_health searx.space instance probe result is
    replayed (the health probe result is cached, default 10 minutes, so a
    health call is never a probe burst). Env
    GREYSEARCH_PROBE_CACHE_S overrides, at least 0 (0 disables caching)."""
    try:
        return max(0.0, float(str(os.environ.get("GREYSEARCH_PROBE_CACHE_S",
                                                 "")
                                  or _PROBE_CACHE_S_DEFAULT)))
    except ValueError:
        return _PROBE_CACHE_S_DEFAULT

def _health_instance_probe(max_instances: int = 3) -> Dict[str, Any]:
    """The searx.space instance probe behind greysearch_health, wrapped in
    the GREYSEARCH_PROBE_CACHE_S window (default 600): the first call
    inside a window probes, any later call inside the window replays that
    result and reports its age. The probe value replays verbatim, so the
    searx_space_instances field keeps whatever shape a fresh probe produced
    (a list when it worked, an "error: ..." string when it did not). A
    failed call itself raises to the health arm, never stores an error."""
    _win = _probe_cache_seconds()
    with _PROBE_CACHE_LOCK:
        _at = _PROBE_CACHE["at"]
        if (_PROBE_CACHE["instances"] is not None and _at
                and _win > 0 and (time.time() - _at) < _win):
            return {"instances": _PROBE_CACHE["instances"],
                    "age_s": round(max(0.0, time.time() - _at), 1),
                    "replayed": True, "window_s": _win}
    try:
        mgr = SearXNGEngineManager()
        instances = mgr._discover_public_instances(
            max_instances=max_instances)
    except Exception as e:
        instances = f"error: {e}"
    with _PROBE_CACHE_LOCK:
        _now = time.time()
        _PROBE_CACHE["instances"] = instances
        _PROBE_CACHE["at"] = _now
        return {"instances": instances, "age_s": 0.0, "replayed": False,
                "window_s": _win}

def _lane_states(records) -> List[str]:
    """Per-lane final states collapsed from one run's ladder records: the
    LAST record for each lane key wins (each lane states its own final
    truth), the proxy-mode note lines are dropped (mode facts, not lane
    facts), and any record without a known short lane prefix is left out of
    the summary while staying in the persisted list, so the summary can
    never name a lane that did not run or fabricate a reason."""
    states: Dict[str, str] = {}
    order: List[str] = []
    for rec in (records or []):
        text = str(rec).strip()
        key, sep, _rest = text.partition(":")
        key = key.strip()
        if not sep or not key or key in _LANE_NOTE_KEYS or len(key) > _LANE_KEY_CAP:
            continue
        if key not in states:
            order.append(key)
        states[key] = text
    return [states[k] for k in order]

def _clip_400(text: Any) -> str:
    """Digest-field clip at 400 chars: anything actually cut carries an
    explicit "..." marker so a clipped value never poses as a full one,
    and a value that fits exactly gains nothing."""
    t = str(text)
    return t[:400] + "..." if len(t) > 400 else t

def _trim_runs_for_digest() -> List[dict]:
    """Run records as the health digest serves them: full fields except the
    guide preview (clipped), and the persisted search_ladder list swapped
    for one short per-lane state line, so the response stays sane."""
    with _RUN_GUARD:
        keyed = sorted(_RUNS.items(), key=lambda kv: kv[1].get("started_ts", 0))
    trimmed = []
    for rid, r in keyed[-_RUNS_KEEP:]:
        rr = {k: v for k, v in r.items() if k != "preview"}
        lad = rr.pop("search_ladder", None)
        states = _lane_states(lad if isinstance(lad, list) else [])
        if states:
            rr["ladder"] = _clip_400("; ".join(str(s)[:120] for s in states))
        if r.get("preview"):
            rr["preview"] = _clip_400(r["preview"])
        tail = _run_events_tail(str(rid))
        if tail:
            rr["events_tail"] = tail
            rr["events_path"] = str(_RUNS_DIR / f"{rid}.events.jsonl")
        trimmed.append(rr)
    return trimmed

_GUIDE_PREVIEW = 1600

# 2026-12-03 (owner order "REMOVE RESTRICTIONS AND USE ANOTHER PORT, THERE'S
# NO LANE TO BE BUSY"): the old single-per-process _DEEP_LOCK refused a
# second run while one held the browser — sessions obeyed the "do not
# re-call" note and simply gave up. The multiplex law (unlimited
# concurrent instances) replaces it: every caller binds its OWN lane
# (a brand-new slot spawns when the pool is taken), runs track their slot
# here so a used-by-this-process lane is skipped for the next binder, and
# the submission pool runs several runs at once.
_SLOT_RUNS_GUARD = threading.Lock()
_SLOT_ACTIVE: Dict[str, int] = {}
_RUN_GUARD = threading.Lock()
_RUNS: Dict[str, dict] = {}

_BROWSER_EXEC = ThreadPoolExecutor(
    max_workers=max(1, int(os.environ.get("GREYSEARCH_MCP_PARALLEL", "4")
                           or 4)),
    thread_name_prefix="greysearch-browser")

def _slot_active_mark(tid: str):
    """Count this lane as in-run, so a parallel bind skips past it and
    spawns a fresh lane instead of stacking two runs on one browser.
    Returns a release callable (or None when tracking is unavailable)."""
    try:
        with _SLOT_RUNS_GUARD:
            _SLOT_ACTIVE[tid] = _SLOT_ACTIVE.get(tid, 0) + 1
    except Exception:
        return None

    def _release():
        try:
            with _SLOT_RUNS_GUARD:
                _SLOT_ACTIVE[tid] = max(0, _SLOT_ACTIVE.get(tid, 0) - 1)
        except Exception:
            pass
    return _release

def _redacted(obj):
    if research_keys is None:
        return obj
    try:
        return json.loads(research_keys.redact(json.dumps(obj, default=str)))
    except Exception:
        return obj

_REMOVED = {
    "greyscrape":             "greysearch(url=..., keep_raw_html=...)",
    "research_deep":          "greysearch(query=..., background=...)  [deep IS the default; do NOT call the removed name again]",
    "research_search":        "greysearch(query=..., scrape_all=false)",
    "research_scrape":        "greysearch(url=...)",
    "research_sites":         "no tool: site tiers live in research/data/sites.json in this repo",
    "research_task_registry": "greysearch(query=...): slot assignment is automatic; pass task_id only to pin a specific slot",
    "greysearch_engines":     "greysearch_health()  [engine stats are in the searxng section]",
}

TOOLS = [
    {
        "name": "greysearch_program",
        "description": (
            "THE FULL-DEPTH REPORT PROGRAM (deep + wide research). Runs the 24-phase program engine on the deep/wide paradigm: P01 designs the research JOB (subquestions, evaluation criteria, wide fan-out schema, thinking-changers) and emits data/job.json PLUS better-prompt variants that guide the user beyond the ask; wide entity tracks fan out first (what is out there), deep phases then drill the crux (what is true). "
            "(P01 scope-compile - P24 ledger-commit) for one topic: EXTRACTS "
            "all sites SearXNG returns across every category (general, "
            "images, videos, music, files, social media) for each phase "
            "(extraction only, pages are never scraped), scrapes through the "
            "locked deep lane, and publishes a REPORT website: left-side "
            "menu with all content sections, the full report as main page, "
            "per-wiki pages, provenance ledger, and PDF capture fallback. Phases never stop "
            "midway; a failing phase is downgraded to a warning. Fire once "
            "with background=true; poll guides/<dir>/program-manifest.json "
            "or the returned status path."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "max_phases": {"type": "integer", "default": 24},
                "out_dir": {"type": "string"},
                "humanize": {"type": "boolean", "default": True},
                "rescue_allowed": {"type": "boolean", "default": False,
                    "description": "arm the one-shot paid-proxy search-only "
                                    "rung per phase; NEVER page fetch"}
            },
            "required": ["query"],
        },
    },
    {
        "name": "greysearch",
        "description": (
            "THE ONE WEB RESEARCHER. Default flow = deep search + scrape + "
            "Master Guide, fired like a background task: call it ONCE "
            "(background=true default) and it returns immediately with run_id "
            "and the guide path; greysearch_health then reports the finished "
            "digest (pages, findings, guide path, warned lanes); you read the "
            "guide file when done. Do not re-call greysearch with tweaked "
            "arguments while health shows a run active; that is the retry "
            "loop this design exists to kill. The search lane ladder is "
            "automatic inside one call: local SearXNG (:8888) first, then "
            "searx.space public instances, then direct keyless lanes. Long "
            "questions are decomposed into separate short keyword searches "
            "(one per entity; connective words stripped); never long-tail "
            "queries. sections= (array of short questions, max 12; the "
            "caller does the semantic split) runs each topic with its own "
            "ladder inside one background run; health reports per-section "
            "coverage. Full pages are scraped headless through patchright on "
            "the server's own browser slot (tables/headings/links/images/"
            "videos/code all captured, paragraph structure preserved). Thin "
            "runs auto-fill from public instances and report exactly what "
            "failed or was skipped; they never pretend to be complete. "
            "Provide url INSTEAD of query to scrape ONE known page "
            "synchronously and fast. scrape_all=false = ranked search "
            "results only (no scraping, no guide). EVERY run carries focus "
            "(info/rag/guide/all): if the user has not named a focus this "
            "session, ASK them which one they want for this run ('toggle "
            "all' = all)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string",
                          "description": "Research question. Required unless url is given."},
                "url": {"type": "string",
                        "description": "Scrape ONE page instead of researching (sync, fast; full payload with media/tables/code)."},
                "scrape_all": {"type": "boolean",
                               "description": "true (default) = full deep run with scraping + Master Guide; false = search-only, ranked sources"},
                "max_results": {"type": "integer",
                                "description": "Max pages scraped in a deep run (default 10, hard max 40)"},
                "categories": {"type": "array", "items": {"type": "string"},
                               "description": "Optional SearXNG categories (news/it/science/…; unknown ones are normalized to general)"},
                "write_guide_to": {"type": "string",
                                   "description": "Override the Master Guide output path (.md file or dir)"},
                "keep_raw_html": {"type": "boolean",
                                  "description": "Include raw page HTML in the response (default false)"},
                "max_seconds": {"type": "number",
                                "description": "Wall-clock budget for the whole deep run (default 300)"},
                "tier": {"type": "string", "enum": ["brief", "standard", "deep", "report"],
                         "description": "Run tier: brief 5/300s, standard 6/420s, deep 9/540s, report 16/900s (pages/seconds). Explicit max_results/max_seconds always win."},
                "search_proxy": {"type": "string",
                                 "enum": ["off", "on"],
                                 "description": "Manual search-proxy mode (SEARCHES only; page scrapes stay direct in every mode). off (default): search lanes explicitly bypass ambient HTTP(S)_PROXY. on: external search lanes ride the proxy from the deployed environment file; the env override GREYSEARCH_SEARCH_PROXY accepts the same values and wins when set."},
                "background": {"type": "boolean",
                               "description": "true (DEFAULT) = fire like a task: return run_id now, digest arrives via greysearch_health; false = synchronous full run in this call (blocks until finished)"},
                "task_id": {"type": "string",
                            "description": "Optional 'task-N' (any number) or bare 'N': pin a browser lane; a number not in the map creates a new lane with its own port and profile. Omitted = AUTO-ASSIGN a conflict-free lane (a brand-new lane is spawned when all lanes are busy): slots owned by another live client are never taken."},
                "pinned_sources": {"type": "array", "items": {"type": "string"},
                                   "description": "Exact primary-domain URLs fetched FIRST (ranked ahead of search); each contributes its top same-site topical links to the pool. Use when general search drifts off-topic."},
                "sections": {"type": "array", "items": {"type": "string"},
                             "description": "Multi-topic prompts: SPLIT THEM YOURSELF here — one short question per section (max 12); each section gets its OWN search ladder, page budget, and watchdog inside ONE run, and health reports per-section coverage. Omit for single-topic runs."},
                "thread": {"type": "string",
                           "description": "pass thread=<id> to ACCUMULATE an iterative brief across many focused calls — evidence appends, deduped across calls; every shape appends just what it produced (deep/sections accepted pages, the one-URL scraped page, search-only rows marked [snippet]) to THREAD-<id>-guide.md + -curation.json in the guides tree, deduped by url + content hash; the counts come back as thread_result {appended, deduped, rotated, guide_path} in the reply on the synchronous lanes (url=, scrape_all=false, background=false) and as the thread / thread_guide_path / thread_result fields of the greysearch_health run record when a background run completes; GREYSEARCH_THREAD_CAP_KB (512) rotates to -guide-2.md, never truncating; threads are date-scoped (guides/<UTC-date>/) — a thread crossing UTC midnight restarts in the next day's dir with no cross-day dedup"},
                "focus": {"type": "string", "enum": ["info", "rag", "guide", "all"],
                          "description": "Run focus. ASK THE USER per run when they have not said one ('toggle all' = all). info (default) = deep scrape, evidence only: NO Master Guide, NO report site. rag = info + the accepted pages ingested into the configured knowledge store (env GREYSEARCH_RAG_STORE; skipped with a note when unset) so they stay searchable. guide = the full Master Guide + report site (legacy shape). all = rag + guide."},
            },
            "required": [],
        },
    },
    {
        "name": "greysearch_health",
        "description": (
            "ONE status call for greysearch: SearXNG engine/lane stats, "
            "searx.space instances, browser-slot map (which client holds "
            "which port), AND the digest list for every background greysearch "
            "run (running / done / failed, pages, findings, guide path). "
            "Call this after a background greysearch to learn its outcome; "
            "do not poll in a tight loop, and do not re-call greysearch "
            "while a run is active."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
]

def _unique_derived_target(target: Path) -> Path:
    """A rerun of the same query on the same day derives the same slug and
    once stamped straight over the earlier run's guide, run-report and
    curation record, making the earlier research unreadable through every
    path (registry, run list, saved sets). Derived targets only: a free
    path passes through; a taken one gets -2, -3, … instead of a clobber."""
    if not target.exists():
        return target
    for n in range(2, 1000):
        cand = target.with_name(f"{target.stem}-{n}{target.suffix}")
        if not cand.exists():
            return cand
    return target.with_name(
        f"{target.stem}-{int(time.time())}{target.suffix}")

def _guide_output_path(query: str, slug_tag: str = "") -> Path:
    """Master Guide destination: GREYSEARCH_OUT_DIR env (file or dir) >
    RESEARCH_PAGES env when it is an existing dir >
    <repo>/guides/<UTC-date>/MASTER-GUIDE-<slug>.md (repo dir = this file's dir).
    slug_tag appends the run tier so tier runs never overwrite
    each other's guide; derived names never clobber an existing file."""
    slug = "".join(ch if ch.isalnum() else "-" for ch in query.lower())[:60].strip("-") or "guide"
    if slug_tag:
        slug = f"{slug}-{slug_tag}"[:80]
    out = os.environ.get("GREYSEARCH_OUT_DIR", "")
    if not out:
        pages_env = os.environ.get("RESEARCH_PAGES", "")
        if pages_env and Path(pages_env).is_dir():
            out = pages_env
    if out:
        b = Path(out)
        if b.suffix == ".md":
            b.parent.mkdir(parents=True, exist_ok=True)
            return b
        b.mkdir(parents=True, exist_ok=True)
        return _unique_derived_target(b / f"MASTER-GUIDE-{slug}.md")
    day_dir = Path(__file__).resolve().parent / "guides" / \
        f"{datetime.now(timezone.utc):%Y-%m-%d}"
    return _unique_derived_target(day_dir / f"MASTER-GUIDE-{slug}.md")

def _resolve_guide_path(spec, query: str, slug_tag: str = "") -> Path:
    """write_guide_to must NEVER land as a bare directory: an earlier
    release lost a complete deep run to IsADirectoryError at publish time.
    Resolve:
    existing dir, or missing .md suffix  ->  <dir>/MASTER-GUIDE-<slug>.md
    (same convention as _guide_output_path); a real .md file passes through.
    slug_tag: run tier ("brief"/"standard"/...) appended to the
    slug so tier reruns of the same query keep each tier's guide on disk,
    and derived names never clobber an existing file (dir-spec branch)."""
    if not spec:
        return _guide_output_path(query, slug_tag)
    b = Path(str(spec))
    slug = "".join(ch if ch.isalnum() else "-" for ch in query.lower())[:60].strip("-") or "guide"
    if slug_tag:
        slug = f"{slug}-{slug_tag}"[:80]
    if b.is_dir() or b.suffix != ".md":
        b.mkdir(parents=True, exist_ok=True)
        return _unique_derived_target(b / f"MASTER-GUIDE-{slug}.md")
    b.parent.mkdir(parents=True, exist_ok=True)
    return b

def _thin_fill(query: str, result: dict, search_proxy=None, slot: str = "") -> None:
    """AUTOMATIC SEARX.SPACE FILL with the relevance gate: when the deep run
    came back thin, ladder-search searx.space
    directly and scrape what it finds; but the fill lane is held to the SAME
    standard as the main lane:

      1. every ladder result passes the deterministic pre-filter BEFORE any
         scrape (no unranked raw results are ever fetched);
      2. every scraped page is cleaned (page_clean) and semantically judged
         (relevance.judge_pages) BEFORE it may join pages_fetched;
      3. only ACCEPTED pages join the corpus. Quarantined/rejected fill pages
         are counted and reported with reasons;
      4. thresholds are never lowered to hit a page-count target: a fill
         that survives with too few pages is reported as a thin run.

    Every outcome, success or failure, is recorded, never swallowed.

    WALL LAW (owner incident 05:34): the fill runs INSIDE the caller's wall
    when one is declared (fill_lane_budget_left_s on the result); every fill
    scrape is a FRESH single-use executor join bounded to fill_scrape_wall_s
    (120s), so a wedged browser call can never again stretch the fill past
    the caller's patience — wedges count, drop the CDP connection, and after
    3 the fill stops calling the browser at all this run."""
    import page_clean as _page_clean
    import relevance as _relevance

    fill = {"triggered": True, "searched": False, "scraped": 0, "urls": [],
            "accepted": 0, "quarantined": 0, "rejected": 0,
            "rejected_detail": [], "errors": []}
    try:
        import searx_fallback as _sf
        _fill_engines = None
        try:
            from searxng_integrated import _split_selection as _sps
            _fill_engines = _sps(result.get("engines") or [])["text"]
        except Exception:
            _fill_engines = None
        lad = _sf.search(query, max_results=10, engines=_fill_engines,
                         search_proxy=search_proxy,
                         budget_s=(float(result["fill_lane_budget_left_s"])
                                   if isinstance(
                                       result.get("fill_lane_budget_left_s"),
                                       (int, float)) else None))
        fill["searched"] = True
        if not (lad.get("ok") and lad.get("results")):
            fill["errors"].append(f"ladder search: {lad.get('source', 'no results')}")
        else:
            fill["ladder_source"] = lad.get("source")
            have = {p["url"] for p in result.get("pages_fetched", [])}
            fresh = [r for r in lad["results"] if r.get("url") not in have]
            bridge = get_bridge()
            # Pool retention: the fill lane's leads join the run's ranked
            # pool (same record shape as the main lane's search_pool) so a
            # run rescued by the fill still carries its full lead list into
            # the guide's Search index — the fill's searches used to vanish
            # with the lane that found them.
            _fill_pool = result.get("search_pool") if isinstance(
                result.get("search_pool"), list) else []
            _fill_seen = {e.get("url") for e in _fill_pool}
            for r in fresh:
                _u = r.get("url") or ""
                if not _u or _u in _fill_seen:
                    continue
                _fill_seen.add(_u)
                _dom = r.get("domain") or bridge._extract_domain(_u)
                _fill_pool.append({"url": _u,
                                   "title": str(r.get("title") or "")[:200],
                                   "snippet": str(r.get("content")
                                                  or r.get("snippet")
                                                  or "")[:300],
                                   "domain": _dom or "",
                                   "tier": str(r.get("tier")
                                               or bridge._get_tier(_dom) or ""),
                                   "engine": str(r.get("engine")
                                                 or lad.get("source")
                                                 or "fill")})
            result["search_pool"] = _fill_pool[:research_bridge \
                .SEARCH_POOL_MAX]
            # WALL LAW: the fill keeps the caller's remaining wall, capped
            # by its own budget - the lane budget the deep run recorded
            # (fill_lane_budget_left_s), not a fixed 90s, is what bounds the
            # fill when the run is nearly out of wall.
            _fill_left = result.get("fill_lane_budget_left_s")
            try:
                _fill_left = float(_fill_left)
            except (TypeError, ValueError):
                _fill_left = _THIN_FILL_BUDGET_S
            deadline = time.time() + max(0.0, min(_THIN_FILL_BUDGET_S,
                                                  _fill_left))
            gated: list = []
            for r in fresh:
                dom = r.get("domain") or bridge._extract_domain(r.get("url", ""))
                pf = _relevance.prefilter(
                    r.get("url", ""), title=r.get("title", ""),
                    snippet=r.get("content", "") or r.get("snippet", ""),
                    domain=dom, tier=r.get("tier") or bridge._get_tier(dom),
                    question=query)
                if pf["decision"] == "reject":
                    fill["rejected"] += 1
                    fill["rejected_detail"].append(
                        {"url": r.get("url", ""), "reason": pf["reason"]})
                    continue
                r = dict(r)
                r["prefilter"] = pf
                gated.append(r)
            fill["prefilter_kept"] = len(gated)
            _fill_wedge_wall = float(os.environ.get(
                "GREYSEARCH_FILL_SCRAPE_WALL_S", "120"))
            _fill_wedges = 0
            # lane-resilience self-heal (owner order 2026-12-12): the fill
            # lane shares the wedge rung - at GREYSEARCH_RESTART_WEDGES the
            # slot browser is restarted BEFORE the next fill scrape joins it
            _fw_state = research_bridge.new_wedge_state()
            candidates: list = []
            for r in gated[:_THIN_FILL_LIMIT]:
                if time.time() > deadline:
                    fill["errors"].append("fill scrape budget reached")
                    break
                if _fill_wedges >= 3:
                    fill["errors"].append(
                        "fill browser lane abandoned after 3 wedges this run")
                    break
                _fw = __import__("concurrent.futures", fromlist=["x"])
                _fpool = _fw.ThreadPoolExecutor(max_workers=1)
                _fill_ident: List[int] = []

                def _fill_job(_u: str = r["url"]) -> Dict[str, Any]:
                    # the one-shot worker owns the CDP client browser_session
                    # caches under ITS ident (the same shape the deep loop's
                    # _scrape_job records); a wedged call then drops that
                    # worker's client by ident, not the caller's
                    _fill_ident.append(threading.get_ident())
                    return bridge.research_scrape(_u, slot=slot)
                try:
                    _ff = _fpool.submit(_fill_job)
                    sr = _ff.result(timeout=_fill_wedge_wall)
                except Exception as _fe:
                    if "timed out" in str(_fe) or \
                            "TimeoutError" in type(_fe).__name__:
                        _fill_wedges += 1
                        try:
                            research_bridge.drop_by_worker_ident(_fill_ident)
                        except Exception:
                            pass
                        try:
                            _fw_state = research_bridge.note_wedge(
                                _fw_state, slot,
                                f"fill scrape wall ({_fill_wedge_wall}s) "
                                "timed out")
                        except Exception:
                            pass
                    sr = {"ok": False, "url": r["url"],
                          "error": (f"fill scrape wall ({_fill_wedge_wall}s)"
                                    if ("timed out" in str(_fe) or
                                        "TimeoutError" in type(_fe).__name__)
                                    else f"fill scrape error: {str(_fe)[:120]}")}
                finally:
                    _fpool.shutdown(wait=False, cancel_futures=True)
                if not sr.get("ok"):
                    fill["errors"].append(
                        f"scrape {r['url'][:80]}: {str(sr.get('error'))[:120]}")
                    fill["rejected"] += 1
                    fill["rejected_detail"].append(
                        {"url": r["url"], "reason": "scrape failed"})
                    continue
                # lane-resilience self-heal (owner order 2026-12-12): a
                # healthy fill scrape clears the slot's wedge debt, so the
                # restart rung never fires from stale fill wedges
                try:
                    _fw_state = research_bridge.note_health(_fw_state, slot)
                except Exception:
                    pass
                sr = dict(sr)
                sr["title"] = r.get("title") or sr.get("title", "")
                sr["tier"] = r.get("tier") or sr.get("tier", "unlisted")
                cleaned = _page_clean.clean_page(sr)
                if _page_clean.is_thin(cleaned):
                    fill["rejected"] += 1
                    fill["rejected_detail"].append(
                        {"url": r["url"],
                         "reason": f"thin_content ({cleaned.get('main_chars', 0)} chars)"})
                    continue
                sr["clean"] = cleaned
                candidates.append(sr)
                fill["scraped"] += 1
            if candidates and _relevance.judge_available():
                decisions = _relevance.judge_pages(
                    query,
                    [research_bridge._judge_view(sr) for sr in candidates])
                for sr, d in zip(candidates, decisions):
                    sr["relevance"] = d
            elif candidates:
                for sr in candidates:
                    sr["relevance"] = {
                        "decision": "quarantine", "relevance_score": 50,
                        "source_type": _relevance.classify_source_type(
                            sr.get("domain", ""), sr.get("tier", ""),
                            sr.get("title", "")),
                        "reason": "judge_unavailable: quarantined, never auto-accepted",
                        "allowed_content": [], "risk_flags": []}
            for sr in candidates:
                rel = sr.get("relevance") or {}
                if rel.get("decision") == "accept":
                    result.setdefault("pages_fetched", []).append(sr)
                    result.setdefault("sources", []).append(sr["url"])
                    fill["urls"].append(sr["url"])
                    fill["accepted"] += 1
                elif rel.get("decision") == "quarantine":
                    fill["quarantined"] += 1
                    fill["rejected_detail"].append(
                        {"url": sr["url"], "decision": "quarantine",
                         "reason": rel.get("reason", "")})
                    result.setdefault("fill_curation_surplus", []).append(sr)
                else:
                    fill["rejected"] += 1
                    fill["rejected_detail"].append(
                        {"url": sr["url"], "decision": "reject",
                         "reason": rel.get("reason", "")})
                    result.setdefault("fill_curation_surplus", []).append(sr)
            if fill["accepted"] == 0 and gated:
                fill["errors"].append(
                    "fill lane produced 0 accepted pages: thin run reported "
                    "honestly, thresholds not lowered")
    except Exception as e:
        fill["errors"].append(f"{type(e).__name__}: {str(e)[:160]}")
    result["fill_lane"] = fill
    if fill.get("searched") and isinstance(result.get("search_ladder"), list):
        result["search_ladder"] = (
            result["search_ladder"] + ["thin-fill: "
                                       + str(fill.get("ladder_source")
                                             or "no reachable lane")
                                       + f", accepted {fill.get('accepted', 0)}"
                                       + f", scraped {fill.get('scraped', 0)}"]
        )[-research_bridge.SEARCH_LADDER_MAX:]

def _shape_response(result: dict, keep_raw: bool) -> dict:
    """Response discipline: full text + all tables/images/headings/code are
    KEPT (that is the research depth); raw_text and html are dropped (they
    tripled payload size with nothing new); links trimmed to nav-sane caps."""
    shaped = {k: v for k, v in result.items() if k != "pages_fetched"}
    pages = []
    for p in result.get("pages_fetched", []):
        sp = dict(p)
        if not keep_raw:
            sp.pop("raw_text", None)
        sp.pop("html", None)
        links = sp.get("links") or []
        if len(links) > _LINKS_PER_PAGE_IN_RESPONSE:
            sp["links"] = links[:_LINKS_PER_PAGE_IN_RESPONSE]
            sp["links_capped_at"] = _LINKS_PER_PAGE_IN_RESPONSE
        pages.append(sp)
    shaped["pages_fetched"] = pages
    warnings = list(shaped.get("warnings") or [])
    for p in pages:
        if p.get("html_capped"):
            warnings.append(f"html capped for {p.get('url')}")
        flags = p.get("injection_flags") or []
        if flags:
            warnings.append(f"{len(flags)} injection-pattern flag(s) on {p.get('url')}")
    shaped["warnings"] = warnings
    rr = result.get("run_report")
    if isinstance(rr, dict):
        shaped["relevance_summary"] = {
            "candidate_count": rr.get("candidate_count"),
            "scraped_count": rr.get("scraped_count"),
            "accepted_count": rr.get("accepted_count"),
            "quarantined_count": rr.get("quarantined_count"),
            "rejected_count": rr.get("rejected_count"),
            "accepted_sources": rr.get("accepted_sources", [])[:50],
            "quality_warnings": rr.get("quality_warnings", []),
        }
        shaped["skipped_pages_summary"] = {
            "count": len(rr.get("skipped_pages") or []),
            "sample": (rr.get("skipped_pages") or [])[:20],
        }
    qp = result.get("quarantined_pages")
    if qp:
        shaped["quarantined_pages"] = qp[:50]
    return shaped

def _progress_snapshot(stage: Any, data: Any, prev: Any = None) -> dict:
    """Per-run progress view of one engine stage event (owner order
    2026-12-12: an in-session bar that updates; no portal/UI/service).

    research_deep's _emit hands this stage-data dict to _progress_write
    (owner conky order 2026-12-07, the file stays the single writer) and
    then to its progress_cb with the exact same raw fields (pool/n,
    judged_so_far/of, url). The rules below re-derive that same math
    per-run — prev is the caller's last snapshot, so the numbers only ever
    move forward inside one run even while parallel lanes cross-write the
    shared conky file. Pure, never raises: the record/bar is view-only."""
    try:
        d = data if isinstance(data, dict) else {}
        p = prev if isinstance(prev, dict) else {}
        total = int(d.get("pool") or d.get("of") or p.get("total") or 0)
        done = int(p.get("done") or 0)
        if stage == "scraped" and isinstance(d.get("n"), int) \
                and done < d["n"]:
            done = int(d["n"])
        if stage == "judged" and isinstance(d.get("judged_so_far"), int):
            done = max(done, int(d["judged_so_far"]))
        if stage == "done":
            done = max(done, total)
        total = max(total, int(p.get("total") or 0), done)
        if stage == "searching":
            pct = 3
        elif stage == "search_done":
            pct = 10
        elif stage == "done":
            pct = 100
        elif total:
            pct = min(97, round(10 + 80.0 * done / float(total)))
        else:
            pct = max(int(p.get("pct") or 0), 12)
        snap = {"stage": str(stage), "pct": int(pct), "done": int(done),
                "total": int(total),
                "url": str(d.get("url") or "")[-90:]}
        q = str(d.get("question") or "").strip()
        if q:
            snap["question"] = q[:120]
        if isinstance(d.get("accepted"), int):
            snap["accepted"] = d["accepted"]
        return snap
    except Exception:
        _p = prev if isinstance(prev, dict) else {}
        return {"stage": str(stage or ""), "pct": int(_p.get("pct") or 0),
                "done": int(_p.get("done") or 0),
                "total": int(_p.get("total") or 0), "url": ""}

_EVENTS_MAX_LINES = 2000


def _append_run_event(run_id: str, ev: dict) -> None:
    """Append one progress event to runs/<run_id>.events.jsonl: the
    append-only trail greysearch_health serves as events_tail, so a
    session can watch a run's stages live (the run record itself only
    ever holds the last snapshot). Never raises, never load-bearing."""
    try:
        _RUNS_DIR.mkdir(exist_ok=True)
        with open(_RUNS_DIR / f"{run_id}.events.jsonl", "a",
                  encoding="utf-8") as f:
            f.write(json.dumps(ev, sort_keys=True) + "\n")
    except Exception:
        pass


def _run_events_tail(run_id: str, n: int = 8) -> List[str]:
    """Last n events of a run's trail, compacted into viewer lines
    (time stage pct done/total [question] [url]). Never raises."""
    try:
        p = _RUNS_DIR / f"{run_id}.events.jsonl"
        lines = p.read_text(encoding="utf-8").splitlines()[-n:]
    except Exception:
        return []
    out = []
    for ln in lines:
        try:
            e = json.loads(ln)
        except Exception:
            continue
        tm = time.strftime("%H:%M:%S", time.localtime(e.get("ts") or 0))
        line = (f"{tm} {e.get('stage', '')}"
                f" {e.get('pct', '')}% {e.get('done', '')}"
                f"/{e.get('total', '')}")
        if e.get("question"):
            line += f" [{str(e['question'])[:60]}]"
        if e.get("url"):
            line += f" {str(e['url'])[-60:]}"
        out.append(line)
    return out


def _set_run(run_id: str, **fields) -> None:
    with _RUN_GUARD:
        d = _RUNS.setdefault(run_id, {})
        lad = fields.get("search_ladder")
        if isinstance(lad, list):
            fields["search_ladder"] = list(lad)[
                -research_bridge.SEARCH_LADDER_MAX:]
        d.update(fields)
        prog = fields.get("progress")
        if isinstance(prog, dict):
            n_ev = int(d.get("events_n") or 0)
            if n_ev <= _EVENTS_MAX_LINES:
                _append_run_event(run_id, {"ts": round(time.time(), 3), **{
                    k: prog[k] for k in
                    ("stage", "pct", "done", "total", "url", "question",
                     "accepted") if k in prog}})
                d["events_n"] = n_ev + 1
        if len(_RUNS) > _RUNS_KEEP:
            old = sorted(_RUNS, key=lambda k: _RUNS[k].get("started_ts", 0))[:-_RUNS_KEEP]
            for rid in old:
                _RUNS.pop(rid, None)
        try:
            _RUNS_DIR.mkdir(exist_ok=True)
            (_RUNS_DIR / f"{run_id}.json").write_text(
                json.dumps(d, default=str), encoding="utf-8")
        except Exception:
            pass

def _busy_response(what: str) -> dict:
    with _RUN_GUARD:
        running = {rid: {k: d.get(k) for k in ("query", "started_at", "status")}
                   for rid, d in _RUNS.items() if d.get("status") == "running"}
    return {"ok": False, "busy": True, "waiting_for": what, "active_runs": running,
            "note": "no lane is ever held: each call binds its own browser "
                    "lane (a fresh lane spawns when the pool is taken) and "
                    "runs in parallel. This reply only fires when a call's "
                    "own answer window elapsed while it was still working; "
                    "its lane keeps running — check greysearch_health."}

def _refresh_run_report(result: dict) -> None:
    """Re-derive the run report from the merged corpus.

    research_deep writes the run report before the fill lane runs, so a thin
    run that the fill lane rescues ended up with a persisted report saying
    '0 accepted' while the guide said '4 accepted source(s)'. The report is
    the machine-readable record, so it is recomputed here after the merge
    instead of being left inconsistent with its own guide.
    """
    rr = result.get("run_report")
    if not isinstance(rr, dict):
        return
    acc = [p for p in (result.get("pages_fetched") or []) if isinstance(p, dict)]
    urls = [p["url"] for p in acc if p.get("url")]
    rr["accepted_count"] = len(acc)
    rr["accepted_sources"] = urls
    rr["scraped_count"] = max(int(rr.get("scraped_count") or 0), len(acc))
    accepted = set(urls)
    skipped = [s for s in (rr.get("skipped_pages") or [])
               if not (isinstance(s, dict) and s.get("url") in accepted)]
    rr["skipped_pages"] = skipped
    funnel = set(accepted)
    funnel.update(s.get("url") for s in skipped
                  if isinstance(s, dict) and s.get("url"))
    rr["candidate_count"] = len(funnel)
    lad = result.get("search_ladder")
    if isinstance(lad, list):
        rr["search_ladder"] = list(lad)[-research_bridge.SEARCH_LADDER_MAX:]
    warnings = [w for w in (rr.get("quality_warnings") or [])
                if not str(w).startswith("thin run:")]
    if len(acc) < 3:
        warnings.append(
            f"thin run: only {len(acc)} accepted page(s); the guide "
            "reports DATA NOT CAPTURED rather than padding")
    rr["quality_warnings"] = warnings

def _execute_deep(query: str, categories: Optional[List[str]],
                  max_results: int, budget: float, pinned=None,
                  search_proxy=None, progress=None, tier: str = "",
                  slot: str = "") -> dict:
    result = research_deep(query, categories=categories, max_pages=max_results,
                           max_total_seconds=budget,
                           pinned_sources=list(pinned or []),
                           search_proxy=search_proxy,
                           slot=slot, progress_cb=progress)
    result["tier"] = tier
    if len(result.get("pages_fetched", [])) < 3:
        # thin-fill is a rescue lane, not a second run: a deep call's total
        # wall stays ~budget + fill budget. Owner incident 05:34: fill+
        # captcha waits+lane joins stacked to 14+ min past a 240s budget
        # with zero pages. The fill keeps the remaining wall, capped, then
        # the run returns honestly with whatever it has.
        result["fill_lane_budget_left_s"] = round(max(45.0, budget * 2.4 - (
            time.time() - result.get("started_ts", time.time()))), 1) \
            if isinstance(result.get("started_ts"), (int, float)) else None
        # the paid-proxy rung is MANUAL-ONLY (owner HARD 2026-12-03).
        # Recorded BEFORE the thin-fill line so the fill record stays
        # the ladder's tail.
        if str(search_proxy or "off").lower() != "on":
            result.setdefault("search_ladder", []).append(
                "starved of pages after the deep run; the paid-proxy rung "
                "is MANUAL-ONLY (owner 2026-12-03) — name it if the next "
                "attempt should ride the proxy")
        _tf0 = time.time()
        _thin_fill(query, result, search_proxy=search_proxy, slot=slot)
        # _thin_fill honors GREYSEARCH-style wall via its own budget; the
        # elapsed bookkeeping below states the real number for the ladder
        result.setdefault("wall_accounting", {})["thin_fill_s"] = round(
            time.time() - _tf0, 1)
        fill = result.get("fill_lane") or {}
        result["ladder_lane"] = (str(fill.get("ladder_source") or "")
                                 if isinstance(fill.get("ladder_source", ""), str) else "")
        _refresh_run_report(result)
    return result

_FOCUSES = {"info", "rag", "guide", "all"}

def _rag_ingest(query: str, result: dict) -> dict:
    """FOCUS=rag (owner 2026-12-06): feed the run's accepted pages into the
    configured knowledge store. GREYSEARCH_RAG_STORE names the store's db
    dir; the pack/chunk/dedup module sits one level above it and is loaded
    from there (no path is hardcoded into this repo). Verbatim chunks,
    deduped by content hash and URL. The encoder stays None: records land
    keyword-searchable; a later store rebuild closes the embedding gap.
    Without GREYSEARCH_RAG_STORE the ingest is skipped and reported."""
    store = os.environ.get("GREYSEARCH_RAG_STORE", "").strip()
    if not store:
        return {"skipped": "GREYSEARCH_RAG_STORE not set"}
    storep = Path(store)
    mod_dir = next((str(p) for p in (storep.parent, storep.parent.parent,
                                     storep.parent.parent.parent)
                    if (p / "kbcore.py").exists()), None)
    if not mod_dir:
        return {"db": store, "skipped": "no pack module found above the store dir"}
    if mod_dir not in sys.path:
        sys.path.insert(0, mod_dir)
    try:
        import kbcore as _kc
    except Exception as _ke:
        return {"db": store,
                "skipped": f"store module unavailable: {type(_ke).__name__}"}
    if not (hasattr(_kc, "init_db") and hasattr(_kc, "add_records")
            and hasattr(_kc, "records_from") and hasattr(_kc, "pack_rows")):
        return {"db": store, "skipped": "store module lacks the pack API"}
    dbp = storep.resolve()
    _kc.init_db(dbp, note=f"greysearch runs: {query[:80]}")
    before = len(_kc.pack_rows(dbp))
    records, tiny = [], 0
    for p in (result.get("pages_fetched") or []):
        if not isinstance(p, dict):
            continue
        clean = p.get("clean") or {}
        body = str(clean.get("body_text") or p.get("text") or "")
        if len(body) < 400:
            tiny += 1
            continue
        title = str(p.get("title") or clean.get("title") or query)[:120]
        url = str(p.get("url") or clean.get("final_url") or "")[:500]
        base = {"t": title, "u": url,
                "domain": str(p.get("domain") or clean.get("domain") or "")[:120],
                "q": query[:200]}
        records += _kc.records_from(body, base)
    added = _kc.add_records(dbp, records, None, src="web") if records else []
    after = len(_kc.pack_rows(dbp))
    return {"db": store, "records_before": before,
            "records_after": after, "records_added_total": len(added),
            "chunks": len(records), "tiny_pages_skipped": tiny}

def _post_run_passes(result: dict, query: str, write_path: Path,
                     tier: str = "", run_id: str = "",
                     focus: str = "info", thread_id: str = "") -> dict:
    """FOCUS pipeline (owner 2026-12-06). guide = the legacy Master Guide +
    report site. info/rag skip both (the owner does not need guides by
    default): evidence stays in the run record, the curation JSON and the
    run report. rag additionally ingests the accepted pages into the
    knowledge base so the run persists as searchable memory."""
    result["focus"] = focus
    if focus in ("guide", "all"):
        result = _attach_guide(result, query, write_path, tier=tier,
                               run_id=run_id)
    else:
        try:
            cp = _write_curation(result, query, write_path)
            if cp:
                result["curation_path"] = str(cp)
        except Exception as ce:
            result.setdefault("warnings", []).append(
                f"curation write failed: {str(ce)[:140]}")
        try:
            _refresh_run_report(result)
        except Exception:
            pass
        if focus in ("rag", "all"):
            try:
                result["rag_ingest"] = _rag_ingest(query, result)
            except Exception as rin:
                result.setdefault("warnings", []).append(
                    f"rag ingest failed: {str(rin)[:200]}")
    # ALWAYS-DIGEST (owner deep-researcher integration order 2026-12-13):
    # every run shape leaves its digest file beside the evidence it
    # produced, any focus. Sections runs skip (their SECTIONS-DIGEST is
    # already written) and a failed write never fails the run.
    try:
        write_run_digest(result)
    except Exception as de:
        result.setdefault("warnings", []).append(
            f"run digest failed: {str(de)[:140]}")
    # THREAD CONTINUITY (owner deep-researcher integration order
    # 2026-12-13): a run carrying thread=<id> appends the evidence it just
    # produced (deep here, sections via the merged result this function
    # already consumes) to the one evolving thread guide. One seam; a
    # failed append warns and never fails the run.
    if thread_id:
        _apply_thread_append(result, thread_id, run_id=run_id)
    return result

_CORPUS_GLOBS = (
    str(Path(__file__).resolve().parent / "guides" / "**" / "*.md"),

)

def _corpus_related(query: str, guide_path: Path, top: int = 6) -> str:
    """DISABLED (owner 2026-11-30, HARD): no catalog of previous searches
    may ever surface in output. Returns empty and appends nothing - each
    run publishes only its own report site."""
    return ""
    import glob as _g
    tokens = {t for t in re.split(r"[^a-z0-9]+", query.lower()) if len(t) > 3}
    if not tokens:
        return ""
    cands = []
    seen = set()
    for pat in _CORPUS_GLOBS:
        for f in _g.glob(pat):
            fp = str(f)
            if fp == str(guide_path) or fp in seen:
                continue
            seen.add(fp)
            try:
                st = os.stat(fp)
                if st.st_size < 800:
                    continue
                hay = Path(fp).name.lower()
                with open(fp, errors="ignore") as fh:
                    for ln in fh.readlines()[:25]:
                        if ln.startswith("#"):
                            hay += " " + ln.lstrip("# ").strip().lower()
                            break
                n = sum(1 for t in tokens if t in hay)
                if n:
                    cands.append((n, st.st_mtime, st.st_size, fp))
            except Exception:
                continue
    cands.sort(reverse=True)
    clean = []
    for n, mtime, size, fp in cands[:20]:
        try:
            with open(fp, errors="ignore") as fh:
                markers = fh.read().count("DATA NOT CAPTURED")
        except Exception:
            markers = 0
        if markers <= 8:
            clean.append((n, mtime, size, fp))
        if len(clean) >= top:
            break
    cands = clean
    if not cands:
        return ""
    lines = ["---", "", "## Related research in our corpus",
             "Machine-selected by filename/heading match with this run's "
             "question: links only; verify before trusting.", ""]
    for n, mtime, size, fp in cands[:top]:
        ts = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d")
        lines.append(f"- `{Path(fp).name}` ({size:,} bytes, {ts}) {fp}")
    text = "\n".join(lines) + "\n"
    try:
        with open(guide_path, "a", errors="ignore") as fh:
            fh.write("\n" + text)
        return text
    except Exception:
        return ""

_CURATION_STOP = frozenset(
    "a about after all also an and any are as at be because been before being but by can could did "
    "do does doing done down during each even for from further had has have having he her here hers "
    "him his how if in into is it its just like may me more most my no nor not now of off on once "
    "one only or other our out over per should so some such than that the their them then there "
    "these they this those through to too two under until up use used using very was we were what "
    "when where which while who whom why will with within without would you your com www html http "
    "https".split())

def _split_paragraphs(body_text, para_cap=0, char_cap=400000):
    """Split a page's body_text into paragraphs. Structure is preserved by
    page_clean (blank-line separated); single-newline listings fall back
    line-per-entry. UNcapped by default ("full capture": the old
    40-paragraph cap threw away most of a long page's
    record); para_cap > 0 restores the old cap, and char_cap bounds the
    total captured text. Each individual paragraph keeps its 4000-char clip
    (one runaway paragraph cannot dominate a record). Honest either way:
    truncated=true when anything was cut."""
    text = str(body_text or "")
    paras = [p.strip() for p in re.split(r"\n\s*\n+", text) if p and p.strip()]
    if not paras:
        paras = [l.strip() for l in text.splitlines() if l and l.strip()]
    out, used, truncated = [], 0, False
    for p in paras:
        if (para_cap and len(out) >= para_cap) or used >= char_cap:
            truncated = True
            break
        out.append(p[:4000])
        used += len(p)
    return out, truncated

def _page_keywords(body_text, title, n=12):
    counts = {}
    for tok in re.split(r"[^a-z0-9#+./]+", (str(title or "") + " " + str(body_text or "")).lower()):
        tok = tok.strip("._/")
        if len(tok) > 3 and tok not in _CURATION_STOP and not tok.isdigit():
            counts[tok] = counts.get(tok, 0) + 1
    return [w for w, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:n]]

def _curation_page(p, page_id: str) -> dict:
    """One judged page's curation record: verdict plus the extraction the run
    saw (paragraphs, keywords, images, headings). Ids are stable keys into
    THIS file only: <page_id>#p<N> and <page_id>#img<N>."""
    clean = p.get("clean") or {}
    rel = p.get("relevance") or {}
    body = clean.get("body_text") or p.get("text") or ""
    paras, truncated = _split_paragraphs(body, 0, 400000)
    imgs = []
    gate = None
    try:
        import relevance as _rel
        gate = getattr(_rel, "gate_image", None)
    except Exception:
        gate = None
    for im in (clean.get("images") or p.get("images") or [])[:40]:
        if isinstance(im, dict):
            src = str(im.get("src") or im.get("url") or "")[:500]
            attrs = {"src": src,
                     "title": str(im.get("title") or im.get("alt") or "")[:160]}
        else:
            src = str(im)[:500]
            attrs = {"src": src, "title": ""}
        mark = None
        reason = ""
        if callable(gate) and src:
            try:
                verdict = gate({**im, "src": src} if isinstance(im, dict)
                               else {"src": src})
                if isinstance(verdict, dict):
                    mark = not bool(verdict.get("keep"))
                    reason = str(verdict.get("reason") or "")[:120]
                else:
                    mark = not bool(verdict)
            except Exception:
                mark = None
        attrs["gated"] = mark
        if reason:
            attrs["gate_reason"] = reason
        if src:
            imgs.append(attrs)
    return {
        "id": page_id,
        "url": str(p.get("url") or "")[:500],
        "final_url": str(clean.get("final_url") or p.get("url") or "")[:500],
        "title": str(p.get("title") or clean.get("title") or "")[:200],
        "domain": str(p.get("domain") or "")[:120],
        "tier": str(p.get("tier") or "")[:40],
        **({"section": int(p["section"]), "section_q": str(p["section_q"])[:200]}
           if isinstance(p.get("section"), int) and isinstance(p.get("section_q"), str)
           else {}),
        "decision": str(rel.get("decision") or p.get("decision") or "")[:20],
        "reason": str(rel.get("reason") or p.get("reason") or "")[:240],
        "relevance_score": rel.get("relevance_score"),
        "source_type": rel.get("source_type"),
        "risk_flags": rel.get("risk_flags") or [],
        "chars": int(clean.get("main_chars") or p.get("chars") or 0),
        "paragraphs": [{"id": f"{page_id}#p{i}", "text": t}
                       for i, t in enumerate(paras)],
        "paragraphs_truncated": truncated,
        "keywords": _page_keywords(body, p.get("title") or clean.get("title")),
        "headings": [str(h)[:160] for h in (clean.get("h2s") or p.get("headings") or [])[:20]],
        "images": imgs,
    }

_MAX_RECORD_BYTES = 4_000_000

def _curation_counts(records: list, unscraped: list = None) -> dict:
    """Counts block of a curation payload. Shared by _write_curation and the
    portal's second-wave append so both recompute the same shape."""
    recs = [r for r in (records or []) if isinstance(r, dict)]
    un = [u for u in (unscraped or []) if isinstance(u, dict)]
    return {
        "pages": len(recs),
        "accepted": sum(1 for r in recs if r.get("decision") == "accept"),
        "quarantined": sum(1 for r in recs if r.get("decision") == "quarantine"),
        "rejected": sum(1 for r in recs if r.get("decision") == "reject"),
        "unscraped_candidates": len(un),
    }

def _shrink_curation_to_cap(payload: dict) -> int:
    """Honest record-size shrink for one curation payload: drop the LAST
    page record until the serialized record fits _MAX_RECORD_BYTES; when a
    single page's paragraphs alone would not fit, halve that page's
    paragraph tail repeatedly. Returns the number of dropped pages. The
    caller writes truncated=true plus a note on the payload."""
    if not isinstance(payload.get("pages"), list):
        return 0
    dropped = 0
    while payload["pages"] and len(json.dumps(payload, default=str).encode()) > _MAX_RECORD_BYTES:
        if len(payload["pages"]) > 1:
            payload["pages"].pop()
            dropped += 1
            continue
        last = payload["pages"][0]
        paras = last.get("paragraphs") or []
        if len(paras) <= 1:
            break
        last["paragraphs"] = paras[:len(paras) // 2]
        last["paragraphs_truncated"] = True
    return dropped

def _write_curation(result: dict, query: str, write_path: Path) -> Optional[Path]:
    """Write <guide>.curation.json: every page the run actually READ, with its
    verdicts and extraction (paragraphs/keywords/images), so the portal can
    show and curate the research instead of discarding it. Additive: the auto
    guide and run-report are untouched. Unscraped candidates are listed as
    urls only (nothing but their search snippet ever existed).

    Paragraphs are captured UNCAPPED with the
    honest truncated flags; the whole record is bound by a 4 MB serialized
    guard that shrinks tail pages first and says exactly what it cut. The
    searches record carries each lane's real engine attribution: the
    manager's engines_tried with the producing ladder keys it did not name
    appended in first-seen ladder order (deduplicated, the union so an
    external lane that added rows keeps its credit), the ladder-derived
    producing lane keys alone when engines_tried came back empty, or the
    caller's selection when no ladder record shows results added (blank
    only when no record names a lane and nothing was selected) so the
    curation view shows what actually served."""
    pages = list(result.get("all_scraped_pages") or [])
    pages += [s for s in (result.get("fill_curation_surplus") or [])]
    seen, records = set(), []
    for p in pages:
        if not isinstance(p, dict):
            continue
        u = p.get("url")
        if not u or u in seen:
            continue
        seen.add(u)
        records.append(_curation_page(p, f"pg{len(records)}"))
    if not records:
        return None
    try:
        from photos import keyword_ladder
        q_kw = [str(k)[:60] for k in (keyword_ladder(query) or [])][:10]
    except Exception:
        q_kw = []
    rr = result.get("run_report") or {}
    scraped_urls = {r["url"] for r in records}
    unscraped = [
        {"url": s.get("url", ""), "decision": s.get("decision", ""),
         "reason": (s.get("reason") or "")[:240]}
        for s in (rr.get("skipped_pages") or [])
        if isinstance(s, dict) and s.get("url") and s.get("url") not in scraped_urls
    ][:200]
    payload = {
        "query": query,
        "query_keywords": q_kw,
        "counts": _curation_counts(records, unscraped),
        **({"sections": result.get("sections")}
           if result.get("mode") == "sections" and result.get("sections")
           else {}),
        "pages": records,
        "unscraped_candidates": unscraped,
        "image_candidates": list(result.get("image_candidates") or []),
        "searches": [
            {"category": s.get("category"), "query": s.get("query"),
             "ok": s.get("ok"), "n": s.get("n"),
             "engines": (s.get("engines") if isinstance(s.get("engines"), list)
                         else [])}
            for s in (result.get("searches") or []) if isinstance(s, dict)
        ],
    }
    cpath = write_path.with_suffix(write_path.suffix + ".curation.json")
    cpath.parent.mkdir(parents=True, exist_ok=True)
    if len(json.dumps(payload, default=str).encode()) > _MAX_RECORD_BYTES:
        dropped = _shrink_curation_to_cap(payload)
        payload["truncated"] = True
        payload["truncation"] = (
            f"record-size guard 4 MB: dropped {dropped} tail page(s) "
            "from the curation record")
        payload["counts"] = _curation_counts(payload["pages"],
                                             payload["unscraped_candidates"])
    cpath.write_text(json.dumps(payload, indent=1, default=str), encoding="utf-8")
    return cpath

# owner deep-researcher integration order 2026-12-13: every run shape leaves
# guide-shaped evidence. The deep run's Master Guide + report site builder
# (_attach_guide + report_build) is UNCHANGED; the two new builders below
# cover the shapes it never reached (one-URL, search-only) and
# write_run_digest makes the small digest file unconditional.
_SOURCES_GUIDE_ROWS = 25
# the verbatim banner (owner deep-researcher integration order 2026-12-13):
# a sources guide claims scraped pages and it never has any to claim
_SOURCES_BANNER = "SEARCH-ONLY EVIDENCE; PAGES NOT SCRAPED"

def _digest_beside(base) -> Path:
    """Digest destination beside an evidence file: DIGEST-<stem>.md, where
    <stem> strips the whole suffix chain (the curation record is
    MASTER-GUIDE-<slug>.md.curation.json and its digest is
    DIGEST-MASTER-GUIDE-<slug>.md — the naming sections.py's
    digest_path_for already uses for the SECTIONS digest)."""
    b = Path(str(base))
    stem = b.name
    while Path(stem).suffix:
        stem = str(Path(stem).with_suffix(""))
    return b.parent / f"DIGEST-{stem}.md"

def _page_slug(url: str) -> str:
    """One-URL guide slug: hostname + last named path step, so the guide
    name says WHICH page it holds instead of smearing the whole URL's
    scheme and query strings into the filename."""
    try:
        import urllib.parse as _up
        parts = _up.urlparse(str(url or ""))
        host = (parts.netloc or "").split(":")[0]
        segs = [s for s in (parts.path or "").split("/") if s]
        raw = "-".join([host or "page", segs[-1] if segs else ""])
        slug = re.sub(r"-{2,}", "-", re.sub(
            r"[^a-z0-9]+", "-", raw.lower())).strip("-")[:48].strip("-")
        return slug or "page"
    except Exception:
        return "page"

def write_single_source_guide(page: dict, query: str, write_path) -> Path:
    """The single-source Master Guide (owner deep-researcher integration
    order 2026-12-13): focus=guide on the one-URL lane writes the page the
    run ACTUALLY fetched — title, url, final_url, the winning transport
    lane with every lane tried, and the page's own paragraphs — under the
    verbatim provenance pattern "single-page scrape, lane <transport>,
    <ts>". A scrape that never produced text records exactly that (its
    error, transport none) and carries NO paragraphs: this guide never
    puts words on disk that the scrape did not return. Paragraphs are
    UNCAPPED full capture with the honest truncated flag, exactly like the
    deep run's curation extraction."""
    page = page if isinstance(page, dict) else {}
    wp = Path(str(write_path))
    wp.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    title = str(page.get("title") or "").strip()
    ok = bool(page.get("ok"))
    text = str(page.get("text") or "")
    lines = ["# Single-Source Master Guide: "
             + (title or str(query or "").strip()
                or str(page.get("url") or "page"))
             + ("" if ok else " (no page text)"),
             "",
             f"single-page scrape, lane {page.get('transport') or 'none'}, "
             f"{ts}",
             ""]
    if str(query or "").strip():
        lines += [f"- query: {query}", ""]
    lines.append(f"- url: {page.get('url') or ''}")
    lines.append(f"- final_url: "
                 f"{page.get('final_url') or page.get('url') or ''}")
    lanes = [str(x) for x in (page.get("lanes_tried") or []) if str(x)]
    if lanes:
        lines.append("- lanes_tried: " + ", ".join(lanes))
    if ok:
        chars = page.get("chars")
        lines.append(f"- chars: {chars if chars is not None else len(text)}"
                     + (" (truncated)" if page.get("truncated") else ""))
        if page.get("fetched"):
            lines.append(f"- fetched: {page.get('fetched')}")
        paras, truncated = _split_paragraphs(text, 0, 400000)
        lines += ["", "## Page text", ""]
        lines.extend(paras)
        if truncated:
            lines += ["", "(paragraph list truncated at the record cap)"]
        if not paras:
            lines += ["(no paragraph text in the scrape record)", ""]
    else:
        err = str(page.get("error") or "")
        lines += ["- outcome: the scrape returned no page text"]
        if err:
            lines.append(f"- error: {err[:500]}")
    wp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return wp

def write_sources_guide(rows: List[dict], query: str, write_path) -> Path:
    """The sources guide (owner deep-researcher integration order
    2026-12-13): focus=guide on the scrape_all=false lane writes the ranked
    search rows and NOTHING the lane did not return — each row is its
    title, url and the search lane's own snippet (an absent snippet stays
    absent, never invented), under the verbatim banner that names what this
    evidence is. No page was fetched for these rows and no caption is
    composed; the row cap says exactly how many ranked rows it hides."""
    wp = Path(str(write_path))
    wp.parent.mkdir(parents=True, exist_ok=True)
    rows = [r for r in (rows or []) if isinstance(r, dict)]
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    lines = [f"# Search Sources: {str(query or '(no query)')}",
             "",
             _SOURCES_BANNER,
             "",
             f"generated: {ts}",
             "",
             f"ranked search rows: {min(len(rows), _SOURCES_GUIDE_ROWS)} "
             f"of {len(rows)}",
             ""]
    for i, r in enumerate(rows[:_SOURCES_GUIDE_ROWS], 1):
        title = str(r.get("title") or "").strip()
        url = str(r.get("url") or "")[:500]
        snippet = str(r.get("snippet") or "").strip()
        lines.append(f"{i}. {title or '(untitled in the search lane’s row)'}"
                     f" — {url}")
        if snippet:
            lines.append(f"   {snippet}")
        lines.append("")
    if len(rows) > _SOURCES_GUIDE_ROWS:
        lines += [f"... {len(rows) - _SOURCES_GUIDE_ROWS} more ranked rows "
                  f"past the {_SOURCES_GUIDE_ROWS}-row cap", ""]
    wp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return wp

def write_run_digest(result: dict) -> Optional[Path]:
    """EVERY run shape leaves its digest (owner deep-researcher integration
    order 2026-12-13): a small DIGEST-*.md beside the evidence the run
    produced (single-source guide, sources guide, curation record or run
    report), any focus. Sections runs skip: their SECTIONS-DIGEST is
    already the run's digest (a decision, not a failure — hence a quiet
    None). One-URL shapes record url, the winning transport, every lane
    tried and the char count; search-only shapes the query, the row count
    and what the ladder said; deep runs a pages / lifted-lane summary.
    fetch_proxy_note rides every digest that carries it (review Important
    (a) 2026-12-13: the deep run computes it and the completion record now
    keeps it — health shows it, the digest keeps it beside the run's
    evidence). FIX ROUND 1 (review Important 1, 2026-12-13): a failed
    derivation or write is recorded as the run's own "run digest failed"
    warning (callers wrap this call too, so a raise still surfaces the same
    line) — a real write failure can never sink back to silence with the
    digest path withheld. The digest is evidence, not load-bearing: the
    WARNING is the failure surface, never a dead run."""
    if not isinstance(result, dict):
        return None
    if result.get("mode") == "sections":
        return None
    try:
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        def _note_lines(acc: List[str]) -> None:
            note = result.get("fetch_proxy_note")
            if note:
                acc.append(f"fetch_proxy_note: {note}")
        if result.get("transport") is not None:
            base = ""
            for key in ("single_source_guide_path", "curation_path",
                        "run_report_path"):
                if result.get(key):
                    base = str(result[key])
                    break
            if base:
                dig = _digest_beside(base)
            else:
                out = _guide_output_path(
                    _page_slug(str(result.get("url") or "")))
                dig = _unique_derived_target(
                    out.parent / f"DIGEST-{out.stem}.md")
            lines = [f"# RUN DIGEST — one-URL scrape",
                     "",
                     f"generated: {ts}",
                     "",
                     f"- url: {result.get('url') or ''}",
                     f"- transport: {result.get('transport') or 'none'}"]
            lanes = [str(x) for x in (result.get("lanes_tried") or [])]
            if lanes:
                lines.append("- lanes_tried: " + ", ".join(lanes))
            if result.get("ok"):
                lines.append(f"- chars: {result.get('chars')}")
                if result.get("title"):
                    lines.append(f"- title: {str(result.get('title'))[:200]}")
            if result.get("error"):
                lines.append(f"- error: {str(result.get('error'))[:300]}")
            _note_lines(lines)
        elif (str(result.get("mode") or "").startswith("search-only")
              or isinstance(result.get("results"), list)):
            base = ""
            for key in ("sources_guide_path", "curation_path"):
                if result.get(key):
                    base = str(result[key])
                    break
            if base:
                dig = _digest_beside(base)
            else:
                out = _guide_output_path(str(result.get("query")
                                             or "search"))
                dig = _unique_derived_target(
                    out.parent / f"DIGEST-{out.stem}.md")
            rows = [r for r in (result.get("results") or [])
                    if isinstance(r, dict)]
            lines = [f"# RUN DIGEST — search-only",
                     "",
                     f"generated: {ts}",
                     "",
                     f"- query: {result.get('query') or ''}",
                     f"- result rows: {len(rows)}",
                     "- pages scraped: 0 (search-only lane; the rows are "
                     "search evidence only, pages never fetched)"]
            if result.get("error"):
                lines.append(f"- error: {str(result.get('error'))[:300]}")
            _note_lines(lines)
        else:
            base = ""
            for key in ("curation_path", "run_report_path"):
                if result.get(key):
                    base = str(result[key])
                    break
            if base:
                dig = _digest_beside(base)
            else:
                out = _guide_output_path(str(result.get("query")
                                             or result.get("question")
                                             or "run"))
                dig = _unique_derived_target(
                    out.parent / f"DIGEST-{out.stem}.md")
            rr = (result.get("run_report")
                  if isinstance(result.get("run_report"), dict) else {})
            pages = [p for p in (result.get("pages_fetched") or [])
                     if isinstance(p, dict)]
            lines = [f"# RUN DIGEST — deep run",
                     "",
                     f"generated: {ts}",
                     "",
                     f"- query: {result.get('question') or result.get('query') or ''}",
                     f"- pages accepted: {len(pages)}",
                     "- pages skipped: "
                     f"{len(result.get('skipped_pages') or [])}",
                     f"- quarantined: {rr.get('quarantined_count', 0)}",
                     f"- rejected: {rr.get('rejected_count', 0)}",
                     f"- findings: {len(result.get('findings') or [])}",
                     f"- sources: {len(result.get('sources') or [])}"]
            lad = [str(x) for x in (result.get("search_ladder") or [])][-8:]
            if lad:
                lines += ["", "lifted lanes:"]
                lines += [f"- {x[:160]}" for x in lad]
            _note_lines(lines)
        dig.parent.mkdir(parents=True, exist_ok=True)
        dig.write_text("\n".join(lines) + "\n", encoding="utf-8")
        result["digest_path"] = str(dig)
        return dig
    except Exception as de:
        # FIX ROUND 1 (review Important 1, 2026-12-13): silent failure is
        # the one thing this seam must never do — the warning lands on the
        # run itself, and the shape's digest path stays unset
        result.setdefault("warnings", []).append(
            f"run digest failed: {str(de)[:140]}")
        return None

# THREAD CONTINUITY (owner deep-researcher integration order 2026-12-13,
# spec §4): the optional thread=<id> tool param turns a series of focused
# micro-calls into ONE evolving brief. Every call appends just the evidence
# ITS run produced (deep/sections accepted pages, the one-URL scraped page,
# search-only ranked rows) to THREAD-<id>-guide.md beside a curation record
# that accumulates everything, deduped by url + content hash of the entry
# body, capped by GREYSEARCH_THREAD_CAP_KB (512 KB; rotation to -2.md,
# never silent truncation). No server-side state: files under a sidecar
# flock, so two concurrent thread calls cannot lose an append.
_THREAD_BANNER = ("thread evidence may include search-only rows "
                  "(snippets; pages not scraped)")
_THREAD_ENTRY_KEYS = ("kind", "url", "title", "snippet", "body", "first",
                      "decision", "chars", "transport", "lanes", "error")

def _thread_base() -> Path:
    """Threads live in the guides tree: GREYSEARCH_OUT_DIR (a directory, or
    a .md file whose parent roots the tree) pins it exactly the way
    _guide_output_path does for guides and digests; unpinned this is the
    repo root, so thread files sit beside the live guides/<date> tree."""
    out = os.environ.get("GREYSEARCH_OUT_DIR", "")
    if out:
        b = Path(out)
        if b.suffix == ".md":
            return b.parent
        return b
    return Path(__file__).resolve().parent

def _thread_key(thread_id: str) -> str:
    """A thread id NAMES FILES: anything outside [A-Za-z0-9_.-] folds to a
    dash (a sanitized name, not an invented one — the raw id is kept on the
    curation record), capped at 64 chars so a runaway id cannot smear a
    path. Empty after the fold is refused one seam higher (ValueError)."""
    return re.sub(r"[^A-Za-z0-9_.-]+", "-",
                  str(thread_id or "").strip())[:64].strip("-.") or ""

def _thread_cap_kb() -> float:
    """GREYSEARCH_THREAD_CAP_KB, read per call (tests shrink it; a bad env
    value falls back to the 512 KB default)."""
    env = (os.environ.get("GREYSEARCH_THREAD_CAP_KB", "") or "").strip()
    try:
        return max(0.1, float(env or 512.0))
    except (TypeError, ValueError):
        return 512.0

def _thread_dir(base: Path) -> Path:
    """The shared directory every file for one UTC day's threads lives in,
    created on demand."""
    d = Path(base) / "guides" / f"{datetime.now(timezone.utc):%Y-%m-%d}"
    d.mkdir(parents=True, exist_ok=True)
    return d

def _thread_guide_name(tid: str, index: int) -> str:
    """Rotation naming: -guide.md for the first, -guide-N.md after."""
    return (f"THREAD-{tid}-guide.md" if index <= 1
            else f"THREAD-{tid}-guide-{index}.md")

def _thread_evidence(result: dict):
    """What ONE call produced, as thread entries (owner deep-researcher
    integration order 2026-12-13, spec §4). The same shape discriminators
    write_run_digest uses pick the lane — a one-URL record by its own
    transport field, a search-only result by mode/results — so a run shape
    can never be read as another. Deep and sections runs contribute their
    ACCEPTED pages only (url, title, decision, first paragraph,
    lanes_tried); quarantined and rejected candidates are the run's other
    verdicts, never thread evidence. Every entry body is the run's own
    text — quoted, never composed."""
    result = result if isinstance(result, dict) else {}
    if result.get("transport") is not None:
        err = str(result.get("error") or "")
        chars = (result.get("chars")
                 if result.get("chars") is not None
                 else len(str(result.get("text") or "")))
        body = (str(result.get("title") or "").strip()
                + "\n" + f"chars={chars} transport={result.get('transport') or 'none'}"
                + (f"\n{err}" if err else ""))
        return "one-URL", [{
            "kind": "one-URL",
            "url": str(result.get("url") or "")[:500],
            "title": str(result.get("title") or "")[:200],
            "chars": chars,
            "transport": str(result.get("transport") or "none"),
            "lanes": [str(x) for x in (result.get("lanes_tried") or [])][:12],
            "error": err,
            "body": body}]
    _mode = str(result.get("mode") or "")
    if _mode.startswith("search-only") or isinstance(result.get("results"),
                                                     list):
        rows = []
        for r in (result.get("results") or []):
            if not isinstance(r, dict):
                continue
            _title = str(r.get("title") or "").strip()
            _snip = str(r.get("snippet") or "").strip()
            rows.append({"kind": "search-only",
                         "url": str(r.get("url") or "")[:500],
                         "title": _title[:200],
                         # the snippet is the row's ONLY content: the page
                         # was never scraped, so the [snippet] mark is the
                         # honesty banner's entry-level echo
                         "snippet": True,
                         "body": f"{_title}\n{_snip}"})
        return "search-only", rows
    pages = [p for p in (result.get("all_scraped_pages") or [])
             if isinstance(p, dict)]
    pages += [p for p in (result.get("fill_curation_surplus") or [])
              if isinstance(p, dict)]
    if not pages:
        pages = [p for p in (result.get("pages_fetched") or [])
                 if isinstance(p, dict)]
    kind = "sections" if _mode == "sections" else "deep"
    rows, seen_urls = [], set()
    for p in pages:
        _rel = p.get("relevance") if isinstance(p.get("relevance"), dict) \
            else {}
        _clean = p.get("clean") if isinstance(p.get("clean"), dict) else {}
        _dec = str(_rel.get("decision") or p.get("decision") or "")
        if _dec and _dec != "accept":
            continue
        url = str(p.get("url") or "")[:500]
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        title = str(p.get("title") or _clean.get("title") or "")[:200]
        paras, _t = _split_paragraphs(
            _clean.get("body_text") or p.get("text"), 1, 4000)
        first = paras[0] if paras else ""
        rows.append({"kind": kind, "url": url, "title": title,
                     # an undecisioned page stays UNJUDGED in the thread
                     # (review minor, 2026-12-13): it is never dressed as
                     # 'accept' for want of a score
                     "decision": _dec or "unjudged",
                     "lanes": [str(x) for x in (p.get("lanes_tried") or [])][:12],
                     "first": first,
                     "body": f"{title}\ndecision={_dec or 'unjudged'}\n{first}"})
    return kind, rows

def _thread_entry_lines(e: dict, stamp_run: str, ts: str) -> List[str]:
    """One entry's markdown block. Carries the entry's content and the
    per-run stamp (run id + ts) but NOT the dedup-relevant body in the
    stamp line: the stamp varies per call, so only the content above it
    ever reaches the hash. Search-only rows are marked "[snippet]" on the
    title line, and a failed one-URL scrape records its no-text outcome
    instead of dressing the block as page evidence."""
    head = str(e.get("title") or "").strip() or "(untitled row)"
    if e.get("snippet"):
        head = "[snippet] " + head
    lines = [f"### {head}",
             f"> run {stamp_run} | appended {ts}"]
    if e.get("url"):
        lines.append(f"- url: {e['url']}")
    kind = str(e.get("kind") or "")
    if kind == "one-URL":
        lines += [f"- chars: {e.get('chars', 0)}",
                  f"- transport: {e.get('transport') or 'none'}"]
        if e.get("lanes"):
            lines.append("- lanes_tried: " + ", ".join(e["lanes"]))
        if e.get("error"):
            lines += ["- outcome: the scrape returned no page text",
                      f"- error: {str(e['error'])[:300]}"]
    elif e.get("decision"):
        lines.append(f"- decision: {e['decision']}")
        if e.get("lanes"):
            lines.append("- lanes_tried: " + ", ".join(e["lanes"]))
    body = str(e.get("body") or "")
    if kind == "search-only":
        # the row's own snippet, verbatim; a row the lane returned without
        # a snippet shows none — nothing is composed for it
        snip = body.split("\n", 1)[1].strip() if "\n" in body else ""
        if snip:
            lines.append(f"- snippet: {snip}")
    elif kind in ("deep", "sections") and str(e.get("first") or "").strip():
        lines += ["", str(e["first"])]
    return lines

def _thread_result_compact(thread_result: Any) -> dict:
    """The health-record slice of one thread append (review IMPORTANT,
    2026-12-13): a background run's completion record carries exactly the
    counts a polling caller needs — appended / deduped / rotated and where
    the guide lives — instead of forcing a file read to learn them."""
    _tr = thread_result if isinstance(thread_result, dict) else {}
    return {"appended": int(_tr.get("appended") or 0),
            "deduped": int(_tr.get("deduped") or 0),
            "rotated": bool(_tr.get("rotated")),
            "guide_path": str(_tr.get("guide_path") or "")}

def _thread_guide_header(raw_id: str, tid: str, cap_kb: float,
                         day_dir: str, rotated_from: str = "",
                         prior_days: List[str] = ()) -> str:
    """A fresh guide file's header, written once. The banner is the thread
    honesty line: the file MAY hold search-only rows one day even before
    any arrived, so it says so from birth. The date-scoping line is the
    cross-midnight boundary (review 2026-12-13): threads restart per day
    with no cross-day dedup, and a ledger from a prior day is named so
    the thread stays discoverable in both directions."""
    lines = [f"# Thread: {raw_id} — evolving evidence",
             "",
             "evidence appends below, deduped across calls; the guide "
             f"rotates at GREYSEARCH_THREAD_CAP_KB ({cap_kb:g} KB) to "
             f"THREAD-{tid}-guide-N.md — entries are never truncated "
             "(the curation record keeps every entry)",
             "",
             f"thread is date-scoped (guides/{day_dir}/); see "
             f"THREAD-{tid}-curation.json here for the ledger",
             ""]
    if prior_days:
        lines += [f"prior day(s): " + ", ".join(f"guides/{d}/"
                                                for d in prior_days)
                  + " — no cross-day dedup", ""]
    lines += [_THREAD_BANNER,
              ""]
    if rotated_from:
        lines += [f"rotated in from {rotated_from} past the cap", ""]
    return "\n".join(lines) + "\n"

def thread_append(thread_id: str, result: dict, base: Path = None,
                  run_id: str = "") -> dict:
    """Append one call's evidence to an evolving thread (owner deep-
    researcher integration order 2026-12-13, spec §4). Calls sharing a
    thread id append into <base>/guides/<date>/THREAD-<id>-guide.md and
    THREAD-<id>-curation.json; evidence is deduped by (url, content hash
    of the entry body), so re-appending an already-seen run result yields
    {appended: 0} and the guide file is left byte-identical while the
    curation record still stamps the attempt. The guide rotates to
    -guide-N.md at GREYSEARCH_THREAD_CAP_KB (default 512 KB) and the
    curation record keeps every entry regardless, with the rotation
    marker. Cross-call safety rides one fcntl flock on a sidecar .lock
    (released in finally) around the whole read-modify-write.

    Returns {thread, appended, deduped, rotated, guide_path,
    curation_path}; a call with no evidence at all creates nothing."""
    if not isinstance(thread_id, str) or not thread_id.strip():
        raise ValueError("thread must be a non-empty string id")
    tid = _thread_key(thread_id)
    if not tid:
        raise ValueError(f"thread id {thread_id!r} sanitizes to an empty name")
    tree = Path(base) if base is not None else _thread_base()
    tdir = _thread_dir(tree)
    cap_kb = _thread_cap_kb()
    stamp_run = str(run_id
                    or (result.get("run_id")
                        if isinstance(result, dict) else "")
                    or "direct-call")[:80]
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    lock_path = tdir / f"THREAD-{tid}.lock"
    with open(lock_path, "a+b") as _lf:
        fcntl.flock(_lf, fcntl.LOCK_EX)
        try:
            return _thread_append_locked(tid, thread_id, result, tree, tdir,
                                         cap_kb, stamp_run, ts)
        finally:
            fcntl.flock(_lf, fcntl.LOCK_UN)

def _thread_append_locked(tid: str, raw_id: str, result: dict, tree: Path,
                          tdir: Path,
                          cap_kb: float, stamp_run: str, ts: str) -> dict:
    cur_path = tdir / f"THREAD-{tid}-curation.json"
    cur = {}
    if cur_path.exists():
        try:
            cur = json.loads(cur_path.read_text(encoding="utf-8"))
        except Exception:
            # a record that cannot be read must not invent dedup state:
            # the guide file keeps its content while this call restarts the
            # record, and the repair itself is named where the stamps live
            cur = {"note": "curation record was unreadable; dedup state "
                           "restarted, the guide file continues"}
    cur.setdefault("thread_id", raw_id)
    cur["thread_key"] = tid
    cur.setdefault("entries", [])
    cur.setdefault("history", [])
    cur.setdefault("rotations", 0)
    cur["index"] = int(cur.get("index") or 1)
    cur["rotations"] = int(cur.get("rotations") or 0)
    # rotation state survives a lost/unreadable record: the guide files on
    # disk are its floor, so a restart never clobbers an older rotation
    _pat = re.compile(rf"THREAD-{re.escape(tid)}-guide(?:-(\d+))?\.md$")
    disk_max = 1
    for f in tdir.glob(f"THREAD-{tid}-guide*.md"):
        _m = _pat.fullmatch(f.name)
        if _m:
            disk_max = max(disk_max, int(_m.group(1) or 1))
    if cur["index"] < disk_max:
        cur["index"] = disk_max
    _guide_name = _thread_guide_name(tid, cur["index"])
    _guide_path = tdir / _guide_name
    _first_write = not _guide_path.exists()
    # the cross-midnight ledger pointer (review boundary, 2026-12-13):
    # curation records for this thread in OTHER day dirs are named in any
    # header this call writes, so a thread that restarted at midnight
    # stays discoverable back toward its earlier days
    try:
        _prior_days: List[str] = sorted(
            p.parent.name for p in
            tree.glob(f"guides/*/THREAD-{tid}-curation.json")
            if p.parent != tdir)
    except Exception:
        _prior_days = []

    kind, cands = _thread_evidence(result)
    seen = {(str(e.get("url") or ""), str(e.get("body_hash") or ""))
            for e in cur["entries"]}
    fresh, appended, deduped = [], 0, 0
    for c in cands:
        if not str(c.get("url") or "").strip() \
                and not str(c.get("body") or "").strip():
            continue
        body_hash = hashlib.sha256(
            str(c.get("body") or "").encode("utf-8")).hexdigest()
        if (str(c.get("url") or ""), body_hash) in seen:
            deduped += 1
            continue
        seen.add((str(c.get("url") or ""), body_hash))
        fresh.append({**c, "body_hash": body_hash})
        appended += 1

    rotated = False
    if fresh:
        if _first_write:
            _guide_path.write_text(_thread_guide_header(
                raw_id, tid, cap_kb, day_dir=tdir.name,
                prior_days=_prior_days), encoding="utf-8")
        blocks = []
        for e in fresh:
            blocks.append("\n".join(_thread_entry_lines(e, stamp_run, ts)))
        with open(_guide_path, "a", encoding="utf-8") as _gh:
            _gh.write("\n\n" + "\n\n".join(blocks) + "\n")
        for e in fresh:
            # every entry lands in the file of THIS append, so the record
            # names exactly where the text lives even past a rotation
            e["guide_file"] = _guide_name
            e["appended_ts"] = ts
            e["run"] = stamp_run
        if _guide_path.stat().st_size > int(cap_kb * 1024):
            _next = cur["index"] + 1
            _new_name = f"THREAD-{tid}-guide-{_next}.md"
            with open(_guide_path, "a", encoding="utf-8") as _gh:
                _gh.write(f"(thread guide rotated past the {cap_kb:g} KB "
                          f"cap to {_new_name}; entries continue there, "
                          "the curation record keeps everything)\n")
            _new_path = tdir / _new_name
            _new_path.write_text(_thread_guide_header(
                raw_id, tid, cap_kb, day_dir=tdir.name,
                rotated_from=_guide_name, prior_days=_prior_days),
                encoding="utf-8")
            cur["index"] = _next
            cur["rotations"] = int(cur.get("rotations") or 0) + 1
            rotated = True
            _guide_name, _guide_path = _new_name, _new_path

    _have_files = cur_path.exists() or any(
        tdir.glob(f"THREAD-{tid}-guide*.md")) or bool(fresh)
    if not _have_files:
        # nothing to append and no thread on disk: creating an empty guide
        # would promise evidence the run did not produce
        return {"thread": raw_id, "appended": 0, "deduped": 0,
                "rotated": False, "guide_path": "", "curation_path": ""}
    cur["active_guide"] = _guide_name
    hist = {"ts": ts, "run": stamp_run, "shape": str(kind),
            "appended": appended, "deduped": deduped}
    if rotated:
        hist.update({"rotated": True, "rotated_to": _guide_name})
    cur["history"].append(hist)
    for e in fresh:
        cur["entries"].append({k: e.get(k) for k in _THREAD_ENTRY_KEYS}
                              | {"body_hash": e.get("body_hash") or "",
                                 "guide_file": e.get("guide_file") or "",
                                 "appended_ts": ts, "run": stamp_run})
    cur_path.write_text(json.dumps(cur, indent=2, default=str) + "\n",
                        encoding="utf-8")
    return {"thread": raw_id, "appended": appended, "deduped": deduped,
            "rotated": rotated, "guide_path": str(_guide_path),
            "curation_path": str(cur_path)}

def _apply_thread_append(result: dict, thread_id: str,
                         run_id: str = "") -> dict:
    """The ONE append seam every shape rides (owner deep-researcher
    integration order 2026-12-13): _post_run_passes for deep and sections
    (via the merged result), dispatch for the one-URL and search-only
    lanes. A failed append warns instead of failing the run; the thread id
    still rides the record, so health shows the continuity attempt even
    when its write broke."""
    try:
        _th = thread_append(thread_id, result, _thread_base(),
                            run_id=str(run_id or ""))
        result["thread_result"] = _th
        result.setdefault("thread", thread_id)
        if _th.get("guide_path"):
            result["thread_guide_path"] = _th["guide_path"]
        return _th
    except Exception as te:
        result["thread"] = thread_id
        result.setdefault("warnings", []).append(
            f"thread append failed: {str(te)[:140]}")
        return {}

def _attach_guide(result: dict, query: str, write_path: Path,
                  tier: str = "", run_id: str = "") -> dict:
    output_spec = None
    try:
        import llm_audit as _la
        # Compose-mode provenance: the mode that WILL run for composition,
        # named before anything is attempted. The kill switch always wins: with
        # GREYSEARCH_NO_MODEL set the lane stays rules-only even when the
        # audit gate itself is opted in.
        if _la.audit_allowed() and not _la.no_model():
            _policy = "llm-fallback (opted in)"
        else:
            _policy = "rules (default)"
        _mode_reason = (
            "rules mode (model lane off by policy: GREYSEARCH_NO_MODEL)"
            if (_la.audit_allowed() and _la.no_model())
            else "audit gate closed (set GREYSEARCH_ALLOW_LLM_AUDIT=1 to opt in)"
            if not _la.audit_allowed()
            else "opted in")
    except Exception as _le:
        _la = None
        _policy = "rules (default)"
        _mode_reason = f"model-lane probe failed: {str(_le)[:120]}"
    result["llm_audit"] = {"used": False, "policy": _policy,
                           "reason": _mode_reason}
    try:
        from dossier import build_dossier
        doss = build_dossier(result, query)
        result["dossier"] = doss
        if _la is not None and _la.audit_allowed() and not _la.no_model() \
                and _la.endpoint_ok():
            output_spec = _la.spec_for_compose(query, doss)
            if output_spec:
                result["llm_audit"] = {"used": True,
                                       "policy": _policy,
                                       "model": output_spec.get("model"),
                                       "dossier_chars": doss and len(doss)}
            else:
                result["llm_audit"] = {"used": False,
                                       "policy": _policy,
                                       "reason": "audit unparsable/insufficient"}
        else:
            if _la is None:
                result["llm_audit"] = {"used": False, "policy": _policy,
                                       "reason": _mode_reason}
            elif not _la.audit_allowed():
                result["llm_audit"] = {"used": False, "policy": _policy,
                                       "reason": _mode_reason}
            elif _la.no_model():
                result["llm_audit"] = {"used": False, "policy": _policy,
                                       "reason": _mode_reason}
            else:
                result["llm_audit"] = {"used": False, "policy": _policy,
                                       "reason": ("endpoint down "
                                                  "(deterministic path)")}
    except Exception as _ae:
        result["llm_audit"] = {"used": False, "policy": _policy,
                               "reason": f"stage error: {str(_ae)[:120]}"}

    chapters_md = ""
    try:
        import llm_audit as _compose
        chapters, creason = _compose.compose_chapters(
            query, result.get("pages_fetched") or [], tier=(tier or ""))
        result["llm_compose"] = {"chapters": len(chapters), "reason": creason}
        if chapters:
            chapters_md = ("## Long-form findings (model-composed)\n\n"
                           "Model-written summary of the accepted sources; "
                           "verify against the full texts below.\n\n"
                           + "\n\n".join(f"### {c['heading']}\n\n{c['text']}"
                                         for c in chapters))
    except Exception as _ce:
        result["llm_compose"] = {"chapters": 0,
                                 "reason": f"compose stage error: "
                                           f"{str(_ce)[:100]}"}
    try:
        from greysearch_publisher import publish_from_greysearch
        md = publish_from_greysearch(
            title=f"Master Guide: {query[:100]}",
            executive_brief=None,
            greysearch_result=result,
            write_to=str(write_path),
            output_spec=output_spec,
            tier=tier,
            question=query,
            chapters_md=chapters_md)
        result["master_guide"] = {
            "path": str(write_path),
            "chars": len(md),
            "written": write_path.exists(),
            "preview": md[:_GUIDE_PREVIEW],
        }
    except Exception as pe:
        result.setdefault("warnings", []).append(f"publisher failed: {str(pe)[:200]}")

    rr = result.get("run_report")
    if isinstance(rr, dict):
        try:
            report_path = write_path.with_suffix(write_path.suffix + ".run-report.json")
            report_path.write_text(json.dumps(rr, indent=2, default=str),
                                   encoding="utf-8")
            result["run_report_path"] = str(report_path)
        except Exception as re_:
            result.setdefault("warnings", []).append(
                f"run report write failed: {str(re_)[:140]}")

    try:
        cp = _write_curation(result, query, write_path)
        if cp:
            result["curation_path"] = str(cp)
    except Exception as ce:
        result.setdefault("warnings", []).append(
            f"curation write failed: {str(ce)[:140]}")

    if result.get("master_guide", {}).get("written"):
        try:
            _corpus_related(query, write_path)
            result["master_guide"]["corpus_related_added"] = True
        except Exception as ce:
            result.setdefault("warnings", []).append(
                f"corpus-related failed: {str(ce)[:140]}")

    # THE REPORT WEBSITE IS THE PRODUCT AND NO .md EVER SHIPS (owner
    # 2026-11-30): the published guide text is converted through the report
    # publisher into REPORT-<slug>/index.html, then the intermediate .md is
    # removed. Sessions opening guide_path get the website.
    try:
        if result.get("master_guide", {}).get("written"):
            # THE ONE STANDARD: every run publishes the multi-page site
            # through the local-relevance pipeline (owner 2026-11-30), the
            # .md is consumed as a legacy input and then removed.
            import report_build as _rb
            report_dir = write_path.parent / write_path.stem.replace(
                "MASTER-GUIDE-", "REPORT-", 1)
            report_dir.mkdir(parents=True, exist_ok=True)
            md_copy = report_dir / "REPORT-FULL.md"
            if not md_copy.exists():
                try:
                    import shutil
                    shutil.copy2(write_path, md_copy)
                except Exception:
                    pass
            # machine text copy: the capture chain reads the run's text
            # from HERE after the .md is consumed (an empty capture can
            # never again come from a deleted file)
            try:
                (report_dir / "data").mkdir(parents=True, exist_ok=True)
                (report_dir / "data" / "guide-text.txt").write_text(
                    md_copy.read_text(errors="ignore"))
            except Exception:
                pass
            if run_id:
                _set_run(run_id, text_path=str(
                    report_dir / "data" / "guide-text.txt"),
                    report_dir=str(report_dir))
            try:
                import site_publish
                out = site_publish.publish_site(report_dir, query[:90])
            except Exception:
                out = None
            if not (out and (report_dir / "index.html").exists()):
                # fallback: the legacy single-page builder still works
                _rb.build(report_dir, report_dir / "index.html",
                          title=query[:90])
            if (report_dir / "index.html").exists():
                try:
                    write_path.unlink()
                except Exception:
                    pass
                result["master_guide"]["path"] = str(
                    report_dir / "index.html")
                result["site"] = {"path": str(report_dir),
                                  "pages": len(list(
                                      report_dir.glob("*.html"))),
                                  "built": True,
                                  "gate": (out or {}).get("gate") or {}}
    except Exception as se:
        result.setdefault("warnings", []).append(
            f"report site build failed (isolated): {str(se)[:160]}")
    return result

def _url_scrape_with_ladder(url: str, rec: dict) -> dict:
    """The one-URL scrape's ladder leg (owner deep-researcher integration,
    2026-12-13): a wall-wounded browser record goes on through the SAME
    per-URL transport ladder the deep loop uses (chrome-static, the
    static-proxy arms, the direct-static rung), and whatever the final
    record is, it names every lane that ran in lanes_tried plus the winning
    transport. A browser-lane win is exactly the record it always was -
    same values, only the winning transport stamped on top - and a failure
    that is not wall-shaped (thin body, empty page, an excluded domain)
    stands where the browser lane left it, with no arms spent. Wall-shaped
    covers the captcha class too (final review wave 2026-12-13): a
    solver-exhausted browser record ("captcha persisted after solver
    wait...") hands off to the ladder like any 40x. The proxy state is
    CALLER-OWNED per call (same posture as new_wedge_state): the run keeps
    no bench and the absent-arm honesty line is a one-call story."""
    if rec.get("ok"):
        return {**rec, "transport": "browser-lane",
                "lanes_tried": ["cdp-slot"]}
    _err = str(rec.get("error") or "")
    _wedge = False
    try:
        import browser_session as _bs_l
        _wedge = bool(_bs_l.is_wedge_error(_err))
    except Exception:
        _wedge = False
    if not (research_bridge.is_scrape_wall_failure(_err)
            or research_bridge.is_access_wall_failure(
                _err, rec.get("status_code"))
            or research_bridge.is_captcha_wall_failure(_err)
            or _wedge):
        return {**rec, "transport": "none", "lanes_tried": ["cdp-slot"]}
    import fetch_proxies as _fp_l
    _providers, _honesty = _fp_l.load_providers()
    _proxy_state = _fp_l.new_state(_providers)
    _proxy_state["load_honesty"] = _honesty
    rec = research_bridge.scrape_with_ladder(
        url, lambda _u, _rec=dict(rec): _rec, proxy_state=_proxy_state)
    if _proxy_state.get("honesty"):
        # the per-call fetch-proxy honesty line (owner deep-researcher order
        # 2026-12-13): an absent, benched or killed provider arm names
        # itself on the record - never as a lane that did not run
        rec["fetch_proxy_note"] = _proxy_state["honesty"]
    _lanes = list(rec.get("lanes_tried") or [])
    _winner = str(_lanes[-1] or "") if _lanes else ""
    if rec.get("ok"):
        rec["transport"] = ("static-proxy-" + _winner.removeprefix(
            "static-proxy-")
                            if _winner.startswith("static-proxy-")
                            else "static")
    else:
        rec["transport"] = "none"
    return rec

def _guarded_url_scrape(url: str, slot: str = ""):
    """One-URL scrape. The old shape refused outright when the deep lock
    was held ("another run holds the browser") — the scrape NEVER re-ran,
    which the owner called out directly. It now runs on its own bound lane
    (a new lane spawns when the pool is taken, and this lane is marked
    in-run so the NEXT bind spawns a fresh port instead of stacking two
    scrapes on one browser)."""
    if slot:
        try:
            import browser_session as _bs_slot
            _bs_slot.set_thread_slot(slot)
        except Exception:
            pass
    _mark = _slot_active_mark(slot) if slot else None
    try:
        return _url_scrape_with_ladder(
            url, research_scrape(url, max_chars=0, slot=slot))
    finally:
        if _mark:
            _mark()

def _inline_deep(query: str, categories, max_results: int, budget: float,
                 write_path: Path, slot_note: str, pinned=None,
                 search_proxy=None, tier: str = "", slot: str = "",
                 focus: str = "info", thread_id: str = ""):
    """background=false deep run, still on the dispatcher thread."""
    if slot_note:
        import re as _re_t
        _m = _re_t.search(r"task-(\d+)", slot_note)
        slot = slot or (f"task-{_m.group(1)}" if _m else "")
    _mark = _slot_active_mark(slot) if slot else None
    try:
        result = _execute_deep(query, categories, max_results, budget,
                               pinned=pinned, search_proxy=search_proxy,
                               tier=tier, slot=slot)
    finally:
        if _mark:
            _mark()
    return _post_run_passes(result, query, write_path, tier=tier,
                            focus=focus, thread_id=thread_id)

_TASK_RE = re.compile(r"^(?:task-)?([1-9][0-9]{0,3})$", re.IGNORECASE)

def _slot_candidates() -> List[str]:
    """Free-slot preference order taken straight from the slot maps
    (task-3 first, then every slot sorted by number). The map is the
    truth: nothing is hardcoded, and lanes spawned at runtime appear
    here the moment they are registered."""
    import browser_ports as _bports
    ids = _bports.slot_ids()
    head = ["task-3"] if "task-3" in ids else []
    return head + [t for t in ids if t != "task-3"]

def _cdp_answers(port: int) -> bool:
    """True when a CDP endpoint answers on 127.0.0.1:<port> (1.5s timeout)."""
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/json/version", timeout=1.5) as r:
            return r.status == 200
    except Exception:
        return False

def _slot_reg_entry(tid: str) -> dict:
    try:
        reg = pipeline.task_registry()
        return (reg or {}).get(tid) or {}
    except Exception:
        return {}

def _reap_orphan_browser(tid: str, port: int) -> bool:
    """Kill a dead-claim slot browser. Scoped: only processes whose cmdline
    carries THIS slot's profile dir or this slot's port. Never touches another
    slot or another client's browser. True when the port stops answering."""
    pids: set = set()
    profile_dir = os.path.join(str(Path.home()), ".cache", "greysearch",
                               f"{tid}-profile")
    for pattern in (profile_dir, f"remote-debugging-port={port}"):
        try:
            r = subprocess.run(["pgrep", "-f", pattern],
                               capture_output=True, text=True, timeout=10)
            for line in r.stdout.split("\n"):
                line = line.strip()
                if line.isdigit():
                    pids.add(int(line))
        except Exception:
            pass
    pids.discard(os.getpid())
    if not pids:
        return not _cdp_answers(port)
    for pid in sorted(pids, reverse=True):
        try:
            os.kill(pid, 15)
        except Exception:
            continue
    time.sleep(1.0)
    survivors = []
    for pid in sorted(pids, reverse=True):
        try:
            os.kill(pid, 0)
            survivors.append(pid)
        except Exception:
            pass
    for pid in survivors:
        try:
            os.kill(pid, 9)
        except Exception:
            pass
    time.sleep(0.5)
    return not _cdp_answers(port)


def _slot_busy_reason(tid: str, port: int) -> str:
    """Why this slot is NOT free, or '' when it is. Conflict signals: a live
    registry owner process that is not this one, an answering CDP port with
    no live registered owner (a foreign browser nobody registered; never
    touch, never steal), a dead-owner browser that must be reaped before
    the slot can bind, and — since the no-busy-lanes wave (owner order
    2026-12-03) — a slot THIS process is actively running on: the binder
    skips past it (the next candidate or a brand-new lane) instead of
    stacking a second run onto the same browser. What this no longer
    returns is a reason to REFUSE a caller: a full pool spawns a new lane."""
    entry = _slot_reg_entry(tid)
    pid = entry.get("pid")
    if isinstance(pid, int) and pid == os.getpid():
        with _SLOT_RUNS_GUARD:
            if _SLOT_ACTIVE.get(tid, 0) > 0:
                return (f"slot {tid} :{port} is this session's active run "
                        "lane; binding another")
        return ""
    if isinstance(pid, int) and pid > 0:
        try:
            os.kill(pid, 0)
            return (f"slot {tid} :{port} owned by live session "
                    f"{entry.get('owner_session') or 'unknown'} (pid {pid})")
        except ProcessLookupError:
            pass
        except PermissionError:
            return (f"slot {tid} :{port} owned by live session "
                    f"{entry.get('owner_session') or 'unknown'} (pid {pid})")
    if not entry and _cdp_answers(port):
        return f"a browser is already running on {tid} port {port} (unregistered)"
    if entry and _cdp_answers(port):
        if not _reap_orphan_browser(tid, port):
            return (f"a browser is still answering on {tid} port {port} "
                    f"after an orphan-reap attempt (registered owner is dead)")
    return ""

def _slot_registry_lock_path() -> str:
    """Companion lockfile for the slot registry, next to the registry the
    pipeline keeps. The registry write is a read-modify-write with no lock
    of its own, so two processes racing _bind_slot could both pass the
    busy-check and claim the same slot; taking this lock around check plus
    assign makes the pair atomic between processes."""
    try:
        base = str(pipeline._TASK_REG_PATH)
    except Exception:
        base = os.path.join(os.path.expanduser("~/.cache/greysearch"),
                            "task-registry.json")
    return base + ".lock"


def _sweep_stale_slots() -> list:
    """Stale-claim sweep: a registry claim whose owning pid is dead
    AND whose lane port has no live browser lies about lane occupancy; it
    keeps a free lane looking busy forever (the busy check only trusts
    live pids, but re-registration used to overwrite a stale entry while
    an earlier silent-claim defect let duplicates ride). Dropped from the
    registry under the write lock before the binder's free-slot scan; a
    claim with a live pid or a live browser stays (the busy path reaps
    orphan browsers itself)."""
    swept: list = []
    try:
        reg = dict(pipeline.task_registry() or {})
    except Exception:
        return swept
    import browser_ports as _bports
    for tk, entry in list(reg.items()):
        if not str(tk).startswith("task-"):
            continue
        pid = (entry or {}).get("pid")
        alive = False
        if isinstance(pid, int) and pid > 0:
            try:
                os.kill(pid, 0)
                alive = True
            except OSError:
                alive = False
        if alive:
            continue
        try:
            port = int(_bports.resolve(task=tk).get("port") or 0)
        except Exception:
            port = 0
        try:
            alive_cdp = bool(_cdp_answers(port))
        except Exception:
            alive_cdp = False
        if alive_cdp:
            continue
        try:
            pipeline.task_registry(forget=tk)
            swept.append(tk)
        except Exception as _fs:
            print("greysearch: stale slot forget failed for %s: %s"
                  % (tk, str(_fs)[:120]), file=sys.stderr, flush=True)
    if swept:
        print("greysearch: swept %d stale slot claim(s): %s"
              % (len(swept), ", ".join(swept)), file=sys.stderr, flush=True)
    return swept


def _bind_slot(task_id: str = "") -> tuple:
    """Bind this run to a browser task slot. task_id empty = AUTO-ASSIGN:
    prefer task-3, then free map slots by number, and, when every lane is
    busy, spawn a brand-new lane (task-(max+1), own port, own profile,
    registered in the shared slot map) so search volume never queues on a
    slot cap. An explicit task_id may also name a number the map does not
    have yet: that lane is created on demand the same way. Slots owned by
    another live client are never taken; an unregistered browser holding
    a port also blocks that slot. Writes the slot registry and sets
    RESEARCH_TASK so CDP-side resolvers pick the slot's own port. The busy
    check, the map registration and the registry write happen under a
    cross-process lock; the pass also sweeps dead-owner claims (dead pid +
    no live browser = dropped) so a freed lane is findable again. A claim
    write that fails aborts the bind loudly (ValueError): no persisted
    claim, no lane handout, because returning an unregistered slot would
    lie to the next client. Raises ValueError for an explicit lane that is
    genuinely busy (never stolen, never substituted), a bad task number,
    or an unwritable claim."""
    import fcntl
    import browser_ports as _bports
    want = ""
    if task_id:
        mt = _TASK_RE.match(str(task_id).strip())
        if not mt:
            raise ValueError(
                f"bad task_id {task_id!r}: use a task number like 'task-3' "
                "(or '3'); unknown numbers are created as new lanes")
        want = f"task-{mt.group(1)}"
        try:
            have = _bports.slot_ids()
        except Exception:
            have = []
        candidates = [want] if want in have else []
        spawn_wanted = want not in have
    else:
        candidates = _slot_candidates()
        spawn_wanted = True
    lockp = _slot_registry_lock_path()
    os.makedirs(os.path.dirname(lockp), exist_ok=True)
    with open(lockp, "a+") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            _sweep_stale_slots()
            conflicts = []
            for tid in candidates:
                port = int(_bports.resolve(task=tid)["port"])
                reason = _slot_busy_reason(tid, port)
                if reason:
                    conflicts.append(reason)
                    if task_id:
                        break
                    continue
                try:
                    pipeline.task_registry(assign=tid, task_id=tid)
                except Exception as _tr:
                    # the claim MUST persist: a silent write failure lies to
                    # the next client about the slot, so refuse the handout
                    raise ValueError(
                        f"the slot claim for {tid} could not be written to "
                        "the task registry; refusing to hand out a lane the "
                        "next client cannot see ("
                        + str(_tr)[:160] + ")") from _tr
                # RESEARCH_TASK is the documented mechanism the searx.space
                # browser rung reads when it resolves its slot on a fresh
                # thread (browser_session's env fallback). It is PROCESS-WIDE
                # state, so this only stays correct under the single-process
                # assumption: one dispatch server per process, and a caller
                # must take the slot AFTER the busy/slot checks pass (see
                # dispatch) — a rejected or racing call never rewrites the
                # env out from under the run that holds the lock. A second
                # greysearch process keeps its own env copy anyway; its
                # lanes are governed by the registry and ports, not here.
                os.environ["RESEARCH_TASK"] = tid
                note = (f"task slot assigned: {tid} (port {port}, "
                        "registry written)")
                if len(candidates) > 1:
                    taken = list(conflicts)
                    note += (f"; skipped: {'; '.join(taken)}" if taken else
                             "; no other live greysearch sessions")
                return tid, note
            if not spawn_wanted:
                raise ValueError("no free browser slot: "
                                 + "; ".join(conflicts))
            # every lane is busy (or the requested number is brand-new):
            # spawn a new lane instead of failing the run on volume
            entry = _bports.bind_new_slot(
                int(want.split("-")[1]) if want else None)
            tid = str(entry["key"])
            port = int(entry["port"])
            try:
                pipeline.task_registry(assign=tid, task_id=tid)
            except Exception as _tr:
                # same rule as the free-slot claim: no persisted claim, no
                # lane handout
                raise ValueError(
                    f"the slot claim for {tid} could not be written to "
                    "the task registry; refusing to hand out a lane the "
                    "next client cannot see ("
                    + str(_tr)[:160] + ")") from _tr
            # same env write, same single-process assumption (see above):
            # process-wide RESEARCH_TASK names this run's lane for the
            # searx.space browser rung's fresh-thread resolver.
            os.environ["RESEARCH_TASK"] = tid
            note = (f"new browser lane spawned: {tid} (port {port}"
                    f"{'' if want else ', all lanes busy'}, registry written)")
            return tid, note
        finally:
            fcntl.flock(lk, fcntl.LOCK_UN)

def _slot_map() -> Dict[str, dict]:
    """Slot map for health: per-slot port, CDP-alive, registry owner."""
    import browser_ports as _bports
    reg = {}
    try:
        reg = pipeline.task_registry() or {}
    except Exception:
        pass
    out: Dict[str, dict] = {}
    for tid in _slot_candidates():
        try:
            port = int(_bports.resolve(task=tid)["port"])
        except Exception:
            continue
        entry = reg.get(tid) or {}
        pid = entry.get("pid")
        owner_alive = False
        if isinstance(pid, int) and pid > 0:
            if pid == os.getpid():
                # Health is served by the owner itself. Excluding self made a
                # live slot look dead in every health response (and confused
                # the operator into chasing a phantom stale PID).
                owner_alive = True
            else:
                try:
                    os.kill(pid, 0)
                    owner_alive = True
                except OSError:
                    owner_alive = False
        out[tid] = {
            "port": port,
            "cdp_alive": _cdp_answers(port),
            "owner_session": entry.get("owner_session", ""),
            "owner_pid": pid if isinstance(pid, int) else None,
            "owner_alive": owner_alive,
        }
    return out

def _deep_worker(run_id: str, query: str, categories: Optional[List[str]],
                 max_results: int, budget: float, write_path: Path,
                 slot_note: str, pinned=None, search_proxy=None,
                 tier: str = "", slot: str = "",
                 focus: str = "info", thread_id: str = "") -> None:
    started = time.time()
    _set_run(run_id, search_proxy=str(search_proxy or "off"), slot=slot,
             focus=focus)
    # no-busy-lanes (owner order 2026-12-03): no process-wide lock and no
    # refusal. The run owns its bound lane; the mark only tells the NEXT
    # binder in this process to take another lane.
    _mark = _slot_active_mark(slot) if slot else None
    # in-session progress (owner order 2026-12-12: the bar updates inside
    # the session, no portal/UI/console): the run record mirrors the same
    # _progress_write stage events per run, so greysearch_health's
    # runs[].progress carries the live stage/pct/done/total/url. The conky
    # file stays the single writer; this hook is view-only, never raises.
    # The engine's _emit guards the callback (research_integration
    # _emit: progress_cb only fires when provided, wrapped in try/except);
    # sections workers land later on this same seam.
    _progress_prev: Dict[str, Any] = {}

    def _run_progress(stage: str, data: Optional[dict] = None) -> None:
        try:
            snap = _progress_snapshot(stage, data, _progress_prev)
            _progress_prev.update(snap)
            _set_run(run_id, progress=snap)
        except Exception:
            pass
    try:
        _watch = ThreadPoolExecutor(max_workers=1, thread_name_prefix="deepwatch")
        # the progress callback rides position 7 (review-fix 2026-12-12):
        # the watch submit used to hand tier to progress_cb and slot to
        # tier — the engine swallowed the non-callable callback on every
        # emit and result["tier"] carried the lane string.
        _sub = _watch.submit(_execute_deep, query, categories, max_results,
                             budget, pinned, search_proxy, _run_progress,
                             tier, slot)
        try:
            result = _sub.result(timeout=float(budget) + 240.0)
        except _FutTimeout:
            try:
                _m = _TASK_RE.search(str(slot_note))
                if _m:
                    _rt = f"task-{_m.group(1)}"
                    import browser_ports as _bp
                    _rp = int(_bp.resolve(task=_rt)["port"])
                    _reap_orphan_browser(_rt, _rp)
            except Exception:
                pass
            try:
                _watch.shutdown(wait=False)
            except Exception:
                pass
            _set_run(run_id, status="failed",
                     error="watchdog: deep run over budget +240s (lane wedged); "
                           "slot browser reaped; the leaked worker thread exits "
                           "with the process",
                     elapsed_s=round(time.time() - started, 1))
            return
        finally:
            _watch.shutdown(wait=False)
        result = _post_run_passes(result, query, write_path, tier=tier,
                                  run_id=run_id, focus=focus,
                                  thread_id=thread_id)
        guide = result.get("master_guide") or {}
        fill = result.get("fill_lane") or {}
        rr = result.get("run_report") or {}
        _rag = result.get("rag_ingest") if isinstance(
            result.get("rag_ingest"), dict) else None
        _set_run(run_id, status="done",
                 elapsed_s=round(time.time() - started, 1),
                 pages_ok=len(result.get("pages_fetched", [])),
                 pages_skipped=len(result.get("skipped_pages", [])),
                 findings=len(result.get("findings", [])),
                 sources=len(result.get("sources", [])),
                 fill_lane={"triggered": bool(fill.get("triggered")),
                            "scraped": fill.get("scraped", 0),
                            "accepted": fill.get("accepted", 0),
                            "quarantined": fill.get("quarantined", 0),
                            "rejected": fill.get("rejected", 0)},
                 relevance={"accepted": rr.get("accepted_count", 0),
                            "quarantined": rr.get("quarantined_count", 0),
                            "rejected": rr.get("rejected_count", 0),
                            "candidate_count": rr.get("candidate_count", 0),
                            "judge_ran": result.get("judge_ran", False)},
                 run_report_path=result.get("run_report_path"),
                 guide_path=str(guide.get("path")) if guide.get("written")
                            else str(result.get("curation_path") or ""),
                 master_guide={"path": str(guide.get("path"))
                                        if guide.get("written")
                                        else str(result.get("curation_path")
                                                or ""),
                               "chars": guide.get("chars"),
                               "written": guide.get("written")},
                 preview=(guide.get("preview") or "")[:_GUIDE_PREVIEW],
                 site=result.get("site", {}),
                 # the once-per-run fetch-proxy honesty line reaches the
                 # run record at last (review Important (a),
                 # 2026-12-13): the deep run computed it on the result and
                 # the completion field list used to drop it, so health
                 # never showed which arm saved (or failed) the fetches
                 **({"fetch_proxy_note": str(result.get("fetch_proxy_note"))}
                    if result.get("fetch_proxy_note") else {}),
                 # the thread fields reach the run record once the append
                 # is back (spec §4 2026-12-13): health shows which thread
                 # the run fed, where its guide lives AND the append
                 # counts (review IMPORTANT, 2026-12-13: a health-polling
                 # caller reads appended/deduped/rotated off the record
                 # instead of opening files); an append that failed still
                 # names the thread, warning on the record
                 **({"thread": thread_id,
                     "thread_guide_path": str(result.get("thread_guide_path")
                                              or "")}
                    if thread_id else {}),
                 **({"thread_result": _thread_result_compact(
                        result.get("thread_result"))}
                    if result.get("thread_result") else {}),
                 rag=(_rag if focus in ("rag", "all") else None),
                 skip_sample=[str((s.get("reason") if isinstance(s, dict) else s) or "")[:120]
                              for s in (rr.get("skipped_pages")
                                        or result.get("skipped_pages") or [])[:5]],
                 warnings_tail=[str(w)[:160] for w in (result.get("warnings") or [])[-6:]],
                 search_ladder=list(result.get("search_ladder") or [])
                 [-research_bridge.SEARCH_LADDER_MAX:],
                 slot=slot_note)
    except Exception as e:
        _set_run(run_id, status="failed",
                 error=f"{type(e).__name__}: {str(e)[:300]}",
                 elapsed_s=round(time.time() - started, 1))
    finally:
        if _mark:
            _mark()

def _sections_worker(run_id: str, secs: list, note: str, categories,
                     max_results: int, budget: float, write_path: Path,
                     slot_note: str, pinned=None, search_proxy=None,
                     tier: str = "", focus: str = "info",
                     progress_cb=None, thread_id: str = "") -> None:
    """Run each caller-supplied section through the existing deep engine,
    then merge once (spec 2026-12-12; owner rev 3: no model calls here
    anywhere in the sections path). Mirrors _deep_worker's arg shape with
    the section list + splitter note in place of the single query.

    Sequential: GREYSEARCH_SECTION_CONCURRENCY default 1 (documented range
    1-3). The slot system binds ONE process-wide lane per run (owner order
    2026-12-03): _bind_slot writes the RESEARCH_TASK env and the browser
    rung resolves its slot from that env on fresh threads, so sections
    running concurrently (extra _bind_slot calls mid-run) would stack
    browsers on one lane and race the env write. k>1 is therefore clamped
    to 1 and recorded honestly on the run record until lanes are
    per-thread; the env knob stays parseable so the documented range
    survives. The lane mark the round does take is described below.

    Watchdog (spec §Orchestrator 2026-12-12, same posture as
    _deep_worker's executor watchdog): each section's _execute_deep runs
    in a one-shot executor with future.result(timeout=budget +
    _SECTION_WATCHDOG_GRACE_S, default 240). The engine's internal
    deadlines cannot stop a wedged CDP thread, so on timeout the orphan
    slot browser is reaped using the bound tid, the section is recorded
    "failed" verbatim, and the loop CONTINUES with the remaining sections
    — one wedge never freezes the run (no section left unrecorded). The
    leaked worker thread outlives the run and is not joined, exactly like
    _deep_worker's watch thread. A section that
    raises is recorded "failed" with its verbatim error, one that returns
    zero accepted pages "no_pages", and sections past the total-wall cap
    (GREYSEARCH_SECTION_TOTAL_SECONDS) "not_reached" — nothing silently
    dropped. The not_reached gate itself never moves (wall-aware budget,
    owner order 2026-12-13, live verification run-20261213-024416):
    before each section the remaining wall time is compared against every
    pending section at the full caller budget, and when they cannot both
    fit the cap the per-section budget becomes (remaining - 30s grace) /
    pending, clamped to [GREYSEARCH_WALL_MIN_SECTION_BUDGET_S (60s), the
    caller's budget]; the shrink is recorded once on the run record
    (knobs_note + ladder line) and the section's watchdog window follows
    the effective budget. Run status is "done" when any section accepted
    a page (or the
    misses are honest no_pages/not_reached only), and "failed" when ZERO
    sections accepted a page and at least one actually failed, so a health
    poller can tell total failure from completion. Returns the merged
    post-pass result for the background=false lane to shape; None when the
    merge/pipeline itself failed, with the run record carrying the honest
    error.

    Lane mark (review round 1, 2026-12-12 — parity with _inline_deep, the
    background=false deep worker): dispatch's single _bind_slot leaves a
    pid-owned claim that the next binder treats as free, so the worker
    itself takes _slot_active_mark around the whole loop, releasing in
    finally. The tid is parsed from the registry note (the bound lane is
    named mid-note, so the anchored _TASK_RE never matches; _inline_deep's
    task-(\\d+) search does) and is what _execute_deep's slot param
    receives — wedge/thread state keys on the tid, never on a note string.

    Per-run progress seam (owner order 2026-12-12, the same hook
    _deep_worker builds): each section's engine stage events write the run
    record's progress field with the section tagged into the stage line,
    sections_done/sections_total count finished sections, and
    current_section names the section in flight."""
    import sections as _sects
    started = time.time()
    _section_tag = {"i": 0, "n": len(secs)}
    _slot = ""
    if slot_note:
        # same parse as _inline_deep: the registry note names the bound
        # tid mid-note, so the anchored _TASK_RE never matches
        _m = re.search(r"task-(\d+)", str(slot_note))
        if _m:
            _slot = f"task-{_m.group(1)}"
    # keep the mark shape identical to _deep_worker's (review round 1
    # 2026-12-12): a live sections run holding a lane unmarked for the
    # whole wall cap would let the next binder stack onto that browser
    _mark = _slot_active_mark(_slot) if _slot else None

    # same view-only pattern as _deep_worker's hook (never raises, writes
    # only the run record). prev restarts per section so a section's
    # done/total numbers stay its own; the stage prefix names the section
    # so the bar shows which question is in flight.
    def _run_progress(stage: str, data: Optional[dict] = None) -> None:
        try:
            snap = _progress_snapshot(stage, data, {})
            i, n = _section_tag["i"], _section_tag["n"]
            snap["stage"] = (f"s{i}/{n} " if n else "") + str(snap["stage"])
            _set_run(run_id, progress=snap)
            if callable(progress_cb):
                progress_cb(stage, data)
        except Exception:
            pass

    _set_run(run_id, mode="sections", splitter=note)
    try:
        _knob_notes = []
        try:
            k = max(1, min(3, int(os.environ.get(
                "GREYSEARCH_SECTION_CONCURRENCY", "") or 1)))
        except (TypeError, ValueError):
            k = 1
            _knob_notes.append("bad GREYSEARCH_SECTION_CONCURRENCY value; "
                               "using the sequential default")
        # SEE DOCSTRING: concurrency beyond 1 is unsound on today's slot
        # system — clamped, never half-raced (review 2026-12-12).
        if k > 1:
            _knob_notes.append(
                f"requested GREYSEARCH_SECTION_CONCURRENCY={k} clamped to "
                "1: the slot system binds one process-wide lane per run "
                "(RESEARCH_TASK env); concurrent sections would stack "
                "browsers on it until lanes are per-thread")
        try:
            total_cap = max(60.0, float(os.environ.get(
                "GREYSEARCH_SECTION_TOTAL_SECONDS", "") or 3600.0))
        except (TypeError, ValueError):
            total_cap = 3600.0
            _knob_notes.append("bad GREYSEARCH_SECTION_TOTAL_SECONDS "
                               "value; using the 3600s default")
        if _knob_notes:
            _set_run(run_id, knobs_note="; ".join(_knob_notes))
        records = []
        n = len(secs)
        done = 0
        # wall-aware shrink bookkeeping: the knobs_note/ladder line is
        # written once, on the first section that actually had to shrink
        _wall_note_recorded = False
        _wall_note = ""
        for idx, q in secs:
            _section_tag["i"] = int(idx)
            _remaining_wall = total_cap - (time.time() - started)
            _pending = n - done
            if (time.time() - started) >= total_cap:
                records.append({"idx": idx, "q": q, "status": "not_reached",
                                "elapsed_s": 0.0,
                                "error": f"total wall cap "
                                         f"{total_cap:.0f}s reached",
                                "result": None})
                done += 1
                _set_run(run_id, sections_done=done, sections_total=n,
                         progress={"stage": f"s{idx}/{n} not_reached",
                                   "pct": int(100 * done / n), "done": done,
                                   "total": n, "url": ""})
                continue
            # spent-wall guard (review round 2, 2026-12-13): below pending
            # x floor the floor-clamped shrink would still spend floor
            # budget for every pending section past the wall cap, so the
            # wall is treated as spent — every unstartable section (the
            # loop's tail; done always equals the iterations finished) is
            # recorded not_reached here, before any shrink, and the loop
            # stops honest instead of overrunning the cap.
            if _remaining_wall < _pending * _SECTION_WALL_FLOOR_BUDGET_S:
                _spent_err = (f"wall spent: remaining wall below floor "
                              f"budget for {_pending} section(s)")
                for _sp_idx, _sp_q in secs[done:]:
                    records.append({"idx": _sp_idx, "q": _sp_q,
                                    "status": "not_reached",
                                    "elapsed_s": 0.0,
                                    "error": _spent_err, "result": None})
                done = n
                _set_run(run_id, sections_done=done, sections_total=n,
                         progress={"stage": f"s{idx}/{n} not_reached",
                                   "pct": 100, "done": done, "total": n,
                                   "url": ""})
                break
            # wall-aware per-section budget (owner order 2026-12-13, live
            # verification run-20261213-024416): a run that knows its
            # remaining wall time and pending section count never spends
            # the full caller budget on the early sections only to record
            # the rest not_reached. The not_reached gate above itself is
            # untouched — this only re-spends wall the run clearly has:
            # (remaining - 30s grace, so the last section keeps slack)
            # split across the pending sections, clamped to the floor
            # never above the caller's budget. The spent-wall guard means
            # this only runs while remaining >= pending x floor, so the
            # floor clamp can no longer overrun the cap. One honest
            # knobs_note + ladder line on first actual shrink.
            _eff_budget = float(budget)
            if _remaining_wall < _pending * _eff_budget:
                _eff_budget = max(_SECTION_WALL_FLOOR_BUDGET_S,
                                  min(float(budget),
                                      (_remaining_wall - 30.0) / _pending))
                if not _wall_note_recorded:
                    _wall_note_recorded = True
                    _wall_note = (f"sections budget auto-shrunk to "
                                  f"{_eff_budget:.0f}s/section to fit the "
                                  f"{total_cap:.0f}s wall cap")
                    _knob_notes.append(_wall_note)
                    _set_run(run_id, knobs_note="; ".join(_knob_notes))
            _set_run(run_id, current_section={"idx": int(idx),
                                              "q": str(q)[:200]},
                     progress={"stage": f"s{idx}/{n} starting",
                               "pct": int(100 * done / n), "done": done,
                               "total": n, "url": ""})
            t0 = time.time()
            try:
                # per-section watchdog (spec §Orchestrator, review fix wave
                # 2026-12-12): the engine's internal deadlines cannot stop
                # a wedged CDP thread, so each section runs in a one-shot
                # executor with _deep_worker's posture — over budget +
                # grace the section is reaped, recorded failed, and the
                # remaining sections keep going.
                _watch = ThreadPoolExecutor(max_workers=1,
                                            thread_name_prefix="sections-watch")
                _sub = _watch.submit(_execute_deep, str(q), categories,
                                     max_results, _eff_budget, pinned,
                                     search_proxy, _run_progress, tier, _slot)
                try:
                    res = _sub.result(timeout=_eff_budget
                                      + _SECTION_WATCHDOG_GRACE_S)
                except _FutTimeout:
                    try:
                        if _slot:
                            import browser_ports as _bp
                            _rp = int(_bp.resolve(task=_slot)["port"])
                            _reap_orphan_browser(_slot, _rp)
                    except Exception:
                        pass
                    try:
                        _watch.shutdown(wait=False)
                    except Exception:
                        pass
                    records.append(
                        {"idx": idx, "q": q, "status": "failed",
                         "elapsed_s": time.time() - t0,
                         "error": f"watchdog: section over "
                                  f"budget+{int(_SECTION_WATCHDOG_GRACE_S)}s "
                                  "(lane wedged); orphan browser reaped",
                         "result": None})
                    done += 1
                    _set_run(run_id, sections_done=done, sections_total=n,
                             progress={"stage": f"s{idx}/{n} failed",
                                       "pct": int(100 * done / n),
                                       "done": done, "total": n, "url": ""})
                    continue
                finally:
                    _watch.shutdown(wait=False)
                ok = len(res.get("pages_fetched", []) or []) > 0
                records.append({"idx": idx, "q": q,
                                "status": "ok" if ok else "no_pages",
                                "elapsed_s": time.time() - t0,
                                "error": "" if ok else
                                "deep engine returned zero accepted pages",
                                "result": res if ok else None})
            except Exception as se:
                records.append({"idx": idx, "q": q, "status": "failed",
                                "elapsed_s": time.time() - t0,
                                "error": f"{type(se).__name__}: "
                                         f"{str(se)[:300]}",
                                "result": None})
            done += 1
            _set_run(run_id, sections_done=done, sections_total=n,
                     progress={"stage": f"s{idx}/{n} "
                                         f"{records[-1]['status']}",
                               "pct": int(100 * done / n), "done": done,
                               "total": n, "url": ""})
        merged = _sects.merge_results(records, tier=tier)
        merged["splitter"] = note
        merged["query"] = "; ".join(q for _i, q in secs)
        # curation handoff (task-4 review 2026-12-12): _write_curation
        # builds its records from all_scraped_pages + fill_curation_surplus
        # and the merge produces only the accepted pages_fetched — so the
        # per-section read set is plumbed here (richer than the accepted
        # corpus, every page tagged) and falls back to the tagged accepted
        # pages when an engine returned no scraped list, so the sections
        # curation record never stays None.
        _alls = []
        for rec in records:
            _res = rec.get("result")
            if not isinstance(_res, dict):
                continue
            for _key in ("all_scraped_pages", "fill_curation_surplus"):
                for _p in (_res.get(_key) or ()):
                    if isinstance(_p, dict):
                        _alls.append(_sects.tag_page(_p, rec["idx"],
                                                     rec["q"]))
        merged["all_scraped_pages"] = _alls or merged["pages_fetched"]
        digest = _sects.digest_path_for(write_path)
        dig_ok = _sects.write_sections_digest(records, note, digest)
        if dig_ok:
            merged["sections_digest_path"] = str(dig_ok)
        result = _post_run_passes(merged, merged.get("query") or "sections",
                                  write_path, tier=tier, run_id=run_id,
                                  focus=focus, thread_id=thread_id)
        rr = result.get("run_report") or {}
        # run status (review round 1, 2026-12-12): completion stays "done"
        # (honest zeros for all-no_pages/not_reached runs, single-topic
        # parity), but zero accepted sections with at least one real
        # failure is a FAILED run — health pollers must not have to infer
        # total failure from per-section rows.
        _ok_n = sum(1 for _rc in records if _rc["status"] == "ok")
        _fail_n = sum(1 for _rc in records if _rc["status"] == "failed")
        # the wall shrink rides the run's ladder as its own line (owner
        # order 2026-12-13) so the run report says why the per-section
        # budgets differed from the caller's tier caps
        _ladder = list(result.get("search_ladder") or [])
        if _wall_note_recorded:
            _ladder.append(_wall_note)
        _total_fail = _ok_n == 0 and _fail_n > 0
        _run_status = "failed" if _total_fail else "done"
        merged["status"] = _run_status
        if _total_fail:
            merged["error"] = (f"sections run: 0 of {n} section(s) "
                               f"accepted a page ({_fail_n} failed)")
        _set_run(run_id, status=_run_status,
                 **({"error": merged["error"]} if _total_fail else {}),
                 elapsed_s=round(time.time() - started, 1),
                 pages_ok=len(result.get("pages_fetched", [])),
                 pages_skipped=len(result.get("skipped_pages", [])),
                 findings=len(result.get("findings", [])),
                 sources=len(result.get("sources", [])),
                 relevance={"accepted": rr.get("accepted_count", 0),
                            "quarantined": rr.get("quarantined_count", 0),
                            "rejected": rr.get("rejected_count", 0),
                            "candidate_count": rr.get("candidate_count", 0),
                            "judge_ran": result.get("judge_ran", False)},
                 run_report_path=result.get("run_report_path"),
                 guide_path=str(result.get("curation_path") or ""),
                 master_guide={"path": str(result.get("curation_path") or ""),
                               "chars": None,
                               "written": False},
                 preview="",
                 sections=result.get("sections"),
                 curation_path=result.get("curation_path"),
                 sections_digest_path=result.get("sections_digest_path"),
                 **({"thread": thread_id,
                     "thread_guide_path": str(result.get("thread_guide_path")
                                              or "")}
                    if thread_id else {}),
                 **({"thread_result": _thread_result_compact(
                        result.get("thread_result"))}
                    if result.get("thread_result") else {}),
                 search_ladder=_ladder[-research_bridge.SEARCH_LADDER_MAX:],
                 slot=slot_note)
        return result
    except Exception as e:
        _set_run(run_id, status="failed",
                 error=f"{type(e).__name__}: {str(e)[:300]}",
                 elapsed_s=round(time.time() - started, 1))
        return None
    finally:
        if _mark:
            _mark()

def _one_url_reply_s() -> float:
    """Reply window for one-URL scrapes. Must cover the worst-case bounded
    scrape path, not the median: hostile pages (Medium family behind a
    turnstile) legitimately spend navigate 60 s + two-phase captcha wait
    (30 + 60 s wait phases) + extraction timeouts before they answer.
    Hostile pages have run past the older 180 s window repeatedly
    (ai.plainenglish.io did it three runs in a row): the driver saw busy
    while the job stayed queued behind the still-running scrape and later
    rows cascaded ("one-URL scrape waited >180s behind an active run").
    The job DID finish every time; the window was simply narrower than the
    page."""
    env = (os.environ.get("GREYSEARCH_ONE_URL_REPLY_S") or "").strip()
    try:
        val = float(env) if env else 300.0
    except ValueError:
        val = 300.0
    return max(30.0, val)

def dispatch(name: str, args: dict) -> dict:
    if name in _REMOVED:
        return {"ok": False, "removed": True, "tool": name,
                "use_instead": _REMOVED[name],
                "note": "Renamed tools: greysearch + greysearch_health are the "
                        "only surfaces. This is a rename hint, not something "
                        "to retry."}

    if name in ("greysearch",):
        url = str(args.get("url") or "").strip()
        query = str(args.get("query") or "").strip()
        _secs_raw = args.get("sections")
        if _secs_raw is not None and not isinstance(_secs_raw, list):
            return {"ok": False,
                    "error": "sections must be a list of short questions "
                             "(strings); the caller does the semantic split"}
        # THREAD (owner deep-researcher integration order 2026-12-13): the
        # type is honest and PRE-BINDING, the same posture as the sections
        # check — a wrong-typed call never binds a lane. A call sharing a
        # thread id with earlier calls appends to that one evolving guide.
        _thread_raw = args.get("thread")
        if _thread_raw is not None and not isinstance(_thread_raw, str):
            return {"ok": False,
                    "error": "thread must be a string id (any short "
                             "label); calls sharing an id append to one "
                             "evolving guide"}
        thread_id = str(_thread_raw or "").strip()
        keep_raw = bool(args.get("keep_raw_html", False))
        focus = str(args.get("focus") or "info").strip().lower()
        if focus not in _FOCUSES:
            return {"ok": False, "error": f"bad focus {focus!r}: "
                                          "use info|rag|guide|all"}

        if url:
            # NO BUSY REFUSAL (owner order 2026-12-03 "there's no lane to be
            # busy"): a one-URL scrape binds its own lane — the pool's next
            # free lane, or a brand-new spawned lane — and runs in parallel
            # with any active run on its own browser.
            try:
                _tid, _note = _bind_slot(str(args.get("task_id") or ""))
            except ValueError as be:
                return {"ok": False, "busy": True, "error": str(be),
                        "browser_slots": _slot_map()}
            fut = _BROWSER_EXEC.submit(_guarded_url_scrape, url, _tid)
            try:
                r = fut.result(timeout=_one_url_reply_s())
            except _FutTimeout:
                return _busy_response(
                    f"one-URL scrape waited >{_one_url_reply_s():.0f}s "
                    "behind an active run")
            if isinstance(r, dict) and not keep_raw:
                r.pop("html", None)
            # SHAPE-TOLERANT GUIDES (owner deep-researcher integration
            # order 2026-12-13): focus=guide on the one-URL lane leaves the
            # single-source Master Guide (the same write_guide_to resolver
            # the deep run uses; the slug names the page, not the whole
            # URL) and every one-URL run leaves its digest beside whatever
            # evidence the record holds. A failed write never fails the
            # reply: the record stays exactly what the scrape returned.
            if isinstance(r, dict):
                if focus in ("guide", "all"):
                    try:
                        gpath = write_single_source_guide(
                            r, query,
                            _resolve_guide_path(args.get("write_guide_to"),
                                                query or _page_slug(url)))
                        r["single_source_guide_path"] = str(gpath)
                    except Exception as ge:
                        r.setdefault("warnings", []).append(
                            f"single-source guide failed: {str(ge)[:160]}")
                try:
                    write_run_digest(r)
                except Exception as de:
                    r.setdefault("warnings", []).append(
                        f"run digest failed: {str(de)[:140]}")
                # the one-URL lane joins a thread the same way the deep
                # lane does (owner deep-researcher integration order
                # 2026-12-13): the scraped page IS the call's evidence
                if thread_id:
                    _apply_thread_append(r, thread_id)
            return _redacted(r)

        if not query:
            return {"ok": False,
                    "error": "provide query (research question) or url (single-page scrape)"}

        try:
            proxy_name = _proxy_mode.normalized_mode(args.get("search_proxy"))
        except ValueError as ve:
            return {"ok": False, "code": _proxy_mode.BAD_MODE,
                    "error": str(ve),
                    "accepted": list(_proxy_mode.VALID_MODES)}

        max_results = max(1, min(int(args.get("max_results", DEFAULT_MAX_RESULTS)),
                                 MAX_RESULTS_HARD_CAP))
        categories = args.get("categories")
        pinned = args.get("pinned_sources") or []
        if pinned and not isinstance(pinned, list):
            pinned = [pinned]

        # AUTO MODE (owner 2026-12-03: the tool should KNOW whether to fetch
        # one site, run a quick search, or do a full deep scrape): explicit
        # arguments always win — the heuristic only routes a call that gave
        # no shape at all. A lookup-shaped question (about 7 content tokens
        # or fewer) rides the search-only lane and answers in seconds; a
        # research-shaped question takes the deep lane. A url= argument is
        # always the single-site fetch.
        _mode_note = ""
        # an explicit sections list IS a shape (plan task 5 2026-12-12):
        # a caller that hands over its own split asked for the deep
        # sections run, so a lookup-shaped question carrying sections must
        # not fall through to the search-only lane and drop the split
        # silently.
        _shapeless = not any(k in args for k in
                             ("scrape_all", "tier", "max_results",
                              "max_seconds", "sections"))
        if _shapeless:
            _qtok = [t for t in re.split(r"[^a-z0-9]+", query.lower())
                     if len(t) > 2]
            if len(_qtok) <= 7:
                scrape_all = False
                _mode_note = ("auto mode: lookup-shaped question routed to "
                              "a quick search (no scrape); pass tier= or "
                              "scrape_all=true for the deep lane")
            else:
                scrape_all = True
                _mode_note = ("auto mode: research-shaped question routed "
                              "to the deep lane")
        else:
            scrape_all = bool(args.get("scrape_all", True))

        if _mode_note:
            _mode_note += (" | lanes: local searxng -> rotating public "
                           "instances -> plain search engines (serial, "
                           "human-paced); the paid-proxy rung is "
                           "MANUAL-ONLY")

        if not scrape_all:
            _engines_raw = args.get("engines")
            if _engines_raw and not isinstance(_engines_raw, list):
                _engines_raw = [_engines_raw]
            _engines_clean = [str(x).strip() for x in (_engines_raw or [])
                              if str(x).strip()] or None
            r = research_search(query, category=categories[0] if categories else "general",
                                max_results=max_results, engines=_engines_clean,
                                search_proxy=proxy_name)
            # SHAPE-TOLERANT GUIDES (owner deep-researcher integration
            # order 2026-12-13): focus=guide on the search-only lane is the
            # sources guide — the ranked rows exactly as the search lane
            # returned them under the banner that says no page was fetched
            # for them. The same write_guide_to resolver the deep run uses
            # decides where it lands.
            if focus in ("guide", "all"):
                try:
                    _sgp = write_sources_guide(
                        r.get("results") or [], query,
                        _resolve_guide_path(args.get("write_guide_to"),
                                            query))
                    r["sources_guide_path"] = str(_sgp)
                except Exception as ge:
                    r.setdefault("warnings", []).append(
                        f"sources guide failed: {str(ge)[:160]}")
            # explicit scrape_all=false wins over a supplied split (review
            # round 1, 2026-12-12): the return says so, it never pretends
            # the sections ran.
            reply = {"mode": "search-only (scrape_all=false)",
                     "search_proxy": proxy_name or "off",
                     "focus": focus,
                     # the caller's query rides the reply even when the
                     # search lane's result dict omits one (the digest
                     # seed reads the reply, and an engine-shaped result
                     # never carries it)
                     "query": query,
                     **({"auto_mode": _mode_note} if _mode_note
                        else {}),
                     **({"sections_note":
                         "sections: present but scrape_all=false "
                         "runs search-only; the split was not "
                         "executed as sections"}
                        if _secs_raw is not None else {}),
                     **r}
            # ALWAYS-DIGEST (owner deep-researcher integration order
            # 2026-12-13): the search-only lane also leaves its digest on
            # disk, every focus.
            try:
                write_run_digest(reply)
            except Exception as de:
                reply.setdefault("warnings", []).append(
                    f"run digest failed: {str(de)[:140]}")
            # the search-only lane's ranked rows join the thread marked
            # [snippet] (owner deep-researcher integration order
            # 2026-12-13): they are search evidence, never pages
            if thread_id:
                _apply_thread_append(reply, thread_id)
            return _redacted(reply)

        write_path = _resolve_guide_path(args.get("write_guide_to"), query)
        # SECTION DECOMPOSITION (plan 2026-12-12, task 5): the split is
        # decided BEFORE any lane is bound — a caller-supplied list wins
        # (spec rev 2: the caller does the semantic split at its layer, the
        # tool never calls a model), marker-formatted prompts fall back to
        # the rule-only splitter, and plain prose keeps today's exact
        # single-topic paths below. Elements are typed here, not coerced
        # (task-4 review minor 1): an int entry is an honest error, never a
        # silently stringified question.
        import sections as _sects
        _secs = _secs_raw if isinstance(_secs_raw, list) else None
        secs, _split_note = [], ""
        if _secs is not None:
            if any(not isinstance(_x, str) for _x in _secs):
                return {"ok": False,
                        "error": "sections entries must be strings"}
            secs, _split_note = _sects.split_sections(query, _secs)
            if not secs:
                return {"ok": False,
                        "error": "sections must contain at least one "
                                 "non-empty question"}
        else:
            _auto_secs, _auto_note = _sects.split_sections(query, None)
            if _auto_secs:
                secs, _split_note = _auto_secs, _auto_note

        if secs:
            # SECTION RUN (plan task 5 2026-12-12): even a single-element
            # list rides this path — per-section budget/watchdog semantics
            # are the point. The lane bind, tier caps, submit and register
            # lines mirror the single-topic block below byte-for-byte so
            # the two paths stay comparable; nothing there is edited.
            try:
                tid, slot_note = _bind_slot(str(args.get("task_id") or ""))
            except ValueError as be:
                return {"ok": False, "busy": True, "error": str(be),
                        "browser_slots": _slot_map()}
            budget = float(args.get("max_seconds", 300.0))
            _TIER = str(args.get("tier") or "").strip().lower()
            if _TIER in _TIER_CAPS:
                _tp, _tb = _TIER_CAPS[_TIER]
                if "max_results" not in args:
                    max_results = _tp
                if "max_seconds" not in args:
                    budget = _tb
            background = bool(args.get("background", True))
            _sections_submit = (
                lambda rid: _BROWSER_EXEC.submit(
                    _sections_worker, rid, secs, _split_note, categories,
                    max_results, budget, write_path, slot_note, pinned,
                    proxy_name, _TIER, focus=focus, thread_id=thread_id))
            _secs_run_id = f"run-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
            _set_run(_secs_run_id, query=query, status="running",
                     started_ts=time.time(),
                     started_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                     guide_path=str(write_path), slot=slot_note,
                     search_proxy=proxy_name or "", focus=focus)
            if not background:
                # plan correction (2026-12-12): blocking sections calls
                # submit the same worker and wait; there is NO _inline_deep
                # fallback for multi-section calls (per-section budgets are
                # the point) and the window must cover every section's
                # budget, not one budget total.
                _fut = _sections_submit(_secs_run_id)
                try:
                    _res = _fut.result(timeout=budget * len(secs) + 300.0)
                except _FutTimeout:
                    return _busy_response(
                        "sections run keeps going on its lane")
                if _res is None:
                    # merge/pipeline failed: the run record holds the
                    # verbatim error; shape an honest reply from it instead
                    # of pretending a payload exists.
                    _rec = dict(_RUNS.get(_secs_run_id) or {})
                    return _redacted({"ok": False, "mode": "sections",
                                      "run_id": _secs_run_id,
                                      "status": _rec.get("status"),
                                      "error": _rec.get("error")
                                                or "sections run failed; "
                                                   "see greysearch_health"})
                if slot_note:
                    _res.setdefault("warnings", []).append(slot_note)
                _shaped = _shape_response(_res, keep_raw)
                # the run record exists in _RUNS; the reply names it so a
                # non-background caller can still find the digest in health
                _shaped["run_id"] = _secs_run_id
                return _redacted(_shaped)
            # focus rides as a KEYWORD (review-fix 2026-12-12, same as the
            # deep submit below): a positional focus would fall into the
            # worker's trailing args.
            _sections_submit(_secs_run_id)
            resp = {"ok": True, "run_id": _secs_run_id, "status": "running",
                    "mode": "sections", "splitter": _split_note,
                    "focus": focus,
                    "started_at": _RUNS[_secs_run_id]["started_at"],
                    "guide_path": str(write_path),
                    "search_proxy": proxy_name or "off",
                    **({"auto_mode": _mode_note} if _mode_note else {}),
                    **({"thread": thread_id} if thread_id else {}),
                    "how_to_check": (
                        "call greysearch_health: sections[] "
                        "carries per-section coverage; read "
                        "SECTIONS-DIGEST-*.md beside the guide "
                        "path when done.")}
            if slot_note:
                resp["slot"] = slot_note
            return _redacted(resp)

        # NO BUSY REFUSAL (owner order 2026-12-03): a deep run binds a lane
        # the way every other caller does — the pool's free lane, or a
        # brand-new spawned lane when the pool is taken. Two runs never
        # share a browser; they parallelize on separate ports.
        try:
            tid, slot_note = _bind_slot(str(args.get("task_id") or ""))
        except ValueError as be:
            return {"ok": False, "busy": True, "error": str(be),
                    "browser_slots": _slot_map()}

        budget = float(args.get("max_seconds", 300.0))
        _TIER = str(args.get("tier") or "").strip().lower()
        if _TIER in _TIER_CAPS:
            _tp, _tb = _TIER_CAPS[_TIER]
            if "max_results" not in args:
                max_results = _tp
            if "max_seconds" not in args:
                budget = _tb
        background = bool(args.get("background", True))

        if not background:
            fut = _BROWSER_EXEC.submit(_inline_deep, query, categories,
                                       max_results, budget, write_path,
                                       slot_note, pinned, proxy_name, _TIER,
                                       tid, focus, thread_id=thread_id)
            try:
                result = fut.result(timeout=float(budget) + 90)
            except _FutTimeout:
                return _busy_response("deep run queued longer than its "
                                      "budget; it keeps running on its "
                                      "lane")
            if slot_note:
                result.setdefault("warnings", []).append(slot_note)
            return _redacted(_shape_response(result, keep_raw))

        run_id = f"run-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
        _set_run(run_id, query=query, status="running",
                 started_ts=time.time(),
                 started_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                 guide_path=str(write_path), slot=slot_note,
                 search_proxy=proxy_name or "", focus=focus)
        # focus rides as a KEYWORD (review-fix 2026-12-12): since the
        # focus commit it landed one positional early on `slot`, so
        # mid-run records showed slot="info"/"all" and the lane mark fired
        # on a phantom name; pre-focus the call ended at `tier` with
        # slot left to its default.
        _BROWSER_EXEC.submit(_deep_worker, run_id, query, categories,
                             max_results, budget, write_path, slot_note,
                             pinned, proxy_name, _TIER, focus=focus,
                             thread_id=thread_id)
        resp = {"ok": True, "run_id": run_id, "status": "running",
                "focus": focus,
                "started_at": _RUNS[run_id]["started_at"],
                "guide_path": str(write_path),
                "search_proxy": proxy_name or "off",
                **({"auto_mode": _mode_note} if _mode_note else {}),
                **({"thread": thread_id} if thread_id else {}),
                "how_to_check": (
                    "call greysearch_health: runs[] carries the digest; when "
                    "status=done, read guide_path. Parallel calls are fine — "
                    "each binds its own browser lane; do not re-call with "
                    "tweaked args for THE SAME task while its run is active.")}
        if slot_note:
            resp["slot"] = slot_note
        return _redacted(resp)

    if name in ("greysearch_health",):
        bridge = get_bridge()
        base = bridge.health_check()
        try:
            base["browser_slots"] = _slot_map()
        except Exception:
            pass
        try:
            _probe = _health_instance_probe(max_instances=3)
            base["searx_space_instances"] = _probe["instances"]
            base["instance_probe_cache"] = {
                "age_s": _probe["age_s"], "replayed": _probe["replayed"],
                "window_s": _probe["window_s"]}
            mgr = SearXNGEngineManager()
            base["search_proxy"] = (mgr._proxy_res or {}).get("mode") or "off"
            base["search_proxy_note"] = _proxy_mode.ladder_note(mgr._proxy_res)
        except Exception as e:
            base["searx_space_instances"] = f"error: {e}"
            base["instance_probe_cache"] = {"age_s": None, "replayed": False,
                                            "window_s": _probe_cache_seconds()}
        base["greysearch_runs"] = {
            "note": "background greysearch digests; when status=done, read the "
                    "master_guide/preview or open guide_path directly",
            "runs": _trim_runs_for_digest(),
        }
        return _redacted(base)

    if name in ("greysearch_program",):
        query = str(args.get("query") or "").strip()
        if not query:
            return {"ok": False,
                    "error": "greysearch_program needs query (the topic)"}
        import threading
        from program_engine import Program, GUIDES, _slug
        import time as _t
        out_dir = (pathlib.Path(str(args.get("out_dir")))
                   if args.get("out_dir") else
                   GUIDES / _t.strftime("%Y-%m-%d")
                   / f"PROGRAM-{_slug(query, 24)}")
        state_path = out_dir / "program-status.json"
        _prog = Program(query, out_dir,
                        humanize=bool(args.get("humanize", True)),
                        rescue_allowed=bool(args.get("rescue_allowed", False)),
                        max_phases=int(args.get("max_phases", 24)))
        def _worker():
            try:
                out_dir.parent.mkdir(parents=True, exist_ok=True)
                _prog.run(max_phases=int(args.get("max_phases", 24)))
                state_path.write_text(json.dumps(
                    {"query": query, "status": "done",
                     "dir": str(out_dir),
                     "claims": _prog.manifest.get("claims"),
                     "finished": _t.strftime("%F %H:%M")}))
            except SystemExit as exc:
                # the capture-floor refusal exits by design (SystemExit(2));
                # without this catch the failure escaped the worker and
                # program-status.json was never written, so a status-polling
                # caller waited forever on a run that had already ended
                state_path.write_text(json.dumps(
                    {"query": query, "status": "failed",
                     "error": f"program refused (capture floor): "
                              f"{exc}"[:300]}))
            except Exception as exc:
                state_path.write_text(json.dumps(
                    {"query": query, "status": "failed",
                     "error": str(exc)[:300]}))
        threading.Thread(target=_worker, daemon=True,
                         name="greysearch-program").start()
        return {"ok": True, "program": True, "dir": str(out_dir),
                "status_path": str(state_path),
                "how_to_check": ("read program-status.json; "
                                 "program-manifest.json holds per-phase state")}

    raise ValueError(f"Unknown tool: {name}  (greysearch exposes exactly: "
                     f"greysearch, greysearch_health)")

def _initialize_result() -> dict:
    """initialize handshake result (shape-tested by tests/test_mcp_api.py)."""
    return {
        "protocolVersion": "2024-11-05",
        "capabilities": {"tools": {}},
        "serverInfo": {"name": "greysearch", "version": "1.0.1"},
    }

def _write_stdout(payload: bytes) -> None:
    """Full write to stdout that survives every fd-1 blocking mode. An
    observed failure mode: something in the first-spawn scrape path flips fd 1 to
    non-blocking, and a large reply then dies with BlockingIOError on flush,
    killing the whole server. Writing the bytes directly and retrying the
    remainder can never lose a frame and never takes the server down."""
    fd = sys.stdout.fileno()
    view = memoryview(payload)
    while view:
        try:
            n = os.write(fd, view)
        except BlockingIOError:
            time.sleep(0.01)
            continue
        except InterruptedError:
            continue
        view = view[n:]

def reply(rid, result=None, error=None):
    resp = {"jsonrpc": "2.0", "id": rid}
    if error is not None:
        resp["error"] = error
    else:
        resp["result"] = result
    _write_stdout((json.dumps(resp) + "\n").encode("utf-8"))

def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        if req.get("method") == "initialize":
            reply(req["id"], _initialize_result())
        elif req.get("method") == "notifications/initialized":
            pass
        elif req.get("method") == "tools/list":
            reply(req["id"], {"tools": TOOLS})
        elif req.get("method") == "tools/call":
            try:
                result = dispatch(req["params"].get("name", ""), req["params"].get("arguments", {}))
                reply(req["id"], {"content": [{"type": "text", "text": json.dumps(result)}]})
            except Exception as e:
                reply(req["id"], error={"code": -32000, "message": f"{type(e).__name__}: {e}"})
                traceback.print_exc(file=sys.stderr)
        elif "id" in req:
            reply(req["id"], error={"code": -32601, "message": "Method not found"})

if __name__ == "__main__":
    main()