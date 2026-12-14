from __future__ import annotations

import subprocess
import os
import signal
import sys
from pathlib import Path

import pytest

from benchmarks.autoresearchexam.public_devkit import (
    PublicDevkitCleanupError, PublicDevkitDispatchExpired, PublicDevkitError, PublicDevkitTimeoutError,
    run_public_devkit,
)
from benchmarks.autoresearchexam.public_devkit import _run_bounded_container
from benchmarks.autoresearchexam.public_devkit import _stop_container


def test_container_cleanup_uses_one_bounded_force_remove_then_absence_check(monkeypatch):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        if argv[1:3] == ["ps", "-aq"]:
            return type("Result", (), {"returncode": 0, "stdout": ""})()
        return type("Result", (), {"returncode": 0, "stdout": ""})()

    monkeypatch.setattr("benchmarks.autoresearchexam.public_devkit.subprocess.run", fake_run)
    assert _stop_container("docker", "ci-test") == {"container_absent": True}
    assert [call[0][1:] for call in calls] == [
        ["rm", "-f", "ci-test"],
        ["ps", "-aq", "--filter", "name=^/ci-test$"],
    ]
    assert [call[1]["timeout"] for call in calls] == [10, 5]


def test_container_startup_marker_deadline_kills_a_stalled_evaluator(monkeypatch):
    import time

    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit._stop_container",
        lambda *_args: {"container_absent": True},
    )
    with pytest.raises(PublicDevkitTimeoutError, match="startup phase timed out") as caught:
        _run_bounded_container(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            docker_binary="docker", container_name="stalled-ci",
            execution_deadline=time.monotonic() + 5,
            startup_deadline=time.monotonic() + 0.2,
            startup_marker="PUBLIC_SHORTEST_CI_STARTED",
        )
    assert caught.value.cleanup_receipt == {
        "status": "VERIFIED_STOPPED", "container_absent": True,
        "evaluator_process_group_absent": True, "candidate_mount_readonly": True,
    }


def test_public_devkit_checks_image_pin_and_returns_only_frozen_aggregate(tmp_path, monkeypatch):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        if argv[1:3] == ["image", "inspect"]:
            return type("Result", (), {
                "returncode": 0,
                "stdout": "sha256:" + "a" * 64 + "\n",
                "stderr": "",
            })()
        return type("Result", (), {"returncode": 0, "stdout": "sha256:" + "a" * 64 + "\n"})()

    monkeypatch.setattr("benchmarks.autoresearchexam.public_devkit.subprocess.run", fake_run)
    monkeypatch.setattr("benchmarks.autoresearchexam.public_devkit.time.monotonic", lambda: 100.0)
    def fake_container(argv, **kwargs):
        calls.append((argv, kwargs))
        assert "--network" in argv and argv[argv.index("--network") + 1] == "none"
        assert "--read-only" in argv and "--pull=never" in argv
        assert "readonly" in argv[argv.index("--mount") + 1]
        assert argv[argv.index("--memory") + 1] == "14g"
        assert argv[argv.index("--cpus") + 1] == "8"
        assert kwargs["execution_deadline"] == 220.0
        return "dev1 0 0.04 0.2\npanel mean over 42 cells: 0.1234\n"
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit._run_bounded_container", fake_container,
    )
    result = run_public_devkit(
        b"def impute(): pass\n", image="are-public:test",
        expected_image_id="sha256:" + "a" * 64, timeout_seconds=120,
    )
    assert result == {"status": "GRADED", "dev_score": 0.1234, "dev_cells": 42}
    assert len(calls) == 2
    assert "private diagnostic must not escape" not in repr(result)


def test_public_devkit_fails_closed_on_image_digest_mismatch(monkeypatch):
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.subprocess.run",
        lambda *_args, **_kwargs: type("Result", (), {
            "returncode": 0, "stdout": "sha256:" + "b" * 64 + "\n", "stderr": "",
        })(),
    )
    with pytest.raises(PublicDevkitError, match="image ID differs"):
        run_public_devkit(
            b"candidate", image="are-public:test",
            expected_image_id="sha256:" + "a" * 64, timeout_seconds=120,
        )


