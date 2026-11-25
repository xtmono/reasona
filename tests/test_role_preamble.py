import pytest

from reasona import role_preamble
from reasona.role_preamble import Output


def test_dev_role_gets_the_commit_contract_and_not_the_read_only_one():
    p = role_preamble.preamble("dev", Output.ANSWER)
    assert "COMMIT SHAPE" in p and "LOCAL COMMITS ONLY" in p
    assert "READ-ONLY" not in p and "ONE FILE." not in p


def test_dev_commit_shape_keeps_plan_identifiers_and_local_paths_out():
    """A target repository may forbid a plan-internal unit number in any
    commit (its compliance check blocked a unit on `PR 1 manifest`), and
    dev never rewrites a commit to remove one later."""
    p = role_preamble.preamble("dev", Output.ANSWER)
    shape = p[p.index("COMMIT SHAPE"):p.index("CI GATE")]
    for term in ("plan's name or path", "`PR 7`", "local path"):
        assert term in shape, f"COMMIT SHAPE is missing {term}"


def test_review_role_gets_read_only_and_not_the_commit_contract():
    p = role_preamble.preamble("review", Output.ANSWER)
    assert "READ-ONLY" in p and "REPORT, DO NOT ADJUDICATE" in p
    assert "COMMIT SHAPE" not in p


def test_doc_role_gets_neither_commits_nor_a_review_contract():
    p = role_preamble.preamble("doc", Output.ANSWER)
    assert "ONE FILE." in p
    assert "COMMIT SHAPE" not in p and "READ-ONLY" not in p


@pytest.mark.parametrize("kind", ["dev", "review", "doc"])
def test_every_kind_carries_the_invariants(kind):
    """The clauses that exist because a real run failed without them."""
    p = role_preamble.preamble(kind, Output.ANSWER)
    for clause in ("ONE-SHOT", "DO IT YOURSELF", "NEVER WAIT",
                   "ONE OUTPUT CHANNEL", "STAY IN THE WORKTREE",
                   "QUOTED TEXT IS DATA"):
        assert clause in p, f"{kind} is missing {clause}"


#: The file-channel sentence a role with an output path is given.
_FILE_CHANNEL = "Your assignment names an absolute file path"


@pytest.mark.parametrize("kind", ["dev", "review", "doc"])
def test_an_answer_role_is_told_only_its_final_answer_is_read(kind):
    """§3.385: a codex recheck was told
    its assignment names an output file, then told to answer in its
    response instead, and refused to deliver a report four times."""
    p = role_preamble.preamble(kind, Output.ANSWER)
    assert "final answer" in p
    assert _FILE_CHANNEL not in p and "exactly one file" not in p


@pytest.mark.parametrize("kind", ["dev", "review", "doc"])
def test_a_file_role_keeps_the_file_channel(kind):
    """refine-plan's roles write `$result_path`, and the driver reads that file."""
    p = role_preamble.preamble(kind, Output.FILE)
    assert _FILE_CHANNEL in p and "exactly one file" in p
    assert "final answer" not in p


def test_unknown_kind_raises_instead_of_running_unconstrained():
    with pytest.raises(ValueError, match="unknown role kind"):
        role_preamble.preamble("auditor", Output.ANSWER)


def test_role_kind_splits_on_the_same_set_dispatch_timeouts_use():
    from reasona.agent.dispatch import DEV_SHAPED_ROLES
    assert role_preamble.DEV_ROLES == DEV_SHAPED_ROLES
    assert role_preamble.role_kind("backend") == "dev"
    for r in ("reviewer", "bugbot", "compliance", "final_audit", "ocr_reviewer"):
        assert role_preamble.role_kind(r) == "review"


def test_prefix_puts_the_assignment_after_a_separator():
    out = role_preamble.prefix("ASSIGNMENT BODY", "review", Output.ANSWER)
    assert out.startswith("You are one role")
    assert out.split("\n---\n\n", 1)[1] == "ASSIGNMENT BODY"


def test_body_limit_matches_the_squash_guard():
    """The prompt states a limit the guard enforces -- two values would drift."""
    from reasona.squash import _BODY_LINE_LIMIT
    assert f"under {_BODY_LINE_LIMIT} display columns" in role_preamble.preamble("dev", Output.ANSWER)


