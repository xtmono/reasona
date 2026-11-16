import pytest

from reasona.finding_adapter import (
    Disposition,
    DispositionBasis,
    Finding,
    ReviewResult,
    RoleStatus,
    Severity,
    VerdictMismatch,
    convergent_keys,
    demote_forbidden_ci_findings,
    demote_pr_meta_findings,
    merge,
    parse_kv_contract,
    parse_ocr_result,
    parse_role_output,
    parse_text_contract,
    pr_meta_fix_authorized,
    prior_location_context,
)

SAMPLE = """\
MUST_FIX:
- [HIGH] src/session.rs:142 rotate_token
  || contract: the previous refresh token must be rejected after rotation
  || scenario: two requests refresh successfully with the same token
  || fix: include the previous-token state in the atomic update condition

ADVISORY:
- [MEDIUM] src/util.rs:88 parse_ttl
  || note: boundary handling is missing

VERDICT: FAIL
"""


def test_parses_must_fix_and_advisory():
    r = parse_text_contract(SAMPLE)
    assert r.gate() == "FIX_REQUIRED"
    assert len(r.must_fix) == 1
    assert len(r.advisory) == 1
    f = r.must_fix[0]
    assert f.path == "src/session.rs"
    assert f.line == 142
    assert f.symbol == "rotate_token"
    assert f.contract and f.scenario and f.fix
    assert f.is_evidence_complete()


def test_verdict_is_anchor_not_authority():
    text = SAMPLE.replace("VERDICT: FAIL", "VERDICT: PASS")  # deliberately wrong
    r = parse_text_contract(text)
    assert r.gate() == "FIX_REQUIRED"  # section membership wins
    assert r.mismatch is VerdictMismatch.UNDECLARED_FINDINGS


def test_key_excludes_line_number():
    a = parse_text_contract(SAMPLE).must_fix[0]
    shifted = SAMPLE.replace("session.rs:142", "session.rs:200")
    b = parse_text_contract(shifted).must_fix[0]
    assert a.key() == b.key()


def test_incomplete_evidence_flagged_not_downgraded():
    text = """\
MUST_FIX:
- [CRITICAL] src/x.rs:1 foo
  || contract: something

VERDICT: FAIL
"""
    r = parse_text_contract(text)
    f = r.must_fix[0]
    assert f.contract_incomplete is True
    assert f.disposition is Disposition.MUST_FIX  # never silently downgraded


def test_pass_empty():
    r = parse_text_contract("VERDICT: PASS\n")
    assert r.gate() == "PASS"


def test_ocr_failed_becomes_inconclusive_not_finding():
    payload = {"status": "success", "comments": [], "failed": [{"path": "x.rs", "classification": "timeout"}]}
    r = parse_ocr_result(payload)
    assert r.role_status is RoleStatus.INCONCLUSIVE
    assert r.findings == []


def test_ocr_non_success_status_with_empty_failed_is_not_inconclusive():
    """ocr's top-level `status` may read e.g. "complete" on a clean run
    (not just "success") -- only a non-empty `failed[]` marks a genuine
    per-item verification failure, per this function's own docstring."""
    payload = {
        "status": "complete",
        "comments": [{"path": "a.rs", "start_line": 1, "content": "x", "severity": "low"}],
        "failed": [],
    }
    r = parse_ocr_result(payload)
    assert r.role_status is RoleStatus.COMPLETE
    assert len(r.findings) == 1


def test_ocr_severity_maps_to_disposition():
    payload = {
        "status": "success",
        "comments": [
            {"path": "a.rs", "start_line": 1, "content": "x", "severity": "high"},
            {"path": "b.rs", "start_line": 2, "content": "y", "severity": "low"},
        ],
    }
    r = parse_ocr_result(payload)
    assert len(r.must_fix) == 1
    assert len(r.advisory) == 1


def test_ocr_findings_are_severity_mapped_not_judged():
    payload = {"status": "success", "comments": [
        {"path": "a.rs", "start_line": 1, "content": "x", "severity": "high"},
    ]}
    finding = parse_ocr_result(payload).findings[0]
    assert finding.disposition_basis is DispositionBasis.SEVERITY_MAPPED


def test_text_and_kv_contract_findings_are_judged_not_severity_mapped():
    text_finding = parse_text_contract(SAMPLE).must_fix[0]
    assert text_finding.disposition_basis is DispositionBasis.JUDGED

    kv_finding = parse_kv_contract(
        "=== ext-bugbot RESULT ===\n"
        "VERDICT: FAIL\n"
        'BLOCKING_JSON=[{"file": "a.rs", "line": 1, "severity": "high", "title": "t", "description": "d"}]\n'
        "NON_BLOCKING_JSON=[]\n"
        "=== END ===\n"
    ).must_fix[0]
    assert kv_finding.disposition_basis is DispositionBasis.JUDGED


def test_finding_disposition_basis_round_trips_through_to_dict_from_dict():
    f = Finding(
        disposition=Disposition.MUST_FIX, severity=Severity.HIGH, path="a.rs", line=1, symbol=None,
        disposition_basis=DispositionBasis.SEVERITY_MAPPED,
    )
    restored = Finding.from_dict(f.to_dict())
    assert restored.disposition_basis is DispositionBasis.SEVERITY_MAPPED


def test_finding_from_dict_backfills_judged_when_the_key_is_absent():
    """A ledger written before this field existed has no `disposition_basis`
    key at all -- must resolve to `JUDGED` (every finding's meaning before
    `SEVERITY_MAPPED` was introduced), not raise a KeyError."""
    old_ledger_dict = {
        "disposition": "MUST_FIX", "severity": "HIGH", "path": "a.rs", "line": 1, "symbol": None,
        "contract": None, "scenario": None, "fix": None, "note": None, "raw": "",
        "contract_incomplete": False,
    }
    restored = Finding.from_dict(old_ledger_dict)
    assert restored.disposition_basis is DispositionBasis.JUDGED


