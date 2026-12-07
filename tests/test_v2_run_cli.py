from __future__ import annotations

import json

from bananloop.cli import parser


def test_v2_run_composes_durable_stages_and_uses_remaining_allowance(monkeypatch, capsys):
    from bananloop import v2_campaign_cli, v2_optimization_cli

    calls = []
    monkeypatch.setattr(v2_campaign_cli, "run_v2_explore", lambda args: (
        calls.append(("explore", args.request_id)) or {
            "status": "BENCHMARK_AUTO_CHILD_CREATED", "campaign_id": "parent-stable",
            "request_history": [{"dispatched": True}, {"dispatched": True}],
            "optimization_pivot": [{"status": "BENCHMARK_AUTO_CHILD_CREATED",
                "child_campaign_id": "child-durable", "role_registry_path": "/state/roles.json",
                "changed_paths": ["src/target.py"], "inherited_deadline_epoch": 456}],
        }
    ))

    def optimize(args, *, evaluator_runner_factory=None):
        calls.append(("optimize", args.campaign_id))
        assert args.approve_up_to_calls == 2
        assert args.task_deadline_epoch == 456
        assert args.write_path == ["src/target.py"]
        return {"status": "ALL_NODES_COMPLETE", "final_report_path": "/state/report.json"}

    monkeypatch.setattr(v2_optimization_cli, "run_v2_optimize", optimize)
    args = parser().parse_args(["v2", "run", "--repo", ".", "--request-id", "stable",
        "--goal", "Improve target", "--read-path", "src/target.py",
        "--optimization-write-path", "src/target.py", "--benchmark-auto-pivot",
        "--approve-up-to-calls", "4"])
    assert args.func(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert calls == [("explore", "stable"), ("optimize", "child-durable")]
    assert result["stages"]["report"] == "/state/report.json"


def test_v2_run_requires_explicit_pivot_authorization(monkeypatch):
    from bananloop.v2_run_cli import run_v2_campaign

    monkeypatch.setattr("bananloop.v2_campaign_cli.run_v2_explore",
        lambda _args: (_ for _ in ()).throw(AssertionError("exploration must not start")))
    result = run_v2_campaign(type("Args", (), {"benchmark_auto_pivot": False})())
    assert result["status"] == "PENDING_OWNER_PIVOT_DECISION"
    assert result["automatic_replay"] is False


def test_v2_run_does_not_start_child_after_failed_or_breached_parent(monkeypatch):
    from bananloop import v2_campaign_cli, v2_optimization_cli
    from bananloop.v2_run_cli import run_v2_campaign

    monkeypatch.setattr(v2_optimization_cli, "run_v2_optimize",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("child must not start")))
    args = type("Args", (), {"benchmark_auto_pivot": True, "request_id": "stable"})()
    for status in ("RUN_FAILED", "BUDGET_BREACHED"):
        monkeypatch.setattr(v2_campaign_cli, "run_v2_explore", lambda _args, s=status: {
            "status": s, "automatic_replay": False, "optimization_pivot": [{
                "status": "BENCHMARK_AUTO_CHILD_CREATED", "child_campaign_id": "stale-child",
                "role_registry_path": "/state/roles.json", "changed_paths": ["src/target.py"],
            }],
        })
        result = run_v2_campaign(args)
        assert result["status"] == status
        assert result["stages"]["optimization"] == "NOT_STARTED"


def test_v2_run_rejects_stale_pivot_and_cli_marks_breach_failed(monkeypatch, capsys):
    from bananloop import v2_campaign_cli
    from bananloop.v2_run_cli import run_v2_campaign

    monkeypatch.setattr(v2_campaign_cli, "run_v2_explore", lambda _args: {
        "status": "BENCHMARK_AUTO_CHILD_CREATED", "optimization_pivot": [{
            "status": "PENDING_OWNER_PIVOT_DECISION", "child_campaign_id": "stale",
            "role_registry_path": "/state/roles.json", "changed_paths": ["src/a.py"],
        }],
    })
    args = type("Args", (), {"benchmark_auto_pivot": True, "request_id": "stable"})()
    assert run_v2_campaign(args)["stages"]["optimization"] == "NOT_STARTED"
    monkeypatch.setattr("bananloop.v2_run_cli.run_v2_campaign", lambda *_a, **_kw: {"status": "BUDGET_BREACHED"})
    cli_args = parser().parse_args(["v2", "run", "--repo", ".", "--request-id", "stable",
        "--goal", "goal", "--read-path", "README.md", "--benchmark-auto-pivot"])
    assert cli_args.func(cli_args) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "BUDGET_BREACHED"
