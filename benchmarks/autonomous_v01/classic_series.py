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


def require(condition, explanation):
    if not condition:
        raise RuntimeError(explanation)


def read(path):
    return json.loads(path.read_bytes())


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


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


def capacity(folder, task):
    mem = int(Path("/proc/meminfo").read_text().split("MemAvailable:")[1].split()[0]) // 1024
    resources = task["resources"]
    require(mem >= resources["memory_mb"], "insufficient RAM")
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
        available = int(self.deadline - time.monotonic()) - evaluator_reserve
        return max(1, min(default, available))

    @staticmethod
    def _deadline_reserve_seconds(kind, evaluator_reserve_seconds):
        return evaluator_reserve_seconds + (
            MODEL_CALL_RESERVE_SECONDS if kind == "agent" else 0
        )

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
        dict(start=start, deadline=start + DURATION, manifest=manifest, ram_mib=pre),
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
            result = engine.run()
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
    require(result["status"] in {"GOAL_MET", "STOPPED"}, "Engine did not finish normally")
    snapshot = result["champion_snapshot"]
    require(snapshot is not None, "no verified Engine champion")
    return subprocess.check_output(
        ["git", "-C", paths.workspace, "show", snapshot + ":" + path], timeout=30
    )


def run_direct(folder, row, manifest, preflight, base):
    task = row["task"]
    tid = task["task_id"]
    source = Path(row["source_task_root"])
    desc = folder / (tid + ".json")
    arm = folder / "direct"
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
    record(arm / "started.json", dict(start=start, deadline=start + DURATION, binding=binding))
    result = backend.run(tid + "--codex_direct", task, arm, start + DURATION, usage)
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
    folder = series / tid
    current = inventory(task, Path(row["source_task_root"]).parent)
    require(current == row, "input drift")
    ram = capacity(series, task)
    folder.mkdir(mode=0o700)
    base = baseline(folder / "initial", row)
    desc = record(folder / (tid + ".json"), runtime(task, Path(row["source_task_root"])))
    mh = record(folder / "manifest.json", dict(series=plan, base=base, runtime=desc, task_id=tid))
    pre = record(folder / "preflight.json", dict(manifest=mh, ram_mib=ram, checked_at=time.time()))
    ledger = DailyBudgetLedger(
        resolve_daily_ledger_path(), limit_seconds=CLASSIC_SERIES_LIMIT_SECONDS
    )
    try:
        reservation = ledger.reserve_pair(
            "engine-" + plan + "-" + tid,
            profile_id=PROFILE,
            cleanup_reserve_seconds=180,
            scoring_reserve_seconds=600,
        )
        require(reservation["created"], "duplicate reservation")
        record(folder / "reservation.json", reservation)
    finally:
        ledger.close()
    print("Starting Direct", tid, flush=True)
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
                reason="DIRECT_INTERRUPTED_UNKNOWN",
                direct_result_sha256=digest(folder / "direct" / "result.json"),
                engine_status="NOT_STARTED",
                manifest=mh,
                at=time.time(),
            ),
        )
    print("Starting Engine", tid, flush=True)
    engine = run_engine(folder, row, mh)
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
    return record(folder / "frozen.json", dict(hashes=hashes, manifest=mh, at=time.time()))


def freeze_all(series, rows, plan):
    refs = {}
    incomplete = {}
    for row in rows:
        tid = row["task"]["task_id"]
        folder = series / tid
        require(read(folder / "manifest.json")["series"] == plan, "series binding mismatch")
        if not (folder / "frozen.json").exists():
            item = read(folder / "incomplete.json")
            require(
                item["status"] == "INCOMPLETE_PAIR"
                and item["manifest"] == digest(folder / "manifest.json")
                and item["direct_result_sha256"] == digest(folder / "direct" / "result.json"),
                "incomplete pair binding mismatch",
            )
            incomplete[tid] = digest(folder / "incomplete.json")
            continue
        item = read(folder / "frozen.json")
        require(item["manifest"] == digest(folder / "manifest.json"), "pair binding mismatch")
        for side in ["direct", "engine"]:
            require(
                item["hashes"][side] == digest(folder / side / "frozen-candidate.py"),
                "candidate changed",
            )
        refs[tid] = digest(folder / "frozen.json")
    require(len(refs) + len(incomplete) == len(rows), "unaccounted series row")
    return dict(plan=plan, pairs=refs, incomplete=incomplete)


