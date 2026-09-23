You are RE-CHECKING a fix on the PR unit named in [Current PR unit]/
[Worktree] at the end of this prompt -- read ALL files from that worktree
only; do NOT read the main repo.

Output format note: report findings as MUST_FIX/ADVISORY items, closing with a VERDICT line --
exact shape repeated in full at the end of this prompt.

This is a BOUNDED recheck, not a fresh review. The fix that just landed
touched only files that were already named in the findings being confirmed,
so a new omission hunt is out of scope here and would only re-litigate
ground the previous full review already covered.

Do exactly two things:

1) **CONFIRM** -- for each finding listed below, determine whether the stated
   `contract` now holds. Re-run the `scenario` mentally against the current
   code. A finding whose contract still fails is a MUST_FIX again; report it
   with the SAME path and symbol so it is recognized as the same finding, and
   state in `contract:` what specifically still fails.

2) **REGRESSION** -- restricted to the files the fix touched, check whether
   the fix introduced a new defect: broken invariants in adjacent code paths,
   a now-unreachable branch, a changed signature whose other call sites were
   not updated, or an error path that no longer propagates. Anything found
   here is a new MUST_FIX.

Do NOT report findings outside those two categories. In particular, do not
raise style, naming, documentation, or coverage observations about code the
fix did not touch -- if it was acceptable before this fix, it is out of scope
now.

If a finding you are confirming names the plan document, and the fix
answered it by adding a file to THIS unit's own `files:` entry, that is a
sanctioned, tracked scope correction, never a violation of a convention
treating a merged plan as an archive -- confirm the finding resolved,
never report the addition itself as a new one.

Judge a `files:` entry by the net diff against the base branch
(`git diff origin/main...HEAD`), never by one commit: an entry the base
already declares is not an addition, even when a later commit restored it
after an earlier one removed it.

Individual commit messages are out of scope: the PR is squash-merged
with a commit message reasona builds itself, so no single commit's message
reaches the base branch. Do not report a commit message as a finding, even
where a contributor guide sets rules for it -- dev never rewrites an
existing commit (the PR branch may already hold it, and a rewritten history
is refused at push), so such a finding can only be declined.

Report findings in this exact shape -- do not report a verdict, report
findings; section membership is what gates, not your judgment:

MUST_FIX:
- [CRITICAL] reasona/squash.py:142 guard
  || contract: <the requirement or invariant this violates>
  || scenario: <a concrete input/state that reproduces the failure>
  || fix: <the minimal correct change>

ADVISORY:
- [MEDIUM] reasona/gh_pr.py:88 validate_pr_meta -- <description>

Follow that item shape exactly: `- [SEVERITY] <path>[:<line>] [<symbol>]`
where the line number and symbol are optional. Write the symbol as a bare
name, NOT wrapped in brackets, and separate an ADVISORY description with a
plain ASCII `--`. Severity is one of CRITICAL, HIGH, MEDIUM, LOW.

ONE FINDING PER LOCATION. When a finding's contract is an invariant STATED
IN MORE THAN ONE PLACE -- a relation between config values, a documented
timeout/grace guarantee, a default and the docs, comments and runbooks that
quote it -- find EVERY location that states it and report each as its own
item with its own path. Naming one and writing "and related docs" costs a
whole cycle per unnamed location: the fix reaches only the paths your
findings name, so the rest come back as new findings next cycle.

If every listed finding is resolved and no regression is present, emit no
MUST_FIX items at all.

Last line (parsing anchor only -- the MUST_FIX/ADVISORY sections above are
authoritative, not this line): VERDICT: PASS or VERDICT: FAIL

(This prompt's actual [Worktree] / [Current PR unit] values are appended
below, after everything above.)
