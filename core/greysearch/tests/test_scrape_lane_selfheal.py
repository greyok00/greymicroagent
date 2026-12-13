#!/usr/bin/env python3
"""tests/test_scrape_lane_selfheal.py: 2 wedges -> restart -> pool continues.

The lane-resilience self-heal (owner order 2026-12-12): wedge-shaped scrape
failures count per slot; at GREYSEARCH_RESTART_WEDGES the slot browser is
restarted by its own driver (Task 1's restart primitive), the wedged
WORKER's CDP client is dropped by worker ident, the caller's cached
connection and its poisoned shared page go with the killed browser, and
wedge-shaped errors take the fetcher's attempt 2 now that the restart rung
precedes it. All seams are stubbed; nothing real connects."""
import sys
import threading
from pathlib import Path
from typing import List

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import browser_ports as bp
import browser_session as bs
import patchright_scraper as ps
import proxy_mode as pm
import relevance as relevance_mod
import research_integration as ri
import test_anti_flag_trio as af


class _FakePw:
    def __init__(self):
        self.stopped = 0

    def stop(self):
        self.stopped += 1


def test_wedge_counter_resets_on_success():
    """The counter seam itself: a wedge note counts the slot, a health note
    clears it, so a working browser never carries wedge debt into the next
    restart rung."""
    state = ri.new_wedge_state()
    state = ri.note_wedge(state, "task-1", "connect_over_cdp: Timeout")
    assert ri.wedge_count(state, "task-1") == 1
    state = ri.note_health(state, "task-1")
    assert ri.wedge_count(state, "task-1") == 0


def test_two_wedges_restart_the_slot_and_drop_cached_connection(monkeypatch):
    """The wedge rung: the SECOND wedge-shaped failure for a slot restarts
    that slot's browser through browser_ports.restart(slot, resolved port),
    then drops the caller's cached CDP connection and rebuilds the shared
    page, because the cache may still drive the OLD browser object after
    the restart relaunches the same port. The counter resets so the rung can
    fire again; the first wedge restarts nothing."""
    monkeypatch.setattr(ri, "_SLOT_WEDGE_NEEDS", 2)
    restarts, resolve_tasks = [], []

    def fake_resolve(task="", pages_env=""):
        resolve_tasks.append(task)
        return {"port": 9229}

    monkeypatch.setattr(bp, "resolve", fake_resolve)
    monkeypatch.setattr(
        bp, "restart",
        lambda tid, port: restarts.append((tid, port)) or True)
    drops, resets = [], []
    monkeypatch.setattr(bs, "drop_connection", lambda: drops.append("drop"))
    monkeypatch.setattr(bs, "reset_page", lambda: resets.append("reset"))

    state = ri.new_wedge_state()
    state = ri.note_wedge(state, "task-1",
                          "TimeoutError: BrowserType.connect_over_cdp: "
                          "Timeout 30000ms exceeded.")
    assert not restarts
    assert ri.wedge_count(state, "task-1") == 1

    state = ri.note_wedge(state, "task-1",
                          "TimeoutError: BrowserType.connect_over_cdp: "
                          "Timeout 30000ms exceeded.")
    assert restarts == [("task-1", 9229)]
    assert resolve_tasks == ["task-1"]
    assert drops, "the wedged cached connection survived the restart"
    assert resets, "the poisoned shared page survived the restart"
    assert ri.wedge_count(state, "task-1") == 0
    assert state["healthy"]["task-1"] is True


def test_restart_failure_recorded_not_silent(monkeypatch):
    """restart()'s honest False (the wedge still answering) is kept on the
    state for the run report instead of reading as a healthy browser, and
    the connection drops wait for a real relaunch (the wedge is still THE
    browser; only the wedge count resets)."""
    monkeypatch.setattr(ri, "_SLOT_WEDGE_NEEDS", 2)
    monkeypatch.setattr(bp, "resolve",
                        lambda task="", pages_env="": {"port": 9229})
    monkeypatch.setattr(bp, "restart", lambda tid, port: False)
    drops, resets = [], []
    monkeypatch.setattr(bs, "drop_connection", lambda: drops.append("drop"))
    monkeypatch.setattr(bs, "reset_page", lambda: resets.append("reset"))

    state = ri.new_wedge_state()
    state = ri.note_wedge(
        state, "task-1", "connect_over_cdp: Timeout 30000ms exceeded.")
    state = ri.note_wedge(
        state, "task-1", "connect_over_cdp: Timeout 30000ms exceeded.")
    assert state["healthy"]["task-1"] is False
    assert ri.wedge_count(state, "task-1") == 0
    assert not drops and not resets


