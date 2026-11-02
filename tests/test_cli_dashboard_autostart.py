"""`run-plan`/`refine-plan` auto-start a live dashboard alongside their own
console output -- these tests exercise `cli._maybe_start_dashboard()`'s
own wiring (the `--no-dashboard` opt-out, host/port flag plumbing, the
"dashboard live at ..." line, and a bind failure never aborting the real
run) by re-patching `dashboard_server.start_background()`, the same seam
`tests/conftest.py`'s autouse fixture stubs for every other CLI test.
"""

from reasona import cli, config_file, dashboard_server


def test_run_plan_flags_default_dashboard_on(tmp_path):
    parser = cli.build_parser()
    args = parser.parse_args(["run-plan", "plan.md"])
    assert args.no_dashboard is False
    # The host/port flags default to None, not to their values: an unpassed
    # flag has to be distinguishable from one passed at the default, or the
    # env-var and reasona.yml layers below could never be reached. The
    # values themselves live in the scope.
    assert args.opt_dashboard_host is None
    assert args.opt_dashboard_port is None
    assert config_file.RUN_PLAN.options["dashboard_host"] == "0.0.0.0"
    assert config_file.RUN_PLAN.options["dashboard_port"] == 8765


def test_refine_plan_flags_default_dashboard_on(tmp_path):
    parser = cli.build_parser()
    args = parser.parse_args(["refine-plan", "plan.md"])
    assert args.no_dashboard is False
    # The host/port flags default to None, not to their values: an unpassed
    # flag has to be distinguishable from one passed at the default, or the
    # env-var and reasona.yml layers below could never be reached. The
    # values themselves live in the scope.
    assert args.opt_dashboard_host is None
    assert args.opt_dashboard_port is None
    assert config_file.REFINE_PLAN.options["dashboard_host"] == "0.0.0.0"
    assert config_file.REFINE_PLAN.options["dashboard_port"] == 8765


def test_run_plan_auto_starts_the_dashboard_with_run_plan_mode(monkeypatch, tmp_path, capsys):
    calls = []

    def fake_start(workdir, plan_name, plan_text, *, host, port, mode):
        calls.append({"plan_name": plan_name, "host": host, "port": port, "mode": mode})
        return None, "http://localhost:8765/"

    monkeypatch.setattr(dashboard_server, "start_background", fake_start)
    monkeypatch.setattr("shutil.which", lambda name: None)

    from reasona.orchestrate import PlanError
    monkeypatch.setattr("reasona.orchestrate.run_plan", lambda **kw: (_ for _ in ()).throw(PlanError("stop here")))

    plan = tmp_path / "plan.md"
    plan.write_text("## PR 1: x\ntype: feat\ndepends_on: none\n\n- [ ] do it\n")
    workdir = tmp_path / "target"
    workdir.mkdir()

    cli.main(["run-plan", str(plan), "--workdir", str(workdir)])

    assert len(calls) == 1
    assert calls[0]["plan_name"] == "plan"
    assert calls[0]["mode"] == "run-plan"
    assert calls[0]["host"] == "0.0.0.0"
    assert calls[0]["port"] == 8765
    assert "dashboard live at http://localhost:8765/" in capsys.readouterr().err


def test_run_plan_no_dashboard_skips_autostart(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(dashboard_server, "start_background", lambda *a, **kw: calls.append(1) or (None, ""))
    monkeypatch.setattr("shutil.which", lambda name: None)

    from reasona.orchestrate import PlanError
    monkeypatch.setattr("reasona.orchestrate.run_plan", lambda **kw: (_ for _ in ()).throw(PlanError("stop here")))

    plan = tmp_path / "plan.md"
    plan.write_text("## PR 1: x\ntype: feat\ndepends_on: none\n\n- [ ] do it\n")
    workdir = tmp_path / "target"
    workdir.mkdir()

    cli.main(["run-plan", str(plan), "--workdir", str(workdir), "--no-dashboard"])

    assert calls == []


def test_run_plan_respects_custom_dashboard_host_and_port(monkeypatch, tmp_path):
    calls = []

    def fake_start(workdir, plan_name, plan_text, *, host, port, mode):
        calls.append((host, port))
        return None, "http://x/"

    monkeypatch.setattr(dashboard_server, "start_background", fake_start)
    monkeypatch.setattr("shutil.which", lambda name: None)

    from reasona.orchestrate import PlanError
    monkeypatch.setattr("reasona.orchestrate.run_plan", lambda **kw: (_ for _ in ()).throw(PlanError("stop here")))

    plan = tmp_path / "plan.md"
    plan.write_text("## PR 1: x\ntype: feat\ndepends_on: none\n\n- [ ] do it\n")
    workdir = tmp_path / "target"
    workdir.mkdir()

    cli.main(["run-plan", str(plan), "--workdir", str(workdir), "--dashboard-host", "127.0.0.1", "--dashboard-port", "9001"])

    assert calls == [("127.0.0.1", 9001)]


def test_run_plan_survives_a_dashboard_bind_failure(monkeypatch, tmp_path, capsys):
    def fake_start(*a, **kw):
        raise OSError("address already in use")

    monkeypatch.setattr(dashboard_server, "start_background", fake_start)
    monkeypatch.setattr("shutil.which", lambda name: None)

    from reasona.orchestrate import PlanError
    monkeypatch.setattr("reasona.orchestrate.run_plan", lambda **kw: (_ for _ in ()).throw(PlanError("stop here")))

    plan = tmp_path / "plan.md"
    plan.write_text("## PR 1: x\ntype: feat\ndepends_on: none\n\n- [ ] do it\n")
    workdir = tmp_path / "target"
    workdir.mkdir()

    # Must not raise -- a dashboard bind failure is a convenience-view
    # problem, not a reason to abort the actual PR/plan work.
    rc = cli.main(["run-plan", str(plan), "--workdir", str(workdir)])
    assert rc == 1  # from the PlanError stub, not from the dashboard
    assert "could not start the live dashboard" in capsys.readouterr().err


def test_refine_plan_auto_starts_the_dashboard_with_refine_plan_mode(monkeypatch, tmp_path):
    calls = []

    def fake_start(workdir, plan_name, plan_text, *, host, port, mode):
        calls.append(mode)
        return None, "http://localhost:8765/"

    monkeypatch.setattr(dashboard_server, "start_background", fake_start)

    plan = tmp_path / "draft.md"
    plan.write_text("\n", encoding="utf-8")  # too empty -- run() ABORTs fast, cheaply
    cli.main(["refine-plan", str(plan), "--workdir", str(tmp_path)])

    assert calls == ["refine-plan"]


def test_refine_plan_skips_autostart_for_a_missing_plan_file(monkeypatch, tmp_path):
    """`plan_orchestrate.run()` itself turns a missing `plan_file` into a
    graceful ABORT -- the dashboard autostart must not read it first and
    blow up with an unhandled FileNotFoundError instead."""
    calls = []
    monkeypatch.setattr(dashboard_server, "start_background", lambda *a, **kw: calls.append(1) or (None, ""))

    missing = tmp_path / "nope.md"
    rc = cli.main(["refine-plan", str(missing), "--workdir", str(tmp_path)])

    assert rc == 1
    assert calls == []