def test_merge_any_must_fix_blocks_all():
    passing = parse_text_contract("VERDICT: PASS\n")
    failing = parse_text_contract(SAMPLE)
    merged = merge(passing, failing)
    assert merged.gate() == "FIX_REQUIRED"


# --- demote_pr_meta_findings -------------------------------------------------
#
# The 61-dev report: `pr_cycle.run_pr_cycle()`'s review/scan dispatch before
# a PR unit's own PR exists (`ship_plan.py` creates it later), so a reviewer
# that read the target repo's own PR-body convention and judged content no
# PR yet carries blocked the unit on a finding about text nobody wrote. The
# fix reuses `final_phase.py`'s own PR-metadata classification
# (`pr_meta_fix_authorized()`) to demote exactly that shape to ADVISORY.

PR_BODY_MUST_FIX = """\
MUST_FIX:
- [HIGH] PR body
  || contract: the PR body must cite ## Plan reference
  || scenario: a PR opened without it
  || fix: add the section once the PR exists

VERDICT: FAIL
"""


def test_a_pr_body_must_fix_with_no_pr_yet_is_demoted():
    result = parse_text_contract(PR_BODY_MUST_FIX)

    demoted_result, demoted = demote_pr_meta_findings(result, pr_url="")

    assert demoted_result.must_fix == []
    assert len(demoted_result.advisory) == 1
    assert demoted_result.gate() != "FIX_REQUIRED"
    assert len(demoted) == 1
    assert demoted[0].path.casefold() == "pr"


def test_pr_meta_fix_authorized_matches_the_same_shape_demote_uses():
    result = parse_text_contract(PR_BODY_MUST_FIX)
    assert pr_meta_fix_authorized(result.must_fix, pr_url="") is True


def test_a_repo_content_must_fix_is_left_alone():
    result = parse_text_contract(SAMPLE)

    demoted_result, demoted = demote_pr_meta_findings(result, pr_url="")

    assert demoted == []
    assert demoted_result == result


def test_a_pr_advisory_about_the_body_is_not_touched_it_was_never_blocking():
    text = """\
MUST_FIX:

ADVISORY:
- [LOW] PR body
  || note: could mention the rollback plan once the PR exists

VERDICT: PASS
"""
    result = parse_text_contract(text)

    demoted_result, demoted = demote_pr_meta_findings(result, pr_url="")

    assert demoted == []
    assert demoted_result == result


def test_demoting_leaves_an_unrelated_must_fix_in_the_same_batch_blocking():
    text = PR_BODY_MUST_FIX.replace(
        "VERDICT: FAIL\n",
        "- [HIGH] src/session.rs:142 rotate_token\n"
        "  || contract: the previous refresh token must be rejected after rotation\n"
        "  || scenario: two requests refresh successfully with the same token\n"
        "  || fix: include the previous-token state in the atomic update condition\n\n"
        "VERDICT: FAIL\n",
    )
    result = parse_text_contract(text)

    demoted_result, demoted = demote_pr_meta_findings(result, pr_url="")

    assert len(demoted) == 1
    assert demoted_result.gate() == "FIX_REQUIRED"
    assert len(demoted_result.must_fix) == 1
    assert demoted_result.must_fix[0].path == "src/session.rs"


# A re-run unit whose PR is already open: a scan reviewer files a finding
# about one of the body's sections under the PR's own URL (project-c
# plan 017 PR 7, `<url> Test`). Dev cannot edit the body mid-cycle, so the
# fix made no commit and the scan blocked twice.

_OPEN_PR_URL = "https://example.invalid/org/scanners/pull/794"


def _pr_section_must_fix(location: str) -> str:
    return (
        "MUST_FIX:\n"
        f"- [HIGH] {location}\n"
        "  || contract: the body must carry the final tree's verdict run id\n"
        "  || scenario: the body cites the run of an earlier tree\n"
        "  || fix: update the verified tree and the run id in the body\n"
        "\n"
        "VERDICT: FAIL\n"
    )


@pytest.mark.parametrize(
    "location",
    [
        f"{_OPEN_PR_URL} Test",
        f"{_OPEN_PR_URL.upper()}/ Changes",
        f"{_OPEN_PR_URL}",
        "pr Changes",
        "PR checks",
        "PR",
    ],
)
def test_any_must_fix_filed_under_the_pr_itself_is_demoted(location):
    result = parse_text_contract(_pr_section_must_fix(location))

    demoted_result, demoted = demote_pr_meta_findings(result, pr_url=_OPEN_PR_URL)

    assert len(demoted) == 1
    assert demoted_result.must_fix == []
    assert demoted_result.gate() != "FIX_REQUIRED"


@pytest.mark.parametrize(
    "location, pr_url",
    [
        (f"{_OPEN_PR_URL} Test", ""),
        ("https://example.invalid/org/scanners/pull/795 Test", _OPEN_PR_URL),
        ("https://example.invalid/other/scanners/pull/794 Test", _OPEN_PR_URL),
        (f"{_OPEN_PR_URL}/checks Test", _OPEN_PR_URL),
        ("tests/Test.rs", _OPEN_PR_URL),
        ("prompt.md Test", _OPEN_PR_URL),
    ],
)
def test_a_must_fix_filed_anywhere_but_this_pr_stays_blocking(location, pr_url):
    result = parse_text_contract(_pr_section_must_fix(location))

    demoted_result, demoted = demote_pr_meta_findings(result, pr_url=pr_url)

    assert demoted == []
    assert demoted_result.gate() == "FIX_REQUIRED"


# --- demote_forbidden_ci_findings ---------------------------------------------
#
# 61-dev's plan 61/60 report: `final_phase.py`'s final-audit review repeatedly
# demanded `make ci` -- the project's `ci.full` command -- as MUST_FIX evidence,
# while dev's own dispatch prompt forbids running anything but `ci.fast`
# ("[CI gate]: make ci-fast. Do not run a project-wide build/test yourself
# before committing"). Measured on plan 61 PR 11: the same demand repeated
# across three final-audit cycles, each declined by dev on exactly that
# ground, with nothing that changed it. The real safety net (the PR's own
# GitHub Actions CI) already runs `ci.full` on every push regardless of what
# the review stage demands, so demoting this to ADVISORY drops no real check.

