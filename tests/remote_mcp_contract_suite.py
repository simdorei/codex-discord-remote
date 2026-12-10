"""Run gateway regressions with only native Windows fixture modules excluded elsewhere."""
from __future__ import annotations

from pathlib import Path
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
WINDOWS_ONLY = {
    "test_remote_mcp_device_mode.py",
    "test_remote_mcp_session_replacement.py",
}


def main() -> int:
    modules = sorted((ROOT / "tests").glob("test_remote_mcp*.py"))
    if sys.platform != "win32":
        # These two modules import Win32-only computer-platform fixtures during
        # collection. Their seven tests still run in the mandatory Windows job.
        modules = [path for path in modules if path.name not in WINDOWS_ONLY]
        print("Windows-only fixture modules excluded: " + ", ".join(sorted(WINDOWS_ONLY)))
    if not modules:
        raise RuntimeError("No gateway regression modules were found.")
    return int(pytest.main(["-q", *(str(path) for path in modules)]))


if __name__ == "__main__":
    raise SystemExit(main())
