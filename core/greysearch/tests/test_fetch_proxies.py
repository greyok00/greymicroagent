"""Fetch-proxy provider tests: load_providers reads the GREYSEARCH_FETCH_PROXY_FILE
provider file (default ~/.config/greysearch/proxy.env) into ordered dict
providers, arm/nota_result/is_benched run the bench on the CALLER-OWNED state
(the 2nd consecutive failure benches for GREYSEARCH_PROXY_BENCH_S, <=0 kills
rotation for the run), and no repr anywhere carries credentials. No network:
every case rides fixture files and state dicts. Owner deep-researcher
integration 2026-12-13: fetches may auto-proxy; searches stay MANUAL-ONLY
(2026-12-03) and never read this module."""
import time

import pytest

import fetch_proxies as fp

_GOOD_URL = "http://user-a:pw-a@p1.test:9123"
_GOOD_URL2 = "http://user-b:pw-b@p2.test:8080"


def _write(path, text):
    path.write_text(text, encoding="utf-8")
    return str(path)


# ---- the loader: provider file -> ordered providers + honesty string ------

def test_missing_file_is_honest_empty(monkeypatch, tmp_path):
    """A missing (and an entry-free) provider file loads NO provider and the
    honesty string says why; arm reports the absent arm instead of crashing
    or pretending (the deep-researcher honesty rule 2026-12-13)."""
    path = tmp_path / "absent.env"
    providers, honesty = fp.load_providers(str(path))
    assert providers == []
    assert honesty.startswith("no providers: proxy file missing")
    assert "absent.env" in honesty
    # an entry-free file is a parse fact, not a crash either
    empty = _write(tmp_path / "empty.env", "GREYSEARCH_UNRELATED=yes\n")
    providers, honesty = fp.load_providers(empty)
    assert providers == []
    assert honesty.startswith("no providers: no HTTP_PROXY/HTTPS_PROXY")
    # and the arm of an empty state is empty with its own honest line
    state = fp.new_state(providers)
    assert fp.arm(state) == []
    assert "no providers" in state["reason"] or "no proxy" in state["reason"]


def test_default_path_constant_and_env_override(monkeypatch, tmp_path):
    """The default file is ~/.config/greysearch/proxy.env behind the
    GREYSEARCH_FETCH_PROXY_FILE env knob: load_providers(None) reads the
    env-named file when set, else the default path."""
    assert fp.FETCH_PROXY_FILE_ENV == "GREYSEARCH_FETCH_PROXY_FILE"
    assert fp.DEFAULT_PROXY_FILE == "~/.config/greysearch/proxy.env"
    path = _write(tmp_path / "envchosen.env",
                  f"HTTP_PROXY={_GOOD_URL}\n")
    monkeypatch.setenv(fp.FETCH_PROXY_FILE_ENV, path)
    providers, honesty = fp.load_providers(None)
    assert [p["name"] for p in providers] == ["p1.test"]
    assert "envchosen.env" in honesty
    monkeypatch.delenv(fp.FETCH_PROXY_FILE_ENV, raising=False)


def test_https_http_pair_is_one_provider_in_file_order(monkeypatch, tmp_path):
    """HTTP_PROXY + HTTPS_PROXY for one host are ONE provider (the line
    pair), named by host; a second distinct host keeps file order as its
    rotation order; the honesty string lists the names loaded."""
    path = _write(tmp_path / "two.env",
                  f"HTTP_PROXY={_GOOD_URL}\n"
                  f"HTTPS_PROXY=https://user-a:pw-a@p1.test:9123\n"
                  f"HTTP_PROXY={_GOOD_URL2}\n")
    providers, honesty = fp.load_providers(path)
    assert [p["name"] for p in providers] == ["p1.test", "p2.test"]
    assert [p["order"] for p in providers] == [1, 2]
    p1 = providers[0]
    assert p1["server"] == "https://p1.test:9123"  # the HTTPS entry wins
    assert p1["username"] == "user-a" and p1["password"] == "pw-a"
    p2 = providers[1]
    assert p2["server"] == "http://p2.test:8080"
    assert "loaded 2 providers (p1.test, p2.test)" in honesty
    assert "two.env" in honesty