def test_public_devkit_staging_past_absolute_deadline_never_spawns(tmp_path, monkeypatch):
    now = [0.0]
    spawns = []
    stage = tmp_path / "stage"
    stage.mkdir()

    class StagingDirectory:
        def __enter__(self):
            now[0] = 1.1
            return str(stage)

        def __exit__(self, *_args):
            pass

    monkeypatch.setattr("benchmarks.autoresearchexam.public_devkit.time.monotonic",
                        lambda: now[0])
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.subprocess.run",
        lambda *_args, **_kwargs: type("Result", (), {
            "returncode": 0, "stdout": "sha256:" + "a" * 64 + "\n",
        })(),
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.tempfile.TemporaryDirectory",
        lambda **_kwargs: StagingDirectory(),
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.subprocess.Popen",
        lambda *args, **kwargs: spawns.append((args, kwargs)),
    )
    with pytest.raises(PublicDevkitDispatchExpired):
        run_public_devkit(
            b"candidate", image="are-public:test",
            expected_image_id="sha256:" + "a" * 64, timeout_seconds=1,
        )
    assert spawns == []


def test_public_devkit_rejects_missing_or_wrong_panel_aggregate(monkeypatch):
    outputs = iter([
        "panel mean over 41 cells: 0.1\n",
        "panel mean over 42 cells: nan\n",
        "no aggregate\n",
    ])

    def fake_run(argv, **kwargs):
        return type("Result", (), {
            "returncode": 0, "stdout": "sha256:" + "a" * 64 + "\n", "stderr": "",
        })()

    monkeypatch.setattr("benchmarks.autoresearchexam.public_devkit.subprocess.run", fake_run)
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit._run_bounded_container",
        lambda *_args, **_kwargs: next(outputs),
    )
    for _ in range(3):
        with pytest.raises(PublicDevkitError):
            run_public_devkit(
                b"candidate", image="are-public:test",
                expected_image_id="sha256:" + "a" * 64, timeout_seconds=120,
            )


def test_dev_container_timeout_explicitly_kills_container_and_cli(monkeypatch):
    stopped = []

    class FakeStdout:
        def fileno(self):
            return 91

        def close(self):
            pass

    class FakeProcess:
        stdout = FakeStdout()
        returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = -15

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            self.returncode = -9

    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.subprocess.Popen",
        lambda *_args, **_kwargs: FakeProcess(),
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.time.monotonic",
        iter([10.0, 12.0]).__next__,
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit._stop_container",
        lambda docker, name: stopped.append((docker, name)) or {"container_absent": True},
    )
    monkeypatch.setattr("benchmarks.autoresearchexam.public_devkit._stop_evaluator_process_group", lambda p: (p.terminate(), p.wait(timeout=1), True)[-1])
    with pytest.raises(PublicDevkitTimeoutError, match="timed out") as raised:
        _run_bounded_container(
            ["docker", "run"], docker_binary="docker", container_name="are-test",
            timeout_seconds=1,
        )
    assert stopped == [("docker", "are-test")]
    assert "candidate" not in str(raised.value)
    assert raised.value.cleanup_receipt["status"] == "VERIFIED_STOPPED"


def test_timeout_cleanup_failure_still_stops_process_group_and_records_safe_cause(monkeypatch):
    cleanup_calls = []

    class FakeStdout:
        def fileno(self):
            return 95

        def close(self):
            pass

    class FakeProcess:
        stdout = FakeStdout()

    process = FakeProcess()
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.subprocess.Popen",
        lambda *_args, **_kwargs: process,
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.time.monotonic",
        iter([10.0, 12.0]).__next__,
    )

    def fail_container_cleanup(*_args):
        cleanup_calls.append("container")
        raise PublicDevkitCleanupError("private docker output")

    def stop_process_group(_process):
        cleanup_calls.append("process_group")
        return True

    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit._stop_container", fail_container_cleanup,
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit._stop_evaluator_process_group",
        stop_process_group,
    )

    with pytest.raises(PublicDevkitCleanupError) as raised:
        _run_bounded_container(
            ["docker", "run"], docker_binary="docker", container_name="are-test",
            timeout_seconds=1,
        )

    assert raised.value.timeout_observed is True
    assert cleanup_calls == ["container", "process_group"]
    assert "private docker output" not in str(raised.value)


