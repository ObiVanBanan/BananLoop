import hashlib
import gzip
import io
import json
import tarfile

import pytest

from benchmarks.autoresearchexam import image_layer_audit as audit


def _tar(entries):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:") as tar:
        for name, value in entries:
            data = value if isinstance(value, bytes) else b""
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data) if info.isfile() else None)
    return out.getvalue()


def _docker_save(path, *, source=b"same", extra=()):
    layer = gzip.compress(_tar([("app/source.py", source), *extra]), mtime=0)
    uncompressed = gzip.decompress(layer)
    layer_name = "layer.tar"
    config = {"created": path.name,
              "rootfs": {"type": "layers", "diff_ids": ["sha256:" + hashlib.sha256(uncompressed).hexdigest()]}}
    config_raw = json.dumps(config, sort_keys=True, separators=(",", ":")).encode()
    config_name = hashlib.sha256(config_raw).hexdigest() + ".json"
    manifest = [{"Config": config_name, "RepoTags": ["local:test"], "Layers": [layer_name]}]
    with tarfile.open(path, "w:") as saved:
        for name, raw in (("manifest.json", json.dumps(manifest).encode()), (config_name, config_raw), (layer_name, layer)):
            info = tarfile.TarInfo(name)
            info.size = len(raw)
            saved.addfile(info, io.BytesIO(raw))


def _image_id(path):
    with tarfile.open(path, "r:") as saved:
        manifest = json.load(saved.extractfile("manifest.json"))
        raw = saved.extractfile(manifest[0]["Config"]).read()
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _inspect(path):
    with tarfile.open(path, "r:") as saved:
        manifest = json.load(saved.extractfile("manifest.json"))
        raw = saved.extractfile(manifest[0]["Config"]).read()
        config = json.loads(raw)
    return [{"Id": "sha256:" + hashlib.sha256(raw).hexdigest(), "Os": "linux",
             "Architecture": "amd64", "RootFS": {"Layers": config["rootfs"]["diff_ids"]},
             "RepoDigests": []}]


def _docker_save_with_whiteout(path):
    raw_layers = [_tar([("app/hidden-secret", b"deleted but retained in layer one")]),
                  _tar([("app/.wh.hidden-secret", b"")])]
    layers = [gzip.compress(raw, mtime=0) for raw in raw_layers]
    diff_ids = ["sha256:" + hashlib.sha256(raw).hexdigest() for raw in raw_layers]
    config = {"created": path.name, "rootfs": {"type": "layers", "diff_ids": diff_ids}}
    config_raw = json.dumps(config, sort_keys=True, separators=(",", ":")).encode()
    config_name = hashlib.sha256(config_raw).hexdigest() + ".json"
    manifest = [{"Config": config_name, "RepoTags": [], "Layers": ["one.tar", "two.tar"]}]
    with tarfile.open(path, "w:") as saved:
        for name, raw in (("manifest.json", json.dumps(manifest).encode()),
                          (config_name, config_raw), ("one.tar", layers[0]), ("two.tar", layers[1])):
            info = tarfile.TarInfo(name)
            info.size = len(raw)
            saved.addfile(info, io.BytesIO(raw))


def test_complete_audit_records_all_layer_entries_hidden_paths_and_whiteouts(tmp_path):
    pinned, clean = tmp_path / "pinned.tar", tmp_path / "clean.tar"
    _docker_save(pinned, extra=[("app/.hidden", b"one"), ("app/.wh.removed", b"")])
    _docker_save(clean, extra=[("app/.hidden", b"two"), ("app/.wh.removed", b"")])

    value = audit.build_audit(pinned_archive=pinned, clean_archive=clean,
        pinned_inspect=_inspect(pinned), clean_inspect=_inspect(clean),
        pinned_image_id=_image_id(pinned), clean_image_id=_image_id(clean),
        source_revision="1" * 40, dockerfile_sha256="c" * 64, dockerignore_sha256="d" * 64)

    assert value["summary"]["hidden_entry_count"] == 2
    assert value["summary"]["whiteout_count"] == 1
    assert value["summary"]["changed_entry_count"] == 1
    entries = value["pinned_image"]["layers"][0]["entries"]
    assert {item["path"] for item in entries} == {"app/source.py", "app/.hidden", "app/.wh.removed"}
    assert next(item for item in entries if item["path"] == "app/.hidden")["sha256"] == hashlib.sha256(b"one").hexdigest()
    assert value["layer_comparison"][0]["entry_differences"][0]["classification"] == "UNCLASSIFIED_CONTENT_DIFFERENCE"
    audit.validate_audit(value, expected_image_id=_image_id(pinned),
                         expected_source_revision="1" * 40)


