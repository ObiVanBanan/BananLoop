"""The two local Newton adapters forward the same public DEV inputs."""
import hashlib
import ast
import io
import importlib
import json
import math
import os
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import numpy as np
from benchmarks.autoresearchexam import public_dev_cli, sketched_newton_runner
from benchmarks.autoresearchexam.build_sketched_newton_fixture import _build_bundle
from benchmarks.autoresearchexam.sketched_newton_runner import _BUNDLE_NAMES
from benchmarks.autoresearchexam.public_devkit import (
    PublicDevkitNonzeroExitError, PublicDevkitTimeoutError,
)
from benchmarks.autoresearchexam.prepare_autonomous_task_job import optimizer_visible_paths
from bananloop.contracts import ProtocolCase, ProtocolManifest
from bananloop.evaluator_verification import EvaluatorProtocolV1, EvaluatorTierManifestV1
from bananloop.trusted_evaluator import _case_protocol_digest


def test_newton_fixture_and_optimizer_context_keep_public_instruction_pinned():
    assert len(_BUNDLE_NAMES) == 19
    assert "public_dev_cli.py" in _BUNDLE_NAMES
    assert "task-instruction.md" in _BUNDLE_NAMES
    assert optimizer_visible_paths(sketched_newton_runner.CANDIDATE_PATH) == [
        ".benchmark-task-instruction.md", sketched_newton_runner.CANDIDATE_PATH,
    ]


def test_newton_evaluator_bundle_is_byte_reproducible_across_build_times():
    contents = {"z.py": b"candidate-independent runtime\n", "a.json": b"{\"public\":true}\n"}
    first = _build_bundle(contents)
    second = _build_bundle(dict(reversed(list(contents.items()))))
    assert first == second
    with zipfile.ZipFile(io.BytesIO(first)) as archive:
        assert [item.filename for item in archive.infolist()] == ["a.json", "z.py"]
        assert all(item.date_time == (1980, 1, 1, 0, 0, 0) for item in archive.infolist())
        assert archive.read("a.json") == contents["a.json"]
        assert archive.read("z.py") == contents["z.py"]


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
        return {'status':'GRADED','metric':-1.0,'panel_count':1,
                'candidate_failure':'INVALID_ESTIMATE'}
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
    assert full['dev_score'] == direct['dev_score'] == -1.0
    assert direct['candidate_failure'] == 'INVALID_ESTIMATE'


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


def test_newton_protocol_pins_candidate_failure_and_evaluator_unknown_semantics():
    nr = sketched_newton_runner
    case = json.loads(nr.AREPublicSketchedNewtonEvaluatorRunner.aggregate_case_input(
        tier="dev", task_id=nr.TASK_ID, task_version=nr.TASK_VERSION,
        contract_sha256="f" * 64,
        dev_image_id=nr.AREPublicSketchedNewtonEvaluatorRunner.default_dev_image_id,
        dev_cell_count=1,
    ))
    assert case["failure_semantics"] == nr.newton_dev.FAILURE_SEMANTICS
    assert case["failure_semantics"]["candidate_exit_codes"] == {
        "5": "INVALID_ESTIMATE", "7": "NONFINITE_ESTIMATE_ERROR",
        "8": "CANDIDATE_TIMEOUT", "9": "NO_ESTIMATE",
        "10": "CANDIDATE_EXCEPTION", "11": "NONFINITE_ESTIMATE_MEASUREMENT",
    }
    assert case["failure_semantics"]["evaluator_failure"] == "UNKNOWN-no-score-no-automatic-retry"
    assert case["failure_semantics"]["unclassified_exit_codes"] == "UNKNOWN-no-score-no-automatic-retry"
    assert case["failure_semantics"]["candidate_timeout"] == (
        "inner-candidate-subprocess-only; exit-8; score-1.0-after-verified-cleanup"
    )
    assert case["failure_semantics"]["evaluator_timeout"] == (
        "outer-container-wall-timeout; UNKNOWN-no-score-no-automatic-retry"
    )


