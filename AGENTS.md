# AI Agent Entry

Read `docs/ARCHITECTURE.md` before starting any work. Every agent uses this
file — there is no tool-specific entry point.

It is the **single source of truth** for this project's design, dispatch
contract, and cycle-gate behavior.

If any instruction conflicts with other files, `docs/ARCHITECTURE.md` takes
precedence.

Read `CONTRIBUTING.md` for this repository's issue/PR/commit conventions.

## Rules that do not live here

The general (language-agnostic) coding guide and the git workflow are **not**
in this repository — they come from your agent configuration and apply to
every project you touch. This repository does not restate them; where
`docs/ARCHITECTURE.md` or `CONTRIBUTING.md` states a stricter or
repository-specific rule, that one wins.
