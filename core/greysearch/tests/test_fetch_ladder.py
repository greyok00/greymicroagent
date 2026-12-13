"""Fetch-ladder proxy arms + one-URL route (owner deep-researcher order
2026-12-13): scrape_with_ladder gains the static-proxy arms between the
own-IP chrome-static arm and the direct-static rung, every provider arm
rides the caller-owned fetch_proxies bench state with its
"static-proxy-<name>" lane stamp, a missing provider file stamps ONE honest
ladder line per run, bench skippage is visible in that line, the
GREYSEARCH_STATIC_GAP_S politeness gap runs between consecutive static
arms, and _guarded_url_scrape sends a wall-wounded one-URL scrape through
the same ladder with lanes_tried + the winning transport on the record.
All lanes stubbed; nothing real connects."""
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import fetch_proxies as fp
import research_integration as ri
import greysearch_mcp as gm

_PROXY_FILE = ("HTTP_PROXY=http://user-a:pw-a@p1.test:9123\n"
               "HTTPS_PROXY=http://user-b:pw-b@p2.test:9124\n")
_BODY = ("static-proxy rescue body text for the fetch ladder verification. "
         "It is deliberately longer than the 40-char gate.")


class _FakeBrowser403:
    """The browser lane's 403 day: every call returns an access-wall-shaped
    fail without touching a browser."""

    def __call__(self, url, **kwargs):
        return {"ok": False, "url": url, "status_code": 403,
                "error": "fetch failed: HTTP 403 Forbidden"}


def _FakeDirectNo():
    """The direct tier that answers nothing (site_fetch's honest record)."""
    return types.SimpleNamespace(
        site_fetch=lambda url, **k: {"ok": False, "url": url, "status": 0,
                                     "body": "", "error": "no direct tier"})


def _proxy_state(path=None):
    """A caller-owned proxy state straight from the loader, with the loader's
    honesty line stashed the way the run's callers stash it."""
    providers, honesty = fp.load_providers(
        str(path) if path is not None else None)
    state = fp.new_state(providers)
    state["load_honesty"] = honesty
    return state


def _chrome_stub(log):
    """A _chrome_get that refuses on the own-IP arm and answers THROUGH a
    provider proxy, remembering every proxy kwargs it was handed."""

    def _stub(url, timeout=0.0, max_bytes=0, proxy=None):
        if proxy is None:
            log.append({})
            return 403, ""
        log.append(dict(proxy))
        return 200, f"<html><title>Vendor</title>{_BODY}</html>"

    return _stub


# ---- arm order: browser -> chrome-static -> static-proxy -> direct -------

def test_arm_order_proxy_success_stamp_and_no_creds(monkeypatch, tmp_path):
    """A 403 page followed by a proxy-arm win: lanes_tried reads browser ->
    chrome-static -> static-proxy-<name>, the proxy kwargs reached
    _chrome_get exactly as the provider carries them, the direct rung never
    ran after the win, and no credential rides the record."""
    monkeypatch.setenv("GREYSEARCH_STATIC_GAP_S", "0")
    path = tmp_path / "prox.env"
    path.write_text(_PROXY_FILE, encoding="utf-8")
    calls, direct = [], []
    monkeypatch.setattr(ri, "_chrome_get", _chrome_stub(calls))
    monkeypatch.setattr(
        ri, "direct_sources",
        types.SimpleNamespace(site_fetch=lambda *a, **k: (
            direct.append(True),
            {"ok": False, "url": a[0] if a else "", "status": 0, "body": "",
             "error": "no direct tier"})[1]))
    rec = ri.scrape_with_ladder("https://vendor.test/pricing",
                                _FakeBrowser403(),
                                proxy_state=_proxy_state(path))
    assert rec["lanes_tried"] == ["cdp-slot", "http-fallback-chrome",
                                  "static-proxy-p1.test"]
    assert calls == [{},
                     {"server": "http://p1.test:9123",
                      "username": "user-a", "password": "pw-a"}], calls
    assert rec["ok"] and rec["http_status"] == 200
    assert len(rec.get("text") or "") >= 40
    assert direct == [], "the direct rung never runs after a proxy win"
    # the cred-redaction pin (owner deep-researcher order 2026-12-13): the
    # stamps name providers, never credentials - the record must not
    # smuggle the file's secrets in any field
    rendered = repr(rec) + str(rec)
    assert "pw-a" not in rendered and "user-a" not in rendered
    assert rec["scrape_transport"] == "http-fallback"


