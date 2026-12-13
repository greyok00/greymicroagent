"""Instance-lane tests: registry discovery
on the moved searx.space data path with the static-trio fallback, the
GREYSEARCH_INSTANCE_PROBES cap with a rotating probe order, the deep-run
/healthz pre-flight ping that pins a run's alive pool ordering, and the
greysearch_health engine-probe cache. All network lanes are stubbed;
assertions inspect records, not traffic."""
import json
import threading
import time
import types
from typing import List

import pytest

from urllib.error import URLError

import proxy_mode as pm
import searxng_integrated as si
import greysearch_mcp as gm
import research_integration as ri
import relevance as relevance_mod
from conftest import set_env_file

QUERY = "rain garden sizing for a driveway"

_CANDIDATES = ["https://cand.one.test", "https://cand.two.test",
               "https://cand.three.test"]


def _healthy(url):
    return {"network_type": "normal", "http": {"status_code": 200},
            "timing": {"search": {"error": None, "working_engines": 5}}}


def _registry_payload(pool=None):
    instances = {}
    for base in (pool or ["https://good.one.test", "https://good.two.test",
                          "https://good.three.test"]):
        instances[base] = _healthy(base)
    instances["http://plainscheme.test"] = _healthy("plainscheme.test")
    instances["https://tor.test"] = {**_healthy("tor.test"),
                                     "network_type": "tor"}
    instances["https://down.test"] = {**_healthy("down.test"),
                                      "http": {"status_code": 404}}
    instances["https://err.test"] = {**_healthy("err.test"),
                                     "timing": {"search": {"error": "boom",
                                                           "working_engines": 5}}}
    instances["https://zero.test"] = {**_healthy("zero.test"),
                                      "timing": {"search": {"error": None,
                                                            "working_engines": 0}}}
    return {"metadata": {"generated": "testsuite"}, "instances": instances}


class _FakeJsonResponse:
    def __init__(self, payload):
        self.status = 200
        self._payload = payload

    def read(self):
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _StatusResponse:
    def __init__(self, status):
        self.status = status

    def read(self):
        return b""

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _fail_urlopen(req, timeout=None, **k):
    pytest.fail(f"a local search query ran where none was allowed: "
                f"{getattr(req, 'full_url', '')}")


def _fresh_cache(monkeypatch):
    monkeypatch.setattr(si, "_public_searx_cache", None)
    monkeypatch.setattr(si, "_public_searx_cache_at", None)


def _stub_fallback_direct():
    def factory():
        def no_browser(*args, **kwargs):
            raise RuntimeError("stubbed browser lane")
        return types.SimpleNamespace(
            browser_search_public=no_browser,
            _direct_search=lambda *a, **k: [],
            _warm_remote_host=lambda *a, **k: None,
            _filter_instance_junk=lambda q, r, *a, **k: list(r),
            _captcha_holds=lambda: [])
    return factory


def _deep_rows():
    return {"results": [
        {"url": f"https://space.row.test/rain-garden-{i}",
         "title": f"Rain garden sizing instance row {i}",
         "content": "rain garden sizing walkthrough for a driveway",
         "engines": ["duckduckgo"]} for i in range(4)]}


def _local_cover_payload():
    return {"results": [
        {"url": f"https://example.one/rain-garden-{i}",
         "title": f"Rain garden sizing example {i}",
         "content": "rain garden sizing walkthrough for a driveway",
         "engines": ["duckduckgo"]} for i in range(6)]}


def _probe_environment(monkeypatch, tmp_path, pool, cap=None):
    """Manager stubs for the searx.space probe-count tests: local lane
    healthy and covering (never real traffic), fallback lanes inert, and
    discovery serving a fixed pool through a cap recorder."""
    set_env_file(monkeypatch, tmp_path / "absent.env")
    monkeypatch.delenv("GREYSEARCH_SEARCH_PROXY", raising=False)
    monkeypatch.delenv("GREYSEARCH_SKIP_LOCAL", raising=False)
    if cap is not None:
        monkeypatch.setenv("GREYSEARCH_INSTANCE_PROBES", str(cap))
    else:
        monkeypatch.delenv("GREYSEARCH_INSTANCE_PROBES", raising=False)
    monkeypatch.setattr(si, "_ROTATION_N", {"n": 0})
    _fresh_cache(monkeypatch)
    called_urls = []
    probe_urls = []

    def _serve(req, timeout=None, **k):
        called_urls.append(getattr(req, "full_url", ""))
        return _FakeJsonResponse(_local_cover_payload())

    monkeypatch.setattr(si.urllib.request, "urlopen", _serve)
    monkeypatch.setattr(si, "_local_alive", lambda *a, **k: True)
    monkeypatch.setattr(si, "_searx_fallback", _stub_fallback_direct())
    mgr = si.SearXNGEngineManager(searxng_urls=["http://127.0.0.1:9999"])
    monkeypatch.setattr(mgr, "working_engines",
                        list(si.REQUIRED_GENERAL_ENGINES))
    monkeypatch.setattr(mgr, "get_working_engines",
                        lambda: list(si.REQUIRED_GENERAL_ENGINES))
    seen_caps = []

    def _discover(max_instances=6, mode=None):
        seen_caps.append(int(max_instances))
        return list(pool)

    monkeypatch.setattr(mgr, "_discover_public_instances", _discover)
    return mgr, called_urls, probe_urls, seen_caps


def _probe_recorder(monkeypatch):
    probe_urls = []

    def _serve_probe(url, timeout=None, mode=None, **k):
        probe_urls.append(str(url))
        return _FakeJsonResponse(_deep_rows())

    return _serve_probe, probe_urls


