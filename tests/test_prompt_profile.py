import pytest

from reasona import prompt_profile
from reasona.prompt_profile import available_profiles, resolve_profile_name, resolve_prompt

#: Spelled out, not read back from the package: a profile that stopped
#: shipping must fail here.
PACKAGED = [
    "rust-dev", "python-dev", "go-dev", "node-dev", "php-dev",
    "java-dev", "kotlin-dev", "csharp-dev", "cpp-dev", "ruby-dev", "swift-dev", "elixir-dev",
]


def test_default_profile_when_nothing_set():
    """Spelled out rather than compared against `DEFAULT_PROFILE`: the
    constant is what this pins, so reading it back would assert nothing."""
    assert resolve_profile_name(env={}) == "python-dev"


def test_project_cfg_beats_global_cfg():
    name = resolve_profile_name(
        env={}, project_cfg={"dev-profile": "rust"}, global_cfg={"dev-profile": "python"}
    )
    assert name == "rust"


def test_global_cfg_used_when_project_silent():
    name = resolve_profile_name(env={}, project_cfg={}, global_cfg={"dev-profile": "python"})
    assert name == "python"


def test_env_var_beats_both_config_layers():
    name = resolve_profile_name(
        env={"REASONA_DEV_PROFILE": "go"},
        project_cfg={"dev-profile": "rust"},
        global_cfg={"dev-profile": "python"},
    )
    assert name == "go"


def test_flag_beats_everything():
    name = resolve_profile_name(
        flag="ruby",
        env={"REASONA_DEV_PROFILE": "go"},
        project_cfg={"dev-profile": "rust"},
        global_cfg={"dev-profile": "python"},
    )
    assert name == "ruby"


def test_this_repos_own_committed_profile_is_readable(tmp_path, rust_dev_prompts):
    """The project layer, seeded here from the packaged copy, resolves --
    exercised separately from packaged-fallback resolution below."""
    text = resolve_prompt("review", profile="rust-dev", workdir=tmp_path)
    assert text is not None
    assert "MUST_FIX:" in text
    assert "VERDICT: PASS or VERDICT: FAIL" in text


@pytest.mark.parametrize("profile", PACKAGED)
@pytest.mark.parametrize("role", ["review", "compliance", "bugbot", "recheck", "final_audit"])
def test_every_reviewer_shaped_prompt_states_the_output_shape_up_front_too(profile, role):
    """The MUST_FIX/ADVISORY/VERDICT shape used to be stated only at the very
    end of these prompts. Stated again near the top -- before the role's own
    task instructions -- so the shape is not the only thing the model has
    read least recently by the time it writes its answer."""
    text = resolve_prompt(role, profile=profile)
    assert text is not None
    front_idx = text.index("Output format note")
    back_idx = text.index("MUST_FIX:")
    assert front_idx < back_idx


@pytest.mark.parametrize("profile", PACKAGED)
@pytest.mark.parametrize("role", ["review", "recheck", "final_audit"])
def test_review_side_prompts_do_not_treat_files_widening_as_a_contract_violation(profile, role):
    """project-d plan 01 (2026-09-22/23): `role_prompt.fix_task()` (§3.180)
    told dev that widening this unit's own `files:` entry is a sanctioned,
    tracked scope correction, but nothing told the REVIEW side the same
    thing. `review`/`reviewer_2` and `final_audit` each independently
    judged the identical edit a violation of "merged plan is archive,
    trunk-only" project convention (pr-8, pr-11) and told dev to revert
    it -- pr-13 then oscillated four straight cycles because `final_audit`
    itself alternated between "widen" and "revert" contract text with a
    fresh `key` each cycle, evading the recurrence/escalation guard
    entirely. Every review-side role that judges the diff against project
    convention needs the same exception dev's own prompt already has."""
    text = resolve_prompt(role, profile=profile)
    assert text is not None
    assert "files:" in text
    assert "sanctioned" in text


@pytest.mark.parametrize("profile", PACKAGED)
@pytest.mark.parametrize("role", ["review", "recheck", "final_audit"])
def test_review_side_prompts_judge_files_entries_by_the_net_diff(profile, role):
    """62-dev (project-e plan 62 PR 8, 2026-09-23): one commit removed two
    authoring-time `files:` entries, a reviewer asked for them back, a
    later commit restored them -- and a reviewer then read that commit
    alone as "declares a file this PR never edits." Against the base the
    two lines never changed."""
    text = resolve_prompt(role, profile=profile)
    assert text is not None
    assert "net diff" in text


