import re
from pathlib import Path

from reasona import pr_cycle
from reasona.finding_adapter import ReviewResult, RoleStatus, parse_text_contract
from reasona.model_config import ResolvedModel
from reasona.pr_cycle import RoleRunResult, run_pr_cycle

_RESOLVED = {
    "dev": ResolvedModel("dev", "sonnet", "claude", "high", "default"),
    "review": ResolvedModel("review", "opus", "claude", "high", "default"),
    "recheck": ResolvedModel("recheck", "sonnet", "claude", "medium", "default"),
    "bugbot": ResolvedModel("bugbot", "deepseek-v4-pro", "kilo", "high", "default"),
    "compliance": ResolvedModel("compliance", "sonnet", "claude", "high", "default"),
    "dev_escalation": ResolvedModel("dev_escalation", "opus", "claude", "high", "default"),
}

PASS_TEXT = "VERDICT: PASS\n"
MUST_FIX_TEXT = (
    "MUST_FIX:\n"
    "- [HIGH] src/a.rs:10 foo\n"
    "  || contract: c\n"
    "  || scenario: s\n"
    "  || fix: f\n"
    "\nVERDICT: FAIL\n"
)


def _recording_role_fn(script):
    calls = []

    def _fn(*, workdir, role, title, prompt, model, rundir, cycle, label=None, port=None, files=None):
        calls.append({
            "role": role, "title": title, "prompt": prompt, "model": model.model,
            "cycle": cycle, "files": files,
        })
        idx = len(calls) - 1
        result = script[idx] if idx < len(script) else parse_text_contract(PASS_TEXT)
        return RoleRunResult(role=role, cycle=cycle, review_result=result, raw_output_path=Path("/dev/null"))

    _fn.calls = calls
    return _fn




_FIX_THEN_PASS = [
    parse_text_contract(MUST_FIX_TEXT),           # review c1
    ReviewResult(role_status=RoleStatus.COMPLETE),  # dev fix
    parse_text_contract(PASS_TEXT),               # review/recheck c2
    parse_text_contract(PASS_TEXT),               # bugbot
    parse_text_contract(PASS_TEXT),               # compliance
]


def test_bounded_route_uses_the_recheck_model_and_prompt(tmp_path, rust_dev_prompts, monkeypatch):
    monkeypatch.setattr(pr_cycle, "_safe_recheck_route", lambda *a, **k: "BOUNDED")
    fn = _recording_role_fn(_FIX_THEN_PASS)

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )

    assert result.verdict == "PASS"
    reviewer_calls = [c for c in fn.calls if c["role"] == "reviewer"]
    assert reviewer_calls[0]["model"] == "opus"        # full review, expensive model
    assert reviewer_calls[1]["model"] == "sonnet"      # bounded recheck, cheaper model
    assert "recheck" in reviewer_calls[1]["title"]
    # the bounded prompt states the confirm+regression contract and carries
    # the exact findings being confirmed, verbatim
    assert "BOUNDED recheck" in reviewer_calls[1]["prompt"]
    assert "|| contract: c" in reviewer_calls[1]["prompt"]


def test_dev_fix_dispatch_carries_the_manifest_files_as_owned_files(tmp_path, rust_dev_prompts, monkeypatch):
    """Real incident (project-e plan 49 PR2, 2026-08-22, docs/ARCHITECTURE.md
    §3.21): the former framework's own janitor attributes a completed task's work by
    `git diff` scoped to `owned_files` when no commit matches by task id.
    Passing `run_pr_cycle(files=...)` through to the dev-fix dispatch's
    `run_role_fn(files=...)` (-> `write_role_plan`'s `files:` step field ->
    the former framework's `Task.owned_files`) is what gives that fallback real ground
    to stand on."""
    monkeypatch.setattr(pr_cycle, "_safe_recheck_route", lambda *a, **k: "BOUNDED")
    fn = _recording_role_fn(_FIX_THEN_PASS)
    manifest_files = ["src/a.rs", "src/b.rs"]

    result = run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn, files=manifest_files,
    )

    assert result.verdict == "PASS"
    dev_calls = [c for c in fn.calls if c["role"] == "backend"]
    assert len(dev_calls) == 1
    assert dev_calls[0]["files"] == manifest_files


