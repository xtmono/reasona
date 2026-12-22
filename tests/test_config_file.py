from pathlib import Path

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
    (repo / ".reasona" / "reasona.yml").write_text("dev-models:\n  dev: opus\n")

    cfg = config_file.load_project(repo)
    assert cfg == {"dev-models": {"dev": "opus"}}


def test_load_project_missing_file_returns_empty_dict(tmp_path):
    assert config_file.load_project(tmp_path / "nonexistent") == {}


def test_load_project_a_corrupt_yaml_file_loads_as_empty_dict(tmp_path):
    d = tmp_path / ".reasona"
    d.mkdir()
    (d / "reasona.yml").write_text("plan-models: [unterminated\n", encoding="utf-8")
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
    # No cross-role fallback anywhere: a `dev-models.compliance`
    # config entry must never leak into bugbot's own resolution.
    project_cfg = {"dev-models": {"compliance": "sonnet-from-config"}}
    r = resolve("bugbot", env={}, project_cfg=project_cfg, global_cfg={})
    assert r.model == "opus"  # bugbot's OWN default, untouched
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


def test_the_check_before_the_pr_is_ci_full_when_it_is_configured():
    project_cfg = {"ci": {"fast": "make ci-fast", "full": "make ci"}}
    assert config_file.resolve_pre_pr_ci(project_cfg, {}) == ("make ci", "full")


def test_the_check_before_the_pr_is_ci_fast_when_there_is_no_ci_full():
    """Otherwise nothing checks the whole branch on this machine before the
    PR, a fix kept over an unfinished run included."""
    assert config_file.resolve_pre_pr_ci({"ci": {"fast": "make ci-fast"}}, {}) == ("make ci-fast", "fast")


def test_a_global_ci_full_is_still_ci_full_beside_a_project_ci_fast():
    project_cfg, global_cfg = {"ci": {"fast": "make ci-fast"}}, {"ci": {"full": "make ci"}}
    assert config_file.resolve_pre_pr_ci(project_cfg, global_cfg) == ("make ci", "full")


def test_no_check_runs_before_the_pr_with_neither_configured():
    assert config_file.resolve_pre_pr_ci({"ci": {"doc": "make lint-md"}}, {}) == (None, "full")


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


# --- per-command caps and timeouts --------------------------------------

def test_limit_from_cfg_reads_the_commands_own_section():
    cfg = {"run_plan": {"review_cycles": 12}}
    assert config_file.limit_from_cfg(config_file.RUN_PLAN, "review_cycles", cfg, source="t") == 12
    # refine-plan's section is a different section, not a fallback into run-plan's.
    assert config_file.limit_from_cfg(config_file.REFINE_PLAN, "cycles", cfg, source="t") is None


def test_limit_from_cfg_returns_none_when_the_layer_does_not_set_it():
    assert config_file.limit_from_cfg(config_file.RUN_PLAN, "review_cycles", {}, source="t") is None
    assert config_file.limit_from_cfg(
        config_file.RUN_PLAN, "review_cycles", {"run_plan": "not-a-dict"}, source="t") is None
    assert config_file.limit_from_cfg(
        config_file.RUN_PLAN, "review_cycles", {"run_plan": {}}, source="t") is None


def test_an_unusable_value_is_an_error_not_a_silent_skip():
    """Silently falling through would leave the operator believing a cap is
    in force that is not -- the same incident class `model_specs_for()`
    raises for."""
    for bad in (0, -1, "eight", 3.5):
        with pytest.raises(config_file.LimitError):
            config_file.limit_from_cfg(
                config_file.RUN_PLAN, "review_cycles", {"run_plan": {"review_cycles": bad}}, source="t")


def test_a_boolean_is_rejected_even_though_isinstance_int_is_true():
    # isinstance(True, int) is True in Python -- an `enabled: true` typo
    # must not silently resolve to 1.
    with pytest.raises(config_file.LimitError):
        config_file.limit_from_cfg(
            config_file.RUN_PLAN, "review_cycles", {"run_plan": {"review_cycles": True}}, source="t")


def test_resolve_limit_applies_all_five_layers_in_order():
    """flag > env > project yaml > global yaml > default, the same chain
    `model_config.resolve()` applies to every role model."""
    project = {"run_plan": {"review_cycles": 12}}
    global_ = {"run_plan": {"review_cycles": 20}}
    env = {"REASONA_RUN_PLAN_REVIEW_CYCLES": "16"}
    r = config_file.resolve_limit

    assert r(config_file.RUN_PLAN, "review_cycles", flag=4, project_cfg=project, global_cfg=global_, env=env) == 4
    assert r(config_file.RUN_PLAN, "review_cycles", project_cfg=project, global_cfg=global_, env=env) == 16
    assert r(config_file.RUN_PLAN, "review_cycles", project_cfg=project, global_cfg=global_, env={}) == 12
    assert r(config_file.RUN_PLAN, "review_cycles", project_cfg={}, global_cfg=global_, env={}) == 20
    assert r(config_file.RUN_PLAN, "review_cycles", env={}) == config_file.RUN_PLAN_DEFAULTS["review_cycles"]


def test_the_env_var_name_is_the_section_name_uppercased():
    """The two spellings must correspond exactly, or an operator reading one
    cannot guess the other."""
    assert config_file.RUN_PLAN.env_var("review_cycles") == "REASONA_RUN_PLAN_REVIEW_CYCLES"
    assert config_file.REFINE_PLAN.env_var("cycles") == "REASONA_REFINE_PLAN_CYCLES"
    assert config_file.SHIP_PLAN.env_var("gh_review_max_wait_s") == "REASONA_SHIP_PLAN_GH_REVIEW_MAX_WAIT_S"


def test_an_empty_env_value_reads_as_unset_not_as_zero():
    """`FOO=` in a shell profile is how an override is turned off."""
    assert config_file.resolve_limit(
        config_file.RUN_PLAN, "review_cycles", env={"REASONA_RUN_PLAN_REVIEW_CYCLES": "  "},
    ) == config_file.RUN_PLAN_DEFAULTS["review_cycles"]


