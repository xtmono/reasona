import subprocess
from pathlib import Path

import pytest

from reasona import ci_gate
from tests.procs import gone_within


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


def _gate_then_discard(repo, command, pre, *, preserve_dir=None, **kw):
    """The fix gate's own sequence: judge the fix, then throw away what failed."""
    run = ci_gate.run_fast(repo, command, pre_fix_head=pre, **kw)
    return ci_gate.discard(repo, run, pre_fix_head=pre, preserve_dir=preserve_dir)


def test_default_timeouts_match_the_dev_ralf_parity_agreement():
    """docs/ARCHITECTURE.md §3.22 -- fast/full CI gate timeouts agreed with
    dev-ralf's own Bash-timeout guidance during a timeout-parity survey."""
    assert ci_gate.DEFAULT_FAST_TIMEOUT == 300
    assert ci_gate.DEFAULT_FULL_TIMEOUT == 1200


def test_run_fast_is_a_noop_when_unconfigured(tmp_path):
    repo = _repo(tmp_path)
    run = ci_gate.run_fast(repo, None, pre_fix_head=_head(repo))
    assert run.passed is True and run.tail == ""


def test_run_fast_passes_through_on_success(tmp_path):
    repo = _repo(tmp_path)
    pre = _head(repo)
    run = ci_gate.run_fast(repo, "true", pre_fix_head=pre)
    assert run.passed is True


def test_a_discarded_fix_goes_back_to_pre_fix_head(tmp_path):
    repo = _repo(tmp_path)
    pre = _head(repo)
    _commit(repo, "broken\n")
    assert _head(repo) != pre

    run = _gate_then_discard(repo, "exit 1", pre)
    assert run.passed is False
    assert _head(repo) == pre  # reverted
    assert (repo / "a.txt").read_text() == "v1\n"


def test_run_fast_failure_output_is_captured(tmp_path):
    repo = _repo(tmp_path)
    pre = _head(repo)
    run = ci_gate.run_fast(repo, "echo compile-error-here && exit 1", pre_fix_head=pre)
    assert run.passed is False
    assert "compile-error-here" in run.tail


def test_a_failing_assertion_stays_in_the_tail_ahead_of_the_runners_stderr(tmp_path):
    """cargo prints each test binary's `Running` line to stderr and its
    failing assertion to stdout. Captured apart and joined stdout-first,
    every `Running` line landed after the assertion and filled the tail:
    target-repo plan 56's discarded test failures carried no
    `panicked at` in the 2KB a fix prompt gets."""
    repo = _repo(tmp_path)
    command = (
        'for i in $(seq 60); do echo "     Running tests/t$i.rs (target/debug/deps/t$i-0123456789abcdef)" >&2; done; '
        "echo \"thread 't60' panicked at tests/t60.rs:1:1: left != right\"; "
        "echo 'error: test failed, to rerun pass -p x --test t60' >&2; exit 101"
    )

    run = ci_gate.run_fast(repo, command, pre_fix_head=_head(repo))

    assert "panicked at tests/t60.rs" in run.tail
    assert run.tail.rstrip().endswith("--test t60")


def test_run_fast_with_no_pre_fix_head_does_not_attempt_a_revert(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "broken\n")
    head_before = _head(repo)
    run = ci_gate.run_fast(repo, "exit 1", pre_fix_head=None)
    assert run.passed is False
    assert _head(repo) == head_before  # nothing reverted -- no pre_fix_head given


def test_run_full_is_a_noop_when_unconfigured(tmp_path):
    repo = _repo(tmp_path)
    run = ci_gate.run_full(repo, None)
    assert run.passed is True and run.tail == ""


def test_run_full_reports_failure_without_reverting_anything(tmp_path):
    repo = _repo(tmp_path)
    pre = _head(repo)
    _commit(repo, "still here\n")
    after = _head(repo)

    run = ci_gate.run_full(repo, "exit 1")
    assert run.passed is False
    assert _head(repo) == after  # run_full never reverts -- see its own docstring
    assert _head(repo) != pre


@pytest.mark.parametrize("gate", ["fast", "full"])
def test_a_failing_gate_keeps_its_whole_output(tmp_path, gate):
    """project-e plan 65-1 pr-24: `make -j3` printed clippy's error first and
    coverage's table last, and `run_full()` kept only the last 2000 bytes
    -- the saved log and the fix prompt both lost the error."""
    repo = _repo(tmp_path)
    command = f"echo 'error: very complex type used'; python3 -c 'print(\"x\" * {ci_gate.TAIL_BYTES * 2})'; exit 1"
    run = (
        ci_gate.run_full(repo, command) if gate == "full"
        else ci_gate.run_fast(repo, command, pre_fix_head=None)
    )
    assert "error: very complex type used" not in run.tail
    assert run.output.startswith("error: very complex type used")


def test_a_passing_full_gate_keeps_its_output_too(tmp_path):
    run = ci_gate.run_full(_repo(tmp_path), "echo ok")
    assert run.passed is True
    assert run.output == "ok\n"