def test_audit_marks_bytecode_header_only_differences_as_build_timestamps(tmp_path):
    pinned, clean = tmp_path / "pinned.tar", tmp_path / "clean.tar"
    _docker_save(pinned, extra=[("lib/__pycache__/x.pyc", b"a" * 16 + b"same code")])
    _docker_save(clean, extra=[("lib/__pycache__/x.pyc", b"b" * 16 + b"same code")])
    value = audit.build_audit(pinned_archive=pinned, clean_archive=clean,
        pinned_inspect=_inspect(pinned), clean_inspect=_inspect(clean),
        pinned_image_id=_image_id(pinned), clean_image_id=_image_id(clean),
        source_revision="1" * 40, dockerfile_sha256="c" * 64, dockerignore_sha256="d" * 64)
    change = value["layer_comparison"][0]["entry_differences"][0]
    assert change["classification"] == "PYTHON_BYTECODE_SOURCE_TIMESTAMP_HEADER_ONLY"


def test_whiteout_and_deleted_hidden_layer_bytes_remain_in_complete_audit(tmp_path):
    pinned, clean = tmp_path / "pinned.tar", tmp_path / "clean.tar"
    _docker_save_with_whiteout(pinned)
    _docker_save_with_whiteout(clean)
    value = audit.build_audit(pinned_archive=pinned, clean_archive=clean,
        pinned_inspect=_inspect(pinned), clean_inspect=_inspect(clean),
        pinned_image_id=_image_id(pinned), clean_image_id=_image_id(clean),
        source_revision="1" * 40, dockerfile_sha256="c" * 64, dockerignore_sha256="d" * 64)
    all_layer_paths = {entry["path"] for layer in value["pinned_image"]["layers"] for entry in layer["entries"]}
    assert "app/hidden-secret" in all_layer_paths
    assert "app/.wh.hidden-secret" in all_layer_paths
    assert value["summary"]["whiteout_count"] == 1
    assert value["effective_rootfs_comparison"]["changed_path_count"] == 0


@pytest.mark.parametrize("field,value", [
    ("audit_sha256", "0" * 64),
    ("authority", "publisher_authenticated"),
    ("scope", {"pinned_image_id": "sha256:" + "e" * 64, "source_revision": "1" * 40}),
    ("status", "PUBLISHER_VERIFIED"),
])
def test_audit_rejects_tampering_wrong_scope_or_false_authority(tmp_path, field, value):
    pinned, clean = tmp_path / "pinned.tar", tmp_path / "clean.tar"
    _docker_save(pinned)
    _docker_save(clean)
    report = audit.build_audit(pinned_archive=pinned, clean_archive=clean,
        pinned_inspect=_inspect(pinned), clean_inspect=_inspect(clean),
        pinned_image_id=_image_id(pinned), clean_image_id=_image_id(clean),
        source_revision="1" * 40, dockerfile_sha256="c" * 64, dockerignore_sha256="d" * 64)
    report[field] = value
    with pytest.raises(ValueError):
        audit.validate_audit(report, expected_image_id=_image_id(pinned),
                             expected_source_revision="1" * 40)