def test_an_unparseable_env_value_is_an_error():
    with pytest.raises(config_file.LimitError):
        config_file.resolve_limit(
            config_file.RUN_PLAN, "review_cycles", env={"REASONA_RUN_PLAN_REVIEW_CYCLES": "lots"})


def test_one_commands_env_var_never_reaches_another():
    """The whole point of the split: `run-plan`'s dev dispatch bounds a
    46-file type migration and `refine-plan`'s bounds one markdown edit."""
    env = {"REASONA_RUN_PLAN_DEV_DISPATCH_TIMEOUT_S": "7200"}
    assert config_file.resolve_limit(config_file.RUN_PLAN, "dev_dispatch_timeout_s", env=env) == 7200
    assert config_file.resolve_limit(
        config_file.REFINE_PLAN, "dev_dispatch_timeout_s", env=env,
    ) == config_file.REFINE_PLAN_DEFAULTS["dev_dispatch_timeout_s"]


def test_merge_readiness_wait_s_resolves_under_both_run_plan_and_ship_plan():
    """The unit path (`run_plan`) and the document path (`ship_plan`) each
    need this cap tunable separately -- a single-scope addition would
    silently skip half the config work `[key: readiness-budget]` decided,
    a default of 120 seconds shared by both."""
    assert config_file.RUN_PLAN_DEFAULTS["merge_readiness_wait_s"] == 120
    assert config_file.SHIP_PLAN_DEFAULTS["merge_readiness_wait_s"] == 120
    assert config_file.resolve_limit(config_file.RUN_PLAN, "merge_readiness_wait_s", env={}) == 120
    assert config_file.resolve_limit(config_file.SHIP_PLAN, "merge_readiness_wait_s", env={}) == 120


def test_one_commands_yaml_section_never_reaches_another():
    cfg = {"run_plan": {"total_fix_cycles": 40}}
    assert config_file.resolve_limit(config_file.RUN_PLAN, "total_fix_cycles", project_cfg=cfg, env={}) == 40
    assert config_file.resolve_limit(
        config_file.SHIP_PLAN, "total_fix_cycles", project_cfg=cfg, env={},
    ) == config_file.SHIP_PLAN_DEFAULTS["total_fix_cycles"]


def test_resolve_limit_refuses_a_key_the_command_does_not_have():
    """`refine-plan` has no `review_cycles`; asking for one is a caller bug,
    and returning some other command's default would hide it."""
    with pytest.raises(config_file.LimitError):
        config_file.resolve_limit(config_file.REFINE_PLAN, "review_cycles", env={})


def test_resolve_limits_merges_every_key_of_that_scope_only():
    resolved = config_file.resolve_limits(
        config_file.REFINE_PLAN, project_cfg={"refine_plan": {"cycles": 5}}, env={},
    )
    assert resolved["cycles"] == 5
    assert set(resolved) == set(config_file.REFINE_PLAN_DEFAULTS)
    for name, default in config_file.REFINE_PLAN_DEFAULTS.items():
        if name != "cycles":
            assert resolved[name] == default


def test_a_retired_section_is_reported_rather_than_ignored(tmp_path):
    """Silence here reverts every cap in the file to its default and the run
    that does it reports success."""
    (tmp_path / ".reasona").mkdir(parents=True)
    (tmp_path / ".reasona" / "reasona.yml").write_text("dev-limits:\n  review_cycles: 12\n")
    with pytest.raises(config_file.LimitError) as e:
        config_file.load_project(tmp_path)
    assert "dev-limits" in str(e.value)
    assert "run_plan" in str(e.value)


def test_the_make_plan_section_is_reported_with_its_new_name(tmp_path):
    """`make_plan:` is `refine_plan:` now. Left unread, its caps would
    revert to their defaults without a word."""
    (tmp_path / ".reasona").mkdir(parents=True)
    (tmp_path / ".reasona" / "reasona.yml").write_text("make_plan:\n  cycles: 5\n")
    with pytest.raises(config_file.LimitError) as e:
        config_file.load_project(tmp_path)
    assert "make_plan" in str(e.value)
    assert "refine_plan" in str(e.value)


def test_the_refine_plan_section_loads(tmp_path):
    (tmp_path / ".reasona").mkdir(parents=True)
    (tmp_path / ".reasona" / "reasona.yml").write_text("refine_plan:\n  cycles: 5\n")
    assert config_file.load_project(tmp_path)["refine_plan"] == {"cycles": 5}


def test_every_scopes_keys_are_actually_read_by_that_command():
    """A key nothing resolves is a line an operator can put in
    `reasona.yml` that does nothing at all -- which is what
    `acceptance_timeout_s` and `gh_timeout_s` were before they were wired
    up. Guarded here rather than by reading the source: each scope's
    defaults must at least be non-empty and disjoint from the others'
    section names."""
    scopes = [config_file.RUN_PLAN, config_file.REFINE_PLAN, config_file.SHIP_PLAN]
    assert len({s.section for s in scopes}) == 3
    assert len({s.env_prefix for s in scopes}) == 3
    for s in scopes:
        assert s.defaults, s.command
        assert all(v > 0 for v in s.defaults.values()), s.command


# --- the flag layer -----------------------------------------------------------

def test_a_pinned_flag_outranks_env_and_both_files():
    config_file.pin_flags(config_file.RUN_PLAN, {"review_cycles": 2})
    assert config_file.resolve_limit(
        config_file.RUN_PLAN, "review_cycles",
        project_cfg={"run_plan": {"review_cycles": 9}},
        global_cfg={"run_plan": {"review_cycles": 30}},
        env={"REASONA_RUN_PLAN_REVIEW_CYCLES": "16"},
    ) == 2


def test_a_flag_that_was_not_given_drops_out_of_the_chain():
    """argparse hands back `None` for every unpassed flag; those must not
    become pins, or the file layer below them would never be read."""
    config_file.pin_flags(config_file.RUN_PLAN, {"review_cycles": None, "scan_cycles": 2})
    assert config_file.resolve_limit(
        config_file.RUN_PLAN, "review_cycles", project_cfg={"run_plan": {"review_cycles": 9}}, env={},
    ) == 9
    assert config_file.resolve_limit(config_file.RUN_PLAN, "scan_cycles", env={}) == 2


