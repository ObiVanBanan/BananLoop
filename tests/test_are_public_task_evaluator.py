import hashlib
import json

import pytest
from types import SimpleNamespace

from benchmarks.autoresearchexam.public_task_evaluator import (
    ARECausalPFNPublicEvaluatorRunner,
    AREPublicTaskEvaluatorRunner,
)


@pytest.mark.parametrize("adapter_id,task_id,output_path,direction,metric", [
    ("act-tensor-public-v1", "act-tensor-sparse-panel-imputation-r2",
     "/app/solution/impute.py", "MAXIMIZE", "imputation_r2"),
    ("causalpfn-public-v1", "causalpfn-cate-pehe-ihdp-surfaceb",
     "/app/output/estimator.py", "MINIMIZE", "mean_pehe"),
    ("hicard-public-v1", "hicard-latent-encoder",
     "/app/output/encoder.py", "MAXIMIZE", "onehot_mse_reduction_pct"),
])
def test_public_task_adapter_pins_task_output_metric_and_direction(
    adapter_id, task_id, output_path, direction, metric,
):
    spec = AREPublicTaskEvaluatorRunner.spec(adapter_id)
    assert spec["task_id"] == task_id
    assert spec["output_path"] == output_path
    assert spec["direction"] == direction
    assert spec["metric"] == metric
    assert len(spec["image_id"].removeprefix("sha256:")) == 64


def test_cate_fixture_scope_preserves_minimize_direction_and_exact_output_path():
    raw = AREPublicTaskEvaluatorRunner.aggregate_case_input(
        adapter_id="causalpfn-public-v1", tier="dev",
        task_id="causalpfn-cate-pehe-ihdp-surfaceb", task_version="1.1.0",
        contract_sha256="a" * 64,
        dev_image_id=AREPublicTaskEvaluatorRunner.spec("causalpfn-public-v1")["image_id"],
        dev_cell_count=100, task_sha256="b" * 64, instruction_sha256="c" * 64,
    )
    scope = json.loads(raw)
    assert scope["metric_direction"] == "MINIMIZE"
    assert scope["metric_field"] == "mean_pehe"
    assert scope["public_output_path"] == "/app/output/estimator.py"
    assert hashlib.sha256(raw).hexdigest()


def test_fixture_scope_rejects_wrong_image_and_malformed_digest():
    spec = AREPublicTaskEvaluatorRunner.spec("act-tensor-public-v1")
    common = dict(
        adapter_id="act-tensor-public-v1", tier="dev",
        task_id=spec["task_id"], task_version="1.1.0",
        contract_sha256="a" * 64, dev_image_id=spec["image_id"],
        dev_cell_count=8, task_sha256="b" * 64, instruction_sha256="c" * 64,
    )
    with pytest.raises(ValueError):
        AREPublicTaskEvaluatorRunner.aggregate_case_input(**{**common, "dev_image_id": "sha256:" + "0" * 64})
    with pytest.raises(ValueError):
        AREPublicTaskEvaluatorRunner.aggregate_case_input(**{**common, "task_sha256": "x" * 64})


def test_bundle_digest_pins_public_scorer_and_fixture_files():
    spec = AREPublicTaskEvaluatorRunner.spec("hicard-public-v1")
    files = [{"path": f"environment/app/data/dev/instance_{index:05d}.npz",
              "sha256": f"{index:064x}", "size_bytes": 12}
             for index in range(spec["count"])]
    task_contract = AREPublicTaskEvaluatorRunner.task_contract_digest(
        adapter_id="hicard-public-v1", task_version="1.1.0",
        task_sha256="b" * 64, instruction_sha256="c" * 64,
        dev_files=files,
    )
    bundle = AREPublicTaskEvaluatorRunner.build_bundle(
        adapter_id="hicard-public-v1", task_id=spec["task_id"],
        task_version="1.1.0", contract_sha256=task_contract,
        dev_image_id=spec["image_id"], task_sha256="b" * 64,
        instruction_sha256="c" * 64, dev_files=files,
    )
    manifest = json.loads(bundle)
    assert manifest["dev_files"] == files
    assert manifest["metric_direction"] == "MAXIMIZE"
    assert manifest["public_output_path"] == "/app/output/encoder.py"
    assert len(hashlib.sha256(bundle).hexdigest()) == 64


