import json

import pytest

from benchmarks.autonomous_v01 import full_arm_worker, runner


def _inputs(tmp_path):
    task = {"task_id": "task-a", "task_sha256": "a" * 64, "adapter": {"adapter_id": "x"}}
    manifest = {
        "schema": "bananloop-autonomous-v01-experiment-manifest-v1",
        "tasks": [{"pair_id": "are-01", "task": task,
                   "arms": [{"system": "bananloop_full", "deadline_seconds": runner.ARM_SECONDS}]}],
    }
    manifest["manifest_sha256"] = runner.canonical_sha(manifest)
    config = {"backend_kwargs": {"initial_repo": tmp_path, "base_sha": "b" * 40,
                                 "runtime_root": tmp_path, "state_root": tmp_path / "state",
                                 "jobs_root": tmp_path / "jobs",
                                 "series_protocol_requirement": {
                                     "authority": "DURABLE_VERIFIER_APPROVAL",
                                     "task_id": "task-a", "arm_id": "task-a--bananloop_full",
                                     "source_snapshot_id": "b" * 40,
                                     "protocol_id": "task-a-public-v1", "protocol_version": 1,
                                     "protocol_digest": "c" * 64, "approval_digest": "d" * 64,
                                     "evaluator_bundle_sha256": "e" * 64,
                                     "evaluator_fixture_sha256": "f" * 64,
                                 }}}
    continuation = {
        "approval_digest": "d" * 64, "child_campaign_id": "child-1",
        "child_spec_hash": "1" * 64, "repo_path": str(tmp_path.resolve()),
        "state_root": str((tmp_path / "state").absolute()),
    }
    continuation["continuation_sha256"] = runner.canonical_sha(continuation)
    config["backend_kwargs"]["series_protocol_continuation"] = continuation
    (tmp_path / "task-a.json").write_text("{}\n", encoding="utf-8")
    return manifest, task, config


def test_runs_fake_backend_and_atomically_persists_usage_and_result(tmp_path, monkeypatch):
    manifest, task, config = _inputs(tmp_path)
    class FakeBackend:
        def __init__(self, **kwargs):
            assert kwargs["manifest_sha256"] == manifest["manifest_sha256"]
        def run(self, arm_id, got_task, arm_root, deadline, usage):
            assert arm_id == "are-01-bananloop_full"
            assert got_task == task
            usage.record(arm_id, "fake", {"dispatched": True, "usage": {"input_tokens": 3, "output_tokens": 4}})
            return {"status": "FAKE_COMPLETE", "final_artifact": {"status": "EMPTY", "files": []}}
    monkeypatch.setattr(runner, "BananLoopFullBackend", FakeBackend)
    record = full_arm_worker.run_full_arm(manifest=manifest, task=task, config=config,
        arm_id="are-01-bananloop_full", arm_root=tmp_path / "arm", deadline_epoch=runner.time.time() + 60)
    saved = json.loads((tmp_path / "arm" / "worker-result.json").read_text())
    assert saved == record
    assert record["usage"]["input_tokens"] == 3
    assert record["status"] == "FAKE_COMPLETE"


def test_materializes_pinned_review_attestation_only_during_full_backend(tmp_path, monkeypatch):
    import hashlib

    manifest, task, config = _inputs(tmp_path)
    attestation = b'{"schema":"public-dev-review-v1"}\n'
    source = tmp_path / "review-source.json"
    source.write_bytes(attestation)
    runtime = tmp_path / f"{task['task_id']}.json"
    runtime.write_text(json.dumps({
        "protocol_review_attestation_path": str(source),
        "protocol_review_attestation_sha256": hashlib.sha256(attestation).hexdigest(),
    }), encoding="utf-8")
    target = tmp_path / ".benchmark-protocol-review-attestation.json"

    class FakeBackend:
        def __init__(self, **_kwargs):
            pass

        def run(self, *_args):
            assert target.is_file() and target.read_bytes() == attestation
            return {"status": "FAKE_COMPLETE", "final_artifact": {"status": "EMPTY", "files": []}}

    monkeypatch.setattr(runner, "BananLoopFullBackend", FakeBackend)
    result = full_arm_worker.run_full_arm(
        manifest=manifest, task=task, config=config, arm_id="are-01-bananloop_full",
        arm_root=tmp_path / "arm", deadline_epoch=runner.time.time() + 60,
    )
    assert result["status"] == "FAKE_COMPLETE"
    assert not target.exists()


def test_rejects_task_manifest_mismatch_before_backend_creation(tmp_path, monkeypatch):
    manifest, task, config = _inputs(tmp_path)
    task = {**task, "task_id": "different-task"}
    monkeypatch.setattr(runner, "BananLoopFullBackend", lambda **kwargs: pytest.fail("backend must not be created"))
    with pytest.raises(ValueError, match="task identity/content"):
        full_arm_worker.run_full_arm(manifest=manifest, task=task, config=config,
            arm_id="are-01-bananloop_full", arm_root=tmp_path / "arm", deadline_epoch=runner.time.time() + 60)


def test_rejects_full_worker_without_per_arm_protocol_authority(tmp_path, monkeypatch):
    manifest, task, config = _inputs(tmp_path)
    config["backend_kwargs"].pop("series_protocol_requirement")
    monkeypatch.setattr(runner, "BananLoopFullBackend", lambda **kwargs: pytest.fail("must deny before backend"))
    with pytest.raises(ValueError, match="exact per-arm durable protocol authority"):
        full_arm_worker.run_full_arm(manifest=manifest, task=task, config=config,
            arm_id="are-01-bananloop_full", arm_root=tmp_path / "arm", deadline_epoch=runner.time.time() + 60)


def test_rejects_manifest_digest_mismatch(tmp_path):
    manifest, task, config = _inputs(tmp_path)
    manifest["model"] = "tampered"
    with pytest.raises(ValueError, match="manifest digest"):
        full_arm_worker.run_full_arm(manifest=manifest, task=task, config=config,
            arm_id="are-01-bananloop_full", arm_root=tmp_path / "arm", deadline_epoch=runner.time.time() + 60)


def test_rejects_arm_id_for_other_manifest_pair(tmp_path):
    manifest, task, config = _inputs(tmp_path)
    with pytest.raises(ValueError, match="arm_id does not match"):
        full_arm_worker.run_full_arm(manifest=manifest, task=task, config=config,
            arm_id="other-pair-bananloop_full", arm_root=tmp_path / "arm", deadline_epoch=runner.time.time() + 60)


def test_rejects_nonfinite_deadline(tmp_path):
    manifest, task, config = _inputs(tmp_path)
    with pytest.raises(ValueError, match="finite epoch"):
        full_arm_worker.run_full_arm(manifest=manifest, task=task, config=config,
            arm_id="are-01-bananloop_full", arm_root=tmp_path / "arm", deadline_epoch=float("inf"))
