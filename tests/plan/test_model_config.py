import inspect

import pytest

from reasona import model_spec
from reasona.plan.model_config import independence_warning, resolve, resolve_all, resolve_review_list


INCIDENT_STRING = "codex:gpt-5.6-sol:high,omp:opencode-zen/x-preview-f-free:max"


def test_no_flag_no_env_no_config_falls_to_the_default(tmp_path):
    r = resolve("dev", env={}, project_cfg={}, global_cfg={})
    assert r == r.__class__(role="dev", model="opus", adapter="claude", effort="high", source="default")


def test_a_flag_wins_over_everything_else():
    r = resolve("dev", flag="codex:gpt-5:high", env={"REASONA_PLAN_DEV_MODEL": "kilo:x:low"}, project_cfg={}, global_cfg={})
    assert r.source == "flag"
    assert (r.model, r.adapter, r.effort) == ("gpt-5", "codex", "high")


def test_a_bare_model_name_flag_is_rejected_as_an_unknown_agent():
    with pytest.raises(model_spec.ModelSpecError):
        resolve("review", flag="sonnet", env={}, project_cfg={}, global_cfg={})


def test_a_bare_agent_flag_keeps_the_role_default_effort_and_empty_model():
    r = resolve("review", flag="claude", env={}, project_cfg={}, global_cfg={})
    assert (r.model, r.adapter, r.effort) == ("", "claude", "high")


def test_an_empty_model_segment_keeps_model_empty_while_setting_effort():
    r = resolve("dev", flag="claude::medium", env={}, project_cfg={}, global_cfg={})
    assert r.model == ""
    assert r.adapter == "claude"
    assert r.effort == "medium"


def test_env_var_wins_over_config_file():
    r = resolve("dev", env={"REASONA_PLAN_DEV_MODEL": "codex:o1:max"},
                project_cfg={"plan-models": {"dev": "kilo:x:low"}}, global_cfg={})
    assert r.source == "env:REASONA_PLAN_DEV_MODEL"


def test_project_config_wins_over_global_config():
    r = resolve("dev", env={}, project_cfg={"plan-models": {"dev": "codex:o1:max"}},
                global_cfg={"plan-models": {"dev": "kilo:x:low"}})
    assert r.source == "config:project:dev"


def test_final_audit_does_not_inherit_devs_flag():
    dev = resolve("dev", flag="codex:o1:max", env={}, project_cfg={}, global_cfg={})
    final_audit = resolve("final_audit", env={}, project_cfg={}, global_cfg={})
    assert dev.adapter == "codex"
    assert final_audit.adapter == "claude"  # its own default, unaffected by dev's flag


def test_review_flags_list_produces_one_resolved_model_per_flag():
    rs = resolve_review_list(["claude:opus:high", "codex:gpt-5.6-sol"], env={}, project_cfg={}, global_cfg={})
    assert len(rs) == 2
    assert rs[0].adapter == "claude"
    assert rs[1].adapter == "codex"


def test_no_review_flags_falls_back_to_one_default_reviewer():
    rs = resolve_review_list(None, env={}, project_cfg={}, global_cfg={})
    assert len(rs) == 1
    assert rs[0].source == "default"


def test_a_review_flag_overrides_the_env_var_list_entirely_not_merged():
    rs = resolve_review_list(
        ["codex:gpt-5.6-sol"], env={"REASONA_PLAN_REVIEW_MODEL": "claude:opus:high,codex:gpt-5.6-sol"}, project_cfg={}, global_cfg={},
    )
    assert len(rs) == 1
    assert rs[0].adapter == "codex"


def test_review_env_var_is_comma_split_into_multiple_reviewers():
    rs = resolve_review_list(None, env={"REASONA_PLAN_REVIEW_MODEL": "claude:opus:high,codex:gpt-5.6-sol"}, project_cfg={}, global_cfg={})
    assert len(rs) == 2
    assert [r.adapter for r in rs] == ["claude", "codex"]


def test_a_single_review_flag_containing_a_comma_is_split_into_two_reviewers():
    rs = resolve_review_list(["claude:opus:high,codex:gpt-5.6-sol"], env={}, project_cfg={}, global_cfg={})
    assert len(rs) == 2
    assert [r.adapter for r in rs] == ["claude", "codex"]
    for r in rs:
        assert "," not in r.model
        assert "," not in r.effort