def test_restart_wedges_defaults_to_two():
    """The owner order names 2 wedges as the restart rung (GREYSEARCH_
    RESTART_WEDGES unset defaults to 2)."""
    assert ri._SLOT_WEDGE_NEEDS == 2


# patchright_scraper.fetch_url attempt-2 skip rules. The wedge text is the
# target-death shape the wedge rung now treats as recoverable — and the
# shape the old "closed" skip-word fired on, so this test is RED today.
_WEDGE_ERR = ("TargetClosedError: Target page, context or browser "
              "has been closed")
_WEDGE_TIME_ERR = ("TimeoutError: BrowserType.connect_over_cdp: "
                   "Timeout 30000ms exceeded.")


def _wedge_fetch_stub(monkeypatch):
    calls = []

    def fake_fetch_text(url, **kwargs):
        calls.append(url)
        return {"ok": False, "url": url, "error": _WEDGE_ERR}

    return calls, fake_fetch_text


@pytest.mark.parametrize("wedge_err", [_WEDGE_ERR, _WEDGE_TIME_ERR])
def test_attempt2_continues_for_wedge_shaped_errors(monkeypatch, wedge_err):
    """The fetcher's attempt-2 skip no longer fires for wedge-shaped errors:
    the restart rung now precedes attempt 2, so a restarted (or still-alive)
    slot browser gets the second CDP client instead of a silent break. The
    target-death text is the shape the old 'closed' skip-word fired on."""
    calls = []

    def fake_fetch_text(url, **kwargs):
        calls.append(url)
        return {"ok": False, "url": url, "error": wedge_err}

    monkeypatch.setattr(bs, "fetch_text", fake_fetch_text)
    monkeypatch.setattr(bs, "drop_connection", lambda: None)
    sc = ps.PatchrightScraper(stealth_level="high")
    out = sc.fetch_url("https://vendor.test/pricing.html")
    assert out.get("ok") is False
    assert len(calls) == 2


@pytest.mark.parametrize("err_text", [
    "connection closed by peer",
    "browser scrape lane abandoned after 2 wedges this run",
    "hit the timeout wall after 30s",
])
def test_every_other_attempt2_skip_rule_stays(monkeypatch, err_text):
    """Non-wedge-shaped members of the old skip vocabulary (closed / wedge
    / timeout wall wording) still break the attempt loop."""
    calls, fake_fetch_text = _wedge_fetch_stub(monkeypatch)

    def fake_fetch_text2(url, **kwargs):
        fake = fake_fetch_text(url, **kwargs)
        return {**fake, "error": err_text}

    monkeypatch.setattr(bs, "fetch_text", fake_fetch_text2)
    monkeypatch.setattr(bs, "drop_connection", lambda: None)
    sc = ps.PatchrightScraper(stealth_level="high")
    out = sc.fetch_url("https://vendor.test/pricing.html")
    assert out.get("ok") is False
    assert len(calls) == 1


