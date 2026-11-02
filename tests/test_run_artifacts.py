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

    # The first dispatch's answer was never extracted -- a timeout, or a log
    # holding nothing `provider.extract_result()` can read, leaves a prompt
    # and a log but no answer.
    run_artifacts.rotate(*(_write(p, "run-1") for p in (prompt, log)))
    # The second wrote all three.
    run_artifacts.rotate(*(_write(p, "run-2") for p in (prompt, log, raw)))

    assert (tmp_path / "backend-c1.prompt.prev1.txt").read_text() == "run-1"
    assert (tmp_path / "backend-c1.prev1.log").read_text() == "run-1"
    assert not (tmp_path / "backend-c1.raw.prev1.txt").exists()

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


def test_a_glob_metacharacter_in_the_stem_still_finds_its_own_generations(tmp_path):
    """A model spec like `claude:sonnet-4-5[1m]:high`, sanitized only on
    `/` and `:`, leaves `[1m]` in the stem -- a character class that
    matches a literal `1` or `m`. Unescaped, the second rotation's glob
    would miss `.prev1` and overwrite it as `.prev1` again instead of
    advancing to `.prev2`."""
    raw = tmp_path / "main-c1-dev-out_claude_sonnet-4-5[1m]_high.txt"
    for text in ("oldest", "middle"):
        run_artifacts.rotate(_write(raw, text))
    assert (tmp_path / "main-c1-dev-out_claude_sonnet-4-5[1m]_high.prev1.txt").read_text() == "oldest"
    assert (tmp_path / "main-c1-dev-out_claude_sonnet-4-5[1m]_high.prev2.txt").read_text() == "middle"


# --- DispatchDescriptor / build_group() --------------------------------------

_SONNET = "claude:sonnet:high"
_OPUS = "claude:opus:high"
_OCR = "ocr:opencode-go/muse-spark-1.2-contributor:high"
_OCR_SANITIZED = "ocr_opencode-go_muse-spark-1.2-contributor_high"


def _descriptor(**kwargs):
    kwargs.setdefault("rundir", Path("run"))
    return run_artifacts.DispatchDescriptor(**kwargs)


