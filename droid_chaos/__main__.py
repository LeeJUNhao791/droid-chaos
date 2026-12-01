"""CLI entry point for droid-chaos (`python -m droid_chaos ...`)."""

from __future__ import annotations

import sys

from .cli import _StrictParser, _build_parser, build_validate_result, main

__all__ = ["_StrictParser", "_build_parser", "build_validate_result", "main"]

if __name__ == "__main__":
    sys.exit(main())
