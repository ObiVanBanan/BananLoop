"""One-at-a-time Codex Direct vs classic Engine, with pinned public DEV metrics.

The coordinator runs one public task at a time. Never use Full credentials,
claims, or results for this separate study. A started operation without a
terminal receipt requires investigation, never an automatic retry.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import time

from bananloop.contracts import RuntimePaths, StopReason
from bananloop.engine import Engine
from bananloop.lock import CampaignLock
from bananloop.store import CampaignStore
from bananloop.workspace import WorkspaceManager
from benchmarks.autoresearchexam.public_carps_dev import MIN_PANEL_TIMEOUT_SECONDS
from .daily_budget import CLASSIC_SERIES_LIMIT_SECONDS, DailyBudgetLedger, resolve_daily_ledger_path
from .no_dispatch_reconciliation import _active_processes, _active_containers
from .runner import CARPS_TASK_ID, CodexDirectBackend, UsageLedger

ROOT = Path(__file__).resolve().parents[2]
PROFILE = "BL-043-12x2-600s-v1"
DURATION = 600
MODEL_CALL_RESERVE_SECONDS = 60
MODEL = "gpt-6-luna"
EFFORT = "medium"
CATE_TASK_ID = "causalpfn-cate-pehe-ihdp-surfaceb"
CATE_MEMORY_FLOOR_MIB = 6 * 1024
ACT_TASK_ID = "act-tensor-sparse-panel-imputation-r2"
ACT_MEMORY_FLOOR_MIB = 12 * 1024
# Pinned baseline smoke only; this is not a bound for generated candidates.
ACT_BASELINE_CGROUP_PEAK_BYTES = 126_078_976
ACT_ADMISSION_POLICY = "bl043-act-baseline-measured-12g-v1"
ACT_ADMISSION_PLAN = {
    "schema": "bl043-profile-memory-admission-v1",
    "task_id": ACT_TASK_ID,
    "host_available_floor_mib": ACT_MEMORY_FLOOR_MIB,
    "container_memory_cap_mib": 14336,
    "cpus": 8,
    "measured_baseline_cgroup_peak_bytes": ACT_BASELINE_CGROUP_PEAK_BYTES,
    "baseline_smoke_result_sha256": "921cfac0fa72e46b7b831b79df2237d37f45236c965b178161de4a208fabf2d4",
    "candidate_memory_risk": (
        "Generated ACT candidates may use substantially more memory than the measured baseline. "
        "With a 12 GiB host MemAvailable floor and the unchanged 14 GiB container cap, a heavier "
        "candidate can cause host memory pressure or OOM; do not retry an OOM or UNKNOWN outcome."
    ),
}
# Pinned baseline smoke only; this is not a bound for generated candidates.
CATE_BASELINE_CGROUP_PEAK_BYTES = 69_201_920
CATE_ADMISSION_POLICY = "bl043-cate-baseline-measured-6g-v2"
CATE_ADMISSION_PLAN = {
    "schema": "bl043-profile-memory-admission-v1",
    "task_id": CATE_TASK_ID,
    "host_available_floor_mib": CATE_MEMORY_FLOOR_MIB,
    "container_memory_cap_mib": 14336,
    "cpus": 8,
    "measured_baseline_cgroup_peak_bytes": CATE_BASELINE_CGROUP_PEAK_BYTES,
    "smoke_assessment_sha256": "4061872dcfbbec063cf779955472b473059eefef4ba1b013bc914385202a4ee2",
    "candidate_memory_risk": (
        "Generated candidates may use substantially more memory than the measured baseline. "
        "With 6 GiB host MemAvailable and the unchanged 14 GiB container cap, a heavier "
        "candidate can cause host memory pressure or OOM; do not retry an OOM or UNKNOWN outcome."
    ),
}
PUBLIC_DEV_FAILURE_CODE = re.compile(r"PUBLIC_DEV_[A-Z0-9_]{1,72}")


def require(condition, explanation):
    if not condition:
        raise RuntimeError(explanation)


def read(path):
    return json.loads(path.read_bytes())


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def safe_public_dev_failure_codes(error_text):
    """Keep only fixed-format public evaluator codes from subprocess errors."""
    if not isinstance(error_text, str):
        return []
    return sorted(set(PUBLIC_DEV_FAILURE_CODE.findall(error_text)))


def attempt_id(row):
    value = row.get("attempt_id")
    if value is None:
        value = row["task"]["task_id"]
    require(
        isinstance(value, str)
        and value not in {"", ".", ".."}
        and Path(value).name == value
        and "\\" not in value,
        "invalid attempt_id",
    )
    return value


def attempt_folder(series, row):
    return series / attempt_id(row)


def claim_attempt_folder(series, row):
    folder = attempt_folder(series, row)
    folder.mkdir(mode=0o700)
    return folder


def reservation_id(plan, row):
    return "engine-" + plan + "-" + attempt_id(row)


def validate_rows(rows, catalogue):
    require(isinstance(rows, list) and rows, "plan has no rows")
    ids = [attempt_id(row) for row in rows]
    require(len(ids) == len(set(ids)), "duplicate attempt_id")
    require(all(row.get("task") in catalogue for row in rows), "catalogue drift")


def validate_saved_pairs(saved_pairs):
    require(isinstance(saved_pairs, list), "saved_pairs must be a list")
    ids = [attempt_id(row) for row in saved_pairs]
    require(len(ids) == len(set(ids)), "duplicate saved pair attempt_id")
    refs = {}
    catalogue = read(Path(__file__).with_name("task-catalogue.json"))["tasks"]
    by_id = {task["task_id"]: task for task in catalogue}
    for saved in saved_pairs:
        aid = attempt_id(saved)
        tid = saved["task_id"]
        require(tid in by_id, "saved pair task missing from catalogue")
        folder = Path(saved["folder"])
        frozen_path = folder / "frozen.json"
        require(digest(frozen_path) == saved["frozen_sha256"], "saved pair digest mismatch")
        frozen = read(frozen_path)
        manifest_path = folder / "manifest.json"
        require(frozen["manifest"] == digest(manifest_path), "saved pair manifest mismatch")
        manifest = read(manifest_path)
        require(manifest["task_id"] == tid, "saved pair task binding mismatch")
        for side in ("direct", "engine"):
            candidate = folder / side / "frozen-candidate.py"
            require(
                frozen["hashes"][side] == digest(candidate), "saved pair candidate digest mismatch"
            )
        prior = read(Path(saved["plan_path"]))
        source_row, = [row for row in prior["rows"] if row["task"]["task_id"] == tid]
        require(source_row["task"] == by_id[tid], "saved pair task definition changed")
        refs[aid] = dict(
            task_id=tid,
            folder=str(folder),
            source_task_root=source_row["source_task_root"],
            frozen_sha256=saved["frozen_sha256"],
        )
    return refs


def validate_prior_attempts(prior_attempts):
    require(isinstance(prior_attempts, list), "prior_attempts must be a list")
    ids = [attempt_id(item) for item in prior_attempts]
    require(len(ids) == len(set(ids)), "duplicate prior attempt_id")
    for item in prior_attempts:
        root = Path(item["series_root"])
        evidence = item["evidence"]
        require(isinstance(evidence, list) and evidence, "prior attempt evidence missing")
        for ref in evidence:
            path = root / ref["path"]
            require(digest(path) == ref["sha256"], "prior attempt evidence changed")
        if item["status"] == "INCOMPLETE_DIRECT_UNKNOWN":
            folder = Path(item["folder"])
            require(
                not (folder / "engine/started.json").exists()
                and not (folder / "engine/result.json").exists(),
                "unknown Direct attempt unexpectedly has Engine artifacts",
            )
            require(
                (folder / "direct/started.json").is_file()
                and not (folder / "direct/result.json").exists(),
                "unknown Direct attempt has a terminal result",
            )
        elif item["status"] == "ENGINE_EXECUTE_TIMEOUT_UNRESOLVED":
            folder = Path(item["folder"])
            failure = read(folder / "engine/failure.json")
            require(
                failure["status"] == item["status"]
                and read(folder / "direct/result.json")["result"]["status"] == "COMPLETED"
                and not (folder / "engine/result.json").exists(),
                "Engine timeout evidence changed",
            )
        elif item["status"] == "INCOMPLETE_DIRECT_EVALUATOR_UNKNOWN":
            folder = Path(item["folder"])
            direct_path = folder / "direct/result.json"
            incomplete_path = folder / "incomplete.json"
            direct = read(direct_path)["result"]
            incomplete = read(incomplete_path)
            require(
                direct.get("status") == "INTERRUPTED_UNKNOWN"
                and direct.get("host_evaluator", {}).get("status") == "UNKNOWN"
                and not (folder / "engine/started.json").exists()
                and not (folder / "engine/result.json").exists()
                and incomplete.get("status") == "INCOMPLETE_PAIR"
                and incomplete.get("reason") == "DIRECT_INTERRUPTED_UNKNOWN"
                and incomplete.get("direct_result_sha256") == digest(direct_path)
                and incomplete.get("manifest") == digest(folder / "manifest.json"),
                "incomplete Direct evaluator evidence changed",
            )
        elif item["status"] == "DIRECT_TIMEOUT_USAGE_UNKNOWN":
            folder = Path(item["folder"])
            direct_path = folder / "direct/result.json"
            pair_summary_path = folder / "pair-summary.json"
            frozen_path = folder / "frozen.json"
            direct = read(direct_path)["result"]
            pair_summary = read(pair_summary_path)
            frozen = read(frozen_path)
            require(
                direct.get("status") == "TIMED_OUT"
                and direct.get("usage_unknown") is True
                and direct.get("usage") is None
                and pair_summary.get("pair_eligibility", "").startswith(
                    "DO_NOT_COUNT_AS_SUCCESSFUL_USAGE_COMPARISON"
                )
                and pair_summary.get("direct", {}).get("usage_unknown") is True
                and pair_summary.get("engine", {}).get("campaign_status") == "STOPPED"
                and frozen.get("hashes", {}).get("direct")
                == digest(folder / "direct/frozen-candidate.py")
                and frozen.get("hashes", {}).get("engine")
                == digest(folder / "engine/frozen-candidate.py"),
                "Direct timeout usage-unknown evidence changed",
            )
        elif item["status"] == "ENGINE_RUN_FAILED_UNRESOLVED":
            folder = Path(item["folder"])
            direct_path = folder / "direct/result.json"
            failure_path = folder / "engine/failure.json"
            incomplete_path = folder / "incomplete.json"
            direct = read(direct_path)["result"]
            failure = read(failure_path)
            incomplete = read(incomplete_path)
            require(
                direct.get("status") == "COMPLETED"
                and failure.get("status") == item["status"]
                and failure.get("retry") == "PROHIBITED"
                and incomplete.get("status") == "INCOMPLETE_PAIR"
                and incomplete.get("reason") == item["status"]
                and incomplete.get("direct_result_sha256") == digest(direct_path)
                and incomplete.get("engine_failure_sha256") == digest(failure_path)
                and incomplete.get("manifest") == digest(folder / "manifest.json")
                and not (folder / "frozen.json").exists(),
                "unresolved Engine failure evidence changed",
            )
        elif item["status"] == "NOT_DISPATCHED_BUDGET_CUTOFF":
            folder = Path(item["folder"])
            record_path = folder / "pre-dispatch-abort.json"
            record_data = read(record_path)
            require(
                record_data.get("status") == item["status"]
                and record_data.get("attempt_id") == attempt_id(item)
                and record_data.get("pair_reservation_created") is False
                and record_data.get("direct_started") is False
                and record_data.get("engine_started") is False
                and record_data.get("model_calls") == 0
                and record_data.get("manifest_sha256") == digest(folder / "manifest.json")
                and record_data.get("preflight_sha256") == digest(folder / "preflight.json")
                and record_data.get("runtime_descriptor_sha256")
                == digest(folder / f"{item['task_id']}.json")
                and not (folder / "reservation.json").exists()
                and not (folder / "direct/started.json").exists()
                and not (folder / "engine/started.json").exists(),
                "pre-dispatch budget cutoff evidence changed",
            )
        else:
            raise RuntimeError("unknown prior attempt status")


def validate_continuation(parent, continuation):
    require(
        isinstance(continuation, dict)
        and continuation.get("schema") == "bl043-continuation-v2"
        and continuation.get("historical_records"),
        "continuation history missing",
    )
    parent_root = Path(parent).resolve(strict=True)
    require(
        digest(parent_root / "plan.json") == continuation["parent_plan_sha256"],
        "parent plan changed",
    )
    for history in continuation["historical_records"]:
        relative_folder = Path(history.get("folder", history["task_id"]))
        require(
            not relative_folder.is_absolute() and ".." not in relative_folder.parts,
            "historical folder escaped parent series",
        )
        historic_task = parent_root / relative_folder
        require(
            not historic_task.is_symlink()
            and historic_task.is_dir()
            and historic_task.resolve(strict=True).is_relative_to(parent_root),
            "historical folder is missing or unsafe",
        )
        evidence_name = Path(history["evidence_file"])
        require(
            not evidence_name.is_absolute() and ".." not in evidence_name.parts,
            "historical evidence path is unsafe",
        )
        evidence = historic_task / evidence_name
        require(
            not evidence.is_symlink()
            and evidence.is_file()
            and digest(evidence) == history["evidence_sha256"],
            "historical evidence changed",
        )
        if history["status"] == "FROZEN_PAIR_LEGACY_PLAN":
            frozen = read(evidence)
            require(
                frozen["manifest"] == digest(historic_task / "manifest.json")
                and frozen["hashes"]["direct"]
                == digest(historic_task / "direct" / "frozen-candidate.py")
                and frozen["hashes"]["engine"]
                == digest(historic_task / "engine" / "frozen-candidate.py"),
                "historical frozen pair binding mismatch",
            )
        elif history["status"] == "DIRECT_INTERRUPTED_UNKNOWN_ENGINE_NOT_STARTED":
            interrupted = read(evidence)["result"]
            require(
                interrupted["status"] == "INTERRUPTED_UNKNOWN"
                and interrupted["host_evaluator"]["status"] == "UNKNOWN"
                and not (historic_task / "engine" / "started.json").exists()
                and not (historic_task / "engine" / "result.json").exists(),
                "historical unknown Direct evidence changed",
            )
        else:
            raise RuntimeError("unknown historical record status")


def record(path, value):
    data = json.dumps(value, sort_keys=True, indent=2, allow_nan=False).encode()
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    return hashlib.sha256(data).hexdigest()


def command(*args):
    return subprocess.check_output(args, text=True, timeout=30).strip()


def inventory(task, source):
    src = source / task["task_id"]
    code = ROOT / task["adapter"]["candidate_path"]
    require(
        code.is_file() and not code.is_symlink() and code.resolve().is_relative_to(ROOT),
        "baseline missing or unsafe",
    )
    for name, key in [("task.toml", "task_sha256"), ("instruction.md", "instruction_sha256")]:
        require(digest(src / name) == task[key], f"changed {name}")
    image = task["public_dev_image"]
    require(
        command("docker", "image", "inspect", "--format", "{{.Id}}", image)
        == task["public_dev_image_id"],
        "pinned image mismatch",
    )
    require(task["adapter"]["direction"] in ("MINIMIZE", "MAXIMIZE"), "unknown metric direction")
    return {"task": task, "starter_sha256": digest(code), "source_task_root": str(src)}


def memory_admission(task, available_mib, swap_total_mib=None, swap_free_mib=None):
    if swap_total_mib is None or swap_free_mib is None:
        meminfo = Path("/proc/meminfo").read_text()
        values = {
            name: int(meminfo.split(f"{name}:")[1].split()[0]) // 1024
            for name in ("SwapTotal", "SwapFree")
        }
        swap_total_mib = values["SwapTotal"]
        swap_free_mib = values["SwapFree"]
    resources = task["resources"]
    task_id = task["task_id"]
    is_cate = task_id == CATE_TASK_ID
    is_act = task_id == ACT_TASK_ID
    if is_cate:
        require(
            resources["memory_mb"] == CATE_ADMISSION_PLAN["container_memory_cap_mib"]
            and resources["cpus"] == CATE_ADMISSION_PLAN["cpus"],
            "CausalPFN resource pins changed",
        )
    if is_act:
        require(
            resources["memory_mb"] == ACT_ADMISSION_PLAN["container_memory_cap_mib"]
            and resources["cpus"] == ACT_ADMISSION_PLAN["cpus"],
            "ACT resource pins changed",
        )
    floor = (
        CATE_MEMORY_FLOOR_MIB if is_cate else
        ACT_MEMORY_FLOOR_MIB if is_act else
        resources["memory_mb"]
    )
    require(available_mib >= floor, "insufficient RAM")
    profile = CATE_ADMISSION_PLAN if is_cate else ACT_ADMISSION_PLAN if is_act else None
    return {
        "policy": (
            CATE_ADMISSION_POLICY if is_cate else
            ACT_ADMISSION_POLICY if is_act else
            "pinned-task-resource-envelope-v1"
        ),
        "task_id": task_id,
        "host_mem_available_mib": available_mib,
        "host_mem_floor_mib": floor,
        "task_container_memory_cap_mib": resources["memory_mb"],
        "cpus_required": resources["cpus"],
        "swap_total_mib": swap_total_mib,
        "swap_free_mib": swap_free_mib,
        "baseline_cgroup_peak_bytes": profile["measured_baseline_cgroup_peak_bytes"] if profile else None,
        "candidate_may_use_more_than_baseline": profile is not None,
        "candidate_memory_risk": profile["candidate_memory_risk"] if profile else None,
    }


def capacity(folder, task):
    meminfo = Path("/proc/meminfo").read_text()
    meminfo_values = {
        name: int(meminfo.split(f"{name}:")[1].split()[0]) // 1024
        for name in ("MemAvailable", "SwapTotal", "SwapFree")
    }
    mem = meminfo_values["MemAvailable"]
    memory_admission(
        task,
        mem,
        swap_total_mib=meminfo_values["SwapTotal"],
        swap_free_mib=meminfo_values["SwapFree"],
    )
    resources = task["resources"]
    require(len(os.sched_getaffinity(0)) >= resources["cpus"], "insufficient CPU")
    require(
        shutil.disk_usage(folder).free // 2**20 >= resources["storage_mb"], "insufficient storage"
    )
    require(
        not _active_processes() and not _active_containers(), "another run or container present"
    )
    return mem


def runtime(task, source):
    tid = task["task_id"]
    return dict(
        schema="bananloop-autonomous-v01-task-runtime-v1",
        task_id=tid,
        source_task_root=str(source),
        task_sha256=task["task_sha256"],
        instruction_sha256=task["instruction_sha256"],
        candidate_path=task["adapter"]["candidate_path"],
        dev_command=[
            "python",
            "-m",
            "benchmarks.autoresearchexam.public_dev_cli",
            "score",
            "--task-id",
            tid,
            "--candidate",
            task["adapter"]["candidate_path"],
            "--source-task",
            str(source),
            "--image",
            task["public_dev_image"],
            "--image-id",
            task["public_dev_image_id"],
            "--timeout-seconds",
            "3600",
        ],
    )


def baseline(repo, row):
    task = row["task"]
    entry = Path(task["adapter"]["candidate_path"])
    (repo / entry.parent).mkdir(parents=True)
    shutil.copyfile(ROOT / entry, repo / entry)
    shutil.copyfile(Path(row["source_task_root"]) / "instruction.md", repo / "TASK-INSTRUCTION.md")
    require(
        digest(repo / entry) == row["starter_sha256"]
        and digest(repo / "TASK-INSTRUCTION.md") == task["instruction_sha256"],
        "copied inputs differ",
    )
    command("git", "init", "-q", repo)
    command("git", "-C", repo, "add", ".")
    command(
        "git",
        "-C",
        repo,
        "-c",
        "user.name=Benchmark",
        "-c",
        "user.email=bench@localhost",
        "commit",
        "-qm",
        "Public baseline",
    )
    return command("git", "-C", repo, "rev-parse", "HEAD")


class TimedEngine(Engine):
    """Use normal Engine decisions and log Codex usage without a token cap."""

    def __init__(self, *args, deadline, minimum, usage_path, **kwargs):
        super().__init__(*args, **kwargs)
        self.deadline = deadline
        self.minimum = minimum
        self.usage_path = usage_path

    def _agent_timeout(self, default):
        evaluator_reserve = self.minimum + 2
        available = (
            int(self.deadline - time.monotonic())
            - evaluator_reserve
            - MODEL_CALL_RESERVE_SECONDS
        )
        return max(1, min(default, available))

    @staticmethod
    def _deadline_reserve_seconds(kind, evaluator_reserve_seconds):
        return evaluator_reserve_seconds + (
            MODEL_CALL_RESERVE_SECONDS if kind == "agent" else 0
        )

    def _pivot_budget_or_pause(self):
        if self.deadline - time.monotonic() <= self._deadline_reserve_seconds(
            "agent", self.minimum + 2
        ):
            trigger = max(
                (int(row["ordinal"]) for row in self.store.experiments()), default=0,
            )
            self.store.event("PIVOT_PROPOSAL_BLOCKED", {
                "trigger_experiment_ordinal": trigger,
                "reason": StopReason.BUDGET_EXHAUSTED.value,
                "agent_call_started": False,
            })
            self.store.conn.commit()
            self._stop(StopReason.PAUSED_NEEDS_INPUT)
            return True
        return super()._pivot_budget_or_pause()

    def _budget_or_stop(self, kind, stage=None):
        if super()._budget_or_stop(kind, stage):
            return True
        reserve = self._deadline_reserve_seconds(kind, self.minimum + 2)
        if self.deadline - time.monotonic() <= reserve:
            self._stop(StopReason.BUDGET_EXHAUSTED)
            return True
        return False

    def _invoke_agent(self, task, **kwargs):
        self.agent.meter_tokens = True
        self.agent.last_token_usage = None
        try:
            return super()._invoke_agent(task, **kwargs)
        finally:
            with self.usage_path.open("a") as out:
                print(
                    json.dumps(
                        dict(
                            role=task.get("role"), usage=self.agent.last_token_usage, at=time.time()
                        )
                    ),
                    file=out,
                    flush=True,
                )


def verified_timeout_champion_candidate(engine, store, paths, task, *, processes, containers):
    """Export only a clean, receipt-backed champion after a timed-out agent call."""
    require(not processes and not containers, "timeout cleanup is not confirmed")
    campaign = store.campaign()
    snapshot = campaign.get("champion_snapshot")
    require(
        isinstance(snapshot, str) and len(snapshot) in {40, 64}
        and all(char in "0123456789abcdef" for char in snapshot),
        "no valid persisted champion snapshot",
    )
    workspace = Path(paths.workspace)
    require(workspace.is_dir() and not workspace.is_symlink(), "champion workspace is unsafe")
    require(
        command("git", "-C", str(workspace), "rev-parse", "--verify", f"{snapshot}^{{commit}}")
        == snapshot,
        "champion commit is missing",
    )
    require(
        not command("git", "-C", str(workspace), "status", "--porcelain", "--untracked-files=all"),
        "champion workspace is dirty",
    )
    champion = json.loads(campaign.get("champion_json") or "{}")
    metric_name = engine.spec.primary_metric.name
    metric_value = champion.get("metrics", {}).get(metric_name, {}).get("value")
    champion_sha = champion.get("diagnostics", {}).get("candidate_sha256")
    editable = Path(task["adapter"]["candidate_path"])
    require(
        not editable.is_absolute() and ".." not in editable.parts,
        "candidate path is unsafe",
    )

    from bananloop.evaluator_binding import canonical_hash

    candidates = [
        item for item in store.experiments()
        if item.get("candidate_snapshot") == snapshot and item.get("status") == "ACCEPTED"
    ]
    for experiment in reversed(candidates):
        evaluation = json.loads(experiment.get("evaluation_json") or "{}")
        decision = json.loads(experiment.get("decision_json") or "{}")
        if evaluation.get("status") != "ok" or decision.get("accepted") is not True:
            continue
        action_id = f"exp:{experiment['id']}:evaluate"
        action = store.action(action_id)
        stored = store.evaluation_receipt(action_id)
        if not action or action.get("status") != "COMPLETED" or not stored:
            continue
        engine._verify_completed_receipt(action_id)
        receipt = stored["receipt"]
        require(
            receipt.get("action_id") == action_id
            and receipt.get("candidate_snapshot") == snapshot
            and receipt.get("tier") == "dev"
            and receipt.get("exit_code") == 0
            and stored.get("receipt_hash") == receipt.get("receipt_hash"),
            "champion evaluation receipt does not bind the accepted snapshot",
        )
        require(
            receipt.get("result_hash") == canonical_hash(evaluation),
            "champion receipt does not bind the stored evaluation",
        )
        proof = engine.workspace.snapshot_proof(experiment["parent_snapshot"], snapshot)
        require(
            receipt.get("candidate_proof_sha256") == canonical_hash(proof),
            "champion receipt does not bind the current snapshot proof",
        )
        candidate = subprocess.check_output(
            ["git", "-C", str(workspace), "show", f"{snapshot}:{editable.as_posix()}"],
            timeout=30,
        )
        candidate_sha = hashlib.sha256(candidate).hexdigest()
        evaluation_sha = evaluation.get("diagnostics", {}).get("candidate_sha256")
        evaluation_value = evaluation.get("metrics", {}).get(metric_name, {}).get("value")
        require(
            candidate_sha == evaluation_sha == champion_sha,
            "champion candidate SHA does not match its stored evaluator result",
        )
        require(
            metric_value is not None and evaluation_value == metric_value,
            "champion metric does not match its accepted evaluator result",
        )
        return candidate, dict(
            snapshot=snapshot,
            candidate_sha256=candidate_sha,
            evaluation_action_id=action_id,
            evaluation_receipt_sha256=stored["receipt_hash"],
            metric_name=metric_name,
            metric_value=metric_value,
            proof_sha256=canonical_hash(proof),
        )
    raise RuntimeError("no accepted champion with a completed evaluator receipt")


def unknown_usage_event_count(path):
    path = Path(path)
    if not path.is_file():
        return None
    try:
        events = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    except (OSError, ValueError):
        return None
    if not events:
        return None
    return sum(not isinstance(event.get("usage"), dict) for event in events)


def run_engine(folder, row, manifest):
    repo = folder / "initial"
    arm = folder / "engine"
    task = row["task"]
    tid = task["task_id"]
    source = Path(row["source_task_root"])
    path = task["adapter"]["candidate_path"]
    direction = task["adapter"]["direction"].lower()
    target = "1e100" if direction == "maximize" else "-1e100"
    minimum = MIN_PANEL_TIMEOUT_SECONDS if tid == CARPS_TASK_ID else 30
    pre = capacity(folder, task)
    require(
        not command("git", "-C", repo, "status", "--porcelain")
        and digest(repo / path) == row["starter_sha256"],
        "baseline changed before Engine",
    )
    arm.mkdir()
    state = arm / "state"
    start = time.time()
    deadline = time.monotonic() + DURATION
    record(
        arm / "started.json",
        dict(
            start=start,
            deadline=start + DURATION,
            manifest=manifest,
            ram_mib=pre,
            memory_admission=memory_admission(task, pre),
        ),
    )
    evaluator = shlex.join(
        [
            sys.executable,
            "-I",
            str(Path(__file__).with_name("engine_dev.py")),
            tid,
            str(source),
            "--deadline",
            str(start + DURATION),
        ]
    )
    goal = (
        f"Read TASK-INSTRUCTION.md. {direction} public DEV dev_score "
        f"({task['adapter']['metric_field']}). Edit only {path} instead of /app/output. "
        "Engine manages scoring. Prioritize a valid substantial improvement immediately. "
        "Observe task runtime limits. Do not access private graders or hidden materials."
    )
    subprocess.run(
        [
            sys.executable,
            "-m",
            "bananloop.cli",
            "init",
            "--repo",
            str(repo),
            "--state-dir",
            str(state),
            "--agent",
            "codex",
            "--model",
            MODEL,
            "--thinking",
            EFFORT,
            "--eval-cmd",
            evaluator,
            "--goal",
            goal,
            "--metric",
            "dev_score",
            "--direction",
            direction,
            "--target=" + target,
            "--min-improvement",
            "0.000001",
            "--editable",
            path,
            "--evaluator-timeout-seconds",
            "610",
            "--deadline-seconds",
            str(DURATION),
            "--max-experiments",
            "100",
            "--max-attempts",
            "120",
            "--max-evaluator-calls",
            "120",
            "--max-agent-calls",
            "400",
        ],
        check=True,
        timeout=30,
    )
    paths = RuntimePaths.for_repo(repo, state)
    with CampaignLock(paths.root / "campaign.lock"):
        store = CampaignStore(paths.db)
        try:
            engine = TimedEngine(
                store,
                WorkspaceManager(repo, paths.workspace),
                progress=print,
                deadline=deadline,
                minimum=minimum,
                usage_path=arm / "usage.jsonl",
            )
            try:
                result = engine.run()
            except Exception as exc:
                store.conn.commit()
                campaign = store.campaign()
                attempt_id_value = campaign.get("active_attempt_id")
                attempted_stage = "unknown"
                if attempt_id_value is not None:
                    active_attempt = store.attempt(attempt_id_value)
                    attempted_stage = (
                        f"experiment_{active_attempt['experiment_id']}_"
                        f"{active_attempt['stage'].lower()}"
                    )
                error_text = str(exc)
                failure_class = (
                    "process_timeout" if "process timed out after " in error_text
                    else "engine_error"
                )
                usage_path = arm / "usage.jsonl"
                status = (
                    "ENGINE_PROPOSE_TIMEOUT_UNRESOLVED"
                    if failure_class == "process_timeout" and attempted_stage.endswith("_propose")
                    else "ENGINE_RUN_FAILED_UNRESOLVED"
                )
                processes = _active_processes()
                containers = _active_containers()
                cleanup_status = (
                    "CLEAN" if failure_class == "process_timeout" and not processes and not containers
                    else "UNKNOWN"
                )
                candidate = None
                champion_proof = None
                champion_rejection = None
                if cleanup_status == "CLEAN":
                    try:
                        candidate, champion_proof = verified_timeout_champion_candidate(
                            engine,
                            store,
                            paths,
                            task,
                            processes=processes,
                            containers=containers,
                        )
                    except Exception as proof_error:
                        champion_rejection = str(proof_error)[:1000]
                elif failure_class == "process_timeout":
                    champion_rejection = "timeout cleanup is not confirmed"
                unknown_events = unknown_usage_event_count(usage_path)
                failure_sha = record(
                    arm / "failure.json",
                    dict(
                        schema="bl043-engine-arm-failure-v1",
                        status=status,
                        failure_class=failure_class,
                        attempted_stage=attempted_stage,
                        campaign_status=campaign.get("status"),
                        at=time.time(),
                        retry="PROHIBITED",
                        usage_status="UNKNOWN",
                        cleanup_status=cleanup_status,
                        unknown_usage_events=unknown_events,
                        processes=processes,
                        containers=containers,
                        error_type=type(exc).__name__,
                        error=error_text[:1000],
                        public_dev_failure_codes=safe_public_dev_failure_codes(error_text),
                        champion_verification=(
                            {"status": "VERIFIED", **champion_proof}
                            if champion_proof is not None
                            else {"status": "REJECTED", "reason": champion_rejection}
                        ),
                        evidence=dict(
                            campaign_db_sha256=digest(paths.db),
                            usage_sha256=(digest(usage_path) if usage_path.is_file() else None),
                        ),
                    ),
                )
                if candidate is not None and champion_proof is not None:
                    record(
                        arm / "result.json",
                        dict(
                            campaign=campaign,
                            finish=time.time(),
                            processes=processes,
                            containers=containers,
                            disposition="STOPPED_AFTER_AGENT_TIMEOUT_WITH_VERIFIED_CHAMPION",
                            completed_normally=False,
                            reliability_status="ENGINE_AGENT_TIMEOUT",
                            usage_status="UNKNOWN",
                            unknown_usage_events=unknown_events,
                            failure_sha256=failure_sha,
                            verified_champion=champion_proof,
                        ),
                    )
                    return candidate
                raise
            record(
                arm / "result.json",
                dict(
                    campaign=result,
                    finish=time.time(),
                    processes=_active_processes(),
                    containers=_active_containers(),
                ),
            )
        finally:
            store.close()
    require(
        result["status"] in {"GOAL_MET", "STOPPED", "PAUSED_NEEDS_INPUT"},
        "Engine did not finish normally",
    )
    snapshot = result["champion_snapshot"]
    require(snapshot is not None, "no verified Engine champion")
    return subprocess.check_output(
        ["git", "-C", paths.workspace, "show", snapshot + ":" + path], timeout=30
    )


def run_direct(folder, row, manifest, preflight, base):
    task = row["task"]
    tid = task["task_id"]
    aid = attempt_id(row)
    source = Path(row["source_task_root"])
    desc = folder / (tid + ".json")
    arm = folder / "direct"
    pre = capacity(folder, task)
    arm.mkdir()
    binding = dict(
        candidate_source_sha=base,
        runtime_descriptor_sha256=digest(desc),
        manifest_sha256=manifest,
        preflight_sha256=preflight,
    )
    backend = CodexDirectBackend(
        codex_binary=shutil.which("codex"),
        model=MODEL,
        reasoning=EFFORT,
        task_instruction=source / "instruction.md",
        dev_command=read(desc)["dev_command"],
        initial_repo=folder / "initial",
        base_sha=base,
        runtime_root=folder,
        host_evaluator_binding=binding,
        workspace_root=folder / "work",
        final_as_is=True,
    )
    usage = UsageLedger(arm / "usage.sqlite3")
    start = time.time()
    record(
        arm / "started.json",
        dict(
            start=start,
            deadline=start + DURATION,
            binding=binding,
            ram_mib=pre,
            memory_admission=memory_admission(task, pre),
        ),
    )
    result = backend.run(aid + "--codex_direct", task, arm, start + DURATION, usage)
    record(
        arm / "result.json",
        dict(
            result=result,
            usage=usage.summary(),
            finish=time.time(),
            processes=_active_processes(),
            containers=_active_containers(),
        ),
    )
    # A worker timeout after a candidate or public-dev request has been sent is
    # terminal evidence for this arm, but its outcome is not known. Preserve it
    # and let the coordinator record an incomplete pair; never retry the claim.
    if result["status"] == "INTERRUPTED_UNKNOWN":
        return None
    require(result["status"] in {"COMPLETED", "TIMED_OUT"}, "Direct failed or unresolved")
    host = result["host_evaluator"]
    require(
        host["status"] == "CLEAN" and host["cleanup_status"] == "CLEAN",
        "Direct feedback unresolved",
    )
    artifact = result["final_artifact"]
    require(artifact["status"] == "CAPTURED", "Direct artifact missing")
    output = arm / "final-artifacts" / Path(task["adapter"]["candidate_path"]).name
    require(digest(output) == artifact["entrypoint_sha256"], "Direct artifact changed")
    return output.read_bytes()


def run_pair(series, plan, row):
    task = row["task"]
    tid = task["task_id"]
    aid = attempt_id(row)
    folder = attempt_folder(series, row)
    current = inventory(task, Path(row["source_task_root"]).parent)
    require(
        current["task"] == task
        and current["starter_sha256"] == row["starter_sha256"]
        and current["source_task_root"] == row["source_task_root"],
        "input drift",
    )
    ram = capacity(series, task)
    folder = claim_attempt_folder(series, row)
    base = baseline(folder / "initial", row)
    desc = record(folder / (tid + ".json"), runtime(task, Path(row["source_task_root"])))
    mh = record(
        folder / "manifest.json",
        dict(series=plan, base=base, runtime=desc, task_id=tid, attempt_id=aid),
    )
    pre = record(
        folder / "preflight.json",
        dict(
            manifest=mh,
            ram_mib=ram,
            memory_admission=memory_admission(task, ram),
            checked_at=time.time(),
        ),
    )
    ledger = DailyBudgetLedger(
        resolve_daily_ledger_path(), limit_seconds=CLASSIC_SERIES_LIMIT_SECONDS
    )
    try:
        reservation = ledger.reserve_pair(
            reservation_id(plan, row),
            profile_id=PROFILE,
            cleanup_reserve_seconds=180,
            scoring_reserve_seconds=600,
        )
        require(reservation["created"], "duplicate reservation")
        record(folder / "reservation.json", reservation)
    finally:
        ledger.close()
    print("Starting Direct", aid, "for task", tid, flush=True)
    direct = run_direct(folder, row, mh, pre, base)
    if direct is None:
        outcome = read(folder / "direct" / "result.json")
        require(
            outcome["result"]["status"] == "INTERRUPTED_UNKNOWN"
            and outcome["result"]["host_evaluator"]["status"] == "UNKNOWN",
            "unexpected unresolved Direct outcome",
        )
        return record(
            folder / "incomplete.json",
            dict(
                status="INCOMPLETE_PAIR",
                attempt_id=aid,
                task_id=tid,
                reason="DIRECT_INTERRUPTED_UNKNOWN",
                direct_result_sha256=digest(folder / "direct" / "result.json"),
                engine_status="NOT_STARTED",
                manifest=mh,
                at=time.time(),
            ),
        )
    print("Starting Engine", aid, "for task", tid, flush=True)
    try:
        engine = run_engine(folder, row, mh)
    except Exception:
        failure_path = folder / "engine" / "failure.json"
        if not failure_path.exists():
            record(
                failure_path,
                dict(
                    schema="bl043-engine-arm-failure-v1",
                    status="ENGINE_RUN_FAILED_UNRESOLVED",
                    failure_class="engine_error",
                    attempted_stage="unknown",
                    campaign_status="UNKNOWN",
                    at=time.time(),
                    retry="PROHIBITED",
                    evidence=dict(
                        usage_sha256=(
                            digest(folder / "engine" / "usage.jsonl")
                            if (folder / "engine" / "usage.jsonl").is_file()
                            else None
                        ),
                    ),
                ),
            )
        failure = read(failure_path)
        direct_result = folder / "direct" / "result.json"
        return record(
            folder / "incomplete.json",
            dict(
                status="INCOMPLETE_PAIR",
                attempt_id=aid,
                task_id=tid,
                reason=failure["status"],
                engine_status=failure.get("campaign_status", "UNKNOWN"),
                engine_failure_sha256=digest(failure_path),
                direct_result_sha256=digest(direct_result),
                manifest=mh,
                at=time.time(),
            ),
        )
    hashes = {}
    for system, data in [("direct", direct), ("engine", engine)]:
        path = folder / system / "frozen-candidate.py"
        with path.open("xb") as f:
            f.write(data)
        path.chmod(0o400)
        hashes[system] = digest(path)
        outcome = read(folder / system / "result.json")
        require(not outcome["processes"] and not outcome["containers"], "cleanup incomplete")
    require(not _active_containers() and not _active_processes(), "post-run resources present")
    frozen = dict(hashes=hashes, manifest=mh, at=time.time())
    engine_outcome = read(folder / "engine" / "result.json")
    if engine_outcome.get("disposition") == "STOPPED_AFTER_AGENT_TIMEOUT_WITH_VERIFIED_CHAMPION":
        direct_outcome = read(folder / "direct" / "result.json")["result"]
        failure_path = folder / "engine" / "failure.json"
        require(
            engine_outcome.get("completed_normally") is False
            and engine_outcome.get("usage_status") == "UNKNOWN"
            and engine_outcome.get("failure_sha256") == digest(failure_path)
            and engine_outcome.get("verified_champion", {}).get("candidate_sha256") == hashes["engine"],
            "verified-champion timeout disposition changed before pair freeze",
        )
        frozen.update(
            pair_disposition="QUALITY_ONLY_TIMEOUT_CHAMPION",
            reliability_status="ENGINE_AGENT_TIMEOUT",
            cost_usage_status="UNKNOWN",
            usage_unknown_events=engine_outcome.get("unknown_usage_events"),
            direct_status=direct_outcome.get("status"),
            direct_usage_unknown=direct_outcome.get("usage_unknown"),
            engine_failure_sha256=digest(failure_path),
            verified_engine_champion=engine_outcome["verified_champion"],
        )
    return record(folder / "frozen.json", frozen)


def freeze_all(series, rows, plan):
    refs = {}
    incomplete = {}
    for row in rows:
        aid = attempt_id(row)
        folder = attempt_folder(series, row)
        require(read(folder / "manifest.json")["series"] == plan, "series binding mismatch")
        if not (folder / "frozen.json").exists():
            item = read(folder / "incomplete.json")
            require(
                item["status"] == "INCOMPLETE_PAIR"
                and item["manifest"] == digest(folder / "manifest.json")
                and item["direct_result_sha256"] == digest(folder / "direct" / "result.json"),
                "incomplete pair binding mismatch",
            )
            incomplete[aid] = digest(folder / "incomplete.json")
            continue
        item = read(folder / "frozen.json")
        require(item["manifest"] == digest(folder / "manifest.json"), "pair binding mismatch")
        for side in ["direct", "engine"]:
            require(
                item["hashes"][side] == digest(folder / side / "frozen-candidate.py"),
                "candidate changed",
            )
        refs[aid] = digest(folder / "frozen.json")
    require(len(refs) + len(incomplete) == len(rows), "unaccounted series row")
    plan_path = series / "plan.json"
    saved = (
        validate_saved_pairs(read(plan_path).get("saved_pairs", []))
        if plan_path.is_file()
        else {}
    )
    return dict(plan=plan, pairs=refs, incomplete=incomplete, saved_pairs=saved)


def assess(series, rows, plan):
    bound = freeze_all(series, rows, plan)
    freeze = series / "global-freeze.json"
    if not freeze.exists():
        record(freeze, bound)
    require(read(freeze) == bound, "frozen set mismatch")
    scores = {}
    for row in rows:
        task = row["task"]
        tid = task["task_id"]
        aid = attempt_id(row)
        folder = attempt_folder(series, row)
        if aid in bound["incomplete"]:
            continue
        scores[aid] = score_frozen_pair(
            series=series,
            attempt=aid,
            task=task,
            source_task_root=row["source_task_root"],
            source_folder=folder,
            score_folder=folder,
            frozen_sha256=bound["pairs"][aid],
            freeze_sha256=digest(freeze),
            capacity_folder=series,
        )
    catalogue = {task["task_id"]: task for task in read(
        Path(__file__).with_name("task-catalogue.json")
    )["tasks"]}
    for aid, ref in bound["saved_pairs"].items():
        task = catalogue[ref["task_id"]]
        folder = Path(ref["folder"])
        scores[aid] = score_frozen_pair(
            series=series,
            attempt=aid,
            task=task,
            source_task_root=ref["source_task_root"],
            source_folder=folder,
            score_folder=series / "saved-pair-scores" / aid,
            frozen_sha256=ref["frozen_sha256"],
            freeze_sha256=digest(freeze),
            capacity_folder=series,
        )
    result = dict(scores)
    result.update(
        schema="bl043-comparison-v2",
        plan=plan,
        planned_tasks=len(rows),
        planned_attempts=len(rows) + len(bound["saved_pairs"]),
        complete_pairs=len(scores),
        incomplete_pairs={
            aid: read(series / aid / "incomplete.json") for aid in bound["incomplete"]
        },
        historical_records=(
            read(series / "plan.json").get("continuation", {}).get("historical_records", [])
            if (series / "plan.json").is_file()
            else []
        ),
    )
    record(series / "comparison.json", result)


def score_frozen_pair(
    *,
    series,
    attempt,
    task,
    source_task_root,
    source_folder,
    score_folder,
    frozen_sha256,
    freeze_sha256,
    capacity_folder,
):
    import base64

    from .engine_dev import engine_result
    from .host_evaluator_worker import score_request

    tid = task["task_id"]
    frozen_path = source_folder / "frozen.json"
    require(digest(frozen_path) == frozen_sha256, "frozen pair changed")
    frozen = read(frozen_path)
    result = {"task_id": tid}
    for side in ("direct", "engine"):
        arm = source_folder / side
        data = (arm / "frozen-candidate.py").read_bytes()
        checksum = hashlib.sha256(data).hexdigest()
        require(checksum == frozen["hashes"][side], "frozen candidate changed")
        pin = dict(
            attempt_id=attempt,
            candidate=checksum,
            freeze=freeze_sha256,
            side=side,
            task_id=tid,
        )
        out_arm = score_folder / side
        out_arm.mkdir(parents=True, exist_ok=True)
        path = out_arm / "score.json"
        if not path.exists():
            require(not (out_arm / "score-started.json").exists(), "started score cannot be replayed")
            capacity(capacity_folder, task)
            record(out_arm / "score-started.json", dict(pin=pin, at=time.time()))
            grade = score_request(
                dict(
                    schema="bananloop-autonomous-v01-host-public-dev-worker-v1",
                    task=task,
                    candidate_base64=base64.b64encode(data).decode(),
                    source_task_root=source_task_root,
                    timeout_seconds=300,
                )
            )
            engine_result(grade, tid)
            require(not _active_containers(), "scorer container remains")
            record(path, dict(pin=pin, grade=grade, at=time.time()))
        item = read(path)
        require(item["pin"] == pin, "grade binding mismatch")
        engine_result(item["grade"], tid)
        result[side] = item["grade"]["dev_score"]
    delta = result["engine"] - result["direct"]
    result["gain"] = delta if task["adapter"]["direction"] == "MAXIMIZE" else -delta
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["prepare", "execute"])
    parser.add_argument("series", type=Path)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--pilot", type=Path)
    parser.add_argument("--plan-sha256")
    parser.add_argument("--one-pair", action="store_true", help="Yield at the next pair boundary")
    args = parser.parse_args()
    require(sys.flags.optimize == 0 and ROOT == Path.cwd(), "run from a clean checkout")
    require(not command("git", "status", "--porcelain"), "source tree is dirty")
    source_sha = command("git", "rev-parse", "HEAD")
    series = args.series.resolve()
    catalogue = read(Path(__file__).with_name("task-catalogue.json"))["tasks"]
    require(len(catalogue) == len({t["task_id"] for t in catalogue}) == 12, "invalid catalogue")
    plan = series / "plan.json"
    if args.action == "prepare":
        require(args.source and args.pilot, "supply --source and --pilot")
        pilot = args.pilot.resolve()
        comparison = read(pilot / "assessment/comparison.json")
        require(
            comparison["task"] == CARPS_TASK_ID
            and not comparison["processes"]
            and not comparison["containers"],
            "pilot incomplete",
        )
        require(
            comparison["freeze"] == digest(pilot / "assessment/freeze.json"),
            "pilot freeze mismatch",
        )
        for side in ["engine", "direct"]:
            grade = read(pilot / "assessment" / side / "grade.json")
            require(
                grade["freeze"] == comparison["freeze"]
                and grade["result"]["status"] == "GRADED"
                and grade["result"]["dev_cells"] == 8
                and grade["result"]["task_id"] == CARPS_TASK_ID
                and grade["candidate_sha256"]
                == read(pilot / "assessment/freeze.json")["hashes"][side]
                and comparison["public_dev"][side] == grade["result"]["dev_score"],
                "bad pilot grade",
            )
        rows = [inventory(t, args.source.resolve()) for t in catalogue]
        series.mkdir(mode=0o700)
        print(
            record(
                plan,
                dict(
                    rows=rows,
                    source=source_sha,
                    pilot=digest(pilot / "assessment/comparison.json"),
                    profile=PROFILE,
                    systems=["codex_direct", "classic_engine"],
                    seconds=DURATION,
                    model=MODEL,
                    effort=EFFORT,
                    capacity=1,
                    final_as_is=True,
                    global_freeze=True,
                ),
            )
        )
        return
    require(digest(plan) == args.plan_sha256, "supply exact plan digest to execute")
    config = read(plan)
    has_cate = any(row["task"]["task_id"] == CATE_TASK_ID for row in config.get("rows", []))
    if has_cate:
        require(
            config.get("memory_admission") == CATE_ADMISSION_PLAN,
            "CausalPFN memory admission pin changed",
        )
    has_act = any(row["task"]["task_id"] == ACT_TASK_ID for row in config.get("rows", []))
    if has_act:
        require(
            config.get("memory_admission") == ACT_ADMISSION_PLAN,
            "ACT memory admission pin changed",
        )
    require(
        config["source"] == source_sha
        and config["seconds"] == DURATION
        and config["model"] == MODEL
        and config["effort"] == EFFORT
        and config["profile"] == PROFILE
        and config["systems"] == ["codex_direct", "classic_engine"]
        and config["capacity"] == 1
        and config["final_as_is"] is True
        and config["global_freeze"] is True,
        "configuration drift",
    )
    validate_rows(config["rows"], catalogue)
    attempt_ids = {attempt_id(row) for row in config["rows"]}
    saved = validate_saved_pairs(config.get("saved_pairs", []))
    require(not (attempt_ids & set(saved)), "attempt_id collides with saved pair")
    validate_prior_attempts(config.get("prior_attempts", []))
    continuation = config.get("continuation")
    require(isinstance(continuation, dict), "continuation history missing")
    require(continuation.get("parent_series"), "continuation parent missing")
    validate_continuation(continuation["parent_series"], continuation)
    with (resolve_daily_ledger_path().parent / "classic.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for row in config["rows"]:
            folder = attempt_folder(series, row)
            if folder.exists():
                require(
                    (folder / "manifest.json").is_file()
                    and read(folder / "manifest.json")["series"] == args.plan_sha256
                    and read(folder / "manifest.json").get("attempt_id", attempt_id(row))
                    == attempt_id(row),
                    "unexpected series",
                )
                if not (folder / "frozen.json").exists() and not (folder / "incomplete.json").exists():
                    direct_result = folder / "direct" / "result.json"
                    engine_started = folder / "engine" / "started.json"
                    require(direct_result.is_file(), "existing pair has no Direct result")
                    recorded = read(direct_result)["result"]
                    require(
                        recorded.get("status") == "INTERRUPTED_UNKNOWN"
                        and recorded.get("host_evaluator", {}).get("status") == "UNKNOWN"
                        and not engine_started.exists()
                        and not (folder / "engine" / "result.json").exists(),
                        "existing pair is not a safely classifiable Direct interruption",
                    )
                    record(
                        folder / "incomplete.json",
                        dict(
                            status="INCOMPLETE_PAIR",
                            reason="DIRECT_INTERRUPTED_UNKNOWN",
                            direct_result_sha256=digest(direct_result),
                            engine_status="NOT_STARTED",
                            manifest=digest(folder / "manifest.json"),
                            at=time.time(),
                        ),
                    )
                require(
                    (folder / "frozen.json").exists() or (folder / "incomplete.json").exists(),
                    "unfinished pair, inspect before continuing",
                )
                if (folder / "incomplete.json").exists():
                    item = read(folder / "incomplete.json")
                    require(
                        item.get("direct_result_sha256")
                        == digest(folder / "direct" / "result.json"),
                        "incomplete Direct evidence changed",
                    )
                continue
            require(not (series / "global-freeze.json").exists(), "cannot dispatch after freeze")
            run_pair(series, args.plan_sha256, row)
            if args.one_pair:
                return
        if not (series / "comparison.json").exists():
            assess(series, config["rows"], args.plan_sha256)


if __name__ == "__main__":
    main()
