#!/usr/bin/env python3
"""fetch_proxies.py - fetch-lane proxy providers: load, arm, bench.

Owner deep-researcher integration 2026-12-13: fetches arm the provider file
(GREYSEARCH_FETCH_PROXY_FILE, default ~/.config/greysearch/proxy.env)
automatically on the FETCH transport ladder; searches keep the paid-proxy
MANUAL-ONLY rung exactly as ordered 2026-12-03 and never read this module.

Providers are the HTTP_PROXY/HTTPS_PROXY entries of the file, one provider
per line pair, named by host, in file order. A line pair without
credentials (or a malformed value) is SKIPPED with a recorded reason — a
half-armed ladder is never silent about what it dropped. The honest verdict
rides the loader's second return value ("loaded N provider(s) ..." or
"no providers: <reason>") for the caller to stamp into its ladder lines.

The bench (2nd consecutive failure benches GREYSEARCH_PROXY_BENCH_S,
default 300s; <= 0 kills rotation for the run) rides CALLER-OWNED state —
never a module global, never persisted — the same posture as the wedge
state in research_integration. And no repr anywhere carries credentials:
provider dicts render <redacted> for username/password, so a ladder line
or log that str()s its state can never leak the file's secrets.
"""
from __future__ import annotations

import os
import time
from typing import List, Optional, Tuple
from urllib.parse import urlparse

PROXY_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
FETCH_PROXY_FILE_ENV = "GREYSEARCH_FETCH_PROXY_FILE"
DEFAULT_PROXY_FILE = "~/.config/greysearch/proxy.env"
BENCH_S_DEFAULT = 300.0
# Owner lane-resilience order 2026-12-12: the second consecutive failure is
# the bench rung (same as the instance bench), not the first.
BENCH_FAILS = 2


class ProxyProvider(dict):
    """One fetch-proxy provider, dict-shaped for the ladder
    (name/server/username/password/order) with attribute access so ladder
    code can write p.server or p["server"]. repr NEVER carries credentials
    (owner deep-researcher order 2026-12-13): strings and ladder lines that
    render the provider show <redacted>, never the file's secrets."""

    def __getattr__(self, key):
        try:
            return self[key]
        except KeyError:
            raise AttributeError(key)

    def __repr__(self):
        d = dict(self)
        d["username"] = "<redacted>"
        d["password"] = "<redacted>"
        args = ", ".join(f"{k}={v!r}" for k, v in d.items())
        return f"ProxyProvider({args})"


def new_state(providers: Optional[List[dict]] = None) -> dict:
    """The caller-owned arm/bench state: consecutive-failure counts, the
    bench map, the last arm's honest reason line, and the loaded providers.
    Lives with the caller's run — never module-global, never persisted."""
    return {"providers": list(providers or []),
            "fails": {}, "benched": {}, "reason": ""}


def _home_short(path: str) -> str:
    """Render a path honestly with a leading ~ when it sits under HOME, so
    ladder lines show ~/<file> instead of a bare operator home."""
    home = os.path.expanduser("~")
    if path == home or path.startswith(home + os.sep):
        return "~" + path[len(home):]
    return path


def _proxy_file(path: Optional[str]) -> str:
    """The file to read: the caller's path, else the env-named file, else
    the ~/.config/greysearch/proxy.env default."""
    if path:
        return os.path.expanduser(path)
    return os.path.expanduser(
        os.environ.get(FETCH_PROXY_FILE_ENV) or DEFAULT_PROXY_FILE)


def _env_float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def bench_s() -> float:
    """The bench window: GREYSEARCH_PROXY_BENCH_S (default 300). Junk falls
    back to the default; <= 0 is the caller's kill switch, never junk."""
    return _env_float("GREYSEARCH_PROXY_BENCH_S", BENCH_S_DEFAULT)


def _parse_entry(value: str) -> Tuple[Optional[dict], Optional[str]]:
    """One proxy URL -> ({host, scheme, port, username, password}, None) or
    (None, honest skip reason). Credentials are required: a credless or
    malformed value can name a proxy but could never authenticate, and the
    honesty rule says SAY so, never silently drop."""

    def _skip(reason: str):
        return None, reason

    if not value or value.strip().lower() in ("off", "direct"):
        return _skip("empty value")
    if "://" not in value:
        return _skip("malformed (no scheme)")
    parts = urlparse(value)
    host = parts.hostname
    if not host:
        return _skip("malformed (no host)")
    if parts.scheme.lower() not in ("http", "https", "socks5", "socks5h"):
        return _skip(f"unsupported scheme ({parts.scheme})")
    if not parts.username or not parts.password:
        return _skip("no credentials")
    return {"name": host.lower(),
            "scheme": parts.scheme.lower(),
            "port": parts.port,
            "username": parts.username,
            "password": parts.password}, None


def _server(info: dict) -> str:
    """The credential-free endpoint URL the ladder hands to the transports
    (curl_cffi proxies / patchright proxy.server)."""
    base = f"{info['scheme']}://{info['name']}"
    return f"{base}:{info['port']}" if info.get("port") else base


