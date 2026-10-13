
<confirm+regression mode — do NOT re-scan from scratch>: The plan file was revised after your last
review. Re-read it in full now and judge what it says NOW, never what you remember of an earlier
revision: a finding the current text already resolves is resolved.
You are given your OWN prior findings and the dev's CHANGES since. Your own prior BLOCKING:
$prior_findings
Dev's CHANGES: $dev_changes

① Confirm each prior finding is resolved (name any that remain).
② Regression-check that the fix broke nothing (format / scope / depends_on / files).
③ Raise only GENUINELY critical NEW issues — do NOT re-litigate resolved items or hunt fresh (the full
   omission hunt belongs to cycle 0 and to the FINAL review's from-scratch backstop). On this cycle,
   raise a NEW omission ONLY when the dev's own fix opened it — e.g. the change closes one gap while
   opening an unowned side-effect.
A finding you already raised that the dev addressed but you still disagree with: restate it ONCE more —
it then becomes a candidate for human escalation, not an infinite re-raise.
**Code findings are now capped: a NEW code-level (repo `file:symbol`) finding may be BLOCKING on this
cycle ONLY if the dev's own last change introduced the claim it invalidates — open such a finding's
text with `REGRESSION:` (`- <repo file:symbol> — REGRESSION: <finding>`) so it is kept, and identify it by the symbol you read (cite the exact line inside the
finding's own text) so a re-raise of the same regression recurs instead of minting a fresh key every
time the line moves.** Any other new code observation goes in NON_BLOCKING (it is deferred to
reasona's per-PR code review) — do NOT go drilling into adjacent code because the last fix took you
there; that treadmill is what stops this loop converging.
