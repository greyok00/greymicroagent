from __future__ import annotations

import os
import re
import subprocess
import time
import urllib.request
from pathlib import Path

# Repo root: two levels above this file's parent, so [repo]/build/src/server.py
# resolves to [repo]. State files live under [repo]/state.
ROOT = Path(__file__).resolve().parents[2]
STATE = ROOT / "state"
STATE.mkdir(exist_ok=True)

# The default server is the vendored copy under vendor/greymicroagent-server,
# with its llama/ggml libraries patched to resolve $ORIGIN. The launcher
# allocates a model port in 7640-7647 and exports GREYAGENT_MODEL_PORT and
# GREYAGENT_LANE_PORT. Defaults here keep a direct, un-slotted boot working.
#
# 2026-12-11: GPU support is preferred when it can work. A server with a
# CUDA backend beside it is selected only when the device reports free
# memory; otherwise the vendored server is the fallback. The
# GREYAGENT_SERVER environment variable overrides the choice.
def _cuda_server() -> str | None:
    env = (os.environ.get("GREYAGENT_SERVER")
           or os.environ.get("GREYMICROAGENT_SERVER"))
    if env and os.path.exists(env):
        return env
    candidates = (
        Path.home() / "llama.cpp" / "build" / "bin" / "llama-server",
        ROOT / "vendor" / "llamacpp" / "greyagent-server",
    )
    for cand in candidates:
        lib_dir = cand.parent
        has_cuda = ((lib_dir / "libggml-cuda.so").exists()
                    or (lib_dir / "libggml-cuda.so.0").exists())
        if cand.exists() and has_cuda:
            return str(cand)
    return None


_CUDA_SERVER = _cuda_server()
LLAMA_SERVER = _CUDA_SERVER or str(
    ROOT / "vendor" / "greymicroagent-server" / "greymicroagent-server")
LLAMA_LIB_DIR = str(Path(LLAMA_SERVER).parent)
LANE_PORT = int(os.environ.get("GREYAGENT_LANE_PORT", "7641"))
# The default model is the 2B text model. The optional vision model is not
# shipped because its vision graph does not load in this engine build.
# GREYMICROAGENT_MODEL_PATH can select any GGUF this engine loads.
MODEL_PATH = os.environ.get(
    "GREYMICROAGENT_MODEL_PATH",
    str(Path.home() / ".greymicroagent" / "models"
        / "qwen3.5-2b-abliterated.gguf"),
)
# The model's own ChatML template has no thinking control and no tools
# section. The tracked Qwen3 template renders <tools>/<tool_call> and
# pre-fills an empty think block when thinking is off.
# GREYAGENT_CHAT_TEMPLATE overrides the path; GREYAGENT_THINKING=on skips
# the kwarg.
CHAT_TEMPLATE = os.environ.get(
    "GREYAGENT_CHAT_TEMPLATE",
    str(ROOT / "model" / "qwen3-chat-template.jinja"),
)
PORT = int(os.environ.get("GREYAGENT_MODEL_PORT", "7640"))
HOST = "127.0.0.1"
# Context window, fixed at 65536. Overflow is bounded before it reaches the
# server: the lane distills any single tool result over
# SLIMTOKEN_DISTILL_MAX_CHARS (24000 characters, about 6k tokens) and the
# TUI auto-compacts at reserveTokens (8192).
CTX = int(os.environ.get("GREYAGENT_CTX", "65536"))
FA = os.environ.get("GREYAGENT_FA", "on")  # Flash attention on by default; the KV cache is small on this model.
# 2026-12-11: offload by default when the selected server has a CUDA
# backend and the device reports free memory. The 2B needs about 1.6 GB,
# so 1 GiB free is the floor. GREYAGENT_NGL overrides the automatic
# choice; GREYAGENT_NGL=0 keeps the model on the processor.
def _gpu_free_mib() -> int:
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.free",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5).stdout
        return max(int(x) for x in out.split()) if out.strip() else 0
    except Exception:
        return 0


_env_ngl = os.environ.get("GREYAGENT_NGL", "").strip()
if _env_ngl:
    NGL = int(_env_ngl)
