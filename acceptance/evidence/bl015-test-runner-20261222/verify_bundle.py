from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parent
REPORT_NAME = re.compile(r"^campaign/reports/v2-optimization-.+\.json$")


def _read_json(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"expected JSON object: {path.relative_to(ROOT)}")
    return value


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify() -> dict[str, int | str]:
    manifest = _read_json(ROOT / "manifest.json")
    file_index = _read_json(ROOT / "bundle-files.sha256.json").get("files")
    if not isinstance(file_index, list) or not file_index:
        raise ValueError("bundle checksum index is empty or malformed")
    for item in file_index:
        rel = Path(item["path"])
        if rel.is_absolute() or ".." in rel.parts:
            raise ValueError("unsafe bundle path")
        path = ROOT / rel
        if not path.is_file() or path.stat().st_size != item["size_bytes"]:
            raise ValueError(f"missing or size-mismatched file: {rel}")
        if _sha256(path) != item["sha256"]:
            raise ValueError(f"digest mismatch: {rel}")

    report_rel = manifest["report_path"]
    if not REPORT_NAME.fullmatch(report_rel):
        raise ValueError("unexpected report locator")
    report = _read_json(ROOT / report_rel)
    campaign_id = manifest["campaign_id"]
    if report.get("campaign_id") != campaign_id or report.get("status") != "ALL_NODES_COMPLETE":
        raise ValueError("report identity or terminal status differs from manifest")
    if report.get("terminal_unknown_attempts") != []:
        raise ValueError("campaign contains terminal UNKNOWN attempts")
    provider_calls = report.get("provider_calls")
    if (not isinstance(provider_calls, list)
            or any(item.get("status") != "COMPLETED" for item in provider_calls)):
        raise ValueError("provider-call receipts are incomplete")

    db_paths = {
        "parent": ROOT / manifest["parent_campaign_database_path"],
        "child": ROOT / manifest["campaign_database_path"],
    }
    registry_path = ROOT / manifest["registry_database_path"]
    with sqlite3.connect(f"file:{registry_path}?mode=ro", uri=True) as registry:
        allocation_id = report.get("parent", {}).get("allocation_id")
        allocation = registry.execute(
            "SELECT parent_id,child_id,state FROM child_allocations WHERE allocation_id=?",
            (allocation_id,),
        ).fetchone()
        if allocation != (manifest["parent_campaign_id"], campaign_id, "CLOSED"):
            raise ValueError("parent/child allocation lineage does not resolve")

    events = []
    databases = []
    for label, db_path in db_paths.items():
        db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        databases.append(db)
        expected_campaign = (manifest["parent_campaign_id"] if label == "parent"
                             else campaign_id)
        found_campaign = db.execute(
            "SELECT 1 FROM graph_campaign_identity WHERE campaign_id=?", (expected_campaign,),
        ).fetchone()
        if found_campaign is None:
            raise ValueError(f"campaign DB identity differs: {label}")
        events.extend((created_at, label, seq, event_type, payload_json)
                      for seq, event_type, payload_json, created_at in db.execute(
                          "SELECT seq,event_type,payload_json,created_at FROM events ORDER BY seq",
                      ).fetchall())
    try:
        for kind, table in (
            ("evaluator://receipt/", "evaluator_run_receipts"),
            ("integration://receipt/", "evaluator_integration_receipts"),
        ):
            for trace in report.get("decision_trace", []):
                for ref in trace.get("evidence_refs", []):
                    if ref.startswith(kind):
                        receipt_digest = ref.removeprefix(kind)
                        found = any(db.execute(
                            f"SELECT 1 FROM {table} WHERE receipt_digest=?",
                            (receipt_digest,),
                        ).fetchone() for db in databases)
                        if not found:
                            raise ValueError(f"unresolved durable receipt: {ref}")

        artifact_count = 0
        for trace in report.get("decision_trace", []):
            for ref in trace.get("evidence_refs", []):
                prefix = "artifact://sha256/"
                if ref.startswith(prefix):
                    digest = ref.removeprefix(prefix)
                    artifacts = [ROOT / area / "rpdi05" / "published" / digest
                                 for area in ("parent", "campaign")]
                    if not any(path.is_file() and _sha256(path) == digest for path in artifacts):
                        raise ValueError(f"unresolved content-addressed artifact: {ref}")
                    artifact_count += 1
    finally:
        for db in databases:
            db.close()

    if len(events) != manifest["event_count"]:
        raise ValueError("event count differs from manifest")
    timeline = [json.loads(line) for line in (ROOT / manifest["timeline_path"]).read_text(
        encoding="utf-8").splitlines() if line]
    expected_timeline = [
        {"campaign": label, "seq": seq, "event_type": event_type, "created_at": created_at,
         "payload_sha256": hashlib.sha256(payload.encode()).hexdigest()}
        for created_at, label, seq, event_type, payload in sorted(events)
    ]
    if timeline != expected_timeline:
        raise ValueError("retained timeline does not match durable DB event rows")
    scores = _read_json(ROOT / manifest["scores_path"])
    if scores.get("campaign_id") != campaign_id or scores.get("status") != report["status"]:
        raise ValueError("score summary identity differs from final report")
    if scores.get("baseline_candidate_delta") != report.get("baseline_candidate_delta"):
        raise ValueError("score summary differs from final report")

    return {"campaign_id": campaign_id, "parent_campaign_id": manifest["parent_campaign_id"],
            "events": len(events),
            "report_references_checked": artifact_count + sum(
                ref.startswith(("evaluator://receipt/", "integration://receipt/"))
                for trace in report.get("decision_trace", [])
                for ref in trace.get("evidence_refs", [])),
            "retained_files": len(file_index), "status": report["status"]}


if __name__ == "__main__":
    print(json.dumps(verify(), sort_keys=True))
