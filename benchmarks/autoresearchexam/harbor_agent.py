"""Harbor BaseAgent bridge that runs one frozen BananLoop v2 Optimization child.

This is an execution adapter, not a direct-writing benchmark agent. The child
campaign, role registry, and independently approved protocol must already be
prepared. Its frozen Optimization runtime iterates candidates inside that
child, stopping at the five-candidate cap or persisted one-hour deadline.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import os
import shlex
import tempfile
import time
from argparse import Namespace
from concurrent.futures import TimeoutError as FutureTimeout
from pathlib import Path
from pathlib import PurePosixPath
from types import SimpleNamespace
from typing import Any, Mapping
from uuid import uuid4

from harbor.agents.base import BaseAgent
from harbor.agents.capabilities import AgentCapabilities
from harbor.agents.options import AgentOptions
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from pydantic import Field

from bananloop.trusted_evaluator import TrustedEvaluatorError
from bananloop.evaluator_fixture import EvaluatorFixtureV1
from bananloop.v2_optimization_cli import run_v2_optimize

from .optimization_runner import AREPublicEvaluatorRunner
from .sopcc_runner import AREPublicSOPCCEvaluatorRunner
from .carps_runner import AREPublicCARPSEvaluatorRunner
from .dctabeval_runner import AREPublicDCTABEvalEvaluatorRunner
from .shortest_ci_runner import AREPublicShortestCIEvaluatorRunner
from .sketched_newton_runner import AREPublicSketchedNewtonEvaluatorRunner
from .labelrisk_runner import AREPublicLabelRiskEvaluatorRunner
from .cpudecoder_runner import AREPublicCPUDecoderEvaluatorRunner
from .cpu_llm_runner import AREPublicCPULLMEvaluatorRunner
from .covtype_runner import AREPublicCovTypeEvaluatorRunner
from .public_task_evaluator import (
    AREACTPublicEvaluatorRunner, ARECausalPFNPublicEvaluatorRunner,
    AREHiCardPublicEvaluatorRunner, AREPublicTaskEvaluatorRunner,
)
from benchmarks.autonomous_v01.public_task_runner import run_public_task_dev
from .public_sopcc_dev import run_public_sopcc_dev
from .public_shortest_ci_dev import run_public_shortest_ci_dev
from .public_sketched_newton_dev import run_public_newton_dev
from .public_labelrisk_dev import run_public_labelrisk_dev
from .public_cpudecoder_dev import run_public_cpudecoder_dev
from .public_cpu_llm_dev import run_public_cpullm_dev
from .public_covtype_dev import (
    PublicCovTypeDevError, run_public_covtype_dev, verify_proxy_panel,
)
from .public_mcp_contract import validate_public_mcp_contract
from .prepare_autonomous_task_job import optimizer_instruction_path
from .public_grader import PublicAREGrader
from .public_devkit import run_public_devkit
from .campaign_binding import require_frozen_optimization_child


_MCP_CLIENT = Path(__file__).with_name("are_public_mcp_client.py")
_REMOTE_MCP_CLIENT = "/tmp/bananloop_are_public_mcp_client.py"
_PUBLIC_OUTPUT = "/app/output/impute.py"
_CANDIDATE_PATH = "benchmarks/autoresearchexam/solutions/impute.py"
_SOPCC_PUBLIC_OUTPUT = "/app/solution/policy.py"
_SOPCC_CANDIDATE_PATH = "benchmarks/autoresearchexam/solutions/sopcc/policy.py"
_CARPS_PUBLIC_OUTPUT = "/app/output/select_subset.py"
_CARPS_CANDIDATE_PATH = "benchmarks/autoresearchexam/solutions/carps/select_subset.py"
_DCTAB_PUBLIC_OUTPUT = "/app/output/solution.py"
_DCTAB_CANDIDATE_PATH = "benchmarks/autoresearchexam/solutions/dctabeval/solution.py"
_SHORTEST_CI_PUBLIC_OUTPUT = "/app/output/interval.py"
_SHORTEST_CI_CANDIDATE_PATH = "benchmarks/autoresearchexam/solutions/shortest_valid_ci/interval.py"
_NEWTON_PUBLIC_OUTPUT = "/app/output/estimator.py"
_NEWTON_CANDIDATE_PATH = "benchmarks/autoresearchexam/solutions/sketched_newton/estimator.py"
_LABELRISK_PUBLIC_OUTPUT = "/app/output/estimator.py"
_LABELRISK_CANDIDATE_PATH = "benchmarks/autoresearchexam/solutions/label_risk/estimator.py"
_CPUDECODER_PUBLIC_OUTPUT = "/app/output/executor.py"
_CPUDECODER_CANDIDATE_PATH = "benchmarks/autoresearchexam/solutions/cpu_decoder/executor.py"
_CPULLM_PUBLIC_OUTPUT = "/app/output/engine.py"
_CPULLM_CANDIDATE_PATH = "benchmarks/autoresearchexam/solutions/cpu_llm/engine.py"
_COVTYPE_PUBLIC_OUTPUT = "/app/output/policy.py"
_COVTYPE_CANDIDATE_PATH = "benchmarks/autoresearchexam/solutions/covtype/policy.py"
_PUBLIC_OUTPUT_ALLOWLIST = {
    _PUBLIC_OUTPUT, _SOPCC_PUBLIC_OUTPUT, _CARPS_PUBLIC_OUTPUT,
    _DCTAB_PUBLIC_OUTPUT, _SHORTEST_CI_PUBLIC_OUTPUT, _NEWTON_PUBLIC_OUTPUT,
    _LABELRISK_PUBLIC_OUTPUT,
    _CPUDECODER_PUBLIC_OUTPUT,
    _CPULLM_PUBLIC_OUTPUT,
    _COVTYPE_PUBLIC_OUTPUT,
    "/app/solution/impute.py", "/app/output/estimator.py",
    "/app/output/encoder.py",
}


_JSON_PUBLIC_DEV_ADAPTERS = {
    "act-tensor-public-v1", "causalpfn-public-v1", "hicard-public-v1",
}
_LOCAL_PUBLIC_DEV_ADAPTERS = _JSON_PUBLIC_DEV_ADAPTERS | {
    "imputation-public-v2", "carps-public-v1", "cpudecoder-public-v1",
    "cpu-llm-public-v1", "dctabeval-public-v1", "labelrisk-public-v1",
    "shortest-ci-public-v1", "sketched-newton-public-v1", "sopcc-public-v1",
}


class AREBridgeOptions(AgentOptions):
    config_path: str = Field(description="Host-side frozen BananLoop task/campaign config JSON")


class AREBananLoopOptimizationAgent(BaseAgent):
    """Harbor custom agent binding Core Optimization to the task public grader."""

    options_model = AREBridgeOptions
    # Harbor merges task-level MCP servers into custom agents and rejects the
    # trial unless the agent explicitly declares that it can use them. The
    # adapter calls only public grader tools and, during zero-call setup,
    # may discover their schemas; it never exposes private verifier services.
    capabilities = AgentCapabilities(mcp_servers=True)

    def __init__(self, *args: Any, config_path: str | None = None, **kwargs: Any):
        # Preserve the Harbor custom-agent option so BaseAgent validates it
        # against options_model instead of reporting the required field missing.
        super().__init__(*args, config_path=config_path, **kwargs)
        self.config_path = Path(config_path).expanduser().resolve() if config_path else None
        self._mcp_state: dict[str, Any] = {"session_id": None, "request_id": 1}
        self._mcp_probe_metadata: dict[str, Any] = {}
        self._public_output_path = _PUBLIC_OUTPUT

    @staticmethod
    def name() -> str:
        return "bananloop-v2-are-public"

    def version(self) -> str | None:
        return "0.1.0"

    async def setup(self, environment: BaseEnvironment) -> None:
        if self.config_path is None or not self.config_path.is_file() or self.config_path.is_symlink():
            raise RuntimeError("Harbor bridge requires a local nonsymlink config_path")
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        if config.get("local_public_dev_only") is True:
            if config.get("adapter_id") not in _LOCAL_PUBLIC_DEV_ADAPTERS:
                raise RuntimeError("local public DEV mode is not allowlisted for this adapter")
            return
        if not _MCP_CLIENT.is_file() or _MCP_CLIENT.is_symlink():
            raise RuntimeError("public ARE MCP client script is missing or unsafe")
        await environment.upload_file(_MCP_CLIENT, _REMOTE_MCP_CLIENT)

    def _load_config(self, instruction: str) -> dict[str, Any]:
        assert self.config_path is not None
        raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise RuntimeError("Harbor bridge config must be a JSON object")
        contract_probe_only = raw.get("contract_probe_only", False)
        if not isinstance(contract_probe_only, bool):
            raise RuntimeError("contract_probe_only must be a boolean")
        adapter_id = raw.get("adapter_id", "imputation-public-v2")
        local_public_dev_only = raw.get("local_public_dev_only", False)
        if not isinstance(local_public_dev_only, bool):
            raise RuntimeError("local_public_dev_only must be a boolean")
        benchmark_time_only = raw.get("benchmark_time_only", False)
        if not isinstance(benchmark_time_only, bool):
            raise RuntimeError("benchmark_time_only must be a boolean")
        test_only_t2_handoff = raw.get("test_only_t2_promotion_handoff", False)
        if not isinstance(test_only_t2_handoff, bool):
            raise RuntimeError("test-only T2 handoff flag must be a boolean")
        if test_only_t2_handoff and (
                not benchmark_time_only
                or os.environ.get("BANANLOOP_ENABLE_LIVE_TRANSPORT_FAULT")
                != "I_APPROVE_ONE_REAL_REQUEST"
                or os.environ.get("OPENAI_API_KEY")):
            raise RuntimeError("test-only T2 handoff requires the approved subscription Time Only arm")
        if "deadline_cleanup_handoff" in raw and (
                not isinstance(raw["deadline_cleanup_handoff"], bool)
                or (raw["deadline_cleanup_handoff"] and not benchmark_time_only)):
            raise RuntimeError("deadline cleanup handoff is only supported in Time Only")
        if local_public_dev_only and (
                adapter_id not in _LOCAL_PUBLIC_DEV_ADAPTERS or contract_probe_only):
            raise RuntimeError("local public DEV mode requires one allowlisted task adapter")
        required = {
            "repo", "state_dir", "campaign_id", "role_registry", "task_id",
            "task_version", "task_instruction_sha256", "model_call_limit", "timeout_seconds",
            "visible_path", "write_path", "public_dev_image", "public_dev_image_id",
        }
        local_json_fixture = local_public_dev_only and adapter_id in _JSON_PUBLIC_DEV_ADAPTERS
        if not contract_probe_only and not local_json_fixture:
            required |= {"mcp_contract_sha256", "mcp_contract_path"}
        if local_json_fixture:
            required |= {"public_task_root", "public_task_fixture_path",
                         "public_task_fixture_sha256", "public_task_contract_sha256",
                         "public_task_bundle_sha256"}
        if required - set(raw):
            raise RuntimeError("Harbor bridge config is missing required pinned fields")
        repo = Path(raw["repo"]).expanduser().resolve()
        selection_path = repo / "benchmarks/autoresearchexam/task-selection.json"
        selection = json.loads(selection_path.read_text(encoding="utf-8"))
        matches = [task for task in selection.get("tasks", [])
                   if task.get("task_id") == raw["task_id"]]
        if not matches and raw["task_id"] in {
            "act-tensor-sparse-panel-imputation-r2",
            "causalpfn-cate-pehe-ihdp-surfaceb", "hicard-latent-encoder",
        }:
            catalogue_path = repo / "benchmarks/autonomous_v01/task-catalogue.json"
            catalogue = json.loads(catalogue_path.read_text(encoding="utf-8"))
            matches = [task for task in catalogue.get("tasks", [])
                       if task.get("task_id") == raw["task_id"]]
        if len(matches) != 1:
            raise RuntimeError("task ID is not uniquely pinned in the AutoResearchExam shortlist")
        task = matches[0]
        instruction_digest = hashlib.sha256(instruction.encode("utf-8")).hexdigest()
        if (task.get("version") != raw["task_version"]
                or task.get("instruction_sha256") != raw["task_instruction_sha256"]
                or instruction_digest != raw["task_instruction_sha256"]):
            raise RuntimeError("Harbor task instruction or version differs from the pinned shortlist")
        adapter_specs = {
            "imputation-public-v2": (
                "budgeted-imputation-mcar50", _CANDIDATE_PATH, _PUBLIC_OUTPUT,
                AREPublicEvaluatorRunner, AREPublicEvaluatorRunner.default_dev_cell_count,
            ),
            "sopcc-public-v1": (
                "sopcc-online-chance-constrained-policy", _SOPCC_CANDIDATE_PATH,
                _SOPCC_PUBLIC_OUTPUT, AREPublicSOPCCEvaluatorRunner,
                AREPublicSOPCCEvaluatorRunner.default_dev_cell_count,
            ),
            "carps-public-v1": (
                "carps-star-discrepancy-subset-select", _CARPS_CANDIDATE_PATH,
                _CARPS_PUBLIC_OUTPUT, AREPublicCARPSEvaluatorRunner,
                AREPublicCARPSEvaluatorRunner.default_dev_cell_count,
            ),
            "dctabeval-public-v1": (
                "dctabeval-aeac-pooled-cat-statistics", _DCTAB_CANDIDATE_PATH,
                _DCTAB_PUBLIC_OUTPUT, AREPublicDCTABEvalEvaluatorRunner,
                AREPublicDCTABEvalEvaluatorRunner.default_dev_cell_count,
            ),
            "shortest-ci-public-v1": (
                "shortest-valid-ci-l2-ece", _SHORTEST_CI_CANDIDATE_PATH,
                _SHORTEST_CI_PUBLIC_OUTPUT, AREPublicShortestCIEvaluatorRunner,
                AREPublicShortestCIEvaluatorRunner.default_dev_cell_count,
            ),
            "sketched-newton-public-v1": (
                "sketched-newton-cov-estimator", _NEWTON_CANDIDATE_PATH,
                _NEWTON_PUBLIC_OUTPUT, AREPublicSketchedNewtonEvaluatorRunner,
                AREPublicSketchedNewtonEvaluatorRunner.default_dev_cell_count,
            ),
            "labelrisk-public-v1": (
                "label-efficient-risk-estimator", _LABELRISK_CANDIDATE_PATH,
                _LABELRISK_PUBLIC_OUTPUT, AREPublicLabelRiskEvaluatorRunner,
                AREPublicLabelRiskEvaluatorRunner.default_dev_cell_count,
            ),
            "cpudecoder-public-v1": (
                "cpu-decoder-graph-executor", _CPUDECODER_CANDIDATE_PATH,
                _CPUDECODER_PUBLIC_OUTPUT, AREPublicCPUDecoderEvaluatorRunner,
                AREPublicCPUDecoderEvaluatorRunner.default_dev_cell_count,
            ),
            "cpu-llm-public-v1": (
                "cpu-llm-decode-throughput", _CPULLM_CANDIDATE_PATH,
                _CPULLM_PUBLIC_OUTPUT, AREPublicCPULLMEvaluatorRunner,
                AREPublicCPULLMEvaluatorRunner.default_dev_cell_count,
            ),
            "covtype-external-proxy-v1": (
                "budgeted-covtype-dual-market-open", _COVTYPE_CANDIDATE_PATH,
                _COVTYPE_PUBLIC_OUTPUT, AREPublicCovTypeEvaluatorRunner,
                AREPublicCovTypeEvaluatorRunner.default_dev_cell_count,
            ),
            "act-tensor-public-v1": (
                "act-tensor-sparse-panel-imputation-r2",
                "benchmarks/autoresearchexam/solutions/act_tensor/impute.py",
                "/app/solution/impute.py", AREACTPublicEvaluatorRunner, 8,
            ),
            "causalpfn-public-v1": (
                "causalpfn-cate-pehe-ihdp-surfaceb",
                "benchmarks/autoresearchexam/solutions/causalpfn/estimator.py",
                "/app/output/estimator.py", ARECausalPFNPublicEvaluatorRunner, 100,
            ),
            "hicard-public-v1": (
                "hicard-latent-encoder",
                "benchmarks/autoresearchexam/solutions/hicard/encoder.py",
                "/app/output/encoder.py", AREHiCardPublicEvaluatorRunner, 24,
            ),
        }
        if adapter_id not in adapter_specs:
            raise RuntimeError("Harbor bridge adapter_id is not in the pinned allowlist")
        expected_repeatability = (
            AREPublicSOPCCEvaluatorRunner.default_repeatability_runs
            if adapter_id == "sopcc-public-v1"
            else 1 if adapter_id in {"cpudecoder-public-v1", "act-tensor-public-v1",
                                     "causalpfn-public-v1", "hicard-public-v1"} else 2
        )
        repeatability_runs = raw.get("repeatability_runs", expected_repeatability)
        if (isinstance(repeatability_runs, bool) or not isinstance(repeatability_runs, int)
                or not 1 <= repeatability_runs <= 10
                or (adapter_id in {"sopcc-public-v1", "cpudecoder-public-v1"}
                    and repeatability_runs != expected_repeatability)):
            raise RuntimeError("Harbor bridge repeatability differs from the task-pinned public protocol")
        raw["repeatability_runs"] = repeatability_runs
        if benchmark_time_only and adapter_id not in adapter_specs:
            raise RuntimeError("time-only execution requires a pinned AutoResearchExam public adapter")
        expected_task, expected_candidate, expected_output, runner_type, expected_cells = adapter_specs[adapter_id]
        if raw["task_id"] != expected_task:
            raise RuntimeError("Harbor bridge adapter is bound to the wrong task ID")
        if contract_probe_only:
            if raw.get("status_probe_only") is not True or raw.get("model_call_limit") != 0:
                raise RuntimeError("contract discovery requires a zero-call status-only probe")
            raw["mcp_contract_sha256"] = "0" * 64
        elif local_json_fixture:
            spec = AREPublicTaskEvaluatorRunner.spec(adapter_id)
            task_root_arg = Path(raw["public_task_root"]).expanduser()
            if task_root_arg.is_symlink() or not task_root_arg.is_dir() or task_root_arg.name != raw["task_id"]:
                raise RuntimeError("public task root is missing or unsafe")
            task_root = task_root_arg.resolve()
            task_file = task_root / "task.toml"
            instruction_file = task_root / "instruction.md"
            if any(path.is_symlink() or not path.is_file()
                   for path in (task_file, instruction_file)):
                raise RuntimeError("public task source files are missing or unsafe")
            dev_files = AREPublicTaskEvaluatorRunner._public_dev_manifest(task_root, spec["count"])
            expected_task_contract = AREPublicTaskEvaluatorRunner.task_contract_digest(
                adapter_id=adapter_id, task_version=raw["task_version"],
                task_sha256=hashlib.sha256(task_file.read_bytes()).hexdigest(),
                instruction_sha256=hashlib.sha256(instruction_file.read_bytes()).hexdigest(),
                dev_files=dev_files,
            )
            if expected_task_contract != raw["public_task_contract_sha256"]:
                raise RuntimeError("local public task fixture differs from its frozen task contract")
            fixture_path = Path(raw["public_task_fixture_path"]).expanduser()
            fixture = EvaluatorFixtureV1.load(fixture_path)
            bundle = base64.b64decode(fixture.evaluator_bundle_base64, validate=True)
            if (fixture.content_digest() != raw["public_task_fixture_sha256"]
                    or fixture.execution_backend_id != f"autoresearchexam-{adapter_id}"
                    or hashlib.sha256(bundle).hexdigest() != raw["public_task_bundle_sha256"]):
                raise RuntimeError("public task evaluator fixture or bundle digest differs from config")
            raw["public_task_root"] = str(task_root)
            raw["mcp_contract_sha256"] = expected_task_contract
        else:
            contract_path = Path(raw["mcp_contract_path"]).expanduser()
            if contract_path.is_symlink():
                raise RuntimeError("public ARE MCP contract file is missing or unsafe")
            contract_path = contract_path.resolve()
            if not contract_path.is_file() or contract_path.stat().st_size > 128_000:
                raise RuntimeError("public ARE MCP contract file is missing or unsafe")
            contract = json.loads(contract_path.read_text(encoding="utf-8"))
            discovered_names = {
                item.get("name") for item in contract.get("discovered_tools", [])
                if isinstance(item, dict)
            }
            if (contract.get("contract_sha256") != raw["mcp_contract_sha256"]
                    or contract.get("task_id") != raw["task_id"]
                    or contract.get("task_version") != raw["task_version"]
                    or contract.get("task_instruction_sha256") != raw["task_instruction_sha256"]
                    or contract.get("public_endpoint") != "http://grader:8000/mcp"
                    or not {"submit", "result"} <= discovered_names):
                raise RuntimeError("public MCP contract does not match the pinned task or tool allowlist")
            try:
                validate_public_mcp_contract(
                    contract, task_id=raw["task_id"], task_version=raw["task_version"],
                    task_sha256=task["task_sha256"],
                    task_instruction_sha256=raw["task_instruction_sha256"],
                )
            except ValueError as exc:
                raise RuntimeError("public ARE MCP contract digest or task pin is invalid") from exc
        for field in ("model_call_limit", "timeout_seconds"):
            value = raw[field]
            if isinstance(value, bool) or not isinstance(value, int):
                raise RuntimeError(f"{field} must be an integer")
        call_ceiling = 1000 if benchmark_time_only else 20
        if not 0 <= raw["model_call_limit"] <= call_ceiling or not 1 <= raw["timeout_seconds"] <= 300:
            raise RuntimeError("model call or request timeout limit is outside the supported range")
        time_limit = raw.get("time_limit_seconds", 3600)
        if isinstance(time_limit, bool) or not isinstance(time_limit, int) or not 1 <= time_limit <= 3600:
            raise RuntimeError("task time limit must be from 1 to 3600 seconds")
        if benchmark_time_only:
            deadline_epoch = raw.get("deadline_epoch")
            if (isinstance(deadline_epoch, bool) or not isinstance(deadline_epoch, (int, float))
                    or not math.isfinite(deadline_epoch) or deadline_epoch <= time.time()
                    or deadline_epoch > time.time() + 3600.5):
                raise RuntimeError("benchmark arm absolute deadline is missing, expired, or exceeds one hour")
            time_limit = min(time_limit, max(1, int(deadline_epoch - time.time())))
            raw["time_limit_seconds"] = time_limit
        iterations = raw.get("max_candidate_iterations")
        if benchmark_time_only:
            if (iterations is not None or raw["model_call_limit"] != 1000
                    or raw.get("technical_call_ceiling") != 1000
                    or raw.get("technical_step_ceiling") != 1000
                    or raw.get("max_steps") != 1000):
                raise RuntimeError("time-only benchmark technical ceilings differ from the frozen policy")
            max_steps = 1000
        else:
            if (isinstance(iterations, bool) or not isinstance(iterations, int)
                    or not 1 <= iterations <= 5):
                raise RuntimeError("ordinary ARE task driver must enforce one to five candidate iterations")
            max_steps = raw.get("max_steps", 20)
            if (isinstance(max_steps, bool) or not isinstance(max_steps, int)
                    or not 3 * iterations <= max_steps <= 100):
                raise RuntimeError("Harbor max_steps must fund three scheduler steps per candidate")
            if (raw.get("status_probe_only") is not True
                    and raw["model_call_limit"] < 2 * iterations):
                raise RuntimeError("model_call_limit must fund Optimizer and Integration Verifier per candidate")
        if not isinstance(raw["visible_path"], list) or not isinstance(raw["write_path"], list):
            raise RuntimeError("visible_path and write_path must be path arrays")
        if not isinstance(raw.get("status_probe_only", False), bool):
            raise RuntimeError("status_probe_only must be a boolean")
        if raw.get("status_probe_only") is True and raw["model_call_limit"] != 0:
            raise RuntimeError("status-only probe must have a zero model-call limit")
        if any(not isinstance(path, str) for path in (*raw["visible_path"], *raw["write_path"])):
            raise RuntimeError("visible_path and write_path entries must be strings")
        try:
            approved_instruction_path = optimizer_instruction_path(
                repo=repo, task_id=raw["task_id"],
                instruction_sha256=raw["task_instruction_sha256"],
                benchmark_time_only=benchmark_time_only,
                single_full_claim_path=raw.get("single_full_claim_path"),
                single_full_claim_token=raw.get("single_full_claim_token"),
            )
        except ValueError as exc:
            raise RuntimeError(
                "optimizer-visible instruction path differs from the frozen task pin",
            ) from exc
        expected_visible = ([approved_instruction_path, expected_candidate]
                            if approved_instruction_path is not None else [expected_candidate])
        if (raw.get("candidate_path", expected_candidate) != expected_candidate
                or raw.get("public_output_path", expected_output) != expected_output
                or raw["visible_path"] != expected_visible
                or raw["write_path"] != [expected_candidate]
                or raw.get("public_dev_cell_count", expected_cells) != expected_cells):
            raise RuntimeError("Harbor bridge must expose the pinned instruction and allow writes only to the task output")
        # CARPS can use a rebuilt, public-only image whose identity is pinned
        # inside the approved evaluator bundle. The runner verifies that bundle
        # against the frozen protocol before executing DEV; comparing here to
        # the adapter's historical default would reject that valid pin.
        if adapter_id != "carps-public-v1":
            expected_image = getattr(runner_type, "default_dev_image", None)
            if expected_image is not None and raw["public_dev_image"] != expected_image:
                raise RuntimeError("public DEV image tag differs from the task adapter pin")
            expected_image_id = getattr(runner_type, "default_dev_image_id", None)
            if expected_image_id and raw["public_dev_image_id"] != expected_image_id:
                raise RuntimeError("public DEV image ID differs from the task adapter pin")
        if adapter_id in {"carps-public-v1", "dctabeval-public-v1", "sketched-newton-public-v1", "labelrisk-public-v1", "cpudecoder-public-v1", "cpu-llm-public-v1", "covtype-external-proxy-v1", "act-tensor-public-v1", "causalpfn-public-v1", "hicard-public-v1"}:
            task_root = Path(raw.get("public_task_root", "")).expanduser()
            if task_root.is_symlink() or not task_root.is_dir() or task_root.name != raw["task_id"]:
                raise RuntimeError("public task root is missing or does not match the adapter task")
            raw["public_task_root"] = str(task_root.resolve())
        if adapter_id == "covtype-external-proxy-v1":
            proxy_root = Path(raw.get("covtype_proxy_root", "")).expanduser()
            if proxy_root.is_symlink() or not proxy_root.is_dir():
                raise RuntimeError("CovType external proxy root is missing or unsafe")
            try:
                verify_proxy_panel(proxy_root)
            except PublicCovTypeDevError as exc:
                raise RuntimeError("CovType external proxy manifest is invalid") from exc
            raw["covtype_proxy_root"] = str(proxy_root.resolve())
            if raw.get("validation_metric_semantics") != AREPublicCovTypeEvaluatorRunner.validation_metric_semantics:
                raise RuntimeError("CovType validation score semantics are not explicitly pinned")
        if adapter_id == "shortest-ci-public-v1":
            if raw.get("validation_metric_semantics") != AREPublicShortestCIEvaluatorRunner.validation_metric_semantics:
                raise RuntimeError("shortest-CI validation score semantics are not explicitly pinned")
        if adapter_id == "labelrisk-public-v1":
            if raw.get("validation_metric_semantics") != AREPublicLabelRiskEvaluatorRunner.validation_metric_semantics:
                raise RuntimeError("label-risk validation score semantics are not explicitly pinned")
        if adapter_id == "cpudecoder-public-v1":
            if raw.get("validation_metric_semantics") != AREPublicCPUDecoderEvaluatorRunner.validation_metric_semantics:
                raise RuntimeError("CPU-decoder validation score semantics are not explicitly pinned")
        if adapter_id == "cpu-llm-public-v1":
            if raw.get("validation_metric_semantics") != AREPublicCPULLMEvaluatorRunner.validation_metric_semantics:
                raise RuntimeError("CPU LLM validation score semantics are not explicitly pinned")
        self._public_output_path = expected_output
        raw["adapter_id"] = adapter_id
        iterations = raw.get("max_candidate_iterations")
        if benchmark_time_only:
            if iterations is not None or raw.get("time_limit_seconds", 3600) > 3600:
                raise RuntimeError("benchmark bridge must not impose a candidate cap or exceed one hour")
        elif (isinstance(iterations, bool) or not isinstance(iterations, int)
              or not 1 <= iterations <= 5 or raw.get("time_limit_seconds", 3600) > 3600):
            raise RuntimeError("ordinary ARE bridge may run at most five candidates and one hour")
        servers = [item for item in self.mcp_servers if item.name == "are"]
        if local_public_dev_only:
            if servers:
                raise RuntimeError("local public DEV task unexpectedly exposes an ARE MCP server")
        elif (len(servers) != 1 or servers[0].transport != "streamable-http"
              or servers[0].url != "http://grader:8000/mcp"):
            raise RuntimeError("Harbor task lacks the pinned public ARE MCP endpoint")
        raw["repo"] = str(repo)
        raw["state_dir"] = str(Path(raw["state_dir"]).expanduser().resolve())
        return raw

    async def _call_public_tool(
        self, environment: BaseEnvironment, tool: str, arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        if tool not in {"submit", "result", "status", "discover_contract"}:
            raise RuntimeError("ARE bridge only permits public grader tools and read-only contract discovery")
        remote_request = f"/tmp/bananloop_are_request_{uuid4().hex}.json"
        request_body = {
            "tool": tool,
            "arguments": dict(arguments),
            "session_id": self._mcp_state["session_id"],
            "request_id": self._mcp_state["request_id"],
        }
        encoded_request = base64.b64encode(
            json.dumps(request_body, sort_keys=True, separators=(",", ":")).encode("utf-8"),
        ).decode("ascii")
        # Create the request file as the task's agent user. Harbor upload_file
        # preserved NamedTemporaryFile's host mode 0600 but materialized it
        # under another UID, making MCP requests unreadable inside the task.
        write_script = (
            "import base64,os,sys; "
            "fd=os.open(sys.argv[1], os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600); "
            "os.write(fd, base64.b64decode(sys.argv[2], validate=True)); os.close(fd)"
        )
        command = (
            f"python3 -c {shlex.quote(write_script)} {shlex.quote(remote_request)} "
            f"{shlex.quote(encoded_request)} && "
            f"python3 {shlex.quote(_REMOTE_MCP_CLIENT)} {shlex.quote(remote_request)}"
        )
        try:
            result = await environment.exec(command, timeout_sec=125)
            if result.return_code != 0 or not result.stdout:
                error = RuntimeError("ARE public MCP client exited without a sanitized response")
                error.safe_category = "client_exit"
                raise error
            try:
                response = json.loads(result.stdout.strip().splitlines()[-1])
            except (json.JSONDecodeError, IndexError):
                error = RuntimeError("ARE public MCP client response was not valid JSON")
                error.safe_category = "malformed_client_output"
                raise error from None
            if not isinstance(response, dict) or response.get("transport_error"):
                category = response.get("transport_category") if isinstance(response, dict) else None
                if category not in {
                    "http_client_error", "http_server_error", "http_timeout", "network_error",
                    "local_io_error", "oversized_response", "malformed_response", "jsonrpc_error",
                    "tool_error", "missing_structured_result", "invalid_request", "initialize_error",
                    "empty_tool_response", "initialize_client_error", "notification_client_error",
                    "tool_client_error", "request_file_error", "request_shape_error", "tool_not_allowed",
                    "arguments_shape_error", "session_shape_error", "request_id_error",
                    "client_internal_error", "request_file_missing", "request_file_permission",
                    "request_file_encoding_error", "request_json_invalid",
                }:
                    category = "unknown_transport_error"
                error = RuntimeError(f"ARE public MCP call failed ({category})")
                error.safe_category = category
                raise error
            self._mcp_state = {
                "session_id": response.get("session_id"),
                "request_id": response.get("request_id", 1),
            }
            for key in ("protocol_version", "server_info"):
                if response.get(key) is not None:
                    self._mcp_probe_metadata[key] = response[key]
            payload = response.get("result")
            if not isinstance(payload, dict):
                raise RuntimeError("ARE public MCP call returned no sanitized payload")
            return payload
        finally:
            await environment.exec(f"rm -f {shlex.quote(remote_request)}", timeout_sec=5)

    async def _publish_candidate(self, environment: BaseEnvironment, data: bytes) -> None:
        output = PurePosixPath(self._public_output_path)
        if output.as_posix() not in _PUBLIC_OUTPUT_ALLOWLIST:
            raise RuntimeError("ARE candidate output path is outside the adapter allowlist")
        check = await environment.exec(
            f"test -d {shlex.quote(output.parent.as_posix())} && "
            f"test ! -L {shlex.quote(output.as_posix())}",
            timeout_sec=10,
        )
        if check.return_code != 0:
            raise RuntimeError("ARE candidate output path changed or is unsafe")
        with tempfile.NamedTemporaryFile("wb", suffix=".py") as stream:
            stream.write(data)
            stream.flush()
            await environment.upload_file(stream.name, output.as_posix())

    async def run(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext,
    ) -> None:
        raw = self._load_config(instruction)
        benchmark_time_only = raw.get("benchmark_time_only") is True
        test_only_t2_handoff = raw.get("test_only_t2_promotion_handoff") is True
        output = PurePosixPath(self._public_output_path)
        check = await environment.exec(
            f"test -d {shlex.quote(output.parent.as_posix())} && "
            f"test ! -L {shlex.quote(output.as_posix())}", timeout_sec=10,
        )
        if check.return_code != 0:
            raise RuntimeError("ARE output directory or starter file is unavailable")
        if raw.get("status_probe_only") is True:
            discovered_tools = None
            if raw.get("contract_probe_only") is True:
                discovered = await self._call_public_tool(environment, "discover_contract", {})
                discovered_tools = discovered.get("tools")
            status = await self._call_public_tool(environment, "status", {})
            context.metadata = {
                **(context.metadata or {}),
                **({"bananloop_are_contract_probe": {
                    "endpoint": "http://grader:8000/mcp",
                    "protocol_version": self._mcp_probe_metadata.get("protocol_version"),
                    "server": self._mcp_probe_metadata.get("server_info"),
                    "tools": discovered_tools,
                    "submit_called": False, "result_called": False,
                    "model_called": False,
                }} if raw.get("contract_probe_only") is True else {}),
                "bananloop_are_status_probe": {
                    key: status[key] for key in (
                        "status", "submissions", "queued_or_grading",
                        "time_remaining_seconds", "total_budget_seconds",
                    ) if key in status
                },
            }
            return
        try:
            child = require_frozen_optimization_child(raw)
        except ValueError as exc:
            raise RuntimeError(f"Harbor BananLoop child is not ready: {exc}") from None
        local_public_dev_only = raw.get("local_public_dev_only") is True
        if local_public_dev_only != (child.benchmark_integration_tier == "dev"):
            raise RuntimeError("Harbor DEV-only mode differs from the frozen child integration tier")
        loop = asyncio.get_running_loop()
        state_dir = Path(raw["state_dir"])
        state_dir.mkdir(parents=True, exist_ok=True)
        ledger_value = raw.get("public_submission_ledger_path")
        ledger_path = (
            Path(ledger_value).expanduser() if isinstance(ledger_value, str) and ledger_value
            else state_dir / "autoresearchexam-public-submissions.sqlite3"
        )
        if not ledger_path.is_absolute():
            ledger_path = state_dir / ledger_path
        ledger_root = state_dir.resolve()
        ledger_path = ledger_path.absolute()
        try:
            ledger_path.resolve().relative_to(ledger_root)
        except ValueError:
            raise RuntimeError("public submission ledger must remain under its campaign state directory") from None
        probe = ledger_path
        while probe != ledger_root and probe != probe.parent:
            if probe.is_symlink():
                raise RuntimeError("public submission ledger path must not contain symlinks")
            probe = probe.parent
        if ledger_path.is_symlink():
            raise RuntimeError("public submission ledger path must not contain symlinks")
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        if local_public_dev_only:
            started_epoch = time.time()
            grader = SimpleNamespace(
                started_epoch=started_epoch,
                deadline_epoch=(raw["deadline_epoch"] if benchmark_time_only
                                else started_epoch + raw.get("time_limit_seconds", 3600)),
                task_id=raw["task_id"], contract_sha256=raw["mcp_contract_sha256"],
                repeatability_runs=raw["repeatability_runs"],
                candidate_iterations_used=0, last_transport_failure_category=None,
                submission_summary=lambda: {"submissions": 0, "graded": 0, "pending": 0},
            )
        else:
            remaining_time = raw.get("time_limit_seconds", 3600)
            inherited_deadline = raw.get("deadline_epoch") if benchmark_time_only else None
            if benchmark_time_only:
                remaining_time = min(remaining_time, max(1, int(inherited_deadline - time.time())))
            grader = PublicAREGrader(
                ledger_path,
                task_id=raw["task_id"],
                contract_sha256=raw["mcp_contract_sha256"],
                repeatability_runs=raw["repeatability_runs"],
                time_limit_seconds=remaining_time,
                max_candidate_iterations=1000 if benchmark_time_only else 5,
                deadline_epoch=inherited_deadline,
                call_tool=lambda name, args: asyncio.run_coroutine_threadsafe(
                    self._call_public_tool(environment, name, args), loop,
                ).result(timeout=130),
            )

        def publish_candidate(data: bytes) -> None:
            future = asyncio.run_coroutine_threadsafe(
                self._publish_candidate(environment, data), loop,
            )
            try:
                future.result(timeout=60)
            except FutureTimeout:
                # Upload outcome is not a public grading dispatch. Do not hide
                # the uncertainty, but a new task runner may safely reconcile
                # the current output hash before any submit is attempted.
                raise RuntimeError("candidate upload did not finish within 60 seconds") from None

        args = Namespace(
            repo=raw["repo"], state_dir=raw["state_dir"],
            campaign_id=raw["campaign_id"], role_registry=raw["role_registry"],
            visible_path=raw["visible_path"], write_path=raw["write_path"],
            approve_up_to_calls=raw["model_call_limit"],
            max_steps=raw.get("max_steps", 20), timeout_seconds=raw["timeout_seconds"],
            task_deadline_epoch=grader.deadline_epoch,
            benchmark_time_only=benchmark_time_only,
            single_full_claim_path=raw.get("single_full_claim_path"),
            single_full_claim_token=raw.get("single_full_claim_token"),
            approve_live_transport_fault=test_only_t2_handoff,
        )

        def runner_factory(protocol: Any) -> Any:
            adapter_id = raw["adapter_id"]
            runner_types = {
                "imputation-public-v2": AREPublicEvaluatorRunner,
                "sopcc-public-v1": AREPublicSOPCCEvaluatorRunner,
                "carps-public-v1": AREPublicCARPSEvaluatorRunner,
                "dctabeval-public-v1": AREPublicDCTABEvalEvaluatorRunner,
                "shortest-ci-public-v1": AREPublicShortestCIEvaluatorRunner,
                "sketched-newton-public-v1": AREPublicSketchedNewtonEvaluatorRunner,
                "labelrisk-public-v1": AREPublicLabelRiskEvaluatorRunner,
                "cpudecoder-public-v1": AREPublicCPUDecoderEvaluatorRunner,
                "cpu-llm-public-v1": AREPublicCPULLMEvaluatorRunner,
                "covtype-external-proxy-v1": AREPublicCovTypeEvaluatorRunner,
                "act-tensor-public-v1": AREACTPublicEvaluatorRunner,
                "causalpfn-public-v1": ARECausalPFNPublicEvaluatorRunner,
                "hicard-public-v1": AREHiCardPublicEvaluatorRunner,
            }
            runner_type = runner_types[adapter_id]
            expected_backend = runner_type.backend_id
            if protocol.execution_backend_id != expected_backend:
                raise TrustedEvaluatorError("approved protocol is not pinned to its selected ARE public backend")
            if protocol.repeatability_runs != grader.repeatability_runs:
                raise TrustedEvaluatorError("approved protocol repeatability differs from the durable ARE ledger")

            def evaluate_dev(candidate: bytes, timeout_seconds: int) -> Mapping[str, Any]:
                if adapter_id == "shortest-ci-public-v1":
                    return run_public_shortest_ci_dev(
                        candidate,
                        image=raw["public_dev_image"],
                        expected_image_id=raw["public_dev_image_id"],
                        timeout_seconds=timeout_seconds,
                    )
                if adapter_id == "sketched-newton-public-v1":
                    result = run_public_newton_dev(
                        candidate,
                        task_root=Path(raw["public_task_root"]),
                        image=raw["public_dev_image"],
                        expected_image_id=raw["public_dev_image_id"],
                        timeout_seconds=min(1200, timeout_seconds),
                    )
                    return {
                        "status": result["status"],
                        "dev_score": result["metric"],
                        "dev_cells": result["panel_count"],
                    }
                if adapter_id == "labelrisk-public-v1":
                    return run_public_labelrisk_dev(
                        candidate,
                        task_root=Path(raw["public_task_root"]),
                        image=raw["public_dev_image"],
                        expected_image_id=raw["public_dev_image_id"],
                        timeout_seconds=min(3600, timeout_seconds),
                    )
                if adapter_id == "cpudecoder-public-v1":
                    return run_public_cpudecoder_dev(
                        candidate,
                        task_root=Path(raw["public_task_root"]),
                        image=raw["public_dev_image"],
                        expected_image_id=raw["public_dev_image_id"],
                        timeout_seconds=min(3600, timeout_seconds),
                    )
                if adapter_id == "cpu-llm-public-v1":
                    return run_public_cpullm_dev(
                        candidate,
                        task_root=Path(raw["public_task_root"]),
                        image=raw["public_dev_image"],
                        expected_image_id=raw["public_dev_image_id"],
                        timeout_seconds=min(3600, timeout_seconds),
                    )
                if adapter_id == "covtype-external-proxy-v1":
                    return run_public_covtype_dev(
                        candidate,
                        proxy_dir=Path(raw["covtype_proxy_root"]),
                        image=raw["public_dev_image"],
                        expected_image_id=raw["public_dev_image_id"],
                        timeout_seconds=min(3600, timeout_seconds),
                    )
                if adapter_id in {"act-tensor-public-v1", "causalpfn-public-v1", "hicard-public-v1"}:
                    result = run_public_task_dev(
                        raw["task_id"], candidate,
                        image=raw["public_dev_image"],
                        expected_image_id=raw["public_dev_image_id"],
                        timeout_seconds=min(3600, timeout_seconds),
                    )
                    return {"status": "GRADED", "dev_score": result["metric"],
                            "dev_cells": result["dev_cases"]}
                return run_public_devkit(
                    candidate,
                    image=raw["public_dev_image"],
                    expected_image_id=raw["public_dev_image_id"],
                    timeout_seconds=min(timeout_seconds, protocol.timeout_seconds),
                    expected_cell_count=raw.get("public_dev_cell_count", 42),
                )

            common = {
                "grader": grader,
                "publish_candidate": publish_candidate,
                "contract_sha256": raw["mcp_contract_sha256"],
            }
            if adapter_id == "imputation-public-v2":
                return runner_type(
                    **common,
                    task_id=raw["task_id"], task_version=raw["task_version"],
                    candidate_path=_CANDIDATE_PATH,
                    dev_image=raw["public_dev_image"],
                    dev_image_id=raw["public_dev_image_id"],
                    dev_cell_count=raw["public_dev_cell_count"],
                    evaluate_dev=evaluate_dev,
                )
            if adapter_id == "sopcc-public-v1":
                return runner_type(
                    **common,
                    task_id=raw["task_id"], task_version=raw["task_version"],
                    candidate_path=_SOPCC_CANDIDATE_PATH,
                    dev_image=raw["public_dev_image"],
                    dev_image_id=raw["public_dev_image_id"],
                    dev_cell_count=raw["public_dev_cell_count"],
                )
            if adapter_id == "carps-public-v1":
                return runner_type(
                    **common,
                    public_dev_image=raw["public_dev_image"],
                    public_dev_image_id=raw["public_dev_image_id"],
                    active_public_task_root=Path(raw["public_task_root"]),
                    total_dev_timeout_seconds=raw.get("public_dev_timeout_seconds", 180),
                )
            if adapter_id == "dctabeval-public-v1":
                return runner_type(
                    **common,
                    source_task_root=Path(raw["public_task_root"]),
                    dev_image=raw["public_dev_image"],
                    dev_image_id=raw["public_dev_image_id"],
                )
            if adapter_id == "sketched-newton-public-v1":
                return runner_type(
                    **common,
                    source_task_root=Path(raw["public_task_root"]),
                    dev_image=raw["public_dev_image"],
                    dev_image_id=raw["public_dev_image_id"],
                )
            if adapter_id == "labelrisk-public-v1":
                return runner_type(
                    **common,
                    source_task_root=Path(raw["public_task_root"]),
                    dev_image=raw["public_dev_image"],
                    dev_image_id=raw["public_dev_image_id"],
                )
            if adapter_id == "cpudecoder-public-v1":
                return runner_type(
                    **common,
                    source_task_root=Path(raw["public_task_root"]),
                    dev_image=raw["public_dev_image"],
                    dev_image_id=raw["public_dev_image_id"],
                )
            if adapter_id == "cpu-llm-public-v1":
                return runner_type(
                    **common,
                    source_task_root=Path(raw["public_task_root"]),
                    dev_image=raw["public_dev_image"],
                    dev_image_id=raw["public_dev_image_id"],
                )
            if adapter_id == "covtype-external-proxy-v1":
                return runner_type(
                    **common,
                    source_task_root=Path(raw["public_task_root"]),
                    proxy_root=Path(raw["covtype_proxy_root"]),
                    dev_image=raw["public_dev_image"],
                    dev_image_id=raw["public_dev_image_id"],
                )
            if adapter_id in {"act-tensor-public-v1", "causalpfn-public-v1", "hicard-public-v1"}:
                return runner_type(
                    **common, adapter_id=adapter_id,
                    task_version=raw["task_version"],
                    dev_image=raw["public_dev_image"],
                    dev_image_id=raw["public_dev_image_id"],
                    public_dev_cell_count=raw["public_dev_cell_count"],
                    public_task_root=Path(raw["public_task_root"]),
                )
            return runner_type(
                **common,
                task_id=raw["task_id"], task_version=raw["task_version"],
                candidate_path=_SHORTEST_CI_CANDIDATE_PATH,
                dev_image=raw["public_dev_image"],
                dev_image_id=raw["public_dev_image_id"],
                dev_cell_count=raw["public_dev_cell_count"],
                validation_metric_semantics=raw["validation_metric_semantics"],
                evaluate_dev=evaluate_dev,
            )

        if test_only_t2_handoff:
            from benchmarks.autonomous_v01.live.t2_transport_interruption import (
                run_t2_campaign_handoff,
            )

            report = await asyncio.to_thread(
                run_t2_campaign_handoff, args,
                run_root=state_dir / "t2-transport-evidence",
                optimizer_kwargs={
                    "evaluator_runner_factory": runner_factory,
                    "deadline_cleanup_handoff": raw.get("deadline_cleanup_handoff", False),
                },
            )
        else:
            report = await asyncio.to_thread(
                run_v2_optimize, args, evaluator_runner_factory=runner_factory,
                deadline_cleanup_handoff=raw.get("deadline_cleanup_handoff", False),
            )
        context.metadata = {
            **(context.metadata or {}),
            "bananloop_are": {
                "task_id": raw["task_id"],
                "task_version": raw["task_version"],
                "campaign_id": raw["campaign_id"],
                "status": report.get("status"),
                "live_model_called": report.get("live_model_called", "UNKNOWN"),
                "provider_call_attempts": report.get("provider_call_attempts", "UNKNOWN"),
                "usage": report.get("usage", "UNKNOWN"),
                "usage_summary": report.get("usage_summary"),
                "evaluator_stop": report.get("evaluator_stop"),
                "termination_reason": report.get("termination_reason"),
                "task_started_epoch": grader.started_epoch,
                "task_deadline_epoch": grader.deadline_epoch,
                "candidate_iterations_used": grader.candidate_iterations_used,
                "public_submissions": grader.submission_summary(),
                "public_mcp_failure_category": getattr(grader, "last_transport_failure_category", None),
                "report_path": report.get("report_path"),
                "t2_promotion_handoff": report.get("promotion_handoff"),
                "t2_transport_status": (
                    (report.get("transport_report") or {}).get("status")
                    if isinstance(report.get("transport_report"), dict) else None
                ),
                "t2_report_path": (
                    (report.get("transport_report") or {}).get("report_path")
                    if isinstance(report.get("transport_report"), dict) else None
                ) or report.get("transport_report_path"),
            },
        }