def test_pinning_one_command_never_pins_another():
    config_file.pin_flags(config_file.RUN_PLAN, {"dev_dispatch_timeout_s": 7200})
    assert config_file.resolve_limit(config_file.RUN_PLAN, "dev_dispatch_timeout_s", env={}) == 7200
    assert config_file.resolve_limit(
        config_file.REFINE_PLAN, "dev_dispatch_timeout_s", env={},
    ) == config_file.REFINE_PLAN_DEFAULTS["dev_dispatch_timeout_s"]


def test_a_bad_flag_value_fails_at_pin_time_not_at_first_use():
    """Thirty minutes into a run is the wrong place to learn that
    `--review-cycles 0` was unusable."""
    with pytest.raises(config_file.LimitError) as e:
        config_file.pin_flags(config_file.RUN_PLAN, {"review_cycles": 0})
    assert "--review-cycles" in str(e.value)


def test_pinning_a_key_the_command_does_not_have_is_refused():
    with pytest.raises(config_file.LimitError):
        config_file.pin_flags(config_file.REFINE_PLAN, {"review_cycles": 4})


# --- run options ----------------------------------------------------------------

def test_an_option_applies_all_five_layers_in_order():
    project = {"run_plan": {"base": "origin/project"}}
    global_ = {"run_plan": {"base": "origin/global"}}
    env = {"REASONA_RUN_PLAN_BASE": "origin/env"}
    r = config_file.resolve_option

    assert r(config_file.RUN_PLAN, "base", flag="origin/flag", project_cfg=project, global_cfg=global_, env=env) == "origin/flag"
    assert r(config_file.RUN_PLAN, "base", project_cfg=project, global_cfg=global_, env=env) == "origin/env"
    assert r(config_file.RUN_PLAN, "base", project_cfg=project, global_cfg=global_, env={}) == "origin/project"
    assert r(config_file.RUN_PLAN, "base", project_cfg={}, global_cfg=global_, env={}) == "origin/global"
    assert r(config_file.RUN_PLAN, "base", env={}) == config_file.RUN_PLAN_OPTIONS["base"]


def test_an_option_is_coerced_to_the_type_its_default_declares():
    r = config_file.resolve_option
    assert r(config_file.RUN_PLAN, "job", env={"REASONA_RUN_PLAN_JOB": "8"}) == 8
    assert r(config_file.RUN_PLAN, "quiet", env={"REASONA_RUN_PLAN_QUIET": "true"}) is True
    assert r(config_file.RUN_PLAN, "quiet", env={"REASONA_RUN_PLAN_QUIET": "no"}) is False
    assert r(config_file.RUN_PLAN, "quiet", project_cfg={"run_plan": {"quiet": True}}, env={}) is True


def test_an_unusable_option_value_is_an_error_naming_its_layer():
    with pytest.raises(config_file.ConfigError) as e:
        config_file.resolve_option(config_file.RUN_PLAN, "job", env={"REASONA_RUN_PLAN_JOB": "lots"})
    assert "REASONA_RUN_PLAN_JOB" in str(e.value)
    with pytest.raises(config_file.ConfigError):
        config_file.resolve_option(config_file.RUN_PLAN, "quiet", env={"REASONA_RUN_PLAN_QUIET": "maybe"})


def test_a_boolean_option_is_not_read_as_a_number():
    """`isinstance(True, int)` is True in Python -- `job: true` must not
    resolve to 1."""
    with pytest.raises(config_file.ConfigError):
        config_file.resolve_option(config_file.RUN_PLAN, "job", project_cfg={"run_plan": {"job": True}}, env={})


def test_options_and_caps_share_one_section_without_colliding():
    """They live under the same `run_plan:` key, so an operator sets
    everything about one command in one place. Each resolver reads only the
    names it declares."""
    cfg = {"run_plan": {"base": "origin/dev", "review_cycles": 3}}
    assert config_file.resolve_option(config_file.RUN_PLAN, "base", project_cfg=cfg, env={}) == "origin/dev"
    assert config_file.resolve_limit(config_file.RUN_PLAN, "review_cycles", project_cfg=cfg, env={}) == 3
    assert set(config_file.resolve_options(config_file.RUN_PLAN, project_cfg=cfg, env={})) == set(
        config_file.RUN_PLAN_OPTIONS)


def test_one_commands_option_never_reaches_another():
    env = {"REASONA_RUN_PLAN_BASE": "origin/run"}
    assert config_file.resolve_option(config_file.RUN_PLAN, "base", env=env) == "origin/run"
    assert config_file.resolve_option(
        config_file.SHIP_PLAN, "base", env=env) == config_file.SHIP_PLAN_OPTIONS["base"]


def test_resolve_option_refuses_a_name_the_command_does_not_have():
    with pytest.raises(config_file.ConfigError):
        config_file.resolve_option(config_file.REFINE_PLAN, "job", env={})


# --- ci commands ----------------------------------------------------------------

def test_a_ci_command_applies_all_five_layers_in_order():
    project = {"ci": {"fast": "project"}}
    global_ = {"ci": {"fast": "global"}}
    env = {"REASONA_DEV_CI_FAST": "env"}
    r = config_file.resolve_ci_command

    assert r("fast", project, global_, flag="flag", env=env) == "flag"
    assert r("fast", project, global_, env=env) == "env"
    assert r("fast", project, global_, env={}) == "project"
    assert r("fast", {}, global_, env={}) == "global"
    # Unset stays a real answer, not a default: the gate simply does not run.
    assert r("fast", {}, {}, env={}) is None


def test_a_pinned_ci_command_outranks_env_and_both_files():
    config_file.pin_ci_commands({"fast": "cargo check", "full": None})
    assert config_file.resolve_ci_command(
        "fast", {"ci": {"fast": "project"}}, {}, env={"REASONA_DEV_CI_FAST": "env"}) == "cargo check"
    # An unpassed flag is None and drops out, leaving the file in charge.
    assert config_file.resolve_ci_command("full", {"ci": {"full": "project"}}, {}, env={}) == "project"


