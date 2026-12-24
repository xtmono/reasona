<!--
Pull requests are squash-merged: the title becomes the commit subject on main.
Write it as CONTRIBUTING.md "Commit messages" describes: `<type>: <subject>`,
imperative, lower case after the colon, 50 characters, no trailing period
(`feat: add rayon workspace dependency`).
-->

## Changes

<!-- What changed. One bullet per change; list each deletion as its own bullet. -->

-

## Why we need this

<!-- The problem this solves. Link the issue as #<number>. -->

## Test

<!-- How you verified it: the commands you ran and their result. -->

- [ ] `python -m pytest -q -n auto` passes
- [ ] New or changed behavior has a positive and a negative test

## Checklist

- [ ] A behavior change adds `docs/decisions/3.<N>-<slug>.md` and a row in `docs/decisions/README.md`
- [ ] Docs that describe the changed behavior are updated in this pull request
- [ ] No snapshot or fixture was regenerated to make a test pass
- [ ] No secret, credential, or local path (`/Users/…`, `/home/…`, `~/…`) in the code, commits, or this description

<!-- If an issue exists, put "Closes #<number>" on the last line. -->
