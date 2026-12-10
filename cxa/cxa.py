#!/usr/bin/env python3
"""Executable entry point for cxa."""

from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

from cxa.cli import main  # noqa: E402


if __name__ == "__main__":
    raise SystemExit(main())