@pytest.mark.parametrize("profile", PACKAGED)
@pytest.mark.parametrize("role", ["compliance", "bugbot"])
def test_bot_prompts_reject_a_fix_that_weakens_a_check(profile, role):
    """§3.193/§3.194 let a gh-review fix widen its own scope when the fix
    needs the file -- and "make the check pass" can be met by weakening
    the check itself. The bots that re-read that fix name it a defect."""
    text = resolve_prompt(role, profile=profile)
    assert text is not None
    assert "weaken" in text and "MUST_FIX naming the check it weakened" in text


#: How each language spells "this test no longer runs" -- what a profile adds
#: to the rule above, and what must not leak into another profile's prompt.
SKIP_SPELLING = {
    "rust-dev": "#[ignore]", "python-dev": "pytest.mark.skip", "go-dev": "t.Skip", "node-dev": "it.skip",
    "php-dev": "markTestSkipped", "java-dev": "@Disabled", "kotlin-dev": "kotlin.test",
    "csharp-dev": "[Fact(Skip", "cpp-dev": "GTEST_SKIP", "ruby-dev": "pending", "swift-dev": "XCTSkip",
    "elixir-dev": "@tag :skip",
}


@pytest.mark.parametrize("profile", PACKAGED)
@pytest.mark.parametrize("role", ["compliance", "bugbot"])
def test_bot_prompts_spell_a_skipped_test_in_their_own_language_only(profile, role):
    """`python-dev` told its bots that `#[ignore]` weakens a check: the
    two profiles were copies, and the copy kept Rust's spelling."""
    text = resolve_prompt(role, profile=profile)

    assert SKIP_SPELLING[profile] in text
    for other, spelling in SKIP_SPELLING.items():
        if other != profile:
            assert spelling not in text, f"{profile} {role} carries {other}'s {spelling}"


@pytest.mark.parametrize("profile", PACKAGED)
@pytest.mark.parametrize("role", ["review", "recheck", "compliance", "bugbot", "final_audit"])
def test_reviewer_prompts_do_not_judge_commit_messages(profile, role):
    """project-d pr-20 (2026-09-23): `final_audit` reported a pushed
    commit's message body as a finding, and dev amended that commit --
    the pre-merge push was then refused as a non-fast-forward. pr-23: the
    review stage raised the same kind of finding from CONTRIBUTING.md on
    its own, dev declined it under the no-rewrite rule, and the unit
    failed as a no-op. The PR is squash-merged with a message reasona
    builds, so no single commit's message reaches the base branch."""
    text = resolve_prompt(role, profile=profile)
    assert text is not None
    assert "commit message" in text
    assert "squash" in text


def test_project_local_beats_global(tmp_path, monkeypatch):
    fake_home = tmp_path / "fake-home"
    (fake_home / ".reasona" / "prompts" / "rust-dev").mkdir(parents=True)
    (fake_home / ".reasona" / "prompts" / "rust-dev" / "review.md").write_text("global\n")
    monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

    workdir = tmp_path / "target-repo"
    prompt_dir = workdir / ".reasona" / "prompts" / "rust-dev"
    prompt_dir.mkdir(parents=True)
    (prompt_dir / "review.md").write_text("project-local override\n")

    assert resolve_prompt("review", profile="rust-dev", workdir=workdir) == "project-local override\n"


def test_global_used_when_project_has_no_file(tmp_path, monkeypatch):
    fake_home = tmp_path / "fake-home"
    (fake_home / ".reasona" / "prompts" / "rust").mkdir(parents=True)
    (fake_home / ".reasona" / "prompts" / "rust" / "bugbot.md").write_text("global rust bugbot\n")
    monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

    workdir = tmp_path / "target-repo"
    workdir.mkdir()

    assert resolve_prompt("bugbot", profile="rust", workdir=workdir) == "global rust bugbot\n"


