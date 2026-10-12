import pytest

from reasona.model_config import (
    resolve,
    resolve_all,
    resolve_review_list,
    resolve_spec_list,
)
from reasona.model_spec import ModelSpecError


def test_default_when_nothing_set():
    r = resolve("dev", env={})
    assert r.model == "sonnet"
    assert r.adapter == "claude"
    assert r.effort == "high"
    assert r.source == "default"


def test_bare_agent_resolves_with_empty_model_not_as_a_model_override():
    # The incident this whole plan closes: a bare word used to be misread
    # as a MODEL override for the default claude adapter. Under the shared
    # grammar it names the AGENT, with the model left empty.
    r = resolve("dev", flag="codex")
    assert r.adapter == "codex"
    assert r.model == ""
    assert r.effort == "high"  # backfilled from dev's own default


def test_empty_model_segment_is_never_backfilled():
    r = resolve("dev", flag="claude::medium")
    assert r.adapter == "claude"
    assert r.model == ""  # deliberately empty -- the operator's own choice, not "unset"
    assert r.effort == "medium"


def test_env_var_composite_overrides_agent_and_effort_too():
    r = resolve("dev", env={"REASONA_DEV_DEV_MODEL": "codex:o1:max"})
    assert r.model == "o1"
    assert r.adapter == "codex"
    assert r.effort == "max"


def test_flag_overrides_env_var():
    r = resolve("dev", flag="claude:haiku", env={"REASONA_DEV_DEV_MODEL": "opus"})
    assert r.model == "haiku"
    assert r.source == "flag"


def test_recheck_resolves_via_its_own_default_never_reviews():
    # SKILL.md: no cross-role fallback anywhere -- recheck's default is its
    # OWN claude:sonnet:high, independent of whatever review resolved to.
    resolve("review", env={"REASONA_DEV_REVIEW_MODEL": "claude:custom-opus:max"})
    recheck = resolve("recheck", env={})
    assert recheck.model == "sonnet"
    assert recheck.adapter == "claude"
    assert recheck.effort == "high"
    assert recheck.source == "default"


def test_recheck_own_env_var_wins_over_its_own_default():
    recheck = resolve("recheck", env={"REASONA_DEV_RECHECK_MODEL": "claude:sonnet-light"})
    assert recheck.model == "sonnet-light"
    assert recheck.source == "env:REASONA_DEV_RECHECK_MODEL"


def test_bugbot_does_not_consult_compliances_env_var():
    # SKILL.md: "no cross-role fallback anywhere in this table" -- a
    # COMPLIANCE_MODEL env var must never leak into bugbot's resolution.
    bugbot = resolve("bugbot", env={"REASONA_DEV_COMPLIANCE_MODEL": "claude:sonnet-strict"})
    assert bugbot.model == "opus"  # bugbot's OWN default, untouched
    assert bugbot.source == "default"


def test_bugbot_does_not_inherit_compliances_own_flag_either():
    compliance = resolve("compliance", flag="claude:whatever-compliance-flag-picked", env={})
    assert compliance.source == "flag"  # compliance itself resolved via its flag
    bugbot = resolve("bugbot", env={})  # no REASONA_DEV_COMPLIANCE_MODEL set
    assert bugbot.model == "opus"  # bugbot's OWN default, not compliance's flag value
    assert bugbot.adapter == "claude"
    assert bugbot.source == "default"


def test_bugbot_own_env_var_wins_over_its_own_default():
    bugbot = resolve("bugbot", env={"REASONA_DEV_BUGBOT_MODEL": "codex:deepseek-v4-pro"})
    assert bugbot.model == "deepseek-v4-pro"
    assert bugbot.adapter == "codex"
    assert bugbot.source == "env:REASONA_DEV_BUGBOT_MODEL"


def test_bugbot_final_default_when_nothing_resolved():
    bugbot = resolve("bugbot", env={})
    assert bugbot.model == "opus"
    assert bugbot.adapter == "claude"
    assert bugbot.source == "default"