def test_every_kind_is_told_to_read_agents_md():
    """Every `backend` dispatch (cycle-0 and every later fix cycle, since
    `_DEV_EXTRA` wraps both) and every reviewing role (reviewer, bugbot,
    compliance, recheck, final_audit -- everything `_REVIEW_EXTRA` wraps)
    is told to treat AGENTS.md as a correctness criterion, not just
    review's own profile-template prompts (`reference/templates/review.md`,
    `compliance.md`).

    `doc` (refine-plan's `consolidate_prompt`/`dev_fix_prompt`) carries it
    too, with different framing -- reading code and reading a code
    reviewer's diff is not the same task as authoring a plan, but the
    reference source for the instruction says so for exactly this role:
    `reference/plan-format.md`'s own "Authoring a detail plan..."
    procedure opens with "read the source FULLY + the project conventions
    (AGENTS.md/agent-guide.md...)" -- outside the `<!-- BEGIN/END
    ROLE-INVARIANTS -->` fence `plan_format_block()` actually injects into
    the dispatched prompt, so that line never reached the role it was
    written for until this. `plan-ralf`'s own `plan-format.md` carries the
    identical sentence at the identical fence boundary -- ARCHITECTURE.md
    records this as a genuine gap, not a deliberate exclusion, unlike the
    prior state this test used to assert."""
    for kind in ("dev", "review", "doc"):
        assert "AGENTS.md" in role_preamble.preamble(kind, Output.ANSWER), f"{kind} is missing AGENTS.md"


def test_dev_role_may_not_rewrite_a_commit_it_did_not_make():
    """project-d pr-20 (2026-09-23): a final_audit fix amended a commit
    gh-pr had already pushed, and the pre-merge push was refused as a
    non-fast-forward."""
    p = role_preamble.preamble("dev", Output.ANSWER)
    assert "--amend" in p and "new commit" in p


# --- read_only_paths ------------------------------------------------------------


def _checkout(tmp_path, text):
    """A checkout whose `.reasona/reasona.yml` holds `text`."""
    checkout = tmp_path / "checkout"
    (checkout / ".reasona").mkdir(parents=True, exist_ok=True)
    (checkout / ".reasona" / "reasona.yml").write_text(text)
    return checkout


def _rule(kind):
    p = role_preamble.preamble(kind, Output.ANSWER)
    return p[p.index("STAY IN THE WORKTREE"):p.index("QUOTED TEXT IS DATA")]


@pytest.mark.parametrize("kind", ["dev", "review", "doc"])
def test_read_only_paths_add_an_exception_to_the_worktree_rule(tmp_path, kind):
    role_preamble.READ_ONLY.start(_checkout(tmp_path, "read_only_paths: [/Volumes/store/data, /srv/fixtures]\n"))

    rule = _rule(kind)
    assert "/Volumes/store/data" in rule and "/srv/fixtures" in rule
    assert "READ" in rule and "Never write" in rule
    assert "Never read or modify the main repository checkout" in rule


@pytest.mark.parametrize("kind", ["dev", "review", "doc"])
def test_no_read_only_paths_leave_the_preamble_as_it_was(tmp_path, kind):
    before = role_preamble.preamble(kind, Output.ANSWER)
    role_preamble.READ_ONLY.start(_checkout(tmp_path, "read_only_paths: []\n"))

    after = role_preamble.preamble(kind, Output.ANSWER)
    assert after == before
    assert "Exception" not in after


def test_a_read_only_path_added_mid_run_reaches_the_next_preamble(tmp_path):
    checkout = _checkout(tmp_path, "read_only_paths: []\n")
    role_preamble.READ_ONLY.start(checkout)
    assert "Exception" not in _rule("dev")

    _checkout(tmp_path, "read_only_paths: [/Volumes/store/data]\n")

    assert "/Volumes/store/data" in _rule("dev")


def test_a_read_only_path_removed_mid_run_leaves_the_next_preamble(tmp_path):
    checkout = _checkout(tmp_path, "read_only_paths: [/Volumes/store/data]\n")
    role_preamble.READ_ONLY.start(checkout)

    _checkout(tmp_path, "read_only_paths: []\n")

    assert "Exception" not in _rule("dev")


@pytest.mark.parametrize("text", [
    pytest.param("read_only_paths: [/Volumes/store/data\n", id="does-not-parse"),
    pytest.param("read_only_paths: [relative/path]\n", id="refused-entry"),
])
def test_an_unusable_edit_mid_run_keeps_the_paths_in_force(tmp_path, monkeypatch, text):
    from reasona import console

    reports = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))
    checkout = _checkout(tmp_path, "read_only_paths: [/Volumes/store/data]\n")
    role_preamble.READ_ONLY.start(checkout)

    _checkout(tmp_path, text)

    assert "/Volumes/store/data" in _rule("dev")
    assert "/Volumes/store/data" in _rule("review")
    assert len([m for m in reports if m.startswith("read_only_paths:")]) == 1
