"""What kind of file a path names, read from its extension.

One table answers "is this source?" for every judgment that asks it:

    plan_compile.is_source()   run-plan's shared-source cap, the plan check,
                               the fix-scope check, the fix prompt's rules
    plan_report._scoped()      the scope report
    ci_gate.classify_change()  which local CI command runs
    pr_cycle._is_docs_only()   whether bugbot and compliance scans run

`OTHER` is a file the table does not know: data, scripts, no extension
(`data/pii/tlds.txt`, `migrations/001_init.sql`, `Makefile`). Each caller
decides what `OTHER` means to it, because the safe side differs. CI runs
for it, since a test may read the file. The shared-source cap lets units
share it, since a merge build still checks the result.
"""

from __future__ import annotations

from enum import Enum
from pathlib import Path


class FileKind(Enum):
    SOURCE = "source"      # a language reasona knows: crates/x/src/lib.rs
    MARKDOWN = "markdown"  # docs/a.md
    CONFIG = "config"      # Cargo.toml, config/x.yml, Cargo.lock
    OTHER = "other"        # data/pii/tlds.txt, run.sh, Makefile


_SOURCE = (
    ".rs", ".py", ".go", ".ts", ".tsx", ".js", ".java", ".kt", ".rb",
    ".c", ".cc", ".cpp", ".h", ".hpp", ".cs", ".swift", ".scala",
)
_MARKDOWN = (".md", ".markdown")
# Read, not built: a manifest, a setting, a generated lockfile.
_CONFIG = (".toml", ".yaml", ".yml", ".json", ".lock")

_BY_SUFFIX = {
    **dict.fromkeys(_SOURCE, FileKind.SOURCE),
    **dict.fromkeys(_MARKDOWN, FileKind.MARKDOWN),
    **dict.fromkeys(_CONFIG, FileKind.CONFIG),
}


def kind(path: str) -> FileKind:
    """The kind of `path`, case-insensitive: `README.MD` is markdown."""
    return _BY_SUFFIX.get(Path(path.rstrip("/")).suffix.lower(), FileKind.OTHER)