def test_final_audit_does_not_consult_compliances_env_var():
    fa = resolve("final_audit", env={})  # its own default
    assert fa.model == "opus"
    assert fa.source == "default"

    fa2 = resolve("final_audit", env={"REASONA_DEV_COMPLIANCE_MODEL": "claude:sonnet-v3"})
    assert fa2.model == "opus"  # unaffected -- final_audit has no cross-role fallback
    assert fa2.source == "default"


def test_dev_escalation_resolves_like_any_other_role():
    r = resolve("dev_escalation", env={})
    assert r.model == "opus"
    assert r.adapter == "claude"
    assert r.effort == "high"
    assert r.source == "default"

    r2 = resolve("dev_escalation", env={"REASONA_DEV_DEV_ESCALATION_MODEL": "codex:o1:max"})
    assert r2.model == "o1"
    assert r2.adapter == "codex"
    assert r2.effort == "max"


def test_resolved_model_has_no_ocr_attribute():
    r = resolve("dev", env={})
    assert not hasattr(r, "ocr")


# -- negative path: rejected specs -------------------------------------


def test_four_segment_spec_rejected_with_layer_named():
    with pytest.raises(ModelSpecError, match=r"from flag"):
        resolve("dev", flag="claude:sonnet:high:extra")


def test_unknown_agent_rejected():
    with pytest.raises(ModelSpecError, match=r"unknown agent"):
        resolve("dev", flag="frobnicate")


@pytest.mark.parametrize("role", ["dev", "compliance", "dev_escalation", "final_audit"])
def test_comma_in_single_value_role_rejected_with_role_named(role):
    with pytest.raises(ModelSpecError, match=role):
        resolve(role, flag="claude:opus:high,codex:o1:max")


def test_effort_segment_on_ocr_resolves_since_ocr_grew_its_own_flag():
    # `ocr review --effort` exists as of ocr v1.10.2; the spec grammar
    # rejected the segment while HAS_EFFORT said otherwise.
    r = resolve("dev", flag="ocr::high")
    assert r.adapter == "ocr"
    assert r.model == ""
    assert r.effort == "high"


def test_effort_segment_on_cursor_resolves_since_cursor_takes_it_as_a_model_suffix():
    # `cursor-agent` has no dedicated effort flag -- the value is appended to
    # `--model` instead (`agent/providers/cursor.py`) -- but the spec
    # grammar still accepts it, same as any other agent's effort segment.
    r = resolve("dev", flag="cursor::max")
    assert r.adapter == "cursor"
    assert r.effort == "max"


# -- review/recheck list resolution --------------------------------------


def test_resolve_all_resolves_every_role_independently():
    resolved = resolve_all(load_config_files=False, env={"REASONA_DEV_COMPLIANCE_MODEL": "claude:sonnet-v2"})
    assert resolved["compliance"].model == "sonnet-v2"
    assert resolved["bugbot"].model == "opus"
    assert resolved["final_audit"].model == "opus"
    assert resolved["recheck"].model == "sonnet"
    assert "dev_escalation" in resolved


def test_resolve_all_flags_take_priority_everywhere():
    resolved = resolve_all(load_config_files=False, flags={"dev": "claude:haiku", "bugbot": "codex:custom"}, env={})
    assert resolved["dev"].model == "haiku"
    assert resolved["bugbot"].model == "custom"
    assert resolved["bugbot"].source == "flag"
    assert resolved["dev"].source == "flag"


def test_resolve_all_no_review_ocr_requested_key():
    resolved = resolve_all(load_config_files=False, env={})
    assert "review_ocr_requested" not in resolved


def test_resolve_all_without_review_flags_has_one_reviewer():
    resolved = resolve_all(load_config_files=False, env={})
    assert len(resolved["review_all"]) == 1
    assert resolved["review_all"][0] is resolved["review"]