def test_per_role_shadowing_not_whole_profile_shadowing(tmp_path, monkeypatch):
    """A project overriding review.md must still inherit the global
    bugbot.md -- precedence is per FILE, not per profile directory."""
    fake_home = tmp_path / "fake-home"
    g = fake_home / ".reasona" / "prompts" / "rust-dev"
    g.mkdir(parents=True)
    (g / "review.md").write_text("global review\n")
    (g / "bugbot.md").write_text("global bugbot\n")
    monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

    workdir = tmp_path / "target-repo"
    local = workdir / ".reasona" / "prompts" / "rust-dev"
    local.mkdir(parents=True)
    (local / "review.md").write_text("local review\n")

    assert resolve_prompt("review", profile="rust-dev", workdir=workdir) == "local review\n"
    assert resolve_prompt("bugbot", profile="rust-dev", workdir=workdir) == "global bugbot\n"


def test_a_bare_repo_still_resolves_every_role_via_the_packaged_default(tmp_path, monkeypatch):
    """A repo with neither the project nor the global layer set up gets a
    working prompt for every packaged profile --
    the reinstated packaged fallback, same shape as refine-plan's own
    `default-plan` default."""
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "empty-home")
    workdir = tmp_path / "bare-repo"
    workdir.mkdir()
    for profile in PACKAGED:
        for role in ("review", "recheck", "bugbot", "compliance", "final_audit"):
            assert resolve_prompt(role, profile=profile, workdir=workdir) is not None


def test_no_layer_present_and_not_a_packaged_profile_returns_none(tmp_path, monkeypatch):
    """Regression guard for the layer that was removed and reinstated: an
    operator naming a profile that is neither packaged nor defined in
    either writable layer must get None, not a silent slide onto a
    packaged default it never asked for."""
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "empty-home")
    workdir = tmp_path / "bare-repo"
    workdir.mkdir()
    for role in ("review", "recheck", "bugbot", "compliance", "final_audit"):
        assert resolve_prompt(role, profile="nonexistent-profile", workdir=workdir) is None


def test_project_layer_still_beats_the_packaged_default(tmp_path):
    workdir = tmp_path / "target-repo"
    prompt_dir = workdir / ".reasona" / "prompts" / "rust-dev"
    prompt_dir.mkdir(parents=True)
    (prompt_dir / "review.md").write_text("project override\n")
    assert resolve_prompt("review", profile="rust-dev", workdir=workdir) == "project override\n"


def test_global_layer_still_beats_the_packaged_default(tmp_path, monkeypatch):
    fake_home = tmp_path / "fake-home"
    (fake_home / ".reasona" / "prompts" / "rust-dev").mkdir(parents=True)
    (fake_home / ".reasona" / "prompts" / "rust-dev" / "review.md").write_text("global override\n")
    monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

    workdir = tmp_path / "target-repo"
    workdir.mkdir()
    assert resolve_prompt("review", profile="rust-dev", workdir=workdir) == "global override\n"


def test_available_profiles_merges_all_three_layers(tmp_path, monkeypatch):
    fake_home = tmp_path / "fake-home"
    g = fake_home / ".reasona" / "prompts" / "rust-dev"
    g.mkdir(parents=True)
    (g / "review.md").write_text("x\n")
    (g / "bugbot.md").write_text("x\n")
    monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

    workdir = tmp_path / "target-repo"
    local = workdir / ".reasona" / "prompts" / "rust"
    local.mkdir(parents=True)
    (local / "review.md").write_text("x\n")

    found = available_profiles(workdir)
    # "rust-dev"'s global review/bugbot add nothing new -- the packaged
    # layer already carries all five roles for it. "rust" comes from the
    # project layer only; "python-dev" and "go-dev" from the packaged one.
    assert found["rust-dev"] == ["bugbot", "compliance", "final_audit", "recheck", "review"]
    assert found["rust"] == ["review"]
    assert found["python-dev"] == ["bugbot", "compliance", "final_audit", "recheck", "review"]
    assert found["go-dev"] == ["bugbot", "compliance", "final_audit", "recheck", "review"]


def test_available_profiles_still_surfaces_the_packaged_layer_when_neither_writable_layer_exists(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "empty-home")
    workdir = tmp_path / "bare"
    workdir.mkdir()
    found = available_profiles(workdir)
    assert set(found) == set(PACKAGED)