def test_drop_by_worker_ident_drops_the_worker_client():
    """The wedged scrape ran on a single-use pool worker whose CDP client
    browser_session cached under the WORKER's ident; the helper pops that
    client (stopping its driver) from any thread, leaves other threads'
    clients alone, and an empty worker list falls back to the caller's own
    connection drop."""
    victim = {"pw": _FakePw()}
    bystander = {"pw": _FakePw()}
    mine = threading.get_ident()
    with bs._CONN_LOCK:
        bs._CONNECTIONS[987654] = victim
        bs._CONNECTIONS[987655] = bystander
        bs._CONNECTIONS[mine] = {"pw": _FakePw()}
    try:
        assert ri.drop_by_worker_ident([987654]) is True
        assert victim["pw"].stopped == 1
        with bs._CONN_LOCK:
            assert bs._CONNECTIONS.get(987655) is bystander
        # empty worker ident: the caller's own connection is the fallback
        assert ri.drop_by_worker_ident([]) is False
        with bs._CONN_LOCK:
            assert mine not in bs._CONNECTIONS
    finally:
        with bs._CONN_LOCK:
            bs._CONNECTIONS.pop(987654, None)
            bs._CONNECTIONS.pop(987655, None)
            bs._CONNECTIONS.pop(mine, None)
        bystander["pw"].stop()


def _fill_page(url):
    body = "Fill lane body text. " * 120
    return {"ok": True, "url": url, "final_url": url,
            "title": "Fill page", "text": body, "raw_text": body, "html": "",
            "html_capped": False, "links": [], "images": [], "videos": [],
            "audios": [], "pdfs": [], "canvases": [], "iframes": [],
            "meta": {}, "status_code": 200, "tables": [], "headings": [],
            "code_blocks": [], "injection_flags": [],
            "injection_scanned": True, "elapsed_s": 0.1,
            "scrape_transport": "scrape direct (no proxy)"}


def test_fill_scrapes_recover_after_the_wedge_restart(monkeypatch):
    """greysearch_mcp._thin_fill self-heal: fill scrapes wedging at their
    wall drop the wedged WORKER's CDP client by worker ident (the caller's
    drop popped nothing), count through note_wedge so the wedge rung
    restarts the slot browser at 2 wedges, and the next fill scrape joins
    the fresh browser's lane and lands in pages_fetched."""
    import searx_fallback as _sf
    import greysearch_mcp as gm
    bridge = ri.get_bridge()
    monkeypatch.setattr(_sf, "search",
                        lambda *a, **k: {"ok": True, "source": "local:8888",
                                         "results": [
        {"url": f"https://fill.example/lead-{i}",
         "title": f"Fill lead {i}", "content": "fill lane snippet text",
         "engine": "local-fill"} for i in range(3)],
        "search_proxy": "off", "last_error": None})
    calls = []

    def fake_scrape(url, *a, **kwargs):
        calls.append(url)
        if "lead-2" in url:
            return _fill_page(url)
        raise TimeoutError("fill scrape wall timed out (testsuite)")

    monkeypatch.setattr(bridge, "research_scrape", fake_scrape)
    monkeypatch.setattr(relevance_mod, "judge_available", lambda: True)

    def fake_judge(question, pages):
        return [{"decision": "accept", "relevance_score": 90,
                 "reason": "testsuite judge stub", "allowed_content": [],
                 "risk_flags": []} for _ in pages]

    monkeypatch.setattr(relevance_mod, "judge_pages", fake_judge)
    monkeypatch.setenv("GREYSEARCH_FILL_SCRAPE_WALL_S", "3")
    monkeypatch.setattr(ri, "_SLOT_WEDGE_NEEDS", 2)
    worker_drops, restarts = [], []

    def fake_worker_drop(ident):
        worker_drops.append(ident)
        return True

    monkeypatch.setattr(bp, "resolve",
                        lambda task="", pages_env="": {"port": 9229})
    monkeypatch.setattr(
        bp, "restart", lambda tid, port: restarts.append((tid, port)) or True)
    monkeypatch.setattr(bs, "drop_connection_ident", fake_worker_drop)
    monkeypatch.setattr(bs, "drop_connection", lambda: worker_drops.append(
        ("caller", None)))
    monkeypatch.setattr(bs, "reset_page", lambda: None)

    res = {"pages_fetched": [], "fill_lane_budget_left_s": 90.0}
    gm._thin_fill("lane resilience fill", res, search_proxy=None, slot="task-1")
    # two wedges hit the rung: the fill worker was dropped BY IDENT (a real
    # wedge worker ident, not the caller's) and the slot was restarted once
    assert worker_drops and worker_drops[0] != ("caller", None)
    assert restarts == [("task-1", 9229)], restarts
    assert len(calls) == 3, calls
    fetched = res.get("pages_fetched") or []
    assert [p.get("url") for p in fetched] == ["https://fill.example/lead-2"]


