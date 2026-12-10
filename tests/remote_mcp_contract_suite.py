"""Run gateway regressions with only native Windows fixture modules excluded elsewhere."""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import tempfile
import venv


ROOT = Path(__file__).resolve().parents[1]
WINDOWS_ONLY = {
    "test_remote_mcp_device_mode.py",
    "test_remote_mcp_session_replacement.py",
}


def main() -> int:
    if sys.argv[1:] == ["--isolated"]:
        # The gateway and desktop have independent dependency locks. Never
        # overlay one on the other: CI must exercise the deployed gateway lock.
        with tempfile.TemporaryDirectory(prefix="cdr-mcp-contracts-") as directory:
            environment = Path(directory)
            venv.EnvBuilder(with_pip=True).create(environment)
            python = environment / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
            subprocess.run(
                [str(python), "-m", "pip", "install", "--require-hashes", "-r",
                 str(ROOT / "remote_mcp_server" / "requirements-test.txt")],
                cwd=ROOT, check=True,
            )
            return subprocess.call(
                [str(python), "-m", "tests.remote_mcp_contract_suite"], cwd=ROOT
            )
    if sys.argv[1:]:
        raise SystemExit("Usage: python -m tests.remote_mcp_contract_suite [--isolated]")
    import pytest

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