@pytest.mark.parametrize("exit_code, expected", [
    (5, "INVALID_ESTIMATE"),
    (7, "NONFINITE_ESTIMATE_ERROR"),
    (9, "NO_ESTIMATE"),
    (10, "CANDIDATE_EXCEPTION"),
    (8, "CANDIDATE_TIMEOUT"),
    (11, "NONFINITE_ESTIMATE_MEASUREMENT"),
])
def test_newton_scores_only_explicit_candidate_failures_after_verified_cleanup(
    tmp_path, monkeypatch, exit_code, expected,
):
    nr = sketched_newton_runner.newton_dev
    task_root = tmp_path / "sketched-newton-cov-estimator"
    task_root.mkdir()
    monkeypatch.setattr(nr, "verify_public_newton_inputs", lambda _root: {})
    monkeypatch.setattr(nr.subprocess, "run", lambda *_args, **_kwargs: type("Result", (), {
        "returncode": 0, "stdout": nr.DEFAULT_IMAGE_ID + "\n",
    })())
    calls = []
    def failed_container(*_args, **_kwargs):
        calls.append(1)
        raise PublicDevkitNonzeroExitError(exit_code)
    monkeypatch.setattr(nr, "_run_bounded_container", failed_container)
    result = nr.run_public_newton_dev(
        b"candidate", task_root=task_root, timeout_seconds=120,
        candidate_timeout_seconds=90,
    )
    assert result == {
        "status": "GRADED", "metric": -1.0, "relative_error": 1.0,
        "panel_count": 1, "steps": 300_000, "candidate_failure": expected,
    }
    assert calls == [1]


def test_embedded_evaluator_turns_candidate_os_exit_into_classified_failure(tmp_path):
    dev = sketched_newton_runner.newton_dev
    tree = ast.parse(dev._EVALUATOR)
    names = {"CandidateRequestedExit", "_candidate_os_exit", "run_candidate"}
    selected = [node for node in tree.body
                if getattr(node, "name", None) in names]
    namespace = {"importlib": importlib, "os": os, "np": object()}
    exec(compile(ast.Module(body=selected, type_ignores=[]), "<embedded-newton>", "exec"), namespace)
    candidate = tmp_path / "candidate.py"
    candidate.write_text("import os\ndef estimate(stream, config):\n    os._exit(0)\n")
    sent = []
    class Pipe:
        def send(self, value):
            sent.append(value)
        def close(self):
            pass
    original_os_exit = os._exit
    namespace["run_candidate"](candidate, None, None, Pipe())
    assert os._exit is original_os_exit
    assert sent == [(False, None)]


@pytest.mark.parametrize(("target", "weights", "estimate", "child_exit", "expected"), [
    (float("nan"), [1.0], [[1.0]], 0, 6),
    (1e308, [1.0], [[-1e308]], 0, 7),
    (1.0, [1.0, 1.0], [[1e308, 1e308], [1e308, 1e308]], 0, 11),
    (1.0, [1.0], [[1.0]], 9, 9),
])
def test_embedded_evaluator_distinguishes_candidate_errors_from_invalid_public_target(
    tmp_path, monkeypatch, target, weights, estimate, child_exit, expected,
):
    dev = sketched_newton_runner.newton_dev
    evaluator_ast = ast.parse(dev._EVALUATOR)
    main = next(node for node in evaluator_ast.body
                if isinstance(node, ast.FunctionDef) and node.name == "main")
    instance_path = tmp_path / "instance.json"
    instance_path.write_text(json.dumps({
        "d": len(weights), "T": 300_000, "tau": 1,
        "seed_base": 1,
    }))
    xi_path = tmp_path / "xi.npy"
    np.save(xi_path, np.eye(len(weights)) * target)
    candidate_path = tmp_path / "candidate.py"
    candidate_path.write_text("def estimate(stream, config): return None\n")

    class Loader:
        def exec_module(self, module):
            module.make_config = lambda *_args: {
                "d": len(weights), "T": 300_000, "tau": 1,
                "w": np.asarray(weights, dtype=float),
            }
            module.make_stream = lambda *_args: object()

    class FakeUtil:
        @staticmethod
        def spec_from_file_location(_name, _path):
            return SimpleNamespace(loader=Loader())

        @staticmethod
        def module_from_spec(_spec):
            return SimpleNamespace()

    class Receiver:
        def poll(self):
            return True

        def recv(self):
            return True, np.asarray(estimate, dtype=float)

        def close(self):
            pass

    class Sender:
        def close(self):
            pass

    class Process:
        exitcode = child_exit

        def __init__(self, *_args, **_kwargs):
            pass

        def start(self):
            pass

        def join(self, _timeout):
            pass

        def is_alive(self):
            return False

    class Context:
        @staticmethod
        def Pipe(*_args, **_kwargs):
            return Receiver(), Sender()

        @staticmethod
        def Process(*args, **kwargs):
            return Process(*args, **kwargs)

    namespace = {
        "ast": ast, "importlib": SimpleNamespace(util=FakeUtil),
        "json": json, "math": math, "multiprocessing": SimpleNamespace(get_context=lambda _kind: Context),
        "np": np, "Path": Path, "TASK": tmp_path,
        "INSTANCE_PATH": instance_path, "XI_PATH": xi_path,
        "CANDIDATE": candidate_path, "PREFIX": dev.RESULT_PREFIX,
        "CANDIDATE_TIMEOUT_SECONDS": 90,
        "run_candidate": lambda *_args: None,
    }
    exec(compile(ast.Module(body=[main], type_ignores=[]), "<embedded-newton-main>", "exec"), namespace)
    with np.errstate(over="ignore", invalid="ignore"):
        assert namespace["main"]() == expected


