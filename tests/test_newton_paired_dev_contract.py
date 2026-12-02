"""The two local Newton adapters forward the same public DEV inputs."""
import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from benchmarks.autoresearchexam import public_dev_cli, sketched_newton_runner
from benchmarks.autoresearchexam.sketched_newton_runner import _BUNDLE_NAMES
from benchmarks.autoresearchexam.public_devkit import (
    PublicDevkitNonzeroExitError, PublicDevkitTimeoutError,
)
from bananloop.trusted_evaluator import TrustedPublicEvaluatorFailure
from benchmarks.autoresearchexam.prepare_autonomous_task_job import optimizer_visible_paths


def test_newton_fixture_and_optimizer_context_keep_public_instruction_pinned():
    assert len(_BUNDLE_NAMES) == 19
    assert "public_dev_cli.py" in _BUNDLE_NAMES
    assert "task-instruction.md" in _BUNDLE_NAMES
    assert optimizer_visible_paths(sketched_newton_runner.CANDIDATE_PATH) == [
        ".benchmark-task-instruction.md", sketched_newton_runner.CANDIDATE_PATH,
    ]


def test_newton_direct_and_full_forward_same_scoring_inputs(tmp_path, monkeypatch):
    cli = public_dev_cli
    nr = sketched_newton_runner
    task_id = nr.TASK_ID
    instruction = b'public instruction'
    task_toml = b'public task'
    source = tmp_path / task_id
    source.mkdir()
    (source / 'instruction.md').write_bytes(instruction)
    (source / 'task.toml').write_bytes(task_toml)
    workspace = tmp_path / 'workspace'
    candidate = workspace / nr.CANDIDATE_PATH
    candidate.parent.mkdir(parents=True)
    candidate.write_bytes(b'def estimate(): pass\n')
    monkeypatch.chdir(workspace)
    real_read_text = Path.read_text
    def catalogue_or_file(path, *args, **kwargs):
        if path.name == 'task-catalogue.json':
            return json.dumps({'tasks':[{'task_id':task_id,'adapter':{'candidate_path':nr.CANDIDATE_PATH},
                'instruction_sha256':hashlib.sha256(instruction).hexdigest(),
                'task_sha256':hashlib.sha256(task_toml).hexdigest(),
                'public_dev_image':nr.AREPublicSketchedNewtonEvaluatorRunner.default_dev_image,
                'public_dev_image_id':nr.AREPublicSketchedNewtonEvaluatorRunner.default_dev_image_id}]})
        return real_read_text(path, *args, **kwargs)
    monkeypatch.setattr(Path,'read_text',catalogue_or_file)
    calls=[]; captured={}
    def score(data, **kwargs):
        kwargs.setdefault('docker_binary','docker'); calls.append((data,kwargs))
        return {'status':'GRADED','metric':-0.125,'panel_count':1}
    def init(_self, **kwargs): captured.update(kwargs)
    with patch.object(nr.newton_dev,'verify_public_newton_inputs',return_value={}), \
         patch.object(nr.newton_dev,'run_public_newton_dev',side_effect=score), \
         patch.object(nr.AREPublicEvaluatorRunner,'__init__',init):
        runner=nr.AREPublicSketchedNewtonEvaluatorRunner(source_task_root=source,
            dev_image=nr.AREPublicSketchedNewtonEvaluatorRunner.default_dev_image,
            dev_image_id=nr.AREPublicSketchedNewtonEvaluatorRunner.default_dev_image_id)
        full=captured['evaluate_dev'](candidate.read_bytes(),120)
        direct=cli.score(task_id=task_id,candidate_path=Path(nr.CANDIDATE_PATH),source_task=source,
            image=runner.default_dev_image,image_id=runner.default_dev_image_id,timeout_seconds=3600)
    assert calls[0] == calls[1]
    assert calls[0][1]["timeout_seconds"] == nr.PUBLIC_DEV_EVALUATOR_TIMEOUT_SECONDS == 120
    assert calls[0][1]["candidate_timeout_seconds"] == nr.PUBLIC_DEV_CANDIDATE_TIMEOUT_SECONDS == 90
    assert full['dev_score'] == direct['dev_score']
    assert full['dev_cells'] == direct['dev_cells']


def test_newton_public_timeout_keeps_typed_failure_without_container_output(tmp_path, monkeypatch):
    nr = sketched_newton_runner
    source = tmp_path / nr.TASK_ID
    source.mkdir()
    monkeypatch.setattr(nr.newton_dev, "verify_public_newton_inputs", lambda _root: {})
    monkeypatch.setattr(
        nr.newton_dev.subprocess, "run",
        lambda *_args, **_kwargs: type("Result", (), {
            "returncode": 0, "stdout": nr.newton_dev.DEFAULT_IMAGE_ID + "\n",
        })(),
    )
    monkeypatch.setattr(
        nr.newton_dev, "_run_bounded_container",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            PublicDevkitTimeoutError("public ARE DEV container timed out")
        ),
    )

    with pytest.raises(PublicDevkitTimeoutError, match="timed out") as raised:
        nr.newton_dev.run_public_newton_dev(
            b"candidate source", task_root=source, timeout_seconds=120,
        )
    assert "candidate source" not in str(raised.value)