#: `make ci` running its gates with `-j3` (project-e plan 65-1 pr-24): clippy
#: fails first, coverage finishes last and owns the tail.
_PARALLEL_MAKE = (
    "    Checking target-engine v0.1.0\n"
    "warning: unused import\n"
    "error: very complex type used. Consider factoring parts into `type` definitions\n"
    "  --> services/engine/tests/streaming_inspection_wiring.rs:41:17\n"
    "   |\n"
    "41 |     let calls: Arc<Mutex<Vec<(String, Vec<u8>)>>> = Default::default();\n"
    "   = help: for further information visit https://rust-lang.github.io/rust-clippy\n"
    "\n"
    "error: could not compile `target-engine` (test \"streaming_inspection_wiring\") due to 1 previous error\n"
    "make[1]: *** [Makefile:159: clippy] Error 101\n"
    "make[1]: *** Waiting for unfinished jobs....\n"
    + "TOTAL  185614  9307  94.99%\n" * 80
    + "Coverage gate passed (minimum 60% lines).\n"
    "make: *** [ci] Error 2\n"
)


def _failed(output: str) -> ci_gate.CiRun:
    return ci_gate.CiRun(ci_gate.CiOutcome.FAIL, output[-ci_gate.TAIL_BYTES:], output=output)


def test_a_failure_names_its_make_target_and_first_error():
    run = _failed(_PARALLEL_MAKE)

    assert run.headline == (
        "target=clippy -- error: very complex type used. Consider factoring parts into `type` "
        "definitions --> services/engine/tests/streaming_inspection_wiring.rs:41:17"
    )
    assert run.first_error.splitlines()[0] == "target=clippy"
    assert run.first_error.splitlines()[1].startswith("error: very complex type used")
    assert "= help:" in run.first_error
    assert "could not compile" not in run.first_error


@pytest.mark.parametrize(("output", "expected"), [
    # make 3.81 prints the bare target
    ("error: boom\nmake[1]: *** [lint] Error 1\nmake: *** [ci] Error 2\n", "target=lint -- error: boom"),
    # a test runner, no make
    ("tests/a.py::t PASSED\nFAILED tests/a.py::u - AssertionError\n", "FAILED tests/a.py::u - AssertionError"),
    ("thread 'x' panicked at src/x.rs:1:1:\nleft == right\n", "thread 'x' panicked at src/x.rs:1:1:"),
    # a target with nothing error-shaped printed
    ("compiling\nmake: *** [build] Error 1\n", "target=build"),
    # go test: the failing test, not the package summary under it
    (
        "=== RUN   TestParse\n--- FAIL: TestParse (0.00s)\n    parse_test.go:42: got 3, want 4\nFAIL\n"
        "FAIL\texample.com/cfg\t0.012s\n",
        "--- FAIL: TestParse (0.00s)",
    ),
    # go build / go vet / golangci-lint: the first located diagnostic
    (
        "# example.com/cfg\n./parse.go:12:3: undefined: foo\nFAIL\texample.com/cfg [build failed]\n",
        "./parse.go:12:3: undefined: foo",
    ),
    ("ok  \texample.com/a\t0.01s\npanic: runtime error: index out of range [5] with length 3\n\ngoroutine 1 [running]:\n",
     "panic: runtime error: index out of range [5] with length 3"),
    # a package that failed with no test named: TestMain exiting non-zero
    ("ok  \texample.com/a\t0.01s\nFAIL\texample.com/cfg\t0.012s\n", "FAIL\texample.com/cfg\t0.012s"),
    # unittest
    ("test_a (m.T) ... ok\nFAIL: test_b (m.T)\n-----\nTraceback (most recent call last):\n", "FAIL: test_b (m.T)"),
])
def test_a_failure_headline_reads_each_shape(output, expected):
    assert _failed(output).headline == expected


def test_a_go_test_failure_carries_its_assertion_into_the_fix_prompt():
    """The headline names the test; the line that says what it got is the
    one a fix needs, and it is indented under it."""
    run = _failed(
        "ok  \texample.com/a\t0.01s\n--- FAIL: TestParse (0.00s)\n    parse_test.go:42: got 3, want 4\nFAIL\n"
        "FAIL\texample.com/cfg\t0.012s\n\nok  \texample.com/z\t0.02s\n"
    )

    assert run.first_error.splitlines()[:2] == ["--- FAIL: TestParse (0.00s)", "    parse_test.go:42: got 3, want 4"]
    assert "example.com/z" not in run.first_error


@pytest.mark.parametrize("output", [
    # passing go output, and words that only resemble a failure
    "=== RUN   TestParse\n--- PASS: TestParse (0.00s)\nPASS\nok  \texample.com/cfg\t0.012s\n",
    "    parse_test.go:42: retrying after a FAIL response\nexit status 3\n",
    "FAILURE_MODE=open\nexit status 3\n",
    # a path with a line and no column is a log line, not a diagnostic
    "server.go:88: listening on :8080\nexit status 3\n",
])
def test_output_that_only_resembles_a_failure_has_no_headline(output):
    assert _failed(output).headline == ""


def test_a_failure_with_nothing_error_shaped_has_no_headline():
    run = _failed("compiling\nexit status 3\n")
    assert run.headline == ""
    assert run.first_error == ""
    assert run.summary() == "failed: compiling\nexit status 3\n"


