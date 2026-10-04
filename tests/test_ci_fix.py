from pathlib import Path

from reasona import ci_fix, ci_gate, console
from reasona.cycle_gate import FixBudget


def _reports(monkeypatch) -> list[str]:
    reports: list[str] = []
    monkeypatch.setattr(console, "report", lambda subject, msg: reports.append(msg))
    return reports


# --- a formatting failure the gate absorbed leaves a trace ------------------

def test_a_run_the_formatter_amended_says_so(monkeypatch):
    """`CiRun.formatted` was set on every gate and read by nothing, though
    it existed so an operator could see a round saved rather than spent.
    Measured: across target-repo plan 56 PR-11/12, formatting
    failures fell to zero over 30 dispatches, and no log could say which
    gate had taken them."""
    reports = _reports(monkeypatch)
    ci = ci_gate.CiRun(ci_gate.CiOutcome.PASS, "", formatted=True)

    assert ci_fix.note_formatted(ci, subject="pr-1", what="cycle-0 CI") is ci
    assert any("formatter" in m and "cycle-0 CI" in m for m in reports), reports


def test_a_run_the_formatter_left_alone_says_nothing(monkeypatch):
    reports = _reports(monkeypatch)

    ci_fix.note_formatted(ci_gate.CiRun(ci_gate.CiOutcome.PASS, ""), subject="pr-1", what="cycle-0 CI")

    assert reports == []


def test_a_rerun_the_formatter_amended_says_so_too(monkeypatch):
    reports = _reports(monkeypatch)

    ci_fix.run_rounds(
        ci_gate.CiRun(ci_gate.CiOutcome.FAIL, "boom"),
        rerun=lambda: ci_gate.CiRun(ci_gate.CiOutcome.PASS, "", formatted=True),
        dispatch=lambda round_num, prompt, fail_log: None, lead="fix it",
        budget=FixBudget(), stage="sync", limits=lambda: {},
        subject="pr-1", what="sync CI",
    )

    assert any("formatter" in m and "sync CI" in m for m in reports), reports


# --- the failure a round answers is kept whole -------------------------------

#: A failing gate whose assertion sits outside the tail a prompt carries.
_OUTPUT = "".join(f"compile line {i}\n" for i in range(500)) + "panicked at src/x.rs:1:1\n" + "x" * 3000 + "\n"


def _one_round(preserve_dir):
    seen: list[tuple[str, str | None]] = []
    outcome = ci_fix.run_rounds(
        ci_gate.CiRun(ci_gate.CiOutcome.FAIL, _OUTPUT[-ci_gate.TAIL_BYTES:], output=_OUTPUT),
        rerun=lambda: ci_gate.CiRun(ci_gate.CiOutcome.PASS, ""),
        dispatch=lambda round_num, prompt, fail_log: seen.append((prompt, fail_log)),
        lead="fix it", budget=FixBudget(), stage="sync", limits=lambda: {},
        subject="pr-1", what="sync CI", preserve_dir=preserve_dir,
    )
    assert outcome.ci.passed
    return seen


def test_the_failure_a_round_answers_is_kept_whole_and_named_in_its_prompt(tmp_path):
    """target-repo plan 55's `audit_target_selection`: a gate
    failed once, the repair round's rerun passed, and nothing was
    discarded -- so only the prompt's 2KB tail was left of the failure."""
    [(prompt, fail_log)] = _one_round(tmp_path / "logs")

    assert fail_log is not None
    assert (tmp_path / "logs") in Path(fail_log).parents
    assert Path(fail_log).read_text() == _OUTPUT
    assert fail_log in prompt


def test_a_round_is_handed_the_first_error_its_tail_lost(tmp_path):
    """project-e plan 65-1 pr-24/pr-42: the error sat ahead of the coverage table
    that filled the tail, and each fix dev re-ran the gates to find it."""
    [(prompt, _)] = _one_round(tmp_path / "logs")

    assert "panicked at src/x.rs:1:1" not in _OUTPUT[-ci_gate.TAIL_BYTES:]
    assert "panicked at src/x.rs:1:1" in prompt


def test_a_prompt_without_a_first_error_carries_no_such_block():
    prompt = ci_fix.build_ci_fix_prompt("fix it", "the tail")
    assert "First error" not in prompt


def test_a_round_given_no_preserve_dir_keeps_nothing(tmp_path):
    [(prompt, fail_log)] = _one_round(None)

    assert fail_log is None
    assert "full output" not in prompt
    assert list(tmp_path.iterdir()) == []


# --- the failure a unit blocks on is kept whole -----------------------------

def test_the_failure_a_unit_blocks_on_is_kept_whole_and_named_in_its_summary(tmp_path):
    """cycle-0, sync and the pre-PR gate end a unit on their last failure,
    and nothing after them keeps it: target-repo plan 55's PR-7
    and PR-8 cycle-0 blocks left a 2KB tail of a failure no dev was shown."""
    ci = ci_gate.CiRun(ci_gate.CiOutcome.FAIL, _OUTPUT[-ci_gate.TAIL_BYTES:], output=_OUTPUT)

    text = ci_fix.block_summary(ci, tmp_path / "logs")

    [kept] = (tmp_path / "logs").iterdir()
    assert kept.read_text() == _OUTPUT
    assert f"(full output: {kept})" in text
    assert text.endswith(ci.tail[-500:])


def test_a_gate_that_did_not_fail_keeps_nothing(tmp_path):
    for ci in (
        ci_gate.CiRun(ci_gate.CiOutcome.PASS, ""),
        ci_gate.CiRun(ci_gate.CiOutcome.UNKNOWN, "timed out after 300s"),
    ):
        assert ci_fix.block_summary(ci, tmp_path / "logs") == ci.summary()
    failed = ci_gate.CiRun(ci_gate.CiOutcome.FAIL, "boom", output="boom")
    assert ci_fix.block_summary(failed, None) == failed.summary()
    assert list(tmp_path.iterdir()) == []
