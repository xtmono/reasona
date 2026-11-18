import os

import pytest

from reasona import console, env_section

#: Every name these tests touch; registered with `monkeypatch` so what
#: `apply()` writes into `os.environ` is undone after each test.
_NAMES = ("REASONA_LIVE_TOKEN", "REASONA_LIVE_KEY", "REASONA_LIVE_SHELL")


@pytest.fixture(autouse=True)
def _names(monkeypatch):
    for name in _NAMES:
        # setenv first: a name absent at the start is then removed again
        # at the end, not left behind by `apply()`.
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setenv("REASONA_LIVE_SHELL", "from-shell")


def _checkout(tmp_path, text):
    checkout = tmp_path / "checkout"
    (checkout / ".reasona").mkdir(parents=True, exist_ok=True)
    (checkout / ".reasona" / "reasona.yml").write_text(text)
    return checkout


def _child():
    return env_section.child(dict(os.environ))


def test_apply_sets_the_section_in_the_process(tmp_path):
    env_section.apply(_checkout(tmp_path, "env:\n  REASONA_LIVE_TOKEN: t1\n  REASONA_LIVE_SHELL: null\n"))

    assert os.environ["REASONA_LIVE_TOKEN"] == "t1"
    assert "REASONA_LIVE_SHELL" not in os.environ


def test_a_value_edited_mid_run_reaches_the_next_child_only(tmp_path):
    checkout = _checkout(tmp_path, "env:\n  REASONA_LIVE_TOKEN: t1\n")
    env_section.apply(checkout)

    _checkout(tmp_path, "env:\n  REASONA_LIVE_TOKEN: t2\n  REASONA_LIVE_KEY: k1\n")

    child = _child()
    assert child["REASONA_LIVE_TOKEN"] == "t2"
    assert child["REASONA_LIVE_KEY"] == "k1"
    assert os.environ["REASONA_LIVE_TOKEN"] == "t1"
    assert "REASONA_LIVE_KEY" not in os.environ


def test_a_name_dropped_mid_run_goes_back_to_the_shell_value(tmp_path):
    checkout = _checkout(tmp_path, "env:\n  REASONA_LIVE_TOKEN: t1\n  REASONA_LIVE_SHELL: from-file\n")
    env_section.apply(checkout)

    _checkout(tmp_path, "env: {}\n")

    child = _child()
    assert "REASONA_LIVE_TOKEN" not in child
    assert child["REASONA_LIVE_SHELL"] == "from-shell"


def test_a_null_added_mid_run_removes_the_name_from_the_child(tmp_path):
    env_section.apply(_checkout(tmp_path, "env: {}\n"))

    _checkout(tmp_path, "env:\n  REASONA_LIVE_SHELL: null\n")

    assert "REASONA_LIVE_SHELL" not in _child()


def test_with_no_edit_the_child_is_the_process_environment(tmp_path):
    env_section.apply(_checkout(tmp_path, "env:\n  REASONA_LIVE_TOKEN: t1\n"))

    assert _child() == dict(os.environ)


def test_with_nothing_started_the_child_is_left_as_given():
    env_section.apply(None)

    assert env_section.child({"PATH": "/bin"}) == {"PATH": "/bin"}


def test_a_file_caught_half_written_keeps_the_values_in_force(tmp_path, monkeypatch):
    reports = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))
    env_section.apply(_checkout(tmp_path, "env:\n  REASONA_LIVE_TOKEN: t1\n"))

    _checkout(tmp_path, "env:\n  REASONA_LIVE_TOKEN: [t2\n")

    assert _child()["REASONA_LIVE_TOKEN"] == "t1"
    assert _child()["REASONA_LIVE_TOKEN"] == "t1"
    assert reports == ["env: reasona.yml does not parse; keeping the values in force"]


def test_a_change_is_reported_by_name_never_value(tmp_path, monkeypatch):
    reports = []
    monkeypatch.setattr(console, "report", lambda stage, msg: reports.append(msg))
    env_section.apply(_checkout(tmp_path, "env:\n  REASONA_LIVE_TOKEN: t1\n"))

    _checkout(tmp_path, "env:\n  REASONA_LIVE_TOKEN: secret-t2\n")
    _child()
    _child()

    assert reports == ["env changed: set REASONA_LIVE_TOKEN"]