def test_the_summary_leads_with_the_headline_ahead_of_the_tail():
    run = _failed(_PARALLEL_MAKE)
    assert run.summary().startswith(f"failed [{run.headline}]: ")
    assert run.summary().endswith(run.tail[-500:])


def test_a_passing_run_has_no_headline():
    assert ci_gate.CiRun(ci_gate.CiOutcome.PASS, "error: printed by a passing test\n").headline == ""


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


# --- a timeout is not a verdict -------------------------------------------

def test_discard_does_not_revert_when_the_command_timed_out(tmp_path):
    """A timeout says the check did not finish, never that the code is bad.
    Reverting on it discards a fix on no evidence -- the 54-2 pr-1
    incident, where `make ci-fast` ran past its budget and a verified
    commit was thrown away."""
    repo = _repo(tmp_path)
    pre = _head(repo)
    _commit(repo, "the fix\n")
    fix = _head(repo)

    run = _gate_then_discard(repo, "sleep 5", pre, timeout=1)

    assert run.outcome is ci_gate.CiOutcome.UNKNOWN
    assert run.passed is False
    assert _head(repo) == fix  # kept -- nothing was proven about it
    assert run.discarded is None


def test_a_timed_out_check_takes_what_it_started_with_it(tmp_path):
    """project-e plan 65 pr-5: a timeout killed only `/bin/sh`, and the build it
    had started kept the build lock the next full CI then waited on."""
    repo = _repo(tmp_path)
    pidfile = tmp_path / "gc.pid"

    run = ci_gate.run_full(repo, f"sleep 30 & echo $! > {pidfile}; wait", timeout=1)

    assert run.outcome is ci_gate.CiOutcome.UNKNOWN
    assert gone_within(int(pidfile.read_text()), 3), "the check's child survived the timeout"


def test_a_timed_out_check_keeps_what_it_printed(tmp_path):
    """A timeout reported as one line left the fix role nothing to read;
    cargo names the lock it is waiting on before it waits."""
    repo = _repo(tmp_path)

    run = ci_gate.run_full(repo, "echo 'Blocking waiting for file lock'; sleep 30", timeout=1)

    assert run.tail == "Blocking waiting for file lock\ntimed out after 1s"


def test_a_timed_out_check_that_printed_nothing_says_only_that(tmp_path):
    run = ci_gate.run_full(_repo(tmp_path), "sleep 30", timeout=1)
    assert run.tail == "timed out after 1s"


def test_a_timed_out_formatter_takes_what_it_started_with_it(tmp_path):
    repo = _repo(tmp_path)
    pre = _head(repo)
    _commit(repo, "content\n")
    pidfile = tmp_path / "gc.pid"

    run = ci_gate.run_fast(
        repo, "true", pre_fix_head=pre, timeout=1,
        format_command=f"sleep 30 & echo $! > {pidfile}; wait",
    )

    assert run.passed and run.formatted is False
    assert gone_within(int(pidfile.read_text()), 3), "the formatter's child survived the timeout"


def test_discard_still_reverts_on_a_real_failure(tmp_path):
    """The negative case for the rule above: an exit code IS a verdict."""
    repo = _repo(tmp_path)
    pre = _head(repo)
    _commit(repo, "broken\n")

    run = _gate_then_discard(repo, "exit 1", pre)

    assert run.outcome is ci_gate.CiOutcome.FAIL
    assert _head(repo) == pre


def test_a_launch_failure_is_unknown_not_a_verdict(tmp_path):
    """`_run`'s other non-verdict: the command could not be started at
    all. Same reasoning as a timeout -- nothing was checked."""
    repo = _repo(tmp_path)
    pre = _head(repo)
    _commit(repo, "the fix\n")
    fix = _head(repo)

    run = _gate_then_discard(repo, "exec /nonexistent/interpreter", pre)

    assert run.outcome is ci_gate.CiOutcome.UNKNOWN
    assert _head(repo) == fix


# --- a discarded commit is preserved before it is discarded ----------------

