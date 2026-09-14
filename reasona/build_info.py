"""Which build of reasona is running: its version and the commit it was
built from.

The 57-dev report: a fix was installed and the version still read 0.1.68,
so which code a run had used could not be told. The version names a
release; the commit names the build. `hatch_build.py` records the commit
into the wheel, and a source checkout answers from git itself.
"""

from __future__ import annotations

import subprocess
from importlib import metadata
from pathlib import Path

#: Written into the wheel beside this module by `hatch_build.py`.
COMMIT_FILE = "_build_commit.txt"

_PACKAGE_DIR = Path(__file__).resolve().parent


def describe() -> str:
    """`reasona 0.1.68 (commit 1a2b3c4d5e6f)`."""
    return f"reasona {_version()} (commit {commit(_PACKAGE_DIR)})"


def commit(package_dir: Path) -> str:
    """The commit recorded beside `package_dir`, else the one its git
    checkout stands on, else `unknown`."""
    recorded = package_dir / COMMIT_FILE
    if recorded.is_file():
        return recorded.read_text(encoding="utf-8").strip()

    try:
        proc = subprocess.run(
            ["git", "-C", str(package_dir), "rev-parse", "--short=12", "HEAD"],
            capture_output=True, text=True, check=False,
        )
    except OSError:
        return "unknown"
    sha = proc.stdout.strip()
    return f"{sha}, source checkout" if proc.returncode == 0 and sha else "unknown"


def _version() -> str:
    try:
        return metadata.version("reasona")
    except metadata.PackageNotFoundError:
        return "unknown"