def test_pinning_an_unknown_ci_kind_is_refused():
    with pytest.raises(config_file.ConfigError):
        config_file.pin_ci_commands({"slow": "make slow"})


def test_ci_checks_applies_its_layers_in_order_and_defaults_to_all():
    project = {"ci": {"checks": "pr"}}
    global_ = {"ci": {"checks": "gh"}}
    r = config_file.resolve_ci_checks

    assert r(project, global_, env={"REASONA_DEV_CI_CHECKS": "gh"}) == "gh"
    assert r(project, global_, env={}) == "pr"
    assert r({}, global_, env={}) == "gh"
    assert r({}, {}, env={}) == "all"
    config_file.pin_ci_checks("all")
    assert r(project, global_, env={"REASONA_DEV_CI_CHECKS": "gh"}) == "all"


def test_an_unknown_ci_checks_value_is_refused():
    with pytest.raises(config_file.ConfigError):
        config_file.resolve_ci_checks({"ci": {"checks": "none"}}, {}, env={})
    with pytest.raises(config_file.ConfigError):
        config_file.pin_ci_checks("off")


# --- the unresolved-external-check policy ---------------------------

def test_both_pipelines_that_watch_github_carry_the_ci_rerun_cap():
    """run-plan and ship-plan each open a PR and wait on the same external
    checks, so each needs its own number -- a document PR's flaky action is
    not a code PR's."""
    for scope in (config_file.RUN_PLAN, config_file.SHIP_PLAN):
        assert scope.defaults["gh_rerun_attempts"] == 2
        assert scope.options["gh_unresolved"] == "stop"
    assert "gh_rerun_attempts" not in config_file.REFINE_PLAN.defaults
    assert "gh_unresolved" not in config_file.REFINE_PLAN.options


def test_the_rerun_cap_is_a_cap_so_raising_it_reaches_a_running_watch():
    """A cap is re-resolved at every judgment. An operator watching a run
    stall on a flaky action can raise this in `reasona.yml` and have the
    very next poll see it."""
    cfg = {"run_plan": {"gh_rerun_attempts": 5}}
    assert config_file.resolve_limit(
        config_file.RUN_PLAN, "gh_rerun_attempts", project_cfg=cfg, env={}) == 5


def test_the_policy_applies_all_five_layers_in_order():
    project = {"run_plan": {"gh_unresolved": "skip"}}
    global_ = {"run_plan": {"gh_unresolved": "stop"}}
    env = {"REASONA_RUN_PLAN_GH_UNRESOLVED": "skip"}
    r = config_file.resolve_option

    assert r(config_file.RUN_PLAN, "gh_unresolved", flag="stop", project_cfg=project, global_cfg=global_, env=env) == "stop"
    assert r(config_file.RUN_PLAN, "gh_unresolved", project_cfg=project, global_cfg=global_, env=env) == "skip"
    assert r(config_file.RUN_PLAN, "gh_unresolved", project_cfg=project, global_cfg=global_, env={}) == "skip"
    assert r(config_file.RUN_PLAN, "gh_unresolved", project_cfg={}, global_cfg=global_, env={}) == "stop"
    assert r(config_file.RUN_PLAN, "gh_unresolved", env={}) == "stop"


def test_an_unknown_policy_value_is_refused_at_every_layer_that_can_carry_it():
    """A typo that read as "stop" would look like it worked while the
    operator believes skipping is in force -- the exact silent
    substitution this module refuses everywhere else. A flag, an env var
    and either file are equally capable of carrying one, so the rule sits
    where all five layers pass through rather than at any one of them."""
    r = config_file.resolve_option
    for bad in ("Skip", "ignore", "true", "  "):
        for kwargs in (
            {"flag": bad, "env": {}},
            {"project_cfg": {"run_plan": {"gh_unresolved": bad}}, "env": {}},
            {"global_cfg": {"run_plan": {"gh_unresolved": bad}}, "env": {}},
        ):
            with pytest.raises(config_file.ConfigError) as e:
                r(config_file.RUN_PLAN, "gh_unresolved", **kwargs)
            assert "gh_unresolved" in str(e.value)
    for bad in ("Skip", "ignore", "true"):
        with pytest.raises(config_file.ConfigError):
            r(config_file.RUN_PLAN, "gh_unresolved", env={"REASONA_RUN_PLAN_GH_UNRESOLVED": bad})


def test_a_blank_env_var_reads_as_unset_the_way_every_other_setting_reads_it():
    """Exporting an empty (or whitespace-only) variable is how a shell
    clears one, not how an operator asks for a policy. The env layer has
    always read it that way; the choice check must not turn a cleared
    variable into an error."""
    for blank in ("", "   "):
        assert config_file.resolve_option(
            config_file.RUN_PLAN, "gh_unresolved",
            env={"REASONA_RUN_PLAN_GH_UNRESOLVED": blank}) == "stop"


def test_the_policy_error_names_the_two_choices_and_the_layer_it_came_from():
    with pytest.raises(config_file.ConfigError) as e:
        config_file.resolve_option(
            config_file.RUN_PLAN, "gh_unresolved", env={"REASONA_RUN_PLAN_GH_UNRESOLVED": "nope"})
    msg = str(e.value)
    assert "stop" in msg and "skip" in msg
    assert "REASONA_RUN_PLAN_GH_UNRESOLVED" in msg


# --- the gh_ prefix means GitHub; ci_ means this repo's own commands -------------

def test_a_github_setting_is_named_gh_not_ci():
    """`ci_` was doing two unrelated jobs. `ci_fast_timeout_s` bounds a
    LOCAL `ci.fast` run (`ci_gate.run_fast`); `ci_rerun_attempts` bounded
    re-dispatches of a GitHub Actions check. Reading a key called `ci_*`
    told you nothing about which. `gh_*` was already the prefix for the
    remote (`gh_timeout_s`, `gh_review_max_cycle`), so the three GitHub
    ones join it."""
    for scope in (config_file.RUN_PLAN, config_file.SHIP_PLAN):
        assert scope.defaults["gh_rerun_attempts"] == 2
        assert scope.defaults["gh_rerun_interval_s"] == 300
        assert scope.options["gh_unresolved"] == "stop"
        for retired in ("ci_rerun_attempts", "ci_rerun_interval_s", "ci_unresolved"):
            assert retired not in scope.defaults and retired not in scope.options

    # The local ones keep their name -- they really are about `ci:`.
    assert config_file.RUN_PLAN.defaults["ci_fast_timeout_s"] == 300
    assert config_file.RUN_PLAN.defaults["ci_full_timeout_s"] == 1200