def assess(series, rows, plan):
    from .engine_dev import engine_result
    from .host_evaluator_worker import score_request
    import base64

    bound = freeze_all(series, rows, plan)
    freeze = series / "global-freeze.json"
    if not freeze.exists():
        record(freeze, bound)
    require(read(freeze) == bound, "frozen set mismatch")
    scores = {}
    for row in rows:
        task = row["task"]
        tid = task["task_id"]
        folder = series / tid
        if tid in bound["incomplete"]:
            continue
        result = {}
        for side in ("direct", "engine"):
            arm = folder / side
            data = (arm / "frozen-candidate.py").read_bytes()
            checksum = hashlib.sha256(data).hexdigest()
            require(
                checksum == read(folder / "frozen.json")["hashes"][side]
                and digest(folder / "frozen.json") == bound["pairs"][tid],
                "frozen artifact changed",
            )
            pin = dict(candidate=checksum, freeze=digest(freeze), side=side, task_id=tid)
            path = arm / "score.json"
            if not path.exists():
                capacity(series, task)
                record(arm / "score-started.json", dict(pin=pin, at=time.time()))
                grade = score_request(
                    dict(
                        schema="bananloop-autonomous-v01-host-public-dev-worker-v1",
                        task=task,
                        candidate_base64=base64.b64encode(data).decode(),
                        source_task_root=row["source_task_root"],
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
        scores[tid] = result
    result = dict(scores)
    result.update(
        schema="bl043-comparison-v2",
        plan=plan,
        planned_tasks=len(rows),
        complete_pairs=len(scores),
        incomplete_pairs={
            tid: read(series / tid / "incomplete.json")
            for tid in bound["incomplete"]
        },
        historical_records=(
            read(series / "plan.json").get("continuation", {}).get("historical_records", [])
            if (series / "plan.json").is_file()
            else []
        ),
    )
    record(series / "comparison.json", result)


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
    configured = [r["task"] for r in config["rows"]]
    require(
        1 <= len(configured) <= len(catalogue)
        and len({task["task_id"] for task in configured}) == len(configured)
        and all(task in catalogue for task in configured),
        "catalogue drift",
    )
    continuation = config.get("continuation")
    require(
        isinstance(continuation, dict)
        and continuation.get("schema") == "bl043-continuation-v2"
        and continuation.get("parent_series")
        and continuation.get("historical_records"),
        "continuation history missing",
    )
    parent = Path(continuation["parent_series"])
    require(digest(parent / "plan.json") == continuation["parent_plan_sha256"], "parent plan changed")
    for history in continuation["historical_records"]:
        historic_task = parent / history["task_id"]
        evidence = historic_task / history["evidence_file"]
        require(digest(evidence) == history["evidence_sha256"], "historical evidence changed")
        if history["status"] == "FROZEN_PAIR_LEGACY_PLAN":
            frozen = read(evidence)
            require(
                frozen["manifest"] == digest(historic_task / "manifest.json")
                and frozen["hashes"]["direct"]
                == digest(historic_task / "direct" / "frozen-candidate.py")
                and frozen["hashes"]["engine"]
                == digest(historic_task / "engine" / "frozen-candidate.py"),
                "legacy frozen pair binding mismatch",
            )
        elif history["status"] == "DIRECT_INTERRUPTED_UNKNOWN_ENGINE_NOT_STARTED":
            interrupted = read(evidence)["result"]
            require(
                interrupted["status"] == "INTERRUPTED_UNKNOWN"
                and interrupted["host_evaluator"]["status"] == "UNKNOWN"
                and not (historic_task / "engine" / "started.json").exists()
                and not (historic_task / "engine" / "result.json").exists(),
                "legacy unknown arm was not preserved",
            )
        else:
            raise RuntimeError("unknown historical record status")
    with (resolve_daily_ledger_path().parent / "classic.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for row in config["rows"]:
            folder = series / row["task"]["task_id"]
            if folder.exists():
                require(
                    read(folder / "manifest.json")["series"] == args.plan_sha256,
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
                        item["direct_result_sha256"] == digest(folder / "direct" / "result.json"),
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