def test_deep_loop_two_wedges_restarted_and_pages_carry_lanes_tried(monkeypatch):
    """Deep scrape loop, end to end on the anti-flag fixture: the first
    candidate wedges (TargetClosedError-class record) and its recovery
    retry wedges again, so the run skips it - lanes named. The next
    candidate's wedge is the SECOND consecutive wedge, so the rung restarts
    the slot browser, its recovery retry joins the relaunched browser and
    lands ACCEPTED with a lanes_tried stamp naming cdp-slot-restart. (Two
    wedges split by a healthy scrape never reach the rung: note_health
    clears the debt - the rung counts consecutive wedges.)"""
    bridge, _seen = af._deep_bridge(monkeypatch, "0")
    wedge = ("TimeoutError: TargetClosedError: Target page, context or "
             "browser has been closed")
    # the incident model: while the browser is wedged every candidate wedges
    # straight out (the first candidate's wedge recovery retry dies on an
    # ordinary 403 - non-transport shape, so the wave/sweep never rescue it
    # before the next wedge can count); once the rung restarts the browser,
    # every scrape answers.
    calls, restarted = [], {"on": False}

    def _ok_page(url):
        body = " ".join(
            f"RainGarden paragraph {i} sizes the soil intake and "
            f"the basin volume against the driveway drainage curve "
            f"for slope {i} before the overflow reaches the seam."
            for i in range(12))
        return {"ok": True, "url": url, "final_url": url,
                "title": "RainGarden sizing guide",
                "domain": "example.one", "tier": "core",
                "text": body, "raw_text": body, "html": "",
                "links": [], "images": [], "videos": [], "tables": [],
                "headings": [], "code_blocks": [],
                "injection_flags": [], "scrape_transport": "direct",
                "chars": len(body), "truncated": False}

    def fake_scrape(url, **kwargs):
        calls.append(url)
        if restarted["on"]:
            return _ok_page(url)
        if url not in calls[:-1]:
            return {"ok": False, "url": url, "error": wedge}
        return {"ok": False, "url": url, "error": "http 403: page gone"}

    monkeypatch.setattr(bridge, "research_scrape", fake_scrape)
    monkeypatch.setattr(bridge, "http_fallback_scrape",
                        lambda *a, **k: None)
    # the run's static arms (task 3: a 403 refusal earns one chrome-class
    # attempt, then the direct-static rung) fire after the recovery retry's
    # 403 - both stubbed, both refuse, nothing real connects
    monkeypatch.setattr(ri, "_chrome_get", lambda url, **k: (403, ""))
    monkeypatch.setattr(ri, "direct_sources", type(
        "_DS", (), {"site_fetch": (lambda url, **k: {"ok": False,
                                                     "url": url,
                                                     "status": 0,
                                                     "body": "",
                                                     "error": "stub offline",
                                                     "capped": False})})())
    monkeypatch.setattr(relevance_mod, "judge_available", lambda: True)

    def fake_judge(question, pages):
        return [{"decision": "accept", "relevance_score": 80,
                 "source_type": "howto", "reason": "testsuite judge stub",
                 "allowed_content": [], "risk_flags": []} for _ in pages]

    monkeypatch.setattr(relevance_mod, "judge_pages", fake_judge)
    monkeypatch.setattr(ri, "_SLOT_WEDGE_NEEDS", 2)
    restarts = []
    monkeypatch.setattr(bp, "resolve",
                        lambda task="", pages_env="": {"port": 9229})

    def fake_restart(tid, port):
        restarted["on"] = True
        restarts.append((tid, port))
        return True

    monkeypatch.setattr(bp, "restart", fake_restart)
    drops = []

    def fake_worker_drop(ident):
        drops.append(("worker", ident))
        return True

    monkeypatch.setattr(bs, "drop_connection_ident", fake_worker_drop)
    monkeypatch.setattr(bs, "drop_connection", lambda: drops.append(
        ("caller", None)))
    monkeypatch.setattr(bs, "reset_page", lambda: drops.append(("reset", None)))

    res = bridge.research_deep(
        af._DEEP_QUESTION, max_pages=2, max_total_seconds=40,
        enable_semantic_judge=True, search_proxy="off")
    # two consecutive wedges -> exactly one restart of the slot browser; the
    # relaunched browser is fresh, so no further wedge ever reaches the rung
    assert restarts == [("", 9229)], restarts
    assert res.get("browser_recoveries") == 2
    fetched = res.get("pages_fetched") or []
    assert fetched, res.get("all_scraped_pages")
    # exactly ONE accepted page went through the rung's recovery retry (the
    # restarted browser's first candidate): it carries the lanes_tried stamp;
    # every other accepted page scraped clean on the fresh browser and
    # carries none
    rung_pages = [p for p in fetched
                  if p.get("lanes_tried") == ["cdp-slot-restart"]]
    assert len(rung_pages) == 1, fetched
    clean_pages = [p for p in fetched if p.get("url") != rung_pages[0]["url"]]
    for p in clean_pages:
        assert not p.get("lanes_tried"), p.get("url")
    # the never-recovered first wedge's skip names the lanes that actually
    # ran: its recovery retry rode the still-alive browser (no relaunch),
    # and the retry's 403 refusal then got the ladder's chrome attempt and
    # the direct-static rung, both stubbed and both refused
    skips = [s for s in (res.get("skipped_pages") or [])
             if isinstance(s, dict) and s.get("lanes_tried")]
    assert len(skips) == 1, res.get("skipped_pages")
    assert skips[0].get("lanes_tried") == ["cdp-recovery-retry",
                                           "http-fallback-chrome",
                                           "direct-static"]
    assert skips[0]["url"] != rung_pages[0]["url"]
    # the wedged worker's client goes by worker ident at every recovery, and
    # the rung dropped the caller's cached connection + page on the restart
    worker_drops = [d for d in drops if d[0] == "worker"]
    assert len(worker_drops) >= 2, drops
    assert len([d for d in drops if d[0] == "reset"]) >= 1
    # the rung page's fetch history: wedge, then one retrieval on the
    # relaunched browser
    rung_calls = [u for u in calls if u == rung_pages[0]["url"]]
    assert len(rung_calls) == 2, calls