FULL_CI_MUST_FIX = """\
MUST_FIX:
- [MEDIUM] PR body
  || contract: CONTRIBUTING.md requires make ci evidence for the whole change.
  || scenario: the body only shows an earlier HEAD's make ci result.
  || fix: run make ci at the current HEAD and record the actual result.

VERDICT: FAIL
"""


def test_a_must_fix_demanding_the_forbidden_full_ci_command_is_demoted():
    result = parse_text_contract(FULL_CI_MUST_FIX)

    demoted_result, demoted = demote_forbidden_ci_findings(result, forbidden_command="make ci")

    assert demoted_result.must_fix == []
    assert len(demoted_result.advisory) == 1
    assert demoted_result.gate() != "FIX_REQUIRED"
    assert len(demoted) == 1


def test_the_match_is_case_insensitive():
    text = FULL_CI_MUST_FIX.replace("run make ci", "Run MAKE CI")
    result = parse_text_contract(text)

    _, demoted = demote_forbidden_ci_findings(result, forbidden_command="make ci")

    assert len(demoted) == 1


def test_no_forbidden_command_configured_is_a_no_op():
    result = parse_text_contract(FULL_CI_MUST_FIX)

    demoted_result, demoted = demote_forbidden_ci_findings(result, forbidden_command=None)

    assert demoted == []
    assert demoted_result == result


def test_a_finding_that_never_asks_to_run_it_is_left_alone():
    """`fix` only carries the concrete instructed action -- a finding whose
    `contract` happens to name the forbidden command while its `fix` asks
    for something else entirely must not be demoted on that alone."""
    text = """\
MUST_FIX:
- [MEDIUM] docs/contributing.md:12
  || contract: the doc must describe when make ci is required.
  || scenario: the section is missing entirely.
  || fix: add a paragraph naming the required Makefile targets.

VERDICT: FAIL
"""
    result = parse_text_contract(text)

    demoted_result, demoted = demote_forbidden_ci_findings(result, forbidden_command="make ci")

    assert demoted == []
    assert demoted_result == result


def test_a_partial_word_match_does_not_trigger_demotion():
    """`forbidden_command="ci"` must not fire on `cicd.sh` or `unicity` --
    only a whole-word occurrence of the configured command counts."""
    text = """\
MUST_FIX:
- [MEDIUM] scripts/cicd.sh:4
  || contract: cicd.sh must be executable.
  || scenario: it lost its +x bit in the last commit.
  || fix: run chmod +x scripts/cicd.sh and commit the mode change.

VERDICT: FAIL
"""
    result = parse_text_contract(text)

    demoted_result, demoted = demote_forbidden_ci_findings(result, forbidden_command="ci")

    assert demoted == []
    assert demoted_result == result


def test_demoting_leaves_an_unrelated_must_fix_in_the_same_batch_blocking_too():
    text = FULL_CI_MUST_FIX.replace(
        "VERDICT: FAIL\n",
        "- [HIGH] src/session.rs:142 rotate_token\n"
        "  || contract: the previous refresh token must be rejected after rotation\n"
        "  || scenario: two requests refresh successfully with the same token\n"
        "  || fix: include the previous-token state in the atomic update condition\n\n"
        "VERDICT: FAIL\n",
    )
    result = parse_text_contract(text)

    demoted_result, demoted = demote_forbidden_ci_findings(result, forbidden_command="make ci")

    assert len(demoted) == 1
    assert demoted_result.gate() == "FIX_REQUIRED"
    assert len(demoted_result.must_fix) == 1
    assert demoted_result.must_fix[0].path == "src/session.rs"


def test_convergent_keys_empty_with_a_single_reviewer():
    r = parse_text_contract(SAMPLE)
    assert convergent_keys(r) == set()


def test_convergent_keys_finds_a_key_flagged_by_two_reviewers():
    r1 = parse_text_contract(SAMPLE)
    r2 = parse_text_contract(SAMPLE)  # same finding, independently reported
    key = r1.must_fix[0].key()
    assert convergent_keys(r1, r2) == {key}


def test_convergent_keys_excludes_a_key_only_one_reviewer_flagged():
    r1 = parse_text_contract(SAMPLE)
    r2 = parse_text_contract("VERDICT: PASS\n")
    assert convergent_keys(r1, r2) == set()


def test_convergent_keys_a_reviewers_own_duplicate_finding_counts_once():
    """A single reviewer reporting the SAME key twice in one report must
    not, by itself, look like cross-reviewer agreement."""
    dup_text = SAMPLE + SAMPLE.replace("VERDICT: FAIL\n", "")
    r1 = parse_text_contract(dup_text)
    r2 = parse_text_contract("VERDICT: PASS\n")
    assert convergent_keys(r1, r2) == set()


def test_merge_inconclusive_dominates():
    inc = parse_ocr_result({"status": "success", "comments": [], "failed": [{"path": "x", "classification": "t"}]})
    passing = parse_text_contract("VERDICT: PASS\n")
    merged = merge(inc, passing)
    assert merged.role_status is RoleStatus.INCONCLUSIVE


# --- `SESSION_LOST` (docs/plans/09-session-liveness.md PR 3) ---------------


def test_gate_maps_session_lost_to_its_own_string():
    r = ReviewResult(role_status=RoleStatus.SESSION_LOST, findings=[])
    assert r.gate() == "SESSION_LOST"


def test_merge_session_lost_alone_survives():
    lost = ReviewResult(role_status=RoleStatus.SESSION_LOST, findings=[])
    passing = parse_text_contract("VERDICT: PASS\n")
    merged = merge(lost, passing)
    assert merged.role_status is RoleStatus.SESSION_LOST