def test_resolve_prompt_unknown_role_and_profile_returns_none(tmp_path):
    workdir = tmp_path / "target-repo"
    workdir.mkdir()
    assert resolve_prompt("nonexistent-role", profile="nonexistent-profile", workdir=workdir) is None


def test_resolve_prompt_never_falls_back_to_a_different_profile(tmp_path):
    # An operator naming a profile that doesn't exist must not silently
    # slide back to "rust-dev" -- that would be a silent substitution.
    workdir = tmp_path / "target-repo"
    workdir.mkdir()
    assert resolve_prompt("review", profile="nonexistent-profile", workdir=workdir) is None


@pytest.mark.parametrize("profile", PACKAGED)
@pytest.mark.parametrize("role", ["review", "compliance", "bugbot", "recheck", "final_audit"])
def test_every_reviewer_shaped_prompt_demands_one_finding_per_location(profile, role):
    """A fix dispatch can only reach the paths its findings name --
    `pr_cycle._finding_files()` is `{f.path for f in findings}`, and
    `cycle_gate.recheck_route()` routes anything outside that set to FULL.
    So a reviewer that knows an invariant is stated in four places and
    names one costs a full cycle per unnamed place, which is what plan 52
    PR-9's final audit did across cycles 2-4 (three MEDIUM findings, each
    a different doc quoting the same superseded inequality).

    Widening the DEV's sweep instead is the option this rejects: those
    edits land outside `finding_files` by construction, so every
    successful one routes FULL and feeds the `scope_exceeded` escalation
    trigger.
    """
    text = resolve_prompt(role, profile=profile)
    assert text is not None
    assert "ONE FINDING PER LOCATION" in text


# --- dev-profile-map, all five layers -------------------------------------------

def test_parse_profile_map_accepts_both_repeatable_shapes():
    """A repeated flag gives a list, an env var gives one comma-separated
    string -- the same two shapes `--review`/`REASONA_*_REVIEW_MODEL`
    already use, rather than a third syntax for the same idea."""
    expected = {"crates/**": "rust-dev", "services/**/*.py": "python-dev"}
    assert prompt_profile.parse_profile_map(
        ["crates/**=rust-dev", "services/**/*.py=python-dev"]) == expected
    assert prompt_profile.parse_profile_map(
        "crates/**=rust-dev,services/**/*.py=python-dev") == expected


def test_parse_profile_map_splits_on_the_first_equals_only():
    """A profile name never contains `=`; a glob plausibly could."""
    assert prompt_profile.parse_profile_map(["a=b=c"]) == {"a": "b=c"}


def test_parse_profile_map_refuses_a_malformed_entry():
    """Dropping it would send that unit's files to the default profile --
    the silent substitution this module refuses everywhere else."""
    for bad in (["crates/**"], ["=rust-dev"], ["crates/**="]):
        with pytest.raises(ValueError):
            prompt_profile.parse_profile_map(bad)


def test_profile_map_layers_flag_over_env_over_project_over_global():
    files = ["crates/x/lib.rs"]
    project = {"dev-profile-map": {"crates/**": "from-project"}}
    global_ = {"dev-profile-map": {"crates/**": "from-global"}}
    env = {"REASONA_DEV_PROFILE_MAP": "crates/**=from-env"}
    r = prompt_profile.resolve_unit_profile

    assert r(files=files, flag_map={"crates/**": "from-flag"}, project_cfg=project, global_cfg=global_, env=env) == "from-flag"
    assert r(files=files, project_cfg=project, global_cfg=global_, env=env) == "from-env"
    assert r(files=files, project_cfg=project, global_cfg=global_, env={}) == "from-project"
    assert r(files=files, project_cfg={}, global_cfg=global_, env={}) == "from-global"
    assert r(files=files, env={}) == prompt_profile.DEFAULT_PROFILE


def test_a_profile_map_layer_wins_whole_block_not_entry_by_entry():
    """Half a mapping from one layer and half from another is a map nobody
    wrote -- the same whole-block rule the file layers already had."""
    got = prompt_profile.resolve_unit_profile(
        files=["services/a.py"],
        project_cfg={"dev-profile-map": {"crates/**": "rust-dev"}},
        env={},
    )
    # The project layer wins outright, and it has no entry for this path --
    # so nothing matches, rather than falling through to a global entry.
    assert got == prompt_profile.DEFAULT_PROFILE


