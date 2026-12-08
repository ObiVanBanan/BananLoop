from __future__ import annotations

import hashlib
import tomllib
from pathlib import Path

import pytest

from benchmarks.autoresearchexam.prepare_safe_harbor_task import (
    OverlayError,
    _copy_pinned_public_material,
    local_public_dev_compose,
    prepare_local_public_dev_task_toml,
    strip_grader_collection,
    validate_local_public_dev_overlay,
)
from benchmarks.autoresearchexam import prepare_safe_harbor_task as safe_overlay


SOURCE_TASK_TOML = '''\
artifacts = [
    { source = "/var/lib/are", service = "grader" },
]

[task]
name = "bespokelabs/budgeted-imputation-mcar50"
version = "1.1.0"

[verifier]
timeout_sec = 600.0
environment_mode = "separate"

[[verifier.collect]]
service = "grader"
command = "/opt/are/venv/bin/python /opt/are/drain.py"
timeout_sec = 3600.0

[verifier.environment]
network_mode = "no-network"
'''


def test_safe_overlay_removes_only_pinned_artifact_and_collect_hook():
    transformed, record = strip_grader_collection(SOURCE_TASK_TOML)
    config = tomllib.loads(transformed)

    assert "artifacts" not in config
    assert config["verifier"].get("collect") is None
    assert config["verifier"]["environment"]["network_mode"] == "no-network"
    assert config["task"]["version"] == "1.1.0"
    assert record["verification_must_remain_disabled"] is True
    assert record["removed_artifacts"] == [{"source": "/var/lib/are", "service": "grader"}]


def test_safe_overlay_accepts_only_task_specific_reviewed_collect_timeout():
    transformed, record = strip_grader_collection(
        SOURCE_TASK_TOML.replace("3600.0", "4000.0"), expected_timeout_sec=4000.0,
    )
    assert "verifier.collect" not in transformed
    assert record["removed_verifier_collect"][0]["timeout_sec"] == 4000.0
    with pytest.raises(OverlayError):
        strip_grader_collection(
            SOURCE_TASK_TOML.replace("3600.0", "4000.0"), expected_timeout_sec=3600.0,
        )


@pytest.mark.parametrize(
    "text",
    [
        SOURCE_TASK_TOML.replace("/var/lib/are", "/tmp/other"),
        SOURCE_TASK_TOML.replace("/opt/are/drain.py", "/tmp/custom-drain.py"),
        SOURCE_TASK_TOML.replace("[verifier.environment]", "[verifier.agent]"),
    ],
)
def test_safe_overlay_fails_closed_for_changed_artifacts_or_unhandled_layout(text):
    with pytest.raises(OverlayError):
        strip_grader_collection(text)


def test_local_public_dev_task_toml_removes_grader_mcp_and_host():
    source = SOURCE_TASK_TOML + '''\
[agent]
allowed_hosts = [
    "api.openai.com",
    "grader",
]

[environment]
mcp_servers = [
    { name = "are", transport = "streamable-http", url = "http://grader:8000/mcp" },
]
'''
    transformed, report = prepare_local_public_dev_task_toml(
        source, expected_timeout_sec=3600.0,
    )
    parsed = tomllib.loads(transformed)
    assert "artifacts" not in parsed
    assert parsed["verifier"].get("collect") is None
    assert "mcp_servers" not in parsed["environment"]
    assert "grader" not in parsed["agent"]["allowed_hosts"]
    assert report["private_grader_enabled"] is False


def test_isolated_public_material_copy_binds_bytes_and_refuses_symlinks(tmp_path: Path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "README.md").write_bytes(b"public pinned material\n")
    (source / "hints").mkdir()
    (source / "hints" / "hint.txt").write_bytes(b"public hint\n")
    destination = tmp_path / "runtime" / "material"
    hashes = _copy_pinned_public_material(source, destination)
    assert hashes == {
        "README.md": hashlib.sha256(b"public pinned material\n").hexdigest(),
        "hints/hint.txt": hashlib.sha256(b"public hint\n").hexdigest(),
    }
    assert not any(path.is_symlink() for path in destination.rglob("*"))

    single_destination = tmp_path / "runtime" / "instruction.md"
    single_hashes = _copy_pinned_public_material(source / "README.md", single_destination)
    assert single_hashes == {"": hashlib.sha256(b"public pinned material\n").hexdigest()}

    linked_source = tmp_path / "linked-source"
    linked_source.mkdir()
    (linked_source / "escape").symlink_to(tmp_path / "outside")
    with pytest.raises(OverlayError, match="contains a symlink"):
        _copy_pinned_public_material(linked_source, tmp_path / "runtime" / "linked")


def test_isolated_public_material_copy_fails_if_source_changes_during_copy(tmp_path, monkeypatch):
    source = tmp_path / "source.md"
    source.write_bytes(b"pinned before copy\n")
    destination = tmp_path / "runtime" / "source.md"
    original_copy = safe_overlay.shutil.copy2

    def mutate_then_copy(src, dst, **kwargs):
        if Path(src) == source:
            source.write_bytes(b"changed during copy\n")
        return original_copy(src, dst, **kwargs)

    monkeypatch.setattr(safe_overlay.shutil, "copy2", mutate_then_copy)
    with pytest.raises(OverlayError, match="bytes changed during isolated copy"):
        _copy_pinned_public_material(source, destination)


def test_local_public_dev_overlay_rejects_changed_compose(tmp_path: Path):
    source = tmp_path / "source"
    overlay = tmp_path / "overlay"
    for root in (source, overlay):
        (root / "environment").mkdir(parents=True)
    task_toml = SOURCE_TASK_TOML + '''
[agent]
allowed_hosts = [
    "grader",
]

[environment]
mcp_servers = [
    { name = "are", transport = "streamable-http", url = "http://grader:8000/mcp" },
]
'''
    compose = '''\
services:
  main:
    volumes:
      - are-deliverable-0:/app/output
  grader:
    build:
      context: ./are-grader-ctx
  test-grader:
    image: grader
'''
    (source / "task.toml").write_text(task_toml)
    (source / "environment/docker-compose.yaml").write_text(compose)
    safe_task, _ = prepare_local_public_dev_task_toml(task_toml, expected_timeout_sec=3600.0)
    (overlay / "task.toml").write_text(safe_task)
    overlay_compose = overlay / "environment/docker-compose.yaml"
    overlay_compose.write_text(local_public_dev_compose(compose, expected_output="/app/output"))
    pins = {"task_id": "budgeted-imputation-mcar50", "public_output_path": "/app/output/impute.py"}
    validate_local_public_dev_overlay(source, overlay, **pins)

    overlay_compose.write_text(compose)
    with pytest.raises(OverlayError, match="differs from the exact DEV-only overlay"):
        validate_local_public_dev_overlay(source, overlay, **pins)


def test_local_public_dev_compose_keeps_only_main_and_deliverable_volume():
    compose = '''\
services:
  main:
    depends_on:
      grader:
        condition: service_healthy
    volumes:
      - are-deliverable-0:/app/output
  grader:
    build:
      context: ./are-grader-ctx
      dockerfile: Dockerfile.are
  test-grader:
    build:
      context: ./are-grader-ctx
      dockerfile: Dockerfile.are
volumes:
  are-deliverable-0: {}
  are-secret: {}
networks:
  are-private:
    internal: true
'''
    transformed = local_public_dev_compose(compose, expected_output="/app/output")
    assert "main:" in transformed
    assert "are-deliverable-0:/app/output" in transformed
    assert "grader" not in transformed
    assert "are-grader-ctx" not in transformed
    assert "are-secret" not in transformed