def test_merge_error_outranks_session_lost():
    """A retry re-dispatches the WHOLE reviewer set, so a batch holding one
    lost conversation and one genuinely unavailable provider must still take
    the hard abort rather than re-dispatch the blocked role."""
    lost = ReviewResult(role_status=RoleStatus.SESSION_LOST, findings=[])
    err = ReviewResult(role_status=RoleStatus.ERROR, findings=[])
    assert merge(lost, err).role_status is RoleStatus.ERROR
    assert merge(err, lost).role_status is RoleStatus.ERROR


def test_merge_inconclusive_outranks_session_lost():
    """A session loss alongside an inconclusive reviewer is billed to the
    retry that re-dispatches the WHOLE set (`inconclusive_attempts`), not
    the narrower session allowance."""
    lost = ReviewResult(role_status=RoleStatus.SESSION_LOST, findings=[])
    inc = ReviewResult(role_status=RoleStatus.INCONCLUSIVE, findings=[])
    assert merge(lost, inc).role_status is RoleStatus.INCONCLUSIVE
    assert merge(inc, lost).role_status is RoleStatus.INCONCLUSIVE


KV_SAMPLE = """\
=== ext-bugbot RESULT ===
VERDICT: FAIL
COUNT_BLOCKING=1
COUNT_NON_BLOCKING=1
COUNT_CRITICAL=0
COUNT_HIGH=1
COUNT_MEDIUM=1
COUNT_LOW=0
BLOCKING_JSON=[{"file": "src/session.rs", "line": 142, "severity": "high", "title": "token reuse", "description": "the previous refresh token is not rejected after rotation", "additional_locations": []}]
NON_BLOCKING_JSON=[{"file": "src/util.rs", "line": 88, "severity": "medium", "title": "boundary handling", "description": "TTL boundary is off by one", "additional_locations": []}]
=== END ===
"""


def test_kv_contract_parses_blocking_and_non_blocking():
    r = parse_kv_contract(KV_SAMPLE)
    assert r.role_status is RoleStatus.COMPLETE
    assert len(r.must_fix) == 1
    assert len(r.advisory) == 1
    mf = r.must_fix[0]
    assert mf.path == "src/session.rs"
    assert mf.line == 142
    assert mf.severity == Severity.HIGH
    assert mf.disposition is Disposition.MUST_FIX


def test_kv_contract_gate_is_fix_required():
    assert parse_kv_contract(KV_SAMPLE).gate() == "FIX_REQUIRED"


def test_kv_contract_must_fix_marked_contract_incomplete():
    # worker.md's KV wire shape has no contract/scenario/fix breakdown --
    # every MUST_FIX from it is inherently missing that evidence.
    mf = parse_kv_contract(KV_SAMPLE).must_fix[0]
    assert mf.contract_incomplete is True


def test_kv_contract_zero_findings_pass():
    text = (
        "=== ext-bugbot RESULT ===\n"
        "VERDICT: PASS\n"
        "COUNT_BLOCKING=0\n"
        "COUNT_NON_BLOCKING=0\n"
        "BLOCKING_JSON=[]\n"
        "NON_BLOCKING_JSON=[]\n"
        "=== END ===\n"
    )
    r = parse_kv_contract(text)
    assert r.gate() == "PASS"
    assert r.findings == []


def test_kv_contract_missing_block_is_error_not_pass():
    # worker.md -> *RESULT parsing*: "Missing block ... -> cycle FAIL" --
    # must never silently read as a clean pass.
    r = parse_kv_contract("some garbled or truncated output with no RESULT block\n")
    assert r.role_status is RoleStatus.ERROR
    assert r.gate() == "ERROR"


def test_kv_contract_verdict_mismatch_recorded_not_trusted():
    text = (
        "=== ext-bugbot RESULT ===\n"
        "VERDICT: PASS\n"  # disagrees with a non-empty BLOCKING_JSON below
        "BLOCKING_JSON=[{\"file\": \"a.rs\", \"line\": 1, \"severity\": \"critical\", "
        "\"title\": \"x\", \"description\": \"y\", \"additional_locations\": []}]\n"
        "NON_BLOCKING_JSON=[]\n"
        "=== END ===\n"
    )
    r = parse_kv_contract(text)
    assert r.mismatch is VerdictMismatch.UNDECLARED_FINDINGS
    assert r.gate() == "FIX_REQUIRED"  # section membership wins, not VERDICT


def test_kv_contract_merges_with_text_contract_reviewer():
    # bugbot (kv) and review (text contract) findings merge through the same
    # deterministic merge() -- any MUST_FIX from either blocks.
    bugbot = parse_kv_contract(KV_SAMPLE)
    review = parse_text_contract("VERDICT: PASS\n")
    merged = merge(bugbot, review)
    assert merged.gate() == "FIX_REQUIRED"
    assert len(merged.must_fix) == 1


# --- contract detection (parse_role_output) ---------------------------------

_TEXT_OUT = """MUST_FIX:

ADVISORY:
- [LOW] src/a.py -- minor

VERDICT: PASS
"""

_KV_OUT = (
    "=== ext-bugbot RESULT ===\n"
    "VERDICT: PASS\nBLOCKING_JSON=[]\nNON_BLOCKING_JSON=[]\n=== END ===\n"
)


def test_text_contract_is_detected_and_not_read_as_kv():
    """Live regression: the packaged bugbot/compliance prompts ask for the
    text contract, the role->parser table sent them to the KV parser, which
    correctly reported "missing block" as ERROR -- aborting the whole scan
    on output that was perfectly well formed."""
    from reasona.finding_adapter import parse_role_output

    r = parse_role_output(_TEXT_OUT)
    assert r.role_status is RoleStatus.COMPLETE
    assert r.gate() == "PASS_WITH_NOTES"
    assert len(r.advisory) == 1


def test_kv_contract_is_still_detected():
    from reasona.finding_adapter import parse_role_output

    r = parse_role_output(_KV_OUT)
    assert r.role_status is RoleStatus.COMPLETE
    assert r.gate() == "PASS"