# --- one shared body per role, the profile supplies what differs ------------------

ROLES = ("review", "recheck", "bugbot", "compliance", "final_audit")


#: The example finding each profile shows its reviewers, in its own language's shape.
EXAMPLE_FINDING = {
    "rust-dev": "src/session.rs:142 rotate_token",
    "python-dev": "reasona/squash.py:142 guard",
    "go-dev": "internal/session/token.go:142 rotateToken",
    "node-dev": "src/session.js:142 rotateToken",
    "php-dev": "app/Services/SessionService.php:142 rotateToken",
    "java-dev": "src/main/java/app/session/SessionService.java:142 rotateToken",
    "kotlin-dev": "app/src/main/java/app/session/SessionRepository.kt:142 rotateToken",
    "csharp-dev": "src/App/Sessions/SessionService.cs:142 RotateToken",
    "cpp-dev": "src/session/token.cpp:142 rotate_token",
    "ruby-dev": "app/services/session_service.rb:142 rotate_token",
    "swift-dev": "Sources/App/Session/SessionStore.swift:142 rotateToken",
    "elixir-dev": "lib/app/session/token.ex:142 rotate_token/1",
}


@pytest.mark.parametrize("profile", PACKAGED)
@pytest.mark.parametrize("role", ROLES)
def test_a_packaged_prompt_shows_its_own_profiles_example_paths(profile, role):
    """The example finding is the part a profile owns: a reviewer shown
    another language's paths copies their shape."""
    text = resolve_prompt(role, profile=profile)

    assert EXAMPLE_FINDING[profile] in text
    for other, finding in EXAMPLE_FINDING.items():
        if other != profile:
            assert finding.split(":")[0] not in text, f"{profile} {role} shows {other}'s path"


@pytest.mark.parametrize("profile", PACKAGED)
@pytest.mark.parametrize("role", ROLES)
def test_a_packaged_prompt_leaves_no_placeholder_unfilled(profile, role):
    assert "$" not in resolve_prompt(role, profile=profile)


@pytest.mark.parametrize("profile", PACKAGED)
@pytest.mark.parametrize("role", ROLES)
def test_a_fragment_a_profile_leaves_empty_leaves_no_gap(profile, role):
    """A profile with nothing to add to a role still gets ordinary
    paragraph spacing, not the blank lines its empty block stood in."""
    assert "\n\n\n" not in resolve_prompt(role, profile=profile)


def test_node_bugbot_names_promise_defects_and_nothing_else_does():
    """An unawaited promise is the JavaScript defect a generic hunt misses:
    the call runs, and its failure surfaces nowhere."""
    assert "neither awaited nor returned" in resolve_prompt("bugbot", profile="node-dev")

    for profile in ("rust-dev", "python-dev", "go-dev", "php-dev"):
        assert "neither awaited nor returned" not in resolve_prompt("bugbot", profile=profile)
    for role in ("review", "recheck", "compliance", "final_audit"):
        assert "neither awaited nor returned" not in resolve_prompt(role, profile="node-dev")


def test_php_bugbot_names_loose_comparison_defects_and_nothing_else_does():
    """PHP's loose comparison passes a test and fails on the first input of
    another type: `in_array` without its strict flag matches `"1"` to `1`."""
    assert "without its strict flag" in resolve_prompt("bugbot", profile="php-dev")

    for profile in ("rust-dev", "python-dev", "go-dev", "node-dev"):
        assert "without its strict flag" not in resolve_prompt("bugbot", profile=profile)
    for role in ("review", "recheck", "compliance", "final_audit"):
        assert "without its strict flag" not in resolve_prompt(role, profile="php-dev")


#: A defect form only one profile's bugbot hunts, per profile added after Go,
#: Node.js and PHP (those three have their own tests above and below).
DEFECT_MARKER = {
    "java-dev": "try-with-resources",
    "kotlin-dev": "GlobalScope",
    "csharp-dev": "async void",
    "cpp-dev": "use after free",
    "ruby-dev": "rescue Exception",
    "swift-dev": "retain cycle",
    "elixir-dev": "GenServer.call",
}