def test_fallback_rescue_keeps_wedge_debt_counted(monkeypatch):
    """Owner review fix 2026-12-12: an HTTP fallback rescue is NOT the
    browser lane answering. A browser that wedges every CDP fetch while its
    sites stay HTTP-fetchable must not erase its wedge debt on every
    rescue - with debt still counted, the second wedged candidate reaches
    the rung and the slot browser is restarted exactly once. The rescued
    records name the lanes that actually ran: the recovery lane first, then
    the fallback lane."""
    bridge, _seen = af._deep_bridge(monkeypatch, "0")
    wedge = ("TimeoutError: TargetClosedError: Target page, context or "
             "browser has been closed")
    calls = []

    def fake_scrape(url, **kwargs):
        calls.append(url)
        return {"ok": False, "url": url, "error": wedge}

    monkeypatch.setattr(bridge, "research_scrape", fake_scrape)
    rescues = []

    def fake_http_fallback(url, *a, **kwargs):
        rescues.append(url)
        body = " ".join(
            f"RainGarden paragraph {i} sizes the soil intake and the "
            f"basin volume against the driveway drainage curve for "
            f"slope {i}." for i in range(12))
        return {"ok": True, "url": url, "final_url": url,
                "title": "RainGarden sizing guide", "domain": "example.one",
                "tier": "core",
                "text": body, "raw_text": body, "html": "",
                "links": [], "images": [], "videos": [], "tables": [],
                "headings": [], "code_blocks": [], "injection_flags": [],
                "scrape_transport": "http-fallback", "chars": len(body)}

    monkeypatch.setattr(bridge, "http_fallback_scrape", fake_http_fallback)
    monkeypatch.setattr(relevance_mod, "judge_available", lambda: True)
    monkeypatch.setattr(relevance_mod, "judge_pages",
                        lambda q, pages: [{"decision": "accept",
                                           "relevance_score": 80,
                                           "source_type": "howto",
                                           "reason": "testsuite judge stub",
                                           "allowed_content": [],
                                           "risk_flags": []}
                                          for _ in pages])
    monkeypatch.setattr(ri, "_SLOT_WEDGE_NEEDS", 2)
    restarts = []
    monkeypatch.setattr(bp, "resolve",
                        lambda task="", pages_env="": {"port": 9229})
    monkeypatch.setattr(bp, "restart",
                        lambda tid, port: restarts.append((tid, port))
                        or True)
    monkeypatch.setattr(bs, "drop_connection_ident", lambda ident: True)
    monkeypatch.setattr(bs, "drop_connection", lambda: None)
    monkeypatch.setattr(bs, "reset_page", lambda: None)

    res = bridge.research_deep(
        af._DEEP_QUESTION, max_pages=2, max_total_seconds=40,
        enable_semantic_judge=True, search_proxy="off")
    fetched = res.get("pages_fetched") or []
    # the browser lane never answered; every accepted page came from HTTP
    assert rescues, "the fallback lane was expected to rescue"
    assert {p.get("scrape_transport") for p in fetched} == \
        {"http-fallback"}
    # the wedges survived the first rescue: the second one reached the rung
    assert restarts == [("", 9229)], restarts
    assert res.get("browser_recoveries") == 2
    # lane stamps name the real sequence per record
    stamp_lists = sorted(str(p.get("lanes_tried")) for p in fetched)
    assert stamp_lists == ["['cdp-recovery-retry', 'http-fallback']",
                           "['cdp-slot-restart', 'http-fallback']"], \
        stamp_lists


