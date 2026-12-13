#!/usr/bin/env python3
"""progressbar.py: ONE render function for the in-session progress view
(owner 2026-12-12: an in-session bar that updates). No state, no service,
no portal — the engine's _progress_write stays the single writer; this is
only the string the CLI paints."""

from __future__ import annotations


def fmt(pct: int, stage: str, width: int = 24, tail: str = "") -> str:
    pct = max(0, min(100, int(pct)))
    filled = int(width * pct / 100.0)
    bar = "#" * filled + "-" * (width - filled)
    label = f"{stage}"[:24]
    return f"\r[{bar}] {pct:3d}% {label:24s}{tail}"
