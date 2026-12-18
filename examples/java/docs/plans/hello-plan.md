---
plan: hello
index_family: arabic
pr_units:
  - index: 1
    title: "Add slugify"
    type: feat
    depends_on: []
    files: [src/main/java/textkit/TextKit.java, src/test/java/textkit/TextKitTest.java]
    acceptance:
      - id: AC-1-1
        cmd: "mvn -q test"
        expect: exit0
  - index: 2
    title: "Add the slug command"
    type: feat
    depends_on: [1]
    files: [src/main/java/textkit/SlugCommand.java, src/test/java/textkit/SlugCommandTest.java]
    acceptance:
      - id: AC-2-1
        cmd: "mvn -q test"
        expect: exit0
---

# Hello plan (Java)

Two PR units: a function, then a command that uses it. The second depends on the first.

## PR 1: Add slugify

**Items**:
- [ ] `TextKit.java` adds `public static String slugify(String text)`: lowercase the text, keep ASCII letters and digits, turn every other run of
      characters into one `-`, and trim `-` from both ends.
- [ ] `TextKitTest.java` tests it.

**Design / cross-PR notes**: PR 2 calls this function.

**Tests (positive + negative)**: `slugify("Hello, World!")` gives `hello-world`; `slugify("  Rust & Go  ")` gives `rust-go`;
`slugify("!!!")` throws an `IllegalArgumentException` because nothing is left.

**Rollback**: revert the PR.

## PR 2: Add the slug command

**Items**:
- [ ] `SlugCommand.java` has `main` and `static int run(String[] args, PrintStream out, PrintStream err)`: it prints the slug of each argument on its own line, using `TextKit.slugify`, and returns the exit status.
- [ ] With no argument it reports a usage line on the error stream with status 2. An argument with
      no slug reports an error with status 1.
- [ ] `SlugCommandTest.java` tests `run` with in-memory streams.

**Design / cross-PR notes**: uses PR 1's function; adds no dependency.

**Tests (positive + negative)**: `run(["Hello, World!", "a b"])` gives `hello-world` and `a-b` on separate lines
with status 0; no argument gives status 2; `"!!!"` gives status 1.

**Rollback**: revert the PR.

## Open decisions (human)

None.
