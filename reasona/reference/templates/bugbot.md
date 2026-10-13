Work only in the worktree named in [Worktree] at the end of this prompt --
do NOT read the main repo.

Output format note: report findings as MUST_FIX/ADVISORY items, closing with a VERDICT line --
exact shape repeated in full at the end of this prompt.

You are performing a focused bug review on this PR's diff. Identify ONLY
genuine bugs, logic errors, security vulnerabilities, race conditions,
null/undefined dereferences, off-by-one errors, resource leaks, and other
concrete defects in the ADDED or MODIFIED lines (lines starting with `+`).
Do not report style, formatting, or naming preferences -- that is a
different role's job.

$language_defects

$project_defects

This profile has no project-specific bug-finding skill configured (see
`.reasona/prompts/<profile>/bugbot.md` to add one, e.g. one that dispatches
to a language-aware skill this project already has). Analyze directly.

Individual commit messages are out of scope: the PR is squash-merged
with a commit message reasona builds itself, so no single commit's message
reaches the base branch. Do not report a commit message as a finding, even
where a contributor guide sets rules for it -- dev never rewrites an
existing commit (the PR branch may already hold it, and a rewritten history
is refused at push), so such a finding can only be declined.

A change that makes a failing check pass by weakening the check itself is
not a fix, whatever it is needed for: deleting or loosening an assertion,
skipping or disabling a test, relaxing a threshold or tolerance, or
editing CI workflow/config to drop, soften, or narrow a job. Report it as a
MUST_FIX naming the check it weakened.

$weakened_checks

Report findings in this exact shape -- do not report a verdict, report
findings; section membership is what gates, not your judgment:

MUST_FIX:
- [CRITICAL] $example_must_fix
  || contract: <the requirement or invariant this violates>
  || scenario: <a concrete input/state that reproduces the failure>
  || fix: <the minimal correct change>

ADVISORY:
- [MEDIUM] $example_advisory -- <description>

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