@pytest.mark.parametrize("profile", sorted(DEFECT_MARKER))
def test_bugbot_alone_names_its_languages_defect_forms(profile):
    marker = DEFECT_MARKER[profile]
    assert marker in resolve_prompt("bugbot", profile=profile)

    for other in PACKAGED:
        if other != profile:
            assert marker not in resolve_prompt("bugbot", profile=other), f"{other} carries {marker}"
    for role in ("review", "recheck", "compliance", "final_audit"):
        assert marker not in resolve_prompt(role, profile=profile)


def test_go_bugbot_names_go_defect_forms_and_nothing_else_does():
    """The defect list is Go's, and bugbot's: the hunt for them belongs to
    one role of one profile."""
    assert "goroutine" in resolve_prompt("bugbot", profile="go-dev")

    for profile in ("rust-dev", "python-dev", "node-dev", "php-dev"):
        assert "goroutine" not in resolve_prompt("bugbot", profile=profile)
    for role in ("review", "recheck", "compliance", "final_audit"):
        assert "goroutine" not in resolve_prompt(role, profile="go-dev")


#: The other ways a failing check is made to pass, as each language spells
#: them: a second test framework's skip, a test taken out of collection, a
#: suppressed lint or type finding.
WEAKENING_SPELLINGS = {
    "python-dev": ("unittest.skip", "collect_ignore", "# noqa", "# type: ignore"),
    "go-dev": ("_test.go", "//nolint", ".golangci.yml"),
    "node-dev": ("describe.skip", ".only", "testPathIgnorePatterns", "eslint-disable", "@ts-ignore"),
    "php-dev": ("markTestIncomplete", "phpunit.xml", "@phpstan-ignore", "phpcs:ignore"),
    "java-dev": ("assumeTrue", "@SuppressWarnings", "maven-surefire-plugin"),
    "kotlin-dev": ("detekt", "ktlint", "lint baseline"),
    "csharp-dev": ("#pragma warning disable", "[SuppressMessage", "TreatWarningsAsErrors"),
    "cpp-dev": ("DISABLED_", "NOLINT", "-Werror"),
    "ruby-dev": ("rubocop:disable", ".rubocop_todo.yml"),
    "swift-dev": ("XCTExpectFailure", "swiftlint:disable", ".disabled"),
    "elixir-dev": ("@moduletag :skip", "credo:disable", "exclude:"),
}


@pytest.mark.parametrize("profile", sorted(WEAKENING_SPELLINGS))
@pytest.mark.parametrize("role", ["compliance", "bugbot"])
def test_bot_prompts_name_every_way_their_language_weakens_a_check(profile, role):
    """`python-dev` named pytest's markers and nothing else: a failing
    lint silenced with `# noqa`, or a test dropped from collection, passed
    the same check with no form to recognise it by."""
    text = resolve_prompt(role, profile=profile)

    for spelling in WEAKENING_SPELLINGS[profile]:
        assert spelling in text
    for other, spellings in WEAKENING_SPELLINGS.items():
        if other != profile:
            assert not any(s in text for s in spellings), f"{profile} {role} carries {other}'s spelling"


def test_an_operators_own_prompt_is_returned_verbatim(tmp_path):
    """Only the packaged body is a template. A project file is the
    operator's text, `$` included."""
    workdir = tmp_path / "target-repo"
    prompt_dir = workdir / ".reasona" / "prompts" / "rust-dev"
    prompt_dir.mkdir(parents=True)
    (prompt_dir / "review.md").write_text("costs $5, see $example_must_fix\n")

    assert resolve_prompt("review", profile="rust-dev", workdir=workdir) == "costs $5, see $example_must_fix\n"


def test_a_name_that_is_not_a_packaged_profile_gets_no_shared_body(tmp_path, monkeypatch):
    """The shared body is not a fallback: only a profile that ships its own
    values is rendered from it."""
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "empty-home")
    workdir = tmp_path / "bare-repo"
    workdir.mkdir()

    for name in ("templates", "go", ""):
        assert resolve_prompt("review", profile=name, workdir=workdir) is None


# --- what a repository adds to a packaged prompt ---------------------------------

HOUSE_DEFECT = "In this repository, also report a write a second replica can make stale."


def _add_fragments(root, profile: str, text: str):
    profile_dir = root / ".reasona" / "prompts" / profile
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / "fragments.yaml").write_text(text, encoding="utf-8")
    return profile_dir


