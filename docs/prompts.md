# Prompt profiles

How role prompts are chosen and overridden.

## Prompt profiles

review/recheck/bugbot/compliance/final_audit prompts are project- and
language-specific `.md` files under a named **profile**, resolved through
three layers:

```
<workdir>/.reasona/prompts/<profile>/<role>.md          project-local
~/.reasona/prompts/<profile>/<role>.md                   global
reasona/reference/templates/<role>.md                packaged default, one body per role,
  + reference/prompts/<profile>/fragments.yaml       filled with what the profile supplies
```

Precedence is per file, not per profile directory. Only the packaged profiles (table below) ship
with the install; a repo naming any other profile with neither
layer configured gets `None` for that role and the cycle aborts rather
than silently sliding onto a packaged default it never asked for. Drop a
file at `<workdir>/.reasona/prompts/rust-dev/<role>.md` (or the global
path) to override one role of a packaged profile without touching the
rest. `reasona prompts --show <role> --profile <name>` prints the prompt in
force, to start that file from.

A `<role>.md` replaces that role's prompt whole, so later changes to the
packaged one no longer reach the repository. To only ADD to a packaged
prompt, give the text in a `fragments.yaml` beside where that file would
go:

```yaml
# <workdir>/.reasona/prompts/go-dev/fragments.yaml   (or the global path)
bugbot_rules: |
  In this repository, also report a write that a second replica can make
  stale between its read and its write.
compliance_rules: |
  Every exported handler is listed in docs/api.md.
```

A repository may give `review_rules`, `bugbot_rules`, `compliance_rules`
and `final_audit_rules`. Each is added to that role's packaged prompt as a
paragraph of its own, ahead of the output format; the rest of the prompt
still comes from the package. `recheck` takes none: it confirms named
findings and is told to report nothing else. A name reasona does not read,
rules for a role the repository also replaces with a `<role>.md`, or a file
under a profile that is not packaged, stops `run-plan` at startup instead
of being ignored.

**Mixed-language repos** resolve the profile per PR unit, from the `files:`
it declares:

```yaml
# <repo>/.reasona/reasona.yml
dev-profile: rust-dev
dev-profile-map:
  "crates/**": rust
  "services/**/*.py": python
```

Resolution order: unit's own `profile:` > `dev-profile-map:` glob match >
`dev-profile:` > `"python-dev"`. A unit whose files match two profiles is
refused at compile time — split it or set `profile:` explicitly.

## `prompts/<profile>/*.md` — role prompts

These profiles ship packaged. `python-dev` is the default; `reasona prompts` lists them too.

| Language | Profile |
|---|---|
| Python | `python-dev` |
| JavaScript, TypeScript (Node.js) | `node-dev` |
| Java | `java-dev` |
| Kotlin (JVM, Android) | `kotlin-dev` |
| C# | `csharp-dev` |
| C, C++ | `cpp-dev` |
| Go | `go-dev` |
| Rust | `rust-dev` |
| PHP | `php-dev` |
| Ruby | `ruby-dev` |
| Swift (iOS, macOS) | `swift-dev` |
| Elixir | `elixir-dev` |

Any other name missing from all three layers means `resolve_prompt` returns
`None` and the cycle aborts. A profile of your own needs 5 files: `review.md`, `recheck.md`,
`bugbot.md`, `compliance.md`, `final_audit.md`.

```bash
reasona prompts --workdir <repo>                                # which profiles/roles resolve
reasona prompts --workdir <repo> --show review --profile rust-dev   # the prompt that role is given
```

A packaged prompt is a shared template filled per profile, so there is no
file to copy: redirect `--show` into `prompts/<profile>/<role>.md` to start
an override from the text in force.

Don't change a prompt's item notation without checking the parser — a
mismatch drops findings as a silent false PASS (`docs/ARCHITECTURE.md`
§3.8.2).

`refine-plan` and `make-prd` read their own profile, `default-plan` unless
`plan-profile:` (or `--profile`, `REASONA_PLAN_PROFILE`) names another.

## Mixed-language repos — per-unit profiles

```yaml
# <repo>/.reasona/reasona.yml
dev-profile: rust-dev
dev-profile-map:
  "crates/**": rust
  "services/**/*.py": python
```

Resolved per PR unit from its `files:`; explicit `profile:` on a unit
wins. Files matching nothing are ignored. **A unit whose files match two
profiles is refused at compile time** — split it or set `profile:`.