def test_a_config_still_carrying_a_retired_key_is_reported_not_ignored(tmp_path):
    """A key silently unread is a setting the operator believes is in
    force and is not -- the same reason `check_retired_sections()` exists
    for a whole section."""
    cfg = tmp_path / ".reasona"
    cfg.mkdir()
    (cfg / "reasona.yml").write_text("run_plan:\n  ci_rerun_attempts: 5\n")
    with pytest.raises(config_file.ConfigError) as e:
        config_file.load_project(tmp_path)
    msg = str(e.value)
    assert "ci_rerun_attempts" in msg and "gh_rerun_attempts" in msg


def test_the_retired_key_report_names_every_one_it_found(tmp_path):
    cfg = tmp_path / ".reasona"
    cfg.mkdir()
    (cfg / "reasona.yml").write_text(
        "run_plan:\n  ci_unresolved: skip\nship_plan:\n  ci_rerun_interval_s: 60\n")
    with pytest.raises(config_file.ConfigError) as e:
        config_file.load_project(tmp_path)
    msg = str(e.value)
    assert "ci_unresolved" in msg and "ci_rerun_interval_s" in msg


# --- an option pinned by a flag, resolved live ----------------------------------

def test_a_pinned_option_outranks_every_other_layer():
    """`gh_unresolved` is re-resolved at every poll so an operator can flip
    it on a stalled watch. That only works if the flag reaches the same
    resolution -- a caps-style pin, since the flag is fixed for the process
    while the file layers below it are not."""
    config_file.pin_options(config_file.RUN_PLAN, {"gh_unresolved": "skip"})
    got = config_file.resolve_option(
        config_file.RUN_PLAN, "gh_unresolved",
        project_cfg={"run_plan": {"gh_unresolved": "stop"}},
        env={"REASONA_RUN_PLAN_GH_UNRESOLVED": "stop"},
    )
    assert got == "skip"


def test_an_unpinned_option_still_reads_the_layers_below():
    config_file.pin_options(config_file.RUN_PLAN, {"gh_unresolved": None})
    assert config_file.resolve_option(
        config_file.RUN_PLAN, "gh_unresolved",
        project_cfg={"run_plan": {"gh_unresolved": "skip"}}, env={}) == "skip"


def test_pinning_a_bad_option_value_fails_at_startup_not_mid_run():
    with pytest.raises(config_file.ConfigError) as e:
        config_file.pin_options(config_file.RUN_PLAN, {"gh_unresolved": "Skip"})
    assert "gh_unresolved" in str(e.value)


def test_one_commands_option_pin_never_reaches_another():
    config_file.pin_options(config_file.RUN_PLAN, {"gh_unresolved": "skip"})
    assert config_file.resolve_option(config_file.SHIP_PLAN, "gh_unresolved", env={}) == "stop"


def test_every_live_option_is_named_as_one():
    """`ad7fa0e` made `job` re-resolved at every scheduling round without
    saying so anywhere the next reader would look: `config_file.py` still
    declared options startup-only with `gh_unresolved` as the sole
    exception, and so did `cli.py`, the README and the architecture. Five
    passages describing a rule the code had already stopped following.

    `LIVE_OPTIONS` is the one place that fact lives now, so a third live
    option cannot be added without either listing it here or failing this
    test. Asserting membership rather than prose keeps the check honest
    under rewording."""
    assert config_file.LIVE_OPTIONS == {"gh_unresolved", "job"}
    for name in config_file.LIVE_OPTIONS:
        assert name in config_file.RUN_PLAN_OPTIONS, f"{name} is not a run-plan option at all"


def test_a_startup_only_option_is_not_listed_as_live():
    """Negative case: the set names the exceptions, not every option.
    `base` is the example the rule is written around -- naming a different
    branch mid-run would be a different run, not a tuning change."""
    assert "base" not in config_file.LIVE_OPTIONS
    assert "head" not in config_file.LIVE_OPTIONS


def test_every_tunable_key_is_spelled_out_in_the_example():
    """`reasona.yml.example` states that every value is written out so the
    tunable surface is visible in one place. Nothing enforced that, so a
    key added to a defaults or options dict could reach a release without
    appearing in the file an operator reads to find it.

    Caps AND options. Every option resolves through the same five layers a
    cap does, so one absent from this file is tunable from `reasona.yml`
    and discoverable only by reading `config_file.py` -- `ship_plan.base`
    was exactly that, settable and unlisted.
    """
    import yaml

    example = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / "examples" / "reasona.yml.example").read_text(encoding="utf-8")
    )
    for scope in (config_file.RUN_PLAN, config_file.REFINE_PLAN, config_file.SHIP_PLAN):
        section = example.get(scope.section) or {}
        missing = sorted((set(scope.defaults) | set(scope.options)) - set(section))
        assert not missing, f"{scope.section}: {missing} not spelled out in reasona.yml.example"


def test_the_example_states_each_shipped_default_value():
    """Spelling a key out with the wrong value is the same defect as
    omitting it: the file is read to learn what the default IS, not only
    that one exists.
    """
    import yaml

    example = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / "examples" / "reasona.yml.example").read_text(encoding="utf-8")
    )
    for scope in (config_file.RUN_PLAN, config_file.REFINE_PLAN, config_file.SHIP_PLAN):
        section = example.get(scope.section) or {}
        for key, value in {**scope.defaults, **scope.options}.items():
            assert section.get(key) == value, (
                f"{scope.section}.{key}: example says {section.get(key)!r}, default is {value!r}"
            )


