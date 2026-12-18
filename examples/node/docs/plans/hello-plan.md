---
plan: hello
index_family: arabic
pr_units:
  - index: 1
    title: "Add slugify"
    type: feat
    depends_on: []
    files: [textkit.js, textkit.test.js]
    acceptance:
      - id: AC-1-1
        cmd: "npm test --silent"
        expect: exit0
  - index: 2
    title: "Add the slug command"
    type: feat
    depends_on: [1]
    files: [slug.js, slug.test.js]
    acceptance:
      - id: AC-2-1
        cmd: "npm test --silent"
        expect: exit0
---

# Hello plan (Node.js)

Two PR units: a function, then a command that uses it. The second depends on the first.

## PR 1: Add slugify

**Items**:
- [ ] `textkit.js` exports `slugify(text)`: lowercase the text, keep ASCII letters and digits, turn every other run of
      characters into one `-`, and trim `-` from both ends.
- [ ] `textkit.test.js` tests it.

**Design / cross-PR notes**: PR 2 calls this function.

**Tests (positive + negative)**: `slugify("Hello, World!")` gives `hello-world`;
`slugify("  Rust & Go  ")` gives `rust-go`; `slugify("!!!")` throws a `RangeError` because nothing is left.

**Rollback**: revert the PR.

## PR 2: Add the slug command

**Items**:
- [ ] `slug.js` is a command: `node slug.js <text>...` prints the slug of each argument on its own line, using `slugify` from `textkit.js`.
- [ ] With no argument it prints a usage line to stderr and exits with status 2. An argument with
      no slug prints an error to stderr and exits with status 1.
- [ ] `slug.test.js` runs it with `node:child_process`.

**Design / cross-PR notes**: uses PR 1's function; adds no dependency.

**Tests (positive + negative)**: `node slug.js "Hello, World!" "a b"` prints `hello-world` and `a-b`
and exits 0; no argument exits 2; `"!!!"` exits 1.

**Rollback**: revert the PR.

## Open decisions (human)

None.
