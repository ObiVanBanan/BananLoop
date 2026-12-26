"""Independent local verification of CARPS aux-cache bytes in docker-save layers.

This command verifies saved layer bytes and the effective overlay file.  It
keeps that technical finding separate from the source audit's raw review-required
classification and never asserts publisher identity or verifier approval.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import struct
import tarfile
from pathlib import Path
from typing import Any

PATH = "var/cache/ldconfig/aux-cache"
REVIEW_REQUIRED = "LDCONFIG_AUX_CACHE_SEMANTIC_OR_PADDING_DIFFERENCE_REQUIRES_REVIEW"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canon(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode()


def _effective_aux_cache(path: Path, expected_image_id: str,
                         expected_config_sha256: str) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise ValueError("docker-save input must be a regular file")
    with tarfile.open(path, "r:") as saved:
        stream = saved.extractfile("manifest.json")
        manifest_list = json.load(stream) if stream else None
        if not isinstance(manifest_list, list) or len(manifest_list) != 1:
            raise ValueError("docker-save must contain exactly one image")
        manifest = manifest_list[0]
        config_name = manifest.get("Config")
        config_stream = saved.extractfile(config_name) if isinstance(config_name, str) else None
        if config_stream is None:
            raise ValueError("docker-save config is missing")
        config_raw = config_stream.read()
        if _sha(config_raw) != expected_config_sha256:
            raise ValueError("config digest does not match byte audit")
        config = json.loads(config_raw)
        diff_ids = config.get("rootfs", {}).get("diff_ids")
        names = manifest.get("Layers")
        if not isinstance(names, list) or not isinstance(diff_ids, list) or len(names) != len(diff_ids):
            raise ValueError("manifest layers and config DiffIDs differ")

        effective: bytes | None = None
        effective_layer: int | None = None
        provenance: list[dict[str, Any]] = []
        for index, (name, diff_id) in enumerate(zip(names, diff_ids, strict=True), 1):
            if not isinstance(name, str) or not isinstance(diff_id, str):
                raise ValueError("malformed saved layer reference")
            blob_stream = saved.extractfile(name)
            if blob_stream is None:
                raise ValueError("referenced saved layer is missing")
            blob = blob_stream.read()
            raw = gzip.decompress(blob) if blob.startswith(b"\x1f\x8b") else blob
            computed = "sha256:" + _sha(raw)
            if computed != diff_id:
                raise ValueError(f"layer {index} DiffID mismatch")
            if len(raw) < 262 or raw[257:262] != b"ustar":
                raise ValueError(f"layer {index} is not a supported tar stream")
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as layer:
                found: bytes | None = None
                removed = False
                for member in layer:
                    member_path = member.name.removeprefix("./").rstrip("/")
                    if member_path == PATH:
                        payload = layer.extractfile(member)
                        if payload is None or not member.isfile():
                            raise ValueError("aux-cache member is not a regular file")
                        found = payload.read()
                    elif member_path in {"var/cache/ldconfig/.wh.aux-cache",
                                         "var/cache/ldconfig/.wh..wh..opq"}:
                        removed = True
                if removed:
                    effective = None
                    effective_layer = None
                if found is not None:
                    effective = found
                    effective_layer = index
                    provenance.append({"layer_index": index, "file_sha256": _sha(found),
                                       "file_size": len(found), "blob_sha256": _sha(blob),
                                       "diff_id": computed})
        if effective is None or effective_layer is None:
            raise ValueError("effective aux-cache is absent after applying saved layers")
        return {"image_id": expected_image_id, "config_sha256": _sha(config_raw),
                "layer_count": len(names), "all_layer_diff_ids_verified": True,
                "effective_layer_index": effective_layer,
                "effective_file_sha256": _sha(effective), "effective_file_size": len(effective),
                "file_occurrences": provenance, "_bytes": effective}


def _parse(payload: bytes) -> list[dict[str, Any]]:
    magic = b"glibc-ld.so.auxcache-2.0"
    if not payload.startswith(magic) or len(payload) < len(magic) + 8:
        raise ValueError("unsupported aux-cache header")
    count, strings_len = struct.unpack_from("<II", payload, len(magic))
    header_len = len(magic) + 8
    entry_size = 48
    strings_at = header_len + count * entry_size
    if strings_at + strings_len != len(payload):
        raise ValueError("aux-cache record/string table length mismatch")
    strings = payload[strings_at:]
    records: list[dict[str, Any]] = []
    offsets: set[int] = set()
    for index in range(count):
        pos = header_len + index * entry_size
        ino, ctime, size, dev, flags, name_at, isa = struct.unpack_from("<QQQQiII", payload, pos)
        if name_at >= strings_len:
            raise ValueError("aux-cache SONAME offset is out of bounds")
        end = strings.find(b"\0", name_at)
        if end < 0:
            raise ValueError("aux-cache SONAME is unterminated")
        raw_name = strings[name_at:end]
        name = raw_name.decode("utf-8") if raw_name else None
        offsets.add(name_at)
        records.append({"soname": name, "ino": ino, "ctime": ctime, "size": size,
                        "dev": dev, "flags": flags, "isa_level": isa,
                        "struct_padding_hex": payload[pos + 44:pos + 48].hex()})
    if len({item["soname"] for item in records}) != len(records):
        raise ValueError("duplicate aux-cache SONAME")
    boundaries = {0}
    cursor = 1
    if not strings or strings[0] != 0:
        raise ValueError("aux-cache string table empty sentinel missing")
    while cursor < len(strings):
        end = strings.find(b"\0", cursor)
        if end < 0:
            raise ValueError("unterminated aux-cache string table entry")
        boundaries.add(cursor)
        cursor = end + 1
    if cursor != len(strings) or boundaries != offsets | {0}:
        raise ValueError("aux-cache string table has unreferenced data")
    return records


def verify(*, audit_path: Path, pinned_save: Path, clean_save: Path,
           pinned_image_id: str, clean_image_id: str) -> dict[str, Any]:
    audit_raw = audit_path.read_bytes()
    audit = json.loads(audit_raw)
    if (audit.get("pinned_image", {}).get("docker_image_id") != pinned_image_id
            or audit.get("clean_image", {}).get("docker_image_id") != clean_image_id):
        raise ValueError("requested image IDs do not match both audit bindings")
    from .image_layer_audit import validate_audit
    validate_audit(audit, expected_image_id=pinned_image_id,
                   expected_source_revision=audit.get("scope", {}).get("source_revision", ""))
    pinned = _effective_aux_cache(
        pinned_save, pinned_image_id, audit["pinned_image"]["config_sha256"])
    clean = _effective_aux_cache(
        clean_save, clean_image_id, audit["clean_image"]["config_sha256"])
    left, right = pinned.pop("_bytes"), clean.pop("_bytes")
    a, b = _parse(left), _parse(right)
    by_a = {item["soname"]: item for item in a}
    by_b = {item["soname"]: item for item in b}
    if set(by_a) != set(by_b) or len(a) != 108 or len(b) != 108:
        raise ValueError("effective aux-cache record sets differ or are not the reviewed 108")
    fields = ("ino", "ctime", "size", "dev", "flags", "isa_level", "struct_padding_hex")
    changes = {field: sum(by_a[name][field] != by_b[name][field] for name in by_a)
               for field in fields}
    changes = {key: value for key, value in changes.items() if value}
    padding = [{"soname": name, "pinned_hex": by_a[name]["struct_padding_hex"],
                "clean_hex": by_b[name]["struct_padding_hex"]}
               for name in sorted(by_a) if by_a[name]["struct_padding_hex"] != by_b[name]["struct_padding_hex"]]
    if changes != {"ino": 24, "ctime": 24, "dev": 108, "struct_padding_hex": 89} or len(padding) != 89:
        raise ValueError("actual aux-cache field differences do not match narrow reviewed scope")

    old_material = next((item["field_diff"] for item in audit["effective_rootfs_comparison"]
                         ["structured_field_differences"] if item.get("path") == PATH), None)
    raw_classifications = [entry["classification"] for layer in audit["layer_comparison"]
                           for entry in layer.get("entry_differences", []) if entry.get("path") == PATH]
    if (old_material is None or old_material.get("record_count") != 108
            or old_material.get("changed_record_field_counts") != changes
            or old_material.get("implementation_padding_changed_records") != padding
            or REVIEW_REQUIRED not in raw_classifications
            or audit.get("summary", {}).get("review_required_content_difference_count") != 1):
        raise ValueError("fresh byte findings disagree with audit or its raw review-required status")
    return {"schema": "bananloop-carps-aux-cache-core-byte-audit-v1",
            "status": "CORE_BYTES_VERIFIED_LOCAL_ONLY",
            "authority": "independent_local_docker_save_byte_check_not_publisher_authenticated",
            "audit_sha256": audit["audit_sha256"], "audit_file_sha256": _sha(audit_raw),
            "raw_audit_status": audit["status"],
            "raw_review_required_content_difference_count": 1,
            "raw_aux_cache_classification": REVIEW_REQUIRED,
            "core_bytes": {"pinned": pinned, "clean": clean,
                           "record_count_each": 108, "record_set_equal": True,
                           "semantic_fields_equal": True, "changed_record_field_counts": changes,
                           "padding_changed_record_count": len(padding),
                           "padding_records": padding},
            "limits": ["No publisher authentication.",
                       "No change to the original review-required classification.",
                       "No verifier decision or approval."]}


def review_packet(previous: bytes, report_bytes: bytes) -> bytes:
    """Bind the saved layer verification to the original, narrower local finding."""
    packet = json.loads(previous)
    report = json.loads(report_bytes)
    binding = packet["binding"]
    core = report["core_bytes"]
    if (report["schema"] != "bananloop-carps-aux-cache-core-byte-audit-v1"
            or report["status"] != "CORE_BYTES_VERIFIED_LOCAL_ONLY"
            or report["audit_sha256"] != binding["audit_sha256"]
            or report["raw_review_required_content_difference_count"] != 1
            or report["raw_aux_cache_classification"] != REVIEW_REQUIRED
            or core["pinned"]["image_id"] != binding["pinned_image_id"]
            or core["changed_record_field_counts"] != packet["finding"]["changed_record_field_counts"]
            or core["record_count_each"] != 108 or core["padding_changed_record_count"] != 89
            or core["record_set_equal"] is not True or core["semantic_fields_equal"] is not True):
        raise ValueError("byte audit does not match local review")
    summary = {k: report[k] for k in ("schema", "status", "authority", "limits",
                                       "raw_review_required_content_difference_count")}
    summary["report_sha256"] = _sha(report_bytes)
    summary["padding_records_sha256"] = _sha(_canon(core["padding_records"]))
    for side in ("pinned", "clean"):
        image = core[side]
        occurrence = image["file_occurrences"][-1]
        if (image["all_layer_diff_ids_verified"] is not True
                or image["layer_count"] != 12
                or image["effective_file_sha256"] != binding[side + "_aux_cache_sha256"]
                or image["effective_file_size"] != binding[side + "_aux_cache_size"]
                or occurrence["layer_index"] != image["effective_layer_index"]
                or occurrence["file_sha256"] != image["effective_file_sha256"]):
            raise ValueError("effective aux-cache layer does not match local review")
        summary[side] = {k: image[k] for k in ("image_id", "config_sha256", "layer_count",
                                               "all_layer_diff_ids_verified")}
        summary[side]["effective_layer"] = occurrence
    packet["local_byte_audit"] = summary
    return _canon(packet) + b"\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audit", type=Path, required=True)
    parser.add_argument("--pinned-save", type=Path, required=True)
    parser.add_argument("--clean-save", type=Path, required=True)
    parser.add_argument("--pinned-image-id", required=True)
    parser.add_argument("--clean-image-id", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    result = verify(audit_path=args.audit, pinned_save=args.pinned_save,
                    clean_save=args.clean_save, pinned_image_id=args.pinned_image_id,
                    clean_image_id=args.clean_image_id)
    args.output.write_text(json.dumps(result, sort_keys=True, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps({key: result[key] for key in (
        "status", "audit_sha256", "raw_review_required_content_difference_count")}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
