from dataclasses import replace

from reasona import recurrence_judge
from reasona.finding_adapter import Disposition, Finding, Severity


def _mf(path="a.rs", symbol="parse", contract="the rule") -> Finding:
    return Finding(
        disposition=Disposition.MUST_FIX, severity=Severity.HIGH,
        path=path, line=10, symbol=symbol,
        contract=contract, scenario="when x", fix="do y",
    )


def test_candidates_leave_out_exact_repeats():
    """An identical key is already a recurrence; only a changed key needs
    the judge."""
    prior = _mf()
    reworded = replace(prior, contract="the rule, reworded")

    assert recurrence_judge.candidates({prior.key()}, [prior, reworded]) == [reworded]


def test_candidates_are_empty_when_every_finding_repeats():
    assert recurrence_judge.candidates({_mf().key()}, [_mf()]) == []


def test_prompt_numbers_both_lists_and_carries_each_finding():
    prior, current = _mf(contract="한글 계약 문장"), _mf(path="b.rs", symbol=None, contract="other")

    text = recurrence_judge.judge_prompt([prior], [current])

    assert "[P1] a.rs::parse line 10 HIGH" in text
    assert "contract: 한글 계약 문장" in text
    assert "[C1] b.rs line 10 HIGH" in text
    assert text.index("[P1]") < text.index("[C1]")


def test_prompt_caps_a_long_field():
    long = _mf(contract="x" * (recurrence_judge.FIELD_CAP + 50))

    text = recurrence_judge.judge_prompt([long], [_mf()])

    assert "x" * recurrence_judge.FIELD_CAP + "…" in text
    assert "x" * (recurrence_judge.FIELD_CAP + 1) not in text


def test_parse_maps_current_keys_to_previous_keys():
    p1, p2 = _mf(path="a.rs"), _mf(path="b.rs")
    c1, c2 = _mf(path="a.rs", contract="again"), _mf(path="c.rs")
    text = '[{"id": "C1", "same_as": ["P1"]}, {"id": "C2", "same_as": []}]'

    assert recurrence_judge.parse_restated(text, [p1, p2], [c1, c2]) == {c1.key(): (p1.key(),)}


def test_parse_reads_an_answer_inside_a_code_fence():
    p, c = _mf(), _mf(contract="again")
    text = 'Here it is:\n```json\n[{"id": "C1", "same_as": ["P1"]}]\n```\n'

    assert recurrence_judge.parse_restated(text, [p], [c]) == {c.key(): (p.key(),)}


def test_parse_ignores_ids_that_name_nothing():
    """A model can invent an id; it must never map onto a real finding."""
    p, c = _mf(), _mf(contract="again")
    text = '[{"id": "C9", "same_as": ["P1"]}, {"id": "C1", "same_as": ["P7", "X", "P0"]}]'

    assert recurrence_judge.parse_restated(text, [p], [c]) == {}


def test_parse_returns_none_when_the_answer_cannot_be_read():
    p, c = _mf(), _mf(contract="again")

    for text in ("", "no json here", "[{broken", '{"id": "C1"}', '["C1"]', '[{"id": "C1", "same_as": "P1"}]'):
        assert recurrence_judge.parse_restated(text, [p], [c]) is None, text


def test_parse_reads_the_array_after_prose_that_has_brackets():
    p, c = _mf(), _mf(contract="again")
    text = 'C1 matches [P1] closely.\n[{"id": "C1", "same_as": ["P1"]}]\nDone [ok].'

    assert recurrence_judge.parse_restated(text, [p], [c]) == {c.key(): (p.key(),)}
