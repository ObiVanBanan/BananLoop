import json

from benchmarks.autoresearchexam.build_shortest_ci_fixture import (
    VALIDATION_METRIC_SEMANTICS,
    _task_file_hashes,
)
from benchmarks.autoresearchexam.public_shortest_ci_dev import (
    AGGREGATION_BUDGET_SECONDS,
    BOUNDED_WORK_SECONDS,
    CLEANUP_RESERVE_SECONDS,
    EVALUATOR_EXECUTION_BUDGET_SECONDS,
    PROTOCOL_TIMEOUT_SECONDS,
    REPLICATION_BUDGET_SECONDS,
    STARTUP_BUDGET_SECONDS,
    EXPECTED_SETTINGS,
    TASK_ID,
    TASK_VERSION,
    PublicShortestCIPhaseTimeout,
    _run_shortest_ci_container,
    _phase_budget,
    _candidate_interval,
)
from benchmarks.autoresearchexam.shortest_ci_runner import (
    AREPublicShortestCIEvaluatorRunner,
    require_shortest_ci_full_panel_budget,
)
from bananloop.trusted_evaluator import TrustedEvaluatorError


def test_shortest_ci_protocol_uses_task_raw_lower_is_better_metric():
    runner = AREPublicShortestCIEvaluatorRunner
    assert runner.metric_id == "relative_interval_length"
    assert runner.metric_field == "metric"
    assert runner.validation_metric_semantics == (
        "public_are.validation_score=relative_interval_length.lower_is_better.v1"
    )
    assert VALIDATION_METRIC_SEMANTICS == runner.validation_metric_semantics

    common = {
        "task_id": TASK_ID,
        "task_version": TASK_VERSION,
        "contract_sha256": "a" * 64,
        "dev_image_id": runner.default_dev_image_id,
        "dev_cell_count": EXPECTED_SETTINGS,
    }
    dev = json.loads(runner.aggregate_case_input(tier="dev", **common))
    validation = json.loads(runner.aggregate_case_input(tier="validation", **common))
    for case in (dev, validation):
        assert case["metric_id"] == "relative_interval_length"
        assert case["metric_field"] == "metric"
        assert case["direction"] == "MINIMIZE"
    assert dev["public_metric_direction"] == "MINIMIZE"
    assert "coverage is below 0.88" in dev["measurement"]
    assert "higher-is-better" not in validation["measurement"]


def test_shortest_ci_full_panel_budget_requires_exact_bounded_protocol():
    import pytest

    with pytest.raises(TrustedEvaluatorError, match="exactly 3200s callback envelope"):
        require_shortest_ci_full_panel_budget(
            available_seconds=600, evaluator_timeout_seconds=3200,
        )
    with pytest.raises(TrustedEvaluatorError, match="exactly 3200s callback envelope"):
        require_shortest_ci_full_panel_budget(
            available_seconds=3230, evaluator_timeout_seconds=3600,
        )
    with pytest.raises(TrustedEvaluatorError, match="exactly 3200s callback envelope"):
        require_shortest_ci_full_panel_budget(
            available_seconds=3229, evaluator_timeout_seconds=3200,
        )
    require_shortest_ci_full_panel_budget(
        available_seconds=3230, evaluator_timeout_seconds=3200,
    )
    assert BOUNDED_WORK_SECONDS == 3162
    assert BOUNDED_WORK_SECONDS < PROTOCOL_TIMEOUT_SECONDS
    assert BOUNDED_WORK_SECONDS <= EVALUATOR_EXECUTION_BUDGET_SECONDS
    assert EVALUATOR_EXECUTION_BUDGET_SECONDS + CLEANUP_RESERVE_SECONDS == PROTOCOL_TIMEOUT_SECONDS
    assert PROTOCOL_TIMEOUT_SECONDS + CLEANUP_RESERVE_SECONDS <= 3600
    assert CLEANUP_RESERVE_SECONDS >= 26.7
    assert EVALUATOR_EXECUTION_BUDGET_SECONDS + 26.7 <= PROTOCOL_TIMEOUT_SECONDS


def test_shortest_ci_budget_profile_preserves_task_call_and_panel_limits():
    assert (STARTUP_BUDGET_SECONDS, REPLICATION_BUDGET_SECONDS,
            AGGREGATION_BUDGET_SECONDS) == (60, 4, 30)
    assert EXPECTED_SETTINGS * 32 == 768
    assert REPLICATION_BUDGET_SECONDS >= 2.0


