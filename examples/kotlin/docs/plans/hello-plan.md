---
plan: hello
index_family: arabic
pr_units:
  - index: 1
    title: "Add slugify"
    type: feat
    depends_on: []
    files: [src/main/kotlin/textkit/TextKit.kt, src/test/kotlin/textkit/TextKitTest.kt]
    acceptance:
      - id: AC-1-1
        cmd: "gradle test --quiet"
        expect: exit0
  - index: 2
    title: "Add the slug command"
    type: feat
    depends_on: [1]
    files: [src/main/kotlin/textkit/SlugCommand.kt, src/test/kotlin/textkit/SlugCommandTest.kt]
    acceptance:
      - id: AC-2-1
        cmd: "gradle test --quiet"
        expect: exit0
---

# Hello plan (Kotlin)

Two PR units: a function, then a command that uses it. The second depends on the first.

## PR 1: Add slugify

**Items**:
- [ ] `TextKit.kt` adds `fun slugify(text: String): String`: lowercase the text, keep ASCII letters and digits, turn every other run of
      characters into one `-`, and trim `-` from both ends.
- [ ] `TextKitTest.kt` tests it.

**Design / cross-PR notes**: PR 2 calls this function.

**Tests (positive + negative)**: `slugify("Hello, World!")` gives `hello-world`; `slugify("  Rust & Go  ")` gives `rust-go`;
`slugify("!!!")` throws an `IllegalArgumentException` because nothing is left.

**Rollback**: revert the PR.

## PR 2: Add the slug command

**Items**:
- [ ] `SlugCommand.kt` has `main` and `fun runSlug(args: List<String>, out: Appendable, err: Appendable): Int`: it writes the slug of each argument on its own line, using `slugify`, and returns the exit status.
- [ ] With no argument it reports a usage line on the error stream with status 2. An argument with
      no slug reports an error with status 1.
- [ ] `SlugCommandTest.kt` tests `runSlug` with `StringBuilder`s.

**Design / cross-PR notes**: uses PR 1's function; adds no dependency.

**Tests (positive + negative)**: `runSlug(listOf("Hello, World!", "a b"))` gives `hello-world` and `a-b` on separate lines
with status 0; no argument gives status 2; `"!!!"` gives status 1.

**Rollback**: revert the PR.

## Open decisions (human)

None.