def test_proxy_failure_falls_to_next_provider_then_direct(monkeypatch,
                                                          tmp_path):
    """A provider that answers a refusal benches its debt via note_result and
    the next provider's arm runs (load order), then the direct rung: the
    ladder ends in an honest record naming every lane that ran."""
    monkeypatch.setenv("GREYSEARCH_STATIC_GAP_S", "0")
    path = tmp_path / "two.env"
    path.write_text(_PROXY_FILE, encoding="utf-8")
    monkeypatch.setattr(
        ri, "_chrome_get",
        lambda url, timeout=0.0, max_bytes=0, proxy=None: (
            403, ""))  # own-IP AND both proxy arms answer a refusal
    monkeypatch.setattr(ri, "direct_sources", _FakeDirectNo())
    state = _proxy_state(path)
    rec = ri.scrape_with_ladder("https://vendor.test/pricing",
                                _FakeBrowser403(), proxy_state=state)
    assert rec["lanes_tried"] == ["cdp-slot", "http-fallback-chrome",
                                  "static-proxy-p1.test",
                                  "static-proxy-p2.test", "direct-static"]
    assert not rec["ok"]
    assert "static-proxy-p1.test" in str(rec.get("error") or "")
    # the arms' verdicts fed the bench: one failure each, nothing benched yet
    assert state["fails"] == {"p1.test": 1, "p2.test": 1}


# ---- honesty: the absent arm is stamped, exactly once per run -------------

def test_missing_providers_line_stamped_once(monkeypatch, tmp_path):
    """A missing provider file leaves the arm empty: ONE honest "fetch
    proxies: no providers" note rides the state (the run's first walled
    record carries it as fetch_proxy_note), lanes_tried stays pure lane
    names, and the run's NEXT walled URL stamps nothing more."""
    monkeypatch.setenv("GREYSEARCH_STATIC_GAP_S", "0")
    monkeypatch.setattr(ri, "_chrome_get",
                        lambda url, timeout=0.0, max_bytes=0, proxy=None:
                        (403, ""))
    monkeypatch.setattr(ri, "direct_sources", _FakeDirectNo())
    state = _proxy_state(tmp_path / "absent.env")
    rec1 = ri.scrape_with_ladder("https://vendor.test/one", _FakeBrowser403(),
                                 proxy_state=state)
    note1 = str(rec1.get("fetch_proxy_note") or "")
    assert note1.startswith("fetch proxies: no providers"), rec1
    assert "proxy file missing" in note1
    assert not [x for x in rec1["lanes_tried"]
                if str(x).startswith("fetch proxies:")], rec1["lanes_tried"]
    rec2 = ri.scrape_with_ladder("https://vendor.test/two", _FakeBrowser403(),
                                 proxy_state=state)
    assert not rec2.get("fetch_proxy_note"), rec2


def test_benched_provider_skip_is_visible(monkeypatch, tmp_path):
    """A provider that benched earlier in the run is never silently skipped:
    the once-per-run note names every benched provider, the remaining
    provider's arm still runs, and one walled URL carries it once."""
    monkeypatch.setenv("GREYSEARCH_STATIC_GAP_S", "0")
    path = tmp_path / "bench.env"
    path.write_text(_PROXY_FILE, encoding="utf-8")
    monkeypatch.setattr(ri, "_chrome_get",
                        lambda url, timeout=0.0, max_bytes=0, proxy=None:
                        (403, ""))
    monkeypatch.setattr(ri, "direct_sources", _FakeDirectNo())
    state = _proxy_state(path)
    fp.note_result(state, "p1.test", False)
    fp.note_result(state, "p1.test", False)  # the bench rung
    rec = ri.scrape_with_ladder("https://vendor.test/pricing",
                                _FakeBrowser403(), proxy_state=state)
    note = str(rec.get("fetch_proxy_note") or "")
    assert "fetch proxies:" in note and "benched: p1.test" in note, rec
    assert "static-proxy-p2.test" in rec["lanes_tried"]
    assert "static-proxy-p1.test" not in rec["lanes_tried"]
    # once per run: the next walled URL carries no second note
    rec2 = ri.scrape_with_ladder("https://vendor.test/two", _FakeBrowser403(),
                                 proxy_state=state)
    assert not rec2.get("fetch_proxy_note"), rec2