def test_resolve_all_without_recheck_flags_has_one_recheck():
    resolved = resolve_all(load_config_files=False, env={})
    assert len(resolved["recheck_all"]) == 1
    assert resolved["recheck_all"][0] is resolved["recheck"]


def test_bare_codex_review_flag_resolves_to_codex_agent_empty_model():
    resolved = resolve_all(load_config_files=False, env={}, review_flags=["codex"])
    assert len(resolved["review_all"]) == 1
    only = resolved["review_all"][0]
    assert only.adapter == "codex"
    assert only.model == ""


def test_two_reviewer_flags_resolve_to_claude_and_codex():
    resolved = resolve_all(
        load_config_files=False, env={},
        review_flags=["claude:opus:high", "codex:gpt-5.6-sol:max"],
    )
    assert [r.adapter for r in resolved["review_all"]] == ["claude", "codex"]
    assert [r.model for r in resolved["review_all"]] == ["opus", "gpt-5.6-sol"]
    assert resolved["review"] is resolved["review_all"][0]  # first stays the single-value representative


def test_review_flag_with_trailing_ocr_resolves_to_two_reviewers_second_is_ocr():
    resolved = resolve_all(
        load_config_files=False, env={},
        review_flags=["claude:opus:high,ocr"],
    )
    assert len(resolved["review_all"]) == 2
    assert resolved["review_all"][1].adapter == "ocr"
    assert resolved["review_all"][1].model == ""


def test_recheck_flag_with_trailing_ocr_resolves_to_two_specs_and_appears_as_recheck_all():
    resolved = resolve_all(
        load_config_files=False, env={},
        flags={"recheck": "claude:sonnet:high,ocr"},
    )
    assert len(resolved["recheck_all"]) == 2
    assert resolved["recheck_all"][0].adapter == "claude"
    assert resolved["recheck_all"][1].adapter == "ocr"
    assert resolved["recheck"] is resolved["recheck_all"][0]


def test_same_review_list_from_repeated_flag_env_var_config_string_and_config_list():
    expected = [("claude", "opus"), ("codex", "gpt-5.6-sol")]

    via_flags = resolve_review_list(["claude:opus:high", "codex:gpt-5.6-sol:max"], env={})
    via_env = resolve_review_list(
        None, env={"REASONA_DEV_REVIEW_MODEL": "claude:opus:high,codex:gpt-5.6-sol:max"}
    )
    via_config_string = resolve_review_list(
        None, env={},
        project_cfg={"dev-models": {"review": "claude:opus:high,codex:gpt-5.6-sol:max"}},
    )
    via_config_list = resolve_review_list(
        None, env={},
        project_cfg={"dev-models": {"review": ["claude:opus:high", "codex:gpt-5.6-sol:max"]}},
    )

    for reviewers in (via_flags, via_env, via_config_string, via_config_list):
        assert [(r.adapter, r.model) for r in reviewers] == expected


def test_review_priority_chain_unchanged_flag_beats_env_beats_project_beats_global_beats_default():
    common = {
        "flags": ["claude:haiku"],
        "env": {"REASONA_DEV_REVIEW_MODEL": "codex:o1"},
        "project_cfg": {"dev-models": {"review": "agy:agy-model"}},
        "global_cfg": {"dev-models": {"review": "opencode:oc-model"}},
    }
    assert resolve_spec_list("review", **common)[0].adapter == "claude"

    no_flag = dict(common, flags=None)
    assert resolve_spec_list("review", **no_flag)[0].adapter == "codex"

    no_flag_no_env = dict(no_flag, env={})
    assert resolve_spec_list("review", **no_flag_no_env)[0].adapter == "agy"

    global_only = dict(no_flag_no_env, project_cfg={})
    assert resolve_spec_list("review", **global_only)[0].adapter == "opencode"

    nothing = dict(global_only, global_cfg={})
    default_review = resolve_spec_list("review", **nothing)[0]
    assert default_review.adapter == "claude"
    assert default_review.source == "default"


