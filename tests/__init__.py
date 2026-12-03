"""Test package.

Tests import one another by module name (for example ``from test_investigation import
...``), which works under ``python3 -m unittest discover -s tests``. Adding this
directory to sys.path keeps it working when a single module runs from the repository
root, as in ``python3 -m unittest tests/test_campaign.py``.
"""
import sys
from pathlib import Path

_TESTS = str(Path(__file__).resolve().parent)
if _TESTS not in sys.path:
    sys.path.insert(0, _TESTS)