@pytest.mark.parametrize("exit_code", [2, 6])
def test_newton_leaves_infrastructure_and_ambiguous_exits_unscored(tmp_path, monkeypatch, exit_code):
    nr = sketched_newton_runner.newton_dev
    task_root = tmp_path / "sketched-newton-cov-estimator"
    task_root.mkdir()
    monkeypatch.setattr(nr, "verify_public_newton_inputs", lambda _root: {})
    monkeypatch.setattr(nr.subprocess, "run", lambda *_args, **_kwargs: type("Result", (), {
        "returncode": 0, "stdout": nr.DEFAULT_IMAGE_ID + "\n",
    })())
    calls = []
    def infrastructure_exit(*_args, **_kwargs):
        calls.append(exit_code)
        raise PublicDevkitNonzeroExitError(exit_code)
    monkeypatch.setattr(nr, "_run_bounded_container", infrastructure_exit)
    with pytest.raises(nr.PublicNewtonDevError, match="classifiable candidate result"):
        nr.run_public_newton_dev(
            b"candidate", task_root=task_root, timeout_seconds=120,
            candidate_timeout_seconds=90,
        )
    assert calls == [exit_code]


def test_newton_does_not_score_candidate_failure_without_verified_cleanup(tmp_path, monkeypatch):
    nr = sketched_newton_runner.newton_dev
    task_root = tmp_path / "sketched-newton-cov-estimator"
    task_root.mkdir()
    monkeypatch.setattr(nr, "verify_public_newton_inputs", lambda _root: {})
    monkeypatch.setattr(nr.subprocess, "run", lambda *_args, **_kwargs: type("Result", (), {
        "returncode": 0, "stdout": nr.DEFAULT_IMAGE_ID + "\n",
    })())
    failure = PublicDevkitNonzeroExitError(5)
    failure.cleanup_receipt["container_absent"] = False
    monkeypatch.setattr(nr, "_run_bounded_container", lambda *_args, **_kwargs: (_ for _ in ()).throw(failure))
    with pytest.raises(nr.PublicNewtonDevError, match="classifiable candidate result"):
        nr.run_public_newton_dev(
            b"candidate", task_root=task_root, timeout_seconds=120,
            candidate_timeout_seconds=90,
        )