def test_full_route_keeps_the_expensive_review_model(tmp_path, rust_dev_prompts, monkeypatch):
    monkeypatch.setattr(pr_cycle, "_safe_recheck_route", lambda *a, **k: "FULL")
    fn = _recording_role_fn(_FIX_THEN_PASS)

    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )

    reviewer_calls = [c for c in fn.calls if c["role"] == "reviewer"]
    assert [c["model"] for c in reviewer_calls] == ["opus", "opus"]
    assert "BOUNDED recheck" not in reviewer_calls[1]["prompt"]


def test_route_defaults_to_full_outside_a_git_repo(tmp_path):
    """`tmp_path` is not a git repo, so routing is unanswerable -- the
    conservative answer is FULL, never a narrowed review on an unverified
    premise."""
    assert pr_cycle._safe_recheck_route(tmp_path, "deadbeef", {"src/a.rs"}) == "FULL"


def test_route_defaults_to_full_when_pre_fix_head_is_unknown(tmp_path):
    assert pr_cycle._safe_recheck_route(tmp_path, None, {"src/a.rs"}) == "FULL"


def test_route_defaults_to_full_when_no_finding_files(tmp_path):
    assert pr_cycle._safe_recheck_route(tmp_path, "deadbeef", set()) == "FULL"


def test_scan_bounded_route_restricts_scope_in_the_prompt(tmp_path, rust_dev_prompts, monkeypatch):
    monkeypatch.setattr(pr_cycle, "_safe_recheck_route", lambda *a, **k: "BOUNDED")
    monkeypatch.setattr(pr_cycle, "_changed_files", lambda *a, **k: {"src/a.rs"})
    script = [
        parse_text_contract(PASS_TEXT),   # review c1 passes straight away
        parse_text_contract(MUST_FIX_TEXT),  # bugbot c1
        parse_text_contract(PASS_TEXT),   # compliance c1
        ReviewResult(role_status=RoleStatus.COMPLETE),  # dev fix
        parse_text_contract(PASS_TEXT),   # bugbot c2
        parse_text_contract(PASS_TEXT),   # compliance c2
    ]
    fn = _recording_role_fn(script)

    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )

    bugbot_calls = [c for c in fn.calls if c["role"] == "bugbot"]
    assert "SCOPE RESTRICTION" not in bugbot_calls[0]["prompt"]
    assert "SCOPE RESTRICTION" in bugbot_calls[1]["prompt"]
    assert "- src/a.rs" in bugbot_calls[1]["prompt"]


def test_cycles_log_is_written_for_every_dispatch_and_decision(tmp_path, rust_dev_prompts, monkeypatch):
    from reasona import cycles_log

    monkeypatch.setattr(pr_cycle, "_safe_recheck_route", lambda *a, **k: "FULL")
    fn = _recording_role_fn(_FIX_THEN_PASS)

    run_pr_cycle(
        workdir=tmp_path, pr_title="PR 1", resolved=_RESOLVED, rundir=tmp_path / "run",
        profile="rust-dev", run_role_fn=fn,
    )

    rows = cycles_log.read_records(tmp_path)
    dispatches = [r for r in rows if r.get("kind") != "decision"]
    decisions = [r for r in rows if r.get("kind") == "decision"]

    assert [r["role"] for r in dispatches] == [
        "reviewer", "backend", "reviewer", "bugbot", "compliance",
    ]
    assert [d["action"] for d in decisions] == ["spawn_fix", "pass", "pass"]
    # the review that found something records its finding key, so attribution
    # can later ask which role caught it first
    first = dispatches[0]
    assert first["must_fix_count"] == 1
    assert first["findings"][0]["path"] == "src/a.rs"