@pytest.fixture
def bare(tmp_path, monkeypatch):
    """A repository with no prompt layer of its own, and an empty home."""
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "home")
    workdir = tmp_path / "repo"
    workdir.mkdir()
    return workdir


def test_a_repository_adds_its_own_defects_to_the_packaged_bugbot_prompt(bare):
    """The repository writes the sentence it wants added and nothing else:
    the body and the profile's own list still come from the package, so a
    later edit to either reaches it."""
    packaged = resolve_prompt("bugbot", profile="go-dev", workdir=bare)
    _add_fragments(bare, "go-dev", f"bugbot_rules: |\n  {HOUSE_DEFECT}\n")

    added = resolve_prompt("bugbot", profile="go-dev", workdir=bare)

    assert added.replace(f"{HOUSE_DEFECT}\n\n", "") == packaged
    assert added.index("goroutine") < added.index(HOUSE_DEFECT) < added.index("This profile has no project-specific")


def test_what_a_repository_adds_reaches_no_other_role_and_no_other_profile(bare):
    _add_fragments(bare, "go-dev", f"bugbot_rules: |\n  {HOUSE_DEFECT}\n")

    for role in ("review", "recheck", "compliance", "final_audit"):
        assert HOUSE_DEFECT not in resolve_prompt(role, profile="go-dev", workdir=bare)
    assert HOUSE_DEFECT not in resolve_prompt("bugbot", profile="rust-dev", workdir=bare)


def test_a_repository_that_adds_nothing_gets_the_packaged_prompt(bare):
    """An empty file, and an empty value, are both "nothing"."""
    packaged = resolve_prompt("bugbot", profile="go-dev", workdir=bare)

    for content in ("", "bugbot_rules: ''\n"):
        _add_fragments(bare, "go-dev", content)
        assert resolve_prompt("bugbot", profile="go-dev", workdir=bare) == packaged


def test_the_project_layer_beats_the_global_one_for_what_is_added(bare, tmp_path):
    _add_fragments(tmp_path / "home", "go-dev", "bugbot_rules: from the global layer\n")
    assert "from the global layer" in resolve_prompt("bugbot", profile="go-dev", workdir=bare)

    _add_fragments(bare, "go-dev", "bugbot_rules: from the project layer\n")
    text = resolve_prompt("bugbot", profile="go-dev", workdir=bare)
    assert "from the project layer" in text and "from the global layer" not in text


def test_added_text_is_not_read_as_a_template(bare):
    _add_fragments(bare, "go-dev", "bugbot_rules: a refund over $5 or $language_defects\n")

    assert "a refund over $5 or $language_defects" in resolve_prompt("bugbot", profile="go-dev", workdir=bare)


@pytest.mark.parametrize("content", [
    "language_defects: replaces the Go list\n",   # a profile's fragment, not a repository's
    "bugbot_rule: a misspelt name\n",
    "- a list\n",
    "bugbot_rules: [not, text]\n",
    "bugbot_rules: 'unterminated\n",
])
def test_a_fragments_file_that_would_be_ignored_is_refused(bare, content):
    """Skipping what it cannot use would drop a repository's addition with
    nothing said -- and say nothing again on every run after."""
    _add_fragments(bare, "go-dev", content)

    with pytest.raises(prompt_profile.FragmentError) as raised:
        resolve_prompt("bugbot", profile="go-dev", workdir=bare)
    assert "fragments.yaml" in str(raised.value)


def test_an_unknown_name_is_refused_with_the_names_a_repository_may_give(bare):
    _add_fragments(bare, "go-dev", "language_defects: replaces the Go list\n")

    with pytest.raises(prompt_profile.FragmentError) as raised:
        resolve_prompt("review", profile="go-dev", workdir=bare)
    assert "language_defects" in str(raised.value) and "bugbot_rules" in str(raised.value)


def test_an_addition_to_a_prompt_the_repository_replaced_is_refused(bare):
    """A whole `bugbot.md` is the entire prompt, so the addition would
    never be dispatched."""
    profile_dir = _add_fragments(bare, "go-dev", f"bugbot_rules: {HOUSE_DEFECT}\n")
    (profile_dir / "bugbot.md").write_text("our own bugbot prompt\n", encoding="utf-8")

    with pytest.raises(prompt_profile.FragmentError) as raised:
        resolve_prompt("bugbot", profile="go-dev", workdir=bare)
    assert "bugbot.md" in str(raised.value)


