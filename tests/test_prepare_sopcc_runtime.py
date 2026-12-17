from __future__ import annotations

import hashlib
import json
import os
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchmarks.autoresearchexam import prepare_sopcc_runtime as runtime
from benchmarks.autoresearchexam.build_sopcc_fixture import _deterministic_archive


ROOT = Path(__file__).resolve().parents[1]
EXPECTED_HEAD = "a" * 40


def test_sopcc_fixture_archive_has_stable_member_order_and_metadata():
    files = {"z.py": b"z", "a.py": b"a"}
    first = _deterministic_archive(files)
    second = _deterministic_archive(dict(reversed(list(files.items()))))
    assert first == second
    with zipfile.ZipFile(__import__("io").BytesIO(first)) as archive:
        assert archive.namelist() == ["a.py", "z.py"]
        assert all(item.date_time == (1980, 1, 1, 0, 0, 0) for item in archive.infolist())


def test_runtime_generation_hashes_attestation_and_records_11_external_inputs(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    contract = tmp_path / "contract.json"
    contract.write_text("{}")
    stock = tmp_path / "stock"
    stock.mkdir()
    tasks = []
    sopcc = {
        "task_id": runtime.TASK_ID, "version": "1.1.0",
        "task_sha256": "a" * 64, "instruction_sha256": "b" * 64,
        "public_dev_image": runtime.IMAGE_TAG, "public_dev_image_id": runtime.IMAGE_ID,
        "adapter": {"adapter_id": "sopcc-public-v1", "candidate_path": "policy.py",
                    "public_output_path": "/app/solution/policy.py"},
    }
    for index in range(11):
        item = {"task_id": f"external-{index}", "adapter": {}}
        tasks.append(item)
        (stock / f"{item['task_id']}.json").write_text("{}")
    catalogue = {"tasks": [*tasks, sopcc]}
    catalogue_raw = json.dumps(catalogue).encode()
    catalogue_sha = hashlib.sha256(json.dumps(
        catalogue, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        allow_nan=False,
    ).encode()).hexdigest()
    monkeypatch.setattr(runtime, "_catalogue", lambda _repo: (
        catalogue, hashlib.sha256(catalogue_raw).hexdigest(), catalogue_sha, sopcc,
    ))
    monkeypatch.setattr(runtime, "_image_check", lambda *_: None)
    monkeypatch.setattr(runtime, "validate_task_runtime_descriptors", lambda *_: [])
    monkeypatch.setattr(runtime, "validate_public_mcp_contract", lambda *_a, **_kw: {
        "contract_sha256": "c" * 64,
    })

    monkeypatch.setattr(runtime, "_exact_checkout", lambda *_: EXPECTED_HEAD)
    def fake_run(_args, **_kwargs):
        return SimpleNamespace(stdout=runtime.PUBLIC_SOURCE_REVISION + "\n")

    monkeypatch.setattr(runtime.subprocess, "run", fake_run)

    def fake_fixture(*, out, **_kwargs):
        out.write_text("{}")
        return {"fixture_sha256": "d" * 64, "evaluator_bundle_sha256": "e" * 64}

    monkeypatch.setattr(runtime, "build_fixture", fake_fixture)

    def fake_overlay(_source_root, _task_id, out, **_kwargs):
        out.mkdir(parents=True)
        (out / "task.toml").write_text("safe")
        return {"overlay_task_sha256": hashlib.sha256(b"safe").hexdigest()}

    monkeypatch.setattr(runtime, "prepare_overlay", fake_overlay)
    monkeypatch.setattr(runtime, "validate_local_public_dev_overlay", lambda *_a, **_kw: None)
    result = runtime.produce(repo=ROOT, source_task=source, contract_path=contract,
                             verified_runtime_root=stock, output_root=tmp_path / "generated",
                             expected_source_sha=EXPECTED_HEAD)
    descriptor = json.loads((tmp_path / "generated" / f"{runtime.TASK_ID}.json").read_text())
    attestation = (ROOT / "benchmarks/autoresearchexam/public-evaluator-attestations/"
                   "sopcc-online-chance-constrained-policy.json").read_bytes()
    assert descriptor["protocol_review_attestation_sha256"] == hashlib.sha256(attestation).hexdigest()
    assert result["source_commit"] == EXPECTED_HEAD
    assert len(result["descriptor_inputs"]) == 12
    assert result["other_descriptors_are_committed"] is False
    assert result["validated_task_count"] == 12


def test_runtime_generation_rejects_symlink_source_and_wrong_image(tmp_path, monkeypatch):
    real_source = tmp_path / "real-source"
    real_source.mkdir()
    linked_source = tmp_path / "linked-source"
    try:
        linked_source.symlink_to(real_source, target_is_directory=True)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            pytest.skip("permission to create symlinks is absent")
        raise
    with pytest.raises(ValueError, match="must not be symlinks"):
        runtime.produce(repo=ROOT, source_task=linked_source,
                        contract_path=tmp_path / "contract", verified_runtime_root=tmp_path,
                        output_root=tmp_path / "out", expected_source_sha=EXPECTED_HEAD)
    with pytest.raises(ValueError, match="differs from the verified patched image"):
        runtime._image_check(runtime.IMAGE_TAG, "sha256:" + "0" * 64)


def test_runtime_generation_rejects_unpinned_public_source_revision(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    stock = tmp_path / "stock"
    stock.mkdir()

    monkeypatch.setattr(runtime, "_exact_checkout", lambda *_: EXPECTED_HEAD)
    def fake_run(_args, **_kwargs):
        return SimpleNamespace(stdout="0" * 40 + "\n")

    monkeypatch.setattr(runtime.subprocess, "run", fake_run)
    with pytest.raises(ValueError, match="public task source is not at its pinned revision"):
        runtime.produce(repo=ROOT, source_task=source,
                        contract_path=tmp_path / "contract", verified_runtime_root=stock,
                        output_root=tmp_path / "out", expected_source_sha=EXPECTED_HEAD)


def test_exact_checkout_accepts_only_clean_pinned_descendant(monkeypatch):
    state = {"head": EXPECTED_HEAD, "dirty": "", "ancestry": 0}

    def fake_run(args, **_kwargs):
        if args[3] == "rev-parse":
            return SimpleNamespace(stdout=state["head"] + "\n")
        if args[3] == "status":
            return SimpleNamespace(stdout=state["dirty"])
        assert args[3:] == ["merge-base", "--is-ancestor", runtime.PINNED_RUNTIME_BASE, EXPECTED_HEAD]
        return SimpleNamespace(returncode=state["ancestry"])

    monkeypatch.setattr(runtime.subprocess, "run", fake_run)
    assert runtime._exact_checkout(ROOT, EXPECTED_HEAD) == EXPECTED_HEAD
    with pytest.raises(ValueError, match="full lowercase Git SHA"):
        runtime._exact_checkout(ROOT, "a" * 7)
    with pytest.raises(ValueError, match="HEAD differs"):
        runtime._exact_checkout(ROOT, "b" * 40)
    state["dirty"] = "?? fixture.json"
    with pytest.raises(ValueError, match="checkout must be clean"):
        runtime._exact_checkout(ROOT, EXPECTED_HEAD)
    state.update(dirty="", ancestry=1)
    with pytest.raises(ValueError, match="descend from"):
        runtime._exact_checkout(ROOT, EXPECTED_HEAD)
