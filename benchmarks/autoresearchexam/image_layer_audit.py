"""Offline inventory and comparison of every layer in two ``docker save`` files.

This tool records local content evidence only.  It does not authenticate an
image publisher, a registry digest, or the correctness of a remote service.
Layer entries (including dot paths and OCI whiteouts) are hashed in place and
never extracted to disk.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import re
import struct
import tarfile
from pathlib import Path
from typing import Any

SCHEMA = "bananloop-carps-image-layer-content-audit-v2"
_SHA = re.compile(r"^[0-9a-f]{64}$")
OCI_INDEX_MEDIA_TYPE = "application/vnd.oci.image.index.v1+json"
OCI_MANIFEST_MEDIA_TYPE = "application/vnd.oci.image.manifest.v1+json"
OCI_CONFIG_MEDIA_TYPE = "application/vnd.oci.image.config.v1+json"
OCI_LAYER_GZIP_MEDIA_TYPE = "application/vnd.oci.image.layer.v1.tar+gzip"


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


def _saved_image(path: Path, inspect_value: Any) -> dict[str, Any]:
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
        if (not isinstance(inspect_value, list) or len(inspect_value) != 1
                or not isinstance(inspect_value[0], dict)):
            raise ValueError("Docker inspect evidence must contain exactly one image")
        inspected = inspect_value[0]
        inspected_id = inspected.get("Id")
        inspected_rootfs = inspected.get("RootFS")
        inspected_layers = inspected_rootfs.get("Layers") if isinstance(inspected_rootfs, dict) else None
        if (not isinstance(inspected_id, str)
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", inspected_id)
                or inspected_layers != diff_ids
                or not isinstance(inspected.get("Os"), str)
                or not isinstance(inspected.get("Architecture"), str)):
            raise ValueError("Docker inspect ID or RootFS.Layers does not match saved config bytes")
        layers = []
        for index, (name, diff_id) in enumerate(zip(layer_names, diff_ids, strict=True), 1):
            if not isinstance(name, str) or not isinstance(diff_id, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", diff_id):
                raise ValueError("image layer reference is malformed")
            layer_stream = saved.extractfile(name)
            if layer_stream is None:
                raise ValueError("docker-save archive references a missing layer")
            layer_raw = layer_stream.read()
            if layer_raw.startswith(b"\x1f\x8b"):
                layer_uncompressed = gzip.decompress(layer_raw)
                detected_encoding = "gzip"
                inferred_layer_media_type = OCI_LAYER_GZIP_MEDIA_TYPE
            else:
                layer_uncompressed = layer_raw
                detected_encoding = "uncompressed"
                inferred_layer_media_type = "application/vnd.oci.image.layer.v1.tar"
            if len(layer_uncompressed) < 262 or layer_uncompressed[257:262] != b"ustar":
                raise ValueError("saved layer has unsupported or malformed tar stream")
            computed_diff_id = f"sha256:{_sha(layer_uncompressed)}"
            if computed_diff_id != diff_id:
                raise ValueError("decompressed layer tar digest does not match config DiffID")
            entries: dict[str, dict[str, Any]] = {}
            payloads: dict[str, bytes] = {}
            with tarfile.open(fileobj=io.BytesIO(layer_uncompressed), mode="r:") as layer:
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
                "layer_blob_sha256": _sha(layer_raw),
                "layer_blob_size": len(layer_raw),
                "decompressed_tar_sha256": computed_diff_id,
                "detected_encoding": detected_encoding,
                "docker_save_media_type": "not_carried_by_docker_save_v1",
                "oci_media_type_if_wrapped": inferred_layer_media_type,
                "diff_id_verified": True,
                "entry_count": len(entries),
                "hidden_entry_count": sum(bool(x.get("hidden_path")) for x in entries.values()),
                "whiteout_count": sum(bool(x.get("whiteout")) for x in entries.values()),
                "entries": [entries[key] for key in sorted(entries)],
                "_entries": entries, "_payloads": payloads})
        effective = _effective_rootfs(layers)
        effective_manifest = [effective[key][0] for key in sorted(effective)]
        minimal_inspect = {key: inspected.get(key) for key in (
            "Id", "Os", "Architecture", "Variant", "RootFS", "RepoDigests")}
        oci_chain = _generated_oci_chain(config_raw, layers, inspected)
        return {"docker_save_manifest_sha256": _sha(_canonical(manifest)),
                "config_sha256": config_digest, "config_diff_ids": list(diff_ids),
                "config_size": len(config_raw),
                "docker_image_id": inspected_id,
                "docker_inspect_binding": "IMAGE_ID_RECORDED_SEPARATELY; ROOTFS_LAYERS_MATCH_SAVED_CONFIG_AND_DECOMPRESSED_LAYERS",
                "docker_inspect": minimal_inspect,
                "oci_chain": oci_chain,
                "created": config.get("created"), "repo_tags": sorted(manifest.get("RepoTags") or []),
                "layers": layers, "_effective": effective,
                "effective_rootfs_manifest_sha256": _sha(_canonical(effective_manifest)),
                "effective_rootfs_path_count": len(effective),
                "effective_rootfs_hidden_path_count": sum(
                    any(part.startswith(".") for part in Path(key).parts) for key in effective)}


def _descriptor(media_type: str, raw: bytes, **extra: Any) -> dict[str, Any]:
    return {"mediaType": media_type, "digest": f"sha256:{_sha(raw)}", "size": len(raw), **extra}


def _generated_oci_chain(config_raw: bytes, layers: list[dict[str, Any]], inspect_value: dict[str, Any]) -> dict[str, Any]:
    """Build and self-check a local OCI wrapper; this is not a registry manifest."""
    config = json.loads(config_raw)
    layer_descriptors = [{
        "mediaType": layer["oci_media_type_if_wrapped"],
        "digest": f"sha256:{layer['layer_blob_sha256']}",
        "size": layer["layer_blob_size"],
    } for layer in layers]
    manifest = {"schemaVersion": 2, "mediaType": OCI_MANIFEST_MEDIA_TYPE,
        "config": _descriptor(OCI_CONFIG_MEDIA_TYPE, config_raw),
        "layers": layer_descriptors}
    manifest_raw = _canonical(manifest)
    platform = {"os": inspect_value["Os"], "architecture": inspect_value["Architecture"]}
    if inspect_value.get("Variant"):
        platform["variant"] = inspect_value["Variant"]
    index = {"schemaVersion": 2, "mediaType": OCI_INDEX_MEDIA_TYPE,
        "manifests": [_descriptor(OCI_MANIFEST_MEDIA_TYPE, manifest_raw, platform=platform)]}
    index_raw = _canonical(index)
    return {"origin": "locally_generated_from_docker_save_not_source_registry_manifest",
        "source_media_types_present": False,
        "index": index, "index_digest": f"sha256:{_sha(index_raw)}",
        "manifest": manifest, "manifest_digest": f"sha256:{_sha(manifest_raw)}",
        "config_digest": f"sha256:{_sha(config_raw)}",
        "docker_image_id": inspect_value["Id"],
        "config_digest_identity_relation": (
            "equal" if inspect_value["Id"] == f"sha256:{_sha(config_raw)}"
            else "docker_save_exported_config_digest_differs_from_docker_image_id"),
        "platform": platform,
        "rootfs_diff_ids": config.get("rootfs", {}).get("diff_ids")}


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
    if path == "var/cache/ldconfig/aux-cache" and left_payload is not None and right_payload is not None:
        return _classify_aux_cache(left_payload, right_payload)
    if path == "var/log/apt/history.log" and left_payload is not None and right_payload is not None:
        return _classify_apt_history(left_payload, right_payload)
    if path == "var/log/apt/term.log" and left_payload is not None and right_payload is not None:
        return _classify_apt_term_log(left_payload, right_payload)
    if path == "var/log/dpkg.log" and left_payload is not None and right_payload is not None:
        timestamp = re.compile(rb"(?m)^([0-9]{4}-[0-9]{2}-[0-9]{2} [0-9:.]+)")
        if timestamp.sub(rb"<TIME>", left_payload) == timestamp.sub(rb"<TIME>", right_payload):
            return "BUILD_LOG_TIMESTAMP_ONLY"
        return "BUILD_LOG_CONTENT_DIFFERENCE_REQUIRES_REVIEW"
    return "UNCLASSIFIED_CONTENT_DIFFERENCE"


def _parse_aux_cache(payload: bytes) -> list[dict[str, Any]]:
    """Decode glibc auxcache-2.0 records (four uint64 identity values + fields)."""
    magic = b"glibc-ld.so.auxcache-2.0"
    if not payload.startswith(magic) or len(payload) < 32:
        raise ValueError("unsupported ldconfig aux-cache header")
    count, strings_len = struct.unpack_from("<II", payload, len(magic))
    # glibc's LP64 struct is 48 bytes: 32-byte identity, three uint32 fields,
    # and four alignment bytes. Preserve padding as an explicit field: glibc's
    # saver does not initialize it, so it may contain allocator residue.
    header_len = len(magic) + 8
    entry_size = 48
    strings_at = header_len + count * entry_size
    if strings_at + strings_len != len(payload):
        raise ValueError("ldconfig aux-cache record table or string table length is invalid")
    strings = payload[strings_at:]
    records = []
    referenced_offsets = set()
    for index in range(count):
        offset = header_len + index * entry_size
        ino, ctime, size, dev, flags, soname_offset, isa_level = struct.unpack_from(
            "<QQQQiII", payload, offset)
        if soname_offset >= strings_len:
            raise ValueError("ldconfig aux-cache SONAME offset is out of bounds")
        referenced_offsets.add(soname_offset)
        end = strings.find(b"\0", soname_offset)
        if end < 0:
            raise ValueError("ldconfig aux-cache SONAME string is unterminated")
        soname_raw = strings[soname_offset:end]
        try:
            soname = soname_raw.decode("utf-8") if soname_raw else None
        except UnicodeDecodeError as exc:
            raise ValueError("ldconfig aux-cache SONAME is not UTF-8") from exc
        records.append({"ino": ino, "ctime": ctime, "size": size, "dev": dev,
                        "flags": flags, "soname": soname, "isa_level": isa_level,
                        "struct_padding_hex": payload[offset + 44:offset + 48].hex()})
    if len({item["soname"] for item in records}) != len(records):
        raise ValueError("ldconfig aux-cache has duplicate SONAME records")
    # glibc writes a leading empty string for NULL SONAME, followed only by
    # NUL-terminated SONAME values. Reject any bytes not covered by that table.
    if not strings or strings[0] != 0:
        raise ValueError("ldconfig aux-cache string table lacks its empty sentinel")
    boundaries = {0}
    cursor = 1
    while cursor < len(strings):
        end = strings.find(b"\0", cursor)
        if end < 0:
            raise ValueError("ldconfig aux-cache string table has unterminated data")
        boundaries.add(cursor)
        cursor = end + 1
    if cursor != len(strings) or not referenced_offsets <= boundaries \
            or boundaries - {0} != referenced_offsets - {0}:
        raise ValueError("ldconfig aux-cache string table contains unreferenced or malformed data")
    return records


def _classify_aux_cache(left: bytes, right: bytes) -> str:
    try:
        a = {item["soname"]: item for item in _parse_aux_cache(left)}
        b = {item["soname"]: item for item in _parse_aux_cache(right)}
    except ValueError:
        return "LDCONFIG_AUX_CACHE_PARSE_FAILED_REQUIRES_REVIEW"
    if set(a) != set(b):
        return "LDCONFIG_AUX_CACHE_RECORD_SET_DIFFERENCE_REQUIRES_REVIEW"
    if any(any(a[name][key] != b[name][key] for key in ("flags", "isa_level", "struct_padding_hex"))
           for name in a):
        return "LDCONFIG_AUX_CACHE_SEMANTIC_OR_PADDING_DIFFERENCE_REQUIRES_REVIEW"
    changed = {key for name in a for key in ("ino", "ctime", "size", "dev")
               if a[name][key] != b[name][key]}
    if changed <= {"ino", "ctime", "dev"}:
        return "LDCONFIG_IDENTITY_FIELDS_INO_CTIME_DEV_ONLY"
    return "LDCONFIG_AUX_CACHE_SEMANTIC_FIELD_DIFFERENCE_REQUIRES_REVIEW"


def _apt_records(payload: bytes) -> list[list[tuple[str, str]]]:
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("apt history log is not UTF-8") from exc
    records = []
    for block in re.split(r"\n\s*\n", text.strip()):
        if not block:
            continue
        fields = []
        for line in block.splitlines():
            if ":" not in line:
                return []
            key, value = line.split(":", 1)
            fields.append((key, value.strip()))
        records.append(fields)
    return records


def _classify_apt_history(left: bytes, right: bytes) -> str:
    try:
        a, b = _apt_records(left), _apt_records(right)
    except ValueError:
        return "APT_HISTORY_PARSE_FAILED_REQUIRES_REVIEW"
    if not a or len(a) != len(b):
        return "APT_HISTORY_TRANSACTION_SET_DIFFERENCE_REQUIRES_REVIEW"
    allowed = {"Start-Date", "End-Date"}
    changed_fields: set[str] = set()
    for first, second in zip(a, b, strict=True):
        if [key for key, _ in first] != [key for key, _ in second]:
            return "APT_HISTORY_TRANSACTION_FIELDS_DIFFER_REQUIRES_REVIEW"
        for (key_a, value_a), (key_b, value_b) in zip(first, second, strict=True):
            if key_a != key_b:
                return "APT_HISTORY_TRANSACTION_FIELDS_DIFFER_REQUIRES_REVIEW"
            if value_a != value_b:
                if key_a not in allowed or not re.fullmatch(
                        r"[0-9]{4}-[0-9]{2}-[0-9]{2}  [0-9]{2}:[0-9]{2}:[0-9]{2}", value_a) \
                        or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}  [0-9]{2}:[0-9]{2}:[0-9]{2}", value_b):
                    return "APT_HISTORY_TRANSACTION_CONTENT_DIFFERENCE_REQUIRES_REVIEW"
                changed_fields.add(key_a)
    return "APT_HISTORY_START_END_TIMESTAMP_FIELDS_ONLY" if changed_fields else "IDENTICAL"


def _classify_apt_term_log(left: bytes, right: bytes) -> str:
    a, b = left.splitlines(), right.splitlines()
    if len(a) != len(b):
        return "APT_TERM_LOG_LINE_SET_DIFFERENCE_REQUIRES_REVIEW"
    changed = set()
    for one, two in zip(a, b, strict=True):
        if one == two:
            continue
        field = re.compile(rb"^(Log started|Log ended): ([0-9]{4}-[0-9]{2}-[0-9]{2}  [0-9]{2}:[0-9]{2}:[0-9]{2})$")
        match_a, match_b = field.fullmatch(one), field.fullmatch(two)
        if not match_a or not match_b or match_a.group(1) != match_b.group(1):
            return "APT_TERM_LOG_CONTENT_DIFFERENCE_REQUIRES_REVIEW"
        changed.add(match_a.group(1))
    return "APT_TERM_LOG_START_END_TIMESTAMP_FIELDS_ONLY" if changed else "IDENTICAL"


def _structured_field_diff(path: str, left: bytes, right: bytes) -> dict[str, Any] | None:
    """Return the exact allowed field changes for the three volatile records."""
    if path == "var/cache/ldconfig/aux-cache":
        try:
            a = {item["soname"]: item for item in _parse_aux_cache(left)}
            b = {item["soname"]: item for item in _parse_aux_cache(right)}
        except ValueError:
            return {"parse_ok": False}
        if set(a) != set(b):
            return {"record_set_equal": False}
        changed = {key: sum(a[name][key] != b[name][key] for name in a)
                   for key in ("ino", "ctime", "size", "dev", "flags", "isa_level", "struct_padding_hex")}
        changed = {key: count for key, count in changed.items() if count}
        padding_changes = [{"soname": name, "pinned_hex": a[name]["struct_padding_hex"],
                            "clean_hex": b[name]["struct_padding_hex"]}
                           for name in sorted(a) if a[name]["struct_padding_hex"] != b[name]["struct_padding_hex"]]
        return {"record_key": "soname", "record_count": len(a),
                "record_set_equal": True, "semantic_fields_equal": not any(
                    key in changed for key in ("flags", "isa_level")),
                "implementation_padding_equal": "struct_padding_hex" not in changed,
                "changed_record_field_counts": changed,
                "implementation_padding_changed_records": padding_changes}
    if path == "var/log/apt/history.log":
        a, b = _apt_records(left), _apt_records(right)
        if not a or len(a) != len(b):
            return {"record_count_pinned": len(a), "record_count_clean": len(b),
                    "all_other_fields_equal": False}
        changes = []
        for index, (first, second) in enumerate(zip(a, b, strict=True)):
            if [key for key, _ in first] != [key for key, _ in second]:
                return {"record_count": len(a), "field_order_equal": False,
                        "all_other_fields_equal": False}
            for (key_a, value_a), (key_b, value_b) in zip(first, second, strict=True):
                if key_a == key_b and value_a != value_b:
                    changes.append({"record_index": index, "field": key_a,
                                    "pinned": value_a, "clean": value_b})
        return {"record_count": len(a), "changed_fields": changes,
                "all_other_fields_equal": not any(item["field"] not in {"Start-Date", "End-Date"}
                                                   for item in changes)}
    if path == "var/log/apt/term.log":
        a, b = left.splitlines(), right.splitlines()
        if len(a) != len(b):
            return {"line_count_pinned": len(a), "line_count_clean": len(b),
                    "all_other_lines_equal": False}
        changes = []
        for index, (one, two) in enumerate(zip(a, b, strict=True)):
            if one != two:
                ma = re.fullmatch(rb"(Log started|Log ended): (.+)", one)
                mb = re.fullmatch(rb"(Log started|Log ended): (.+)", two)
                if ma and mb and ma.group(1) == mb.group(1):
                    changes.append({"line_index": index, "field": ma.group(1).decode(),
                                    "pinned": ma.group(2).decode(), "clean": mb.group(2).decode()})
        return {"line_count": len(a), "changed_fields": changes,
                "all_other_lines_equal": len(a) == len(b) and len(changes) == sum(x != y for x, y in zip(a, b))}
    return None


def build_audit(*, pinned_archive: Path, clean_archive: Path,
                pinned_inspect: Any, clean_inspect: Any,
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
    left = _saved_image(Path(pinned_archive), pinned_inspect)
    right = _saved_image(Path(clean_archive), clean_inspect)
    if left.get("docker_image_id") != pinned_image_id or right.get("docker_image_id") != clean_image_id:
        raise ValueError("Docker inspect image IDs do not match the audit image identity inputs")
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
    structured_field_differences = []
    for path in sorted(set(l_effective) | set(r_effective)):
        a = l_effective.get(path)
        b = r_effective.get(path)
        classification = _classify(path, a[0] if a else None, b[0] if b else None,
                                   a[1] if a else None, b[1] if b else None)
        if classification != "IDENTICAL":
            effective_changed += 1
            effective_classes[classification] = effective_classes.get(classification, 0) + 1
            if classification not in {"METADATA_ONLY", "PYTHON_BYTECODE_SOURCE_TIMESTAMP_HEADER_ONLY",
                                      "LOCKED_AGENT_ACCOUNT_LAST_CHANGE_FIELD_ONLY", "BUILD_LOG_TIMESTAMP_ONLY",
                                      "LDCONFIG_IDENTITY_FIELDS_INO_CTIME_DEV_ONLY",
                                      "APT_HISTORY_START_END_TIMESTAMP_FIELDS_ONLY",
                                      "APT_TERM_LOG_START_END_TIMESTAMP_FIELDS_ONLY"}:
                effective_content_changed += 1
            if path in {"var/cache/ldconfig/aux-cache", "var/log/apt/history.log", "var/log/apt/term.log"}:
                structured_field_differences.append({"path": path, "classification": classification,
                    "field_diff": _structured_field_diff(path, a[1] or b"", b[1] or b"")})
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
            "structured_field_differences": structured_field_differences,
            "metadata_times_normalized_for_classification": True,
        },
        "summary": {"pinned_layer_count": len(l_layers), "clean_layer_count": len(r_layers),
            "identical_layer_count": sum(x["classification"] == "IDENTICAL_LAYER" for x in layer_results),
            "changed_entry_count": sum(len(x.get("entry_differences", [])) for x in layer_results),
            "unclassified_content_difference_count": unclassified,
            "review_required_content_difference_count": sum(
                item["classification"] not in {"IDENTICAL", "METADATA_ONLY",
                    "PYTHON_BYTECODE_SOURCE_TIMESTAMP_HEADER_ONLY",
                    "LOCKED_AGENT_ACCOUNT_LAST_CHANGE_FIELD_ONLY", "BUILD_LOG_TIMESTAMP_ONLY",
                    "LDCONFIG_IDENTITY_FIELDS_INO_CTIME_DEV_ONLY",
                    "APT_HISTORY_START_END_TIMESTAMP_FIELDS_ONLY",
                    "APT_TERM_LOG_START_END_TIMESTAMP_FIELDS_ONLY"}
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
    for image_name in ("pinned_image", "clean_image"):
        image = value[image_name]
        inspect = image.get("docker_inspect")
        chain = image.get("oci_chain")
        if (image.get("docker_inspect_binding") != "IMAGE_ID_RECORDED_SEPARATELY; ROOTFS_LAYERS_MATCH_SAVED_CONFIG_AND_DECOMPRESSED_LAYERS"
                or not isinstance(inspect, dict) or inspect.get("Id") != image.get("docker_image_id")
                or inspect.get("RootFS", {}).get("Layers") != image.get("config_diff_ids")
                or not isinstance(chain, dict)
                or chain.get("origin") != "locally_generated_from_docker_save_not_source_registry_manifest"
                or chain.get("source_media_types_present") is not False
                or chain.get("docker_image_id") != inspect.get("Id")
                or chain.get("config_digest") != f"sha256:{image.get('config_sha256')}"
                or chain.get("rootfs_diff_ids") != image.get("config_diff_ids")):
            raise ValueError("CARPS image audit Docker inspect or generated OCI chain binding is malformed")
        manifest = chain.get("manifest")
        index = chain.get("index")
        if (not isinstance(manifest, dict) or not isinstance(index, dict)
                or manifest.get("mediaType") != OCI_MANIFEST_MEDIA_TYPE
                or index.get("mediaType") != OCI_INDEX_MEDIA_TYPE
                or manifest.get("config", {}).get("digest") != chain.get("config_digest")
                or manifest.get("config", {}).get("mediaType") != OCI_CONFIG_MEDIA_TYPE
                or manifest.get("config", {}).get("size") != image.get("config_size")
                or len(manifest.get("layers", [])) != len(image.get("layers", []))
                or len(image.get("layers", [])) != len(image.get("config_diff_ids", []))
                or [item.get("diff_id") for item in image.get("layers", [])] != image.get("config_diff_ids")):
            raise ValueError("CARPS image audit OCI manifest/config chain is inconsistent")
        manifest_layers = manifest.get("layers", [])
        image_layers = image.get("layers", [])
        if any(descriptor.get("digest") != f"sha256:{layer.get('layer_blob_sha256')}"
               or descriptor.get("size") != layer.get("layer_blob_size")
               or descriptor.get("mediaType") != layer.get("oci_media_type_if_wrapped")
               for descriptor, layer in zip(manifest_layers, image_layers, strict=True)):
            raise ValueError("CARPS image audit OCI layer descriptor is not bound to docker-save blob")
        manifest_raw = _canonical(manifest)
        index_raw = _canonical(index)
        expected_platform = {"os": inspect.get("Os"), "architecture": inspect.get("Architecture")}
        if inspect.get("Variant"):
            expected_platform["variant"] = inspect["Variant"]
        if (chain.get("manifest_digest") != f"sha256:{_sha(manifest_raw)}"
                or chain.get("index_digest") != f"sha256:{_sha(index_raw)}"
                or len(index.get("manifests", [])) != 1
                or index["manifests"][0].get("digest") != chain.get("manifest_digest")
                or index["manifests"][0].get("platform") != expected_platform):
            raise ValueError("CARPS image audit OCI index or platform manifest digest is inconsistent")
    for inventory in (pinned_layers, clean_layers):
        for index, layer in enumerate(inventory, 1):
            entries = layer.get("entries") if isinstance(layer, dict) else None
            if (layer.get("index") != index or not isinstance(entries, list)
                    or layer.get("entry_count") != len(entries)
                    or not isinstance(layer.get("diff_id"), str)
                    or not re.fullmatch(r"sha256:[0-9a-f]{64}", layer["diff_id"])
                    or layer.get("decompressed_tar_sha256") != layer.get("diff_id")
                    or layer.get("diff_id_verified") is not True
                or not isinstance(layer.get("layer_blob_sha256"), str)
                    or not _SHA.fullmatch(layer["layer_blob_sha256"])
                or layer.get("layer_blob_size", 0) <= 0
                    or layer.get("docker_save_media_type") != "not_carried_by_docker_save_v1"):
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
        "LOCKED_AGENT_ACCOUNT_LAST_CHANGE_FIELD_ONLY", "BUILD_LOG_TIMESTAMP_ONLY",
        "LDCONFIG_IDENTITY_FIELDS_INO_CTIME_DEV_ONLY",
        "APT_HISTORY_START_END_TIMESTAMP_FIELDS_ONLY",
        "APT_TERM_LOG_START_END_TIMESTAMP_FIELDS_ONLY"}
        for layer in layers for item in layer.get("entry_differences", []))
    summary = value.get("summary", {})
    if (summary.get("changed_entry_count") != total_differences
            or summary.get("unclassified_content_difference_count") != unclassified
            or summary.get("review_required_content_difference_count") != review_required):
        raise ValueError("CARPS image audit summary does not match the layer difference inventory")


def validate_comparison_evidence(comparison: Any, build_evidence_raw: bytes,
                                 audit: dict[str, Any], *, expected_image_id: str) -> None:
    """Bind comparison claims, build receipt, audit, and the selected local pin."""
    if not isinstance(comparison, dict) or comparison.get("schema") != "bananloop-public-image-rebuild-comparison-v2":
        raise ValueError("CARPS image comparison v2 is missing")
    try:
        build = json.loads(build_evidence_raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("CARPS clean-build receipt is not valid JSON") from exc
    pinned, clean = audit.get("pinned_image", {}), audit.get("clean_image", {})
    build_image = build.get("clean_image", {}) if isinstance(build, dict) else {}
    source = comparison.get("source", {})
    if (comparison.get("build_evidence_sha256") != _sha(build_evidence_raw)
            or comparison.get("audit_sha256") != audit.get("audit_sha256")
            or source.get("revision") != audit.get("scope", {}).get("source_revision")
            or source.get("dockerfile_sha256") != audit.get("scope", {}).get("dockerfile_sha256")
            or source.get("dockerignore_sha256") != audit.get("scope", {}).get("dockerignore_sha256")
            or comparison.get("pinned_image", {}).get("docker_image_id") != expected_image_id
            or pinned.get("docker_image_id") != expected_image_id
            or comparison.get("pinned_image", {}).get("rootfs_diff_ids") != pinned.get("config_diff_ids")
            or comparison.get("clean_image", {}).get("docker_image_id") != clean.get("docker_image_id")
            or comparison.get("clean_image", {}).get("rootfs_diff_ids") != clean.get("config_diff_ids")
            or build_image.get("docker_image_id") != clean.get("docker_image_id")
            or build_image.get("config_digest") != f"sha256:{clean.get('config_sha256')}"
            or comparison.get("pinned_image", {}).get("oci_projection", {}).get("index_digest")
                != pinned.get("oci_chain", {}).get("index_digest")
            or comparison.get("pinned_image", {}).get("oci_projection", {}).get("manifest_digest")
                != pinned.get("oci_chain", {}).get("manifest_digest")
            or comparison.get("clean_image", {}).get("oci_projection", {}).get("index_digest")
                != clean.get("oci_chain", {}).get("index_digest")
            or comparison.get("clean_image", {}).get("oci_projection", {}).get("manifest_digest")
                != clean.get("oci_chain", {}).get("manifest_digest")):
        raise ValueError("CARPS image comparison, build receipt, audit or pin bindings do not agree")


def build_aux_cache_review_material(audit: dict[str, Any]) -> dict[str, Any] | None:
    """Project the exact reviewed aux-cache bytes into bounded public evidence.

    This is an operator review of local Docker-save exports. It is not a
    publisher signature or an assertion about registry provenance. Returning
    None means the narrowly reviewed case did not match exactly.
    """
    expected_audit = "2fe77b17763ea4776dce6fb79bc501290732ab564ebd0a5aabba85a908b3d173"
    if not isinstance(audit, dict) or audit.get("audit_sha256") != expected_audit:
        return None
    try:
        validate_audit(audit, expected_image_id=audit["pinned_image"]["docker_image_id"],
                       expected_source_revision=audit["scope"]["source_revision"])
        rows = [item["field_diff"] for item in
                audit["effective_rootfs_comparison"]["structured_field_differences"]
                if item.get("path") == "var/cache/ldconfig/aux-cache"]
        if len(rows) != 1:
            return None
        field = rows[0]
        records = field["implementation_padding_changed_records"]
        expected_counts = {"ino": 24, "ctime": 24, "dev": 108, "struct_padding_hex": 89}
        if (field.get("record_count") != 108 or field.get("record_set_equal") is not True
                or field.get("changed_record_field_counts") != expected_counts
                or len(records) != 89):
            return None
        normalized = []
        for record in records:
            soname, clean_hex, pinned_hex = (record.get("soname"), record.get("clean_hex"),
                                              record.get("pinned_hex"))
            if (not isinstance(soname, str) or not soname or len(soname) > 160
                    or not isinstance(clean_hex, str) or len(clean_hex) != 8
                    or not isinstance(pinned_hex, str) or len(pinned_hex) != 8):
                return None
            bytes.fromhex(clean_hex); bytes.fromhex(pinned_hex)
            normalized.append({"soname": soname, "clean_hex": clean_hex,
                               "pinned_hex": pinned_hex})
        if normalized != sorted(normalized, key=lambda x: x["soname"]):
            return None
    except (KeyError, TypeError, ValueError):
        return None
    material = {
        "schema": "bananloop-carps-aux-cache-local-review-v1",
        "authority": "operator_generated_local_content_review_not_publisher_authenticated",
        "audit_sha256": expected_audit,
        "path": "var/cache/ldconfig/aux-cache",
        "review": "Only the 4-byte struct_padding_hex field differs; record names and parsed fields are equal. Public glibc source explains that this alignment padding is not initialized as a field, but does not authenticate the bytes or image publisher.",
        "record_count": 108,
        "changed_record_field_counts": expected_counts,
        "padding_changed_record_count": len(normalized),
        "padding_records": normalized,
    }
    material["review_material_sha256"] = _sha(_canonical(material))
    return material


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pinned-save", type=Path, required=True)
    parser.add_argument("--clean-save", type=Path, required=True)
    parser.add_argument("--pinned-inspect", type=Path, required=True)
    parser.add_argument("--clean-inspect", type=Path, required=True)
    parser.add_argument("--pinned-image-id", required=True)
    parser.add_argument("--clean-image-id", required=True)
    parser.add_argument("--source-revision", required=True)
    parser.add_argument("--dockerfile-sha256", required=True)
    parser.add_argument("--dockerignore-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    pinned_inspect = json.loads(args.pinned_inspect.read_text(encoding="utf-8"))
    clean_inspect = json.loads(args.clean_inspect.read_text(encoding="utf-8"))
    value = build_audit(pinned_archive=args.pinned_save, clean_archive=args.clean_save,
        pinned_inspect=pinned_inspect, clean_inspect=clean_inspect,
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
