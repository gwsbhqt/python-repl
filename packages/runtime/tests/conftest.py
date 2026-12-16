import sys
from pathlib import Path

_AGY_SRC = str(Path(__file__).resolve().parents[3] / "adapters" / "agy" / "src")
if _AGY_SRC not in sys.path:
    sys.path.insert(0, _AGY_SRC)
