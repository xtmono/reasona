---
plan: hello
index_family: arabic
pr_units:
  - index: 1
    title: "Add slugify"
    type: feat
    depends_on: []
    files: [src/TextKit.php, tests/TextKitTest.php]
    acceptance:
      - id: AC-1-1
        cmd: "composer install --quiet --no-interaction && vendor/bin/phpunit"
        expect: exit0
  - index: 2
    title: "Add the slug command"
    type: feat
    depends_on: [1]
    files: [bin/slug, tests/SlugCommandTest.php]
    acceptance:
      - id: AC-2-1
        cmd: "composer install --quiet --no-interaction && vendor/bin/phpunit"
        expect: exit0
---

# Hello plan (PHP)

Two PR units: a function, then a command that uses it. The second depends on the first.

## PR 1: Add slugify

**Items**:
- [ ] `src/TextKit.php` adds `TextKit::slugify(string $text): string`: lowercase the text, keep ASCII
      letters and digits, turn every other run of characters into one `-`, and trim `-` from both ends.
- [ ] `tests/TextKitTest.php` tests it.

**Design / cross-PR notes**: PR 2 calls this method.

**Tests (positive + negative)**: `slugify("Hello, World!")` gives `hello-world`;
`slugify("  Rust & Go  ")` gives `rust-go`; `slugify("!!!")` throws an `InvalidArgumentException`
because nothing is left.

**Rollback**: revert the PR.

## PR 2: Add the slug command

**Items**:
- [ ] `bin/slug` is a PHP command: `php bin/slug <text>...` prints the slug of each argument on its own
      line, using `TextKit::slugify` through `vendor/autoload.php`.
- [ ] With no argument it prints a usage line to stderr and exits with status 2. An argument with
      no slug prints an error to stderr and exits with status 1.
- [ ] `tests/SlugCommandTest.php` runs it with `proc_open`.

**Design / cross-PR notes**: uses PR 1's method; adds no dependency.

**Tests (positive + negative)**: `php bin/slug "Hello, World!" "a b"` prints `hello-world` and `a-b`
and exits 0; no argument exits 2; `"!!!"` exits 1.

**Rollback**: revert the PR.

## Open decisions (human)

None.