#: The two worked-example tables in docs/plans/03-run-log-naming.md, made
#: into the builder's own test table -- every row of both is asserted
#: here, one `DispatchDescriptor` per "under this plan" column entry. The
#: first block is the dev half (`pr_cycle`/`final_phase`/`gh_pr`/
#: `gh_review`/`ship_plan`); the second is `refine-plan`
#: (`plan.orchestrate`), which shares the same dispatch layer and scheme.
_INVENTORY = [
    pytest.param(
        _descriptor(phase="main", cycle="c0", kind="dev", model=_SONNET),
        "log", "run/main-c0-dev-log_claude_sonnet_high.log",
        id="cycle0.log",
    ),
    pytest.param(
        _descriptor(phase="main", cycle="c1", kind="review", index=1, model=_OPUS),
        "out", "run/main-c1-review1-out_claude_opus_high.txt",
        id="reviewer-c1.raw.txt",
    ),
    pytest.param(
        _descriptor(phase="main", cycle="c1", kind="review", index=2, model=_OCR),
        "log", f"run/main-c1-review2-log_{_OCR_SANITIZED}.log",
        id="ocr_reviewer-c1.log",
    ),
    pytest.param(
        _descriptor(phase="main", cycle="c1", kind="dev", model=_SONNET),
        "prompt", "run/main-c1-dev-prompt_claude_sonnet_high.txt",
        id="backend-c1.prompt.txt",
    ),
    pytest.param(
        _descriptor(phase="main", cycle="c2", kind="dev", suffix=("escalate",), model=_OPUS),
        "out", "run/main-c2-dev-escalate-out_claude_opus_high.txt",
        id="backend-escalated-c2.raw.txt",
    ),
    pytest.param(
        _descriptor(phase="bugbot", cycle="c1", kind="review", index=1, model=_OPUS),
        "log", "run/bugbot-c1-review1-log_claude_opus_high.log",
        id="bugbot-c1.log",
    ),
    pytest.param(
        _descriptor(phase="compliance", cycle="c1", kind="review", index=1, model=_SONNET),
        "out", "run/compliance-c1-review1-out_claude_sonnet_high.txt",
        id="compliance-c1.raw.txt",
    ),
    pytest.param(
        _descriptor(
            phase="main", cycle="c1", kind="review", index=1,
            suffix=("evidence_correction2",), model=_OPUS,
        ),
        "out", "run/main-c1-review1-evidence_correction2-out_claude_opus_high.txt",
        id="reviewer-evidence-correction-2-c1.raw.txt",
    ),
    pytest.param(
        _descriptor(phase="gh", cycle="c1", kind="dev", model=_SONNET),
        "out", "run/gh-c1-dev-out_claude_sonnet_high.txt",
        id="gh-review fix -- backend-c1.raw.txt",
    ),
    pytest.param(
        _descriptor(phase="pr", cycle="c1", kind="dev", model=_SONNET),
        "prompt", "run/pr-c1-dev-prompt_claude_sonnet_high.txt",
        id="pr_body-c1.prompt.txt",
    ),
    pytest.param(
        _descriptor(phase="final", scope="r1", cycle="c1", kind="review", index=1, model=_OPUS),
        "out", "run/final-r1-c1-review1-out_claude_opus_high.txt",
        id="final-audit-r1-c1.raw.txt",
    ),
    pytest.param(
        _descriptor(phase="final", scope="r1", cycle="c1", kind="dev", model=_SONNET),
        "log", "run/final-r1-c1-dev-log_claude_sonnet_high.log",
        id="backend-final-r1-c1.log",
    ),
    pytest.param(
        _descriptor(
            phase="final", scope="r1", cycle="c1", kind="dev",
            suffix=("sync", "conflict"), model=_SONNET,
        ),
        "log", "run/final-r1-c1-dev-sync-conflict-log_claude_sonnet_high.log",
        id="sync-r1-conflict-c1.log",
    ),
    pytest.param(
        _descriptor(
            phase="final-preship", cycle="c1", kind="dev",
            suffix=("sync", "ci"), model=_SONNET,
        ),
        "log", "run/final-preship-c1-dev-sync-ci-log_claude_sonnet_high.log",
        id="sync-preship-ci-c1.log",
    ),
    pytest.param(
        _descriptor(
            phase="final", scope="r1", cycle="c1", kind="dev",
            suffix=("ship_fix",), model=_SONNET,
        ),
        "out", "run/final-r1-c1-dev-ship_fix-out_claude_sonnet_high.txt",
        id="ship-fix-r1-c1.raw.txt",
    ),
    pytest.param(
        _descriptor(phase="ship", scope="w1", cycle="c1", kind="dev", model=_SONNET),
        "out", "run/ship-w1-c1-dev-out_claude_sonnet_high.txt",
        id="doc-fix-w1-c1.raw.txt",
    ),
    # -- refine-plan (plan.orchestrate) --------------------------------------
    pytest.param(
        _descriptor(phase="main", cycle="c0", kind="dev", suffix=("consolidate",), model=_SONNET),
        "log", "run/main-c0-dev-consolidate-log_claude_sonnet_high.log",
        id="consolidate-c0.log",
    ),
    pytest.param(
        _descriptor(phase="main", cycle="c0", kind="dev", suffix=("consolidate",), model=_SONNET),
        "out", "run/main-c0-dev-consolidate-out_claude_sonnet_high.txt",
        id="consolidate.result.txt",
    ),
    pytest.param(
        _descriptor(phase="main", cycle="c3", kind="dev", model=_SONNET),
        "out", "run/main-c3-dev-out_claude_sonnet_high.txt",
        id="dev-c3.result.txt",
    ),
    pytest.param(
        _descriptor(phase="main", cycle="c3", kind="review", index=1, model=_OPUS),
        "log", "run/main-c3-review1-log_claude_opus_high.log",
        id="review-1-c3.log",
    ),
    pytest.param(
        _descriptor(phase="main", cycle="c3", kind="review", index=2, model=_OPUS),
        "out", "run/main-c3-review2-out_claude_opus_high.txt",
        id="review-2-c3.result.txt",
    ),
    pytest.param(
        _descriptor(phase="final", cycle="c1", kind="review", index=1, model=_OPUS),
        "out", "run/final-c1-review1-out_claude_opus_high.txt",
        id="final-p1.result.txt",
    ),
    pytest.param(
        _descriptor(phase="final", cycle="c1", kind="dev", model=_SONNET),
        "out", "run/final-c1-dev-out_claude_sonnet_high.txt",
        id="dev-c7.result.txt -- dispatched by a final pass",
    ),
]


