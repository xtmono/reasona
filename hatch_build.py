"""Hatch build hook: record the commit a wheel is built from, for
`reasona.build_info` to name at run time."""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

#: Where the record lands in the wheel -- `reasona.build_info.COMMIT_FILE`.
_TARGET = "reasona/_build_commit.txt"


def _git(root: str, *args: str) -> str:
    try:
        proc = subprocess.run(["git", "-C", root, *args], capture_output=True, text=True, check=False)
    except OSError:
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


class BuildCommitHook(BuildHookInterface):
    def initialize(self, version, build_data):
        sha = _git(self.root, "rev-parse", "--short=12", "HEAD")
        if not sha:
            return

        # A build carrying uncommitted edits is not the commit it names.
        dirty = _git(self.root, "status", "--porcelain", "--untracked-files=no")
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as record:
            record.write(sha + ("-dirty" if dirty else "") + "\n")
        self._record = record.name
        build_data["force_include"][record.name] = _TARGET

    def finalize(self, version, build_data, artifact_path):
        record = getattr(self, "_record", None)
        if record:
            Path(record).unlink(missing_ok=True)