def test_a_malformed_kv_block_still_fails_as_kv_not_reread_as_prose():
    """Detection must not turn a broken KV block into a silent text parse --
    a `=== RESULT ===` header with no JSON arrays is a parse failure, and
    worker.md says a missing block is a cycle FAIL, never 'zero findings'."""
    from reasona.finding_adapter import parse_role_output

    broken = "=== ext-bugbot RESULT ===\nVERDICT: PASS\n=== END ===\n"
    assert parse_role_output(broken).role_status is RoleStatus.ERROR


def test_detection_keys_off_literal_markers_only():
    from reasona.finding_adapter import parse_role_output

    # prose that merely mentions the marker word is still text
    prosey = "MUST_FIX:\n\nADVISORY:\n- [LOW] a.py -- mentions BLOCKING_JSON in passing\n\nVERDICT: PASS\n"
    assert parse_role_output(prosey).role_status is RoleStatus.COMPLETE


# --- renderings observed in real reviewer output -----------------------------

def test_a_bracketed_symbol_is_not_dropped():
    """LIVE REGRESSION, and the worst failure this parser can have: a reviewer
    correctly reported a missing function as CRITICAL, wrote the symbol as
    `[delete]` because the prompt's own notation spells the optional field
    `[symbol]`, the line failed to match, and the cycle recorded
    `gate=PASS mf=0` -- a false PASS on a review that had found real
    missing code. Only the acceptance gate caught it."""
    out = (
        "MUST_FIX:\n"
        "- [CRITICAL] src/store.py [delete]\n"
        "  || contract: delete() must exist\n"
        "  || scenario: AttributeError on import\n"
        "  || fix: add it\n"
        "\nVERDICT: FAIL\n"
    )
    r = parse_text_contract(out)
    assert r.gate() == "FIX_REQUIRED"
    assert len(r.must_fix) == 1
    assert r.must_fix[0].symbol == "delete"      # brackets stripped, not kept
    assert r.must_fix[0].path == "src/store.py"


def test_an_em_dash_separates_an_advisory_description():
    """Same live output, second dropped finding: the model used `—` where the
    prompt shows `--`."""
    for dash in ("--", "—", "–"):
        out = f"MUST_FIX:\n\nADVISORY:\n- [LOW] src/store.py {dash} no dedicated test file\n\nVERDICT: PASS\n"
        r = parse_text_contract(out)
        assert len(r.advisory) == 1, dash
        assert r.advisory[0].note == "no dedicated test file"


def test_bare_symbol_and_ascii_dash_still_parse():
    """The documented shape must keep working -- the tolerances are additive."""
    out = (
        "MUST_FIX:\n- [HIGH] src/a.rs:10 rotate_token\n"
        "  || contract: c\n  || scenario: s\n  || fix: f\n"
        "\nADVISORY:\n- [MEDIUM] src/b.rs:88 parse_ttl -- boundary handling\n\nVERDICT: FAIL\n"
    )
    r = parse_text_contract(out)
    assert r.must_fix[0].symbol == "rotate_token"
    assert r.must_fix[0].line == 10
    assert r.advisory[0].note == "boundary handling"


def test_a_bracketed_symbol_with_an_em_dash_note_parses():
    """Both tolerances at once, which is how they actually arrived."""
    out = "MUST_FIX:\n\nADVISORY:\n- [LOW] src/a.py [helper] — could be simpler\n\nVERDICT: PASS\n"
    r = parse_text_contract(out)
    assert r.advisory[0].symbol == "helper"
    assert r.advisory[0].note == "could be simpler"


def test_prompts_no_longer_teach_the_bracketed_notation():
    """The parser now tolerates it, but the prompt should not be the thing
    producing it -- a meta-notation a model can reproduce literally is a
    defect in the prompt, not just in the parser."""
    from pathlib import Path

    for md in sorted((Path(__file__).resolve().parent.parent / ".reasona" / "prompts" / "rust-dev").glob("*.md")):
        text = md.read_text()
        if "MUST_FIX:" not in text:
            continue
        assert "path[:line] [symbol]" not in text, f"{md.name} still shows the ambiguous notation"
        assert "NOT wrapped in brackets" in text, f"{md.name} does not state the symbol rule"


# --- never drop silently -----------------------------------------------------

def test_a_markdown_section_heading_is_recognized():
    """LIVE REGRESSION: a reviewer wrote `## MUST_FIX`. The strict
    `MUST_FIX:` form did not match, so no disposition was ever set and EVERY
    item under it was dropped -- the role reported PASS with two findings
    sitting in its own output."""
    out = "## MUST_FIX\n\n- [CRITICAL] src/a.py\n\n## ADVISORY\n\n- [LOW] src/b.py\n\nVERDICT: FAIL\n"
    r = parse_text_contract(out)
    assert r.gate() == "FIX_REQUIRED"
    assert len(r.must_fix) == 1 and len(r.advisory) == 1


@pytest.mark.parametrize("must_fix,advisory", [
    ("**MUST_FIX:**", "**ADVISORY:**"),
    ("**MUST_FIX**:", "**ADVISORY**"),
    ("__MUST_FIX__", "__ADVISORY:__"),
    ("### **Must fix**", "Advisory:"),
])
def test_an_emphasized_section_heading_is_recognized(must_fix, advisory):
    """LIVE REGRESSION (project-e plan 66 PR 11, scan compliance c2-c4): the
    reviewer bolded both headings and wrote `VERDICT: FAIL`. No section was
    recognized, the FAIL read as unsubstantiated, and three retries fetched
    the same output until the unit blocked with its MUST_FIX never sent to
    dev."""
    out = (
        f"{must_fix}\n- [MEDIUM] docs/implementation/traffic-classification.md:115\n"
        "  || contract: the retired stage field is gone\n\n"
        f"{advisory}\n- [LOW] docs/glossary.md:1559 -- a stale row\n\nVERDICT: FAIL\n"
    )
    r = parse_text_contract(out)
    assert r.gate() == "FIX_REQUIRED"
    assert [f.path for f in r.must_fix] == ["docs/implementation/traffic-classification.md"]
    assert [f.path for f in r.advisory] == ["docs/glossary.md"]