def test_one_of_several_review_flags_containing_a_comma_is_split_alongside_the_rest():
    rs = resolve_review_list(
        ["claude:opus:high", "codex:gpt-5.6-sol,omp:x"], env={}, project_cfg={}, global_cfg={},
    )
    assert len(rs) == 3
    assert [r.adapter for r in rs] == ["claude", "codex", "omp"]
    for r in rs:
        assert "," not in r.model
        assert "," not in r.effort


def test_all_same_vendor_produces_a_warning_not_a_failure():
    dev = resolve("dev", env={}, project_cfg={}, global_cfg={})
    reviewers = resolve_review_list(None, env={}, project_cfg={}, global_cfg={})
    final_audit = resolve("final_audit", env={}, project_cfg={}, global_cfg={})
    w = independence_warning(dev, reviewers, final_audit)
    assert w is not None
    assert "claude" in w


def test_a_cross_vendor_reviewer_clears_the_warning():
    dev = resolve("dev", env={}, project_cfg={}, global_cfg={})
    reviewers = resolve_review_list(["codex:gpt-5.6-sol"], env={}, project_cfg={}, global_cfg={})
    final_audit = resolve("final_audit", env={}, project_cfg={}, global_cfg={})
    assert independence_warning(dev, reviewers, final_audit) is None


def test_resolve_all_is_filesystem_free_when_load_config_files_is_false(tmp_path):
    res = resolve_all(load_config_files=False, workdir=tmp_path / "does-not-exist")
    assert res["dev"].source == "default"
    assert len(res["warnings"]) == 1


# -- the incident string: env var, config-file string, config-file YAML
# list, and repeated flags must all resolve to the identical two reviewers.

def _assert_incident_result(rs):
    assert len(rs) == 2
    assert (rs[0].adapter, rs[0].model, rs[0].effort) == ("codex", "gpt-5.6-sol", "high")
    assert (rs[1].adapter, rs[1].model, rs[1].effort) == ("omp", "opencode-zen/x-preview-f-free", "max")
    for r in rs:
        assert "," not in r.effort


def test_incident_string_from_env_var_resolves_to_two_reviewers_with_no_comma_in_effort():
    rs = resolve_review_list(None, env={"REASONA_PLAN_REVIEW_MODEL": INCIDENT_STRING}, project_cfg={}, global_cfg={})
    _assert_incident_result(rs)


def test_incident_string_from_project_config_string_resolves_identically():
    rs = resolve_review_list(
        None, env={}, project_cfg={"plan-models": {"review": INCIDENT_STRING}}, global_cfg={},
    )
    _assert_incident_result(rs)


def test_incident_string_from_project_config_yaml_list_resolves_identically():
    rs = resolve_review_list(
        None,
        env={},
        project_cfg={"plan-models": {"review": ["codex:gpt-5.6-sol:high", "omp:opencode-zen/x-preview-f-free:max"]}},
        global_cfg={},
    )
    _assert_incident_result(rs)


def test_incident_string_from_repeated_flags_resolves_identically():
    rs = resolve_review_list(
        ["codex:gpt-5.6-sol:high", "omp:opencode-zen/x-preview-f-free:max"], env={}, project_cfg={}, global_cfg={},
    )
    _assert_incident_result(rs)


def test_project_config_review_list_wins_over_global_config_review_list():
    rs = resolve_review_list(
        None,
        env={},
        project_cfg={"plan-models": {"review": "codex:gpt-5.6-sol"}},
        global_cfg={"plan-models": {"review": "kilo:x"}},
    )
    assert len(rs) == 1
    assert rs[0].source == "config:project:review"
    assert rs[0].adapter == "codex"


def test_config_review_list_only_used_when_no_flags_and_no_env_var():
    rs = resolve_review_list(
        ["claude:opus:high"],
        env={},
        project_cfg={"plan-models": {"review": "codex:gpt-5.6-sol"}},
        global_cfg={},
    )
    assert len(rs) == 1
    assert rs[0].adapter == "claude"


def test_bare_codex_resolves_to_the_codex_agent_with_defaulted_model_and_effort():
    r = resolve("review", flag="codex", env={}, project_cfg={}, global_cfg={})
    assert r.adapter == "codex"
    assert r.model == ""
    assert r.effort == "high"  # review role's own default effort


def test_claude_with_empty_model_keeps_the_model_empty():
    r = resolve("dev", flag="claude::medium", env={}, project_cfg={}, global_cfg={})
    assert r.model == ""


# -- negative path

def test_a_four_segment_spec_is_rejected_not_truncated():
    with pytest.raises(model_spec.ModelSpecError, match=r"from flag"):
        resolve("dev", flag="claude:opus:high:extra", env={}, project_cfg={}, global_cfg={})


