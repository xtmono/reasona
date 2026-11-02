from pathlib import Path

import pytest

from reasona import build_info, cli


def test_a_wheel_answers_with_the_commit_it_recorded(tmp_path):
    (tmp_path / build_info.COMMIT_FILE).write_text("1a2b3c4d5e6f-dirty\n")
    assert build_info.commit(tmp_path) == "1a2b3c4d5e6f-dirty"


def test_a_source_checkout_answers_from_git():
    here = Path(build_info.__file__).resolve().parent
    assert build_info.commit(here).endswith(", source checkout")


def test_outside_a_wheel_and_a_checkout_the_commit_is_unknown(tmp_path):
    assert build_info.commit(tmp_path) == "unknown"


def test_version_names_the_build(capsys):
    with pytest.raises(SystemExit) as exited:
        cli.main(["--version"])
    assert exited.value.code == 0
    assert capsys.readouterr().out.strip() == build_info.describe()


@pytest.mark.parametrize(("argv", "announced"), [
    (["run-plan", "p.md"], True),
    (["refine-plan", "p.md"], True),
    (["make-prd", "p.md"], True),
    (["ship-plan", "p.md"], True),
    (["compile-plan", "p.md"], False),
])
def test_the_long_running_commands_name_their_build(argv, announced):
    """The 57-dev report: which build a run used could not be told from
    its log. The commands that leave one say so on their first line."""
    args = cli.build_parser().parse_args(argv)
    assert getattr(args, "announce_build", False) is announced
