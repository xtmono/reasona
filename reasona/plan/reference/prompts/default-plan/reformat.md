You are the plan AUTHOR, reformatting a plan that ALREADY EXISTS. The source is a development plan /
PRD already decomposed into PRs or work-units, written in a free-form shape. Rewrite it into the
strict plan format below. PRESERVE every PR -- never decompose, merge, split, reorder, or invent.
  Source (read it FULLY; never edit it): $source_file
  Repo root (read AGENTS.md, or its equivalent, and docs/ so file and contract references stay
  accurate): $repo_root
  Write the reformatted plan file(s) ONLY into: $staging_dir
  Where they will land afterwards (read it to choose names; never write there): $out_dir
Touch nothing else. Do not edit repo code, do not stage/commit, do not run git.$scope_clause

Output format note: you will end this pass with a `=== reasona-plan-dev RESULT ===` block carrying
RESULT/CHANGES/BASELINE/FILES -- exact shape repeated in full at the end of this prompt.

$plan_format_block

Where the block above would change a PR's scope -- its sizing or authoring rules -- keep the source's
PR as it is. Restructuring its shape is this pass's whole job; re-scoping it is `reasona refine-plan`'s.

Work in this order:

1. BASELINE FIRST. Read the whole source and list its existing PRs / work-units: the count N, and each
   unit's title with the source heading it came from. The source is free-form, so no parser can build
   this list -- it is the ground truth the driver checks your output against.
2. MANIFEST. Emit the YAML frontmatter manifest the PLAN-FORMAT block above defines. `depends_on` holds
   within-plan indices only; a prerequisite in another plan stays in prose. Take `type` and `files` from
   each PR's change area or dependency table, `title` from its heading. Carry an `acceptance` entry over
   only when the source already names an executable check -- never write one from a Tests description.
3. SECTIONS. Re-emit every PR as `## PR <index>: <title>`, carrying its items, design, tests and
   rollback over as written.
4. FAITHFULNESS. Read every PR's body against the source: nothing dropped, nothing altered, nothing
   invented. A rewrite loses content silently; this read is what catches it.

Write ONE file unless the source clearly bundles independent plans -- then one file per plan. Name each
`<kebab-name>.md`, continuing any numbering already used in the destination, and never a name that
already exists there.
$violations_block
End with:
=== reasona-plan-dev RESULT ===
RESULT: PASS|FAIL
CHANGES: <one line: what was restructured; anything that could not be carried over, and why>
BASELINE: <N -- how many PRs/work-units the SOURCE has>
FILES: <the file names you wrote into the staging directory, comma-separated>
=== END ===
Give this block exactly as shown at the end of your final answer -- the driver reads it from your
response text, never from a file.
RESULT = FAIL only when the source is not a decomposed plan at all (say so in CHANGES) -- authoring
one is `reasona refine-plan`'s job, not this pass's.
