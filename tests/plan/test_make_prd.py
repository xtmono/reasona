import subprocess
from pathlib import Path

import pytest

from reasona import cli
from reasona.plan import make_prd, orchestrate
from reasona.plan.roles import parse_reformat_result, reformat_prompt

SOURCE = """# Sample free-form PRD

PR-1: add part one. Touches src/p1.py.
PR-2: add part two, after PR-1. Touches src/p2.py.
"""


def _plan(n: int) -> str:
    """A strict plan with `n` chained units -- what a good pass writes."""
    units = "".join(
        f'  - index: {i}\n    title: "Add part {i}"\n    type: feat\n'
        f"    depends_on: [{i - 1}]\n    files: [src/p{i}.py]\n" if i > 1 else
        '  - index: 1\n    title: "Add part 1"\n    type: feat\n    depends_on: []\n    files: [src/p1.py]\n'
        for i in range(1, n + 1)
    )
    sections = "".join(
        f"\n## PR {i}: Add part {i}\n\n**Items**:\n- [ ] do part {i}\n\n**Design / cross-PR notes**: notes\n\n"
        "**Tests (positive + negative)**: tests\n\n**Rollback**: revert\n"
        for i in range(1, n + 1)
    )
    return f"---\nplan: sample\nindex_family: arabic\npr_units:\n{units}---\n{sections}"


