# AI Agent Entry

Read `docs/ARCHITECTURE.md` before starting any work. Every agent uses this
file — there is no tool-specific entry point.

It is the overview of this project's design. The reasoning behind each behavior,
including the dispatch contract and cycle-gate behavior, is in `docs/decisions/`.

If any instruction conflicts with other files, `docs/ARCHITECTURE.md` takes
precedence.

Read `CONTRIBUTING.md` for this repository's issue/PR/commit conventions.

## Repository rules

- reasona is a general-purpose tool. Code, prompts, and reference files carry no target repository's
  rules, lists, section numbers, or name. A measured example in a document or comment describes its
  source generically ("a Rust repository with 40 PR units"), never by name.
- A change may alter an existing behavior when it has to. Explain to the developer, a person, what it
  alters and every side effect that follows, and state the altered behavior in its
  decision record; a behavior change left unexplained is a defect. A change to prompt or
  plan-format text names the roles that read it, and one that can move an LLM verdict is measured
  before it lands.
- Docs describe the current behavior; a sentence the code no longer matches is fixed in the same
  change. A record under `docs/decisions/` describes the code at the time of its decision and is not
  rewritten. `docs/ARCHITECTURE.md` and the user docs are rewritten freely.
- A behavior change adds a record `docs/decisions/3.N-<slug>.md` and a row in
  `docs/decisions/README.md`: the problem, the change, and a `Tests:` line naming the tests.
- A defect-free change comes before a faster one.
- Test-first development done directly in this repository runs the tests for what it touched while
  editing, and the whole suite once before each commit: `python -m pytest -q -n auto`. A reasona
  pipeline role working on this repository does not: the driver runs the configured CI gate, and the
  role's own assignment tells it not to run the whole suite.
- A test that fails intermittently is investigated, not rerun until it passes. If the cause lies
  outside the change at hand, report it.

## Rules that do not live here

The general (language-agnostic) coding guide and the git workflow are **not**
in this repository — they come from your agent configuration and apply to
every project you touch. This repository does not restate them; where
this file, `docs/ARCHITECTURE.md`, or `CONTRIBUTING.md` states a stricter
or repository-specific rule, that one wins.