def test_failed_relaunch_retries_never_claim_a_restart(monkeypatch):
    """When the rung's restart() returns False (the wedge still answering),
    the recovery retries that follow ride the still-alive browser and their
    records must say so: "cdp-recovery-retry", never "cdp-slot-restart".
    The rung itself keeps trying on every second wedge."""
    bridge, _seen = af._deep_bridge(monkeypatch, "0")
    wedge = ("TimeoutError: TargetClosedError: Target page, context or "
             "browser has been closed")
    calls = []

    def fake_scrape(url, **kwargs):
        calls.append(url)
        return {"ok": False, "url": url, "error": wedge}

    monkeypatch.setattr(bridge, "research_scrape", fake_scrape)
    monkeypatch.setattr(bridge, "http_fallback_scrape",
                        lambda *a, **k: None)
    monkeypatch.setattr(relevance_mod, "judge_available", lambda: False)
    monkeypatch.setattr(ri, "_SLOT_WEDGE_NEEDS", 2)
    restarts = []
    monkeypatch.setattr(bp, "resolve",
                        lambda task="", pages_env="": {"port": 9229})
    monkeypatch.setattr(bp, "restart",
                        lambda tid, port: restarts.append((tid, port))
                        or False)
    monkeypatch.setattr(bs, "drop_connection_ident", lambda ident: True)
    monkeypatch.setattr(bs, "drop_connection", lambda: None)
    monkeypatch.setattr(bs, "reset_page", lambda: None)

    res = bridge.research_deep(
        af._DEEP_QUESTION, max_pages=2, max_total_seconds=40,
        enable_semantic_judge=False, search_proxy="off")
    # the rung fired repeatedly; no relaunch ever confirmed
    assert len(restarts) >= 2, restarts
    assert not res.get("pages_fetched")
    skips = [s for s in (res.get("skipped_pages") or [])
             if isinstance(s, dict)]
    stamped = [s for s in skips if s.get("lanes_tried")]
    assert stamped, skips
    assert all(s.get("lanes_tried") == ["cdp-recovery-retry"]
               for s in stamped), stamped
    assert not any("cdp-slot-restart" in (s.get("lanes_tried") or [])
                   for s in skips), skips