def _preflight_bridge(monkeypatch, tmp_path):
    """A real bridge whose instance surface is stubbed at the class level
    and whose network lanes are inert: /healthz pings ride pm.open_search
    (answer set later), /search probes deliver topical rows, the local lane
    covers from a fixture payload, scrapes are synthetic."""
    set_env_file(monkeypatch, tmp_path / "absent.env")
    # preflight tests assert ALL three candidates get probed after the
    # /healthz sweep; the humanized engagement cap is 2, so they set the
    # env override explicitly to keep that full-coverage contract
    monkeypatch.setenv("GREYSEARCH_INSTANCE_PROBES", "12")
    monkeypatch.delenv("GREYSEARCH_SEARCH_PROXY", raising=False)
    monkeypatch.delenv("GREYSEARCH_SKIP_LOCAL", raising=False)
    _fresh_cache(monkeypatch)
    monkeypatch.setattr(si, "_ROTATION_N", {"n": 0})
    ping_urls = []
    probe_urls = []
    sleeps = []

    def _serve_space(url, timeout=None, mode=None, **k):
        if str(url).endswith("/healthz"):
            ping_urls.append(str(url))
            return _StatusResponse(200)
        probe_urls.append(str(url))
        return _FakeJsonResponse(_deep_rows())

    monkeypatch.setattr(pm, "open_search", _serve_space)

    def discover(self, max_instances=12, mode=None):
        return list(_CANDIDATES)

    monkeypatch.setattr(si.SearXNGEngineManager,
                        "_discover_public_instances", discover)

    def _serve(req, timeout=None, **k):
        return _FakeJsonResponse(_local_cover_payload())

    monkeypatch.setattr(si.urllib.request, "urlopen", _serve)
    monkeypatch.setattr(si, "_local_alive", lambda *a, **k: True)
    monkeypatch.setattr(si, "_searx_fallback", _stub_fallback_direct())
    monkeypatch.setattr(ri, "_pace", lambda key: 0.0)
    bridge = ri.get_bridge()
    monkeypatch.setattr(bridge.searxng_manager, "working_engines",
                        list(si.REQUIRED_GENERAL_ENGINES))
    monkeypatch.setattr(bridge.searxng_manager, "get_working_engines",
                        lambda: list(si.REQUIRED_GENERAL_ENGINES))

    def _recsleep(seconds):
        sleeps.append(float(seconds))

    monkeypatch.setattr(time, "sleep", _recsleep)
    monkeypatch.setattr(bridge.scraper, "fetch_url", _fake_ok_fetch)
    return bridge, ping_urls, probe_urls, sleeps


def _fake_ok_fetch(url):
    body = ("Rain garden sizing begins with the drainage area that feeds "
            "the bed, and the sizing rule ties the volume to the runoff. ")
    body += ("Rain garden sizing then checks the infiltration rate of the "
             "soil so the bed empties within a day. ")
    body += ("Finally, rain garden sizing places the overflow outlet high, "
             "because a garden sized past the runoff floods the path. ")
    return {"ok": True, "url": url, "final_url": url,
            "title": "Rain garden sizing",
            "text": body * 8, "raw_text": body * 8, "html": "",
            "html_capped": False,
            "links": [{"href": url + "#detail", "text": "rain garden "
                                                      "sizing"}],
            "images": [], "videos": [], "audios": [], "pdfs": [],
            "canvases": [], "iframes": [], "meta": {}, "status_code": 200,
            "tables": [], "headings": [{"level": "H1",
                                        "text": "Rain garden sizing"}],
            "code_blocks": [], "injection_flags": [],
            "injection_scanned": True, "elapsed_s": 0.1,
            "scrape_transport": "scrape direct (no proxy)"}


def _stub_bridge_no_surface(monkeypatch, ladder, engines_tried,
                            n_results=4):
    """The stub-manager deep pattern: a manager surface with NO instance
    methods (as the ladder-persistence deep tests stub it), so the pre-flight has no
    instance surface and stays silent."""
    bridge = ri.get_bridge()

    def fake_search(query=None, **kwargs):
        rows = [{"url": f"https://example.one/rain-garden-{i}",
                 "title": f"Rain garden sizing example {i}",
                 "content": "rain garden sizing walkthrough for a driveway",
                 "engine": "testsuite"} for i in range(n_results)]
        return {"ok": True, "results": rows, "ladder": list(ladder),
                "engines_tried": list(engines_tried),
                "search_proxy": "off", "last_error": None}

    monkeypatch.setattr(
        bridge, "searxng_manager",
        types.SimpleNamespace(search=fake_search,
                              get_working_engines=lambda: []))
    monkeypatch.setattr(bridge.scraper, "fetch_url", _fake_ok_fetch)
    monkeypatch.setattr(ri, "_pace", lambda key: 0.0)
    monkeypatch.setattr(relevance_mod, "judge_available", lambda: False)
    return bridge



def test_registry_data_path_constant_is_the_fetch_target(monkeypatch,
                                                         tmp_path):
    """Fix 1: instance-registry discovery fetches the moved registry data
    file and only that URL; the site root constant stays the scrape
    fallback root; the 1h module cache replays without a second fetch."""
    set_env_file(monkeypatch, tmp_path / "absent.env")
    monkeypatch.delenv("GREYSEARCH_SEARCH_PROXY", raising=False)
    _fresh_cache(monkeypatch)
    fetched = []

    def _served(url, timeout=None, mode=None, **k):
        fetched.append(str(url))
        return _FakeJsonResponse(_registry_payload())

    monkeypatch.setattr(pm, "open_search", _served)
    assert si.SEARX_SPACE_URL == "https://searx.space/"
    assert (si.SEARX_SPACE_DATA_URL
            == "https://searx.space/data/instances.json")
    mgr = si.SearXNGEngineManager(searxng_urls=["http://127.0.0.1:9999"])
    pool = mgr._discover_public_instances(max_instances=12)
    assert fetched == [si.SEARX_SPACE_DATA_URL]
    assert pool == ["https://good.one.test", "https://good.two.test",
                    "https://good.three.test"]
    pool2 = mgr._discover_public_instances(max_instances=12)
    assert pool2 == pool
    assert len(fetched) == 1
    assert (si._public_searx_cache_at is not None
            and si._public_searx_cache == pool)