def test_shortest_ci_startup_replication_and_aggregation_watchdogs_fail_closed():
    import pytest
    import signal
    import time

    if not hasattr(signal, "setitimer"):
        pytest.skip("Linux signal watchdog is only available in the pinned evaluator image")
    for phase in ("startup", "replication", "aggregation"):
        started = time.monotonic()
        with pytest.raises(PublicShortestCIPhaseTimeout, match=f"{phase} phase timed out"):
            with _phase_budget(phase, 1):
                time.sleep(2)
        assert time.monotonic() - started < 1.8


def test_shortest_ci_host_startup_deadline_kills_a_stalled_container(monkeypatch):
    import os
    import sys
    import time
    import pytest
    from benchmarks.autoresearchexam.public_devkit import PublicDevkitTimeoutError

    if os.name != "posix":
        pytest.skip("isolated process-group cleanup is exercised on the pinned Linux host")
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit._stop_container",
        lambda *_args: {"container_absent": True},
    )
    started = time.monotonic()
    with pytest.raises(PublicDevkitTimeoutError, match="startup phase timed out") as caught:
        _run_shortest_ci_container(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            docker_binary="docker", container_name="stalled-ci",
            execution_deadline=started + 5,
            startup_deadline=started + 0.2,
            startup_marker="PUBLIC_SHORTEST_CI_STARTED",
        )
    assert caught.value.cleanup_receipt["status"] == "VERIFIED_STOPPED"
    assert time.monotonic() - started < 2.5


def test_shortest_ci_host_replication_deadline_kills_a_stalled_case(monkeypatch):
    import os
    import sys
    import time
    import pytest
    import benchmarks.autoresearchexam.public_shortest_ci_dev as evaluator
    from benchmarks.autoresearchexam.public_devkit import PublicDevkitTimeoutError

    if os.name != "posix":
        pytest.skip("isolated process-group cleanup is exercised on the pinned Linux host")
    monkeypatch.setattr(evaluator, "REPLICATION_BUDGET_SECONDS", 0.2)
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit._stop_container",
        lambda *_args: {"container_absent": True},
    )
    started = time.monotonic()
    code = "import time; print('PUBLIC_SHORTEST_CI_STARTED', flush=True); time.sleep(10)"
    with pytest.raises(PublicDevkitTimeoutError, match="replication phase timed out"):
        _run_shortest_ci_container(
            [sys.executable, "-c", code], docker_binary="docker", container_name="stalled-case",
            execution_deadline=started + 5, startup_deadline=started + 2,
            startup_marker="PUBLIC_SHORTEST_CI_STARTED",
        )
    assert time.monotonic() - started < 2.5


def test_shortest_ci_host_aggregation_deadline_rejects_late_result(monkeypatch):
    import os
    import sys
    import time
    import pytest
    import benchmarks.autoresearchexam.public_shortest_ci_dev as evaluator
    from benchmarks.autoresearchexam.public_devkit import PublicDevkitTimeoutError

    if os.name != "posix":
        pytest.skip("isolated process-group cleanup is exercised on the pinned Linux host")
    monkeypatch.setattr(evaluator, "REPLICATION_BUDGET_SECONDS", 1)
    monkeypatch.setattr(evaluator, "AGGREGATION_BUDGET_SECONDS", 0.2)
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit._stop_container",
        lambda *_args: {"container_absent": True},
    )
    started = time.monotonic()
    code = (
        "import time; print('PUBLIC_SHORTEST_CI_STARTED',flush=True); "
        "[print('PUBLIC_SHORTEST_CI_CASE_COMPLETE='+str(i),flush=True) for i in range(1,769)]; "
        "time.sleep(10)"
    )
    with pytest.raises(PublicDevkitTimeoutError, match="aggregation phase timed out"):
        _run_shortest_ci_container(
            [sys.executable, "-c", code], docker_binary="docker", container_name="stalled-aggregate",
            execution_deadline=started + 5, startup_deadline=started + 2,
            startup_marker="PUBLIC_SHORTEST_CI_STARTED",
        )
    assert time.monotonic() - started < 2.5