def test_a_bold_phrase_inside_prose_opens_no_section():
    """Only a heading alone on its line opens a section: an advisory item
    that mentions **MUST_FIX** mid-sentence stays advisory."""
    out = "ADVISORY:\n- [LOW] src/a.py -- not **MUST_FIX** yet, but close\n\nVERDICT: PASS\n"
    r = parse_text_contract(out)
    assert r.gate() == "PASS_WITH_NOTES"
    assert len(r.advisory) == 1 and not r.must_fix


@pytest.mark.parametrize("line,expected_path", [
    ("- [HIGH] src/store.py:9-10 [keys function]", "src/store.py:9-10"),
    ("- [HIGH] src/store.py (no test file)", "src/store.py"),
    ("- [CRITICAL] src/a.py :: something odd", "src/a.py"),
])
def test_an_unparseable_item_still_becomes_a_finding(line, expected_path):
    """Widening the strict shape one rendering at a time does not converge --
    one live run produced a bracketed symbol WITH a space, a parenthetical, a
    line RANGE and an em dash. For a gate whose failure mode is a false PASS,
    "I could not parse this" must never render as "there was nothing here"."""
    r = parse_text_contract(f"MUST_FIX:\n{line}\n\nVERDICT: FAIL\n")
    assert r.gate() == "FIX_REQUIRED"
    assert len(r.must_fix) == 1
    f = r.must_fix[0]
    assert f.path == expected_path
    assert f.contract_incomplete is True   # evidence was not extractable
    assert f.raw == line                   # nothing thrown away


def test_section_membership_still_decides_disposition_for_loose_items():
    """An unparsed line in ADVISORY must NOT block; one in MUST_FIX must."""
    out = "MUST_FIX:\n\nADVISORY:\n- [LOW] src/a.py (some prose)\n\nVERDICT: PASS\n"
    r = parse_text_contract(out)
    assert r.gate() == "PASS_WITH_NOTES"
    assert len(r.must_fix) == 0 and len(r.advisory) == 1


def test_a_well_formed_item_still_takes_the_structured_path():
    """The catch-all is a fallback, not a replacement -- path/line/symbol and
    the evidence fields must still be extracted when they are there."""
    out = (
        "MUST_FIX:\n- [HIGH] src/a.rs:10 rotate_token\n"
        "  || contract: c\n  || scenario: s\n  || fix: f\n\nVERDICT: FAIL\n"
    )
    f = parse_text_contract(out).must_fix[0]
    assert (f.path, f.line, f.symbol) == ("src/a.rs", 10, "rotate_token")
    assert f.contract_incomplete is False


def test_a_severity_line_outside_any_section_is_not_invented_into_a_finding():
    """The catch-all keys off section membership; prose elsewhere in the
    report must not become findings."""
    out = "Some preamble mentioning - [HIGH] nothing in particular\n\nVERDICT: PASS\n"
    assert parse_text_contract(out).gate() == "PASS"


def test_convergent_keys_groups_by_location_not_full_key():
    """A-5 regression: two independent reviewers describing the SAME real
    defect at the SAME path::symbol, but in their OWN words, must still
    read as cross_reviewer_convergence -- grouping by `Finding.key()`
    (which folds the description text in) required near-verbatim wording
    agreement between two different models, which they essentially never
    produce, leaving this trigger dead in practice."""
    same_location_worded_differently = """\
MUST_FIX:
- [HIGH] src/session.rs:142 rotate_token
  || contract: a stale token must not still authenticate after rotation
  || scenario: replay the old token immediately after rotating it
  || fix: check the token generation counter before accepting it

VERDICT: FAIL
"""
    r1 = parse_text_contract(SAMPLE)
    r2 = parse_text_contract(same_location_worded_differently)
    assert r1.must_fix[0].key() != r2.must_fix[0].key()  # different wording -> different key
    assert r1.must_fix[0].location() == r2.must_fix[0].location()  # same path::symbol
    result = convergent_keys(r1, r2)
    assert result == {r1.must_fix[0].key(), r2.must_fix[0].key()}


_NO_SYMBOL = """\
MUST_FIX:
- [HIGH] src/session.rs:9
  || contract: the module must not import from the transport layer
  || scenario: a transport type leaks into a domain signature
  || fix: move the conversion behind the port

VERDICT: FAIL
"""


def test_prior_location_context_carries_the_earlier_contract_verbatim():
    """The three-cycle case this exists for: the same symbol re-flagged with
    completely different wording, which `key()` cannot see."""
    reworded = SAMPLE.replace(
        "the previous refresh token must be rejected after rotation",
        "rotation must not leave a usable stale token behind",
    )
    prior = parse_text_contract(SAMPLE).must_fix
    current = parse_text_contract(reworded).must_fix
    assert current[0].key() != prior[0].key()

    ctx = prior_location_context(current, prior)

    entry = ctx[current[0].key()]
    assert entry["match"] == "symbol"
    assert entry["prior_contracts"] == [prior[0].contract]


def test_prior_location_context_is_empty_on_a_first_cycle():
    current = parse_text_contract(SAMPLE).must_fix
    assert prior_location_context(current, []) == {}


def test_prior_location_context_ignores_a_different_location():
    prior = parse_text_contract(SAMPLE).must_fix
    elsewhere = parse_text_contract(SAMPLE.replace("src/session.rs", "src/other.rs")).must_fix
    assert prior_location_context(elsewhere, prior) == {}


