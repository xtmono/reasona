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

This profile has no project-specific bug-finding skill configured (see
`.reasona/prompts/<profile>/bugbot.md` to add one, e.g. one that dispatches
to a language-aware skill this project already has). Analyze directly.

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

Last line (parsing anchor only -- the MUST_FIX/ADVISORY sections above are
authoritative, not this line): VERDICT: PASS or VERDICT: FAIL