def test_newton_scorer_uses_90_second_candidate_cap_inside_120_second_wall(tmp_path, monkeypatch):
    nr = sketched_newton_runner.newton_dev
    task_root = tmp_path / "sketched-newton-cov-estimator"
    task_root.mkdir()
    monkeypatch.setattr(nr, "verify_public_newton_inputs", lambda _root: {})
    monkeypatch.setattr(nr.subprocess, "run", lambda *_args, **_kwargs: type("Result", (), {
        "returncode": 0, "stdout": nr.DEFAULT_IMAGE_ID + "\n",
    })())
    observed = {}
    def bounded(command, **kwargs):
        observed.update(command=command, **kwargs)
        return nr.RESULT_PREFIX + json.dumps({
            "status": "GRADED", "panel_count": 1, "steps": 300_000,
            "negative_relative_error": 0.0, "relative_error": 0.0,
        })
    monkeypatch.setattr(nr, "_run_bounded_container", bounded)
    result = nr.run_public_newton_dev(
        b"candidate", task_root=task_root, timeout_seconds=120,
        candidate_timeout_seconds=90,
    )
    assert result["status"] == "GRADED"
    assert observed["timeout_seconds"] <= 120
    assert observed["command"][-1] == "90"
    assert observed["raise_on_nonzero"] is True


@pytest.mark.parametrize("exit_code, expected", [
    (5, "PUBLIC_DEV_CANDIDATE_ERROR"),
    (10, "PUBLIC_DEV_CANDIDATE_ERROR"),
    (8, "PUBLIC_DEV_CANDIDATE_TIMEOUT"),
])
def test_newton_classifies_only_explicit_candidate_exit_codes(
    tmp_path, monkeypatch, exit_code, expected,
):
    nr = sketched_newton_runner.newton_dev
    task_root = tmp_path / "sketched-newton-cov-estimator"
    task_root.mkdir()
    monkeypatch.setattr(nr, "verify_public_newton_inputs", lambda _root: {})
    monkeypatch.setattr(nr.subprocess, "run", lambda *_args, **_kwargs: type("Result", (), {
        "returncode": 0, "stdout": nr.DEFAULT_IMAGE_ID + "\n",
    })())
    monkeypatch.setattr(
        nr, "_run_bounded_container",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            PublicDevkitNonzeroExitError(exit_code)
        ),
    )
    with pytest.raises(TrustedPublicEvaluatorFailure) as raised:
        nr.run_public_newton_dev(
            b"candidate", task_root=task_root, timeout_seconds=120,
            candidate_timeout_seconds=90,
        )
    assert raised.value.failure_detail == expected


def test_newton_leaves_unrecognized_exit_as_evaluator_failure(tmp_path, monkeypatch):
    nr = sketched_newton_runner.newton_dev
    task_root = tmp_path / "sketched-newton-cov-estimator"
    task_root.mkdir()
    monkeypatch.setattr(nr, "verify_public_newton_inputs", lambda _root: {})
    monkeypatch.setattr(nr.subprocess, "run", lambda *_args, **_kwargs: type("Result", (), {
        "returncode": 0, "stdout": nr.DEFAULT_IMAGE_ID + "\n",
    })())
    monkeypatch.setattr(
        nr, "_run_bounded_container",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            PublicDevkitNonzeroExitError(9)
        ),
    )
    with pytest.raises(nr.PublicNewtonDevError, match="classifiable candidate result"):
        nr.run_public_newton_dev(
            b"candidate", task_root=task_root, timeout_seconds=120,
            candidate_timeout_seconds=90,
        )


def test_newton_adapter_rejects_mismatched_evaluator_wall_timeout(tmp_path, monkeypatch):
    nr = sketched_newton_runner
    source = tmp_path / nr.TASK_ID
    source.mkdir()
    monkeypatch.setattr(nr.newton_dev, "verify_public_newton_inputs", lambda _root: {})
    captured = {}
    monkeypatch.setattr(nr.AREPublicEvaluatorRunner, "__init__",
                        lambda _self, **kwargs: captured.update(kwargs))
    runner = nr.AREPublicSketchedNewtonEvaluatorRunner(
        source_task_root=source, dev_image=nr.AREPublicSketchedNewtonEvaluatorRunner.default_dev_image,
        dev_image_id=nr.AREPublicSketchedNewtonEvaluatorRunner.default_dev_image_id,
    )
    with pytest.raises(nr.TrustedEvaluatorError, match="wall timeout must be exactly 120"):
        captured["evaluate_dev"](b"candidate", 90)


def test_newton_public_instruction_aligns_failure_and_reward_contract():
    import hashlib
    from benchmarks.autoresearchexam import public_sketched_newton_dev as dev

    instruction_path = (
        Path(__file__).parents[1] / "benchmarks/autoresearchexam/public-task-material/selected"
        / "sketched-newton-cov-estimator/instruction.md"
    )
    instruction = instruction_path.read_bytes()
    text = instruction.decode("utf-8")
    assert hashlib.sha256(instruction).hexdigest() == dev.INSTRUCTION_SHA256
    assert "does not produce a numeric task error or score" in text
    assert "scoreless `UNKNOWN`" in text
    assert "no automatic" in text and "no inferred numeric penalty" in text
    assert "`task_score = -task_error`" in text