def test_prior_location_context_marks_a_symbolless_hit_as_file_level():
    """An empty symbol makes the location the whole FILE, which collides far
    more readily than a real symbol hit -- the reader has to be able to
    weigh the two differently. All 39 of this repo's own measured matches
    were symbol-level, but 15 of its 208 MUST_FIX findings carry no symbol,
    so the weaker form is reachable here and is the common case in
    `target-dev-plugins`' corpus."""
    prior = parse_text_contract(_NO_SYMBOL).must_fix
    current = parse_text_contract(
        _NO_SYMBOL.replace("must not import from the transport layer", "must stay transport-free")
    ).must_fix
    assert prior[0].symbol is None

    entry = prior_location_context(current, prior)[current[0].key()]
    assert entry["match"] == "file"


def test_prior_location_context_carries_every_finding_at_one_location():
    """A location that already held two findings is exactly the case where a
    match is most likely to be unrelated -- the dev needs all of them to
    judge that, not the first."""
    two_at_one_location = SAMPLE + SAMPLE.replace(
        "the previous refresh token must be rejected after rotation", "a second, unrelated rule",
    ).replace("VERDICT: FAIL\n", "")
    prior = parse_text_contract(two_at_one_location).must_fix
    current = parse_text_contract(SAMPLE).must_fix

    assert len(prior_location_context(current, prior)[current[0].key()]["prior_contracts"]) == 2


# --- ocr's payload is untrusted, and every field of it can be null --------

def test_ocr_null_comments_is_an_empty_review_not_a_crash():
    """`dict.get(key, default)` substitutes the default only when the KEY
    IS ABSENT. ocr sends `"comments": null` on some clean runs, and that
    returned `None` straight into the loop -- a `TypeError` that killed
    plan 54-2's whole run mid-review. The `failed` read one line above was
    already `or []`; this is that same rule, applied consistently."""
    r = parse_ocr_result({"status": "complete", "comments": None, "failed": None})
    assert r.role_status is RoleStatus.COMPLETE
    assert r.findings == []


def test_ocr_comments_that_is_not_a_list_is_inconclusive():
    """Malformed, not empty. `INCONCLUSIVE` earns a bounded retry; silently
    reading it as "no findings" would report a clean review that never
    happened."""
    r = parse_ocr_result({"status": "complete", "comments": {"path": "a.py"}})
    assert r.role_status is RoleStatus.INCONCLUSIVE
    assert r.findings == []


def test_an_unmappable_comment_is_inconclusive_never_dropped():
    """A comment whose severity is missing, null, or unknown cannot be
    mapped to a disposition. Skipping it would DISCARD a real finding and
    let the defect it names through review -- the one direction this
    module's docstring says never to fail in. The whole result goes
    INCONCLUSIVE instead, so the reviewer simply runs again."""
    for comment in (
        {"path": "a.py"},                                # no severity at all
        {"path": "a.py", "severity": None},              # present but null
        {"path": "a.py", "severity": "catastrophic"},    # outside the map
        {"severity": "high"},                            # no path
        "not even an object",
    ):
        r = parse_ocr_result({"status": "complete", "comments": [comment]})
        assert r.role_status is RoleStatus.INCONCLUSIVE, comment
        assert r.findings == []


def test_a_well_formed_comment_still_becomes_a_finding():
    """The negative case for all three rules above -- the defensive reads
    must not swallow a real finding."""
    r = parse_ocr_result({
        "status": "complete",
        "comments": [{"path": "a.py", "severity": "high", "start_line": 3, "content": "boom"}],
    })
    assert r.role_status is RoleStatus.COMPLETE
    assert len(r.findings) == 1
    assert r.findings[0].path == "a.py"


# --- a reviewer's JSON block that cannot be read is not a clean review ----

def test_a_truncated_blocking_block_is_inconclusive_not_a_pass():
    """`_elements()` returned `[]` on a JSONDecodeError, so a block that
    was PRESENT but unreadable was indistinguishable from a reviewer that
    found nothing -- and `gate()` answered PASS. An agent's output is
    truncated whenever its dispatch is killed or hits a token limit, so
    this is the module's own stated failure mode ("a lost MUST_FIX makes
    the review gate report PASS on output that found a CRITICAL"), reached
    silently instead of by a crash."""
    r = parse_kv_contract(
        'BLOCKING_JSON=[{"file": "a.rs", "severity": "hi\nNON_BLOCKING_JSON=[]\nVERDICT: FAIL'
    )
    assert r.gate() == "INCONCLUSIVE"
    assert r.must_fix == []


def test_a_truncated_block_is_inconclusive_even_with_no_verdict_line():
    """The variant with no adjacent signal at all: the mismatch record
    only fires when a VERDICT line happens to disagree, so this case had
    no signal whatsoever."""
    r = parse_kv_contract(
        'BLOCKING_JSON=[{"file": "a.rs", "severity": "hi\nNON_BLOCKING_JSON=[]'
    )
    assert r.gate() == "INCONCLUSIVE"


def test_a_non_object_element_is_inconclusive_not_a_crash():
    """`_elements()` checked that the payload was a list, never that its
    entries were objects -- the same gap `parse_ocr_result()` had one
    field over, on the path every claude/codex reviewer takes."""
    for block in ("[null]", '["just text"]', "[[]]", "[3]"):
        r = parse_kv_contract(f"BLOCKING_JSON={block}\nNON_BLOCKING_JSON=[]")
        assert r.gate() == "INCONCLUSIVE", block


def test_a_non_object_element_in_the_advisory_block_counts_too():
    """Both blocks go through the same reader, so both must be checked."""
    r = parse_kv_contract("BLOCKING_JSON=[]\nNON_BLOCKING_JSON=[null]")
    assert r.gate() == "INCONCLUSIVE"


def test_an_empty_block_is_still_a_clean_pass():
    """The negative case, and the one that matters most: `[]` means the
    reviewer found nothing, and must not become INCONCLUSIVE -- that would
    turn every clean review into a retry."""
    r = parse_kv_contract("BLOCKING_JSON=[]\nNON_BLOCKING_JSON=[]\nVERDICT: PASS")
    assert r.gate() == "PASS"