def test_causalpfn_bundle_binds_backend_to_inspectable_evaluator_sources():
    spec = AREPublicTaskEvaluatorRunner.spec("causalpfn-public-v1")
    files = [{"path": f"environment/app/data/dev/realization_{index:03d}.npz",
              "sha256": f"{index:064x}", "size_bytes": 12}
             for index in range(spec["count"])]
    contract = AREPublicTaskEvaluatorRunner.task_contract_digest(
        adapter_id="causalpfn-public-v1", task_version="1.1.0",
        task_sha256="b" * 64, instruction_sha256="c" * 64, dev_files=files,
    )
    bundle = json.loads(AREPublicTaskEvaluatorRunner.build_bundle(
        adapter_id="causalpfn-public-v1", task_id=spec["task_id"],
        task_version="1.1.0", contract_sha256=contract,
        dev_image_id=spec["image_id"], task_sha256="b" * 64,
        instruction_sha256="c" * 64, dev_files=files,
    ))
    assert bundle["backend_id"] == ARECausalPFNPublicEvaluatorRunner.backend_id
    sources = {item["path"]: item for item in bundle["backend_source_files"]}
    assert set(sources) == {
        "benchmarks/autoresearchexam/public_task_evaluator.py",
        "benchmarks/autonomous_v01/public_task_runner.py",
        "benchmarks/autonomous_v01/public_task_dev.py",
    }
    assert len(bundle["backend_source_files"]) == 3
    assert len(json.dumps(bundle, separators=(",", ":")).encode()) < 65_536
    from pathlib import Path
    for path, item in sources.items():
        assert hashlib.sha256(Path(path).read_bytes()).hexdigest() == item["sha256"]


def test_legacy_v1_approved_bundle_remains_accepted_by_adapter():
    adapter_id = "causalpfn-public-v1"
    spec = AREPublicTaskEvaluatorRunner.spec(adapter_id)
    files = [{"path": f"environment/app/data/dev/realization_{i:03d}.npz",
              "sha256": f"{i:064x}", "size_bytes": 12}
             for i in range(spec["count"])]
    task_sha, instruction_sha = "b" * 64, "c" * 64
    contract = AREPublicTaskEvaluatorRunner.task_contract_digest(
        adapter_id=adapter_id, task_version="1.1.0", task_sha256=task_sha,
        instruction_sha256=instruction_sha, dev_files=files,
    )
    legacy = AREPublicTaskEvaluatorRunner.build_bundle(
        adapter_id=adapter_id, task_id=spec["task_id"], task_version="1.1.0",
        contract_sha256=contract, dev_image_id=spec["image_id"],
        task_sha256=task_sha, instruction_sha256=instruction_sha, dev_files=files,
        bundle_version=1,
    )
    legacy_manifest = json.loads(legacy)
    assert legacy_manifest["schema"] == "bananloop-are-public-task-evaluator-bundle-v1"
    assert "backend_source_files" not in legacy_manifest
    assert legacy_manifest["public_task_dev_scorer_sha256"] == (
        "911c8b1278a7962a973603976e33141214b711f8418ee01ca43c5f21b4a98240"
    )
    # Immutable golden digest for the prior canonical v1 byte layout and scope.
    assert hashlib.sha256(legacy).hexdigest() == (
        "842405e2772ceb7cd3dbc0df938670c9a0435ba7d69b86ceede9165a28a821e3"
    )

    runner = object.__new__(ARECausalPFNPublicEvaluatorRunner)
    runner.adapter_id = adapter_id
    runner.task_id = spec["task_id"]
    runner.task_version = "1.1.0"
    runner.contract_sha256 = contract
    runner.dev_image_id = spec["image_id"]
    runner._task_sha256 = task_sha
    runner._instruction_sha256 = instruction_sha
    runner._dev_files = files
    protocol = SimpleNamespace(
        execution_backend_id=runner.backend_id,
        evaluator_bundle_sha256=hashlib.sha256(legacy).hexdigest(),
    )
    runner._verify_backend_bundle(protocol, legacy)
    altered = legacy.replace(b'"size_bytes":12', b'"size_bytes":13', 1)
    from bananloop.trusted_evaluator import TrustedEvaluatorError
    with pytest.raises(TrustedEvaluatorError, match="frozen public pins"):
        runner._verify_backend_bundle(
            SimpleNamespace(execution_backend_id=runner.backend_id,
                            evaluator_bundle_sha256=hashlib.sha256(altered).hexdigest()),
            altered,
        )


@pytest.mark.parametrize("adapter_id", [
    "act-tensor-public-v1", "causalpfn-public-v1", "hicard-public-v1",
])
def test_runner_rejects_unpinned_task_source(tmp_path, adapter_id):
    from benchmarks.autoresearchexam.public_task_evaluator import AREPublicTaskEvaluatorRunner

    spec = AREPublicTaskEvaluatorRunner.spec(adapter_id)
    task_root = tmp_path / spec["task_id"]
    task_root.mkdir()
    (task_root / "task.toml").write_text("not the pinned task", encoding="utf-8")
    (task_root / "instruction.md").write_text("not the pinned instructions", encoding="utf-8")
    with pytest.raises(ValueError, match="frozen catalogue revision"):
        AREPublicTaskEvaluatorRunner(
            adapter_id=adapter_id,
            grader=SimpleNamespace(deadline_epoch=200.0, repeatability_runs=1,
                                   contract_sha256="a" * 64),
            publish_candidate=lambda _data: None, task_version="1.1.0",
            contract_sha256="a" * 64, dev_image=spec["image"],
            dev_image_id=spec["image_id"], public_dev_cell_count=spec["count"],
            public_task_root=task_root, deadline_epoch=200.0,
        )
