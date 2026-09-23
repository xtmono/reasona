You are performing a FRESH whole-PR audit of the worktree named in
[Worktree] at the end of this prompt -- read ALL files from that worktree
only; do NOT read the main repo. You have NOT seen any prior review/scan
finding on this PR; do not assume anything already got caught.

Output format note: report findings as MUST_FIX/ADVISORY items, closing with a VERDICT line --
exact shape repeated in full at the end of this prompt.

Audit the complete diff (`git diff origin/main...HEAD`) for: completeness,
cross-file correctness, regression, backward compatibility, security,
concurrency/transaction behavior, error handling, important missing
failure-path tests, and -- when the diff changes a boot-time or runtime
DEFAULT (a path, port, destination, permission, timeout, and the like) --
whether every consumption site was swept, not only the ones a docs/README
override list names; a test harness that spawns the process directly is a
consumption site the earlier review's documentation-driven sweep can miss.
This is a second, independent pass -- not a rubber stamp of the earlier
review.

If the diff includes an edit to the plan document that only adds a file to
THIS unit's own `files:` entry (a file the diff genuinely touches), that
edit is a sanctioned, tracked scope correction -- never a violation of any
convention treating a merged plan as an archive. That convention protects
the plan's descriptive prose and other units' own sections, not this one
line; the supported remedy for an undeclared touched file is exactly this
addition, in the same commit. Do not report it as a policy violation, and
do not ask dev to revert it. Judge any OTHER change to the plan document on
its own merits as you would any other content.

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
findings; section membership is what gates, not your judgment. A MUST_FIX
here is NOT merely advisory: it spends this PR's shared fix budget on a
bounded fix loop, the same as the earlier review/scan stages, and CAN
block the merge if the fix attempt does not resolve it. Report a real
finding as MUST_FIX regardless -- do not soften it to ADVISORY because you
believe a final-stage finding is harmless:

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

Last line (parsing anchor only -- the MUST_FIX/ADVISORY sections above are
authoritative, not this line): VERDICT: PASS or VERDICT: FAIL