def test_the_path_given_to_the_agent_is_absolute(tmp_path, monkeypatch):
    """The agent runs in a per-task worktree, so a relative path in its
    instructions resolves against THAT tree -- observed: it wrote into its own
    worktree, spent its remaining turns hunting for the file the driver was
    asking about, and died on `error_max_turns` while the driver reported
    ERROR. (The turn budget itself is `reasona.agent.budget`'s concern,
    covered by that module's own tests -- PR 5 only has to thread the role
    through to the new dispatcher, not re-verify the budget table.)
    """
    from reasona.agent import dispatch as agent_dispatch
    from reasona import pr_cycle as pc

    seen = {}

    def fake_run(*, role, prompt, model, workdir, log_path, timeout=None, port=8052):
        seen["prompt"] = prompt
        marker = "to the file `"
        start = prompt.index(marker) + len(marker)
        seen["path"] = prompt[start:prompt.index("`", start)]
        Path(seen["path"]).write_text(PASS_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run)
    monkeypatch.chdir(tmp_path)

    r = pc.run_role(
        workdir=Path("."), role="reviewer", title="t", prompt="p",
        model=_RESOLVED["review"], rundir=Path("./run"), cycle=1,
    )

    assert Path(seen["path"]).is_absolute()
    assert r.review_result.gate() == "PASS"


def test_run_role_forwards_the_role_name_to_the_dispatcher(tmp_path, monkeypatch):
    """`run_role()` no longer picks a timeout itself -- it forwards `role` to
    `reasona.agent.dispatch.run_role`, which resolves dev-vs-review
    timeouts on its own (covered by that module's own tests). This only
    checks the role name travels unchanged."""
    from reasona.agent import dispatch as agent_dispatch
    from reasona import pr_cycle as pc

    seen = {}

    def fake_run(*, role, prompt, model, workdir, log_path, timeout=None, port=8052):
        seen["role"] = role
        return agent_dispatch.DispatchResult(returncode=1, stderr_tail="no output")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run)

    pc.run_role(
        workdir=tmp_path, role="backend", title="t", prompt="p",
        model=_RESOLVED["dev"], rundir=tmp_path / "run", cycle=1,
    )
    assert seen["role"] == "backend"

    pc.run_role(
        workdir=tmp_path, role="reviewer", title="t", prompt="p",
        model=_RESOLVED["review"], rundir=tmp_path / "run", cycle=1,
    )
    assert seen["role"] == "reviewer"


def test_a_missing_output_file_records_why_not_just_that(tmp_path, monkeypatch):
    """`cycle_gate` collapses every ERROR into the same abort string, so an
    agent that died on its turn budget and one whose adapter was
    misconfigured read identically. The run's exit code and stderr tail are
    the only diagnostic available once the artifact is absent."""
    from reasona.agent import dispatch as agent_dispatch
    from reasona import pr_cycle as pc

    monkeypatch.setattr(
        agent_dispatch, "run_role",
        lambda **k: agent_dispatch.DispatchResult(
            returncode=1, stderr_tail="agent exhausted its turn budget"),
    )

    r = pc.run_role(
        workdir=tmp_path, role="reviewer", title="t", prompt="p",
        model=_RESOLVED["review"], rundir=tmp_path / "run", cycle=1,
    )

    assert r.review_result.role_status.value == "ERROR"
    assert "exit=1" in r.error_detail
    assert "turn budget" in r.error_detail


def test_a_nonzero_exit_with_real_output_is_recorded_but_not_reclassified(tmp_path, monkeypatch):
    """Real incident (project-e plan 49 PR2, 2026-08-22): the old `legacy run`'s
    post-agent merge-back step could fail AFTER the agent already wrote a
    legitimate output file -- `run_role()` used to only ever look at
    `dispatch.returncode` when the output file was MISSING, so this kind
    of failure left no trace at all. The parsed result must still be
    returned as-is (the output text itself may be perfectly trustworthy);
    only `error_detail` should surface the exit code as a diagnostic."""
    from reasona.agent import dispatch as agent_dispatch
    from reasona import pr_cycle as pc

    def fake_run(*, role, prompt, model, workdir, log_path, timeout=None, port=8052):
        marker = "to the file `"
        start = prompt.index(marker) + len(marker)
        out_path = prompt[start:prompt.index("`", start)]
        Path(out_path).write_text(PASS_TEXT)
        return agent_dispatch.DispatchResult(returncode=1, stderr_tail="merge-back to unit branch failed")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run)
    monkeypatch.chdir(tmp_path)

    r = pc.run_role(
        workdir=Path("."), role="dev", title="t", prompt="p",
        model=_RESOLVED["review"], rundir=Path("./run"), cycle=1,
    )

    assert r.review_result.gate() == "PASS"  # the parsed output is untouched
    assert "exit=1" in r.error_detail
    assert "merge-back" in r.error_detail