def load_providers(path: Optional[str] = None) -> Tuple[List[dict], str]:
    """Parse the provider file in file order into ordered providers (one
    per host; a later line for the same host upserts it, so an
    HTTP_PROXY+HTTPS_PROXY pair stays ONE provider) plus the honesty line.
    Missing/empty file or credless lines are recorded reasons, never a
    crash — the ladder arms the empty side honestly instead."""
    file_path = _proxy_file(path)
    shown = _home_short(file_path)
    try:
        lines = open(file_path, encoding="utf-8").read().splitlines()
    except OSError as e:
        if isinstance(e, FileNotFoundError):
            return ([], f"no providers: proxy file missing ({shown})")
        return ([], f"no providers: proxy file unreadable ({shown}: {e})")

    by_host: dict = {}
    order: List[dict] = []
    skips: List[str] = []
    seen_proxy_lines = 0
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        if key.upper() not in PROXY_KEYS:
            continue
        seen_proxy_lines += 1
        info, skip = _parse_entry(value.strip().strip('"').strip("'"))
        if info is None:
            skips.append(skip or "skipped")
            continue
        name = info["name"]
        if name not in by_host:
            order.append(name)
        # the later line for the same host wins its server/credentials, so
        # the HTTPS_PROXY entry of a pair drives the armed endpoint
        by_host[name] = {"name": name,
                         "server": _server(info),
                         "username": info["username"],
                         "password": info["password"]}

    providers = []
    for i, name in enumerate(order, start=1):
        p = ProxyProvider(by_host[name])
        p["order"] = i
        providers.append(p)

    names = ", ".join(order)
    if providers:
        honesty = (f"loaded {len(providers)} provider"
                   f"{'s' if len(providers) != 1 else ''} ({names}) "
                   f"from {shown}")
    elif seen_proxy_lines:
        honesty = (f"no providers: no credentialed HTTP_PROXY/HTTPS_PROXY "
                   f"entry in {shown}")
    else:
        honesty = f"no providers: no HTTP_PROXY/HTTPS_PROXY entries in {shown}"
    if skips:
        honesty += f"; skipped {len(skips)} line(s) ({skips[0]})"
    return providers, honesty


def is_benched(state: dict, name: str, now: Optional[float] = None) -> bool:
    """The provider's bench status on the caller state: benched and
    unexpired -> True; expired -> pruned and False; kill switch
    (GREYSEARCH_PROXY_BENCH_S <= 0) -> never benched (rotation is dead, and
    a dead bench cannot pretend otherwise)."""
    if bench_s() <= 0:
        return False
    benched = state.setdefault("benched", {})
    entry = benched.get(name)
    if not entry:
        return False
    if entry["until"] <= (now if now is not None else time.time()):
        benched.pop(name, None)  # pruned, not merely read stale
        return False
    return True


def note_result(state: dict, provider_name: str, ok: bool) -> None:
    """Record one fetch result for the provider on the caller state. A
    success clears the failure debt; the SECOND consecutive failure benches
    the provider for the bench window (the bench rung resets the debt —
    when the bench expires the provider earns a fresh pair of failures
    before it benches again). A name never loaded is a no-op: the ladder
    never benches a provider it cannot arm."""
    providers = state.setdefault("providers", [])
    fails = state.setdefault("fails", {})
    if provider_name not in {p["name"] if isinstance(p, dict) else
                             getattr(p, "name", None) for p in providers}:
        return
    if ok:
        fails[provider_name] = 0
        return
    fails[provider_name] = fails.get(provider_name, 0) + 1
    if fails[provider_name] < BENCH_FAILS or bench_s() <= 0:
        return
    state.setdefault("benched", {})[
        provider_name] = {"until": time.time() + bench_s(),
                          "reason": "consecutive failures"}
    fails[provider_name] = 0


def _armed_reason(state: dict, armed: List[dict]) -> str:
    """The honest arm line for the ladder: armed/total counts, the benched
    names (benches are recorded in ladder lines, never silent), and the
    kill switch's flat refusal when rotation is dead."""
    providers = list(state.get("providers") or [])
    benched = state.get("benched") or {}
    names = ", ".join(p["name"] for p in armed)
    if bench_s() <= 0:
        return (f"proxy rotation killed: GREYSEARCH_PROXY_BENCH_S<=0 "
                f"(0 of {len(providers)} armed)")
    if not providers:
        return "proxy arm absent: no providers loaded"
    if not armed:
        return (f"proxy rotation benched: all {len(providers)} providers "
                f"({', '.join(benched)})")
    line = (f"proxy rotation armed: {len(armed)} of {len(providers)} "
            f"providers ({names})")
    if benched:
        line += (f" (benched: {', '.join(benched)})")
    return line


def arm(state: dict) -> List[dict]:
    """The bench-aware rotation list: the providers in load order with the
    benched ones out, for the fetch ladder's proxy arms. The honest arm
    line lands in state["reason"] for the caller to stamp — an empty list
    always says why (no file, all benched, or the <= 0 kill switch)."""
    providers = list(state.get("providers") or [])
    state.setdefault("fails", {})
    state.setdefault("benched", {})
    if bench_s() <= 0:
        armed = []  # the kill switch: rotation is dead for the whole run
    else:
        armed = [p for p in providers
                 if not is_benched(state, p["name"])]
    state["reason"] = _armed_reason(state, armed)
    return armed
