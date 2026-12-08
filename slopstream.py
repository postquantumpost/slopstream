#!/usr/bin/env python3
"""Launcher: runs src/slopstream.py, the main slopstream application."""

import runpy
import sys
from pathlib import Path

SOURCE_DIR = Path(__file__).resolve().parent / "src"

if __name__ == "__main__":
    sys.path.insert(0, str(SOURCE_DIR))  # ahead of this launcher's directory
    runpy.run_path(str(SOURCE_DIR / "slopstream.py"), run_name="__main__")