def _result(baseline, files, *, result="PASS", changes="restructured") -> str:
    return (
        f"=== reasona-plan-dev RESULT ===\nRESULT: {result}\nCHANGES: {changes}\n"
        f"BASELINE: {baseline}\nFILES: {', '.join(files)}\n=== END ==="
    )


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)  # no markdown lint on this machine's PATH
    root = tmp_path / "repo"
    root.mkdir()
    for args in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "Test"]):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)
    (root / "README.md").write_text("hello\n", encoding="utf-8")
    (root / ".gitignore").write_text(".reasona/\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True, capture_output=True)
    return root


@pytest.fixture
def source(tmp_path) -> Path:
    path = tmp_path / "prd.md"
    path.write_text(SOURCE, encoding="utf-8")
    return path


def _fake(monkeypatch, passes):
    """`dispatch_role()` stand-in: call N writes `passes[N]`'s files into the
    staging directory and answers with its RESULT block."""
    calls: list[dict] = []

    def fake(*, prompt, paths, **kw):
        files, answer = passes[len(calls)]
        calls.append({"prompt": prompt, **kw})
        for name, body in files.items():
            (paths.rundir / make_prd.STAGING / name).write_text(body, encoding="utf-8")
        return answer

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    return calls


def test_a_reformatted_plan_that_passes_every_check_lands_in_out(repo, source, tmp_path, monkeypatch):
    calls = _fake(monkeypatch, [({"09-sample.md": _plan(2)}, _result(2, ["09-sample.md"]))])
    out = tmp_path / "out"

    result = make_prd.run(source, workdir=repo, out_dir=out)

    assert result.passed, result.reason
    assert (out / "09-sample.md").read_text(encoding="utf-8") == _plan(2)
    assert result.written == [(out / "09-sample.md", 2, 2)]
    assert len(calls) == 1
    assert source.read_text(encoding="utf-8") == SOURCE


def test_a_clean_plan_lands_with_no_advisories(repo, source, tmp_path, monkeypatch):
    _fake(monkeypatch, [({"09-sample.md": _plan(2)}, _result(2, ["09-sample.md"]))])

    result = make_prd.run(source, workdir=repo, out_dir=tmp_path / "out")

    assert result.advisories == {}
    assert "ADVISORY" not in result.render()


def test_a_delivered_plan_reports_its_advisories_and_is_left_as_written(repo, source, tmp_path, monkeypatch):
    """64-plan: advisories used to surface first as a BLOCKING refine-plan
    review finding, a cycle later than the operator could have acted."""
    shared = _plan(2).replace("files: [src/p1.py]", "files: [docs/x.md]").replace("files: [src/p2.py]", "files: [docs/x.md]")
    _fake(monkeypatch, [({"09-sample.md": shared}, _result(2, ["09-sample.md"]))])
    out = tmp_path / "out"

    result = make_prd.run(source, workdir=repo, out_dir=out)

    assert result.passed, result.reason
    assert (out / "09-sample.md").read_text(encoding="utf-8") == shared
    [hit] = result.advisories[out / "09-sample.md"]
    assert "PR 2 depends_on 1 shares only non-source" in hit
    assert f"ADVISORY: {hit}" in result.render()


def test_a_count_off_the_baseline_goes_back_to_the_dev(repo, source, tmp_path, monkeypatch):
    calls = _fake(monkeypatch, [
        ({"09-sample.md": _plan(1)}, _result(2, ["09-sample.md"])),
        ({"09-sample.md": _plan(2)}, _result(2, ["09-sample.md"])),
    ])

    result = make_prd.run(source, workdir=repo, out_dir=tmp_path / "out")

    assert result.passed, result.reason
    assert len(calls) == 2
    assert "dropped, duplicated or invented" not in calls[0]["prompt"]
    assert "dropped, duplicated or invented" in calls[1]["prompt"]


def test_a_file_with_no_manifest_goes_back_to_the_dev(repo, source, tmp_path, monkeypatch):
    calls = _fake(monkeypatch, [
        ({"09-sample.md": "just prose\n"}, _result(2, ["09-sample.md"])),
        ({"09-sample.md": _plan(2)}, _result(2, ["09-sample.md"])),
    ])

    result = make_prd.run(source, workdir=repo, out_dir=tmp_path / "out")

    assert result.passed, result.reason
    assert "no manifest" in calls[1]["prompt"]


def test_a_plan_still_failing_after_its_fix_passes_writes_nothing(repo, source, tmp_path, monkeypatch):
    (repo / ".reasona").mkdir()
    (repo / ".reasona" / "reasona.yml").write_text("refine_plan:\n  format_fixes: 1\n", encoding="utf-8")
    wrong = ({"09-sample.md": _plan(1)}, _result(2, ["09-sample.md"]))
    calls = _fake(monkeypatch, [wrong, wrong])
    out = tmp_path / "out"

    result = make_prd.run(source, workdir=repo, out_dir=out)

    assert not result.passed
    assert len(calls) == 2
    assert "by your own BASELINE" in result.reason
    assert not out.exists()


def test_a_dispatch_that_edits_the_repository_fails_and_is_not_reverted(repo, source, tmp_path, monkeypatch):
    def fake(*, paths, **kw):
        (paths.rundir / make_prd.STAGING / "09-sample.md").write_text(_plan(2), encoding="utf-8")
        (repo / "README.md").write_text("edited by the dispatch\n", encoding="utf-8")
        return _result(2, ["09-sample.md"])

    monkeypatch.setattr(orchestrate, "dispatch_role", fake)
    out = tmp_path / "out"

    result = make_prd.run(source, workdir=repo, out_dir=out)

    assert not result.passed
    assert "README.md" in result.reason
    assert (repo / "README.md").read_text(encoding="utf-8") == "edited by the dispatch\n"
    assert not out.exists()


def test_an_existing_file_in_out_is_never_overwritten(repo, source, tmp_path, monkeypatch):
    _fake(monkeypatch, [({"09-sample.md": _plan(2)}, _result(2, ["09-sample.md"]))])
    out = tmp_path / "out"
    out.mkdir()
    (out / "09-sample.md").write_text("the operator's own\n", encoding="utf-8")

    result = make_prd.run(source, workdir=repo, out_dir=out)

    assert not result.passed
    assert "refusing to overwrite" in result.reason
    assert (out / "09-sample.md").read_text(encoding="utf-8") == "the operator's own\n"


def test_a_dev_reporting_fail_ends_the_run_without_a_fix_pass(repo, source, tmp_path, monkeypatch):
    calls = _fake(monkeypatch, [({}, _result(0, [], result="FAIL", changes="not a decomposed plan"))])

    result = make_prd.run(source, workdir=repo, out_dir=tmp_path / "out")

    assert not result.passed
    assert "not a decomposed plan" in result.reason
    assert len(calls) == 1


def test_a_file_an_earlier_run_staged_is_cleared_first(repo, source, tmp_path, monkeypatch):
    stale = make_prd.paths_for(source.resolve(), repo.resolve()).rundir / make_prd.STAGING
    stale.mkdir(parents=True)
    (stale / "old.md").write_text("from an earlier run\n", encoding="utf-8")
    _fake(monkeypatch, [({"09-sample.md": _plan(2)}, _result(2, ["09-sample.md"]))])

    result = make_prd.run(source, workdir=repo, out_dir=tmp_path / "out")

    assert result.passed, result.reason
    assert not (tmp_path / "out" / "old.md").exists()


def test_its_dispatches_are_logged_under_their_own_stage(repo, source, tmp_path, monkeypatch):
    calls = _fake(monkeypatch, [({"09-sample.md": _plan(2)}, _result(2, ["09-sample.md"]))])

    make_prd.run(source, workdir=repo, out_dir=tmp_path / "out")

    assert calls[0]["stage_name"] == make_prd.STAGE_NAME
    assert calls[0]["role"] == "dev"


def test_cli_exit_code_follows_the_result(repo, source, tmp_path, monkeypatch):
    _fake(monkeypatch, [
        ({"09-sample.md": _plan(2)}, _result(2, ["09-sample.md"])),
        ({}, _result(0, [], result="FAIL", changes="not a plan")),
    ])
    args = ["make-prd", str(source), "--workdir", str(repo), "--out", str(tmp_path / "out")]

    assert cli.main(args) == 0
    assert (tmp_path / "out" / "09-sample.md").is_file()
    assert cli.main(args) == 1


def test_parse_reformat_result_reads_the_baseline_and_the_files():
    result = parse_reformat_result(_result(3, ["a.md", "b.md"]))

    assert result.dev.result == "PASS"
    assert result.baseline == 3
    assert result.files == ["a.md", "b.md"]


def test_an_unreadable_baseline_is_none_not_zero():
    text = "=== reasona-plan-dev RESULT ===\nRESULT: PASS\nCHANGES: x\nBASELINE: some\nFILES:\n=== END ==="

    result = parse_reformat_result(text)

    assert result.baseline is None
    assert result.files == []


def test_reformat_prompt_carries_the_scope_and_the_violations_only_when_given(tmp_path):
    common = {
        "source_file": "/x/prd.md", "repo_root": "/x", "staging_dir": "/x/s", "out_dir": "/x/o",
        "result_path": "/x/r.txt", "workdir": tmp_path,
    }

    plain = reformat_prompt(**common)
    scoped = reformat_prompt(scope="doctor checks only", violations=["a.md: no manifest"], **common)

    assert "slice" not in plain and "failed these checks" not in plain
    assert "doctor checks only" in scoped
    assert "- a.md: no manifest" in scoped
    assert "/x/prd.md" in plain and "/x/s" in plain


def test_the_reformat_prompt_comes_from_the_named_profile(repo, source, tmp_path, monkeypatch):
    profile_dir = repo / ".reasona" / "prompts" / "house-plan"
    profile_dir.mkdir(parents=True)
    (profile_dir / "reformat.md").write_text("HOUSE-REFORMAT $source_file\n", encoding="utf-8")
    calls = _fake(monkeypatch, [({"09-sample.md": _plan(2)}, _result(2, ["09-sample.md"]))] * 2)

    named = make_prd.run(source, workdir=repo, out_dir=tmp_path / "named", profile_flag="house-plan")
    default = make_prd.run(source, workdir=repo, out_dir=tmp_path / "default")

    assert named.passed and default.passed
    assert "HOUSE-REFORMAT" in calls[0]["prompt"]
    assert "HOUSE-REFORMAT" not in calls[1]["prompt"]


def test_a_profile_with_no_reformat_prompt_fails_without_a_dispatch(repo, source, tmp_path, monkeypatch):
    calls = _fake(monkeypatch, [])

    result = make_prd.run(source, workdir=repo, out_dir=tmp_path / "out", profile_flag="no-such-plan")

    assert not result.passed
    assert "no-such-plan" in result.reason
    assert calls == []
