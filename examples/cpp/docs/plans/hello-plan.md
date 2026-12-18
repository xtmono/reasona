---
plan: hello
index_family: arabic
pr_units:
  - index: 1
    title: "Add slugify"
    type: feat
    depends_on: []
    files: [src/textkit.h, src/textkit.cpp, tests/test_textkit.cpp]
    acceptance:
      - id: AC-1-1
        cmd: "cmake -S . -B build -DCMAKE_BUILD_TYPE=Debug > /dev/null && cmake --build build && ctest --test-dir build --output-on-failure"
        expect: exit0
  - index: 2
    title: "Add the slug command"
    type: feat
    depends_on: [1]
    files: [src/slug_command.h, src/slug_command.cpp, src/slug_main.cpp, tests/test_slug_command.cpp, CMakeLists.txt]
    acceptance:
      - id: AC-2-1
        cmd: "cmake -S . -B build -DCMAKE_BUILD_TYPE=Debug > /dev/null && cmake --build build && ctest --test-dir build --output-on-failure"
        expect: exit0
---

# Hello plan (C/C++)

Two PR units: a function, then a command that uses it. The second depends on the first.

## PR 1: Add slugify

**Items**:
- [ ] `textkit.h` and `textkit.cpp` add `std::string slugify(const std::string& text)`: lowercase the text, keep ASCII letters and digits, turn every other run of
      characters into one `-`, and trim `-` from both ends.
- [ ] `test_textkit.cpp` tests it.

**Design / cross-PR notes**: PR 2 calls this function.

**Tests (positive + negative)**: `slugify("Hello, World!")` gives `hello-world`; `slugify("  Rust & Go  ")` gives `rust-go`;
`slugify("!!!")` throws `std::invalid_argument` because nothing is left.

**Rollback**: revert the PR.

## PR 2: Add the slug command

**Items**:
- [ ] `slug_command.h` and `slug_command.cpp` add `int run_slug(const std::vector<std::string>& args, std::ostream& out, std::ostream& err)`: it writes the slug of each argument on its own line, using `slugify`, and returns the exit status. `slug_main.cpp` is the `slug` executable that calls it. `CMakeLists.txt` builds the executable and registers the new test.
- [ ] With no argument it reports a usage line on the error stream with status 2. An argument with
      no slug reports an error with status 1.
- [ ] `test_slug_command.cpp` tests `run_slug` with string streams.

**Design / cross-PR notes**: uses PR 1's function; adds no dependency.

**Tests (positive + negative)**: `run_slug({"Hello, World!", "a b"}, ...)` gives `hello-world` and `a-b` on separate lines
with status 0; no argument gives status 2; `"!!!"` gives status 1.

**Rollback**: revert the PR.

## Open decisions (human)

None.