def test_registry_parser_applies_the_fitness_filter():
    """The registry pool keeps only normal-network https hosts with a 200
    homepage and a working search timing; tor, down, errored, engineless
    and non-https entries are out, registry order preserved."""
    pool = si._registry_instance_urls(_registry_payload(), 12)
    assert pool == ["https://good.one.test", "https://good.two.test",
                    "https://good.three.test"]
    assert si._registry_instance_urls(None, 12) == []
    assert si._registry_instance_urls({}, 12) == []
    assert si._registry_instance_urls(
        {"instances": {"https://capped.test": _healthy("capped.test")}},
        1) == ["https://capped.test"]
    assert si._registry_instance_urls(
        {"instances": {42: _healthy("42.test")}}, 12) == []


def test_registry_failure_falls_back_to_static_trio(monkeypatch, tmp_path):
    """On any registry fetch failure the discovery falls back to today's
    chain exactly once: the searx_fallback harvest (the static trio), the
    HTML scrape of the site root never runs while the harvest delivers,
    and the pool is cached."""
    set_env_file(monkeypatch, tmp_path / "absent.env")
    monkeypatch.delenv("GREYSEARCH_SEARCH_PROXY", raising=False)
    _fresh_cache(monkeypatch)
    fetched = []
    attempts = []

    class _StubFallback:
        def __init__(self):
            self.limits = []

        def _harvest_instances(self, force=False, limit=10, mode=None):
            attempts.append(("harvest", int(limit)))
            return ["https://anonsearch.win/", "https://baresearch.org/",
                    "https://etsi.me/"]

    def _fail(url, timeout=None, mode=None, **k):
        fetched.append(str(url))
        raise URLError("registry down")

    monkeypatch.setattr(pm, "open_search", _fail)
    stub = _StubFallback()
    monkeypatch.setattr(si, "_searx_fallback", lambda: stub)
    mgr = si.SearXNGEngineManager(searxng_urls=["http://127.0.0.1:9999"])
    pool = mgr._discover_public_instances(max_instances=12)
    assert fetched == [si.SEARX_SPACE_DATA_URL]
    assert attempts == [("harvest", 12)]
    assert pool == ["https://anonsearch.win", "https://baresearch.org",
                    "https://etsi.me"]
    assert len(fetched) == 1
    pool2 = mgr._discover_public_instances(max_instances=12)
    assert pool2 == pool
    assert len(attempts) == 1



def test_probe_cap_default_12_env_override(monkeypatch):
    """The effective instance-probe cap follows the humanized roster
    (2 per engagement since the 2026-11-30 wave); the env overrides it,
    floors at 1, and junk falls back to that same default."""
    monkeypatch.delenv("GREYSEARCH_INSTANCE_PROBES", raising=False)
    assert si._instance_probes() == si._INSTANCE_PROBES_DEFAULT
    monkeypatch.setenv("GREYSEARCH_INSTANCE_PROBES", "5")
    assert si._instance_probes() == 5
    monkeypatch.setenv("GREYSEARCH_INSTANCE_PROBES", "1")
    assert si._instance_probes() == 1
    monkeypatch.setenv("GREYSEARCH_INSTANCE_PROBES", "0")
    assert si._instance_probes() == 1
    monkeypatch.setenv("GREYSEARCH_INSTANCE_PROBES", "junk")
    assert si._instance_probes() == si._INSTANCE_PROBES_DEFAULT


def test_probe_rotation_offset_changes_order_across_runs(monkeypatch, tmp_path):
    """Two searches against one pool probe from different offsets: run one
    probes the pool head, run two starts one further (the counter
    advances), the probed sets differ, the ladder lines carry the rotated
    head order, and the run's discovery was asked for the cap."""
    pool = ["https://p0.test", "https://p1.test", "https://p2.test"]
    mgr, called_urls, probe_urls, seen_caps = _probe_environment(
        monkeypatch, tmp_path, pool, cap=2)
    serve_probe, recorded = _probe_recorder(monkeypatch)
    monkeypatch.setattr(pm, "open_search", serve_probe)
    monkeypatch.setenv("GREYSEARCH_RELEVANT_TARGET", "20")
    res1 = mgr.search(QUERY, max_results=8, search_proxy="off")
    run1 = list(recorded)
    del recorded[:]
    res2 = mgr.search(QUERY, max_results=8, search_proxy="off")
    assert seen_caps == [2, 2]
    head1 = "(instances: https://p0.test,https://p1.test)"
    head2 = "(instances: https://p1.test,https://p2.test)"
    assert any(head1 in l for l in res1["ladder"]), res1["ladder"]
    assert any(head2 in l for l in res2["ladder"]), res2["ladder"]
    set1 = sorted({u.split("/search")[0] for u in run1 if "/search" in u})
    assert set1 == ["https://p0.test", "https://p1.test"]
    set2 = sorted({u.split("/search")[0] for u in recorded
                   if "/search" in u})
    assert set2 == ["https://p1.test", "https://p2.test"]