def test_credless_or_malformed_line_skipped_honestly(tmp_path):
    """A provider line without credentials (or a malformed one) is SKIPPED
    with a recorded reason, never a crash and never a silent drop: the
    usable pair still loads and the honesty string carries the skip."""
    path = _write(tmp_path / "mixed.env",
                  f"HARDCODED_UNRELATED=x\n"
                  f"HTTP_PROXY=http://bare.test:9\n"
                  f"HTTPS_PROXY={_GOOD_URL}\n")
    providers, honesty = fp.load_providers(path)
    assert [p["name"] for p in providers] == ["p1.test"]
    assert honesty.startswith("loaded 1 provider (p1.test)")
    assert "skipped 1" in honesty

    # a malformed value (no scheme) skips the same way
    bad = _write(tmp_path / "bad.env", "HTTP_PROXY=p1.test plain host\n")
    providers, honesty = fp.load_providers(bad)
    assert providers == []
    assert honesty.startswith("no providers:")
    assert "skipped 1" in honesty


# ---- the arm: bench-aware ordered rotation list ---------------------------

def _armed_pair(path):
    providers, _ = fp.load_providers(str(path))
    return providers


def test_arm_returns_providers_in_order(tmp_path):
    """A fresh caller-owned state arms every provider in load order; the
    state's reason line names the armed count so the ladder can stamp it."""
    path = _write(tmp_path / "arm.env",
                  f"HTTP_PROXY={_GOOD_URL}\nHTTP_PROXY={_GOOD_URL2}\n")
    state = fp.new_state(_armed_pair(path))
    armed = fp.arm(state)
    assert [p["name"] for p in armed] == ["p1.test", "p2.test"]
    assert state["reason"] and "2 of 2" in state["reason"]


def test_second_consecutive_failure_benches_default_300(tmp_path):
    """The FIRST failure only counts (still armed); the SECOND consecutive
    failure benches the provider for GREYSEARCH_PROXY_BENCH_S (default 300):
    arm drops it, is_benched answers True, and the reason line names the
    bench so a ladder line can stamp it. A success clears the debt."""
    path = _write(tmp_path / "bench.env",
                  f"HTTP_PROXY={_GOOD_URL}\nHTTP_PROXY={_GOOD_URL2}\n")
    state = fp.new_state(_armed_pair(path))
    fp.note_result(state, "p1.test", False)
    assert [p["name"] for p in fp.arm(state)] == ["p1.test", "p2.test"]
    fp.note_result(state, "p1.test", False)
    assert [p["name"] for p in fp.arm(state)] == ["p2.test"]
    assert fp.is_benched(state, "p1.test") is True
    until = state["benched"]["p1.test"]["until"]
    assert 298.0 <= until - time.time() <= 301.0, until - time.time()
    assert state["benched"]["p1.test"]["reason"]
    assert "p1.test" in state["reason"]
    # the peer provider never felt the bench
    assert fp.is_benched(state, "p2.test") is False
    # a success clears a single-failure debt: two more singles never bench
    state2 = fp.new_state(_armed_pair(path))
    fp.note_result(state2, "p1.test", False)
    fp.note_result(state2, "p1.test", True)
    fp.note_result(state2, "p1.test", False)
    assert fp.is_benched(state2, "p1.test") is False


def test_bench_expiry_rearms_and_prunes(tmp_path):
    """An expired bench reads as absent everywhere and is pruned from the
    caller state: is_benched False, arm re-arms the provider in order."""
    path = _write(tmp_path / "expiry.env", f"HTTP_PROXY={_GOOD_URL}\n")
    state = fp.new_state(_armed_pair(path))
    fp.note_result(state, "p1.test", False)
    fp.note_result(state, "p1.test", False)
    assert fp.is_benched(state, "p1.test") is True
    state["benched"]["p1.test"]["until"] = time.time() - 5.0
    assert fp.is_benched(state, "p1.test") is False
    assert "p1.test" not in state["benched"]  # pruned, not just read stale
    assert [p["name"] for p in fp.arm(state)] == ["p1.test"]
    # an explicit `now` rides the same judgment
    state["benched"]["p1.test"] = {"until": 4102444800.0,
                                   "reason": "consecutive failures"}
    assert fp.is_benched(state, "p1.test", now=4102440000.0) is True
    assert fp.is_benched(state, "p1.test", now=4102444900.0) is False


