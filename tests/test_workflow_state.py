"""Which GitHub gates this run must wait on -- asked of GitHub, by name.

The `.github/workflows/` scan this replaces could not answer the question
it was being asked. `gh workflow disable` leaves the file exactly where it
was, so a file on disk never meant GitHub would run it. And matching the
file's own text guessed at the gate's identity: project-e's compliance workflow
is called `Claude Code Review`, which the old `(?i)compliance` pattern
matched only if the word happened to appear somewhere in the body.
"""

from pathlib import Path

import pytest

from reasona import gh_review, gh_review_watch as watch


def _reply(*workflows):
    import json
    return json.dumps({"workflows": list(workflows)})


def _wf(name, state="active", path=None):
    return {"name": name, "path": path or f".github/workflows/{name.lower()}.yml", "state": state}


BOTH = _reply(
    _wf("CI"),
    _wf("Reasona - Bugbot Analysis"),
    _wf("Reasona - Compliance Review"),
)


def _gh(out=BOTH, code=0):
    def _run(args, work_dir, *, timeout=30):
        return code, out, "" if code == 0 else "gh: Bad Gateway (HTTP 502)"
    return _run


# --- the naming contract --------------------------------------------------------


@pytest.mark.parametrize("name, gate", [
    ("Reasona - Bugbot Analysis", "bugbot"),
    ("Reasona - Compliance Review", "compliance"),
    ("reasona - bugbot", "bugbot"),          # case is not the contract
    ("Reasona-Compliance Review", "compliance"),   # nor is the spacing
    ("Reasona  -  BugBot Analysis", "bugbot"),
])
def test_a_reasona_prefixed_workflow_names_the_gate_it_serves(name, gate):
    assert watch.gate_for_workflow(name) == gate


@pytest.mark.parametrize("name", [
    "Claude BugBot",                # project-e's own name before the rename
    "Claude Code Review",
    "CI",
    "Compliance Review",            # right words, no prefix -- not ours
    "Bugbot Analysis",
    "Reasona - Release",            # our prefix, not a gate we know
    "Not Reasona - Bugbot",         # prefix must START the name
    "",
])
def test_anything_else_names_no_gate(name):
    """The prefix is a declaration, not a hint. A workflow that merely
    mentions bugbot is somebody else's -- the old scan's willingness to
    claim those is what made gate detection guesswork."""
    assert watch.gate_for_workflow(name) is None


# --- active_gates(): asked of GitHub, never of the tree -------------------------


def test_it_reports_the_gates_github_will_actually_run(monkeypatch, tmp_path):
    monkeypatch.setattr(watch, "run_gh", _gh())
    assert watch.active_gates("o", "r", tmp_path) == {"compliance": True, "bugbot": True}


def test_a_disabled_workflow_is_not_a_gate(monkeypatch, tmp_path):
    """`gh workflow disable` leaves the file in place, which is why the
    tree could never answer this. Both flavours of disabled count."""
    monkeypatch.setattr(watch, "run_gh", _gh(_reply(
        _wf("Reasona - Bugbot Analysis", "disabled_manually"),
        _wf("Reasona - Compliance Review", "disabled_inactivity"),
    )))
    assert watch.active_gates("o", "r", tmp_path) == {"compliance": False, "bugbot": False}


def test_a_gate_absent_from_the_list_was_excluded_on_purpose(monkeypatch, tmp_path):
    monkeypatch.setattr(watch, "run_gh", _gh(_reply(_wf("CI"), _wf("Reasona - Bugbot Analysis"))))
    assert watch.active_gates("o", "r", tmp_path) == {"compliance": False, "bugbot": True}


def test_a_repo_with_no_workflows_at_all_has_no_gates(monkeypatch, tmp_path):
    monkeypatch.setattr(watch, "run_gh", _gh(_reply()))
    assert watch.active_gates("o", "r", tmp_path) == {"compliance": False, "bugbot": False}


def test_the_tree_is_never_consulted(monkeypatch, tmp_path):
    """A workflow file present on disk but absent from GitHub's list must
    not resurrect the gate. The file was only ever a proxy for a question
    GitHub answers directly."""
    d = tmp_path / ".github" / "workflows"
    d.mkdir(parents=True)
    (d / "bugbot.yml").write_text("name: Reasona - Bugbot Analysis\non: pull_request\n")
    monkeypatch.setattr(watch, "run_gh", _gh(_reply(_wf("CI"))))
    assert watch.active_gates("o", "r", tmp_path)["bugbot"] is False


# --- a failed query is a failed run, not a silent downgrade ---------------------


@pytest.mark.parametrize("stub", [
    _gh(code=1),
    _gh(out="not json"),
    _gh(out='{"workflows":"nope"}'),
])
def test_an_unanswerable_query_raises_rather_than_dropping_every_gate(stub, monkeypatch, tmp_path):
    """`run_gh` already retries a transient failure. One that survives that
    means GitHub is unreachable -- and every poll of this watch goes through
    the same `gh api`, so there is no version of this run that works. Reading
    it as "no gates configured" would pass a PR by claiming checks that were
    never asked for do not apply."""
    monkeypatch.setattr(watch, "run_gh", stub)
    with pytest.raises(watch.FetchError) as e:
        watch.active_gates("o", "r", tmp_path)
    assert "workflow" in str(e.value).lower()


def test_the_failure_names_the_repository_it_could_not_read(monkeypatch, tmp_path):
    monkeypatch.setattr(watch, "run_gh", _gh(code=1))
    with pytest.raises(watch.FetchError) as e:
        watch.active_gates("owner", "repo", tmp_path)
    assert "owner/repo" in str(e.value)


# --- the interval between re-dispatches ----------------------------------------


def test_a_check_is_not_re_dispatched_again_before_the_interval_elapses(monkeypatch, tmp_path):
    """A rerun needs time to actually run. Re-dispatching on the next poll
    spends the whole budget in under a minute, each attempt re-reading the
    same crash."""
    monkeypatch.setattr(watch, "classify_ci_failure", lambda c, l: watch.CiFailure.INFRA)
    monkeypatch.setattr(gh_review._shell, "run",
                        lambda cmd, wd, **kw: (0, "9001\n", "") if cmd[:3] == ["gh", "run", "list"] else (0, "", ""))
    monkeypatch.setattr(gh_review, "_current_branch", lambda _w: "b")

    now = [1000.0]
    counts, last = {}, {}
    checks = [{"name": "bugbot", "conclusion": "FAILURE"}]

    def plan():
        return gh_review.plan_ci_response(
            Path(tmp_path), checks, rerun_counts=counts, rerun_at=last,
            max_reruns=5, rerun_interval_s=300, now_fn=lambda: now[0],
        )

    assert plan().rerun == ["bugbot"]
    now[0] += 60
    assert plan().rerun == []
    assert plan().unresolved == []      # waiting is not a verdict
    now[0] += 240
    assert plan().rerun == ["bugbot"]
    assert counts["bugbot"] == 2        # the wait cost no budget


def test_the_interval_is_a_five_minute_cap_on_both_watching_pipelines():
    from reasona import config_file

    for scope in (config_file.RUN_PLAN, config_file.SHIP_PLAN):
        assert scope.defaults["gh_rerun_interval_s"] == 300
    assert "gh_rerun_interval_s" not in config_file.MAKE_PLAN.defaults
