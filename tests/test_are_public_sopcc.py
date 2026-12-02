from __future__ import annotations

import subprocess

import pytest
from bananloop.trusted_evaluator import TrustedPublicEvaluatorFailure

from benchmarks.autoresearchexam import public_sopcc_dev
from benchmarks.autoresearchexam.public_devkit import PublicDevkitDispatchExpired


IMAGE = "bananloop-are-sopcc-public-dev:2026-11-12"
IMAGE_ID = "sha256:" + "a" * 64


def _stdout(*, count: int = 1, episodes: int = 4, total: int = 4) -> str:
    return (
        "deliverable: /app/solution (830 bytes)\n\n"
        f"{count} instances x {episodes} episodes = {total} episodes\n"
        "pooled metric 3.3136  (R=3.3136, F=0.0000, per-episode delivered sd=2.346)\n"
    )


def _patch_docker(monkeypatch, stdout: str) -> None:
    monkeypatch.setattr(
        public_sopcc_dev.subprocess, "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, IMAGE_ID + "\n", ""),
    )
    monkeypatch.setattr(public_sopcc_dev, "_run_bounded_container", lambda *args, **kwargs: stdout)


def test_public_sopcc_runner_returns_only_frozen_aggregate(monkeypatch):
    _patch_docker(monkeypatch, _stdout())
    monkeypatch.setattr(public_sopcc_dev.time, "monotonic", lambda: 10.0)
    timeouts = []
    monkeypatch.setattr(
        public_sopcc_dev, "_run_bounded_container",
        lambda *args, **kwargs: (timeouts.append(kwargs["execution_deadline"] - 10.0) or _stdout()),
    )
    result = public_sopcc_dev.run_public_sopcc_dev(
        b"class Policy: pass\n", image=IMAGE, expected_image_id=IMAGE_ID,
        timeout_seconds=60,
    )
    assert result == {
        "status": "GRADED", "metric": 3.3136, "mean_delivered_reward": 3.3136,
        "failure_rate": 0.0, "delivered_reward_sd": 2.346, "draws": [0],
        "instances_per_draw": 1, "episodes_per_instance": 4, "episodes": 4,
    }
    assert len(timeouts) == 1 and timeouts[0] == 35


def test_public_sopcc_runner_reserves_cleanup_inside_callback_timeout(monkeypatch):
    monkeypatch.setattr(
        public_sopcc_dev.subprocess, "run",
        lambda *args, **kwargs: pytest.fail("Docker image inspection must not start"),
    )
    with pytest.raises(public_sopcc_dev.PublicSOPCCError, match="cannot fund bounded cleanup"):
        public_sopcc_dev.run_public_sopcc_dev(
            b"candidate", image=IMAGE, expected_image_id=IMAGE_ID,
            timeout_seconds=25,
        )


def test_public_sopcc_timeout_is_typed_and_contains_no_candidate_or_process_output(monkeypatch):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"], output=b"candidate secret")

    monkeypatch.setattr(public_sopcc_dev.subprocess, "run", timeout)
    with pytest.raises(TrustedPublicEvaluatorFailure) as raised:
        public_sopcc_dev.run_public_sopcc_dev(
            b"candidate secret", image=IMAGE, expected_image_id=IMAGE_ID,
            timeout_seconds=60,
        )
    assert raised.value.failure_detail == "PUBLIC_DEV_CANDIDATE_TIMEOUT"
    assert "candidate secret" not in str(raised.value)


def test_public_sopcc_staging_past_execution_cutoff_never_spawns(tmp_path, monkeypatch):
    now = [0.0]
    spawns = []
    stage = tmp_path / "stage"
    stage.mkdir()

    class StagingDirectory:
        def __enter__(self):
            now[0] = 5.1  # timeout 30 minus the standalone 25 second reserve
            return str(stage)

        def __exit__(self, *_args):
            pass

    monkeypatch.setattr(public_sopcc_dev.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(
        public_sopcc_dev.subprocess, "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 0, IMAGE_ID + "\n", "",
        ),
    )
    monkeypatch.setattr(
        public_sopcc_dev.tempfile, "TemporaryDirectory",
        lambda **_kwargs: StagingDirectory(),
    )
    monkeypatch.setattr(
        public_sopcc_dev.subprocess, "Popen",
        lambda *args, **kwargs: spawns.append((args, kwargs)),
    )
    with pytest.raises(PublicDevkitDispatchExpired):
        public_sopcc_dev.run_public_sopcc_dev(
            b"candidate", image=IMAGE, expected_image_id=IMAGE_ID, timeout_seconds=30,
        )
    assert spawns == []