def test_a_sparse_but_well_formed_element_is_still_a_finding():
    """A dict missing optional fields is degraded on purpose (it gets
    `contract_incomplete`), not unreadable -- the new check must not
    swallow it."""
    r = parse_kv_contract('BLOCKING_JSON=[{}]\nNON_BLOCKING_JSON=[]')
    assert r.gate() == "FIX_REQUIRED"
    assert len(r.must_fix) == 1


# --- a FAIL nobody substantiated is a re-review, not a pass ---------------

def _kv(blocking: str, verdict: str | None) -> str:
    tail = f"\nVERDICT: {verdict}" if verdict else ""
    return f"BLOCKING_JSON={blocking}\nNON_BLOCKING_JSON=[]{tail}"


_FINDING = '[{"file": "a.rs", "line": 1, "severity": "high", "title": "t", "description": "d"}]'


def test_a_verdict_of_fail_with_no_blocking_findings_is_inconclusive():
    """The reviewer says it rejected the code and then lists nothing to
    fix. Two readings, and its output cannot tell them apart: it found
    something and failed to write it into the section (a lost MUST_FIX,
    passed on code the reviewer rejected), or its VERDICT line is simply
    wrong. That is the "verification did not produce a readable result"
    condition, so it earns `INCONCLUSIVE`'s bounded re-dispatch of the
    SAME role -- sending it to dev would dispatch a fix against nothing."""
    r = parse_kv_contract(_kv("[]", "FAIL"))
    assert r.gate() == "INCONCLUSIVE"
    assert r.mismatch is VerdictMismatch.UNSUBSTANTIATED_FAIL


def test_a_verdict_of_pass_over_real_findings_still_goes_to_dev():
    """The other direction of the same disagreement, and it must NOT
    change: section membership is authoritative, so findings the reviewer
    listed are real work whatever its VERDICT line claims. Re-reviewing
    here would discard them."""
    r = parse_kv_contract(_kv(_FINDING, "PASS"))
    assert r.gate() == "FIX_REQUIRED"
    assert r.mismatch is VerdictMismatch.UNDECLARED_FINDINGS


def test_an_agreeing_verdict_gates_on_the_sections_as_before():
    """Both agreeing directions are unchanged."""
    assert parse_kv_contract(_kv(_FINDING, "FAIL")).gate() == "FIX_REQUIRED"
    assert parse_kv_contract(_kv("[]", "PASS")).gate() == "PASS"


def test_a_missing_verdict_line_claims_nothing_and_gates_on_the_sections():
    """No VERDICT line is no claim, so there is nothing to disagree with —
    a clean review must not become INCONCLUSIVE for staying silent."""
    r = parse_kv_contract(_kv("[]", None))
    assert r.gate() == "PASS"
    assert r.mismatch is VerdictMismatch.NONE


def test_merge_carries_an_unsubstantiated_fail_from_any_reviewer():
    """The scan stage merges bugbot and compliance, and `merge()` drops
    `verdict_tail` — so without carrying the judgement itself, one
    scanner's unsubstantiated FAIL would vanish into a clean merged pass."""
    clean = parse_kv_contract(_kv("[]", "PASS"))
    unsubstantiated = parse_kv_contract(_kv("[]", "FAIL"))

    assert merge(clean, unsubstantiated).gate() == "INCONCLUSIVE"
    assert merge(clean, clean).gate() == "PASS"


#: project-e plan 66 pr-59 (2026-10-12): codex failed the turn at capacity, and
#: its last message before that is what the dispatch handed over.
_PROGRESS_NOTE = (
    "스키마와 실행 경로에서 두 키 및 검사 49를 삭제한 것을 확인했습니다. "
    "남은 참조와 출하 cascade의 동작 보존, 양·음성 테스트를 대조하겠습니다."
)


@pytest.mark.parametrize("text", [
    pytest.param(_PROGRESS_NOTE, id="progress-note"),
    pytest.param("API Error: 529 Overloaded. This is a server-side issue.", id="api-error"),
    pytest.param("cycle 5 보고(VERDICT: PASS)는 그대로 유효합니다. MUST_FIX 없음.", id="quotes-the-block-mid-line"),
    pytest.param("- [HIGH] src/a.rs:10 foo\n  || contract: c\n", id="item-under-no-heading"),
])
def test_output_with_no_block_is_marked_missing_block(text):
    """A turn cut short leaves a note, not a review: no section heading
    and no VERDICT line. That is the absence of a verdict, never a clean
    one."""
    assert parse_role_output(text).missing_block is True


@pytest.mark.parametrize("text", [
    pytest.param("MUST_FIX:\n\nADVISORY:\n", id="empty-sections"),
    pytest.param("VERDICT: PASS\n", id="verdict-only"),
    pytest.param("## ADVISORY\n- [LOW] src/a.rs -- a note\n", id="one-section"),
    pytest.param("BLOCKING:\n\nNON_BLOCKING:\n", id="v1-headings"),
    pytest.param("MUST_FIX: 없음\n\nADVISORY: 없음\n", id="heading-with-inline-text"),
    pytest.param(SAMPLE, id="full-review"),
])
def test_output_with_a_block_is_not_marked_missing_block(text):
    assert parse_role_output(text).missing_block is False


def test_a_kv_block_is_not_marked_missing_block():
    assert parse_role_output(_kv("[]", "PASS")).missing_block is False


def test_merge_carries_a_missing_block_from_any_reviewer():
    """One reviewer's absent review must not vanish behind another's clean
    one, and the merged result still says why it is inconclusive."""
    clean = parse_text_contract("VERDICT: PASS\n")
    held = ReviewResult(role_status=RoleStatus.INCONCLUSIVE, missing_block=True)
    never_ran = ReviewResult(role_status=RoleStatus.INCONCLUSIVE)

    assert merge(clean, held).gate() == "INCONCLUSIVE"
    assert merge(clean, held).missing_block is True
    assert merge(clean, never_ran).missing_block is False
