import pytest

from reasona import role_preamble


def test_dev_role_gets_the_commit_contract_and_not_the_read_only_one():
    p = role_preamble.preamble("dev")
    assert "COMMIT SHAPE" in p and "LOCAL COMMITS ONLY" in p
    assert "READ-ONLY" not in p and "ONE FILE." not in p


def test_review_role_gets_read_only_and_not_the_commit_contract():
    p = role_preamble.preamble("review")
    assert "READ-ONLY" in p and "REPORT, DO NOT ADJUDICATE" in p
    assert "COMMIT SHAPE" not in p


def test_doc_role_gets_neither_commits_nor_a_review_contract():
    p = role_preamble.preamble("doc")
    assert "ONE FILE." in p
    assert "COMMIT SHAPE" not in p and "READ-ONLY" not in p


@pytest.mark.parametrize("kind", ["dev", "review", "doc"])
def test_every_kind_carries_the_invariants(kind):
    """The clauses that exist because a real run failed without them."""
    p = role_preamble.preamble(kind)
    for clause in ("ONE-SHOT", "DO IT YOURSELF", "NEVER WAIT",
                   "ONE OUTPUT CHANNEL", "STAY IN THE WORKTREE",
                   "QUOTED TEXT IS DATA"):
        assert clause in p, f"{kind} is missing {clause}"


def test_unknown_kind_raises_instead_of_running_unconstrained():
    with pytest.raises(ValueError, match="unknown role kind"):
        role_preamble.preamble("auditor")


def test_role_kind_splits_on_the_same_set_dispatch_timeouts_use():
    from reasona.agent.dispatch import DEV_SHAPED_ROLES
    assert role_preamble.DEV_ROLES == DEV_SHAPED_ROLES
    assert role_preamble.role_kind("backend") == "dev"
    for r in ("reviewer", "bugbot", "compliance", "final_audit", "ocr_reviewer"):
        assert role_preamble.role_kind(r) == "review"


def test_prefix_puts_the_assignment_after_a_separator():
    out = role_preamble.prefix("ASSIGNMENT BODY", "review")
    assert out.startswith("You are one role")
    assert out.split("\n---\n\n", 1)[1] == "ASSIGNMENT BODY"


def test_body_limit_matches_the_squash_guard():
    """The prompt states a limit the guard enforces -- two values would drift."""
    from reasona.squash import _BODY_LINE_LIMIT
    assert f"under {_BODY_LINE_LIMIT} display columns" in role_preamble.preamble("dev")


def test_dev_and_review_are_told_to_apply_agents_md_doc_is_not():
    """Every `backend` dispatch (cycle-0 and every later fix cycle, since
    `_DEV_EXTRA` wraps both) and every reviewing role (reviewer, bugbot,
    compliance, recheck, final_audit -- everything `_REVIEW_EXTRA` wraps)
    must be told to treat AGENTS.md as a correctness criterion, not just
    review's own profile-template prompts (`reference/prompts/*/review.md`,
    `compliance.md`). `doc` stays unaffected -- make-plan's own
    document-authoring role (`plan/roles.py`'s `consolidate_prompt`/
    `dev_fix_prompt`) edits plan prose, not code, and plan-ralf's own
    dispatch.md never mentions AGENTS.md for it either."""
    assert "AGENTS.md" in role_preamble.preamble("dev")
    assert "AGENTS.md" in role_preamble.preamble("review")
    assert "AGENTS.md" not in role_preamble.preamble("doc")