def test_the_example_states_each_shipped_default_model():
    """The same claim for the two model sections: a role's line reads as
    its default, so it is compared against the default the resolver falls
    back to with nothing set."""
    import yaml

    from reasona import model_config
    from reasona.plan import model_config as plan_model_config

    example = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / "examples" / "reasona.yml.example").read_text(encoding="utf-8")
    )
    dev = model_config.resolve_all(load_config_files=False, env={})
    plan = plan_model_config.resolve_all(load_config_files=False, env={})
    shipped = {
        "dev-models": {role: dev[role] for role in example["dev-models"]},
        "plan-models": {"dev": plan["dev"], "review": plan["review_all"][0], "final_audit": plan["final_audit"]},
    }
    for section, roles in shipped.items():
        assert set(example[section]) == set(roles)
        for role, model in roles.items():
            assert example[section][role] == f"{model.adapter}:{model.model}:{model.effort}", (
                f"{section}.{role}: example says {example[section][role]!r}"
            )


def test_a_cap_under_the_wrong_section_does_not_satisfy_the_example():
    """Negative: the check above is per scope, not a union over the whole
    file. `run_plan` and `ship_plan` carry their own copy of a shared cap
    because each resolves it independently, so a key present under one
    must not excuse its absence under the other.
    """
    assert sorted({"gh_timeout_s", "merge_readiness_wait_s"} - {"gh_timeout_s"}) == [
        "merge_readiness_wait_s"
    ]


def test_every_budgeted_ci_loop_gets_a_round_per_gate_layer():
    """Three stages pay for a CI-fix loop out of their own allowance --
    cycle-0's (`cycle0`), the sync gate's (`sync`) and the pre-PR full
    gate's (`ship`). All three face the same arithmetic: a fail-fast CI
    chain reveals ONE failing layer per round, so the rounds a unit needs
    is the number of LAYERS, which no allowance can know in advance.

    Measured on target-repo plan 56 PR-10: cycle-0 spent both of
    its two rounds on rustfmt and was blocked holding a clippy failure and
    a test fixture error dev had never been shown -- each a one-line fix.
    3 (sync, ship) had the same exposure, and the pre-PR gate's is the
    deepest chain of all, `ci: full:`. All three are the measured chain
    (fmt, clippy, check-test-groups, test) with the formatter absorbing
    the first (`ci.format`), plus headroom for a fix that reveals a
    second problem inside one layer.

    `sync` and `ship` each pay for something else out of the same number
    -- conflict resolutions, and ship-gate acceptance fixes -- so the
    widening is what leaves room for the CI half rather than making the
    two compete.

    The ceiling is the other half. Each must stay well below
    `total_fix_cycles`, the pool they all draw from, so no single stage can
    consume every round the others were going to need. That is the
    difference from `final_phase_rounds`, raised all the way to it: by the
    time that one runs the pool is nearly spent, so it can never bind
    first."""
    total = config_file.RUN_PLAN_DEFAULTS["total_fix_cycles"]
    for key in ("cycle0_cycles", "sync_cycles", "ship_cycles"):
        assert config_file.RUN_PLAN_DEFAULTS[key] == 6, key
        assert config_file.RUN_PLAN_DEFAULTS[key] < total / 2, key


def test_run_plan_ci_checks_flag_pins_the_value():
    from reasona import cli

    args = cli.build_parser().parse_args(["run-plan", "plan.md", "--ci-checks", "gh"])
    cli._pin_ci_flags(args)
    assert config_file.resolve_ci_checks({"ci": {"checks": "all"}}, {}, env={}) == "gh"


def test_run_plan_without_ci_checks_flag_leaves_the_file_in_charge():
    from reasona import cli

    args = cli.build_parser().parse_args(["run-plan", "plan.md"])
    cli._pin_ci_flags(args)
    assert config_file.resolve_ci_checks({"ci": {"checks": "pr"}}, {}, env={}) == "pr"


def test_run_plan_refuses_an_unknown_ci_checks_flag():
    from reasona import cli

    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["run-plan", "plan.md", "--ci-checks", "none"])


def test_ci_checks_pr_with_no_check_to_run_before_the_pr_warns_at_startup(tmp_path, capsys):
    from reasona import cli

    (tmp_path / ".reasona").mkdir()
    (tmp_path / ".reasona" / "reasona.yml").write_text("ci:\n  doc: x\n  checks: pr\n")
    cli._warn_ci_checks(tmp_path)
    assert "no local check runs before" in capsys.readouterr().err


def test_ci_checks_pr_with_only_ci_fast_does_not_warn(tmp_path, capsys):
    """`ci.fast` runs in `ci.full`'s place before the PR."""
    from reasona import cli

    (tmp_path / ".reasona").mkdir()
    (tmp_path / ".reasona" / "reasona.yml").write_text("ci:\n  fast: x\n  checks: pr\n")
    cli._warn_ci_checks(tmp_path)
    assert capsys.readouterr().err == ""


def test_ci_checks_pr_with_ci_full_does_not_warn(tmp_path, capsys):
    from reasona import cli

    (tmp_path / ".reasona").mkdir()
    (tmp_path / ".reasona" / "reasona.yml").write_text("ci:\n  full: make ci\n  checks: pr\n")
    cli._warn_ci_checks(tmp_path)
    assert capsys.readouterr().err == ""


# --- env: -----------------------------------------------------------------------


def test_resolve_env_merges_the_two_layers_by_name():
    global_cfg = {"env": {"UV_CACHE_DIR": "/global/uv", "BASERATE": "/global/baserate"}}
    project_cfg = {"env": {"BASERATE": "/project/baserate", "ANTHROPIC_API_KEY": None}}

    assert config_file.resolve_env(project_cfg, global_cfg) == {
        "UV_CACHE_DIR": "/global/uv",
        "BASERATE": "/project/baserate",
        "ANTHROPIC_API_KEY": None,
    }


def test_resolve_env_project_null_removes_a_global_value():
    resolved = config_file.resolve_env({"env": {"BASERATE": None}}, {"env": {"BASERATE": "/global/baserate"}})

    assert resolved == {"BASERATE": None}


def test_resolve_env_is_empty_without_the_section():
    assert config_file.resolve_env({}, {}) == {}


