"""Standalone NFO ingestion runner.

Runs on the machine that has NetBird, TWS and a Python venv. It opens no inbound port and executes nothing it
receives from the backend: it only ever performs the one hard-coded workflow in `workflow.py`.
"""
import sys
from pathlib import Path

__version__ = "1.0.0"

# `nfo_pipeline` lives next to this package and imports itself as a top-level package.
_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