def test_bench_kill_switch_line(monkeypatch, tmp_path):
    """GREYSEARCH_PROXY_BENCH_S <= 0 kills the rotation: the arm is empty,
    the once-per-run note says so, and no static-proxy lane is ever named."""
    monkeypatch.setenv("GREYSEARCH_STATIC_GAP_S", "0")
    monkeypatch.setenv("GREYSEARCH_PROXY_BENCH_S", "0")
    path = tmp_path / "killed.env"
    path.write_text(_PROXY_FILE, encoding="utf-8")
    monkeypatch.setattr(ri, "_chrome_get",
                        lambda url, timeout=0.0, max_bytes=0, proxy=None:
                        (403, ""))
    monkeypatch.setattr(ri, "direct_sources", _FakeDirectNo())
    rec = ri.scrape_with_ladder("https://vendor.test/pricing",
                                _FakeBrowser403(), proxy_state=_proxy_state(
                                    path))
    note = str(rec.get("fetch_proxy_note") or "")
    assert "fetch proxies:" in note and "killed" in note, rec
    assert not [x for x in rec["lanes_tried"]
                if str(x).startswith("static-proxy-")]


# ---- the same-URL politeness gap between consecutive static arms ----------

def _frozen_clock(monkeypatch, sleeps):
    monkeypatch.setattr(ri, "time", types.SimpleNamespace(time=lambda: 1000.0,
                                                          sleep=sleeps.append))


def test_static_gap_s_between_consecutive_static_arms(monkeypatch, tmp_path):
    """GREYSEARCH_STATIC_GAP_S (clock-injected, default 3.0) waits between
    the chrome-static arm, each proxy arm and the direct-static rung; <= 0
    disables the waits entirely."""
    path = tmp_path / "gap.env"
    path.write_text(_PROXY_FILE, encoding="utf-8")
    monkeypatch.setattr(ri, "_chrome_get",
                        lambda url, timeout=0.0, max_bytes=0, proxy=None:
                        (403, ""))
    monkeypatch.setattr(ri, "direct_sources", _FakeDirectNo())
    monkeypatch.setenv("GREYSEARCH_STATIC_GAP_S", "3.0")
    sleeps = []
    _frozen_clock(monkeypatch, sleeps)
    ri.scrape_with_ladder("https://vendor.test/pricing", _FakeBrowser403(),
                          proxy_state=_proxy_state(path))
    assert sleeps == [3.0, 3.0, 3.0], sleeps
    sleeps.clear()
    monkeypatch.setenv("GREYSEARCH_STATIC_GAP_S", "0")
    ri.scrape_with_ladder("https://vendor.test/pricing", _FakeBrowser403(),
                          proxy_state=_proxy_state(path))
    assert sleeps == [], sleeps


# ---- the one-URL route joins the ladder -----------------------------------

def test_one_url_route_stamps_lanes_and_transport(monkeypatch, tmp_path):
    """_guarded_url_scrape: the browser lane runs first exactly as today; a
    wall-shaped failure sends the record through the ladder, and the record
    carries lanes_tried + the winning transport while scrape_transport stays
    'http-fallback' (the wedge-debt law key)."""
    monkeypatch.setenv("GREYSEARCH_STATIC_GAP_S", "0")
    path = tmp_path / "oneurl.env"
    path.write_text(_PROXY_FILE, encoding="utf-8")
    monkeypatch.setenv("GREYSEARCH_FETCH_PROXY_FILE", str(path))
    monkeypatch.setattr(
        gm, "research_scrape",
        lambda url, **k: {"ok": False, "url": url, "domain": "vendor.test",
                          "error": "fetch failed: HTTP 403 Forbidden"})
    calls = []
    monkeypatch.setattr(ri, "_chrome_get", _chrome_stub(calls))
    rec = gm._guarded_url_scrape("https://vendor.test/pricing")
    assert rec["transport"] == "static-proxy-p1.test"
    assert rec["lanes_tried"][-1] == "static-proxy-p1.test"
    assert "http-fallback-chrome" in rec["lanes_tried"]
    assert rec["ok"] and rec["scrape_transport"] == "http-fallback"
    assert calls[1] == {"server": "http://p1.test:9123",
                        "username": "user-a", "password": "pw-a"}