@pytest.mark.parametrize("descriptor, artifact, expected", _INVENTORY)
def test_build_group_reproduces_every_worked_example(descriptor, artifact, expected):
    group = run_artifacts.build_group(descriptor)
    assert str(getattr(group, artifact)) == expected


@pytest.mark.parametrize("phase, scope, kind, index, suffix, expected", [
    ("main", None, "dev", None, (), "run/main-warmup-dev-log_claude_sonnet_high.log"),
    ("main", None, "review", 1, (), "run/main-warmup-review1-log_claude_opus_high.log"),
    ("main", None, "review", 1, ("recheck",), "run/main-warmup-review1-recheck-log_claude_opus_high.log"),
    ("final", "r1", "review", 1, (), "run/final-r1-warmup-review1-log_claude_opus_high.log"),
])
def test_warmup_log_path_reproduces_every_worked_example(phase, scope, kind, index, suffix, expected):
    model = _SONNET if kind == "dev" else _OPUS
    path = run_artifacts.warmup_log_path(
        Path("run"), phase=phase, scope=scope, kind=kind, index=index, suffix=suffix, model=model,
    )
    assert str(path) == expected


def test_sanitize_model_replaces_slash_and_colon():
    """AC-2-2 pins this mapping directly; the negative test below pins
    that every call site actually USES it, which this alone cannot."""
    assert run_artifacts.sanitize_model(_OCR) == _OCR_SANITIZED


def test_a_model_spec_with_a_slash_or_colon_never_reaches_a_built_path():
    """Asserted on the BUILT path, not on `sanitize_model()`'s own return
    -- so this cannot pass while a call site forgets to call it."""
    group = run_artifacts.build_group(_descriptor(phase="main", cycle="c1", kind="review", index=2, model=_OCR))
    for path in group.paths():
        assert "/" not in path.name
        assert ":" not in path.name


def test_two_reviewers_in_one_cycle_never_collide():
    first = run_artifacts.build_group(_descriptor(phase="main", cycle="c1", kind="review", index=1, model=_OPUS))
    second = run_artifacts.build_group(_descriptor(phase="main", cycle="c1", kind="review", index=2, model=_OPUS))
    assert set(first.paths()).isdisjoint(second.paths())


def test_final_round_2_never_collides_with_round_1_at_the_same_cycle():
    r1 = run_artifacts.build_group(_descriptor(phase="final", scope="r1", cycle="c1", kind="dev", model=_SONNET))
    r2 = run_artifacts.build_group(_descriptor(phase="final", scope="r2", cycle="c1", kind="dev", model=_SONNET))
    assert set(r1.paths()).isdisjoint(r2.paths())


def test_two_evidence_corrections_for_one_reviewer_land_on_two_groups():
    first = run_artifacts.build_group(_descriptor(
        phase="main", cycle="c1", kind="review", index=1, suffix=("evidence_correction1",), model=_OPUS,
    ))
    second = run_artifacts.build_group(_descriptor(
        phase="main", cycle="c1", kind="review", index=1, suffix=("evidence_correction2",), model=_OPUS,
    ))
    assert set(first.paths()).isdisjoint(second.paths())


def test_a_fix_gates_ci_rounds_never_collide_with_cycle0s_or_each_other():
    """Cycle-0's CI fixes already hold `main-c<N>-dev-ci`: their round IS the
    cycle. A review fix's CI rounds share the cycle number of the fix they
    repair, so they carry an ordinal instead -- and two rounds on one fix
    land apart too."""
    cycle0 = run_artifacts.build_group(_descriptor(phase="main", cycle="c1", kind="dev", suffix=("ci",), model=_SONNET))
    first = run_artifacts.build_group(_descriptor(phase="main", cycle="c1", kind="dev", suffix=("ci1",), model=_SONNET))
    second = run_artifacts.build_group(_descriptor(phase="main", cycle="c1", kind="dev", suffix=("ci2",), model=_SONNET))

    assert set(cycle0.paths()).isdisjoint(first.paths())
    assert set(first.paths()).isdisjoint(second.paths())


def test_a_ci_round_ordinal_sorts_where_ci_does():
    group = run_artifacts.build_group(_descriptor(
        phase="main", cycle="c3", kind="dev", suffix=("ci2", "escalate"), model=_SONNET,
    ))
    assert group.log.name.startswith("main-c3-dev-escalate-ci2-log_")


