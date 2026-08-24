from reasona.agent import budget


def test_turn_budget_matches_the_preserved_effort_times_large_scope_values():
    # effort_base_turns[e] * scope_multipliers["large"] (2.0), the values
    # this project's dispatch already produced by always declaring
    # `scope: large` -- see budget.py's own module docstring.
    assert budget.turn_budget("low") == 30
    assert budget.turn_budget("normal") == 50
    assert budget.turn_budget("medium") == 60
    assert budget.turn_budget("high") == 100
    assert budget.turn_budget("max") == 200


def test_turn_budget_falls_back_to_normal_for_an_unknown_effort_string():
    assert budget.turn_budget("not-a-real-effort") == budget.TURN_BUDGET["normal"]


def test_turn_budget_never_returns_zero_or_negative():
    for effort in list(budget.TURN_BUDGET) + ["typo", ""]:
        assert budget.turn_budget(effort) > 0
