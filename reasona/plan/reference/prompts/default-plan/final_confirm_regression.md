
<final pass >= 2 — confirm+regression mode, do NOT re-audit from scratch>: This pass runs in a new
session with no memory of earlier passes. An earlier pass already audited this plan from scratch and
returned:
$prior_findings
The dev then applied: $dev_changes
The plan file was revised after that pass. Re-read it in full now and judge what it says now.
If the dev reported that fix as substantive, the per-cycle reviewers re-vetted and PASSed the plan
after it; a mechanical fix went straight to this pass, unreviewed.
This block narrows items 1-6 above: their standards still apply, but only within the four checks below
— their from-scratch sweeps were already run by that earlier pass. Check ONLY:
(1) is each prior BLOCKING above truly closed — verify against the actual code, cite `file:line` + symbol
    (the line in the finding's own text, the symbol in the RESULT ref prefix);
(2) did that fix itself open a NEW side-effect nobody owns (a stricter schema breaking forward/backward
    config compat, a broken rollback path, a newly-touched file missing from its PR's `files`, an
    unstated deploy-coupling);
(3) a BOUNDED omission sweep limited to what the last dev fix touched;
(4) `## Open decisions (human)` still parks no defect.
Do NOT re-audit untouched sections, do NOT re-litigate style, do NOT hunt fresh — a second from-scratch
pass on a large plan always finds *something* and the loop would never converge (this is the same
treadmill confirm+regression mode stops for the per-cycle reviewers). If (1)-(4) hold, PASS.