def test_a_gh_fix_and_a_main_fix_at_the_same_cycle_never_collide():
    """The pair that overwrites today -- `gh_review._dispatch_fix_and_push()`
    dispatches into the same `rundir` the main phase already wrote cycle 1
    of `backend` into."""
    main_fix = run_artifacts.build_group(_descriptor(phase="main", cycle="c1", kind="dev", model=_SONNET))
    gh_fix = run_artifacts.build_group(_descriptor(phase="gh", cycle="c1", kind="dev", model=_SONNET))
    assert set(main_fix.paths()).isdisjoint(gh_fix.paths())


def test_descriptor_rejects_an_unknown_phase():
    with pytest.raises(ValueError):
        _descriptor(phase="not-a-phase", cycle="c1", kind="dev", model=_SONNET)


def test_descriptor_rejects_an_unknown_kind():
    with pytest.raises(ValueError):
        _descriptor(phase="main", cycle="c1", kind="not-a-kind", model=_SONNET)


def test_descriptor_rejects_an_unknown_suffix():
    with pytest.raises(ValueError):
        _descriptor(phase="main", cycle="c1", kind="dev", suffix=("not-a-suffix",), model=_SONNET)


def test_descriptor_requires_index_on_review():
    with pytest.raises(ValueError):
        _descriptor(phase="main", cycle="c1", kind="review", model=_OPUS)


def test_descriptor_forbids_index_on_dev():
    with pytest.raises(ValueError):
        _descriptor(phase="main", cycle="c1", kind="dev", index=1, model=_SONNET)


def test_descriptor_rejects_an_empty_cycle():
    with pytest.raises(ValueError):
        _descriptor(phase="main", cycle="", kind="dev", model=_SONNET)


def test_descriptor_rejects_an_empty_model():
    with pytest.raises(ValueError):
        _descriptor(phase="main", cycle="c1", kind="dev", model="")


def test_descriptor_rejects_a_scope_on_a_phase_that_admits_none():
    """`main-r1-c1-dev-...` is a name outside the grammar -- only `final`
    (a round) and `ship` (a watch pass) carry a `scope` at all."""
    with pytest.raises(ValueError):
        _descriptor(phase="main", scope="r1", cycle="c1", kind="dev", model=_SONNET)


def test_descriptor_rejects_a_scope_that_does_not_match_its_phase_shape():
    with pytest.raises(ValueError):
        _descriptor(phase="final", scope="w1", cycle="c1", kind="dev", model=_SONNET)
    with pytest.raises(ValueError):
        _descriptor(phase="ship", scope="r1", cycle="c1", kind="dev", model=_SONNET)


def test_descriptor_permits_final_with_no_scope_at_all():
    """refine-plan's own `final` legitimately has no round coordinate -- see
    `plan.orchestrate.final_review()`."""
    _descriptor(phase="final", cycle="c1", kind="dev", model=_SONNET)  # must not raise


def test_dispatch_group_itself_rejects_two_fields_sharing_one_path():
    """The distinctness invariant lives on `DispatchGroup` itself, not only
    on `build_group()` -- a `DispatchGroup` constructed directly (bypassing
    the builder) must not be able to skip it either."""
    with pytest.raises(ValueError):
        run_artifacts.DispatchGroup(
            prompt=Path("run/main-c1-dev-prompt_claude_sonnet_high.txt"),
            out=Path("run/main-c1-dev-log_claude_sonnet_high.log"),
            log=Path("run/main-c1-dev-log_claude_sonnet_high.log"),
        )


def test_the_recurrence_judge_names_its_own_group_beside_the_reviewer():
    """The judge dispatches as review kind, index 1, in the reviewer's own
    phase and cycle; its suffix keeps it off the reviewer's files (§3.275)."""
    from reasona import recurrence_judge

    def group(suffix):
        return run_artifacts.build_group(run_artifacts.DispatchDescriptor(
            rundir=Path("/r"), phase="main", cycle="c2", kind="review", index=1,
            suffix=suffix, model="claude:opus:high",
        ))

    judge = group((recurrence_judge.ROLE,))
    assert judge.out == Path("/r/main-c2-review1-recurrence-out_claude_opus_high.txt")
    assert set(judge.paths()).isdisjoint(group(()).paths())
