---
plan: hello
index_family: arabic
pr_units:
  - index: 1
    title: "Add slugify"
    type: feat
    depends_on: []
    files: [lib/textkit.rb, test/textkit_test.rb]
    acceptance:
      - id: AC-1-1
        cmd: "rake test"
        expect: exit0
  - index: 2
    title: "Add the slug command"
    type: feat
    depends_on: [1]
    files: [lib/textkit/slug_command.rb, exe/slug, test/slug_command_test.rb]
    acceptance:
      - id: AC-2-1
        cmd: "rake test"
        expect: exit0
---

# Hello plan (Ruby)

Two PR units: a function, then a command that uses it. The second depends on the first.

## PR 1: Add slugify

**Items**:
- [ ] `textkit.rb` adds `TextKit.slugify(text)`: lowercase the text, keep ASCII letters and digits, turn every other run of
      characters into one `-`, and trim `-` from both ends.
- [ ] `textkit_test.rb` tests it.

**Design / cross-PR notes**: PR 2 calls this function.

**Tests (positive + negative)**: `slugify("Hello, World!")` gives `hello-world`; `slugify("  Rust & Go  ")` gives `rust-go`;
`slugify("!!!")` raises an `ArgumentError` because nothing is left.

**Rollback**: revert the PR.

## PR 2: Add the slug command

**Items**:
- [ ] `slug_command.rb` adds `TextKit::SlugCommand.run(args, out, err)`: it writes the slug of each argument on its own line, using `TextKit.slugify`, and returns the exit status. `exe/slug` is the executable that calls it.
- [ ] With no argument it reports a usage line on the error stream with status 2. An argument with
      no slug reports an error with status 1.
- [ ] `slug_command_test.rb` tests `run` with `StringIO`s.

**Design / cross-PR notes**: uses PR 1's function; adds no dependency.

**Tests (positive + negative)**: `run(["Hello, World!", "a b"], ...)` gives `hello-world` and `a-b` on separate lines
with status 0; no argument gives status 2; `"!!!"` gives status 1.

**Rollback**: revert the PR.

## Open decisions (human)

None.
