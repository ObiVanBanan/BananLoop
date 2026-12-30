from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from bananloop import ui_studio as mod


def plan():
    return {"goal":"Improve retrieval precision with a measured DEV evaluation", "mode":"full_auto",
            "budgets":mod.default_budget(), "request_id":"ui-test-12345678"}


def test_plan_validation_and_limits():
    assert mod.validate_plan(plan())==plan()
    for name, value in (("max_experiments",0),("max_agent_calls",100000),("deadline_seconds",False)):
        p=plan();p["budgets"][name]=value
        with pytest.raises(mod.StudioError):mod.validate_plan(p)
    for v in ("a", {"untrusted":"field"},None):
        p=plan();p["goal"]=v
        with pytest.raises(mod.StudioError):mod.validate_plan(p)
    p=plan();p["mode"]="execute-everything"
    with pytest.raises(mod.StudioError):mod.validate_plan(p)


def test_studio_scaffold_clean_and_non_destructive(tmp_path):
    root=tmp_path/"appdata"/"studio"
    mod.ensure_studio_repo(root)
    assert (root/".git").is_dir()
    assert (root/".bananloop-studio-owner").is_file()
    status=subprocess.run(["git","status","--porcelain"],cwd=root,capture_output=True,text=True,check=True)
    assert status.stdout==""
    assert mod.ensure_studio_repo(root)==root
    unrelated=tmp_path/"another";unrelated.mkdir();(unrelated/"private").write_text("do not touch")
    with pytest.raises(mod.StudioError):mod.ensure_studio_repo(unrelated)
    assert (unrelated/"private").read_text()=="do not touch"


def test_chat_validation_and_draft_invariants():
    v=mod._sanitize_draft({"goal":"Optimize a bounded benchmark", "budgets":{"max_experiments":7,"max_attempts":3,"max_agent_calls":False}, "ready_for_bootstrap":True, "missing":["evaluator"]})
    assert v["budgets"]["max_attempts"]==7
    assert v["budgets"]["max_agent_calls"]==18
    assert v["missing"]==["evaluator"]
    assert mod._sanitize_draft({"goal":"short"}) is None
    with pytest.raises(mod.StudioError):mod._validate_chat_body({"message":"hello","history":[],"shell":"rm"})


class FakeProcess:
    def __init__(self):self.returncode=None
    def poll(self):return self.returncode


def test_launcher_idempotency_and_supervised_prepare(tmp_path,monkeypatch):
    monkeypatch.setattr(mod,"_campaign_id",lambda rid:"c-"+"1"*32)
    root=tmp_path/"studio";root.mkdir();(root/".bananloop-studio-owner").write_text("ok")
    calls=[]
    def spawn(argv,**kwargs):
        p=FakeProcess();calls.append((argv,kwargs,p));return p
    launcher=mod.StudioLauncher(root,process_factory=spawn)
    p=plan();p["mode"]="supervised"
    first=launcher.launch(p)
    assert first["phase"]=="PREPARING"
    assert "--prepare-only" in calls[0][0]
    assert not any("shell" in k for k in calls[0][1])
    assert launcher.launch(p)["request_id"]==p["request_id"]
    assert len(calls)==1
    with pytest.raises(mod.StudioError):launcher.launch({**p,"goal":"A different goal changes the request"})
    with pytest.raises(mod.StudioError):launcher.launch({"request_id":p["request_id"]},confirm=True)
    calls[0][2].returncode=0
    assert launcher.status(p["request_id"])["phase"]=="AWAITING_CONFIRMATION"
    second=launcher.launch({"request_id":p["request_id"]},confirm=True)
    assert second["phase"]=="BOOTSTRAPPING_OR_RUNNING"
    assert "--prepare-only" not in calls[1][0]
    assert len(calls)==2
    calls[1][2].returncode=3
    needs_input=launcher.status(p["request_id"])
    assert needs_input["phase"]=="NEEDS_INPUT"
    assert "real evaluator" in needs_input["note"]


def test_failed_engine_launch_surfaces_exit_code_and_authoritative_campaign_location(tmp_path):
    root=tmp_path/"studio";root.mkdir();(root/".bananloop-studio-owner").write_text("ok")
    processes=[]
    def spawn(argv,**kwargs):
        p=FakeProcess();processes.append(p);return p
    launcher=mod.StudioLauncher(root,process_factory=spawn)
    receipt=launcher.launch(plan())
    assert receipt["phase"]=="BOOTSTRAPPING_OR_RUNNING"
    processes[0].returncode=2
    failed=launcher.status(receipt["request_id"])
    assert failed["phase"]=="FAILED"
    assert failed["exit_code"]==2
    assert "Engine exited with code 2" in failed["note"]
    assert "Mission Control" in failed["note"]


def test_active_campaign_refusal_never_dispatches_a_second_engine_process(tmp_path):
    root=tmp_path/"studio";root.mkdir();(root/".bananloop-studio-owner").write_text("ok")
    processes=[]
    def spawn(argv,**kwargs):
        p=FakeProcess();processes.append((argv,p));return p
    launcher=mod.StudioLauncher(root,process_factory=spawn)
    first=launcher.launch(plan())
    second=plan();second["request_id"]="ui-test-second123"
    with pytest.raises(mod.StudioError,match="another campaign bootstrap or execution is still active"):
        launcher.launch(second)
    assert len(processes)==1
    assert first["request_id"]=="ui-test-12345678"
    assert processes[0][1].returncode is None


def test_chat_run_no_fallback(monkeypatch,tmp_path):
    monkeypatch.setattr(mod.shutil,"which",lambda name:"/usr/bin/node")
    worker=tmp_path/"worker.mjs";worker.write_text("fake worker")
    observed=[]
    def runner(argv,**kwargs):
        observed.append((argv,kwargs))
        return SimpleNamespace(returncode=0,stdout=json.dumps({"reply":"Что будем измерять?","draft":None}),stderr="")
    v=mod.discuss_via_codex({"message":"I want a better retrieval pipeline","history":[]},worker=worker,runner=runner)
    assert v["model_called"] is True
    assert v["reply"].startswith("Что")
    assert observed[0][0]==['/usr/bin/node',str(worker)]
    with pytest.raises(mod.StudioUnavailable):
        mod.discuss_via_codex({"message":"hey","history":[]},worker=worker,runner=lambda *a,**k:SimpleNamespace(returncode=2,stdout="",stderr=""))

def test_chat_failure_reports_only_stable_safe_category(monkeypatch,tmp_path):
    monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/node")
    worker=tmp_path/"worker.mjs"
    worker.write_text("fake worker")
    def runner(*a,**k):
        return SimpleNamespace(returncode=2, stdout="", stderr="ignored path /home/person\nSTUDIO_ERROR_CODE:unsafe_config\n")
    with pytest.raises(mod.StudioUnavailable, match="^unsafe_config$"):
        mod.discuss_via_codex({"message":"Test a measurable research goal","history":[]},
                              worker=worker,runner=runner)
    def untrusted_runner(*a,**k):
        return SimpleNamespace(returncode=2,stdout="",stderr="STUDIO_ERROR_CODE:credentials_secret")
    with pytest.raises(mod.StudioUnavailable, match="^provider_unavailable$"):
        mod.discuss_via_codex({"message":"Test a measurable research goal","history":[]},
                              worker=worker,runner=untrusted_runner)