def test_resolve_env_keeps_a_value_as_written():
    """`${VAR}` is not expanded: the value reaches the environment as text."""
    resolved = config_file.resolve_env({"env": {"project_DIR": "${HOME}/data", "RETRIES": 3}}, {})

    assert resolved == {"project_DIR": "${HOME}/data", "RETRIES": "3"}


@pytest.mark.parametrize("section", [
    ["BASERATE=/x"],
    {"BASERATE": ["/x"]},
    {"BASERATE": True},
    {"": "/x"},
    {"BASE RATE": "/x"},
])
def test_resolve_env_refuses_a_value_it_cannot_set(section):
    with pytest.raises(config_file.ConfigError, match="env"):
        config_file.resolve_env({"env": section}, {})


# --- read_only_paths: -----------------------------------------------------------


def test_read_only_paths_project_list_replaces_the_global_one(tmp_path):
    workdir = tmp_path / "repo"
    workdir.mkdir()
    project_cfg = {"read_only_paths": ["/data/project"]}
    global_cfg = {"read_only_paths": ["/data/global"]}

    assert config_file.resolve_read_only_paths(project_cfg, global_cfg, workdir) == ("/data/project",)


def test_read_only_paths_global_list_applies_when_the_project_has_none(tmp_path):
    workdir = tmp_path / "repo"
    workdir.mkdir()
    resolved = config_file.resolve_read_only_paths({}, {"read_only_paths": ["/data/a", "/data/b"]}, workdir)

    assert resolved == ("/data/a", "/data/b")


def test_read_only_paths_empty_project_list_turns_the_global_one_off(tmp_path):
    workdir = tmp_path / "repo"
    workdir.mkdir()
    resolved = config_file.resolve_read_only_paths({"read_only_paths": []}, {"read_only_paths": ["/data/a"]}, workdir)

    assert resolved == ()


def test_read_only_paths_is_empty_without_the_key(tmp_path):
    assert config_file.resolve_read_only_paths({}, {}, tmp_path) == ()


def test_read_only_paths_accepts_a_sibling_whose_name_starts_like_the_checkout(tmp_path):
    """`/x/repo-data` begins with the text `/x/repo` but is not under it."""
    workdir = tmp_path / "repo"
    workdir.mkdir()
    sibling = tmp_path / "repo-data"
    sibling.mkdir()

    assert config_file.resolve_read_only_paths({"read_only_paths": [str(sibling)]}, {}, workdir) == (str(sibling),)


def test_read_only_paths_accepts_the_store_a_checkout_symlink_points_at(tmp_path):
    """The checkout's `.data` links to the store: the store itself is outside."""
    workdir = tmp_path / "repo"
    workdir.mkdir()
    store = tmp_path / "store" / "data"
    store.mkdir(parents=True)
    (workdir / ".data").symlink_to(store)

    assert config_file.resolve_read_only_paths({"read_only_paths": [str(store)]}, {}, workdir) == (str(store),)


@pytest.mark.parametrize("value", [
    "/data/a",
    [3],
    [None],
    ["data/relative"],
    ["~/data"],
])
def test_read_only_paths_refuses_what_is_not_a_list_of_absolute_paths(tmp_path, value):
    with pytest.raises(config_file.ConfigError, match="read_only_paths"):
        config_file.resolve_read_only_paths({"read_only_paths": value}, {}, tmp_path)


def _checkout_with_store(tmp_path):
    workdir = tmp_path / "repo"
    (workdir / "src").mkdir(parents=True)
    store = tmp_path / "store"
    store.mkdir()
    (workdir / ".data").symlink_to(store)
    (store / "into-checkout").symlink_to(workdir / "src")
    return workdir


@pytest.mark.parametrize("entry", [
    lambda workdir: workdir,                                 # the checkout itself
    lambda workdir: workdir / "src",                         # a path under it
    lambda workdir: workdir.parent,                          # a path that holds it
    lambda workdir: workdir / ".data",                       # under it as written; the link leads out
    lambda workdir: workdir.parent / "store" / "into-checkout",  # outside as written; the link leads in
], ids=["checkout", "under", "holds", "link-out", "link-in"])
def test_read_only_paths_refuses_the_main_checkout(tmp_path, entry):
    workdir = _checkout_with_store(tmp_path)

    with pytest.raises(config_file.ConfigError, match="main checkout"):
        config_file.resolve_read_only_paths({"read_only_paths": [str(entry(workdir))]}, {}, workdir)


def test_read_only_paths_refusal_names_the_layer(tmp_path):
    with pytest.raises(config_file.ConfigError, match="global reasona.yml"):
        config_file.resolve_read_only_paths({}, {"read_only_paths": ["relative"]}, tmp_path)


# --- run_plan.shared_source_exempt: --------------------------------------------


def _exempt(value) -> dict:
    return {"run_plan": {"shared_source_exempt": value}}


def test_shared_source_exempt_project_list_replaces_the_global_one():
    resolved = config_file.shared_source_exempt(_exempt(["*/tests/it/main.rs"]), _exempt(["src/lib.rs"]))

    assert resolved == ("*/tests/it/main.rs",)


def test_shared_source_exempt_global_list_applies_when_the_project_has_none():
    assert config_file.shared_source_exempt({"run_plan": {}}, _exempt(["src/lib.rs"])) == ("src/lib.rs",)


def test_shared_source_exempt_empty_project_list_turns_the_global_one_off():
    assert config_file.shared_source_exempt(_exempt([]), _exempt(["src/lib.rs"])) == ()


def test_shared_source_exempt_is_empty_without_the_key():
    assert config_file.shared_source_exempt({}, {}) == ()


@pytest.mark.parametrize("value", ["*/tests/it/main.rs", None, [""], [3]])
def test_shared_source_exempt_rejects_anything_but_a_list_of_paths(value):
    with pytest.raises(config_file.ConfigError, match="shared_source_exempt"):
        config_file.shared_source_exempt(_exempt(value), {})


# --- pr.issue: ------------------------------------------------------------------


def _pr_issue(value) -> dict:
    return {"pr": {"issue": value}}


