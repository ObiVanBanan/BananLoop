from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from benchmarks.autoresearchexam import prepare_newton_runtime as producer
from benchmarks.autoresearchexam.public_mcp_contract import make_public_mcp_contract


def _git(path: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(path), *args], check=True,
                            capture_output=True, text=True)
    return result.stdout.strip()


def _repository(root: Path) -> tuple[Path, str, dict, Path]:
    source = Path("benchmarks/autonomous_v01/task-catalogue.json").resolve()
    repo = root / "checkout"
    repo.mkdir()
    (repo / "benchmarks/autonomous_v01").mkdir(parents=True)
    (repo / "benchmarks/autonomous_v01/task-catalogue.json").write_bytes(source.read_bytes())
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "runtime test")
    _git(repo, "config", "user.email", "runtime-test@example.invalid")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "pinned runtime inputs")
    catalogue = json.loads(source.read_text())
    task = next(item for item in catalogue["tasks"]
                if item["task_id"] == producer.TASK_ID)
    public_task = root / producer.TASK_ID
    public_task.mkdir()
    _git(public_task, "init", "-q")
    _git(public_task, "config", "user.name", "task test")
    _git(public_task, "config", "user.email", "task-test@example.invalid")
    (public_task / "public.txt").write_text("public task root\n")
    _git(public_task, "add", ".")
    _git(public_task, "commit", "-qm", "public task")
    return repo, _git(repo, "rev-parse", "HEAD"), task, public_task


def test_newton_runtime_producer_pins_fixture_overlay_and_contract(tmp_path, monkeypatch):
    repo, head, task, public_task = _repository(tmp_path)
    contract = make_public_mcp_contract(
        task_id=producer.TASK_ID, task_version=task["version"],
        task_sha256=task["task_sha256"],
        task_instruction_sha256=task["instruction_sha256"],
        endpoint="http://grader:8000/mcp", protocol_version="2024-11-05",
        server_info={"name": "are", "version": "test"},
        discovered_tools=[{"name": "submit", "inputSchema": {"type": "object"}},
                          {"name": "result", "inputSchema": {"type": "object"}}],
    )
    contract_path = tmp_path / "contract.json"
    contract_path.write_text(json.dumps(contract, sort_keys=True) + "\n")

    def build_fixture(**kwargs):
        fixture_path = kwargs["out"]
        raw = json.dumps({"evaluator_bundle_base64": "dGVzdA=="}).encode()
        fixture_path.write_bytes(raw)
        import hashlib
        return {"fixture_sha256": hashlib.sha256(raw).hexdigest()}

    def prepare_overlay(_source_root, _task_id, out, *, local_public_dev_only):
        assert local_public_dev_only is True
        out.mkdir(parents=True)
        (out / "task.toml").write_text("[task]\nname='public'\n")
        import hashlib
        return {"overlay_task_sha256": hashlib.sha256((out / "task.toml").read_bytes()).hexdigest()}

    monkeypatch.setattr(producer, "build_fixture", build_fixture)
    monkeypatch.setattr(producer, "prepare_overlay", prepare_overlay)
    monkeypatch.setattr(producer, "validate_local_public_dev_overlay", lambda *a, **k: None)
    monkeypatch.setattr(producer, "validate_task_runtime_descriptors", lambda *a, **k: [])
    output = tmp_path / "runtime"
    receipt = producer.produce(
        repo=repo, source_task=public_task, contract_path=contract_path,
        output_root=output, expected_source_sha=head,
        image_inspector=lambda _image: task["public_dev_image_id"],
    )
    descriptor = json.loads((output / f"{producer.TASK_ID}.json").read_text())
    assert receipt["source_commit"] == head
    assert receipt["private_grader_accessed"] is False
    assert descriptor["fixture_sha256"] == receipt["fixture_sha256"]
    assert descriptor["mcp_contract_sha256"] == contract["contract_sha256"]
    assert descriptor["public_dev_image_id"] == task["public_dev_image_id"]


def test_newton_runtime_producer_refuses_dirty_source_checkout(tmp_path):
    repo, head, _task, public_task = _repository(tmp_path)
    contract_path = tmp_path / "contract.json"
    contract_path.write_text("{}\n")
    (repo / "untracked.txt").write_text("do not pin dirty checkout\n")
    with pytest.raises(ValueError, match="clean at the explicit expected source SHA"):
        producer.produce(
            repo=repo, source_task=public_task, contract_path=contract_path,
            output_root=tmp_path / "runtime", expected_source_sha=head,
        )
    assert not (tmp_path / "runtime").exists()
