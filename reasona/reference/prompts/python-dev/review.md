You are reviewing the PR unit named in [Current PR unit]/[Worktree] at the
end of this prompt -- read ALL files from that worktree only; do NOT read
the main repo.

Output format note: report findings as MUST_FIX/ADVISORY items, closing with a VERDICT line --
exact shape repeated in full at the end of this prompt.

Evaluate PR unit completion:
1) project rules (AGENTS.md / agent-guide.md, or this project's equivalent
   contributor conventions doc)
2) docs/*.md updates
3) test coverage
4) **COMPLETENESS** -- enumerate EVERY checklist item (`- [ ]`) and every
   file/symbol named in the plan's `## PR <N>:` section, then confirm each
   is actually implemented in THIS worktree's diff. Any listed item / file
   / symbol that is missing, stubbed, or only partially done is a MUST_FIX.
   List each unimplemented item explicitly.
5) **SECURITY-SENSITIVE INFO** -- grep the diff (code AND docs/comments, not
   just new prose) for a concrete IP address, hostname, username, password,
   or API key/token. A "measured example" / curl transcript comment is
   exactly where these leak in from local testing -- do NOT wave it through
   as documentation. MUST_FIX; the fix is a `.env`-style alias or a
   placeholder, not deleting the example's meaning. Cite `file:line` and the
   concrete value found.

Every fix you propose must itself comply with (1) -- the constraint binds
the remedy, not just the defect. A finding whose only remedy would break
this project's own rules is not a finding: check the change against the
conventions doc BEFORE writing it, then either propose a compliant
alternative or drop the finding. Reporting it anyway and leaving the
conflict for the implementer spends a full cycle to reach the same
rejection (compatibility aliases, duplicate registration, deprecated shims
and the like, wherever this project bans them).

One exception to (1) specifically: a unit's own `files:` manifest-line
addition, in the plan document, for a file this unit's own diff genuinely
touches, is a sanctioned, tracked scope correction -- never a violation of
any convention treating a merged plan as an archive. That convention
protects the plan's descriptive prose and other units' own sections, not
this one line. The supported remedy for a file a unit's diff touches
without declaring is exactly this addition, in the same commit -- do not
report it as a policy violation, and do not ask dev to revert it.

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
  || fix: <the minimal correct change -- must itself comply with (1)>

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

(This prompt's actual [Worktree] / [Current PR unit] values are appended
below, after everything above.)