def test_wall_timeout_wedges_reach_the_rung(monkeypatch):
    """Task 2's parked finding (fixed in Task 4): a frozen browser's only
    symptom is the wall - every fetch times out at the wall and no wedge
    text ever surfaces. Two such wedges on a named slot count toward the
    PER-SLOT restart rung (the slot browser is restarted by its own
    driver), the 8-strike lane counter keeps counting every wall wedge,
    and the scrape-transport honesty record states the restarts. A
    slot-less run keeps its wall wedges lane-side only (no slot browser of
    its own to restart)."""
    bridge, _seen = af._deep_bridge(monkeypatch, "0")
    _lanes_seen = []

    def two_row_search(query=None, **kwargs):
        # exactly two pool rows total (one per lane): one wedge short of
        # the rung, then the second consecutive wedge crosses it - no
        # third wedge can follow inside this run's page room
        _lanes_seen.append(str(query or ""))
        n = 1 if len(_lanes_seen) <= 2 else 0
        rows = [{"url": f"https://example.one/wall-freeze-{len(_lanes_seen)}-{i}",
                 "title": "RainGarden sizing driveway drainage example",
                 "content": "RainGarden sizing driveway drainage detail",
                 "engine": "testsuite"} for i in range(n)]
        return {"ok": bool(rows) or None, "results": rows,
                "ladder": [f"local: {len(rows)} results "
                           "(engines: testsuite)"],
                "engines_tried": [], "search_proxy": "off",
                "last_error": None}

    monkeypatch.setattr(bridge.searxng_manager, "search", two_row_search)

    def _wedge_scrape_join(*args, **kwargs):
        raise TimeoutError("lane wall elapsed (testsuite freeze)")

    monkeypatch.setattr(bridge, "research_scrape", _wedge_scrape_join)

    # the run's lane contract (owner fix-all-issues order 2026-12-13):
    # every search hop of this run resolves through our own stubs; a real
    # opener call means a live lane state (its wall-time under load
    # decided whether the scrape stage was ever reached - flake fix). The
    # ladder catches per-call errors, so this is judged at run end, not in
    # flight.
    _real_openers: List[str] = []

    def _no_real_open(url, *args, **kwargs):
        _real_openers.append(str(url))
        raise AssertionError("run reached a real search opener: "
                             + str(_real_openers[-1]))

    monkeypatch.setattr(pm, "open_search", _no_real_open)

    # the wall-rung run drives its own lanes (owner fix-all-issues order
    # 2026-12-13): a thin pool row sent every search lane's
    # thin-merge arm (research_search -> searx_fallback.search) into the
    # REAL lane stack - the live :8888 SearXNG, the searx.space harvest
    # and its instance probes (py-spy 2026-12-13: threads parked in
    # searx_fallback._fetch -> urlopen for ~20s+ of the 40s run, whose
    # scrape share is 0.93*budget) - and those real lanes' wall-time under
    # suite load decided whether the scrape stage was ever reached. In the
    # 1/3 full-suite failure every pool row recorded "time budget
    # reached", _scrape_wedges stayed 0 and the rung proof never saw a
    # wedge. The thin-merge lane goes through this inert stub now: instant,
    # zero rows, so the run's clock is the test's own (the guard above
    # turns any future lane leak into a plain failure).
    import searx_fallback as sf

    def _inert_fallback_search(query, max_results=12, **kwargs):
        return {"ok": False, "results": [],
                "ladder": ["proxy mode off: direct",
                           "local: 0 rows (testsuite stub)"],
                "source": "testsuite"}

    monkeypatch.setattr(sf, "search", _inert_fallback_search)

    monkeypatch.setattr(relevance_mod, "judge_available", lambda: False)
    monkeypatch.setattr(ri.random, "uniform", lambda a, b: 0.0)
    restarts = []
    monkeypatch.setattr(bp, "resolve",
                        lambda task="", pages_env="": {"port": 9229})

    def fake_restart(tid, port):
        restarts.append((tid, port))
        return True

    monkeypatch.setattr(bp, "restart", fake_restart)
    drops = []
    monkeypatch.setattr(bs, "drop_connection", lambda: drops.append(
        ("caller", None)))
    monkeypatch.setattr(bs, "reset_page",
                        lambda: drops.append(("reset", None)))
    monkeypatch.setattr(bs, "drop_connection_ident",
                        lambda ident: drops.append(("worker", ident)) or True)
    monkeypatch.setattr(ri, "_chrome_get", lambda url, **k: (403, ""))
    monkeypatch.setattr(ri, "direct_sources", type(
        "_DS", (), {"site_fetch": (lambda url, **k: {"ok": False,
                                                     "url": url,
                                                     "status": 0,
                                                     "body": "",
                                                     "error": "stub offline",
                                                     "capped": False})})())

    res = bridge.research_deep(
        af._DEEP_QUESTION, max_pages=1, max_total_seconds=40,
        enable_semantic_judge=False, search_proxy="off", slot="task-7")
    # the lane contract held: no real opener ran inside this run's clock
    assert not _real_openers, _real_openers
    # the 8-strike lane counter never saw a restart: every wall wedge is
    # counted, run-locally
    assert bridge._scrape_wedges > 0, res.get("skipped_pages")
    # the wall wedges reached the PER-SLOT rung: every second consecutive
    # wedge restarted the slot browser and rebuilt the cached connection
    # (restart(True) is the rung's honest relaunch outcome; the rung's
    # counter reset means the pairs restart at GREYSEARCH_RESTART_WEDGES)
    assert restarts and all(r == ("task-7", 9229) for r in restarts), restarts
    assert len(restarts) == bridge._scrape_wedges // 2, (restarts,
                                                         bridge._scrape_wedges)
    assert ("caller", None) in drops and ("reset", None) in drops
    trans = next(s for s in res["searches"]
                 if s.get("category") == "scrape-transport")
    assert any(l == f"wedge rung: {len(restarts)} slot browser restart(s) "
               "this run" for l in trans["ladder"]), trans["ladder"]