@pytest.mark.skipif(os.name != "posix", reason="private process sessions require POSIX")
def test_nonzero_container_cli_exit_stops_same_session_descendant(tmp_path, monkeypatch):
    pid_file = tmp_path / "child.pid"
    detached_pid_file = tmp_path / "detached.pid"
    child_source = "import time; time.sleep(60)"
    parent_source = (
        "import subprocess,sys; "
        f"child=subprocess.Popen([sys.executable, '-c', {child_source!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        f"open({str(pid_file)!r}, 'w').write(str(child.pid)); "
        f"detached=subprocess.Popen([sys.executable, '-c', {child_source!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
        "start_new_session=True); "
        f"open({str(detached_pid_file)!r}, 'w').write(str(detached.pid)); "
        "sys.exit(23)"
    )
    stopped_containers = []
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit._stop_container",
        lambda _docker, name: stopped_containers.append(name) or {"container_absent": True},
    )

    try:
        result = _run_bounded_container(
            [sys.executable, "-c", parent_source], docker_binary="docker",
            container_name="are-nonzero-test", timeout_seconds=5,
        )
        child_pid = int(pid_file.read_text())
        detached_pid = int(detached_pid_file.read_text())
        assert result is None
        assert stopped_containers == ["are-nonzero-test"]
        with pytest.raises(ProcessLookupError):
            os.kill(child_pid, 0)
        os.kill(detached_pid, 0)
    finally:
        if pid_file.exists():
            try:
                child_pid = int(pid_file.read_text())
                os.killpg(os.getpgid(child_pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        if detached_pid_file.exists():
            try:
                detached_pid = int(detached_pid_file.read_text())
                os.killpg(os.getpgid(detached_pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass


@pytest.mark.skipif(os.name != "posix", reason="private process sessions require POSIX")
def test_successful_container_cli_exit_cleans_same_group_and_preserves_output(tmp_path):
    child_pid_file = tmp_path / "success-child.pid"
    detached_pid_file = tmp_path / "success-detached.pid"
    child_source = "import time; time.sleep(60)"
    parent_source = (
        "import subprocess,sys; "
        "print('valid terminal output', flush=True); "
        f"child=subprocess.Popen([sys.executable, '-c', {child_source!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        f"open({str(child_pid_file)!r}, 'w').write(str(child.pid)); "
        f"detached=subprocess.Popen([sys.executable, '-c', {child_source!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
        "start_new_session=True); "
        f"open({str(detached_pid_file)!r}, 'w').write(str(detached.pid))"
    )

    try:
        result = _run_bounded_container(
            [sys.executable, "-c", parent_source], docker_binary="docker",
            container_name="are-success-test", timeout_seconds=5,
        )
        child_pid = int(child_pid_file.read_text())
        detached_pid = int(detached_pid_file.read_text())
        assert result == "valid terminal output\n"
        with pytest.raises(ProcessLookupError):
            os.kill(child_pid, 0)
        os.kill(detached_pid, 0)
    finally:
        for pid_file in (child_pid_file, detached_pid_file):
            if not pid_file.exists():
                continue
            try:
                pid = int(pid_file.read_text())
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass


def test_success_result_is_rejected_when_process_group_absence_is_unknown(monkeypatch):
    class FakeStdout:
        def fileno(self):
            return 96

        def close(self):
            pass

    class FakeProcess:
        stdout = FakeStdout()

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.subprocess.Popen",
        lambda *_args, **_kwargs: FakeProcess(),
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.time.monotonic", lambda: 10.0,
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.select.select",
        lambda *_args, **_kwargs: ([96], [], []),
    )
    chunks = iter([b"valid terminal output\n", b""])
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.os.read", lambda *_args: next(chunks),
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit._stop_evaluator_process_group",
        lambda _process: False,
    )

    with pytest.raises(PublicDevkitCleanupError) as raised:
        _run_bounded_container(
            ["docker", "run"], docker_binary="docker", container_name="are-test",
            timeout_seconds=30,
        )

    assert raised.value.timeout_observed is False


def test_dev_container_final_wait_timeout_is_typed_and_cleaned_up(monkeypatch):
    stopped = []
    waits = []

    class FakeStdout:
        def fileno(self):
            return 93

        def close(self):
            pass

    class FakeProcess:
        stdout = FakeStdout()
        returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = -15

        def wait(self, timeout=None):
            waits.append(timeout)
            if len(waits) == 1:
                raise subprocess.TimeoutExpired(["docker", "run"], timeout)
            return self.returncode

        def kill(self):
            self.returncode = -9

    process = FakeProcess()
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.subprocess.Popen",
        lambda *_args, **_kwargs: process,
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.select.select",
        lambda *_args, **_kwargs: ([93], [], []),
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.os.read", lambda *_args: b"",
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.time.monotonic", lambda: 10.0,
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit._stop_container",
        lambda docker, name: stopped.append((docker, name)) or {"container_absent": True},
    )
    monkeypatch.setattr("benchmarks.autoresearchexam.public_devkit._stop_evaluator_process_group", lambda p: (p.terminate(), p.wait(timeout=1), True)[-1])

    with pytest.raises(PublicDevkitTimeoutError, match="timed out") as raised:
        _run_bounded_container(
            ["docker", "run"], docker_binary="docker", container_name="are-test",
            timeout_seconds=30,
        )

    assert str(raised.value) == "public ARE DEV container timed out"
    assert stopped == [("docker", "are-test")]
    assert process.returncode == -15
    assert len(waits) == 2  # One final reap attempt, then cleanup reap after terminate.


def test_dev_cli_wait_timeout_after_eof_is_typed_and_cleans_up(monkeypatch):
    stopped = []

    class FakeStdout:
        def fileno(self):
            return 92

        def close(self):
            pass

    class FakeProcess:
        stdout = FakeStdout()
        returncode = None
        terminated = False

        def poll(self):
            return self.returncode

        def terminate(self):
            self.terminated = True
            self.returncode = -15

        def wait(self, timeout=None):
            if self.returncode is None:
                raise subprocess.TimeoutExpired(["docker", "run"], timeout, output=b"raw output")
            return self.returncode

        def kill(self):
            self.returncode = -9

    process = FakeProcess()
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.subprocess.Popen",
        lambda *_args, **_kwargs: process,
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.time.monotonic",
        lambda: 10.0,
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.select.select",
        lambda *_args, **_kwargs: ([92], [], []),
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.os.read", lambda *_args: b"",
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit._stop_container",
        lambda docker, name: stopped.append((docker, name)) or {"container_absent": True},
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit._stop_evaluator_process_group",
        lambda process: (process.terminate(), process.wait(timeout=1), True)[-1],
    )

    with pytest.raises(PublicDevkitError) as raised:
        _run_bounded_container(
            ["docker", "run"], docker_binary="docker", container_name="are-eof-timeout",
            timeout_seconds=1,
        )
    assert raised.value.__class__.__name__ == "PublicDevkitTimeoutError"
    assert raised.value.safe_category == "public_dev_timeout"
    assert "raw output" not in str(raised.value)
    assert process.terminated
    assert stopped == [("docker", "are-eof-timeout")]


