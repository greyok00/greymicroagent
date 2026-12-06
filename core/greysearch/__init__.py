"""Portable research package for platforms without the compiled extension.

GM-path: importing any submodule (core.greysearch.X) must also make the
package's own directory importable, because upstream modules use absolute
sibling imports (``import proxy_mode`` etc.) — same self-insert the repo's
greysearch_mcp.py does at its own line 49.
"""
import sys as _sys
from pathlib import Path as _Path
_here = str(_Path(__file__).resolve().parent)
if _here not in _sys.path:
    _sys.path.insert(0, _here)
