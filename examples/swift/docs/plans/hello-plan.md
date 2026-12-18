---
plan: hello
index_family: arabic
pr_units:
  - index: 1
    title: "Add slugify"
    type: feat
    depends_on: []
    files: [Sources/TextKit/TextKit.swift, Tests/TextKitTests/TextKitTests.swift]
    acceptance:
      - id: AC-1-1
        cmd: "swift test --quiet"
        expect: exit0
  - index: 2
    title: "Add the slug command"
    type: feat
    depends_on: [1]
    files: [Package.swift, Sources/TextKit/SlugCommand.swift, Sources/slug/main.swift, Tests/TextKitTests/SlugCommandTests.swift]
    acceptance:
      - id: AC-2-1
        cmd: "swift test --quiet"
        expect: exit0
---

# Hello plan (Swift)

Two PR units: a function, then a command that uses it. The second depends on the first.

## PR 1: Add slugify

**Items**:
- [ ] `TextKit.swift` adds `public func slugify(_ text: String) throws -> String`: lowercase the text, keep ASCII letters and digits, turn every other run of
      characters into one `-`, and trim `-` from both ends.
- [ ] `TextKitTests.swift` tests it.

**Design / cross-PR notes**: PR 2 calls this function.

**Tests (positive + negative)**: `slugify("Hello, World!")` gives `hello-world`; `slugify("  Rust & Go  ")` gives `rust-go`;
`slugify("!!!")` throws `SlugError.empty` because nothing is left.

**Rollback**: revert the PR.

## PR 2: Add the slug command

**Items**:
- [ ] `SlugCommand.swift` adds `public func runSlug(_ args: [String]) -> (output: String, error: String, status: Int32)`: it gives the slug of each argument on its own line, using `slugify`. `Sources/slug/main.swift` is the `slug` executable that calls it, and `Package.swift` declares it.
- [ ] With no argument it reports a usage line on the error stream with status 2. An argument with
      no slug reports an error with status 1.
- [ ] `SlugCommandTests.swift` tests `runSlug`.

**Design / cross-PR notes**: uses PR 1's function; adds no dependency.

**Tests (positive + negative)**: `runSlug(["Hello, World!", "a b"])` gives `hello-world` and `a-b` on separate lines
with status 0; no argument gives status 2; `"!!!"` gives status 1.

**Rollback**: revert the PR.

## Open decisions (human)

None.
