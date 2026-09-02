from pathlib import Path

import pytest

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


# --- DispatchDescriptor / build_group() --------------------------------------

#: The full inventory of name shapes this repository produces today, one
#: row per call site `build_group()` now names for -- `pr_cycle.run_role()`,
#: `ship_plan`'s doc-fix adapter, `orchestrate.dispatch_unit_cycle0()`, each
#: of `plan.orchestrate.dispatch_role()`'s four callers, and the two warmup
#: shapes (`pr_cycle`/`plan.orchestrate`'s indexed one, `final_phase`'s
#: bare one). This PR's own point is that every one of these is
#: BYTE-IDENTICAL to what the repository wrote before the builder existed
#: -- PR 2 (docs/plans/03-run-log-naming.md) is what changes the shapes
#: themselves.
#:
#: Each row's `expected` covers only the artifacts that call site actually
#: PRODUCES -- `dispatch_unit_cycle0()` writes just `.prompt`/`.log` today
#: (PR 3 is what gives cycle 0 an answer file), so its row checks those two
#: only rather than asserting a `.raw.txt` nothing writes.
_INVENTORY = [
    pytest.param(
        run_artifacts.DispatchDescriptor(rundir=Path("run"), stem="backend-c1"),
        {"prompt": "run/backend-c1.prompt.txt", "out": "run/backend-c1.raw.txt", "log": "run/backend-c1.log"},
        id="pr_cycle.run_role",
    ),
    pytest.param(
        run_artifacts.DispatchDescriptor(rundir=Path("run"), stem="doc-fix-w1-c1"),
        {"prompt": "run/doc-fix-w1-c1.prompt.txt", "out": "run/doc-fix-w1-c1.raw.txt", "log": "run/doc-fix-w1-c1.log"},
        id="ship_plan._dispatch_doc_fix",
    ),
    pytest.param(
        run_artifacts.DispatchDescriptor(rundir=Path("run"), stem="cycle0"),
        {"prompt": "run/cycle0.prompt.txt", "log": "run/cycle0.log"},
        id="orchestrate.dispatch_unit_cycle0",
    ),
    pytest.param(
        run_artifacts.DispatchDescriptor(
            rundir=Path("run"), stem="consolidate-c0", out_stem="consolidate", out_suffix=".result.txt",
        ),
        {"prompt": "run/consolidate-c0.prompt.txt", "out": "run/consolidate.result.txt", "log": "run/consolidate-c0.log"},
        id="plan.orchestrate.consolidate",
    ),
    pytest.param(
        run_artifacts.DispatchDescriptor(rundir=Path("run"), stem="dev-c1", out_suffix=".result.txt"),
        {"prompt": "run/dev-c1.prompt.txt", "out": "run/dev-c1.result.txt", "log": "run/dev-c1.log"},
        id="plan.orchestrate.dev_fix",
    ),
    pytest.param(
        run_artifacts.DispatchDescriptor(rundir=Path("run"), stem="review-0-c1", out_suffix=".result.txt"),
        {"prompt": "run/review-0-c1.prompt.txt", "out": "run/review-0-c1.result.txt", "log": "run/review-0-c1.log"},
        id="plan.orchestrate.review_all",
    ),
    pytest.param(
        run_artifacts.DispatchDescriptor(
            rundir=Path("run"), stem="final-c1", out_stem="final-p1", out_suffix=".result.txt",
        ),
        {"prompt": "run/final-c1.prompt.txt", "out": "run/final-p1.result.txt", "log": "run/final-c1.log"},
        id="plan.orchestrate.final_review",
    ),
]


@pytest.mark.parametrize("descriptor, expected", _INVENTORY)
def test_build_group_reproduces_every_name_shape_the_repository_produces(descriptor, expected):
    group = run_artifacts.build_group(descriptor)
    actual = {"prompt": str(group.prompt), "out": str(group.out), "log": str(group.log)}
    for key, path in expected.items():
        assert actual[key] == path


@pytest.mark.parametrize("role, index, expected", [
    ("dev", 1, "run/warmup-dev-1.log"),
    ("reviewer", 2, "run/warmup-reviewer-2.log"),
    ("final_audit", None, "run/warmup-final_audit.log"),
])
def test_warmup_log_path_reproduces_both_warmup_shapes(role, index, expected):
    assert str(run_artifacts.warmup_log_path(Path("run"), role=role, index=index)) == expected


@pytest.mark.parametrize("index", [None, 1])
def test_warmup_log_path_rejects_an_empty_role(index):
    """An empty `role` interpolates straight into `stem`
    (`warmup-.log`/`warmup--1.log`), a name with an empty segment that
    `build_group()`'s own stem check cannot see, since the assembled stem
    itself is never empty."""
    with pytest.raises(ValueError):
        run_artifacts.warmup_log_path(Path("run"), role="", index=index)


def test_build_group_rejects_an_empty_stem():
    """A missing identity field must raise rather than produce a name with
    an empty segment (`.prompt.txt` instead of `<stem>.prompt.txt`)."""
    with pytest.raises(ValueError):
        run_artifacts.build_group(run_artifacts.DispatchDescriptor(rundir=Path("run"), stem=""))


def test_build_group_rejects_two_artifacts_sharing_one_path():
    """The invariant `ship_plan._dispatch_doc_fix()`'s own retired guard
    checked by hand -- a collapsed `out_suffix` must never let the log
    dispatch write over the answer file."""
    with pytest.raises(ValueError):
        run_artifacts.build_group(
            run_artifacts.DispatchDescriptor(rundir=Path("run"), stem="backend-c1", out_suffix=".log"),
        )


def test_dispatch_group_itself_rejects_two_fields_sharing_one_path():
    """The distinctness invariant lives on `DispatchGroup` itself, not only
    on `build_group()` -- a `DispatchGroup` constructed directly (bypassing
    the builder) must not be able to skip it either."""
    with pytest.raises(ValueError):
        run_artifacts.DispatchGroup(
            prompt=Path("run/backend-c1.prompt.txt"),
            out=Path("run/backend-c1.log"),
            log=Path("run/backend-c1.log"),
        )
