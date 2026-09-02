from pathlib import Path

from reasona import run_artifacts


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_rotating_nothing_is_a_no_op(tmp_path):
    """The common case by far: a run going forward never reuses a name, so
    this fires on no cycle at all and must cost nothing."""
    run_artifacts.rotate(tmp_path / "backend-c1.raw.txt", tmp_path / "backend-c1.log")
    assert list(tmp_path.iterdir()) == []


def test_an_existing_file_moves_aside_and_frees_its_own_name(tmp_path):
    raw = _write(tmp_path / "backend-c1.raw.txt", "first answer")
    run_artifacts.rotate(raw)
    assert not raw.exists()
    assert (tmp_path / "backend-c1.raw.prev1.txt").read_text() == "first answer"


def test_the_generation_number_goes_in_front_of_the_last_suffix(tmp_path):
    """`.log` stays `.log` and `.txt` stays `.txt` -- an editor, a `less`
    syntax mode and a `*.log` glob all keep working on a rotated file."""
    for name, expected in (
        ("backend-c1.raw.txt", "backend-c1.raw.prev1.txt"),
        ("backend-c1.log", "backend-c1.prev1.log"),
        ("backend-c1.prompt.txt", "backend-c1.prompt.prev1.txt"),
    ):
        run_artifacts.rotate(_write(tmp_path / name, "x"))
        assert (tmp_path / expected).is_file(), expected


def test_generations_ascend_so_the_highest_number_is_the_most_recent(tmp_path):
    raw = tmp_path / "backend-c1.raw.txt"
    for text in ("oldest", "middle", "newest"):
        run_artifacts.rotate(_write(raw, text))
    assert (tmp_path / "backend-c1.raw.prev1.txt").read_text() == "oldest"
    assert (tmp_path / "backend-c1.raw.prev2.txt").read_text() == "middle"
    assert (tmp_path / "backend-c1.raw.prev3.txt").read_text() == "newest"
    assert not raw.exists()


def test_one_group_shares_one_generation_number(tmp_path):
    """The three files of a dispatch are read together -- a prompt next to
    the log it produced next to the answer that came out. Numbering each
    one independently would let them drift out of step the first time the
    group is incomplete, and `.prev2` of one would no longer belong to the
    same dispatch as `.prev2` of another."""
    prompt = tmp_path / "backend-c1.prompt.txt"
    log = tmp_path / "backend-c1.log"
    raw = tmp_path / "backend-c1.raw.txt"

    # First dispatch left no prompt (an `ocr` role writes none today).
    run_artifacts.rotate(*(_write(p, "run-1") for p in (log, raw)))
    # The second wrote all three.
    run_artifacts.rotate(*(_write(p, "run-2") for p in (prompt, log, raw)))

    assert (tmp_path / "backend-c1.prev1.log").read_text() == "run-1"
    assert (tmp_path / "backend-c1.raw.prev1.txt").read_text() == "run-1"
    assert not (tmp_path / "backend-c1.prompt.prev1.txt").exists()

    for rotated in ("backend-c1.prompt.prev2.txt", "backend-c1.prev2.log", "backend-c1.raw.prev2.txt"):
        assert (tmp_path / rotated).read_text() == "run-2", rotated


def test_a_missing_member_never_blocks_the_rest_of_its_group(tmp_path):
    log = _write(tmp_path / "backend-c1.log", "only this one")
    run_artifacts.rotate(tmp_path / "backend-c1.prompt.txt", log, tmp_path / "backend-c1.raw.txt")
    assert (tmp_path / "backend-c1.prev1.log").read_text() == "only this one"


def test_a_rotated_file_is_never_itself_rotated_again(tmp_path):
    """Otherwise every restart would re-shuffle the whole history and the
    numbers would stop meaning anything."""
    _write(tmp_path / "backend-c1.raw.prev1.txt", "already archived")
    run_artifacts.rotate(_write(tmp_path / "backend-c1.raw.txt", "current"))
    assert (tmp_path / "backend-c1.raw.prev1.txt").read_text() == "already archived"
    assert (tmp_path / "backend-c1.raw.prev2.txt").read_text() == "current"


def test_a_different_dispatch_in_the_same_directory_keeps_its_own_count(tmp_path):
    """Generations are per group, not per directory: `backend-c2` starting
    at `.prev1` while `backend-c1` is already at `.prev3` is correct."""
    for _ in range(3):
        run_artifacts.rotate(_write(tmp_path / "backend-c1.raw.txt", "x"))
    run_artifacts.rotate(_write(tmp_path / "backend-c2.raw.txt", "y"))
    assert (tmp_path / "backend-c2.raw.prev1.txt").read_text() == "y"