def test_bench_kill_switch_zero_or_negative_bench_s(tmp_path, monkeypatch):
    """GREYSEARCH_PROXY_BENCH_S <= 0 KILLS rotation for the run: arm returns
    the empty list with an honest reason, nothing benches (is_benched stays
    False even after two failures), and one caller's benching never leaks
    into a fresh caller's state (bench state is caller-owned, never a
    module global)."""
    path = _write(tmp_path / "killed.env",
                  f"HTTP_PROXY={_GOOD_URL}\nHTTP_PROXY={_GOOD_URL2}\n")
    providers = _armed_pair(path)
    for raw in ("0", "-1"):
        monkeypatch.setenv("GREYSEARCH_PROXY_BENCH_S", raw)
        state = fp.new_state(providers)
        assert fp.arm(state) == []
        assert "killed" in state["reason"], state["reason"]
        fp.note_result(state, "p1.test", False)
        fp.note_result(state, "p1.test", False)
        assert fp.is_benched(state, "p1.test") is False
        assert state["benched"] == {}
    # a caller that benched under a live window leaves a fresh caller clean
    monkeypatch.setenv("GREYSEARCH_PROXY_BENCH_S", "300")
    owner_state = fp.new_state(providers)
    fp.note_result(owner_state, "p1.test", False)
    fp.note_result(owner_state, "p1.test", False)
    fresh_state = fp.new_state(providers)
    assert fp.is_benched(fresh_state, "p1.test") is False
    assert [p["name"] for p in fp.arm(fresh_state)] == ["p1.test", "p2.test"]
    # no module-global bench store ever appears: the state lives with the caller
    assert not hasattr(fp, "BENCH_FILE") and not hasattr(fp, "_BENCH")


def test_junk_bench_env_falls_back_to_default(tmp_path, monkeypatch):
    """A junk GREYSEARCH_PROXY_BENCH_S is never the kill switch: the
    default 300 applies and the 2nd failure still benches."""
    path = _write(tmp_path / "junk.env", f"HTTP_PROXY={_GOOD_URL}\n")
    state = fp.new_state(_armed_pair(path))
    monkeypatch.setenv("GREYSEARCH_PROXY_BENCH_S", "junk")
    fp.note_result(state, "p1.test", False)
    fp.note_result(state, "p1.test", False)
    assert fp.is_benched(state, "p1.test") is True
    assert 298.0 <= (state["benched"]["p1.test"]["until"]
                     - time.time()) <= 301.0


def test_note_result_unknown_provider_is_a_noop(tmp_path):
    """A result for a provider never loaded (or a stale name) is a no-op:
    no bench debt, no bench entry, no exception."""
    path = _write(tmp_path / "noop.env", f"HTTP_PROXY={_GOOD_URL}\n")
    state = fp.new_state(_armed_pair(path))
    fp.note_result(state, "ghost.test", False)
    fp.note_result(state, "ghost.test", False)
    fp.note_result(state, "ghost.test", True)
    assert state["benched"] == {} and state["fails"] == {}


# ---- credentials never render ---------------------------------------------

def test_repr_and_str_never_carry_credentials(monkeypatch, tmp_path):
    """The security pin: reprs and strs of providers (and of a bench state
    holding them) render <redacted> for username/password and NEVER carry
    the fixture credential bytes."""
    path = _write(tmp_path / "redaction.env",
                  f"HTTP_PROXY=http://secretuser:secretpw99@p1.test:9123\n")
    providers, _ = fp.load_providers(path)
    state = fp.new_state(providers)
    fp.note_result(state, "p1.test", False)
    fp.note_result(state, "p1.test", False)
    rendered = " ".join((repr(providers), str(providers), repr(state),
                         str(state)))
    assert "secretpw99" not in rendered and "secretuser" not in rendered
    assert "<redacted>" in repr(providers[0])
    # the data is still there for the ladder that arms the transport
    assert providers[0]["username"] == "secretuser"
    assert providers[0]["password"] == "secretpw99"
