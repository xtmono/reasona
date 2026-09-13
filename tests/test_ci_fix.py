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
        dispatch=lambda round_num, prompt: None, lead="fix it",
        budget=FixBudget(), stage="sync", limits=lambda: {},
        subject="pr-1", what="sync CI",
    )

    assert any("formatter" in m and "sync CI" in m for m in reports), reports