def test_audit_rejects_config_layer_count_mismatch(tmp_path):
    pinned, clean = tmp_path / "pinned.tar", tmp_path / "clean.tar"
    _docker_save(pinned)
    _docker_save(clean)
    with pytest.raises(ValueError):
        audit.build_audit(pinned_archive=pinned, clean_archive=tmp_path / "missing.tar",
            pinned_inspect=_inspect(pinned), clean_inspect=_inspect(pinned),
            pinned_image_id=_image_id(pinned), clean_image_id="sha256:" + "b" * 64,
            source_revision="1" * 40, dockerfile_sha256="c" * 64, dockerignore_sha256="d" * 64)


def test_audit_verifies_uncompressed_layer_diffid_and_separates_blob_digest(tmp_path):
    pinned, clean = tmp_path / "pinned.tar", tmp_path / "clean.tar"
    _docker_save(pinned)
    _docker_save(clean, source=b"different")
    # Tampering the config DiffID must fail even when the layer blob is intact.
    with tarfile.open(pinned, "r:") as source, tarfile.open(clean, "w:") as target:
        members = {member.name: source.extractfile(member).read()
                   for member in source if member.isfile()}
        config_name = next(name for name in members if name.endswith(".json") and name != "manifest.json")
        config = json.loads(members[config_name])
        config["rootfs"]["diff_ids"][0] = "sha256:" + "0" * 64
        config_raw = json.dumps(config, sort_keys=True, separators=(",", ":")).encode()
        new_config = hashlib.sha256(config_raw).hexdigest() + ".json"
        manifest = json.loads(members["manifest.json"])
        manifest[0]["Config"] = new_config
        for name, value in (("manifest.json", json.dumps(manifest).encode()),
                            (new_config, config_raw), ("layer.tar", members["layer.tar"])):
            info = tarfile.TarInfo(name)
            info.size = len(value)
            target.addfile(info, io.BytesIO(value))
    with pytest.raises(ValueError, match="decompressed layer tar digest does not match config DiffID"):
        audit.build_audit(pinned_archive=pinned, clean_archive=clean,
            pinned_inspect=_inspect(pinned), clean_inspect=_inspect(clean),
            pinned_image_id=_image_id(pinned), clean_image_id=_image_id(clean),
            source_revision="1" * 40, dockerfile_sha256="c" * 64, dockerignore_sha256="d" * 64)


def _aux_cache(records):
    magic = b"glibc-ld.so.auxcache-2.0"
    strings = bytearray(b"\0")
    entries = bytearray()
    for ino, ctime, size, dev, flags, soname, isa in records:
        offset = len(strings)
        strings.extend(soname.encode() + b"\0")
        entries.extend(__import__("struct").pack("<QQQQiII4x", ino, ctime, size, dev, flags, offset, isa))
    return magic + __import__("struct").pack("<II", len(records), len(strings)) + entries + strings


