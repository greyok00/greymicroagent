"""Search-result cache tests: a met-floor search serves identical repeats
from memory inside the TTL without re-running lanes; unmet-floor results,
TTL 0 and expired entries all re-run lanes; the store never grows past its
cap. Lanes are stubbed; nothing here touches the network."""
import time

import pytest

import searxng_integrated as si
import test_continue_floor as cf


def _cache_on(monkeypatch, ttl="600", target="5"):
    si._SEARCH_CACHE.clear()
    monkeypatch.setenv("GREYSEARCH_SEARCH_CACHE_TTL_S", ttl)
    monkeypatch.setenv("GREYSEARCH_RELEVANT_TARGET", target)
    cf._patch_proxy(monkeypatch)


def test_met_floor_repeat_served_from_cache(monkeypatch):
    _cache_on(monkeypatch)
    calls = []
    mgr = cf._floor_mgr(monkeypatch, cf._rows("a", 10, "engine-a"), True)
    _orig = mgr._fullset_first

    def counting(*a, **k):
        calls.append(a[0])
        return _orig(*a, **k)
    monkeypatch.setattr(mgr, "_fullset_first", counting)
    monkeypatch.setattr(si, "_local_alive", lambda u, timeout=15.0: True)
    first = mgr.search(cf._QUERY, max_results=10, max_seconds=30)
    assert first["results"] and not first.get("cached")
    assert calls == [cf._QUERY]
    second = mgr.search(cf._QUERY, max_results=10, max_seconds=30)
    assert calls == [cf._QUERY]
    assert second.get("cached") is True
    assert any(l.startswith("search cache: HIT") for l in second["ladder"])
    assert ([r["url"] for r in second["results"]]
            == [r["url"] for r in first["results"]])
    assert second["engines_tried"] == first["engines_tried"]
    assert second["relevant_count"] == first["relevant_count"]


def test_different_key_never_hits(monkeypatch):
    _cache_on(monkeypatch)
    mgr = cf._floor_mgr(monkeypatch, cf._rows("a", 10, "engine-a"), True)
    monkeypatch.setattr(si, "_local_alive", lambda u, timeout=15.0: True)
    mgr.search(cf._QUERY, max_results=10, max_seconds=30)
    other = mgr.search(cf._QUERY + " x", max_results=10, max_seconds=30)
    assert not other.get("cached")


def test_unmet_floor_never_caches(monkeypatch):
    _cache_on(monkeypatch, target="40")
    mgr = cf._floor_mgr(monkeypatch, cf._rows("a", 10, "engine-a"), True)
    monkeypatch.setattr(si, "_local_alive", lambda u, timeout=15.0: True)
    res = mgr.search(cf._QUERY, max_results=10, max_seconds=0.0)
    assert res["relevant_count"] < res["relevant_target"]
    assert not si._SEARCH_CACHE


def test_ttl_zero_and_expiry_re_run_lanes(monkeypatch):
    _cache_on(monkeypatch)
    mgr = cf._floor_mgr(monkeypatch, cf._rows("a", 10, "engine-a"), True)
    _orig = mgr._fullset_first
    calls = []

    def counting(*a, **k):
        calls.append(a[0])
        return _orig(*a, **k)
    monkeypatch.setattr(mgr, "_fullset_first", counting)
    monkeypatch.setattr(si, "_local_alive", lambda u, timeout=15.0: True)
    mgr.search(cf._QUERY, max_results=10, max_seconds=30)
    assert len(si._SEARCH_CACHE) == 1
    key = next(iter(si._SEARCH_CACHE))
    ts, rows = si._SEARCH_CACHE[key]
    si._SEARCH_CACHE[key] = (time.time() - 900, rows)
    monkeypatch.setenv("GREYSEARCH_SEARCH_CACHE_TTL_S", "600")
    mgr.search(cf._QUERY, max_results=10, max_seconds=30)
    assert calls == [cf._QUERY, cf._QUERY]
    assert len(si._SEARCH_CACHE) == 1
    _cache_on(monkeypatch, ttl="0")
    mgr = cf._floor_mgr(monkeypatch, cf._rows("b", 10, "engine-b"), True)
    monkeypatch.setattr(si, "_local_alive", lambda u, timeout=15.0: True)
    mgr.search(cf._QUERY, max_results=10, max_seconds=30)
    assert not si._SEARCH_CACHE


def test_store_cap_drops_oldest(monkeypatch):
    _cache_on(monkeypatch)
    for i in range(si._SEARCH_CACHE_MAX + 5):
        si._SEARCH_CACHE[f"junk{i}"] = (time.time(), {"results": []})
    mgr = cf._floor_mgr(monkeypatch, cf._rows("a", 10, "engine-a"), True)
    monkeypatch.setattr(si, "_local_alive", lambda u, timeout=15.0: True)
    mgr.search(cf._QUERY, max_results=10, max_seconds=30)
    assert len(si._SEARCH_CACHE) <= si._SEARCH_CACHE_MAX
    assert "junk0" not in si._SEARCH_CACHE