def test_absolute_deadline_near_boundary_launch_uses_only_remaining_time(monkeypatch):
    now = [9.5]
    selected = []
    stopped = []

    class FakeStdout:
        def fileno(self):
            return 93

        def close(self):
            pass

    class FakeProcess:
        stdout = FakeStdout()
        returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = -15

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            self.returncode = -9

    process = FakeProcess()
    def spawn(*_args, **_kwargs):
        now[0] = 9.75
        return process
    def select_ready(_readers, _writers, _errors, timeout):
        selected.append(timeout)
        now[0] = 10.0
        return [], [], []

    monkeypatch.setattr("benchmarks.autoresearchexam.public_devkit.time.monotonic",
                        lambda: now[0])
    monkeypatch.setattr("benchmarks.autoresearchexam.public_devkit.subprocess.Popen", spawn)
    monkeypatch.setattr("benchmarks.autoresearchexam.public_devkit.select.select", select_ready)
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit._stop_container",
        lambda docker, name: stopped.append((docker, name)) or {"container_absent": True},
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit._stop_evaluator_process_group",
        lambda process: (process.terminate(), process.wait(timeout=1), True)[-1],
    )

    with pytest.raises(PublicDevkitTimeoutError):
        _run_bounded_container(
            ["docker", "run"], docker_binary="docker", container_name="near-boundary",
            execution_deadline=10.0,
        )
    assert selected == [pytest.approx(0.25)]
    assert stopped == [("docker", "near-boundary")]
    assert process.returncode == -15