# ---- the captcha-persisted wall hands off to the ladder -------------------

_CAPTCHA_SKIP_ERR = ("captcha persisted after solver wait + bounded retry "
                     "(waited 90s)")


def test_captcha_persisted_wall_engages_the_ladder(monkeypatch, tmp_path):
    """The archetypal bot wall (final review wave 2026-12-13): a browser
    record refused with the solver's honest skip rides the SAME
    site-answered arm story as a 40x - one chrome-class static attempt,
    then the static-proxy rotation - and the predicate classifies the
    shape while the seen-gate keeps the static pass one per URL."""
    monkeypatch.setenv("GREYSEARCH_STATIC_GAP_S", "0")
    path = tmp_path / "captcha.env"
    path.write_text(_PROXY_FILE, encoding="utf-8")
    assert ri.is_captcha_wall_failure(_CAPTCHA_SKIP_ERR)
    assert ri.is_captcha_wall_failure("challenge: no provider detected")
    assert not ri.is_scrape_wall_failure(_CAPTCHA_SKIP_ERR)
    assert not ri.is_access_wall_failure(_CAPTCHA_SKIP_ERR)
    monkeypatch.setattr(
        ri, "_chrome_get",
        lambda url, timeout=0.0, max_bytes=0, proxy=None: (
            (403, "") if proxy is None
            else (403, "") if "p1.test" in str(
                (proxy or {}).get("server") or "")
            else (200, f"<html><title>Cleared</title>{_BODY}</html>")))
    monkeypatch.setattr(ri, "direct_sources", _FakeDirectNo())

    class _BrowserCaptcha:
        def __call__(self, url, **kwargs):
            return {"ok": False, "url": url, "error": _CAPTCHA_SKIP_ERR}

    rec = ri.scrape_with_ladder("https://vendor.test/pricing",
                                _BrowserCaptcha(), bridge=_bare_bridge(),
                                proxy_state=_proxy_state(path))
    assert rec["ok"], rec
    assert rec["lanes_tried"] == ["http-fallback-chrome",
                                  "static-proxy-p1.test",
                                  "static-proxy-p2.test"]
    assert rec["scrape_transport"] == "http-fallback"


def test_captcha_content_gated_record_is_honest(monkeypatch, tmp_path):
    """A challenge that persists across browser AND chrome-static, proxy
    AND direct lanes: the final record names every lane it tried and leads
    its error with the honest content-gated sentence - the proxy and direct
    rungs still get their ladder-order chances, all gap-protected."""
    monkeypatch.setenv("GREYSEARCH_STATIC_GAP_S", "0")
    path = tmp_path / "gated.env"
    path.write_text(_PROXY_FILE, encoding="utf-8")
    monkeypatch.setattr(ri, "_chrome_get",
                        lambda url, timeout=0.0, max_bytes=0, proxy=None:
                        (403, ""))  # static context AND both proxy arms
    monkeypatch.setattr(ri, "direct_sources", _FakeDirectNo())

    class _BrowserCaptcha:
        def __call__(self, url, **kwargs):
            return {"ok": False, "url": url, "error": _CAPTCHA_SKIP_ERR}

    rec = ri.scrape_with_ladder("https://vendor.test/terms", _BrowserCaptcha(),
                                proxy_state=_proxy_state(path))
    assert not rec["ok"]
    assert rec["lanes_tried"] == ["cdp-slot", "http-fallback-chrome",
                                  "static-proxy-p1.test",
                                  "static-proxy-p2.test", "direct-static"]
    err = str(rec.get("error") or "")
    assert err.startswith("content-gated: captcha challenge persisted "
                          "across browser + static lanes"), err
    # the rungs' own failures stay in the chain for the reader
    assert "empty/thin body text" in err or "direct-static" in err


