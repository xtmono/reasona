# Examples

Twelve small projects, one per language. Each has a passing test suite, a `.reasona/reasona.yml`, and
a two-unit plan in `docs/plans/hello-plan.md`: PR 1 adds a `slugify` function, and PR 2 adds a
command that uses it.

| Directory | Language | Profile | Local CI gate (`ci.fast`) |
|---|---|---|---|
| [`python/`](python/) | Python 3 (standard library only) | `python-dev` | `python3 -m unittest -q` |
| [`node/`](node/) | JavaScript on Node.js (`node:test`) | `node-dev` | `npm test --silent` |
| [`rust/`](rust/) | Rust | `rust-dev` | `cargo test --quiet` |
| [`go/`](go/) | Go | `go-dev` | `go vet ./... && go test ./...` |
| [`php/`](php/) | PHP 8.2+ with PHPUnit (needs `composer`) | `php-dev` | `composer install --quiet --no-interaction && vendor/bin/phpunit` |
| [`java/`](java/) | Java 17+ with Maven and JUnit 5 | `java-dev` | `mvn -q test` |
| [`kotlin/`](kotlin/) | Kotlin on the JVM with Gradle | `kotlin-dev` | `gradle test --quiet` |
| [`csharp/`](csharp/) | C# on .NET with xUnit | `csharp-dev` | `dotnet test --nologo --verbosity quiet` |
| [`cpp/`](cpp/) | C++17 with CMake and CTest | `cpp-dev` | `cmake -S . -B build ... && cmake --build build && ctest --test-dir build` |
| [`ruby/`](ruby/) | Ruby with Minitest and Rake | `ruby-dev` | `rake test` |
| [`swift/`](swift/) | Swift package with Swift Testing | `swift-dev` | `swift test --quiet` |
| [`elixir/`](elixir/) | Elixir with ExUnit | `elixir-dev` | `mix test` |

## Run one

`run-plan` branches each unit from `origin/main`, so the copy needs a GitHub repository. `gh repo
create` makes a private one.

```bash
cp -R examples/python ~/reasona-demo && cd ~/reasona-demo
git init -b main && git add -A && git commit -m "Initial commit"
gh repo create reasona-demo --private --source . --push
reasona compile-plan docs/plans/hello-plan.md --workdir .
reasona run-plan docs/plans/hello-plan.md --workdir . --no-ship
```

`--no-ship` stops each unit at the review verdict: the code is written, reviewed and scanned in
`.worktrees/hello-plan/pr-<N>/`, and no PR is opened. Drop `--no-ship` to open the PRs and merge them.

With the default models (all `claude`), each sample took 2 to 4.5 minutes and 8 to 11 agent calls,
and every unit passed review and scan. In the Ruby sample the reviewer caught a real defect in PR 2
(the command could not load the library), and the fix passed the second review. With `--no-ship`, PR 1 is never merged, so
PR 2's worktree carries PR 1's commit on top of its own. In most samples PR 2's first local CI run
failed once before that commit arrived, which cost one fix round. The end-of-run report therefore lists PR 1's
files under `scope` and `conflict` for PR 2; that is expected here.

`cp -R` copies `.reasona/reasona.yml` too; `.gitignore` keeps it out of the commit, and reasona
reads it from the directory.

## Template

[`reasona.yml.example`](reasona.yml.example) lists every setting with its default. Copy it to a
repository's `.reasona/reasona.yml`, or to `~/.reasona/reasona.yml` for every repository.
