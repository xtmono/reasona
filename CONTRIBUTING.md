# Contributing

Pull requests are welcome. Open an issue first for a change that alters behavior, so the approach is
agreed before the work; a typo or a small fix can go straight to a pull request.

Write issues, commit messages, and pull requests in English. Keep code identifiers and quoted
CLI or log text exactly as they appear in the source.

## Setup

```bash
git clone https://github.com/<you>/reasona && cd reasona     # your fork
uv venv && uv pip install -e ".[test]"                       # or: pip install -e ".[test]"
python -m pytest -q -n auto
```

The whole suite takes a few minutes. Run it once before each commit, and the tests for what
you touch while you edit. CI runs the same suite on every pull request.

## Repository rules

[`AGENTS.md`](AGENTS.md) "Repository rules" applies to people as well as agents: reasona stays a
general-purpose tool, a behavior change adds a decision record under `docs/decisions/`, and docs are
fixed in the same change as the code they describe. [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)
is the design overview; read the parts your change touches.

## Tests

- Cover both sides: the positive case (the thing happens and the result is right) and the negative
  case (clean input, no false positive).
- Fixing a bug: write the test first, watch it fail, then fix it and watch it pass.
- Where a conversion crosses a boundary, include an input where the two sides differ: non-ASCII
  text for character and byte offsets, a non-UTC time zone, an unnormalized string.
- Test behavior through code. Never assert on another file's or document's text.
- Never regenerate a snapshot or fixture to make a failing test pass.
- A test that fails intermittently is investigated, not rerun until it passes.

## Changing and removing code

- Search before you add. Reuse or extend an existing function, type, constant, or config key rather
  than adding a near-duplicate.
- Replacing something deletes what it replaced, in the same change. Leave no commented-out code and
  no deprecation shim for code inside this repository.
- Delete the whole footprint: unused imports, helpers, tests, config keys, and docs that name it.
- Rename in one change: every producer and consumer, including tests, docs, and serialized names.
- Comments describe the current code, never its history. Cite symbols, never line numbers.
- Keep refactoring and behavior changes in separate commits.

## Commit messages

1. Separate the subject from the body with a blank line.
2. Keep the subject to 50 characters (72 at most), the type included.
3. Write the subject as `<type>: <subject>`, as in `feat: add rayon workspace dependency`. The type
   is one of the Conventional Commits types reasona accepts (`CC_TYPES` in `reasona/squash.py`):
   `feat`, `fix`, `docs`, `refactor`, `test` and the rest.
4. Start the text after the colon in lower case, unless it opens with a name that is spelled with
   capitals (`README`, `GitHub`).
5. Do not end the subject with a period.
6. Use the imperative mood: the text after the colon completes "If applied, this commit will …".
7. Wrap the body at 72 characters.
8. Explain what and why in the body, not how.

Add no tooling trailers (`Co-Authored-By`, `Generated-by`, and the like). State every deletion in
the body.

## Pull requests

- One pull request, one purpose. Two unrelated changes are two pull requests.
- The title follows the commit subject rules: pull requests are squash-merged, and the title becomes
  the commit subject on `main`. A pull request reasona opens uses the same `<type>: <subject>` form
  (`pr.title: conventional`).
- Fill in the template: what changed, why it is needed, and how you verified it.
- Put `Closes #<issue>` on the last line of the body when an issue exists, never in a commit message.
- Run the whole suite before opening the pull request.

## Plan references and local paths

- **Commit messages**, subject and body: no plan name, plan file path, or plan-internal PR number
  (`PR 7` and `PR-7` alike), and no local filesystem path.
- **PR body**: a pull request opened by `reasona` puts the plan reference under `## Plan reference`
  only, as ``plan `<stem>` -- PR <n>``. No other section carries a plan name, plan path, or
  plan-internal PR number. No local path anywhere in the body.
- **Issue body**: no plan name, plan path, or plan-internal PR number, and no local path.

A local path is `/Users/…`, `/home/…`, `/private/tmp/…`, `/var/folders/…`, or `~/…`. It records an
account name and a directory layout in history permanently; cite repository-relative paths
instead. `reasona` applies the same rules to the commits, PRs, and issues it writes in a target
repository (`docs/ARCHITECTURE.md` §3.316).

## Security

- Never commit secrets or credentials.
- A measured example in a comment or a document — a `curl` transcript, a log excerpt from a target
  repository — is where a hostname, an address, or a token from local testing leaks in. Replace it
  with a placeholder before committing.
- Report a vulnerability privately, as [`SECURITY.md`](SECURITY.md) describes, not in a public
  issue.
