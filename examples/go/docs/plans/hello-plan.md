---
plan: hello
index_family: arabic
pr_units:
  - index: 1
    title: "Add slugify"
    type: feat
    depends_on: []
    files: [textkit.go, textkit_test.go]
    acceptance:
      - id: AC-1-1
        cmd: "go vet ./... && go test ./..."
        expect: exit0
  - index: 2
    title: "Add the slug command"
    type: feat
    depends_on: [1]
    files: [cmd/slug/main.go, cmd/slug/main_test.go]
    acceptance:
      - id: AC-2-1
        cmd: "go vet ./... && go test ./..."
        expect: exit0
---

# Hello plan (Go)

Two PR units: a function, then a command that uses it. The second depends on the first.

## PR 1: Add slugify

**Items**:
- [ ] `textkit.go` defines `Slugify(text string) (string, error)`: lowercase the text, keep ASCII letters and digits, turn every other run of
      characters into one `-`, and trim `-` from both ends.
- [ ] `textkit_test.go` tests it.

**Design / cross-PR notes**: PR 2 calls this function.

**Tests (positive + negative)**: `Slugify("Hello, World!")` gives `hello-world`;
`Slugify("  Rust & Go  ")` gives `rust-go`; `Slugify("!!!")` returns an error because nothing is left.

**Rollback**: revert the PR.

## PR 2: Add the slug command

**Items**:
- [ ] `cmd/slug/main.go` is a command: `go run ./cmd/slug <text>...` prints the slug of each argument on its own line, using `textkit.Slugify`.
- [ ] With no argument it prints a usage line to stderr and exits with status 2. An argument with
      no slug prints an error to stderr and exits with status 1.
- [ ] `cmd/slug/main_test.go` tests it through a `run(args, stdout, stderr) int` function that `main` calls.

**Design / cross-PR notes**: uses PR 1's function; adds no dependency.

**Tests (positive + negative)**: `go run ./cmd/slug "Hello, World!" "a b"` prints `hello-world` and `a-b`
and exits 0; no argument exits 2; `"!!!"` exits 1.

**Rollback**: revert the PR.

## Open decisions (human)

None.
