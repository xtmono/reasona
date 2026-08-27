import pytest

from reasona import model_spec
from reasona.agent.providers import registry
from reasona.model_spec import ModelSpec, ModelSpecError, parse_spec, split_specs


# --- parse_spec: positive ---------------------------------------------------

@pytest.mark.parametrize(
    "raw, expected",
    [
        ("claude", ModelSpec(agent="claude", model="", effort="")),
        ("claude:sonnet", ModelSpec(agent="claude", model="sonnet", effort="")),
        ("claude:sonnet:medium", ModelSpec(agent="claude", model="sonnet", effort="medium")),
        ("claude::medium", ModelSpec(agent="claude", model="", effort="medium")),
        ("ocr", ModelSpec(agent="ocr", model="", effort="")),
        ("ocr:claude-opus-4-6", ModelSpec(agent="ocr", model="claude-opus-4-6", effort="")),
        (
            "omp:opencode-zen/x-preview-f-free:max",
            ModelSpec(agent="omp", model="opencode-zen/x-preview-f-free", effort="max"),
        ),
    ],
)
def test_parse_spec_documented_forms(raw, expected):
    assert parse_spec(raw, role="review") == expected


def test_parse_spec_effort_value_is_never_validated():
    # The tool owns its own effort vocabulary (effort-validation, decided
    # (iii)) -- a value no tool recognizes still parses without complaint.
    assert parse_spec("codex:gpt-5:high,omp", role="review").effort == "high,omp"


# --- parse_spec: negative ---------------------------------------------------

def test_parse_spec_rejects_a_fourth_segment():
    with pytest.raises(ModelSpecError, match="a:b:c:d"):
        parse_spec("a:b:c:d", role="review")


def test_parse_spec_rejects_unknown_agent_naming_the_role():
    with pytest.raises(ModelSpecError, match="review") as exc_info:
        parse_spec("gpt5", role="review")
    assert "gpt5" in str(exc_info.value)


def test_parse_spec_rejects_internal_with_its_own_message():
    with pytest.raises(ModelSpecError, match="internal") as exc_info:
        parse_spec("internal", role="dev")
    message = str(exc_info.value)
    assert "unknown" not in message.lower()
    assert "dev" in message


@pytest.mark.parametrize("raw", ["cursor:claude-opus-4-6:high", "cursor::high"])
def test_parse_spec_rejects_effort_on_agent_with_no_effort_parameter(raw):
    agent = raw.split(":")[0]
    with pytest.raises(ModelSpecError, match="review") as exc_info:
        parse_spec(raw, role="review")
    assert agent in str(exc_info.value)


@pytest.mark.parametrize("raw", ["ocr", "ocr:claude-opus-4-6"])
def test_parse_spec_bare_effortless_agent_passes(raw):
    parse_spec(raw, role="review")  # must not raise


def test_parse_spec_rejects_a_comma_bearing_list_element_as_malformed():
    # config_file.model_specs_for never splits inside a YAML list element
    # (config-list-form, decided (i)) -- this is the other half of that
    # contract: the un-split element must be a malformed spec, not a
    # quietly-tolerated one, when it reaches parse_spec.
    with pytest.raises(ModelSpecError):
        parse_spec("b,c", role="review")


# --- split_specs -------------------------------------------------------------

def test_split_specs_two_reviewers():
    assert split_specs("claude:opus:high,ocr") == ["claude:opus:high", "ocr"]


def test_split_specs_single_spec():
    assert split_specs("claude:opus:high") == ["claude:opus:high"]


def test_split_specs_tolerates_whitespace_around_comma():
    assert split_specs("claude:opus:high ,  ocr") == ["claude:opus:high", "ocr"]


def test_split_specs_empty_string_yields_empty_list():
    assert split_specs("") == []


def test_split_specs_bare_comma_yields_empty_list():
    assert split_specs(",") == []


def test_split_specs_does_not_split_inside_a_spec():
    # The incident string: exactly one comma in the whole string, between
    # two whole specs -- not a fourth segment inside the first.
    raw = "codex:gpt-5.6-sol:high,omp:opencode-zen/x-preview-f-free:max"
    assert split_specs(raw) == [
        "codex:gpt-5.6-sol:high",
        "omp:opencode-zen/x-preview-f-free:max",
    ]


# --- has-effort table, pinned against the real providers --------------------

def test_has_effort_table_covers_every_known_agent():
    assert set(model_spec.HAS_EFFORT) == model_spec.AGENT_NAMES


def test_has_effort_table_covers_every_registered_provider():
    assert set(registry.names()) == model_spec.AGENT_NAMES


@pytest.mark.parametrize("name", sorted(model_spec.AGENT_NAMES))
def test_has_effort_table_agrees_with_the_providers_actual_argv(name):
    provider = registry.get(name)
    cmd = provider.build_command(binary=name, prompt="x", model="", effort="EFFORT-SENTINEL")
    effort_reached_argv = any("EFFORT-SENTINEL" in arg for arg in cmd)
    assert effort_reached_argv == model_spec.HAS_EFFORT[name]
