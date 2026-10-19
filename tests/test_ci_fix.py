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


# --- a failure the host caused earns one rerun, not a dispatch ----------------

_HOST_OUTPUT = "error: couldn't create a temp dir: No space left on device (os error 28)\n"
_HOST = ci_gate.CiRun(ci_gate.CiOutcome.FAIL, _HOST_OUTPUT, output=_HOST_OUTPUT)
_CODE = ci_gate.CiRun(ci_gate.CiOutcome.FAIL, "error[E0308]: mismatched types\n")


def _rounds_over(runs, *, stop_on_wait=False):
    """`run_rounds()` from `runs[0]`, each rerun handing back the next."""
    reruns = iter(runs[1:])
    dispatched: list[int] = []
    waited: list[float] = []
    budget = FixBudget()

    def _wait(seconds):
        waited.append(seconds)
        return stop_on_wait

    outcome = ci_fix.run_rounds(
        runs[0], rerun=lambda: next(reruns),
        dispatch=lambda round_num, prompt, fail_log: dispatched.append(round_num),
        lead="fix it", budget=budget, stage="sync", limits=lambda: {},
        subject="pr-1", what="sync CI", wait=_wait,
    )
    return outcome, dispatched, waited, budget


def test_a_host_failure_that_clears_is_rerun_without_a_dispatch(monkeypatch):
    """target-repo plan 66-4 pr-58: the linker could not open
    Xcode's developer directory, a dev dispatch answered NO_CHANGE, and the
    rerun after it passed. Plan 64 met disk-full and SIGKILL the same way."""
    reports = _reports(monkeypatch)

    outcome, dispatched, waited, budget = _rounds_over([_HOST, ci_gate.CiRun(ci_gate.CiOutcome.PASS, "")])

    assert outcome.ci.passed
    assert dispatched == [] and outcome.rounds == 0
    assert waited == [ci_fix.HOST_RETRY_WAIT_SECONDS]
    assert budget.sync_cycles == 0 and budget.total_used == 0
    assert any("No space left on device" in m for m in reports), reports


def test_a_host_failure_that_persists_stops_without_a_dispatch(monkeypatch):
    """No edit fixes a full disk; the operator does. Stopping on the
    unchanged-failure rule instead would name a fix that never ran."""
    _reports(monkeypatch)

    outcome, dispatched, waited, budget = _rounds_over([_HOST, _HOST])

    assert outcome.stop is ci_fix.CiStop.HOST
    assert not outcome.ci.passed
    assert dispatched == [] and budget.total_used == 0
    assert waited == [ci_fix.HOST_RETRY_WAIT_SECONDS]
    assert "No space left on device" in ci_fix.host_block(outcome.ci)


def test_a_host_failure_that_turns_into_a_code_failure_is_fixed(monkeypatch):
    _reports(monkeypatch)

    outcome, dispatched, waited, budget = _rounds_over([_HOST, _CODE, ci_gate.CiRun(ci_gate.CiOutcome.PASS, "")])

    assert outcome.ci.passed
    assert dispatched == [1]
    assert budget.sync_cycles == 1


def test_a_code_failure_is_dispatched_without_a_wait(monkeypatch):
    _reports(monkeypatch)

    outcome, dispatched, waited, _budget = _rounds_over([_CODE, ci_gate.CiRun(ci_gate.CiOutcome.PASS, "")])

    assert outcome.ci.passed and outcome.stop is ci_fix.CiStop.PASSED
    assert dispatched == [1] and waited == []


def test_a_host_failure_after_a_fix_earns_its_own_rerun(monkeypatch):
    """Each host failure gets its one rerun: one met after a fix round is
    not charged against the rerun an earlier one already had."""
    _reports(monkeypatch)
    passed = ci_gate.CiRun(ci_gate.CiOutcome.PASS, "")

    outcome, dispatched, waited, _budget = _rounds_over([_HOST, _CODE, _HOST, passed])

    assert outcome.ci.passed
    assert dispatched == [1]
    assert len(waited) == 2


def test_a_stop_during_the_wait_reruns_nothing(monkeypatch):
    _reports(monkeypatch)

    outcome, dispatched, waited, _budget = _rounds_over([_HOST], stop_on_wait=True)

    assert outcome.stop is ci_fix.CiStop.HOST and outcome.ci is _HOST
    assert dispatched == []


def test_the_unchanged_and_budget_stops_keep_their_names(monkeypatch):
    _reports(monkeypatch)

    repeat, _d, _w, _b = _rounds_over([_CODE, _CODE])
    assert repeat.stop is ci_fix.CiStop.REPEAT

    budget = FixBudget()
    budget.sync_cycles = 99
    exhausted = ci_fix.run_rounds(
        _CODE, rerun=lambda: _CODE, dispatch=lambda *a: None, lead="fix it",
        budget=budget, stage="sync", limits=lambda: {}, subject="pr-1", what="sync CI",
    )
    assert exhausted.stop is ci_fix.CiStop.BUDGET