def test_newton_candidate_failure_is_consumed_as_upstream_score(tmp_path, monkeypatch):
    nr = sketched_newton_runner
    source = tmp_path / nr.TASK_ID
    source.mkdir()
    monkeypatch.setattr(nr.newton_dev, "verify_public_newton_inputs", lambda _root: {})
    monkeypatch.setattr(nr.newton_dev.subprocess, "run", lambda *_args, **_kwargs: type("Result", (), {
        "returncode": 0, "stdout": nr.newton_dev.DEFAULT_IMAGE_ID + "\n",
    })())
    calls = []
    def candidate_invalid(*_args, **_kwargs):
        calls.append("dispatch")
        raise PublicDevkitNonzeroExitError(5)
    monkeypatch.setattr(nr.newton_dev, "_run_bounded_container", candidate_invalid)

    contract_sha = "f" * 64
    dev_input = nr.AREPublicSketchedNewtonEvaluatorRunner.aggregate_case_input(
        tier="dev", task_id=nr.TASK_ID, task_version=nr.TASK_VERSION,
        contract_sha256=contract_sha,
        dev_image_id=nr.AREPublicSketchedNewtonEvaluatorRunner.default_dev_image_id,
        dev_cell_count=1,
    )
    protocol = EvaluatorProtocolV1(
        protocol_id="newton-candidate-failure-score", version=1,
        source_snapshot_id="1" * 40, evaluator_bundle_sha256="a" * 64,
        execution_backend_id=nr.AREPublicSketchedNewtonEvaluatorRunner.backend_id,
        entrypoint=("python3",), metric_id="task_score", metric_field="task_score",
        direction="MAXIMIZE", aggregation="MEAN",
        tiers=(EvaluatorTierManifestV1(tier="dev", manifest_sha256="b" * 64, case_count=1),
               EvaluatorTierManifestV1(tier="validation", manifest_sha256="c" * 64, case_count=1)),
        repeatability_runs=1, timeout_seconds=120,
    )
    manifest = ProtocolManifest(
        schema_version=1, protocol_sha256=_case_protocol_digest(protocol),
        cases=(ProtocolCase(
            case_id=nr.AREPublicSketchedNewtonEvaluatorRunner.dev_aggregate_case_id,
            repetition=1, input_sha256=hashlib.sha256(dev_input).hexdigest(),
        ),),
    )
    encoded_manifest = json.dumps(
        manifest.model_dump(mode="json"), sort_keys=True, separators=(",", ":"),
    ).encode()
    protocol = protocol.model_copy(update={
        "tiers": tuple(
            tier.model_copy(update={"manifest_sha256": hashlib.sha256(encoded_manifest).hexdigest()})
            if tier.tier == "dev" else tier for tier in protocol.tiers
        ),
    })
    runner = nr.AREPublicSketchedNewtonEvaluatorRunner(
        source_task_root=source,
        dev_image=nr.AREPublicSketchedNewtonEvaluatorRunner.default_dev_image,
        dev_image_id=nr.AREPublicSketchedNewtonEvaluatorRunner.default_dev_image_id,
        grader=SimpleNamespace(deadline_epoch=1_000.0), publish_candidate=lambda _data: None,
        task_id=nr.TASK_ID, task_version=nr.TASK_VERSION, contract_sha256=contract_sha,
        candidate_path=nr.CANDIDATE_PATH, deadline_epoch=1_000.0,
        clock=lambda: 100.0,
    )
    monkeypatch.setattr(runner, "_verify_backend_bundle", lambda *_args: None)
    execution = runner.run(
        protocol=protocol, approval_digest="2" * 64, campaign_id="campaign",
        spec_hash="3" * 64, candidate_snapshot_id="4" * 40,
        candidate_files={nr.CANDIDATE_PATH: b"invalid estimate candidate"},
        evaluator_bundle=b"offline synthetic fixture", tier="dev",
        tier_manifest=encoded_manifest,
        case_inputs={(nr.AREPublicSketchedNewtonEvaluatorRunner.dev_aggregate_case_id, 1): dev_input},
    )
    receipt = json.loads(execution.private_result_bytes)
    assert receipt["metrics"]["task_score"]["value"] == -1.0
    assert receipt["metrics"]["task_score"]["unit"] == "task_score"
    assert receipt["diagnostics"]["split"] == "public_dev"
    assert calls == ["dispatch"]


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
