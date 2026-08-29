import subprocess
from pathlib import Path

from reasona import ci_gate


def _repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    (repo / "a.txt").write_text("v1\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
        cwd=repo, check=True,
    )
    return repo


def _commit(repo, content):
    (repo / "a.txt").write_text(content)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "fix"],
        cwd=repo, check=True,
    )


def _head(repo):
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()


def test_default_timeouts_match_the_dev_ralf_parity_agreement():
    """docs/ARCHITECTURE.md §3.22 -- fast/full CI gate timeouts agreed with
    dev-ralf's own Bash-timeout guidance during a timeout-parity survey."""
    assert ci_gate.DEFAULT_FAST_TIMEOUT == 300
    assert ci_gate.DEFAULT_FULL_TIMEOUT == 1200


def test_run_fast_is_a_noop_when_unconfigured(tmp_path):
    repo = _repo(tmp_path)
    ok, tail = ci_gate.run_fast(repo, None, pre_fix_head=_head(repo))
    assert ok is True and tail == ""


def test_run_fast_passes_through_on_success(tmp_path):
    repo = _repo(tmp_path)
    pre = _head(repo)
    ok, _tail = ci_gate.run_fast(repo, "true", pre_fix_head=pre)
    assert ok is True


def test_run_fast_reverts_to_pre_fix_head_on_failure(tmp_path):
    repo = _repo(tmp_path)
    pre = _head(repo)
    _commit(repo, "broken\n")
    assert _head(repo) != pre

    ok, tail = ci_gate.run_fast(repo, "exit 1", pre_fix_head=pre)
    assert ok is False
    assert _head(repo) == pre  # reverted
    assert (repo / "a.txt").read_text() == "v1\n"


def test_run_fast_failure_output_is_captured(tmp_path):
    repo = _repo(tmp_path)
    pre = _head(repo)
    ok, tail = ci_gate.run_fast(repo, "echo compile-error-here && exit 1", pre_fix_head=pre)
    assert ok is False
    assert "compile-error-here" in tail


def test_run_fast_with_no_pre_fix_head_does_not_attempt_a_revert(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "broken\n")
    head_before = _head(repo)
    ok, _tail = ci_gate.run_fast(repo, "exit 1", pre_fix_head=None)
    assert ok is False
    assert _head(repo) == head_before  # nothing reverted -- no pre_fix_head given


def test_run_full_is_a_noop_when_unconfigured(tmp_path):
    repo = _repo(tmp_path)
    ok, tail = ci_gate.run_full(repo, None)
    assert ok is True and tail == ""


def test_run_full_reports_failure_without_reverting_anything(tmp_path):
    repo = _repo(tmp_path)
    pre = _head(repo)
    _commit(repo, "still here\n")
    after = _head(repo)

    ok, _tail = ci_gate.run_full(repo, "exit 1")
    assert ok is False
    assert _head(repo) == after  # run_full never reverts -- see its own docstring
    assert _head(repo) != pre


def test_is_markdown_only_true_when_every_file_is_md():
    assert ci_gate.is_markdown_only(["README.md", "docs/plan.md"]) is True


def test_is_markdown_only_true_for_the_markdown_extension_too():
    assert ci_gate.is_markdown_only(["notes.markdown"]) is True


def test_is_markdown_only_false_when_any_file_is_not_markdown():
    assert ci_gate.is_markdown_only(["README.md", "src/main.rs"]) is False


def test_is_markdown_only_false_when_files_list_is_empty_or_none():
    # No declared files is not known-markdown-only -- the safe default is
    # the normal ci.fast/ci.full gate, matching _is_docs_only()'s own
    # reasoning in pr_cycle.py.
    assert ci_gate.is_markdown_only([]) is False
    assert ci_gate.is_markdown_only(None) is False


# --- changed_files / classify_change: live-diff, three-way ------------------

def _base_repo(tmp_path):
    """A repo with a `base` ref at the initial commit -- the unit's own
    commits/uncommitted/untracked changes land AFTER this point, mirroring
    a PR unit worktree cut from `origin/main`."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    (repo / "README.md").write_text("v1\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
        cwd=repo, check=True,
    )
    subprocess.run(["git", "branch", "base"], cwd=repo, check=True)
    return repo


def _commit_file(repo, name, content):
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", name],
        cwd=repo, check=True,
    )


def test_changed_files_sees_a_committed_change_against_base(tmp_path):
    repo = _base_repo(tmp_path)
    _commit_file(repo, "docs/notes.md", "new\n")
    assert ci_gate.changed_files(repo, "base") == {"docs/notes.md"}


def test_changed_files_sees_uncommitted_and_untracked_too(tmp_path):
    repo = _base_repo(tmp_path)
    (repo / "README.md").write_text("edited, uncommitted\n")
    (repo / "scratch.md").write_text("untracked\n")
    assert ci_gate.changed_files(repo, "base") == {"README.md", "scratch.md"}


def test_changed_files_is_empty_when_nothing_changed(tmp_path):
    repo = _base_repo(tmp_path)
    assert ci_gate.changed_files(repo, "base") == set()


def test_changed_files_returns_empty_when_base_branch_cannot_be_resolved(tmp_path):
    repo = _base_repo(tmp_path)
    assert ci_gate.changed_files(repo, "no-such-branch") == set()


def test_classify_change_is_source_when_any_non_markdown_source_file_changed(tmp_path):
    repo = _base_repo(tmp_path)
    _commit_file(repo, "src/main.rs", "fn main() {}\n")
    assert ci_gate.classify_change(repo, "base") == "source"


def test_classify_change_is_doc_when_only_markdown_changed(tmp_path):
    repo = _base_repo(tmp_path)
    _commit_file(repo, "docs/notes.md", "new\n")
    assert ci_gate.classify_change(repo, "base") == "doc"


def test_classify_change_is_neither_for_config_only_changes(tmp_path):
    repo = _base_repo(tmp_path)
    _commit_file(repo, "config.json", "{}\n")
    assert ci_gate.classify_change(repo, "base") == "neither"


def test_classify_change_is_neither_when_nothing_changed(tmp_path):
    repo = _base_repo(tmp_path)
    assert ci_gate.classify_change(repo, "base") == "neither"


def test_classify_change_is_source_when_base_branch_is_none():
    # No base branch to diff against -- the safe default, matching
    # is_markdown_only()'s own "no info -> run the normal gate" rule.
    assert ci_gate.classify_change(Path("/nonexistent"), None) == "source"


def test_classify_change_recomputes_fresh_and_reacts_to_a_later_commit(tmp_path):
    """The whole point of a live-diff classification -- a unit that started
    markdown-only and later gained a source file must reclassify as
    source, not keep returning a stale "doc" from before that commit."""
    repo = _base_repo(tmp_path)
    _commit_file(repo, "docs/notes.md", "new\n")
    assert ci_gate.classify_change(repo, "base") == "doc"
    _commit_file(repo, "src/lib.rs", "// added by a later fix cycle\n")
    assert ci_gate.classify_change(repo, "base") == "source"
