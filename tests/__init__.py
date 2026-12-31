"""Ends `python -m unittest tests.<module>` with the line of tests/kit.py."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kit  # noqa: F401
