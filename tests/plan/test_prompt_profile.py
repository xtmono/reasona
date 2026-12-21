import pytest

from reasona.plan import prompt_profile


def test_default_profile_is_default_plan():
    assert prompt_profile.DEFAULT_PROFILE == "default-plan"


def test_falls_back_to_the_packaged_default_when_no_override_exists(tmp_path):
    text = prompt_profile.resolve("review", workdir=tmp_path)
    assert "INDEPENDENT plan reviewer" in text


def test_project_layer_wins_over_the_packaged_default(tmp_path):
    d = tmp_path / ".reasona" / "prompts" / "default-plan"
    d.mkdir(parents=True)
    (d / "review.md").write_text("PROJECT OVERRIDE", encoding="utf-8")
    assert prompt_profile.resolve("review", workdir=tmp_path) == "PROJECT OVERRIDE"


def test_global_layer_wins_over_the_packaged_default_but_not_the_project_layer(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    (fake_home / ".reasona" / "prompts" / "default-plan").mkdir(parents=True)
    (fake_home / ".reasona" / "prompts" / "default-plan" / "review.md").write_text("GLOBAL OVERRIDE", encoding="utf-8")
    monkeypatch.setattr(prompt_profile.Path, "home", classmethod(lambda cls: fake_home))

    project_workdir = tmp_path / "project"
    project_workdir.mkdir()
    assert prompt_profile.resolve("review", workdir=project_workdir) == "GLOBAL OVERRIDE"

    project_dir = project_workdir / ".reasona" / "prompts" / "default-plan"
    project_dir.mkdir(parents=True)
    (project_dir / "review.md").write_text("PROJECT OVERRIDE", encoding="utf-8")
    assert prompt_profile.resolve("review", workdir=project_workdir) == "PROJECT OVERRIDE"


def test_the_default_profile_name_never_reads_reasonas_own_generic_review_prompt(tmp_path, monkeypatch):
    """The real-world collision this module's default profile name exists
    to avoid: a machine that already ran reasona's own setup has
    ~/.reasona/prompts/generic/review.md on disk -- a CODE-review prompt,
    not a PLAN-review prompt. Since this project's default profile is
    `default-plan`, not `generic`, resolution never even looks at that path."""
    fake_home = tmp_path / "home"
    devs_review_dir = fake_home / ".reasona" / "prompts" / "generic"
    devs_review_dir.mkdir(parents=True)
    (devs_review_dir / "review.md").write_text("REASONA'S OWN CODE REVIEW PROMPT", encoding="utf-8")
    monkeypatch.setattr(prompt_profile.Path, "home", classmethod(lambda cls: fake_home))

    text = prompt_profile.resolve("review", workdir=tmp_path / "project")
    assert "REASONA'S OWN CODE REVIEW PROMPT" not in text


def test_a_hyphenated_profile_name_resolves_via_the_packaged_default_too(tmp_path):
    """`default-plan` is not a legal Python identifier -- resolution must not
    depend on importing it as a dotted submodule."""
    text = prompt_profile.resolve("dev_fix", workdir=tmp_path, profile="default-plan")
    assert "plan AUTHOR/editor" in text


def test_every_declared_role_resolves_to_something(tmp_path):
    for role in prompt_profile.ROLES:
        assert prompt_profile.resolve(role, workdir=tmp_path)


_RESULT_BACK_ANCHOR = {
    "review": "=== reasona-plan-review RESULT ===",
    "consolidate": "=== reasona-plan-dev RESULT ===",
    "dev_fix": "=== reasona-plan-dev RESULT ===",
    "final_review": "=== reasona-plan-review RESULT ===",
}


@pytest.mark.parametrize("role", list(_RESULT_BACK_ANCHOR))
def test_every_result_producing_role_states_the_output_shape_up_front_too(tmp_path, role):
    """§3.76: the `=== reasona-plan-... RESULT ===` shape used to be stated only
    at the very end of each of these prompts -- `dev_fix` worst of all, with
    over 60 lines of standing rules between its findings and the format.
    Stated again near the top now, same convention as run-plan's own
    prompts."""
    text = prompt_profile.resolve(role, workdir=tmp_path)
    front_idx = text.index("Output format note")
    back_idx = text.index(_RESULT_BACK_ANCHOR[role])
    assert front_idx < back_idx


def test_profile_name_layers_flag_over_env_over_project_over_global():
    """The chain every other refine-plan setting resolves through."""
    project, global_ = {"plan-profile": "from-project"}, {"plan-profile": "from-global"}
    env = {"REASONA_PLAN_PROFILE": "from-env"}
    r = prompt_profile.resolve_profile_name

    assert r(flag="from-flag", env=env, project_cfg=project, global_cfg=global_) == "from-flag"
    assert r(env=env, project_cfg=project, global_cfg=global_) == "from-env"
    assert r(env={}, project_cfg=project, global_cfg=global_) == "from-project"
    assert r(env={}, project_cfg={}, global_cfg=global_) == "from-global"


def test_profile_name_is_default_plan_when_nothing_names_one():
    """Blank counts as unset at every layer, and run-plan's own
    `dev-profile` / `REASONA_DEV_PROFILE` name a different profile tree."""
    r = prompt_profile.resolve_profile_name

    assert r(env={}) == "default-plan"
    assert r(flag=" ", env={"REASONA_PLAN_PROFILE": ""}, project_cfg={"plan-profile": "  "}) == "default-plan"
    assert r(env={"REASONA_DEV_PROFILE": "rust-dev"}, project_cfg={"dev-profile": "go-dev"}) == "default-plan"
