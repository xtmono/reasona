---
plan: hello
index_family: arabic
pr_units:
  - index: 1
    title: "Add slugify"
    type: feat
    depends_on: []
    files: [lib/textkit.ex, test/textkit_test.exs]
    acceptance:
      - id: AC-1-1
        cmd: "mix test"
        expect: exit0
  - index: 2
    title: "Add the slug command"
    type: feat
    depends_on: [1]
    files: [lib/textkit/cli.ex, test/textkit/cli_test.exs, mix.exs]
    acceptance:
      - id: AC-2-1
        cmd: "mix test"
        expect: exit0
---

# Hello plan (Elixir)

Two PR units: a function, then a command that uses it. The second depends on the first.

## PR 1: Add slugify

**Items**:
- [ ] `textkit.ex` adds `TextKit.slugify/1`, returning `{:ok, slug}` or `{:error, :empty}`: lowercase the text, keep ASCII letters and digits, turn every other run of
      characters into one `-`, and trim `-` from both ends.
- [ ] `textkit_test.exs` tests it.

**Design / cross-PR notes**: PR 2 calls this function.

**Tests (positive + negative)**: `slugify("Hello, World!")` gives `{:ok, "hello-world"}`; `slugify("  Rust & Go  ")` gives `{:ok, "rust-go"}`;
`slugify("!!!")` returns `{:error, :empty}` because nothing is left.

**Rollback**: revert the PR.

## PR 2: Add the slug command

**Items**:
- [ ] `cli.ex` adds `TextKit.CLI.run/1`, returning `{stdout, stderr, status}` with the slug of each argument on its own line, and `main/1` for an escript. `mix.exs` declares the escript.
- [ ] With no argument it reports a usage line on the error stream with status 2. An argument with
      no slug reports an error with status 1.
- [ ] `cli_test.exs` tests `run/1`.

**Design / cross-PR notes**: uses PR 1's function; adds no dependency.

**Tests (positive + negative)**: `run(["Hello, World!", "a b"])` gives `hello-world` and `a-b` on separate lines
with status 0; no argument gives status 2; `"!!!"` gives status 1.

**Rollback**: revert the PR.

## Open decisions (human)

None.