def test_a_zero_exit_with_output_has_no_error_detail(tmp_path, monkeypatch):
    from reasona.agent import dispatch as agent_dispatch
    from reasona import pr_cycle as pc

    def fake_run(*, role, prompt, model, workdir, log_path, timeout=None, port=8052):
        out_path = tmp_path / "run" / "dev-c1.raw.txt"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(PASS_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    monkeypatch.setattr(agent_dispatch, "run_role", fake_run)

    r = pc.run_role(
        workdir=tmp_path, role="dev", title="t", prompt="p",
        model=_RESOLVED["review"], rundir=tmp_path / "run", cycle=1,
    )

    assert r.error_detail is None


# --- PR 8: worktree guard for read-only roles --------------------------------

def _init_git_repo(path):
    import subprocess

    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.email", "t@t.test"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=str(path), check=True)
    (path / "a.txt").write_text("original\n")
    subprocess.run(["git", "add", "-A"], cwd=str(path), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(path), check=True)


def test_a_read_only_role_that_mutates_a_tracked_file_is_reverted_and_errored(tmp_path):
    from reasona.agent import dispatch as agent_dispatch
    from reasona import pr_cycle as pc

    repo = tmp_path / "repo"
    _init_git_repo(repo)

    def fake_run(*, role, prompt, model, workdir, log_path, timeout=None, port=8052):
        (workdir / "a.txt").write_text("mutated by a reviewer\n")
        marker = "to the file `"
        start = prompt.index(marker) + len(marker)
        out_path = prompt[start:prompt.index("`", start)]
        Path(out_path).write_text(PASS_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    import unittest.mock as mock
    with mock.patch.object(agent_dispatch, "run_role", fake_run):
        r = pc.run_role(
            workdir=repo, role="reviewer", title="t", prompt="p",
            model=_RESOLVED["review"], rundir=tmp_path / "run", cycle=1,
        )

    assert r.review_result.role_status.value == "ERROR"
    assert "reverted" in r.error_detail
    assert (repo / "a.txt").read_text() == "original\n"


def test_a_read_only_role_that_leaves_the_worktree_untouched_is_not_flagged(tmp_path):
    from reasona.agent import dispatch as agent_dispatch
    from reasona import pr_cycle as pc

    repo = tmp_path / "repo"
    _init_git_repo(repo)

    def fake_run(*, role, prompt, model, workdir, log_path, timeout=None, port=8052):
        marker = "to the file `"
        start = prompt.index(marker) + len(marker)
        out_path = prompt[start:prompt.index("`", start)]
        Path(out_path).write_text(PASS_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    import unittest.mock as mock
    with mock.patch.object(agent_dispatch, "run_role", fake_run):
        r = pc.run_role(
            workdir=repo, role="reviewer", title="t", prompt="p",
            model=_RESOLVED["review"], rundir=tmp_path / "run", cycle=1,
        )

    assert r.review_result.gate() == "PASS"
    assert r.error_detail is None


def test_a_dev_role_commit_is_never_reverted_by_the_guard(tmp_path):
    from reasona.agent import dispatch as agent_dispatch
    from reasona import pr_cycle as pc

    repo = tmp_path / "repo"
    _init_git_repo(repo)

    def fake_run(*, role, prompt, model, workdir, log_path, timeout=None, port=8052):
        import subprocess

        (workdir / "b.txt").write_text("added by dev\n")
        subprocess.run(["git", "add", "-A"], cwd=str(workdir), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "dev work"], cwd=str(workdir), check=True)
        marker = "to the file `"
        start = prompt.index(marker) + len(marker)
        out_path = prompt[start:prompt.index("`", start)]
        Path(out_path).write_text(PASS_TEXT)
        return agent_dispatch.DispatchResult(returncode=0, stderr_tail="")

    import unittest.mock as mock
    with mock.patch.object(agent_dispatch, "run_role", fake_run):
        r = pc.run_role(
            workdir=repo, role="backend", title="t", prompt="p",
            model=_RESOLVED["dev"], rundir=tmp_path / "run", cycle=1,
        )

    assert r.error_detail is None
    assert (repo / "b.txt").read_text() == "added by dev\n"
