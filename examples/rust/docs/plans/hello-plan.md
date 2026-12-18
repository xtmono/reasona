---
plan: hello
index_family: arabic
pr_units:
  - index: 1
    title: "Add slugify"
    type: feat
    depends_on: []
    files: [src/lib.rs]
    acceptance:
      - id: AC-1-1
        cmd: "cargo test --quiet"
        expect: exit0
  - index: 2
    title: "Add the slug command"
    type: feat
    depends_on: [1]
    files: [src/main.rs, tests/cli.rs]
    acceptance:
      - id: AC-2-1
        cmd: "cargo test --quiet"
        expect: exit0
---

# Hello plan (Rust)

Two PR units: a function, then a command that uses it. The second depends on the first.

## PR 1: Add slugify

**Items**:
- [ ] `src/lib.rs` defines `pub fn slugify(text: &str) -> Result<String, EmptySlug>`: lowercase the text, keep ASCII letters and digits, turn every other run of
      characters into one `-`, and trim `-` from both ends.
- [ ] unit tests in `src/lib.rs` test it.

**Design / cross-PR notes**: PR 2 calls this function.

**Tests (positive + negative)**: `slugify("Hello, World!")` gives `hello-world`;
`slugify("  Rust & Go  ")` gives `rust-go`; `slugify("!!!")` returns `Err(EmptySlug)` because nothing is left.

**Rollback**: revert the PR.

## PR 2: Add the slug command

**Items**:
- [ ] `src/main.rs` is the `textkit` binary: `cargo run -- <text>...` prints the slug of each argument on its own line, using `textkit::slugify`.
- [ ] With no argument it prints a usage line to stderr and exits with status 2. An argument with
      no slug prints an error to stderr and exits with status 1.
- [ ] `tests/cli.rs` runs the binary through `env!("CARGO_BIN_EXE_textkit")`.

**Design / cross-PR notes**: uses PR 1's function; adds no dependency.

**Tests (positive + negative)**: `cargo run --quiet -- "Hello, World!" "a b"` prints `hello-world` and `a-b`
and exits 0; no argument exits 2; `"!!!"` exits 1.

**Rollback**: revert the PR.

## Open decisions (human)

None.