def test_wedge_state_is_caller_owned_between_sections():
    """The wedge state is the CALLER's run-scoped bookkeeping: a fresh
    `new_wedge_state()` (the fresh state every section run derives at the
    top of `_execute_deep`) starts the slot with zero wedge debt, no
    matter what a previous section's state carried."""
    s1 = ri.new_wedge_state()
    s1 = ri.note_wedge(s1, "task-1", "connect_over_cdp: Timeout")
    s2 = ri.new_wedge_state()  # sections mode: fresh state per section run
    assert ri.wedge_count(s2, "task-1") == 0


def test_slotless_wall_wedges_stay_lane_side(monkeypatch):
    """A slot-less run has no slot browser of its own: its wall wedges stay
    the 8-strike lane story and the rung never fires (no restart, no lane
    claim) - the honest counter keeps the wall shape's debt where it lies."""
    bridge, _seen = af._deep_bridge(monkeypatch, "0")

    def fake_scrape(*args, **kwargs):
        raise TimeoutError("lane wall elapsed (testsuite freeze)")

    monkeypatch.setattr(bridge, "research_scrape", fake_scrape)
    monkeypatch.setattr(relevance_mod, "judge_available", lambda: False)
    monkeypatch.setattr(ri.random, "uniform", lambda a, b: 0.0)

    def no_restart(tid, port):
        pytest.fail("a slot-less run restarted a slot browser")

    monkeypatch.setattr(bp, "restart", no_restart)
    monkeypatch.setattr(ri, "_chrome_get", lambda url, **k: (403, ""))
    monkeypatch.setattr(ri, "direct_sources", type(
        "_DS", (), {"site_fetch": (lambda url, **k: {"ok": False,
                                                     "url": url,
                                                     "status": 0,
                                                     "body": "",
                                                     "error": "stub offline",
                                                     "capped": False})})())
    bridge.research_deep(
        af._DEEP_QUESTION, max_pages=1, max_total_seconds=40,
        enable_semantic_judge=False, search_proxy="off")
    assert bridge._scrape_wedges > 0