def test_probe_cap_counts_failing_probes_honestly(monkeypatch, tmp_path):
    """The raised cap is budget-counted in the ladder when nothing is
    delivered: two refused probes leave one honest record naming the count
    and the failure class, never a silent skip."""
    pool = ["https://p0.test", "https://p1.test", "https://p2.test"]
    mgr, called_urls, probe_urls, seen_caps = _probe_environment(
        monkeypatch, tmp_path, pool, cap=2)
    serve_probe, recorded = _probe_recorder_with_refusal(monkeypatch)
    res = mgr.search(QUERY, max_results=8, search_proxy="off")
    space_recs = [l for l in res["ladder"] if l.startswith("searx.space:")]
    # the refusal record plus the fresh-instance round line (2026-12-03:
    # a 429-class refusal is never a stop sign; the record shows the
    # rotation round that followed)
    assert space_recs == ["searx.space: tried 2 instance-probes, failed "
                          "(URLError: <urlopen error connection refused>)",
                          "searx.space: fresh-instance round after the "
                          "refusals (0 new hosts), still refused"]
    assert len(recorded) == 2


def _probe_recorder_with_refusal(monkeypatch):
    probe_urls = []

    def _refuse(url, timeout=None, mode=None, **k):
        probe_urls.append(str(url))
        raise URLError("connection refused")

    monkeypatch.setattr(pm, "open_search", _refuse)
    return _refuse, probe_urls


def test_pinned_run_pool_leads_probes_without_refetch(monkeypatch, tmp_path):
    """Fix 2's pin, on the probe side: once a run's alive pool ordering is
    pinned, the searx.space lane probes from it (rotated) and never asks
    discovery again, so a dead-preflight surface cannot re-probe the whole
    registry head."""
    pool = ["https://p0.test", "https://p1.test", "https://p2.test"]
    mgr, called_urls, probe_urls, seen_caps = _probe_environment(
        monkeypatch, tmp_path, pool, cap=12)
    monkeypatch.setenv("GREYSEARCH_INSTANCE_PROBES", "12")

    def _no_discovery(*args, **kwargs):
        pytest.fail("discovery ran while a run pool ordering was pinned")

    monkeypatch.setattr(mgr, "_discover_public_instances", _no_discovery)
    mgr.set_run_pool_order(pool)
    serve_probe, recorded = _probe_recorder(monkeypatch)
    monkeypatch.setattr(pm, "open_search", serve_probe)
    res = mgr.search(QUERY, max_results=8, search_proxy="off")
    bases = sorted({u.split("/search")[0] for u in recorded
                    if "/search" in u})
    assert bases == pool
    assert "searx.space" in ",".join(res["ladder"])
    assert seen_caps == []



def test_preflight_alive_marks_digest_line_and_run_pool(monkeypatch, tmp_path):
    """Fix 2: a deep run pings its candidate pool on /healthz one at a
    time, at least 3 s apart; HTTP 200 marks each one alive, the run
    digest carries the line and the structured record, the alive list
    becomes the run's pool ordering, and the searches probe from it."""
    bridge, ping_urls, probe_urls, sleeps = _preflight_bridge(monkeypatch,
                                                              tmp_path)
    res = bridge.research_deep(QUERY, max_pages=2, max_total_seconds=60,
                               enable_semantic_judge=False,
                               search_proxy="off")
    pf = res["instance_preflight"]
    assert pf["alive"] == _CANDIDATES
    assert pf["dead"] == []
    assert pf["tried"] == 3
    assert pf["line"] == "instance preflight: alive 3 of 3 tried"
    assert ping_urls == [c + "/healthz" for c in _CANDIDATES]
    # the paired 3s preflight gaps are the contract; the humanized probe
    # pauses (2.5-4.5s, some just under 3) also appear in the record once
    # probes actually run — they are part of the pace design, not noise
    _big = [s for s in sleeps if s >= 3.0]
    assert [s for s in _big if abs(s - 3.0) < 0.001] == [3.0, 3.0]
    rec = next(s for s in res["searches"]
               if s.get("category") == "instance-preflight")
    assert rec["ladder"] == ["instance preflight: alive 3 of 3 tried"]
    assert res["searches"][0]["category"] == "decomposition"
    assert ("instance preflight: alive 3 of 3 tried" in res["search_ladder"])
    assert (res["run_report"]["instance_preflight"]["alive"] == _CANDIDATES)
    assert (bridge.searxng_manager._run_pool_order == _CANDIDATES)
    search_bases = {u.split("/search")[0] for u in probe_urls
                    if "/search" in u}
    assert search_bases == set(_CANDIDATES), search_bases


def test_preflight_pings_healthz_not_search(monkeypatch, tmp_path):
    """Every pre-flight request is a /healthz GET against the instance
    root, never a /search request, so the ping cannot read as a search
    request in any record."""
    bridge, ping_urls, probe_urls, sleeps = _preflight_bridge(monkeypatch,
                                                              tmp_path)
    bridge.research_deep(QUERY, max_pages=1, max_total_seconds=60,
                         enable_semantic_judge=False, search_proxy="off")
    assert ping_urls and all(u.endswith("/healthz") for u in ping_urls)
    assert all("/search?" not in u for u in ping_urls)


def test_preflight_dead_keeps_run_going(monkeypatch, tmp_path):
    """Every ping failure (refusal, non-200) counts the instance dead for
    THIS run, the digest line says zero alive of Y tried, the run-pool pin
    stays empty so the lanes fall back to the discovered pool, and the run
    itself continues and still reports its lanes."""
    bridge, ping_urls, probe_urls, sleeps = _preflight_bridge(monkeypatch,
                                                              tmp_path)

    def _refuse(url, timeout=None, mode=None, **k):
        if str(url).endswith("/healthz"):
            ping_urls.append(str(url))
            raise URLError("connection refused")
        probe_urls.append(str(url))
        return _FakeJsonResponse(_deep_rows())

    monkeypatch.setattr(pm, "open_search", _refuse)
    res = bridge.research_deep(QUERY, max_pages=2, max_total_seconds=60,
                               enable_semantic_judge=False,
                               search_proxy="off")
    pf = res["instance_preflight"]
    assert pf["alive"] == [] and pf["dead"] == _CANDIDATES
    assert pf["tried"] == 3
    assert pf["line"] == "instance preflight: alive 0 of 3 tried"
    assert bridge.searxng_manager._run_pool_order == []
    space_recs = [l for l in res["search_ladder"]
                  if l.startswith("searx.space")]
    assert space_recs, res["search_ladder"]
    assert any(s.get("category") == "general" for s in res["searches"])
    assert probe_urls, "the run must continue probing after a dead pool"