def test_one_url_captcha_route_engages_the_ladder(monkeypatch, tmp_path):
    """The live proof's route (greysearch url=): the browser fails with the
    solver's persisted-skip wording, the one-URL gate hands off, and the
    record comes back rescued through the proxy arm with its winning
    transport stamped - the failure the live proof paid out with is gone."""
    monkeypatch.setenv("GREYSEARCH_STATIC_GAP_S", "0")
    path = tmp_path / "oneurl-captcha.env"
    path.write_text(_PROXY_FILE, encoding="utf-8")
    monkeypatch.setenv("GREYSEARCH_FETCH_PROXY_FILE", str(path))
    monkeypatch.setattr(
        gm, "research_scrape",
        lambda url, **k: {"ok": False, "url": url, "domain": "transunion.com",
                          "error": _CAPTCHA_SKIP_ERR})
    calls = []
    monkeypatch.setattr(ri, "_chrome_get", _chrome_stub(calls))
    rec = gm._guarded_url_scrape(
        "https://www.transunion.com/legal/terms-of-use/tlo")
    assert rec["ok"], rec
    assert rec["transport"] == "static-proxy-p1.test"
    assert rec["lanes_tried"] == ["cdp-slot", "http-fallback-chrome",
                                  "static-proxy-p1.test"]
    assert rec["scrape_transport"] == "http-fallback"
    assert calls[1] == {"server": "http://p1.test:9123",
                        "username": "user-a", "password": "pw-a"}


def test_one_url_browser_win_is_the_same_record(monkeypatch):
    """Behavior parity: a successful browser scrape returns the SAME winning
    values it always did, with the winning transport named on top."""
    body = "browser fetched verification body. " * 30
    monkeypatch.setattr(
        gm, "research_scrape",
        lambda url, **k: {"ok": True, "url": url, "final_url": url,
                          "title": "Browser page", "domain": "vendor.test",
                          "text": body, "raw_text": body, "html": "",
                          "chars": len(body), "truncated": False,
                          "scrape_transport": "scrape direct (no proxy)"})
    rec = gm._guarded_url_scrape("https://vendor.test/page")
    assert rec["ok"] and rec["chars"] == len(body)
    assert rec["transport"] == "browser-lane"
    assert rec["lanes_tried"] == ["cdp-slot"]


# ---- the bridge path (the deep loop's insertion point) --------------------

def test_bridge_gap_honors_the_env_knob(monkeypatch):
    """ONE knob, both routes (fix round 1, 2026-12-13): the deep-run static
    arms read GREYSEARCH_STATIC_GAP_S too - the env overrides the bridge's
    _HTTP_FALLBACK_GAP_S class attr, an unset env keeps the attr as the
    fallback source, and <= 0 disables the waits."""
    bridge = _bare_bridge()
    bridge._HTTP_FALLBACK_GAP_S = 5.0  # the attr fallback source
    monkeypatch.setenv("GREYSEARCH_STATIC_GAP_S", "2.0")
    sleeps = []
    _frozen_clock(monkeypatch, sleeps)
    bridge._http_fallback_last = 1000.0
    bridge._static_gap_wait()
    assert sleeps == [2.0], sleeps
    monkeypatch.delenv("GREYSEARCH_STATIC_GAP_S", raising=False)
    sleep_s = []
    _frozen_clock(monkeypatch, sleep_s)
    bridge._static_gap_wait()
    assert sleep_s == [5.0], sleep_s
    monkeypatch.setenv("GREYSEARCH_STATIC_GAP_S", "0")
    off = []
    _frozen_clock(monkeypatch, off)
    bridge._static_gap_wait()
    assert off == [], off