def test_an_unknown_agent_is_rejected():
    with pytest.raises(model_spec.ModelSpecError, match=r"from flag"):
        resolve("dev", flag="notareralagent:opus:high", env={}, project_cfg={}, global_cfg={})


def test_a_non_string_non_list_config_value_is_rejected_not_read_as_absent():
    with pytest.raises(model_spec.ModelSpecError):
        resolve_review_list(None, env={}, project_cfg={"plan-models": {"review": 5}}, global_cfg={})


def test_a_non_string_non_list_project_config_value_names_the_project_config_layer():
    with pytest.raises(model_spec.ModelSpecError, match=r"from config:project:review"):
        resolve_review_list(None, env={}, project_cfg={"plan-models": {"review": 5}}, global_cfg={})


def test_a_non_string_non_list_global_config_value_names_the_global_config_layer():
    with pytest.raises(model_spec.ModelSpecError, match=r"from config:global:review"):
        resolve_review_list(None, env={}, project_cfg={}, global_cfg={"plan-models": {"review": 5}})


def test_a_comma_in_dev_is_rejected_with_the_role_named():
    with pytest.raises(model_spec.ModelSpecError, match="dev"):
        resolve("dev", flag="claude:opus:high,extra", env={}, project_cfg={}, global_cfg={})


def test_a_comma_in_final_audit_is_rejected_with_the_role_named():
    with pytest.raises(model_spec.ModelSpecError, match="final_audit"):
        resolve("final_audit", flag="claude:opus:high,extra", env={}, project_cfg={}, global_cfg={})


# -- rejection messages name which layer produced the raw spec, for every
# layer (flag / env var / project config / global config), so an operator
# reading the error knows which file or flag to fix.

def test_a_rejected_flag_spec_names_the_flag_layer():
    with pytest.raises(model_spec.ModelSpecError, match=r"from flag"):
        resolve("dev", flag="kilo:x:high:extra", env={}, project_cfg={}, global_cfg={})


def test_a_rejected_env_var_spec_names_the_env_layer():
    with pytest.raises(model_spec.ModelSpecError, match=r"from env:REASONA_PLAN_DEV_MODEL"):
        resolve("dev", env={"REASONA_PLAN_DEV_MODEL": "kilo:x:high:extra"}, project_cfg={}, global_cfg={})


def test_a_rejected_project_config_spec_names_the_project_config_layer():
    with pytest.raises(model_spec.ModelSpecError, match=r"from config:project:dev"):
        resolve("dev", env={}, project_cfg={"plan-models": {"dev": "kilo:x:high:extra"}}, global_cfg={})


def test_a_rejected_global_config_spec_names_the_global_config_layer():
    with pytest.raises(model_spec.ModelSpecError, match=r"from config:global:dev"):
        resolve("dev", env={}, project_cfg={}, global_cfg={"plan-models": {"dev": "kilo:x:high:extra"}})


def test_a_rejected_review_project_config_list_spec_names_the_project_config_layer():
    with pytest.raises(model_spec.ModelSpecError, match=r"from config:project:review"):
        resolve_review_list(None, env={}, project_cfg={"plan-models": {"review": "kilo:x:high:extra"}}, global_cfg={})


def test_a_rejected_review_global_config_list_spec_names_the_global_config_layer():
    with pytest.raises(model_spec.ModelSpecError, match=r"from config:global:review"):
        resolve_review_list(None, env={}, project_cfg={}, global_cfg={"plan-models": {"review": "kilo:x:high:extra"}})


def test_a_comma_only_env_var_falls_through_to_the_default_reviewer_instead_of_an_empty_list():
    rs = resolve_review_list(None, env={"REASONA_PLAN_REVIEW_MODEL": ","}, project_cfg={}, global_cfg={})
    assert len(rs) == 1
    assert rs[0].source == "default"


def test_a_single_empty_string_review_flag_falls_through_instead_of_returning_an_empty_list():
    rs = resolve_review_list([""], env={}, project_cfg={}, global_cfg={})
    assert len(rs) == 1
    assert rs[0].source == "default"


def test_a_single_comma_only_review_flag_falls_through_instead_of_returning_an_empty_list():
    rs = resolve_review_list([","], env={}, project_cfg={}, global_cfg={})
    assert len(rs) == 1
    assert rs[0].source == "default"


def test_split_composite_is_no_longer_present_in_the_module():
    import reasona.plan.model_config as mod

    assert not hasattr(mod, "_split_composite")
    assert "_split_composite" not in inspect.getsource(mod)
