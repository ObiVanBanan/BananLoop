#!/usr/bin/env python3
"""Verify the safe, published BL-006 replacement evidence without inference."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tarfile
import tempfile
from pathlib import Path
from typing import Any

from admission import canonical_manifest_sha, source_tree_sha256


HERE = Path(__file__).resolve().parent
PUBLISHED = HERE / "published-evidence"
RUNS = ("run-01", "run-02")
LABELS = (503, 607, 709, 811, 919)
ARMS = ("deterministic", "llm")


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"expected JSON object: {path}")
    return value


def verify() -> dict[str, Any]:
    manifest_path = HERE / "manifest.json"
    manifest = read_json(manifest_path)
    manifest_sha = manifest.get("manifest_sha256")
    if not isinstance(manifest_sha, str) or canonical_manifest_sha(manifest) != manifest_sha:
        raise ValueError("canonical manifest digest mismatch")

    index = read_json(PUBLISHED / "receipt-index.json")
    if index.get("manifest_sha256") != manifest_sha:
        raise ValueError("receipt index is bound to another manifest")
    for relative, expected in index.get("published_files_sha256", {}).items():
        path = PUBLISHED / relative
        if not path.is_file() or sha256_file(path) != expected:
            raise ValueError(f"published receipt digest mismatch: {relative}")
    for relative, expected in index.get("local_full_primary_receipts_sha256", {}).items():
        path = HERE / relative
        if path.exists() and sha256_file(path) != expected:
            raise ValueError(f"local primary receipt digest mismatch: {relative}")
        if relative.startswith("receipts/"):
            published_copy = PUBLISHED / relative.removeprefix("receipts/")
            if published_copy.is_file() and sha256_file(published_copy) != expected:
                raise ValueError(f"published copy differs from its local primary receipt: {relative}")

    preflight = HERE / "native-runtime-preflight.json"
    if sha256_file(preflight) != manifest["environment"]["native_runtime_attestation_sha256"]:
        raise ValueError("native runtime attestation digest mismatch")
    with tempfile.TemporaryDirectory(prefix="bl006-verify-source-") as temp_dir:
        source_archive = HERE / "source-59056c8.tar"
        if not source_archive.is_file():
            source_archive = Path(temp_dir) / "source-59056c8.tar"
            subprocess.run([
                "git", "archive", "--format=tar", "--output", str(source_archive),
                manifest["source"]["revision"],
            ], cwd=HERE.parents[1], check=True, capture_output=True)
        if sha256_file(source_archive) != manifest["source"]["archive_sha256"]:
            raise ValueError("pinned source archive digest mismatch")
        source_root = Path(temp_dir) / "source"
        source_root.mkdir()
        with tarfile.open(source_archive, "r:") as archive:
            archive.extractall(source_root, filter="data")
        (source_root / ".source_sha").write_text(manifest["source"]["revision"] + "\n")
        if source_tree_sha256(source_root) != manifest["source"]["tree_sha256"]:
            raise ValueError("source archive extraction differs from the frozen source tree")
    gates = read_json(HERE / "admission-gates.json")
    if (gates.get("manifest_sha256") != manifest_sha
            or gates.get("result") != "PASS"
            or gates.get("negative_gate_count") != 25
            or gates.get("real_codex_exec_calls") != 0
            or gates.get("evaluator_calls") != 0
            or any(g.get("result") != "DENIED" or g.get("real_dispatches") != 0
                   for g in gates.get("negative_gates", []))):
        raise ValueError("admission gate evidence is incomplete or mismatched")

    summary = read_json(PUBLISHED / "two-run-summary.json")
    outcomes = read_json(PUBLISHED / "trial-outcomes.json")
    if (summary.get("status") != "completed"
            or summary.get("manifest_sha256") != manifest_sha
            or summary.get("completed_runs") != list(RUNS)
            or outcomes.get("manifest_sha256") != manifest_sha):
        raise ValueError("two-run summary/outcomes are incomplete or mismatched")
    trials = outcomes.get("trials", [])
    if len(trials) != len(RUNS) * len(LABELS) * len(ARMS):
        raise ValueError("expected 20 published trial outcomes")

    pair_counts = {run_id: {"llm_wins": 0, "ties": 0, "llm_losses": 0}
                   for run_id in RUNS}
    verified_trials = 0
    totals = {run_id: {"codex": 0, "evaluator": 0, "campaigns": 0}
              for run_id in RUNS}
    arm_totals = {
        run_id: {arm: {"campaigns": 0, "agent_calls": 0, "codex": 0,
                       "evaluator_receipts": 0, "unknown_action_outcomes": 0}
                 for arm in ARMS}
        for run_id in RUNS
    }
    for run_id in RUNS:
        run_receipt = read_json(PUBLISHED / run_id / "run-receipt.json")
        if (run_receipt.get("status") != "completed"
                or run_receipt.get("manifest_sha256") != manifest_sha
                or run_receipt.get("campaigns") != 10
                or run_receipt.get("codex_invocations") != 15
                or run_receipt.get("evaluator_receipts") != 20):
            raise ValueError(f"run receipt failed its frozen resource envelope: {run_id}")
        run_trials = [t for t in trials if t.get("run_id") == run_id]
        if len(run_trials) != 10:
            raise ValueError(f"expected ten trials for {run_id}")
        outcomes_by_label: dict[int, dict[str, dict[str, Any]]] = {}
        for item in run_trials:
            label, arm = item.get("label"), item.get("arm")
            if label not in LABELS or arm not in ARMS:
                raise ValueError(f"unexpected trial slot: {run_id}/{label}/{arm}")
            trial_dir = PUBLISHED / run_id / f"label-{label}-{arm}"
            receipt = read_json(trial_dir / "receipt.json")
            admission = read_json(trial_dir / "admission.json")
            report = (trial_dir / "campaign-report.md").read_text(encoding="utf-8")
            if (receipt.get("run_id") != run_id or receipt.get("label") != label
                    or receipt.get("arm") != arm or receipt.get("status") != "completed"
                    or receipt.get("workspace_codex_config_present") is not False
                    or admission.get("manifest_sha256") != manifest_sha
                    or item.get("campaign_report_sha256") != sha256_file(trial_dir / "campaign-report.md")):
                raise ValueError(f"trial receipt/admission mismatch: {run_id}/{label}/{arm}")
            outcome_match = re.search(r"- Outcome: \*\*(.*?)\*\*", report)
            score_match = re.search(
                r"Baseline → final: `([^`]+)` → `([^`]+)` \(delta `([^`]+)`\)", report,
            )
            if not outcome_match or not score_match:
                raise ValueError(f"campaign report lacks an outcome or score: {run_id}/{label}/{arm}")
            if (item.get("campaign_outcome") != outcome_match.group(1)
                    or item.get("baseline_quality") != float(score_match.group(1))
                    or item.get("final_quality") != float(score_match.group(2))
                    or item.get("reported_champion_delta") != float(score_match.group(3))):
                raise ValueError(f"outcome index differs from campaign report: {run_id}/{label}/{arm}")
            outcomes_by_label.setdefault(label, {})[arm] = item
            totals[run_id]["codex"] += int(item["codex_invocations_this_trial"])
            totals[run_id]["evaluator"] += int(item["evaluator_receipts"])
            totals[run_id]["campaigns"] += 1
            arm_row = arm_totals[run_id][arm]
            arm_row["campaigns"] += 1
            arm_row["agent_calls"] += int(item["bananloop_agent_calls"])
            arm_row["codex"] += int(item["codex_invocations_this_trial"])
            arm_row["evaluator_receipts"] += int(item["evaluator_receipts"])
            arm_row["unknown_action_outcomes"] += int(item["unknown_action_outcomes"])
            verified_trials += 1

        for label in LABELS:
            arms = outcomes_by_label.get(label, {})
            if set(arms) != set(ARMS):
                raise ValueError(f"missing paired arm: {run_id}/{label}")
            delta = arms["llm"]["final_quality"] - arms["deterministic"]["final_quality"]
            if delta > 0:
                pair_counts[run_id]["llm_wins"] += 1
            elif delta < 0:
                pair_counts[run_id]["llm_losses"] += 1
            else:
                pair_counts[run_id]["ties"] += 1

        if totals[run_id] != {"codex": 15, "evaluator": 20, "campaigns": 10}:
            raise ValueError(f"trial counts do not reconcile to run receipt: {run_id}")
        expected_arms = {
            "deterministic": {"campaigns": 5, "agent_calls": 5, "codex": 5,
                               "evaluator_receipts": 10, "unknown_action_outcomes": 0},
            "llm": {"campaigns": 5, "agent_calls": 10, "codex": 10,
                    "evaluator_receipts": 10, "unknown_action_outcomes": 0},
        }
        if arm_totals[run_id] != expected_arms:
            raise ValueError(f"arm-level counts do not reconcile for {run_id}")

    if verified_trials != 20:
        raise ValueError("not all published trial outcomes were verified")
    ledger = (PUBLISHED / "codex-invocations.jsonl").read_text(encoding="utf-8").splitlines()
    if len(ledger) != 30:
        raise ValueError("Codex invocation ledger count mismatch")

    return {
        "manifest_sha256": manifest_sha,
        "negative_admission_gates_denied": 25,
        "real_dispatches_during_gate_checks": 0,
        "verified_trials": verified_trials,
        "runs": totals,
        "selector_arm_totals": arm_totals,
        "selector_pair_counts_llm_vs_deterministic": pair_counts,
        "scope_warning": "The BL-006 selector reproducibility experiment is separate from the broader, unaccepted Issue #64 ordinary-Codex-vs-BananLoop release benchmark.",
    }


if __name__ == "__main__":
    print(json.dumps(verify(), sort_keys=True))