elif _CUDA_SERVER and _gpu_free_mib() >= 1024:
    NGL = 99
else:
    NGL = 0
# Thinking is off by default. This 2B tends to spend the whole reply budget on
# its reasoning stream and return empty content. GREYAGENT_THINKING=on restores
# it.
def physical_cores_default() -> int:
    # Count physical cores: hyperthread siblings decode worse than they count.
    # Fall back to the OS-granted CPU count and never exceed it.
    try:
        cores = set()
        pkg = None
        cid = None
        for line in open("/proc/cpuinfo"):
            if line.startswith("physical id"):
                pkg = int(line.split(":")[1])
            elif line.startswith("core id"):
                cid = int(line.split(":")[1])
                if pkg is not None:
                    cores.add((pkg, cid))
                    pkg = cid = None
        n = len(cores)
    except Exception:
        n = 0
    try:
        logical = len(os.sched_getaffinity(0))
    except Exception:
        logical = os.cpu_count() or 4
    if not (1 <= n <= logical):
        n = max(1, logical)
    return max(1, min(n, logical))


THREADS = int(os.environ.get("GREYMICROAGENT_THREADS", "") or physical_cores_default())
THINKING = os.environ.get("GREYAGENT_THINKING", "off").strip().lower()
# Sampling defaults apply only to requests that carry no sampling params,
# such as lane probes and the doctor. The TUI always sends GREYAGENT_TEMP and
# GREYAGENT_TOP_P, so a param-less caller samples the same way.
TEMP = 0.1
TOP_P = 0.95
TOP_K = 10
# No draft model is loaded. The server keeps a fixed n-gram hash table of
# about 16 MB and drafts the token that followed the same n-gram before. It
# drafts only when a long match exists, so short answers pay nothing while
# long copy, rewrite, and summary output gets drafted ahead.
# GREYMICROAGENT_SPEC=off disables it; GREYMICROAGENT_SPEC=<type> selects
# another --spec-type.
SPEC = os.environ.get("GREYMICROAGENT_SPEC", "ngram-mod").strip().lower()
SPEC_ARGS = ([] if SPEC in ("", "off", "none", "0") else ["--spec-type", SPEC])
# 2026-11-18 runaway guard: ngram spec drafting accelerates self-repeats,
# so loops starve by penalty (env-off with GREYMICROAGENT_REPEAT_PENALTY=off).
_RP = os.environ.get("GREYMICROAGENT_REPEAT_PENALTY", "1.05").strip().lower()
_RPN = os.environ.get("GREYMICROAGENT_REPEAT_LAST_N", "256")
if SPEC == "ngram-mod":
    SPEC_ARGS += ["--spec-ngram-mod-n-match", os.environ.get("GREYMICROAGENT_SPEC_NMATCH", "24"),
                  "--spec-ngram-mod-n-min", os.environ.get("GREYMICROAGENT_SPEC_NMIN", "48"),
                  "--spec-ngram-mod-n-max", os.environ.get("GREYMICROAGENT_SPEC_NMAX", "64")]

_proc = None


def server_url() -> str:
    return "http://%s:%d" % (HOST, PORT)