def test_structured_file_differences_are_field_scoped_and_unexpected_fields_block():
    left = _aux_cache([(4, 5, 6, 7, 1, "libx.so", 2)])
    right = _aux_cache([(9, 10, 6, 11, 1, "libx.so", 2)])
    assert audit._classify("var/cache/ldconfig/aux-cache", {"sha256": "a"}, {"sha256": "b"}, left, right) == \
        "LDCONFIG_IDENTITY_FIELDS_INO_CTIME_DEV_ONLY"
    changed_flags = _aux_cache([(9, 10, 6, 11, 0, "libx.so", 2)])
    assert audit._classify("var/cache/ldconfig/aux-cache", {"sha256": "a"}, {"sha256": "b"}, left, changed_flags) == \
        "LDCONFIG_AUX_CACHE_SEMANTIC_OR_PADDING_DIFFERENCE_REQUIRES_REVIEW"
    # Opaque padding and string-table bytes are explicit data, not ignored as
    # whole-file noise or silently excluded from the semantic comparison.
    changed_padding = bytearray(left)
    changed_padding[32 + 44] = 1
    assert audit._classify("var/cache/ldconfig/aux-cache", {"sha256": "a"}, {"sha256": "b"}, left,
        bytes(changed_padding)) == "LDCONFIG_AUX_CACHE_SEMANTIC_OR_PADDING_DIFFERENCE_REQUIRES_REVIEW"
    changed_string_table = left + b"hidden\0"
    changed_string_table = (changed_string_table[:28] +
        __import__("struct").pack("<I", len(changed_string_table) - (32 + 48)) +
        changed_string_table[32:])
    assert audit._classify("var/cache/ldconfig/aux-cache", {"sha256": "a"}, {"sha256": "b"}, left,
        changed_string_table) == "LDCONFIG_AUX_CACHE_PARSE_FAILED_REQUIRES_REVIEW"

    apt_left = b"Start-Date: 2026-01-02  03:04:05\nCommandline: apt install x\nEnd-Date: 2026-01-02  03:04:06\n"
    apt_right = b"Start-Date: 2026-02-02  03:04:05\nCommandline: apt install x\nEnd-Date: 2026-02-02  03:04:06\n"
    assert audit._classify("var/log/apt/history.log", {"sha256": "a"}, {"sha256": "b"}, apt_left, apt_right) == \
        "APT_HISTORY_START_END_TIMESTAMP_FIELDS_ONLY"
    assert audit._classify("var/log/apt/history.log", {"sha256": "a"}, {"sha256": "b"}, apt_left,
        apt_right.replace(b"apt install x", b"apt install y")) == \
        "APT_HISTORY_TRANSACTION_CONTENT_DIFFERENCE_REQUIRES_REVIEW"

    term_left = b"Log started: 2026-01-02  03:04:05\nInstalling x\nLog ended: 2026-01-02  03:04:06\n"
    term_right = b"Log started: 2026-02-02  03:04:05\nInstalling x\nLog ended: 2026-02-02  03:04:06\n"
    assert audit._classify("var/log/apt/term.log", {"sha256": "a"}, {"sha256": "b"}, term_left, term_right) == \
        "APT_TERM_LOG_START_END_TIMESTAMP_FIELDS_ONLY"
    assert audit._classify("var/log/apt/term.log", {"sha256": "a"}, {"sha256": "b"}, term_left,
        term_right.replace(b"Installing x", b"Installing y")) == \
        "APT_TERM_LOG_CONTENT_DIFFERENCE_REQUIRES_REVIEW"


def test_audit_rejects_tampered_oci_platform_chain_and_diffid(tmp_path):
    pinned, clean = tmp_path / "pinned.tar", tmp_path / "clean.tar"
    _docker_save(pinned)
    _docker_save(clean, source=b"different")
    value = audit.build_audit(pinned_archive=pinned, clean_archive=clean,
        pinned_inspect=_inspect(pinned), clean_inspect=_inspect(clean),
        pinned_image_id=_image_id(pinned), clean_image_id=_image_id(clean),
        source_revision="1" * 40, dockerfile_sha256="c" * 64, dockerignore_sha256="d" * 64)
    for mutate in (
        lambda item: item["pinned_image"]["oci_chain"]["index"]["manifests"][0]["platform"].update(os="windows"),
        lambda item: item["pinned_image"]["oci_chain"]["manifest"]["config"].update(digest="sha256:" + "0" * 64),
        lambda item: item["pinned_image"]["oci_chain"]["manifest"]["layers"][0].update(
            mediaType="application/vnd.oci.image.layer.v1.tar"),
        lambda item: item["pinned_image"]["layers"][0].update(decompressed_tar_sha256="sha256:" + "0" * 64),
        lambda item: item["pinned_image"]["docker_inspect"]["RootFS"]["Layers"].__setitem__(0, "sha256:" + "0" * 64),
    ):
        tampered = json.loads(json.dumps(value))
        mutate(tampered)
        tampered["audit_sha256"] = audit._sha(audit._canonical(
            {key: item for key, item in tampered.items() if key != "audit_sha256"}))
        with pytest.raises(ValueError):
            audit.validate_audit(tampered, expected_image_id=_image_id(pinned),
                                 expected_source_revision="1" * 40)
