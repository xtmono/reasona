---
plan: hello
index_family: arabic
pr_units:
  - index: 1
    title: "Add a greeting function"
    type: feat
    depends_on: []
    files: [greet.py, test_greet.py]
    acceptance:
      - id: AC-1-1
        cmd: "python -m pytest -q test_greet.py"
        expect: exit0
---

# Hello plan

## PR 1: Add a greeting function

**Items**:
- [ ] `greet.py` defines `greet(name)` returning `Hello, <name>!`.
- [ ] `test_greet.py` tests it.

**Design / cross-PR notes**: none.

**Tests (positive + negative)**: `greet("Ada")` returns `Hello, Ada!`; `greet("")` raises `ValueError`.

**Rollback**: revert the PR.

## Open decisions (human)

- None.