def test_preflight_no_surface_stays_silent(monkeypatch, tmp_path):
    """Without an instance surface on the manager (the ladder-persistence
    deep-test stub shape) the pre-flight records an empty attempt and never adds a
    plan record, so those runs' persisted ladders stay byte-identical."""
    bridge = _stub_bridge_no_surface(monkeypatch, ["proxy mode off: direct"],
                                     [])
    res = bridge.research_deep(QUERY, max_pages=1, max_total_seconds=40,
                               enable_semantic_judge=False,
                               search_proxy="off")
    pf = res["instance_preflight"]
    assert pf["alive"] == [] and pf["tried"] == 0 and pf["line"] == ""
    assert not any(s.get("category") == "instance-preflight"
                   for s in res["searches"])
    assert not any(
        "instance preflight" in l for l in res["search_ladder"])



def _probe_class_stub(monkeypatch, probe_count):
    def discover(self, max_instances=3, mode=None):
        probe_count.append(int(max_instances))
        return [f"https://probe.test/{len(probe_count)}"]

    monkeypatch.setattr(gm.SearXNGEngineManager,
                        "_discover_public_instances", discover)


def _seed_probe_cache(monkeypatch, at, instances):
    monkeypatch.setitem(gm._PROBE_CACHE, "at", at)
    monkeypatch.setitem(gm._PROBE_CACHE, "instances", instances)


@pytest.fixture()
def _reset_cache_env(monkeypatch):
    monkeypatch.delenv("GREYSEARCH_PROBE_CACHE_S", raising=False)
    monkeypatch.delenv("GREYSEARCH_SEARCH_PROXY", raising=False)
    monkeypatch.setitem(gm._PROBE_CACHE, "at", 0.0)
    monkeypatch.setitem(gm._PROBE_CACHE, "instances", None)
    yield
    gm._PROBE_CACHE["at"] = 0.0
    gm._PROBE_CACHE["instances"] = None


def test_probe_cache_replays_inside_window_and_reports_age(monkeypatch,
                                                           _reset_cache_env):
    """Fix 3: the first health probe inside the window probes and stores
    (age 0, replayed false); a second call inside the window replays the
    stored value with the reported age and never touches the manager a
    second time."""
    monkeypatch.setenv("GREYSEARCH_PROBE_CACHE_S", "600")
    probe_count = []
    _probe_class_stub(monkeypatch, probe_count)
    out1 = gm._health_instance_probe(max_instances=3)
    assert out1["instances"] == ["https://probe.test/1"]
    assert out1["replayed"] is False and out1["age_s"] == 0.0
    assert out1["window_s"] == 600.0
    monkeypatch.setitem(gm._PROBE_CACHE, "at", time.time() - 45.0)
    out2 = gm._health_instance_probe(max_instances=3)
    assert probe_count == [3]
    assert out2["replayed"] is True
    assert out2["age_s"] == pytest.approx(45.0, abs=1.0)
    assert out2["instances"] == ["https://probe.test/1"]
    assert out2["window_s"] == 600.0


def test_probe_cache_invalidated_by_window_expiry(monkeypatch,
                                                  _reset_cache_env):
    """A cache entry older than the window is never replayed: the next
    health call probes fresh and re-stores, and the call right after
    replays the new entry."""
    monkeypatch.setenv("GREYSEARCH_PROBE_CACHE_S", "1")
    probe_count = []
    _probe_class_stub(monkeypatch, probe_count)
    _seed_probe_cache(monkeypatch, time.time() - 5.0,
                      ["https://stale.test"])
    out1 = gm._health_instance_probe(max_instances=3)
    assert out1["replayed"] is False
    assert out1["instances"] == ["https://probe.test/1"]
    assert out1["window_s"] == 1.0
    out2 = gm._health_instance_probe(max_instances=3)
    assert probe_count == [3]
    assert out2["replayed"] is True
    assert out2["instances"] == ["https://probe.test/1"]


def test_probe_cache_env_override_honored(monkeypatch, _reset_cache_env):
    """The window comes from the env: a fresh entry inside a shorter
    window replays, the same entry against a zero window never does, and
    junk falls back to the 600 default."""
    probe_count = []
    _probe_class_stub(monkeypatch, probe_count)
    monkeypatch.setenv("GREYSEARCH_PROBE_CACHE_S", "30")
    _seed_probe_cache(monkeypatch, time.time() - 10.0,
                      ["https://shortwindow.test"])
    out = gm._health_instance_probe(max_instances=3)
    assert out["replayed"] is True and out["window_s"] == 30.0
    monkeypatch.setenv("GREYSEARCH_PROBE_CACHE_S", "0")
    _seed_probe_cache(monkeypatch, time.time(), ["https://disabled.test"])
    out2 = gm._health_instance_probe(max_instances=3)
    assert out2["replayed"] is False and out2["window_s"] == 0.0
    monkeypatch.setenv("GREYSEARCH_PROBE_CACHE_S", "junk")
    _seed_probe_cache(monkeypatch, time.time(), ["https://junk.test"])
    out3 = gm._health_instance_probe(max_instances=3)
    assert out3["replayed"] is True and out3["window_s"] == 600.0
    assert probe_count == [3]