def test_replacing_another_roles_prompt_leaves_the_addition_in_force(bare):
    profile_dir = _add_fragments(bare, "go-dev", f"bugbot_rules: {HOUSE_DEFECT}\n")
    (profile_dir / "review.md").write_text("our own review prompt\n", encoding="utf-8")

    assert resolve_prompt("review", profile="go-dev", workdir=bare) == "our own review prompt\n"
    assert HOUSE_DEFECT in resolve_prompt("bugbot", profile="go-dev", workdir=bare)


def test_an_addition_to_a_profile_that_is_not_packaged_is_refused(bare):
    """There is no packaged prompt for it to be added to."""
    profile_dir = _add_fragments(bare, "house", f"bugbot_rules: {HOUSE_DEFECT}\n")
    (profile_dir / "review.md").write_text("our own review prompt\n", encoding="utf-8")

    with pytest.raises(prompt_profile.FragmentError) as raised:
        resolve_prompt("review", profile="house", workdir=bare)
    assert "house" in str(raised.value)


#: Each role a repository may add rules to: the name it gives, and the text
#: of the packaged prompt its rules come before.
RULE_SLOTS = {
    "review": ("review_rules", "Every fix you propose must itself comply with (1)"),
    "bugbot": ("bugbot_rules", "This profile has no project-specific bug-finding skill"),
    "compliance": ("compliance_rules", "This profile has no project-specific compliance skill"),
    "final_audit": ("final_audit_rules", "If the diff includes an edit to the plan document"),
}

HOUSE_RULE = "In this repository, every exported handler is listed in docs/api.md."


@pytest.mark.parametrize("profile", PACKAGED)
@pytest.mark.parametrize("role", sorted(RULE_SLOTS))
def test_a_repository_adds_rules_to_each_role_that_judges_the_whole_change(bare, profile, role):
    """Under every packaged profile: the paragraph belongs to the role's
    shared body, not to one language."""
    name, following = RULE_SLOTS[role]
    packaged = resolve_prompt(role, profile=profile, workdir=bare)
    _add_fragments(bare, profile, f"{name}: |\n  {HOUSE_RULE}\n")

    added = resolve_prompt(role, profile=profile, workdir=bare)

    assert added.replace(f"{HOUSE_RULE}\n\n", "") == packaged
    assert added.index(HOUSE_RULE) < added.index(following)
    # ahead of the output shape, which closes every prompt
    assert added.index(HOUSE_RULE) < added.index("Report findings in this exact shape")


@pytest.mark.parametrize("role", sorted(RULE_SLOTS))
def test_one_roles_rules_reach_no_other_role(bare, role):
    name, _ = RULE_SLOTS[role]
    _add_fragments(bare, "go-dev", f"{name}: |\n  {HOUSE_RULE}\n")

    for other in ROLES:
        if other != role:
            assert HOUSE_RULE not in resolve_prompt(other, profile="go-dev", workdir=bare)


def test_the_bounded_recheck_takes_no_repository_rules(bare):
    """It confirms named findings and checks the fix for regressions, and
    is told to report nothing else. A rule added there would be a third
    thing to judge by."""
    _add_fragments(bare, "go-dev", f"recheck_rules: |\n  {HOUSE_RULE}\n")

    with pytest.raises(prompt_profile.FragmentError) as raised:
        resolve_prompt("recheck", profile="go-dev", workdir=bare)
    assert "recheck_rules" in str(raised.value)


@pytest.mark.parametrize("role", sorted(RULE_SLOTS))
def test_rules_for_a_role_the_repository_replaced_are_refused(bare, role):
    name, _ = RULE_SLOTS[role]
    profile_dir = _add_fragments(bare, "go-dev", f"{name}: {HOUSE_RULE}\n")
    (profile_dir / f"{role}.md").write_text("our own prompt\n", encoding="utf-8")

    with pytest.raises(prompt_profile.FragmentError) as raised:
        resolve_prompt(role, profile="go-dev", workdir=bare)
    assert f"{role}.md" in str(raised.value)
