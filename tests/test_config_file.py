import pytest

from reasona import config_file
from reasona.model_config import resolve
from reasona.model_spec import ModelSpecError, parse_spec


def test_model_for_extracts_role_from_dev_models_key():
    cfg = {"dev-models": {"dev": "opus", "review": "sonnet"}}
    assert config_file.model_for("dev", cfg) == "opus"
    assert config_file.model_for("recheck", cfg) is None


def test_model_for_ignores_plan_models_key_by_default():
    # dev-models/plan-models are namespaced siblings in the SAME file
    # (reasona.plan reads/writes plan-models here, via models_key=
    # "plan-models") -- model_for()'s default must never fall through to
    # the other product's key.
    cfg = {"plan-models": {"dev": "should-not-be-read"}}
    assert config_file.model_for("dev", cfg) is None


def test_model_for_reads_the_plan_models_namespace_when_asked():
    cfg = {"plan-models": {"dev": "codex:gpt-5:high"}, "dev-models": {"dev": "should-not-be-read"}}
    assert config_file.model_for("dev", cfg, models_key="plan-models") == "codex:gpt-5:high"


def test_model_for_plan_models_returns_none_when_role_absent():
    assert config_file.model_for("review", {"plan-models": {"dev": "x"}}, models_key="plan-models") is None


def test_model_for_handles_missing_or_malformed_config():
    assert config_file.model_for("dev", {}) is None
    assert config_file.model_for("dev", {"dev-models": "not-a-dict"}) is None
    assert config_file.model_for("dev", {"dev-models": {"dev": ""}}) is None


def test_load_project_reads_dot_reasona_reasona_yaml(tmp_path):
    repo = tmp_path / "target-repo"
    (repo / ".reasona").mkdir(parents=True)
    (repo / ".reasona" / "reasona.yaml").write_text("dev-models:\n  dev: opus\n")

    cfg = config_file.load_project(repo)
    assert cfg == {"dev-models": {"dev": "opus"}}


def test_load_project_missing_file_returns_empty_dict(tmp_path):
    assert config_file.load_project(tmp_path / "nonexistent") == {}


def test_load_project_a_corrupt_yaml_file_loads_as_empty_dict(tmp_path):
    d = tmp_path / ".reasona"
    d.mkdir()
    (d / "reasona.yaml").write_text("plan-models: [unterminated\n", encoding="utf-8")
    assert config_file.load_project(tmp_path) == {}


def test_project_config_beats_global_config():
    project_cfg = {"dev-models": {"dev": "claude:opus-project"}}
    global_cfg = {"dev-models": {"dev": "claude:opus-global"}}
    r = resolve("dev", env={}, project_cfg=project_cfg, global_cfg=global_cfg)
    assert r.model == "opus-project"
    assert r.source == "config:project:dev"


def test_global_config_used_when_project_silent():
    r = resolve("dev", env={}, project_cfg={}, global_cfg={"dev-models": {"dev": "claude:opus-global"}})
    assert r.model == "opus-global"
    assert r.source == "config:global:dev"


def test_env_var_beats_both_config_layers():
    r = resolve(
        "dev",
        env={"REASONA_DEV_DEV_MODEL": "claude:from-env"},
        project_cfg={"dev-models": {"dev": "claude:from-project"}},
        global_cfg={"dev-models": {"dev": "claude:from-global"}},
    )
    assert r.model == "from-env"
    assert r.source == "env:REASONA_DEV_DEV_MODEL"


def test_config_beats_hardcoded_default():
    r = resolve("dev", env={}, project_cfg={}, global_cfg={"dev-models": {"dev": "claude:opus-global"}})
    assert r.model != "sonnet"  # would be the hardcoded default without config


def test_bugbot_does_not_consult_compliances_config_slot():
    # No cross-role fallback anywhere (SKILL.md): a `dev-models.compliance`
    # config entry must never leak into bugbot's own resolution.
    project_cfg = {"dev-models": {"compliance": "sonnet-from-config"}}
    r = resolve("bugbot", env={}, project_cfg=project_cfg, global_cfg={})
    assert r.model == "deepseek-v4-pro"  # bugbot's OWN default, untouched
    assert r.source == "default"


def test_recheck_config_slot_beats_its_own_default():
    project_cfg = {"dev-models": {"recheck": "claude:sonnet-recheck-config"}}
    r = resolve("recheck", env={}, project_cfg=project_cfg, global_cfg={})
    assert r.model == "sonnet-recheck-config"
    assert r.source == "config:project:recheck"


def test_flag_beats_config_file():
    r = resolve("dev", flag="claude:haiku", project_cfg={"dev-models": {"dev": "claude:opus"}}, env={})
    assert r.model == "haiku"
    assert r.source == "flag"


def test_ci_command_extracts_kind_from_ci_key():
    cfg = {"ci": {"fast": "cargo check", "full": "make ci"}}
    assert config_file.ci_command("fast", cfg) == "cargo check"
    assert config_file.ci_command("full", cfg) == "make ci"


def test_ci_command_missing_or_malformed():
    assert config_file.ci_command("fast", {}) is None
    assert config_file.ci_command("fast", {"ci": "not-a-dict"}) is None
    assert config_file.ci_command("fast", {"ci": {}}) is None
    assert config_file.ci_command("fast", {"ci": {"fast": "  "}}) is None