def test_health_response_keeps_shape_with_probe_cache(monkeypatch,
                                                      tmp_path,
                                                      _reset_cache_env):
    """The health response's existing fields stay put across fresh and
    replayed probes: searx_space_instances keeps its value shape, the mode
    fields stay live, and the new cache facts only add keys."""
    set_env_file(monkeypatch, tmp_path / "absent.env")
    monkeypatch.delenv("GREYSEARCH_SEARCH_PROXY", raising=False)
    monkeypatch.setenv("GREYSEARCH_PROBE_CACHE_S", "600")
    probe_count = []
    _probe_class_stub(monkeypatch, probe_count)
    out1 = gm.dispatch("greysearch_health", {})
    assert out1["searx_space_instances"] == ["https://probe.test/1"]
    assert out1["instance_probe_cache"]["replayed"] is False
    assert out1["instance_probe_cache"]["window_s"] == 600.0
    assert out1["search_proxy"] in ("off", "on", "")
    assert isinstance(out1["search_proxy_note"], str)
    assert "browser_slots" in out1 and "greysearch_runs" in out1
    out2 = gm.dispatch("greysearch_health", {})
    assert out2["searx_space_instances"] == ["https://probe.test/1"]
    assert out2["instance_probe_cache"]["replayed"] is True
    assert out2["instance_probe_cache"]["age_s"] >= 0
    assert out2["search_proxy"] == out1["search_proxy"]
    assert out2["search_proxy_note"] == out1["search_proxy_note"]
    assert probe_count == [3]


def test_health_probe_error_shape_unaffected(monkeypatch, _reset_cache_env):
    """A probe error replays as today's "error: ..." string value, and a
    second call inside the window replays that string verbatim."""
    monkeypatch.setenv("GREYSEARCH_PROBE_CACHE_S", "600")

    def discover(self, max_instances=3, mode=None):
        raise RuntimeError("registry down")

    monkeypatch.setattr(gm.SearXNGEngineManager,
                        "_discover_public_instances", discover)
    out1 = gm._health_instance_probe(max_instances=3)
    assert isinstance(out1["instances"], str)
    assert out1["instances"].startswith("error: ")
    out2 = gm._health_instance_probe(max_instances=3)
    assert out2["replayed"] is True
    assert out2["instances"] == out1["instances"]


# ---- instance benching (owner lane-resilience order 2026-12-12, task 4) --

import searx_instance_manager as sim


class _HTTPRefuse:
    """An opener shape that refuses like the refused probes do: an
    HTTPError class whose message and headers the probe reads verbatim."""

    def __init__(self, message, headers=None):
        self._message = message
        self._headers = headers

    def __call__(self, url, timeout=None):
        raise URLError(self._message)


def _bench_isolated(monkeypatch, tmp_path):
    sim._bench.clear()
    monkeypatch.setattr(sim, "BENCH_FILE", str(tmp_path / "bench.json"))
    monkeypatch.delenv("GREYSEARCH_INSTANCE_BENCH_S", raising=False)
    return tmp_path / "bench.json"


def test_botwalled_instance_benched_with_ttl(monkeypatch, tmp_path):
    """The produced contract: a botwall/429 probe verdict benches the host
    for GREYSEARCH_INSTANCE_BENCH_S (default 600); a healthy json-verdict
    host is never benched, and both bare-host and full-URL spellings read
    the same bench key."""
    bench_file = _bench_isolated(monkeypatch, tmp_path)
    monkeypatch.setattr(sim, "_direct_open",
                        _HTTPRefuse("<urlopen error HTTP Error 403: "
                                    "Forbidden>"))
    r = sim.probe("https://wall.test")
    assert r["verdict"] == "botwall"
    assert sim.is_benched("https://wall.test") is True
    assert sim.is_benched("wall.test") is True
    rec = sim._bench["wall.test"]
    assert rec[1] == "botwall"
    assert rec[0] >= time.time() + (sim.BENCH_S - 1.0)
    # the bench persisted so another process's ladder honors it too
    persisted = json.loads(bench_file.read_text())["wall.test"]
    assert persisted["reason"] == "botwall"

    monkeypatch.setattr(sim, "_direct_open", _OKProbeOpener())
    r_json = sim.probe("https://json.test")
    assert r_json["verdict"] == "json"
    assert sim.is_benched("https://json.test") is False
    assert "json.test" not in sim.bench_map()


def test_429_bench_honors_retry_after(monkeypatch, tmp_path):
    """A 429 that carries Retry-After benches the host to it (never short
    of BENCH_S, and the probe record keeps the honest seconds), and the
    bench map's health surface shows reason + remaining TTL."""
    _bench_isolated(monkeypatch, tmp_path)
    # the floor: with BENCH_S above the Retry-After the bench never rides
    # below it
    monkeypatch.setattr(sim, "BENCH_S", 1000.0)

    class _RA:
        def get(self, name, default=""):
            return {"Retry-After": "900"}.get(name, default)

    class _Err(Exception):
        headers = _RA()

        def __str__(self):
            return "<urlopen error HTTP Error 429: Too Many Requests>"

    monkeypatch.setattr(sim, "_direct_open",
                        lambda url, timeout=None: (_ for _ in ()).throw(
                            _Err()))
    r = sim.probe("https://limited.test")
    assert r["verdict"] == "429" and r["retry_after_s"] == 900.0
    entry = sim._bench["limited.test"]
    assert entry[1] == "429"
    wait = entry[0] - time.time()
    assert 1000.0 - 1.0 <= wait <= 1000.0 + 2.0, (entry, wait)
    bm = sim.bench_map()
    assert bm["limited.test"]["reason"] == "429"
    assert 990 <= bm["limited.test"]["s_left"] <= 1001


class _OKProbeOpener:
    """A json-answering opener for one probe hop."""

    def __call__(self, url, timeout=None):
        import io
        payload = json.dumps({"results": [{"url": "https://x.test"}
                                         for _ in range(3)]}).encode()
        return io.BytesIO(payload)