def test_resolve_review_list_no_flags_falls_back_to_single_chain():
    reviewers = resolve_review_list(None, env={"REASONA_DEV_REVIEW_MODEL": "claude:opus"})
    assert len(reviewers) == 1
    assert reviewers[0].model == "opus"
    assert reviewers[0].source == "env:REASONA_DEV_REVIEW_MODEL"


def test_config_file_review_list_returns_every_entry_not_just_one():
    # The bug this PR fixes: the config-file branch used to collapse to one
    # element regardless of what the file said.
    resolved = resolve_review_list(
        None, env={},
        project_cfg={"dev-models": {"review": ["claude:opus:high", "codex:o1:max", "ocr"]}},
    )
    assert len(resolved) == 3
    assert [r.adapter for r in resolved] == ["claude", "codex", "ocr"]


# -- bugbot list resolution; compliance stays a single value ---------------

_TWO_BUGBOTS = "codex:gpt-6.1-sol:xhigh,claude:opus:high"


@pytest.mark.parametrize("layer", [
    {"flags": {"bugbot": _TWO_BUGBOTS}},
    {"env": {"REASONA_DEV_BUGBOT_MODEL": _TWO_BUGBOTS}},
])
def test_a_bugbot_list_resolves_from_its_flag_and_its_env_var(layer):
    resolved = resolve_all(load_config_files=False, **{"env": {}, **layer})

    assert [(b.adapter, b.model, b.effort) for b in resolved["bugbot_all"]] == [
        ("codex", "gpt-6.1-sol", "xhigh"), ("claude", "opus", "high"),
    ]
    assert resolved["bugbot"] is resolved["bugbot_all"][0]


@pytest.mark.parametrize("value", [_TWO_BUGBOTS, ["codex:gpt-6.1-sol:xhigh", "claude:opus:high"]])
def test_a_bugbot_list_resolves_from_the_config_file(tmp_path, monkeypatch, value):
    import yaml

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / ".reasona").mkdir()
    (tmp_path / ".reasona" / "reasona.yaml").write_text(yaml.safe_dump({"dev-models": {"bugbot": value}}))

    resolved = resolve_all(workdir=tmp_path, env={})

    assert [b.adapter for b in resolved["bugbot_all"]] == ["codex", "claude"]
    assert {b.source for b in resolved["bugbot_all"]} == {"config:project:bugbot"}


def test_no_bugbot_setting_is_one_bugbot_on_its_own_default():
    resolved = resolve_all(load_config_files=False, env={})

    assert resolved["bugbot_all"] == [resolved["bugbot"]]
    assert (resolved["bugbot"].adapter, resolved["bugbot"].model, resolved["bugbot"].source) == (
        "claude", "opus", "default",
    )


def test_a_bugbot_list_leaves_compliance_on_its_own_single_value():
    resolved = resolve_all(
        load_config_files=False, flags={"bugbot": _TWO_BUGBOTS},
        env={"REASONA_DEV_COMPLIANCE_MODEL": "claude:haiku:low"},
    )

    assert len(resolved["bugbot_all"]) == 2
    assert (resolved["compliance"].model, resolved["compliance"].source) == (
        "haiku", "env:REASONA_DEV_COMPLIANCE_MODEL",
    )
    assert "compliance_all" not in resolved


@pytest.mark.parametrize("layer", [
    {"flags": {"compliance": _TWO_BUGBOTS}},
    {"env": {"REASONA_DEV_COMPLIANCE_MODEL": _TWO_BUGBOTS}},
])
def test_a_compliance_list_is_rejected_naming_the_roles_that_take_one(layer):
    with pytest.raises(ModelSpecError, match=r"compliance.*'review'/'recheck'/'bugbot'"):
        resolve_all(load_config_files=False, **{"env": {}, **layer})