def test_dev_container_output_is_bounded_and_stopped(monkeypatch):
    stopped = []

    class FakeStdout:
        def fileno(self):
            return 92

        def close(self):
            pass

    class FakeProcess:
        stdout = FakeStdout()
        returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = -15

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            self.returncode = -9

    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.subprocess.Popen",
        lambda *_args, **_kwargs: FakeProcess(),
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.time.monotonic", lambda: 10.0,
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.select.select",
        lambda *_args, **_kwargs: ([92], [], []),
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.os.read",
        lambda _fd, size: b"x" * size,
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit._stop_container",
        lambda docker, name: stopped.append((docker, name)) or {"container_absent": True},
    )
    monkeypatch.setattr("benchmarks.autoresearchexam.public_devkit._stop_evaluator_process_group", lambda p: (p.terminate(), p.wait(timeout=1), True)[-1])
    with pytest.raises(PublicDevkitError, match="output exceeded"):
        _run_bounded_container(
            ["docker", "run"], docker_binary="docker", container_name="are-test",
            timeout_seconds=30,
        )
    assert stopped == [("docker", "are-test")]


def test_dev_container_nonzero_exit_explicitly_stops_named_container(monkeypatch):
    stopped = []

    class FakeStdout:
        def fileno(self):
            return 93

        def close(self):
            pass

    class FakeProcess:
        stdout = FakeStdout()

        def poll(self):
            return 17

        def wait(self, timeout=None):
            return 17

    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.subprocess.Popen",
        lambda *_args, **_kwargs: FakeProcess(),
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.time.monotonic", lambda: 10.0,
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.select.select",
        lambda *_args, **_kwargs: ([93], [], []),
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.os.read", lambda *_args: b"",
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit._stop_container",
        lambda docker, name: stopped.append((docker, name)) or {"container_absent": True},
    )
    process_groups_stopped = []
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit._stop_evaluator_process_group",
        lambda process: process_groups_stopped.append(process) or True,
    )
    assert _run_bounded_container(
        ["docker", "run"], docker_binary="docker", container_name="are-test",
        timeout_seconds=30,
    ) is None
    assert stopped == [("docker", "are-test")]
    assert len(process_groups_stopped) == 1


def test_opt_in_nonzero_exit_preserves_code_only_after_verified_cleanup(monkeypatch):
    from benchmarks.autoresearchexam.public_devkit import PublicDevkitNonzeroExitError

    class FakeStdout:
        def fileno(self):
            return 94

        def close(self):
            pass

    class FakeProcess:
        stdout = FakeStdout()

        def poll(self):
            return 10

        def wait(self, timeout=None):
            return 10

    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.subprocess.Popen",
        lambda *_args, **_kwargs: FakeProcess(),
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.time.monotonic", lambda: 10.0,
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.select.select",
        lambda *_args, **_kwargs: ([94], [], []),
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit.os.read", lambda *_args: b"",
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit._stop_container",
        lambda *_args: {"container_absent": True},
    )
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit._stop_evaluator_process_group",
        lambda _process: True,
    )
    with pytest.raises(PublicDevkitNonzeroExitError) as raised:
        _run_bounded_container(
            ["docker", "run"], docker_binary="docker", container_name="are-test",
            timeout_seconds=30, raise_on_nonzero=True,
        )
    assert raised.value.exit_code == 10
    assert raised.value.cleanup_receipt["status"] == "VERIFIED_STOPPED"
