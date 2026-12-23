"""Offline inventory and comparison of every layer in two ``docker save`` files.

This tool records local content evidence only.  It does not authenticate an
image publisher, a registry digest, or the correctness of a remote service.
Layer entries (including dot paths and OCI whiteouts) are hashed in place and
never extracted to disk.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import tarfile
from pathlib import Path
from typing import Any

SCHEMA = "bananloop-carps-image-layer-content-audit-v1"
_SHA = re.compile(r"^[0-9a-f]{64}$")


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _member_record(layer: tarfile.TarFile, member: tarfile.TarInfo) -> tuple[dict[str, Any], bytes | None]:
    record: dict[str, Any] = {
        "path": member.name.removeprefix("./"),
        "kind": ("file" if member.isfile() else "directory" if member.isdir()
                 else "symlink" if member.issym() else "hardlink" if member.islnk() else "other"),
        "mode": member.mode, "uid": member.uid, "gid": member.gid,
        "mtime": member.mtime, "size": member.size,
        "pax_headers": dict(sorted(member.pax_headers.items())),
    }
    payload = None
    if member.isfile():
        stream = layer.extractfile(member)
        if stream is None:
            raise ValueError(f"layer file has no payload: {member.name}")
        payload = stream.read()
        record["sha256"] = _sha(payload)
    if member.issym() or member.islnk():
        record["link_target"] = member.linkname
    if member.name.rsplit("/", 1)[-1].startswith(".wh."):
        record["whiteout"] = True
    if any(part.startswith(".") for part in Path(record["path"]).parts):
        record["hidden_path"] = True
    return record, payload


def _saved_image(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise ValueError("docker-save input must be a regular file")
    with tarfile.open(path, "r:") as saved:
        manifest_raw = saved.extractfile("manifest.json")
        if manifest_raw is None:
            raise ValueError("docker-save archive lacks manifest.json")
        manifests = json.load(manifest_raw)
        if not isinstance(manifests, list) or len(manifests) != 1:
            raise ValueError("docker-save archive must contain exactly one image")
        manifest = manifests[0]
        config_name = manifest.get("Config")
        config_stream = saved.extractfile(config_name) if isinstance(config_name, str) else None
        if config_stream is None:
            raise ValueError("docker-save archive lacks image config")
        config_raw = config_stream.read()
        config = json.loads(config_raw)
        config_digest = _sha(config_raw)
        if Path(config_name).name.split(".", 1)[0] != config_digest:
            raise ValueError("image config digest does not match docker-save config bytes")
        diff_ids = config.get("rootfs", {}).get("diff_ids")
        layer_names = manifest.get("Layers")
        if not isinstance(layer_names, list) or not isinstance(diff_ids, list) or len(layer_names) != len(diff_ids):
            raise ValueError("docker-save layers do not match image config diff IDs")
        layers = []
        for index, (name, diff_id) in enumerate(zip(layer_names, diff_ids, strict=True), 1):
            if not isinstance(name, str) or not isinstance(diff_id, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", diff_id):
                raise ValueError("image layer reference is malformed")
            layer_stream = saved.extractfile(name)
            if layer_stream is None:
                raise ValueError("docker-save archive references a missing layer")
            layer_raw = layer_stream.read()
            entries: dict[str, dict[str, Any]] = {}
            payloads: dict[str, bytes] = {}
            with tarfile.open(fileobj=io.BytesIO(layer_raw), mode="r:*") as layer:
                for member in layer:
                    record, payload = _member_record(layer, member)
                    key = record["path"]
                    if not key:
                        continue
                    if key in entries:
                        raise ValueError("layer contains duplicate member paths")
                    entries[key] = record
                    if payload is not None:
                        payloads[key] = payload
            layers.append({"index": index, "diff_id": diff_id,
                "layer_tar_sha256": _sha(layer_raw), "entry_count": len(entries),
                "hidden_entry_count": sum(bool(x.get("hidden_path")) for x in entries.values()),
                "whiteout_count": sum(bool(x.get("whiteout")) for x in entries.values()),
                "entries": [entries[key] for key in sorted(entries)],
                "_entries": entries, "_payloads": payloads})
        effective = _effective_rootfs(layers)
        effective_manifest = [effective[key][0] for key in sorted(effective)]
        return {"docker_save_manifest_sha256": _sha(_canonical(manifest)),
                "config_sha256": config_digest, "config_diff_ids": list(diff_ids),
                "layer_digest_binding": "DOCKER_SAVE_EXPORT_BYTES_ARE_NOT_VERIFIED_AGAINST_CONFIG_DIFFIDS",
                "created": config.get("created"), "repo_tags": sorted(manifest.get("RepoTags") or []),
                "layers": layers, "_effective": effective,
                "effective_rootfs_manifest_sha256": _sha(_canonical(effective_manifest)),
                "effective_rootfs_path_count": len(effective),
                "effective_rootfs_hidden_path_count": sum(
                    any(part.startswith(".") for part in Path(key).parts) for key in effective)}


def _effective_rootfs(layers: list[dict[str, Any]]) -> dict[str, tuple[dict[str, Any], bytes | None]]:
    """Apply overlay whiteouts without extracting or dropping hidden layer data."""
    merged: dict[str, tuple[dict[str, Any], bytes | None]] = {}
    for layer in layers:
        entries = layer["_entries"]
        payloads = layer["_payloads"]
        for path, entry in entries.items():
            name = path.rsplit("/", 1)[-1]
            parent = path.rpartition("/")[0]
            if name == ".wh..wh..opq":
                prefix = parent + "/" if parent else ""
                for existing in list(merged):
                    if existing.startswith(prefix) and existing != parent:
                        merged.pop(existing, None)
            elif name.startswith(".wh."):
                target = f"{parent}/{name[4:]}" if parent else name[4:]
                merged.pop(target, None)
        for path, entry in entries.items():
            if entry.get("whiteout"):
                continue
            merged[path] = (entry, payloads.get(path))
    return merged


def _classify(path: str, left: dict[str, Any] | None, right: dict[str, Any] | None,
              left_payload: bytes | None, right_payload: bytes | None) -> str:
    if left is None or right is None:
        return "PATH_SET_OR_WHITEOUT_DIFFERENCE"
    if left == right:
        return "IDENTICAL"
    def without_time(entry: dict[str, Any]) -> dict[str, Any]:
        value = {key: item for key, item in entry.items() if key != "mtime"}
        pax = value.get("pax_headers")
        if isinstance(pax, dict):
            value["pax_headers"] = {key: item for key, item in pax.items()
                                    if key not in {"mtime", "atime", "ctime"}}
        return value
    if without_time(left) == without_time(right):
        return "METADATA_ONLY"
    if (path.endswith(".pyc") and left_payload is not None and right_payload is not None
            and len(left_payload) == len(right_payload) and len(left_payload) >= 16
            and left_payload[16:] == right_payload[16:]):
        return "PYTHON_BYTECODE_SOURCE_TIMESTAMP_HEADER_ONLY"
    if path == "etc/shadow" and left_payload is not None and right_payload is not None:
        try:
            a = {x.split(":", 1)[0]: x.split(":") for x in left_payload.decode().splitlines()}
            b = {x.split(":", 1)[0]: x.split(":") for x in right_payload.decode().splitlines()}
            if set(a) == set(b) and all(len(a[k]) == len(b[k]) == 9 for k in a):
                password_fields_locked = all(a[k][1] in {"!", "*"} and b[k][1] in {"!", "*"} for k in a)
                only_agent_last_change = all(
                    (a[k][:2] == b[k][:2] and a[k][3:] == b[k][3:])
                    and (k != "agent" or a[k][2] != b[k][2]) for k in a
                )
                if password_fields_locked and only_agent_last_change:
                    return "LOCKED_AGENT_ACCOUNT_LAST_CHANGE_FIELD_ONLY"
        except (UnicodeError, ValueError):
            pass
    if path in {"var/cache/ldconfig/aux-cache", "var/log/apt/history.log",
                "var/log/apt/term.log", "var/log/dpkg.log"}:
        if path.startswith("var/log/") and left_payload is not None and right_payload is not None:
            timestamp = re.compile(rb"(?:[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9:.+Z-]+|[0-9]{4}-[0-9]{2}-[0-9]{2})")
            if timestamp.sub(b"<TIME>", left_payload) == timestamp.sub(b"<TIME>", right_payload):
                return "BUILD_LOG_TIMESTAMP_ONLY"
            return "BUILD_LOG_CONTENT_DIFFERENCE_REQUIRES_REVIEW"
        return "BUILD_CACHE_CONTENT_DIFFERENCE_REQUIRES_REVIEW"
    return "UNCLASSIFIED_CONTENT_DIFFERENCE"


def build_audit(*, pinned_archive: Path, clean_archive: Path,
                pinned_image_id: str, clean_image_id: str,
                source_revision: str, dockerfile_sha256: str,
                dockerignore_sha256: str) -> dict[str, Any]:
    """Inventory every saved layer and classify every entry difference."""
    if (not re.fullmatch(r"sha256:[0-9a-f]{64}", pinned_image_id)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", clean_image_id)
            or pinned_image_id == clean_image_id
            or not _SHA.fullmatch(dockerfile_sha256) or not _SHA.fullmatch(dockerignore_sha256)
            or not re.fullmatch(r"[0-9a-f]{40}", source_revision)):
        raise ValueError("image audit scope pins are malformed")
    left = _saved_image(Path(pinned_archive))
    right = _saved_image(Path(clean_archive))
    l_layers, r_layers = left.pop("layers"), right.pop("layers")
    l_effective, r_effective = left.pop("_effective"), right.pop("_effective")
    layer_results = []
    for index in range(max(len(l_layers), len(r_layers))):
        if index >= len(l_layers) or index >= len(r_layers):
            layer_results.append({"index": index + 1, "classification": "LAYER_COUNT_MISMATCH"})
            continue
        a, b = l_layers[index], r_layers[index]
        ae, be = a.pop("_entries"), b.pop("_entries")
        ap, bp = a.pop("_payloads"), b.pop("_payloads")
        changes = []
        for path in sorted(set(ae) | set(be)):
            x, y = ae.get(path), be.get(path)
            classification = _classify(path, x, y, ap.get(path), bp.get(path))
            if classification != "IDENTICAL":
                changes.append({"path": path, "classification": classification,
                    "pinned_entry_sha256": _sha(_canonical(x)) if x else None,
                    "clean_entry_sha256": _sha(_canonical(y)) if y else None})
        layer_results.append({"index": index + 1,
            "classification": "IDENTICAL_LAYER" if a["diff_id"] == b["diff_id"] else "LAYER_DIFF_REVIEWED",
            "pinned": a, "clean": b, "entry_differences": changes})
    left["layers"], right["layers"] = l_layers, r_layers
    effective_classes: dict[str, int] = {}
    effective_changed = 0
    effective_content_changed = 0
    for path in sorted(set(l_effective) | set(r_effective)):
        a = l_effective.get(path)
        b = r_effective.get(path)
        classification = _classify(path, a[0] if a else None, b[0] if b else None,
                                   a[1] if a else None, b[1] if b else None)
        if classification != "IDENTICAL":
            effective_changed += 1
            effective_classes[classification] = effective_classes.get(classification, 0) + 1
            if classification not in {"METADATA_ONLY", "PYTHON_BYTECODE_SOURCE_TIMESTAMP_HEADER_ONLY",
                                      "LOCKED_AGENT_ACCOUNT_LAST_CHANGE_FIELD_ONLY", "BUILD_LOG_TIMESTAMP_ONLY"}:
                effective_content_changed += 1
    unclassified = sum(item["classification"] == "UNCLASSIFIED_CONTENT_DIFFERENCE"
                       for layer in layer_results for item in layer.get("entry_differences", []))
    audit = {"schema": SCHEMA, "status": "COMPLETE_WITH_REVIEWABLE_DIFFERENCES",
        "authority": "operator_generated_local_layer_inventory_not_publisher_authenticated",
        "scope": {"pinned_image_id": pinned_image_id, "clean_image_id": clean_image_id,
            "registry_manifest_digest": None,
            "source_repository": "bespokelabsai/AutoResearchExam", "source_revision": source_revision,
            "dockerfile_sha256": dockerfile_sha256, "dockerignore_sha256": dockerignore_sha256},
        "pinned_image": left, "clean_image": right, "layer_comparison": layer_results,
        "effective_rootfs_comparison": {
            "pinned_manifest_sha256": left["effective_rootfs_manifest_sha256"],
            "clean_manifest_sha256": right["effective_rootfs_manifest_sha256"],
            "pinned_path_count": left["effective_rootfs_path_count"],
            "clean_path_count": right["effective_rootfs_path_count"],
            "changed_path_count": effective_changed,
            "content_difference_count": effective_content_changed,
            "difference_classes": dict(sorted(effective_classes.items())),
            "metadata_times_normalized_for_classification": True,
        },
        "summary": {"pinned_layer_count": len(l_layers), "clean_layer_count": len(r_layers),
            "identical_layer_count": sum(x["classification"] == "IDENTICAL_LAYER" for x in layer_results),
            "changed_entry_count": sum(len(x.get("entry_differences", [])) for x in layer_results),
            "unclassified_content_difference_count": unclassified,
            "review_required_content_difference_count": sum(
                item["classification"] not in {"IDENTICAL", "METADATA_ONLY",
                    "PYTHON_BYTECODE_SOURCE_TIMESTAMP_HEADER_ONLY",
                    "LOCKED_AGENT_ACCOUNT_LAST_CHANGE_FIELD_ONLY", "BUILD_LOG_TIMESTAMP_ONLY"}
                for layer in layer_results for item in layer.get("entry_differences", [])),
            "hidden_entry_count": sum(x["hidden_entry_count"] for x in l_layers),
            "clean_hidden_entry_count": sum(x["hidden_entry_count"] for x in r_layers),
            "whiteout_count": sum(x["whiteout_count"] for x in l_layers),
            "clean_whiteout_count": sum(x["whiteout_count"] for x in r_layers)}}
    audit["audit_sha256"] = _sha(_canonical(audit))
    return audit


def validate_audit(value: Any, *, expected_image_id: str,
                   expected_source_revision: str) -> None:
    """Validate complete shape and exact scope without promoting authority."""
    if not isinstance(value, dict) or value.get("schema") != SCHEMA:
        raise ValueError("CARPS image layer audit is missing or has an unknown schema")
    supplied = value.get("audit_sha256")
    body = {key: item for key, item in value.items() if key != "audit_sha256"}
    if (not isinstance(supplied, str) or supplied != _sha(_canonical(body))
            or value.get("authority") != "operator_generated_local_layer_inventory_not_publisher_authenticated"
            or value.get("scope", {}).get("pinned_image_id") != expected_image_id
            or value.get("scope", {}).get("source_revision") != expected_source_revision
            or value.get("status") != "COMPLETE_WITH_REVIEWABLE_DIFFERENCES"
            or not isinstance(value.get("layer_comparison"), list)
            or not isinstance(value.get("pinned_image", {}).get("layers"), list)
            or not isinstance(value.get("clean_image", {}).get("layers"), list)):
        raise ValueError("CARPS image layer audit is altered, incomplete, or bound to another pin")
    layers = value["layer_comparison"]
    pinned_layers, clean_layers = value["pinned_image"]["layers"], value["clean_image"]["layers"]
    if (not re.fullmatch(r"sha256:[0-9a-f]{64}", value.get("scope", {}).get("clean_image_id", ""))
            or value.get("scope", {}).get("registry_manifest_digest") is not None):
        raise ValueError("CARPS image audit identity scope is malformed or overclaims a registry digest")
    if (len(layers) != len(pinned_layers) or len(layers) != len(clean_layers)
            or any(not isinstance(layer, dict) or layer.get("index") != index
                   for index, layer in enumerate(layers, 1))):
        raise ValueError("CARPS image layer audit is incomplete")
    for inventory in (pinned_layers, clean_layers):
        for index, layer in enumerate(inventory, 1):
            entries = layer.get("entries") if isinstance(layer, dict) else None
            if (layer.get("index") != index or not isinstance(entries, list)
                    or layer.get("entry_count") != len(entries)
                    or not isinstance(layer.get("diff_id"), str)
                    or not re.fullmatch(r"sha256:[0-9a-f]{64}", layer["diff_id"])
                    or not isinstance(layer.get("layer_tar_sha256"), str)
                    or not _SHA.fullmatch(layer["layer_tar_sha256"])):
                raise ValueError("CARPS image layer inventory is malformed or incomplete")
            paths = [entry.get("path") for entry in entries if isinstance(entry, dict)]
            if len(paths) != len(entries) or paths != sorted(set(paths)):
                raise ValueError("CARPS image layer entry inventory has duplicate or unordered paths")
            if any(entry.get("kind") == "file" and (not isinstance(entry.get("sha256"), str)
                   or not _SHA.fullmatch(entry["sha256"]))
                   for entry in entries):
                raise ValueError("CARPS image layer file digest is missing")
            if layer.get("hidden_entry_count") != sum(bool(item.get("hidden_path")) for item in entries):
                raise ValueError("CARPS image hidden path inventory count is inconsistent")
            if layer.get("whiteout_count") != sum(bool(item.get("whiteout")) for item in entries):
                raise ValueError("CARPS image whiteout inventory count is inconsistent")
    total_differences = sum(len(layer.get("entry_differences", [])) for layer in layers)
    unclassified = sum(item.get("classification") == "UNCLASSIFIED_CONTENT_DIFFERENCE"
                       for layer in layers for item in layer.get("entry_differences", []))
    review_required = sum(item.get("classification") not in {
        "IDENTICAL", "METADATA_ONLY", "PYTHON_BYTECODE_SOURCE_TIMESTAMP_HEADER_ONLY",
        "LOCKED_AGENT_ACCOUNT_LAST_CHANGE_FIELD_ONLY", "BUILD_LOG_TIMESTAMP_ONLY"}
        for layer in layers for item in layer.get("entry_differences", []))
    summary = value.get("summary", {})
    if (summary.get("changed_entry_count") != total_differences
            or summary.get("unclassified_content_difference_count") != unclassified
            or summary.get("review_required_content_difference_count") != review_required):
        raise ValueError("CARPS image audit summary does not match the layer difference inventory")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pinned-save", type=Path, required=True)
    parser.add_argument("--clean-save", type=Path, required=True)
    parser.add_argument("--pinned-image-id", required=True)
    parser.add_argument("--clean-image-id", required=True)
    parser.add_argument("--source-revision", required=True)
    parser.add_argument("--dockerfile-sha256", required=True)
    parser.add_argument("--dockerignore-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    value = build_audit(pinned_archive=args.pinned_save, clean_archive=args.clean_save,
        pinned_image_id=args.pinned_image_id, clean_image_id=args.clean_image_id,
        source_revision=args.source_revision, dockerfile_sha256=args.dockerfile_sha256,
        dockerignore_sha256=args.dockerignore_sha256)
    raw = json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    args.output.write_text(raw, encoding="utf-8")
    print(json.dumps({"status": value["status"], "audit_sha256": value["audit_sha256"],
        "output": str(args.output), "summary": value["summary"]}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
