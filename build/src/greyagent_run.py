import os
import sys
from pathlib import Path

ROOT = Path(os.environ.get("GREYMICROAGENT_ROOT", "")
            or Path(__file__).resolve().parents[2])
sys.path.insert(0, str(ROOT))

from ui.app import main

main()