def _bare_bridge():
    """A bridge shaped like test_fallback_cap's: no __init__, the run's
    static-arm machinery zeroed."""
    bridge = object.__new__(ri.ResearchScraperBridge)
    bridge._HTTP_FALLBACK_CAP = 5
    bridge._HTTP_FALLBACK_TIMEOUT_S = 1.0
    bridge._HTTP_FALLBACK_GAP_S = 0.0
    bridge._http_fallback_count = 0
    bridge._http_fallback_last = 0.0
    bridge._http_fallback_seen = set()
    bridge._http_fallback_result = {}
    bridge._http_fallback_used = 0
    bridge._scrape_wedges = 0
    bridge._SCRAPE_WEDGE_MAX = 8
    bridge.sites_data = {}
    return bridge


def test_bridged_ladder_rescues_429_wall(monkeypatch, tmp_path):
    """429 walls enter the ladder (spec wall/40x/429/503/timeout; final
    review wave 2026-12-13): a browser record refused with "HTTP 429 Too
    Many Requests" rides the SAME site-answered arm story as a 403 - one
    chrome-class static attempt, then the static-proxy rotation - the
    bridge's gate classifies it as an access wall (not a time-wall), and a
    proxy rescue scrapes through the provider with its lane stamped."""
    monkeypatch.setenv("GREYSEARCH_STATIC_GAP_S", "0")
    path = tmp_path / "rate-limit.env"
    path.write_text(_PROXY_FILE, encoding="utf-8")
    # the classifier evidence, pinned at each boundary of the shape
    assert ri.is_access_wall_failure(
        "fetch failed: HTTP 429 Too Many Requests")
    assert ri.is_access_wall_failure(
        "fetch failed: HTTP 503 Service Unavailable")
    assert ri.is_access_wall_failure("the vendor asked us to slow down")
    assert not ri.is_scrape_wall_failure(
        "fetch failed: HTTP 429 Too Many Requests")
    monkeypatch.setattr(
        ri, "_chrome_get",
        lambda url, timeout=0.0, max_bytes=0, proxy=None: (
            (403, "") if proxy is None
            else (200, f"<html><title>Vendor</title>{_BODY}</html>")))
    monkeypatch.setattr(ri, "direct_sources", _FakeDirectNo())

    class _Browser429:
        def __call__(self, url, **kwargs):
            return {"ok": False, "url": url,
                    "error": "fetch failed: HTTP 429 Too Many Requests"}

    rec = ri.scrape_with_ladder("https://vendor.test/pricing", _Browser429(),
                                bridge=_bare_bridge(),
                                proxy_state=_proxy_state(path))
    assert rec["ok"], rec
    assert rec["lanes_tried"] == ["http-fallback-chrome",
                                  "static-proxy-p1.test"]
    assert rec["scrape_transport"] == "http-fallback"
    assert "vendor.test" not in str(rec.get("transport_note"))


def test_bridged_ladder_inserts_proxy_arms(monkeypatch, tmp_path):
    """The deep loop rides the bridge path: the bridge's own wall arm runs
    first ("http-fallback" lane), the proxy arms ride between it and the
    direct-static rung, and the bridge's own gap machinery (HTTP_FALLBACK_
    GAP_S, zeroed here) spaces them - the same insertion the run's
    per-run proxy state flows through."""
    monkeypatch.setenv("GREYSEARCH_STATIC_GAP_S", "0")
    path = tmp_path / "bridged.env"
    path.write_text(_PROXY_FILE, encoding="utf-8")
    monkeypatch.setattr(ri, "_chrome_get",
                        lambda url, timeout=0.0, max_bytes=0, proxy=None:
                        (403, ""))
    monkeypatch.setattr(ri, "direct_sources", _FakeDirectNo())

    class _WallBrowser:
        def __call__(self, url, **kwargs):
            return {"ok": False, "url": url,
                    "error": "scrape wall (60s effective) exceeded"}

    rec = ri.scrape_with_ladder("https://vendor.test/pricing", _WallBrowser(),
                                bridge=_bare_bridge(),
                                proxy_state=_proxy_state(path))
    assert rec["lanes_tried"] == ["http-fallback",
                                  "static-proxy-p1.test",
                                  "static-proxy-p2.test", "direct-static"]
    assert not rec["ok"]
