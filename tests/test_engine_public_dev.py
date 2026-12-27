import os
from pathlib import Path

import pytest

from bananloop.contracts import EvaluationResult
from benchmarks.autonomous_v01.engine_dev import engine_result
from benchmarks.autoresearchexam import public_carps_dev as carps


def test_engine_preserves_signed_metric():
    receipt = dict(status="GRADED", task_id=carps.TASK_ID, dev_score=-0.25, dev_cells=8)
    result = EvaluationResult.model_validate(engine_result(receipt, carps.TASK_ID))
    assert result.metrics["dev_score"].value == -0.25
    assert result.metrics["dev_score"].n == 8
    for change in (dict(status="FAILED"), dict(task_id="other"), dict(dev_cells=7),
                   dict(dev_score=True), dict(dev_score=float("nan"))):
        with pytest.raises(ValueError):
            engine_result(receipt | change, carps.TASK_ID)


@pytest.mark.skipif(os.name != "posix", reason="POSIX mount permissions")
def test_readonly_mounts_traversable_with_private_umask(monkeypatch):
    def inspect(argv, **kwargs):
        mounts = [Path(s.split("src=")[1].split(",dst=")[0]) for s in argv if s.startswith("type=bind,")]
        assert len(mounts) == 3
        assert all(m.stat().st_mode & 0o777 == 0o755 for m in mounts)
        raise RuntimeError("checked")

    monkeypatch.setattr(carps, "_run_bounded_docker", inspect)
    previous = os.umask(0o077)
    try:
        with pytest.raises(RuntimeError, match="checked"):
            carps._run_one_cloud(candidate=b"", cloud_bytes=b"", filename="cloud_00.npy",
                                 image="test", expected_image_id="sha256:" + "a"*64,
                                 docker_binary="docker", timeout_seconds=15)
    finally:
        os.umask(previous)