def test_a_reverted_commit_is_kept_under_a_rescue_ref(tmp_path):
    """`reset --hard` is the only step in the pipeline that destroys work
    outright. The commit it drops is reachable from nothing afterwards, so
    it is pinned to a ref FIRST -- otherwise `git gc` eventually collects
    the one commit an operator would most want to read."""
    repo = _repo(tmp_path)
    pre = _head(repo)
    _commit(repo, "broken\n")
    discarded = _head(repo)

    run = _gate_then_discard(repo, "exit 1", pre)

    assert run.discarded == discarded
    assert _head(repo) == pre
    kept = subprocess.run(
        ["git", "rev-parse", f"{ci_gate.DISCARDED_REF_PREFIX}/{discarded}"],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert kept == discarded


def test_a_discarded_runs_full_output_is_written_beside_the_dispatch_log(tmp_path):
    """The commit was already pinned; its CI OUTPUT was not. `CiRun.tail`
    keeps the last `TAIL_BYTES`, and `summary()` cuts that again, so a
    suite whose failing assertion scrolled past the window left nothing to
    diagnose from. Measured: a target-repo scan cycle reverted on
    `audit_target_selection` and which of its 13 tests failed, and why, was
    gone -- 180 later reruns under load reproduced nothing, and there was no
    original assertion left to compare against."""
    repo = _repo(tmp_path)
    pre = _head(repo)
    _commit(repo, "broken\n")
    discarded = _head(repo)
    preserve = tmp_path / "run"
    preserve.mkdir()

    # Longer than the tail window, so the head of it is what truncation loses.
    marker = "FIRST-LINE-OF-THE-FAILURE"
    run = _gate_then_discard(
        repo, f"echo {marker}; python3 -c \"print('x' * 5000)\"; exit 1",
        pre, preserve_dir=preserve,
    )

    assert run.discarded == discarded
    assert run.discard_log is not None
    saved = Path(run.discard_log).read_text()
    assert marker in saved, "the head of the output is exactly what the tail window drops"
    assert marker not in run.tail, "guard: the marker must be outside the tail, or this proves nothing"
    # Named for the commit it belongs to, so an operator holding the rescue
    # ref can find the output that condemned it.
    assert discarded[:12] in Path(run.discard_log).name


def test_no_discard_log_is_written_when_nothing_was_discarded(tmp_path):
    """The negative: a passing run, or a failure over an uncommitted tree,
    leaves no file behind. The log exists to explain a revert; with no
    revert there is nothing to explain."""
    repo = _repo(tmp_path)
    pre = _head(repo)
    preserve = tmp_path / "run"
    preserve.mkdir()

    run = _gate_then_discard(repo, "true", pre, preserve_dir=preserve)

    assert run.discarded is None and run.discard_log is None
    assert list(preserve.iterdir()) == []


def test_a_discard_without_a_preserve_dir_still_reverts(tmp_path):
    """`preserve_dir=None` -- every caller that does not have a run
    directory -- keeps the old behaviour exactly: pin, revert, no file."""
    repo = _repo(tmp_path)
    pre = _head(repo)
    _commit(repo, "broken\n")

    run = _gate_then_discard(repo, "exit 1", pre)

    assert run.discarded is not None and run.discard_log is None
    assert _head(repo) == pre


def test_uncommitted_work_a_failing_gate_reverts_is_pinned_first(tmp_path):
    """The gate resets to the pre-fix HEAD on a failure whether or not the
    fix committed anything, and `reset --hard` destroys uncommitted edits
    outright -- no rescue ref, no preserved log, nothing. This used to be
    pinned as correct ("a failure over an uncommitted tree drops edits
    reset --hard was always going to drop"). It is the same destruction a
    committed fix gets a rescue ref against, and a fix that edits without
    committing is a real, measured shape (target-repo plan 56
    PR 2), so the work is snapshotted into a commit object and pinned
    before the reset."""
    repo = _repo(tmp_path)
    pre = _head(repo)
    (repo / "a.txt").write_text("uncommitted edit\n")

    run = _gate_then_discard(repo, "exit 1", pre)

    assert run.discarded is not None
    assert run.discarded_uncommitted is True
    kept = subprocess.run(
        ["git", "show", f"{ci_gate.DISCARDED_REF_PREFIX}/{run.discarded}:a.txt"],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout
    assert kept == "uncommitted edit\n"
    # The revert itself still happened -- rescuing the work does not keep
    # a failing tree in place.
    assert (repo / "a.txt").read_text() == "v1\n"
    assert _head(repo) == pre


def test_an_untracked_file_the_fix_created_is_in_the_snapshot_too(tmp_path):
    """A new file is part of the work as much as an edited one. The
    snapshot is taken through a scratch index, so untracked files are
    captured without touching the real index or the shared stash."""
    repo = _repo(tmp_path)
    pre = _head(repo)
    (repo / "new.txt").write_text("brand new\n")

    run = _gate_then_discard(repo, "exit 1", pre)

    kept = subprocess.run(
        ["git", "show", f"{run.discarded}:new.txt"], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout
    assert kept == "brand new\n"
    stashes = subprocess.run(["git", "stash", "list"], cwd=repo, capture_output=True, text=True).stdout
    assert stashes == ""


def test_a_clean_tree_that_committed_nothing_pins_nothing(tmp_path):
    """The negative that stays true: no commit AND nothing in the tree is
    the genuine no-op. The revert destroys nothing, so there is nothing to
    rescue and no ref appears."""
    repo = _repo(tmp_path)
    pre = _head(repo)

    run = _gate_then_discard(repo, "exit 1", pre)

    assert run.discarded is None and run.discarded_uncommitted is False
    refs = subprocess.run(
        ["git", "for-each-ref", ci_gate.DISCARDED_REF_PREFIX],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert refs == ""


def test_a_commit_with_uncommitted_edits_on_top_is_pinned_whole(tmp_path):
    """Everything the reset is about to destroy is kept, in one ref: the
    snapshot's parent is the fix's own commit, so pinning the snapshot
    keeps both reachable. The gate folds such edits into the commit before
    it runs (`fold_uncommitted()`), so this state reaches `discard()` only
    when that fold could not happen -- pinned on `discard()` alone."""
    repo = _repo(tmp_path)
    pre = _head(repo)
    _commit(repo, "committed part\n")
    committed = _head(repo)
    (repo / "a.txt").write_text("uncommitted part on top\n")

    run = ci_gate.discard(repo, ci_gate.CiRun(ci_gate.CiOutcome.FAIL, "boom"), pre_fix_head=pre)

    parent = subprocess.run(
        ["git", "rev-parse", f"{run.discarded}^"], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert parent == committed
    assert run.discarded_uncommitted is True


def test_a_clean_committed_fix_is_pinned_as_the_commit_itself(tmp_path):
    """Unchanged for the common case: a fix that committed and left the
    tree clean is pinned as its own commit, with no snapshot in between."""
    repo = _repo(tmp_path)
    pre = _head(repo)
    _commit(repo, "broken\n")
    committed = _head(repo)

    run = _gate_then_discard(repo, "exit 1", pre)

    assert run.discarded == committed
    assert run.discarded_uncommitted is False


def test_the_output_that_discarded_uncommitted_work_is_preserved_too(tmp_path):
    repo = _repo(tmp_path)
    pre = _head(repo)
    (repo / "a.txt").write_text("uncommitted edit\n")
    preserve = tmp_path / "run"

    run = _gate_then_discard(
        repo, "echo the-assertion-that-failed; exit 1", pre, preserve_dir=preserve,
    )

    assert run.discard_log is not None
    assert "the-assertion-that-failed" in Path(run.discard_log).read_text()


# --- a failure that does not change is not one more round's work ------------

def test_the_same_ci_output_twice_reads_as_a_repeat():
    """The rule both budgeted CI loops now stop on: a fix ran, the gate
    re-ran, and the output is byte-identical -- so the fix changed nothing
    the check can see, and the rounds after it are the same round again."""
    tail = "error: could not compile `target-engine`\nmake: *** [clippy] Error 101"
    assert ci_gate.is_repeat_failure(tail, tail) is True


def test_a_changing_ci_output_is_not_a_repeat():
    """The other half of the decision, and the one that matters more: a
    loop whose failures keep CHANGING is converging -- each round closed
    something and surfaced the next. Measured on target-repo plan
    55 PR 7, whose two cycle-0 rounds each fixed a real defect and revealed
    another; stopping that loop early is what stranded the unit."""
    first = "error[E0599]: no method named `push_window`"
    second = "error: test failed, to rerun pass `-p target-engine --lib`"
    assert ci_gate.is_repeat_failure(first, second) is False


def test_the_first_failure_is_never_a_repeat():
    """Nothing to compare against -- a first red run always earns its
    round."""
    assert ci_gate.is_repeat_failure(None, "boom") is False


def test_an_empty_output_is_never_read_as_a_repeat():
    """Two runs that printed nothing say nothing about each other. Reading
    that as 'the fix changed nothing' would end a unit on the absence of
    evidence rather than on evidence."""
    assert ci_gate.is_repeat_failure("", "") is False


# --- the formatter runs before the gate, not through a fix round ------------

def test_a_formatter_fixes_the_commit_in_place_before_the_gate_sees_it(tmp_path):
    """Measured across target-repo plan 55: of 17 reverts,
    `fmt-check` caused 6 -- the single largest cause of discarded work, and
    the only one a command rather than judgment can clear. A project's CI
    is a fail-fast chain (`fmt-check -> clippy -> check-test-groups ->
    test`), so a formatting break hides everything behind it and N problems
    cost N fix rounds. Running the formatter first spends none of them."""
    repo = _repo(tmp_path)
    pre = _head(repo)
    (repo / "a.txt").write_text("unformatted\n")
    _commit(repo, "unformatted\n")
    fixed = repo / "a.txt"

    run = ci_gate.run_fast(
        repo, "true", pre_fix_head=pre,
        format_command=f"printf 'formatted\\n' > {fixed}",
    )

    assert run.passed
    assert fixed.read_text() == "formatted\n"
    assert run.formatted is True
    # Amended, not a second commit: the fix is one commit, and a stray
    # "apply formatting" beside it is noise in the squash message.
    depth = subprocess.run(
        ["git", "rev-list", "--count", f"{pre}..HEAD"],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert depth == "1"


def test_a_formatter_that_changes_nothing_leaves_the_commit_alone(tmp_path):
    """The common case, and the one that must stay free: already-formatted
    code produces no amend, no reported line, and no evidence of having
    run."""
    repo = _repo(tmp_path)
    pre = _head(repo)
    _commit(repo, "already fine\n")
    head_before = _head(repo)

    run = ci_gate.run_fast(repo, "true", pre_fix_head=pre, format_command="true")

    assert run.passed and run.formatted is False
    assert _head(repo) == head_before


def test_a_formatter_never_runs_when_the_fix_committed_nothing(tmp_path):
    """`--amend` rewrites whatever HEAD happens to be. With no commit from
    this fix there is nothing of this fix's to amend, and reformatting
    somebody else's commit is not this gate's business."""
    repo = _repo(tmp_path)
    pre = _head(repo)  # no commit made after this

    run = ci_gate.run_fast(
        repo, "true", pre_fix_head=pre,
        format_command="printf 'formatted\\n' > " + str(repo / "a.txt"),
    )

    assert run.formatted is False
    assert _head(repo) == pre


def test_a_failing_formatter_never_fails_the_gate(tmp_path):
    """Best-effort: formatting is a convenience the gate offers, and a
    formatter that is missing or broken must leave the run exactly as it
    would have been without one."""
    repo = _repo(tmp_path)
    pre = _head(repo)
    _commit(repo, "content\n")

    run = ci_gate.run_fast(
        repo, "true", pre_fix_head=pre, format_command="exit 3",
    )

    assert run.passed and run.formatted is False


def test_no_format_command_keeps_the_gate_exactly_as_it_was(tmp_path):
    repo = _repo(tmp_path)
    pre = _head(repo)
    _commit(repo, "content\n")

    run = _gate_then_discard(repo, "exit 1", pre)

    assert run.discarded is not None and run.formatted is False


# --- the gate judges; only `discard()` reverts -------------------------------

def test_a_failing_gate_keeps_the_work_and_still_formats(tmp_path):
    """`run_fast()` returns a verdict and nothing else. A caller with nothing
    to revert to (cycle-0 IS a unit's first commit; a sync's only earlier
    state is the unresolved conflict) never calls `discard()`, and a fix
    gate calls it only after its repair rounds. The formatter runs either
    way -- an earlier version switched it off together with the revert, and
    target-repo plan 56 PR-10 spent its whole cycle-0 allowance on
    two rustfmt rounds because of it."""
    repo = _repo(tmp_path)
    pre = _head(repo)
    (repo / "a.txt").write_text("unformatted\n")
    _commit(repo, "unformatted\n")
    head_before = _head(repo)

    run = ci_gate.run_fast(
        repo, "false", pre_fix_head=pre,
        format_command="printf 'formatted\\n' > " + str(repo / "a.txt"),
    )

    assert not run.passed
    assert run.formatted is True, "the formatter is the baseline's other job, not the revert's"
    assert (repo / "a.txt").read_text() == "formatted\n"
    assert run.discarded is None
    assert _head(repo) != head_before, "amended by the formatter, but not reverted away"
    assert subprocess.run(
        ["git", "rev-list", "--count", f"{pre}..HEAD"],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip() == "1"


def test_discard_is_what_reverts_a_failing_fix(tmp_path):
    """The pair: the gate alone leaves a failing fix on the tree, and
    `discard()` takes it back to the pre-fix head, pinned first."""
    repo = _repo(tmp_path)
    pre = _head(repo)
    _commit(repo, "broken\n")
    fix = _head(repo)

    run = ci_gate.run_fast(repo, "false", pre_fix_head=pre)
    assert not run.passed and run.discarded is None
    assert _head(repo) == fix

    run = ci_gate.discard(repo, run, pre_fix_head=pre)
    assert run.discarded == fix
    assert _head(repo) == pre


# --- what a fix leaves uncommitted goes into its commit ----------------------

def test_work_a_fix_left_uncommitted_is_folded_into_its_commit(tmp_path):
    """target-repo plan 56 PR 2: a fix committed part of its work
    and left the rest in the worktree. The gate reads the working tree and a
    push carries only commits, so a gate could pass on work the remote never
    got. Folded into the fix's own commit, the tree the gate judges is the
    tree that ships."""
    repo = _repo(tmp_path)
    pre = _head(repo)
    _commit(repo, "the committed half\n")
    (repo / "new.txt").write_text("the half left behind\n")

    run = ci_gate.run_fast(repo, "git ls-files --error-unmatch new.txt", pre_fix_head=pre)

    assert run.passed, "new.txt has to be in the commit by the time the gate judges it"
    status = subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True, check=True)
    assert status.stdout == ""
    depth = subprocess.run(
        ["git", "rev-list", "--count", f"{pre}..HEAD"], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert depth == "1", "amended into the fix, not a second commit"


def test_nothing_is_folded_when_the_fix_committed_nothing(tmp_path):
    """No commit of this fix's to fold into. Committing on its behalf is the
    named retry's job (`cycle_gate.evaluate()`'s `last_fix_uncommitted`)."""
    repo = _repo(tmp_path)
    pre = _head(repo)
    (repo / "a.txt").write_text("uncommitted edit\n")

    ci_gate.run_fast(repo, "true", pre_fix_head=pre)

    assert _head(repo) == pre
    assert (repo / "a.txt").read_text() == "uncommitted edit\n"


def test_an_ignored_file_is_never_folded(tmp_path):
    repo = _repo(tmp_path)
    pre = _head(repo)
    (repo / ".gitignore").write_text("*.log\n")
    _commit(repo, "the fix\n")
    (repo / "build.log").write_text("scratch\n")

    ci_gate.run_fast(repo, "true", pre_fix_head=pre)

    tracked = subprocess.run(["git", "ls-files", "build.log"], cwd=repo, capture_output=True, text=True, check=True)
    assert tracked.stdout == ""


def _reasona_state(repo):
    """A unit's acceptance file, in a repository that does not ignore `.reasona/`."""
    (repo / ".reasona").mkdir(exist_ok=True)
    (repo / ".reasona" / "acceptance-pr-1.json").write_text("{}\n")


def test_reasonas_own_state_is_never_folded(tmp_path, no_global_gitignore):
    """`.reasona/` holds reasona's runtime state -- the synced config copy, a
    unit's acceptance file. It is never part of a fix, whether or not the
    target repository ignores it."""
    repo = _repo(tmp_path)
    pre = _head(repo)
    _commit(repo, "the fix\n")
    _reasona_state(repo)
    (repo / "left.txt").write_text("left behind\n")

    assert ci_gate.fold_uncommitted(repo, pre) is True

    tracked = subprocess.run(["git", "ls-files"], cwd=repo, capture_output=True, text=True, check=True).stdout.split()
    assert "left.txt" in tracked
    assert ".reasona/acceptance-pr-1.json" not in tracked


def test_only_reasonas_own_state_left_folds_nothing(tmp_path, no_global_gitignore):
    repo = _repo(tmp_path)
    pre = _head(repo)
    _commit(repo, "the fix\n")
    head = _head(repo)
    _reasona_state(repo)

    assert ci_gate.fold_uncommitted(repo, pre) is False
    assert _head(repo) == head

def _refuse_commits(repo):
    """A pre-commit hook that refuses every commit, saying why on stderr."""
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\necho 'hook says no' >&2\nexit 1\n")
    hook.chmod(0o755)


def _staged(repo):
    return subprocess.run(
        ["git", "diff", "--cached", "--name-only"], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.split()


def test_a_refused_amend_leaves_nothing_staged_and_says_why(tmp_path, capsys, no_global_gitignore):
    """A fold that staged its files and then could not amend left them
    staged, and the next base merge refused to run over them."""
    repo = _repo(tmp_path)
    pre = _head(repo)
    _commit(repo, "the fix\n")
    head = _head(repo)
    _refuse_commits(repo)
    (repo / "left.txt").write_text("left behind\n")

    assert ci_gate.fold_uncommitted(repo, pre) is False

    assert _head(repo) == head
    assert _staged(repo) == []
    assert (repo / "left.txt").read_text() == "left behind\n"
    err = capsys.readouterr().err
    assert "commit --amend" in err and "hook says no" in err


# --- commit_left_behind(): what a step left uncommitted, before a base merge --


def _subject(repo, rev="HEAD"):
    return subprocess.run(
        ["git", "log", "-1", "--format=%s", rev], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()


def test_left_behind_changes_become_one_new_commit(tmp_path, no_global_gitignore):
    """Staged, unstaged and new files alike; HEAD's own commit is not amended."""
    repo = _repo(tmp_path)
    _commit(repo, "the fix\n")
    head = _head(repo)
    (repo / "a.txt").write_text("formatted\n")
    subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True)
    (repo / "b.txt").write_text("new\n")
    _reasona_state(repo)

    assert ci_gate.commit_left_behind(repo) == ("a.txt", "b.txt")

    assert _rev(repo, "HEAD^") == head
    assert _subject(repo) == ci_gate.LEFT_BEHIND_SUBJECT
    assert _status(repo) == [".reasona/"]


def test_a_clean_tree_commits_nothing(tmp_path, no_global_gitignore):
    repo = _repo(tmp_path)
    head = _head(repo)

    assert ci_gate.commit_left_behind(repo) == ()
    assert _head(repo) == head


def test_only_reasonas_own_state_left_commits_nothing(tmp_path, no_global_gitignore):
    repo = _repo(tmp_path)
    head = _head(repo)
    _reasona_state(repo)

    assert ci_gate.commit_left_behind(repo) == ()
    assert _head(repo) == head


def test_a_merge_in_progress_is_not_committed(tmp_path, no_global_gitignore):
    """A conflicted merge is dev's to conclude: a commit here would conclude
    it with the conflict markers in."""
    repo = _repo(tmp_path)
    subprocess.run(["git", "checkout", "-q", "-b", "side"], cwd=repo, check=True)
    _commit(repo, "side\n")
    subprocess.run(["git", "checkout", "-q", "main"], cwd=repo, check=True)
    _commit(repo, "main\n")
    subprocess.run(["git", "merge", "-q", "side"], cwd=repo, capture_output=True)
    head = _head(repo)

    assert ci_gate.commit_left_behind(repo) == ()
    assert _head(repo) == head


def test_a_refused_left_behind_commit_leaves_nothing_staged_and_says_why(tmp_path, capsys, no_global_gitignore):
    repo = _repo(tmp_path)
    head = _head(repo)
    _refuse_commits(repo)
    (repo / "a.txt").write_text("formatted\n")
    subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True)

    assert ci_gate.commit_left_behind(repo) == ()

    assert _head(repo) == head
    assert _staged(repo) == []
    assert "hook says no" in capsys.readouterr().err


def _rev(repo, rev):
    return subprocess.run(
        ["git", "rev-parse", rev], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()


def _status(repo):
    out = subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout
    return [line[3:] for line in out.splitlines()]



# --- ci.checks: which local gates run ----------------------------------------

def _repo_with_checks(tmp_path, value):
    (tmp_path / ".reasona").mkdir()
    (tmp_path / ".reasona" / "reasona.yml").write_text(f"ci:\n  checks: {value}\n")
    return tmp_path


def test_all_keeps_every_local_gate(tmp_path):
    repo = _repo_with_checks(tmp_path, "all")
    assert ci_gate.checks_skip(ci_gate.CiScope.BEFORE_PR, repo) is None
    assert ci_gate.checks_skip(ci_gate.CiScope.FROM_PR, repo) is None


def test_pr_drops_only_the_gates_before_the_pr(tmp_path):
    repo = _repo_with_checks(tmp_path, "pr")
    assert ci_gate.checks_skip(ci_gate.CiScope.BEFORE_PR, repo) == "ci.checks=pr"
    assert ci_gate.checks_skip(ci_gate.CiScope.FROM_PR, repo) is None


def test_gh_drops_every_local_gate(tmp_path):
    repo = _repo_with_checks(tmp_path, "gh")
    assert ci_gate.checks_skip(ci_gate.CiScope.BEFORE_PR, repo) == "ci.checks=gh"
    assert ci_gate.checks_skip(ci_gate.CiScope.FROM_PR, repo) == "ci.checks=gh"


def test_no_ci_checks_key_keeps_every_local_gate(tmp_path):
    assert ci_gate.checks_skip(ci_gate.CiScope.BEFORE_PR, tmp_path) is None


def _git_out(repo, *args):
    return subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()


def test_restore_history_recommits_an_amended_fix_on_top_of_its_start(tmp_path):
    """project-d pr-20: a fix amended a commit already on the PR branch,
    and the pre-merge push was refused as non-fast-forward. The rewrite is
    caught where it happens: the fix's tree goes back on as a new commit."""
    repo = _repo(tmp_path)
    _commit(repo, "v2\n")
    pre = _head(repo)
    (repo / "b.txt").write_text("fix\n")
    _git_out(repo, "add", "-A")
    _git_out(repo, "commit", "-q", "--amend", "-m", "reworded")
    rewritten = _head(repo)

    kept = ci_gate.restore_history(repo, pre)

    assert kept == rewritten
    assert _git_out(repo, "rev-parse", "HEAD^") == pre
    assert _git_out(repo, "rev-parse", "HEAD^{tree}") == _git_out(repo, "rev-parse", f"{rewritten}^{{tree}}")
    assert _git_out(repo, "log", "-1", "--format=%s") == "reworded"
    assert _git_out(repo, "rev-parse", f"{ci_gate.REWRITTEN_REF_PREFIX}/{rewritten}") == rewritten


def test_restore_history_drops_a_message_only_rewrite(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "v2\n")
    pre = _head(repo)
    _git_out(repo, "commit", "-q", "--amend", "-m", "reworded")

    assert ci_gate.restore_history(repo, pre) is not None
    assert _head(repo) == pre


def test_restore_history_leaves_a_fix_built_on_its_start_alone(tmp_path):
    repo = _repo(tmp_path)
    pre = _head(repo)
    _commit(repo, "v2\n")
    head = _head(repo)

    assert ci_gate.restore_history(repo, pre) is None
    assert _head(repo) == head


def test_restore_history_leaves_an_unknown_start_alone(tmp_path):
    repo = _repo(tmp_path)
    head = _head(repo)

    assert ci_gate.restore_history(repo, "0" * 40) is None
    assert _head(repo) == head


# --- a failure the host caused, not the code --------------------------------

#: The lines target-repo's local CI printed when the machine, not
#: the change, failed the run (plan 64 pr-4/14/35/54, plan 66-4 pr-58).
#: Each cleared within a minute, and a dev dispatch changed nothing.
_HOST_LINES = [
    "cc: error: developer directory '/Applications/Xcode.app/Contents/Developer' isn't accessible "
    "(errno=No such file or directory)",
    'error: couldn\'t create a temp dir: No space left on device (os error 28) at path "/w/target/debug/deps/x"',
    "  process didn't exit successfully: `/w/target/debug/deps/catalogs_authoring-066202ea` (signal: 9, SIGKILL: kill)",
]


@pytest.mark.parametrize("line", _HOST_LINES)
def test_a_failure_the_host_caused_names_its_line(line):
    output = f"   Compiling target-engine v0.1.0\n{line}\nmake: *** [Makefile:12: coverage] Error 1\n"

    run = ci_gate.CiRun(ci_gate.CiOutcome.FAIL, output[-ci_gate.TAIL_BYTES:], output=output)

    assert run.host_fault == line.strip()


@pytest.mark.parametrize("output", [
    "error[E0308]: mismatched types\n --> src/x.rs:4:9\n",
    "test sigkill_is_forwarded_to_the_child ... FAILED\n",
    "assertion failed: free_space_left_on_device(&disk)\n",
])
def test_a_failure_the_code_caused_names_no_host_line(output):
    assert ci_gate.CiRun(ci_gate.CiOutcome.FAIL, output, output=output).host_fault == ""


def test_a_run_that_did_not_fail_names_no_host_line():
    output = f"{_HOST_LINES[1]}\nretried, all tests passed\n"

    assert ci_gate.CiRun(ci_gate.CiOutcome.PASS, output, output=output).host_fault == ""
