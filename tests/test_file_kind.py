import pytest

from reasona.file_kind import FileKind, kind


@pytest.mark.parametrize(("path", "expected"), [
    ("crates/x/src/lib.rs", FileKind.SOURCE),
    ("app/main.py", FileKind.SOURCE),
    ("docs/a.md", FileKind.MARKDOWN),
    ("notes.markdown", FileKind.MARKDOWN),
    ("README.MD", FileKind.MARKDOWN),       # case-insensitive
    ("Cargo.toml", FileKind.CONFIG),
    ("config/x.yaml", FileKind.CONFIG),
    ("config/x.yml", FileKind.CONFIG),
    ("Cargo.lock", FileKind.CONFIG),
    ("data/pii/tlds.txt", FileKind.OTHER),  # data
    ("scripts/run.sh", FileKind.OTHER),
    ("Makefile", FileKind.OTHER),           # no extension
    ("crates/x/src/", FileKind.OTHER),      # a directory names no kind
])
def test_a_path_is_classified_by_its_extension(path, expected):
    assert kind(path) is expected
