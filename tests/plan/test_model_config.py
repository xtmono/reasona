from reasona.plan.model_config import independence_warning, resolve, resolve_all, resolve_review_list


def test_no_flag_no_env_no_config_falls_to_the_default(tmp_path):
    r = resolve("dev", env={}, project_cfg={}, global_cfg={})
    assert r == r.__class__(role="dev", model="opus", adapter="claude", effort="high", source="default")


def test_a_flag_wins_over_everything_else():
    r = resolve("dev", flag="codex:gpt-5:high", env={"REASONA_PLAN_DEV_MODEL": "kilo:x:low"}, project_cfg={}, global_cfg={})
    assert r.source == "flag"
    assert (r.model, r.adapter, r.effort) == ("gpt-5", "codex", "high")


def test_a_bare_model_name_flag_keeps_the_role_default_adapter_and_effort():
    r = resolve("review", flag="sonnet", env={}, project_cfg={}, global_cfg={})
    assert (r.model, r.adapter, r.effort) == ("sonnet", "claude", "high")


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
        ["codex:gpt-5.6-sol"], env={"REASONA_PLAN_REVIEW_MODEL": "kilo:a,kilo:b"}, project_cfg={}, global_cfg={},
    )
    assert len(rs) == 1
    assert rs[0].adapter == "codex"


def test_review_env_var_is_comma_split_into_multiple_reviewers():
    rs = resolve_review_list(None, env={"REASONA_PLAN_REVIEW_MODEL": "claude:opus:high,codex:gpt-5.6-sol"}, project_cfg={}, global_cfg={})
    assert len(rs) == 2
    assert [r.adapter for r in rs] == ["claude", "codex"]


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