def test_public_sopcc_wait_timeout_after_eof_is_sanitized_and_cleaned(monkeypatch):
    from benchmarks.autoresearchexam import public_devkit

    stopped = []

    class FakeStdout:
        def fileno(self):
            return 94

        def close(self):
            pass

    class FakeProcess:
        stdout = FakeStdout()
        pid = 12345
        returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = -15

        def wait(self, timeout=None):
            if self.returncode is None:
                raise subprocess.TimeoutExpired(["docker", "run"], timeout, output=b"secret stdout")
            return self.returncode

        def kill(self):
            self.returncode = -9

    process = FakeProcess()
    monkeypatch.setattr(public_sopcc_dev.time, "monotonic", lambda: 10.0)
    monkeypatch.setattr(
        public_sopcc_dev.subprocess, "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, IMAGE_ID + "\n", ""),
    )
    monkeypatch.setattr(public_devkit.subprocess, "Popen", lambda *_args, **_kwargs: process)
    # This fixture has no real process group. Model the group as already gone
    # after the cleanup signal so the production verifier can confirm cleanup.
    def kill_fake_group(_pid, sig):
        if sig == public_devkit.signal.SIGTERM:
            process.terminate()
        raise ProcessLookupError()

    monkeypatch.setattr(
        public_devkit.os, "killpg", kill_fake_group, raising=False,
    )
    # Windows has no POSIX SIGKILL constant; the injected process group uses
    # this signal symbol only as a distinct cleanup phase in this offline test.
    monkeypatch.setattr(public_devkit.signal, "SIGKILL", 9, raising=False)
    monkeypatch.setattr(public_devkit.select, "select", lambda *_args: ([94], [], []))
    monkeypatch.setattr(public_devkit.os, "read", lambda *_args: b"")
    monkeypatch.setattr(
        public_devkit, "_stop_container",
        lambda docker, name: (stopped.append((docker, name)) or {"container_absent": True}),
    )

    with pytest.raises(TrustedPublicEvaluatorFailure) as raised:
        public_sopcc_dev.run_public_sopcc_dev(
            b"candidate secret", image=IMAGE, expected_image_id=IMAGE_ID, timeout_seconds=60,
        )
    assert raised.value.failure_detail == "PUBLIC_DEV_CANDIDATE_TIMEOUT"
    assert "secret stdout" not in str(raised.value)
    assert process.returncode == -15
    assert len(stopped) == 1 and stopped[0][0] == "docker"


def test_public_sopcc_runner_rejects_panel_mismatch(monkeypatch):
    _patch_docker(monkeypatch, _stdout(total=8))
    with pytest.raises(public_sopcc_dev.PublicSOPCCError, match="frozen panel"):
        public_sopcc_dev.run_public_sopcc_dev(
            b"candidate", image=IMAGE, expected_image_id=IMAGE_ID, timeout_seconds=60,
        )


def test_public_sopcc_runner_refuses_unpinned_image_before_running(monkeypatch):
    calls = []
    def inspect(*args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args[0], 0, "sha256:" + "b" * 64 + "\n", "")
    monkeypatch.setattr(public_sopcc_dev.subprocess, "run", inspect)
    with pytest.raises(public_sopcc_dev.PublicSOPCCError, match="image ID differs"):
        public_sopcc_dev.run_public_sopcc_dev(
            b"candidate", image=IMAGE, expected_image_id=IMAGE_ID,
            timeout_seconds=60,
        )
    assert len(calls) == 1


@pytest.mark.parametrize("kwargs", [
    {"draws": ()}, {"draws": (0, 0)}, {"draws": (4,)},
    {"instances_per_draw": 51}, {"episodes_per_instance": 33},
    {"workers": 0},
])
def test_public_sopcc_runner_rejects_invalid_panel_before_docker(monkeypatch, kwargs):
    monkeypatch.setattr(public_sopcc_dev.subprocess, "run", lambda *a, **k: pytest.fail("Docker called"))
    with pytest.raises(public_sopcc_dev.PublicSOPCCError):
        public_sopcc_dev.run_public_sopcc_dev(
            b"candidate", image=IMAGE, expected_image_id=IMAGE_ID,
            timeout_seconds=60, **kwargs,
        )

