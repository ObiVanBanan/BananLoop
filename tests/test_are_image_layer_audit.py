import hashlib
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
    layer = _tar([("app/source.py", source), *extra])
    layer_name = "layer.tar"
    config = {"created": path.name,
              "rootfs": {"type": "layers", "diff_ids": ["sha256:" + hashlib.sha256(layer).hexdigest()]}}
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


def _docker_save_with_whiteout(path):
    layers = [_tar([("app/hidden-secret", b"deleted but retained in layer one")]),
              _tar([("app/.wh.hidden-secret", b"")])]
    diff_ids = ["sha256:" + hashlib.sha256(layer).hexdigest() for layer in layers]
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
        pinned_image_id=_image_id(pinned), clean_image_id=_image_id(clean),
        source_revision="1" * 40, dockerfile_sha256="c" * 64, dockerignore_sha256="d" * 64)
    change = value["layer_comparison"][0]["entry_differences"][0]
    assert change["classification"] == "PYTHON_BYTECODE_SOURCE_TIMESTAMP_HEADER_ONLY"


def test_whiteout_and_deleted_hidden_layer_bytes_remain_in_complete_audit(tmp_path):
    pinned, clean = tmp_path / "pinned.tar", tmp_path / "clean.tar"
    _docker_save_with_whiteout(pinned)
    _docker_save_with_whiteout(clean)
    value = audit.build_audit(pinned_archive=pinned, clean_archive=clean,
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
            pinned_image_id=_image_id(pinned), clean_image_id="sha256:" + "b" * 64,
            source_revision="1" * 40, dockerfile_sha256="c" * 64, dockerignore_sha256="d" * 64)


def test_audit_keeps_docker_save_tar_hash_separate_from_config_diffid(tmp_path):
    pinned, clean = tmp_path / "pinned.tar", tmp_path / "clean.tar"
    _docker_save(pinned)
    _docker_save(clean, source=b"different")
    # Docker save may reserialize layer tar bytes. Record the exported tar hash
    # separately and do not claim that it verifies the config's DiffID.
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
    report = audit.build_audit(pinned_archive=pinned, clean_archive=clean,
        pinned_image_id=_image_id(pinned), clean_image_id=_image_id(clean),
        source_revision="1" * 40, dockerfile_sha256="c" * 64, dockerignore_sha256="d" * 64)
    assert report["pinned_image"]["layer_digest_binding"].startswith("DOCKER_SAVE_EXPORT_BYTES_ARE_NOT_VERIFIED")
    assert report["clean_image"]["layers"][0]["diff_id"] == "sha256:" + "0" * 64