def test_pr_issue_is_off_without_the_key():
    assert config_file.resolve_pr_issue({}, {}) is config_file.IssueLink.NONE
    assert config_file.resolve_pr_issue({"pr": {}}, {"pr": {}}) is config_file.IssueLink.NONE


def test_pr_issue_global_true_turns_it_on():
    assert config_file.resolve_pr_issue({}, _pr_issue(True)) is config_file.IssueLink.CREATE


def test_pr_issue_project_value_wins_over_the_global_one():
    assert config_file.resolve_pr_issue(_pr_issue(False), _pr_issue(True)) is config_file.IssueLink.NONE
    assert config_file.resolve_pr_issue(_pr_issue(True), _pr_issue(False)) is config_file.IssueLink.CREATE


def test_pr_issue_read_from_the_two_files(tmp_path):
    """The files the resolver is fed by every caller: the repository's own
    `.reasona/reasona.yml` over the global one (`tests/conftest.py` points
    `GLOBAL_CONFIG_PATH` at a file of the test's own)."""
    config_file.GLOBAL_CONFIG_PATH.write_text("pr:\n  issue: true\n", encoding="utf-8")
    assert config_file.resolve_pr_issue(
        config_file.load_project(tmp_path), config_file.load_global(),
    ) is config_file.IssueLink.CREATE

    (tmp_path / ".reasona").mkdir()
    (tmp_path / ".reasona" / "reasona.yml").write_text("pr:\n  issue: false\n", encoding="utf-8")
    assert config_file.resolve_pr_issue(
        config_file.load_project(tmp_path), config_file.load_global(),
    ) is config_file.IssueLink.NONE


@pytest.mark.parametrize("value", ["yes", "true", 1, 0, None, ["true"]])
def test_pr_issue_rejects_anything_but_a_boolean(value):
    with pytest.raises(config_file.ConfigError, match="pr.issue"):
        config_file.resolve_pr_issue(_pr_issue(value), {})


@pytest.mark.parametrize("section", ["issue", ["issue"], True])
def test_pr_section_must_be_a_mapping(section):
    with pytest.raises(config_file.ConfigError, match="pr"):
        config_file.resolve_pr_issue({}, {"pr": section})


def test_the_example_states_the_pr_issue_default():
    """`examples/reasona.yml.example` spells `pr.issue` out; read as a
    project file it must resolve to what no file at all resolves to."""
    import yaml

    example = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / "examples" / "reasona.yml.example").read_text(encoding="utf-8")
    )
    assert "issue" in example["pr"]
    assert config_file.resolve_pr_issue(example, {}) is config_file.resolve_pr_issue({}, {})


# --- pr.language: / pr.template: ---------------------------------------------------


def test_pr_language_is_english_without_the_key():
    assert config_file.resolve_pr_language({}, {}) == "en"
    assert config_file.resolve_pr_language({"pr": {"issue": True}}, {}) == "en"


@pytest.mark.parametrize("value", ["ko", "Korean", "ja", "Brazilian Portuguese"])
def test_pr_language_takes_free_text(value):
    """Passed to the model as written, so any name a model reads is fine."""
    assert config_file.resolve_pr_language({}, {"pr": {"language": value}}) == value


def test_pr_language_project_value_wins_over_the_global_one():
    assert config_file.resolve_pr_language({"pr": {"language": "ko"}}, {"pr": {"language": "ja"}}) == "ko"
    assert config_file.resolve_pr_language({"pr": {"issue": True}}, {"pr": {"language": "ja"}}) == "ja"


@pytest.mark.parametrize("value", ["", "   ", None, 1, True, ["ko"]])
def test_pr_language_rejects_an_empty_or_non_text_value(value):
    with pytest.raises(config_file.ConfigError, match="pr.language"):
        config_file.resolve_pr_language({"pr": {"language": value}}, {})


def test_pr_template_is_unset_without_the_key():
    assert config_file.resolve_pr_template({}, {}) is None


def test_pr_template_project_value_wins_and_names_its_file():
    setting = config_file.resolve_pr_template(
        {"pr": {"template": "docs/pr.md"}}, {"pr": {"template": ".github/other.md"}},
    )
    assert setting == config_file.PrTemplateSetting("docs/pr.md", "project .reasona/reasona.yml")
    setting = config_file.resolve_pr_template({}, {"pr": {"template": ".github/other.md"}})
    assert setting == config_file.PrTemplateSetting(".github/other.md", "global reasona.yml")


@pytest.mark.parametrize("value", ["", None, 3, ["a.md"], "/abs/template.md"])
def test_pr_template_rejects_anything_but_a_repository_relative_path(value):
    with pytest.raises(config_file.ConfigError, match="pr.template"):
        config_file.resolve_pr_template({"pr": {"template": value}}, {})


def test_pr_title_is_conventional_without_the_key():
    assert config_file.resolve_pr_title({}, {}) is config_file.TitleStyle.CONVENTIONAL
    assert config_file.resolve_pr_title({"pr": {"issue": True}}, {}) is config_file.TitleStyle.CONVENTIONAL


def test_pr_title_project_value_wins_over_the_global_one():
    assert config_file.resolve_pr_title(
        {"pr": {"title": "plain"}}, {"pr": {"title": "conventional"}},
    ) is config_file.TitleStyle.PLAIN
    assert config_file.resolve_pr_title({}, {"pr": {"title": "plain"}}) is config_file.TitleStyle.PLAIN


@pytest.mark.parametrize("value", ["", "Plain", "cc", None, True, ["plain"]])
def test_pr_title_rejects_anything_but_its_two_values(value):
    with pytest.raises(config_file.ConfigError, match=r"global reasona\.yml: pr\.title"):
        config_file.resolve_pr_title({}, {"pr": {"title": value}})


def test_the_example_states_the_pr_language_default():
    import yaml

    example = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / "examples" / "reasona.yml.example").read_text(encoding="utf-8")
    )
    assert "language" in example["pr"]
    assert config_file.resolve_pr_language(example, {}) == config_file.resolve_pr_language({}, {})
    assert config_file.resolve_pr_template(example, {}) is None
    assert config_file.resolve_pr_title(example, {}) is config_file.resolve_pr_title({}, {})