def test_resolve_ci_command_project_beats_global():
    project_cfg = {"ci": {"fast": "project-cmd"}}
    global_cfg = {"ci": {"fast": "global-cmd"}}
    assert config_file.resolve_ci_command("fast", project_cfg, global_cfg) == "project-cmd"


def test_resolve_ci_command_falls_back_to_global():
    assert config_file.resolve_ci_command("fast", {}, {"ci": {"fast": "global-cmd"}}) == "global-cmd"


def test_resolve_ci_command_none_when_neither_configured():
    assert config_file.resolve_ci_command("fast", {}, {}) is None


def test_model_specs_for_comma_string_and_yaml_list_agree():
    str_cfg = {"dev-models": {"review": "claude:opus:high,ocr"}}
    list_cfg = {"dev-models": {"review": ["claude:opus:high", "ocr"]}}
    assert config_file.model_specs_for("review", str_cfg) == ["claude:opus:high", "ocr"]
    assert config_file.model_specs_for("review", list_cfg) == config_file.model_specs_for(
        "review", str_cfg
    )


def test_model_specs_for_single_spec_string():
    cfg = {"dev-models": {"review": "claude:opus:high"}}
    assert config_file.model_specs_for("review", cfg) == ["claude:opus:high"]


def test_model_specs_for_reads_plan_models_namespace_when_asked():
    cfg = {"plan-models": {"review": "codex:gpt-5:high,omp:x:max"}}
    assert config_file.model_specs_for("review", cfg, models_key="plan-models") == [
        "codex:gpt-5:high",
        "omp:x:max",
    ]


def test_model_specs_for_absent_role_or_key_is_empty():
    assert config_file.model_specs_for("review", {}) == []
    assert config_file.model_specs_for("review", {"dev-models": {}}) == []
    assert config_file.model_specs_for("review", {"dev-models": "not-a-dict"}) == []


def test_model_specs_for_empty_string_is_empty_list():
    cfg = {"dev-models": {"review": ""}}
    assert config_file.model_specs_for("review", cfg) == []


def test_model_specs_for_rejects_non_str_non_list_values():
    with pytest.raises(ModelSpecError, match="review"):
        config_file.model_specs_for("review", {"dev-models": {"review": 5}})
    with pytest.raises(ModelSpecError, match="review"):
        config_file.model_specs_for("review", {"dev-models": {"review": {"a": 1}}})


def test_model_specs_for_rejects_a_list_containing_a_non_string():
    with pytest.raises(ModelSpecError, match="review"):
        config_file.model_specs_for("review", {"dev-models": {"review": ["claude", 5]}})


def test_model_specs_for_list_element_with_a_comma_is_not_split():
    # A list element is one spec (config-list-form, decided (i)) -- the
    # comma inside it is left for model_spec.parse_spec to reject as a
    # malformed spec, not split into two entries here.
    cfg = {"dev-models": {"review": ["claude", "b,c"]}}
    specs = config_file.model_specs_for("review", cfg)
    assert specs == ["claude", "b,c"]

    # Round-trip the second half of the contract: the un-split element
    # must actually be rejected by parse_spec as a malformed spec, not
    # silently accepted -- else a future parse_spec change that tolerates
    # commas would leave this test green with no warning.
    parse_spec(specs[0], role="review")  # must not raise
    with pytest.raises(ModelSpecError):
        parse_spec(specs[1], role="review")


# --- dev-limits ---------------------------------------------------------

def test_dev_limit_extracts_a_key_from_dev_limits():
    cfg = {"dev-limits": {"review_cycles": 12}}
    assert config_file.dev_limit("review_cycles", cfg) == 12


def test_dev_limit_returns_none_when_absent_or_malformed():
    assert config_file.dev_limit("review_cycles", {}) is None
    assert config_file.dev_limit("review_cycles", {"dev-limits": "not-a-dict"}) is None
    assert config_file.dev_limit("review_cycles", {"dev-limits": {}}) is None
    assert config_file.dev_limit("review_cycles", {"dev-limits": {"review_cycles": 0}}) is None
    assert config_file.dev_limit("review_cycles", {"dev-limits": {"review_cycles": -1}}) is None
    assert config_file.dev_limit("review_cycles", {"dev-limits": {"review_cycles": "8"}}) is None


def test_dev_limit_rejects_bool_even_though_isinstance_int_is_true():
    # isinstance(True, int) is True in Python -- an `enabled: true` typo
    # under dev-limits must not silently resolve to 1.
    assert config_file.dev_limit("review_cycles", {"dev-limits": {"review_cycles": True}}) is None


def test_resolve_dev_limit_prefers_project_over_global_over_default():
    project = {"dev-limits": {"review_cycles": 12}}
    global_ = {"dev-limits": {"review_cycles": 20}}
    assert config_file.resolve_dev_limit("review_cycles", project, global_) == 12
    assert config_file.resolve_dev_limit("review_cycles", {}, global_) == 20
    assert config_file.resolve_dev_limit("review_cycles", {}, {}) == config_file.DEFAULT_LIMITS["review_cycles"]


def test_resolve_dev_limits_merges_every_known_key():
    project = {"dev-limits": {"escalations": 5}}
    resolved = config_file.resolve_dev_limits(project, {})
    assert resolved["escalations"] == 5
    for name, default in config_file.DEFAULT_LIMITS.items():
        if name != "escalations":
            assert resolved[name] == default