def test_shortest_ci_eof_with_live_process_obeys_each_phase_deadline(monkeypatch):
    import os
    import sys
    import time
    import pytest
    import benchmarks.autoresearchexam.public_shortest_ci_dev as evaluator
    from benchmarks.autoresearchexam.public_devkit import PublicDevkitTimeoutError

    if os.name != "posix":
        pytest.skip("isolated process-group cleanup is exercised on the pinned Linux host")
    monkeypatch.setattr(evaluator, "REPLICATION_BUDGET_SECONDS", 0.2)
    monkeypatch.setattr(evaluator, "AGGREGATION_BUDGET_SECONDS", 0.2)
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit._stop_container",
        lambda *_args: {"container_absent": True},
    )
    scenarios = [
        ("startup", "startup phase timed out", 5, 0.2,
         "import os,time; os.close(1); os.close(2); time.sleep(10)"),
        ("replication", "replication phase timed out", 5, 2, (
            "import os,time; print('PUBLIC_SHORTEST_CI_STARTED',flush=True); "
            "os.close(1); os.close(2); time.sleep(10)"
        )),
        ("aggregation", "aggregation phase timed out", 5, 2, (
            "import os,time; print('PUBLIC_SHORTEST_CI_STARTED',flush=True); "
            "[print('PUBLIC_SHORTEST_CI_CASE_COMPLETE='+str(i),flush=True) for i in range(1,769)]; "
            "os.close(1); os.close(2); time.sleep(10)"
        )),
        ("overall", "container timed out", 0.2, 2,
         "import os,time; os.close(1); os.close(2); time.sleep(10)"),
    ]
    for phase, expected_timeout, execution_seconds, startup_seconds, code in scenarios:
        started = time.monotonic()
        with pytest.raises(PublicDevkitTimeoutError, match=expected_timeout) as caught:
            _run_shortest_ci_container(
                [sys.executable, "-c", code], docker_binary="docker",
                container_name=f"eof-hang-{phase}",
                execution_deadline=started + execution_seconds,
                startup_deadline=started + startup_seconds,
                startup_marker="PUBLIC_SHORTEST_CI_STARTED",
            )
        assert caught.value.cleanup_receipt["status"] == "VERIFIED_STOPPED"
        assert time.monotonic() - started < 2.5


def test_shortest_ci_eof_after_full_protocol_and_successful_exit_returns_output(monkeypatch):
    import os
    import sys
    import time
    import pytest

    if os.name != "posix":
        pytest.skip("isolated process-group cleanup is exercised on the pinned Linux host")
    monkeypatch.setattr(
        "benchmarks.autoresearchexam.public_devkit._stop_container",
        lambda *_args: {"container_absent": True},
    )
    started = time.monotonic()
    code = (
        "print('PUBLIC_SHORTEST_CI_STARTED',flush=True); "
        "[print('PUBLIC_SHORTEST_CI_CASE_COMPLETE='+str(i),flush=True) for i in range(1,769)]; "
        "print('PUBLIC_SHORTEST_CI_RESULT=ok',flush=True)"
    )
    result = _run_shortest_ci_container(
        [sys.executable, "-c", code], docker_binary="docker", container_name="eof-success",
        execution_deadline=started + 5, startup_deadline=started + 2,
        startup_marker="PUBLIC_SHORTEST_CI_STARTED",
    )
    assert result.endswith("PUBLIC_SHORTEST_CI_RESULT=ok\n")
    assert time.monotonic() - started < 2.5


def test_shortest_ci_fixture_pins_task_toml_and_public_docker_inputs():
    import hashlib

    values = {
        "task.toml": b"[task]\nversion = '1.1.0'\n",
        "task-Dockerfile": b"FROM python:3.12\n",
        "task-requirements.txt": b"numpy\nscipy\n",
    }
    actual = _task_file_hashes(
        values["task.toml"],
        {key: value for key, value in values.items() if key != "task.toml"},
    )
    assert actual == {key: hashlib.sha256(value).hexdigest() for key, value in values.items()}


def test_shortest_ci_invalid_candidate_response_is_a_noncovering_failure():
    from subprocess import CompletedProcess

    assert _candidate_interval(CompletedProcess([], 0, b'{"lo":0.1,"hi":0.2}', b""), 1) == (0.1, 0.2)
    assert _candidate_interval(CompletedProcess([], 2, b"", b"candidate raised"), 1) is None
    assert _candidate_interval(CompletedProcess([], 0, b'{"lo":0.8,"hi":0.2}', b""), 1) is None
    assert _candidate_interval(CompletedProcess([], 0, b"not-json", b""), 1) is None