def is_ready() -> bool:
    try:
        with urllib.request.urlopen(server_url() + "/health", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def start_model(timeout: float = 300.0) -> dict:
    """Boot once with the fixed configuration. No ladder, no tiers, no
    stepping down: a failed boot is a hard error naming what broke
    (one fixed configuration, no tiers)."""
    global _proc
    if is_ready():
        return {"ok": True, "already": True}
    result = _boot_server(CTX, timeout)
    if result.get("ok"):
        return result
    return result


def _boot_server(ctx_size: int, timeout: float) -> dict:
    global _proc
    cmd = [
        LLAMA_SERVER,
        "--model", MODEL_PATH,
        "--host", HOST,
        "--port", str(PORT),
        "--ctx-size", str(ctx_size),
        "--n-gpu-layers", str(NGL),
        "--temp", str(TEMP),
        "--top-p", str(TOP_P),
        "--top-k", str(TOP_K),
                "--threads", str(THREADS),
        "--flash-attn", FA,
        "--parallel", os.environ.get("GREYAGENT_PARALLEL", "1"),
# The batch size is a tunable. 4096 keeps prefill efficient;
# GREYAGENT_UBATCH overrides it.
        "--ubatch-size", os.environ.get("GREYAGENT_UBATCH", "4096"),
        "--cache-type-k", os.environ.get("GREYAGENT_CTYPE", "q4_0"),
        "--cache-type-v", os.environ.get("GREYAGENT_CTYPE", "q4_0"),
        "--metrics",
        "--jinja",
        # 2026-11-19: the template, not the sampler, owns thinking control.
        # Present only when the file exists so a mispackaged tree fails loudly
        # at boot instead of silently falling back to the bare template.
        *(["--chat-template-file", CHAT_TEMPLATE] if os.path.exists(CHAT_TEMPLATE) else []),
        *([] if THINKING == "on" else ["--chat-template-kwargs", '{"enable_thinking": false}']),
        *([] if THINKING == "on" else ["--reasoning", "off"]),
        *SPEC_ARGS,
        *([] if _RP in ("", "off", "none", "0") else ["--repeat-penalty", _RP]),
        *([] if _RP in ("", "off", "none", "0") else ["--repeat-last-n", _RPN]),
        "--alias", "greymicroagent",
    ]
    log = open(STATE / "model-server.log", "ab")
    log.write(("\n=== boot attempt ctx=%d ===\n" % ctx_size).encode())
    log.flush()
    env = dict(os.environ)
    env["LD_LIBRARY_PATH"] = LLAMA_LIB_DIR  # resolve vendored libs from $ORIGIN
    # Processor mode must hide the device, not just pass --n-gpu-layers 0.
    # The server probes CUDA during startup and can abort when another model
    # already holds the card. With no visible device the probe is skipped and
    # the model loads cleanly into RAM.
    if NGL == 0 and _CUDA_SERVER:
        env["CUDA_VISIBLE_DEVICES"] = ""

    def _pdeathsig():  # noqa: E306
        # Linux PR_SET_PDEATHSIG (parent-death signal): if the loader process
        # dies for ANY reason (trap gap, hard kill, HUP), the server receives
        # SIGTERM — the orphan-server leak class is architecturally closed.
        import ctypes
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        PR_SET_PDEATHSIG = 1
        libc.prctl(PR_SET_PDEATHSIG, _sigterm, 0, 0, 0)

    import signal as _signal
    _sigterm = _signal.SIGTERM
    _proc = subprocess.Popen(cmd, stdout=log, stderr=log, close_fds=True, env=env,
                             preexec_fn=_pdeathsig)
    # pid file so the launcher can kill the server on exit even after this
    # loader process has already returned (model outlives the spawn job).
    try:
        (STATE / f"model-server-{PORT}.pid").write_text(str(_proc.pid))  # per-slot: sibling sessions never reap each other
    except Exception:
        pass
    t0 = time.time()
    while time.time() - t0 < timeout:
        if is_ready():
            return {"ok": True, "pid": _proc.pid, "ctx": ctx_size}
        if _proc.poll() is not None:
            return {"ok": False, "error": "server exited rc=%d at ctx=%d" % (_proc.returncode, ctx_size)}
        time.sleep(0.5)
    return {"ok": False, "error": "server not ready in %.0fs at ctx=%d" % (timeout, ctx_size)}


def stop_model() -> None:
    global _proc
    if _proc and _proc.poll() is None:
        _proc.terminate()
        try:
            _proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            _proc.kill()
    _proc = None
    (STATE / f"model-server-{PORT}.pid").unlink(missing_ok=True)


def tokens_per_second() -> float:
    try:
        with urllib.request.urlopen(server_url() + "/metrics", timeout=3) as r:
            text = r.read().decode()
    except Exception:
        return 0.0
    gen = re.search(r"llamacpp:tokens_predicted_total\s+([0-9.]+)", text)
    sec = re.search(r"llamacpp:tokens_predicted_seconds_total\s+([0-9.]+)", text)
    if gen and sec:
        try:
            return float(gen.group(1)) / float(sec.group(1))
        except Exception:
            return 0.0
    return 0.0