def test_bench_ttl_expiry_and_zero_kill_switch(monkeypatch, tmp_path):
    """An expired bench reads as absent everywhere (and is pruned), and
    BENCH_S <= 0 is the kill switch: probes stop benching (returns False)
    and is_benched stays False."""
    bench_file = _bench_isolated(monkeypatch, tmp_path)
    monkeypatch.setattr(sim, "BENCH_S", 0.0)
    monkeypatch.setattr(sim, "_direct_open",
                        _HTTPRefuse("<urlopen error HTTP Error 403: "
                                    "Forbidden>"))
    sim.probe("https://killed.test")
    assert sim.is_benched("https://killed.test") is False
    assert not bench_file.exists() and sim.bench_map() == {}

    monkeypatch.setattr(sim, "BENCH_S", 600.0)
    sim.probe("https://live.test")
    assert sim.is_benched("live.test")
    data = json.loads(bench_file.read_text())
    data["live.test"]["until"] = time.time() - 5.0
    bench_file.write_text(json.dumps(data))
    sim._bench.clear()
    assert sim.is_benched("https://live.test") is False
    assert sim.bench_map() == {}


def test_fresh_round_skips_benched_hosts(monkeypatch, tmp_path):
    """The fresh-instance round stops paying the refusal tax: its probes
    skip hosts the pool maintainer benched, and the skipped hosts ride an
    honest 'benched:' record naming reason and remaining TTL."""
    _bench_isolated(monkeypatch, tmp_path)
    sim._bench["p0.test"] = ((time.time() + sim.BENCH_S), "botwall")
    pool = ["https://p0.test", "https://p1.test", "https://p2.test"]
    mgr, called_urls, probe_urls, seen_caps = _probe_environment(
        monkeypatch, tmp_path, pool, cap=2)
    # the fresh call discovers a WIDER pool: the benched host must land in
    # the fresh set so the skip and its record are testable
    def _wider_discover(max_instances=6, mode=None):
        seen_caps.append(int(max_instances))
        return list(pool[1:]) if len(seen_caps) == 1 else list(pool)

    monkeypatch.setattr(mgr, "_discover_public_instances", _wider_discover)
    serve_probe, recorded = _probe_recorder_with_refusal(monkeypatch)
    res = mgr.search(QUERY, max_results=8, search_proxy="off")
    benched_recs = [l for l in res["ladder"]
                    if "fresh-instance round: benched:" in l]
    assert len(benched_recs) == 1, res["ladder"]
    assert "benched: p0.test (botwall," in benched_recs[0]
    fresh = [l for l in res["ladder"]
             if l.startswith("searx.space: fresh-instance round after")]
    assert fresh, res["ladder"]
    # the fresh round probed only the unbenched hosts
    assert all("p0.test" not in u for u in recorded), recorded


def test_preflight_surfaces_the_bench_map(monkeypatch, tmp_path):
    """The run's instance preflight reports the bench on the health
    surface: the structured record carries it and the digest line names
    the hosts with reason and remaining TTL."""
    _bench_isolated(monkeypatch, tmp_path)
    sim._bench["p1.test"] = ((time.time() + sim.BENCH_S), "429")
    bridge, ping_urls, probe_urls, sleeps = _preflight_bridge(monkeypatch,
                                                              tmp_path)
    res = bridge.research_deep(QUERY, max_pages=1, max_total_seconds=60,
                               enable_semantic_judge=False,
                               search_proxy="off")
    pf = res["instance_preflight"]
    assert pf["benched"] == {
        "p1.test": {"until": pf["benched"]["p1.test"]["until"],
                    "reason": "429",
                    "s_left": pf["benched"]["p1.test"]["s_left"]}}
    assert "benched: p1.test (429," in pf["line"], pf["line"]


# ---- bench robustness (owner fix-all-issues order 2026-12-13): the
# 200-empty challenge dropped its Retry-After with the response object
# and the 5xx refusal stayed unbenched; `_bench_persist` was an unlocked
# read-modify-write with no pruning. ----


class _EmptyBodyOpener:
    """A 200 response whose JSON body answers the probe's results read
    with an EMPTY list (the challenge-page shape) and carries the refusal's
    own headers."""

    def __init__(self, headers=None):
        self._body = json.dumps({"results": []}).encode()
        self.headers = headers

    def read(self, *args, **kwargs):
        return self._body


class _FakeClock:
    """A fixed clock the bench writer reads so expiry and rewrite checks
    are deterministic (no wall-time races in the contract assertions)."""

    def time(self):
        return 1234.5

    def strftime(self, fmt, *args, **kwargs):
        return "2026-12-13T00:00:00"


class _OSProxy:
    """Everything the real os module is, with `replace` counted: _bench_persist
    rewrites BENCH_FILE through an atomic replace and the contract says the
    rewrite happens only when a set or an expiry actually changed."""

    def __init__(self, real):
        self._real = real
        self.replaces: List[str] = []

    def replace(self, src, dst):
        self.replaces.append(str(src))
        return self._real.replace(src, dst)

    def __getattr__(self, name):
        return getattr(self._real, name)


def test_200_challenge_probe_captures_retry_after(monkeypatch, tmp_path):
    """A 200-with-empty-JSON challenge benches as the botwall shape, and the
    Retry-After it carried is captured now: the probe record keeps the honest
    seconds and the bench rides max(Retry-After, BENCH_S) (owner fix-all-
    issues order 2026-12-13: the headers went down with the response object,
    so a server-given cooldown was never honored on a 200 challenge)."""
    _bench_isolated(monkeypatch, tmp_path)
    monkeypatch.setattr(sim, "BENCH_S", 600.0)

    class _RA:
        def get(self, name, default=""):
            return {"Retry-After": "900"}.get(name, default)

    monkeypatch.setattr(
        sim, "_direct_open",
        lambda url, timeout=None: _EmptyBodyOpener(_RA()))
    r = sim.probe("https://challenge.test")
    assert r["verdict"] == "botwall"
    assert r["retry_after_s"] == 900.0
    entry = sim._bench["challenge.test"]
    assert entry[1] == "botwall"
    wait = entry[0] - time.time()
    assert 900.0 - 1.0 <= wait <= 900.0 + 2.0, (entry, wait)
    assert sim.is_benched("https://challenge.test") is True


