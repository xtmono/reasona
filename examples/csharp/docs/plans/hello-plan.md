---
plan: hello
index_family: arabic
pr_units:
  - index: 1
    title: "Add slugify"
    type: feat
    depends_on: []
    files: [TextKit/TextKit.cs, TextKit.Tests/TextTests.cs]
    acceptance:
      - id: AC-1-1
        cmd: "dotnet test --nologo --verbosity quiet"
        expect: exit0
  - index: 2
    title: "Add the slug command"
    type: feat
    depends_on: [1]
    files: [TextKit/SlugCommand.cs, TextKit.Tests/SlugCommandTests.cs]
    acceptance:
      - id: AC-2-1
        cmd: "dotnet test --nologo --verbosity quiet"
        expect: exit0
---

# Hello plan (C#)

Two PR units: a function, then a command that uses it. The second depends on the first.

## PR 1: Add slugify

**Items**:
- [ ] `TextKit.cs` adds `public static string Slugify(string text)` to `Text`: lowercase the text, keep ASCII letters and digits, turn every other run of
      characters into one `-`, and trim `-` from both ends.
- [ ] `TextTests.cs` tests it.

**Design / cross-PR notes**: PR 2 calls this function.

**Tests (positive + negative)**: `Slugify("Hello, World!")` gives `hello-world`; `Slugify("  Rust & Go  ")` gives `rust-go`;
`Slugify("!!!")` throws an `ArgumentException` because nothing is left.

**Rollback**: revert the PR.

## PR 2: Add the slug command

**Items**:
- [ ] `SlugCommand.cs` adds `public static int Run(string[] args, TextWriter output, TextWriter error)`: it writes the slug of each argument on its own line, using `Text.Slugify`, and returns the exit status.
- [ ] With no argument it reports a usage line on the error stream with status 2. An argument with
      no slug reports an error with status 1.
- [ ] `SlugCommandTests.cs` tests `Run` with `StringWriter`s.

**Design / cross-PR notes**: uses PR 1's function; adds no dependency.

**Tests (positive + negative)**: `Run(["Hello, World!", "a b"], ...)` gives `hello-world` and `a-b` on separate lines
with status 0; no argument gives status 2; `"!!!"` gives status 1.

**Rollback**: revert the PR.

## Open decisions (human)

None.