class _RetryAfterError(Exception):
    """One opener refusal whose message and headers the probe reads
    verbatim (the HTTPError shape the 5xx refusal arm sees)."""

    def __init__(self, retry_after):
        self.headers = _RAHolder(retry_after)

    def __str__(self):
        return ("<urlopen error HTTP Error 503: Service Unavailable>")


class _RAHolder:
    def __init__(self, seconds):
        self._seconds = seconds

    def get(self, name, default=""):
        return {"Retry-After": str(self._seconds)}.get(name, default)


def test_5xx_refusal_bench_honors_retry_after(monkeypatch, tmp_path):
    """A 503 refusal stays the honest 'dead' verdict, but the Retry-After
    it carried benches the host for at least max(Retry-After, BENCH_S)
    (owner fix-all-issues order 2026-12-13: the dead arm dropped the header
    and left the host unbenched). Both directions, then the kill switch:
    a small Retry-After never shortens the bench below BENCH_S, a large one
    extends past the floor, and BENCH_S <= 0 benches nothing. Each round
    isolates its own bench file: a real-TTL bench outlives the round in
    the map and the next round's file read must not see it."""
    _bench_isolated(monkeypatch, tmp_path / "ra-extends")

    def _refuse(seconds):
        return (_ for _ in ()).throw(_RetryAfterError(seconds))

    monkeypatch.setattr(sim, "BENCH_S", 100.0)
    monkeypatch.setattr(sim, "_direct_open", lambda url, timeout=None:
                        _refuse(900))
    r = sim.probe("https://cooldown.test")
    assert r["verdict"] == "dead"
    assert r["retry_after_s"] == 900.0
    entry = sim._bench["cooldown.test"]
    assert entry[1] == "dead"
    wait = entry[0] - time.time()
    assert 900.0 - 1.0 <= wait <= 900.0 + 2.0, (entry, wait)

    # the floor: a small Retry-After never shortens the bench below BENCH_S
    _bench_isolated(monkeypatch, tmp_path / "floor")
    monkeypatch.setattr(sim, "BENCH_S", 600.0)
    monkeypatch.setattr(sim, "_direct_open", lambda url, timeout=None:
                        _refuse(450))
    r = sim.probe("https://cooldown-floor.test")
    assert r["verdict"] == "dead"
    assert r["retry_after_s"] == 450.0
    entry = sim._bench["cooldown-floor.test"]
    wait = entry[0] - time.time()
    assert 600.0 - 1.0 <= wait <= 600.0 + 2.0, (entry, wait)
    assert sim.bench_map()["cooldown-floor.test"]["reason"] == "dead"

    # the kill switch: BENCH_S <= 0 benches nothing, either shape
    _bench_isolated(monkeypatch, tmp_path / "killed")
    monkeypatch.setattr(sim, "BENCH_S", 0.0)
    monkeypatch.setattr(sim, "_direct_open", lambda url, timeout=None:
                        _refuse(900))
    sim.probe("https://cooldown-killed.test")
    assert sim.is_benched("cooldown-killed.test") is False
    assert sim.bench_map() == {}


def test_bench_persist_locks_prunes_and_skips_unchanged_rewrites(
        monkeypatch, tmp_path):
    """_bench_persist is the one writer of BENCH_FILE: the read-modify-write
    runs under the module lock, every write prunes expired entries, and the
    full-file rewrite happens only when a set or an expiry actually changed
    (owner fix-all-issues order 2026-12-13: the unlocked write let
    concurrent probing lanes lose each other's benches, and the file grew
    without bound)."""
    bench_file = _bench_isolated(monkeypatch, tmp_path)
    # the writer gate itself: one module lock, held across the whole
    # read-modify-write inside _bench_persist
    assert isinstance(sim._BENCH_LOCK, type(threading.Lock()))
    monkeypatch.setattr(sim, "time", _FakeClock())
    _os = _OSProxy(sim.os)
    monkeypatch.setattr(sim, "os", _os)

    bench_file.parent.mkdir(parents=True, exist_ok=True)
    bench_file.write_text(json.dumps({
        "stale.test": {"until": 1100.0, "reason": "botwall",
                       "set": "2026-12-12T00:00:00"},
        "live.test": {"until": 9999.0, "reason": "429",
                      "set": "2026-12-12T00:00:00"},
    }))

    # one set: atomic replace, the expired entry pruned with it
    sim._bench_persist("fresh.test", 5000.0, "botwall")
    data = json.loads(bench_file.read_text())
    assert set(data) == {"fresh.test", "live.test"}, data
    assert data["fresh.test"]["reason"] == "botwall"
    assert data["live.test"]["reason"] == "429"
    assert len(_os.replaces) == 1, _os.replaces

    # re-persisting the identical record is no rewrite at all
    _os.replaces.clear()
    sim._bench_persist("fresh.test", 5000.0, "botwall")
    assert _os.replaces == [], _os.replaces

    # a changed record rides exactly one more atomic replace
    sim._bench_persist("fresh.test", 6000.0, "429")
    data = json.loads(bench_file.read_text())
    assert data["fresh.test"] == {"until": 6000.0, "reason": "429",
                                  "set": "2026-12-13T00:00:00"}
    assert len(_os.replaces) == 1, _os.replaces
