"""Bounded public DEV evaluation for AutoResearchExam's shortest-valid-CI task.

The evaluator uses only the task's public ``panel.py`` and ``dev_panel.json``.
The candidate is evaluated in a pinned task image with no network and a
read-only root. It returns the task's exact aggregate score over a fixed,
bounded seeded subset of the public development settings; this is a pilot
estimate, not the official 2,000-replication score.
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import math
import os
import re
import select
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from uuid import uuid4


TASK_ID = "shortest-valid-ci-l2-ece"
TASK_VERSION = "1.1.0"
TASK_SHA256 = "5c6344e36db8db95f7a89aca961ba14de65874b27ca61de299ac4e2f54530ba3"
INSTRUCTION_SHA256 = "be11f61a026312478f96b11af65a2872d7108682970b6a1d686fdf7996739726"
PANEL_SOURCE_SHA256 = "9632aaea88db6983db037cbf546b8d79983b757fc68d6d9760a210c264a6297c"
DEV_PANEL_SHA256 = "584b0d154d072140ad893f53487287d9e75bdfe4861846d5e6f1587f6178d2a9"
ROOT_SEED = 20261113
DEFAULT_REPLICATIONS_PER_SETTING = 32
EXPECTED_SETTINGS = 24
ALPHA = 0.10
PER_CALL_TIMEOUT_SECONDS = 2.0
STARTUP_BUDGET_SECONDS = 60
REPLICATION_BUDGET_SECONDS = 4
AGGREGATION_BUDGET_SECONDS = 30
PROTOCOL_TIMEOUT_SECONDS = 3200
# Cleanup includes bounded container removal/absence verification and process
# group termination/reaping. The independently bounded phases total 26.7s;
# reserve 30s to leave 3.3s for scheduling and integer rounding.
CLEANUP_RESERVE_SECONDS = 30
EVALUATOR_EXECUTION_BUDGET_SECONDS = PROTOCOL_TIMEOUT_SECONDS - CLEANUP_RESERVE_SECONDS
MAX_REPLICATIONS = EXPECTED_SETTINGS * DEFAULT_REPLICATIONS_PER_SETTING
BOUNDED_WORK_SECONDS = (STARTUP_BUDGET_SECONDS
                        + MAX_REPLICATIONS * REPLICATION_BUDGET_SECONDS
                        + AGGREGATION_BUDGET_SECONDS)
MAX_CANDIDATE_BYTES = 2 * 1024 * 1024
IMAGE_ID = re.compile(r"^sha256:[0-9a-f]{64}$")
RESULT_PREFIX = "PUBLIC_SHORTEST_CI_RESULT="
STARTED_PREFIX = "PUBLIC_SHORTEST_CI_STARTED"
CASE_COMPLETE_PREFIX = "PUBLIC_SHORTEST_CI_CASE_COMPLETE="
MAX_CONTAINER_STDOUT_BYTES = 1024 * 1024


class PublicShortestCIError(RuntimeError):
    """The public shortest-CI DEV evaluator could not return a valid score."""


class PublicShortestCIPhaseTimeout(PublicShortestCIError):
    """A bounded trusted-evaluator phase exceeded its protocol allowance."""


@contextlib.contextmanager
def _phase_budget(name: str, seconds: int):
    """Fail closed when a trusted phase stalls; supported by the pinned Linux image."""
    if not hasattr(signal, "setitimer"):
        raise PublicShortestCIError("pinned evaluator platform lacks phase watchdog support")
    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_timer = signal.getitimer(signal.ITIMER_REAL)

    def expired(_signum: int, _frame: Any) -> None:
        raise PublicShortestCIPhaseTimeout(f"public shortest-CI {name} phase timed out")

    signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, *previous_timer)
        signal.signal(signal.SIGALRM, previous_handler)


def _candidate_interval(result: subprocess.CompletedProcess[bytes], k: int) -> tuple[float, float] | None:
    """Decode a candidate response; invalid/failed candidate calls are non-covering."""
    if result.returncode != 0 or len(result.stdout) > 4096:
        return None
    try:
        response = json.loads(result.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(response, dict) or set(response) != {"lo", "hi"}:
        return None
    lo, hi = response["lo"], response["hi"]
    if (isinstance(lo, bool) or isinstance(hi, bool)
            or not isinstance(lo, (int, float)) or not isinstance(hi, (int, float))
            or not math.isfinite(lo) or not math.isfinite(hi)
            or lo < 0.0 or hi < lo or hi > k):
        return None
    return float(lo), float(hi)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _verify_public_inputs(app_root: Path) -> tuple[dict[str, Any], Any]:
    panel_path = app_root / "panel.py"
    data_path = app_root / "data" / "dev_panel.json"
    if (panel_path.is_symlink() or data_path.is_symlink()
            or not panel_path.is_file() or not data_path.is_file()):
        raise PublicShortestCIError("pinned public shortest-CI panel inputs are missing or unsafe")
    if (_sha256_file(panel_path) != PANEL_SOURCE_SHA256
            or _sha256_file(data_path) != DEV_PANEL_SHA256):
        raise PublicShortestCIError("public shortest-CI panel inputs differ from their frozen digests")
    try:
        panel_data = json.loads(data_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise PublicShortestCIError("public shortest-CI DEV panel is malformed") from None
    if not isinstance(panel_data, dict) or set(panel_data) != {"draws"}:
        raise PublicShortestCIError("public shortest-CI DEV panel has an unsupported schema")
    draws = panel_data.get("draws")
    if not isinstance(draws, list) or len(draws) != 3:
        raise PublicShortestCIError("public shortest-CI DEV panel does not contain its pinned draws")
    settings: list[dict[str, Any]] = []
    seen: set[str] = set()
    for draw in draws:
        if not isinstance(draw, dict) or type(draw.get("draw")) is not int:
            raise PublicShortestCIError("public shortest-CI DEV draw is malformed")
        draw_settings = draw.get("settings")
        if not isinstance(draw_settings, list) or len(draw_settings) != 8:
            raise PublicShortestCIError("public shortest-CI DEV draw has the wrong setting count")
        for spec in draw_settings:
            if (not isinstance(spec, dict) or not isinstance(spec.get("id"), str)
                    or spec["id"] in seen or type(spec.get("K")) is not int
                    or type(spec.get("k")) is not int or type(spec.get("n")) is not int
                    or not 1 <= spec["k"] <= 3 or not spec["k"] < spec["K"]
                    or spec["n"] not in {200, 500, 2000, 10000}
                    or not isinstance(spec.get("theta_grid"), list)
                    or not spec["theta_grid"]):
                raise PublicShortestCIError("public shortest-CI DEV setting is malformed")
            seen.add(spec["id"])
            settings.append({"draw": draw["draw"], "spec": spec})
    if len(settings) != EXPECTED_SETTINGS:
        raise PublicShortestCIError("public shortest-CI DEV panel setting count changed")
    spec = importlib.util.spec_from_file_location("bananloop_public_ci_panel", panel_path)
    if spec is None or spec.loader is None:
        raise PublicShortestCIError("public shortest-CI generator could not be loaded")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception:
        raise PublicShortestCIError("public shortest-CI generator failed to load") from None
    for function in ("theta_for", "draw_replication"):
        if not callable(getattr(module, function, None)):
            raise PublicShortestCIError("public shortest-CI generator lacks a required entrypoint")
    return {"settings": settings}, module


def _candidate_worker(candidate_path: Path, request_path: Path, seed: int) -> int:
    """Run one candidate call in a child process so its code cannot alter scoring."""
    try:
        import numpy as np

        if (candidate_path.is_symlink() or not candidate_path.is_file()
                or candidate_path.stat().st_size > MAX_CANDIDATE_BYTES
                or request_path.is_symlink() or not request_path.is_file()):
            return 2
        with np.load(request_path, allow_pickle=False) as archive:
            if set(archive.files) != {"Z", "Y", "k"}:
                return 2
            Z = np.asarray(archive["Z"], dtype=np.float64)
            Y = np.asarray(archive["Y"], dtype=np.int64)
            k = int(archive["k"])
        module_spec = importlib.util.spec_from_file_location("shortest_ci_candidate", candidate_path)
        if module_spec is None or module_spec.loader is None:
            return 2
        module = importlib.util.module_from_spec(module_spec)
        sys.path.insert(0, str(candidate_path.parent))
        # Candidate stdout/stderr must not be able to forge or flood the
        # evaluator's one-line aggregate protocol.
        with open(os.devnull, "w", encoding="utf-8") as sink:
            with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                module_spec.loader.exec_module(module)
                function = getattr(module, "ece2_interval", None)
                if not callable(function):
                    return 2
                result = function(Z, Y, k, ALPHA, np.random.default_rng(seed))
        if not isinstance(result, (tuple, list)) or len(result) != 2:
            return 2
        low, high = result
        if (isinstance(low, (bool, np.bool_)) or isinstance(high, (bool, np.bool_))
                or not isinstance(low, (int, float, np.number))
                or not isinstance(high, (int, float, np.number))):
            return 2
        low, high = float(low), float(high)
        if (not math.isfinite(low) or not math.isfinite(high)
                or low < 0.0 or high < low or high > float(k)):
            return 2
        sys.stdout.write(json.dumps({"lo": low, "hi": high}, separators=(",", ":")) + "\n")
        return 0
    except BaseException:
        return 2


def _run_shortest_ci_container(
    argv: list[str], *, docker_binary: str, container_name: str,
    execution_deadline: float, startup_deadline: float, startup_marker: str,
) -> str:
    """Supervise this task's container through a bounded trusted startup marker."""
    from .public_devkit import (
        PublicDevkitCleanupError, PublicDevkitError, PublicDevkitTimeoutError,
        _stop_container, _stop_evaluator_process_group,
    )

    try:
        process = subprocess.Popen(
            argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
        )
    except OSError:
        raise PublicShortestCIError("could not start isolated public shortest-CI container") from None
    assert process.stdout is not None
    output = bytearray()
    marker = startup_marker.encode("utf-8")
    startup_seen = False
    case_count = 0
    phase_deadline = startup_deadline
    pending = bytearray()
    timeout_observed = False

    def timeout_message() -> str:
        if execution_deadline <= phase_deadline:
            return "public shortest-CI container timed out"
        if not startup_seen:
            return "public shortest-CI startup phase timed out"
        if case_count < MAX_REPLICATIONS:
            return "public shortest-CI replication phase timed out"
        return "public shortest-CI aggregation phase timed out"

    try:
        fd = process.stdout.fileno()
        while True:
            now = time.monotonic()
            deadline = min(execution_deadline, phase_deadline)
            remaining = deadline - now
            if remaining <= 0:
                timeout_observed = True
                raise PublicDevkitTimeoutError(timeout_message())
            readable, _, _ = select.select([fd], [], [], min(remaining, 0.25))
            if not readable:
                continue
            chunk = os.read(fd, min(65536, MAX_CONTAINER_STDOUT_BYTES + 1 - len(output)))
            if not chunk:
                # EOF only closes the output stream; the Docker CLI or another
                # child may still be alive. Bound that wait by the active phase
                # as well as the overall execution cap.
                if process.poll() is None:
                    remaining = min(execution_deadline, phase_deadline) - time.monotonic()
                    try:
                        process.wait(timeout=max(0.0, remaining))
                    except subprocess.TimeoutExpired:
                        timeout_observed = True
                        raise PublicDevkitTimeoutError(timeout_message()) from None
                break
            output.extend(chunk)
            if len(output) > MAX_CONTAINER_STDOUT_BYTES:
                raise PublicDevkitError("public shortest-CI output exceeded its limit")
            pending.extend(chunk)
            while b"\n" in pending:
                line, _, rest = pending.partition(b"\n")
                pending = bytearray(rest)
                if line == marker:
                    if startup_seen:
                        raise PublicDevkitError("public shortest-CI startup marker was repeated")
                    startup_seen = True
                    phase_deadline = time.monotonic() + REPLICATION_BUDGET_SECONDS
                elif line.startswith(CASE_COMPLETE_PREFIX.encode("ascii")):
                    suffix = line[len(CASE_COMPLETE_PREFIX):]
                    try:
                        reported_case = int(suffix)
                    except ValueError:
                        raise PublicDevkitError("public shortest-CI case progress marker is malformed") from None
                    if (not startup_seen or reported_case != case_count + 1
                            or reported_case > MAX_REPLICATIONS):
                        raise PublicDevkitError("public shortest-CI case progress is out of sequence")
                    case_count = reported_case
                    phase_deadline = time.monotonic() + (
                        AGGREGATION_BUDGET_SECONDS if case_count == MAX_REPLICATIONS
                        else REPLICATION_BUDGET_SECONDS
                    )
        if time.monotonic() >= execution_deadline:
            timeout_observed = True
            raise PublicDevkitTimeoutError("public shortest-CI container timed out")
        if not startup_seen:
            timeout_observed = True
            raise PublicDevkitTimeoutError("public shortest-CI container exited without its startup marker")
        if case_count != MAX_REPLICATIONS:
            raise PublicDevkitError("public shortest-CI container exited before all pinned cases completed")
        try:
            returncode = process.wait(timeout=max(0.001, execution_deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            timeout_observed = True
            raise PublicDevkitTimeoutError("public shortest-CI container timed out") from None
        if returncode != 0:
            raise PublicDevkitError("public shortest-CI container exited nonzero")
        try:
            result = output.decode("utf-8")
        except UnicodeDecodeError:
            raise PublicDevkitError("public shortest-CI output is not UTF-8") from None
    except BaseException as exc:
        timeout_observed = timeout_observed or isinstance(exc, PublicDevkitTimeoutError)
        try:
            container_absent = _stop_container(docker_binary, container_name).get("container_absent") is True
        except Exception:
            container_absent = False
        try:
            group_absent = _stop_evaluator_process_group(process)
        except Exception:
            group_absent = False
        if not container_absent or not group_absent:
            raise PublicDevkitCleanupError(
                "public shortest-CI cleanup could not be verified",
                timeout_observed=timeout_observed,
            ) from None
        if isinstance(exc, PublicDevkitTimeoutError):
            exc.cleanup_receipt = {
                "status": "VERIFIED_STOPPED", "container_absent": True,
                "evaluator_process_group_absent": True,
                "candidate_mount_readonly": True,
            }
        raise
    finally:
        process.stdout.close()

    try:
        container_absent = _stop_container(docker_binary, container_name).get("container_absent") is True
    except Exception:
        container_absent = False
    try:
        group_absent = _stop_evaluator_process_group(process)
    except Exception:
        group_absent = False
    if not container_absent or not group_absent:
        raise PublicDevkitCleanupError("public shortest-CI success cleanup could not be verified")
    return result


def evaluate_public_panel(
    *, candidate_path: Path, app_root: Path,
    replications_per_setting: int = DEFAULT_REPLICATIONS_PER_SETTING,
) -> dict[str, Any]:
    """Evaluate the exact public task metric over a fixed bounded seed panel."""
    if (type(replications_per_setting) is not int
            or replications_per_setting != DEFAULT_REPLICATIONS_PER_SETTING):
        raise PublicShortestCIError("this protocol pins exactly 32 replications per public setting")
    candidate_path, app_root = candidate_path.resolve(), app_root.resolve()
    if candidate_path.is_symlink() or not candidate_path.is_file():
        raise PublicShortestCIError("candidate interval module is missing or unsafe")
    if candidate_path.stat().st_size > MAX_CANDIDATE_BYTES:
        raise PublicShortestCIError("candidate interval module exceeds its file-size limit")
    with _phase_budget("startup", STARTUP_BUDGET_SECONDS):
        panel, generator = _verify_public_inputs(app_root)
        try:
            import numpy as np
        except ImportError:
            raise PublicShortestCIError("numpy is required by the public task image") from None

        root = Path(tempfile.gettempdir())
        request_path = root / ("bananloop-shortest-ci-request-" + uuid4().hex + ".npz")
    sys.stdout.write(STARTED_PREFIX + "\n")
    sys.stdout.flush()
    total_replications = 0
    try:
        with request_path.open("xb") as request_stream:
            request_path.chmod(0o600)
            request_stream.close()
        setting_results: list[tuple[int, list[float]]] = []
        for setting_index, entry in enumerate(panel["settings"]):
            spec = entry["spec"]
            covered = 0
            relative_lengths: list[float] = []
            for repetition in range(replications_per_setting):
                with _phase_budget("replication", REPLICATION_BUDGET_SECONDS):
                    seed_seq = np.random.SeedSequence(
                        [ROOT_SEED, int(entry["draw"]), setting_index, repetition],
                    )
                    theta_seq, data_seq, candidate_seq = seed_seq.spawn(3)
                    theta = float(generator.theta_for(spec, np.random.default_rng(theta_seq)))
                    Z, Y = generator.draw_replication(spec, theta, np.random.default_rng(data_seq))
                    k = int(spec["k"])
                    with request_path.open("wb") as stream:
                        np.savez(stream, Z=Z, Y=Y, k=np.asarray(k, dtype=np.int64))
                    candidate_seed = int(candidate_seq.generate_state(1, dtype=np.uint64)[0])
                    try:
                        result = subprocess.run(
                            [sys.executable, "-I", str(Path(__file__).resolve()),
                             "--candidate-worker", str(candidate_path), str(request_path),
                             str(candidate_seed)],
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=PER_CALL_TIMEOUT_SECONDS,
                            check=False,
                        )
                    except subprocess.TimeoutExpired:
                        result = None
                    except OSError:
                        raise PublicShortestCIError("could not start isolated public shortest-CI candidate worker") from None
                    interval = None if result is None else _candidate_interval(result, k)
                    if interval is None:
                        # Task contract: a raised, invalid, or timed-out candidate call
                        # is a non-covering interval of length k. This contributes
                        # width 1.0 and no coverage, but does not abort the panel.
                        relative_lengths.append(1.0)
                        total_replications += 1
                    else:
                        lo, hi = interval
                        covered += int(lo <= theta <= hi)
                        relative_lengths.append((hi - lo) / k)
                        total_replications += 1
                sys.stdout.write(CASE_COMPLETE_PREFIX + str(total_replications) + "\n")
                sys.stdout.flush()
            setting_results.append((covered, relative_lengths))
        with _phase_budget("aggregation", AGGREGATION_BUDGET_SECONDS):
            setting_scores = [
                (sum(lengths) / replications_per_setting
                 if covered / replications_per_setting >= 0.88 else 1.0)
                for covered, lengths in setting_results
            ]
            metric = sum(setting_scores) / len(setting_scores)
        if not math.isfinite(metric) or not 0.0 <= metric <= 1.0:
            raise PublicShortestCIError("public shortest-CI aggregate metric is invalid")
        return {
            "status": "GRADED",
            "task_id": TASK_ID,
            "task_version": TASK_VERSION,
            "metric": metric,
            "panel_count": len(setting_scores),
            "replications_per_setting": replications_per_setting,
            "total_replications": total_replications,
            "root_seed": ROOT_SEED,
            "task_sha256": TASK_SHA256,
            "instruction_sha256": INSTRUCTION_SHA256,
            "panel_source_sha256": PANEL_SOURCE_SHA256,
            "dev_panel_sha256": DEV_PANEL_SHA256,
        }
    finally:
        try:
            request_path.unlink()
        except FileNotFoundError:
            pass


def run_public_shortest_ci_dev(
    candidate: bytes,
    *,
    image: str,
    expected_image_id: str,
    timeout_seconds: int,
    docker_binary: str = "docker",
) -> dict[str, Any]:
    """Run the bounded public panel in a networkless, read-only task container."""
    started = time.monotonic()
    if not isinstance(candidate, bytes) or not candidate or len(candidate) > MAX_CANDIDATE_BYTES:
        raise PublicShortestCIError("candidate interval module is empty or exceeds the file-size limit")
    if (not isinstance(image, str) or not image or any(ch.isspace() for ch in image)
            or image.startswith("-") or not IMAGE_ID.fullmatch(expected_image_id)):
        raise PublicShortestCIError("public shortest-CI DEV image pin is malformed")
    if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 3600:
        raise PublicShortestCIError("public shortest-CI DEV timeout must be between 1 and 3600 seconds")
    execution_deadline = started + min(timeout_seconds, EVALUATOR_EXECUTION_BUDGET_SECONDS)
    startup_deadline = min(started + STARTUP_BUDGET_SECONDS, execution_deadline)
    try:
        inspect_remaining = startup_deadline - time.monotonic()
        if inspect_remaining <= 0:
            raise PublicShortestCIError("public shortest-CI startup budget expired before image verification")
        inspected = subprocess.run(
            [docker_binary, "image", "inspect", "--format", "{{.Id}}", image],
            capture_output=True, text=True, timeout=min(20, inspect_remaining), check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise PublicShortestCIError("could not inspect pinned public shortest-CI image") from None
    if inspected.returncode != 0 or inspected.stdout.strip() != expected_image_id:
        raise PublicShortestCIError("public shortest-CI image ID differs from its frozen pin")
    if time.monotonic() >= startup_deadline or time.monotonic() >= execution_deadline:
        raise PublicShortestCIError("public shortest-CI budget expired during image verification")

    from .public_devkit import PublicDevkitError

    try:
        with tempfile.TemporaryDirectory(prefix="bananloop-are-ci-") as temp_name:
            temp = Path(temp_name)
            temp.chmod(0o755)
            output = temp / "output"
            output.mkdir(mode=0o755)
            candidate_path = output / "interval.py"
            candidate_path.write_bytes(candidate)
            candidate_path.chmod(0o444)
            evaluator_path = temp / "public_shortest_ci_dev.py"
            evaluator_path.write_bytes(Path(__file__).read_bytes())
            evaluator_path.chmod(0o444)
            container_name = "bananloop-are-ci-" + uuid4().hex
            argv = [
                docker_binary, "run", "--rm", "--pull=never", "--network", "none", "--read-only",
                "--name", container_name, "--pids-limit", "64", "--memory", "4g", "--cpus", "1",
                "--tmpfs", "/tmp:rw,nosuid,nodev,size=512m,mode=1777",
                "--mount", f"type=bind,src={output},dst=/app/output,readonly",
                "--mount", f"type=bind,src={evaluator_path},dst=/tmp/public_shortest_ci_dev.py,readonly",
                "--entrypoint", "python3", image,
                "/tmp/public_shortest_ci_dev.py", "--evaluate-public-panel",
                "--candidate", "/app/output/interval.py", "--app-root", "/app",
                "--replications-per-setting", str(DEFAULT_REPLICATIONS_PER_SETTING),
            ]
            try:
                stdout = _run_shortest_ci_container(
                    argv, docker_binary=docker_binary, container_name=container_name,
                    execution_deadline=execution_deadline,
                    startup_deadline=startup_deadline,
                    startup_marker=STARTED_PREFIX,
                )
            except PublicDevkitError:
                raise PublicShortestCIError("public shortest-CI DEV container failed or timed out") from None
            if stdout is None:
                raise PublicShortestCIError("public shortest-CI DEV container returned an error")
            matches = [line[len(RESULT_PREFIX):] for line in stdout.splitlines()
                       if line.startswith(RESULT_PREFIX)]
            if len(matches) != 1:
                raise PublicShortestCIError("public shortest-CI output lacks one terminal aggregate")
            try:
                result = json.loads(matches[0])
            except json.JSONDecodeError:
                raise PublicShortestCIError("public shortest-CI aggregate is malformed") from None
            expected_fields = {
                "status", "task_id", "task_version", "metric", "panel_count",
                "replications_per_setting", "total_replications", "root_seed",
                "task_sha256", "instruction_sha256", "panel_source_sha256", "dev_panel_sha256",
            }
            if (not isinstance(result, dict) or set(result) != expected_fields
                    or result.get("status") != "GRADED" or result.get("task_id") != TASK_ID
                    or result.get("task_version") != TASK_VERSION
                    or result.get("panel_count") != EXPECTED_SETTINGS
                    or result.get("replications_per_setting") != DEFAULT_REPLICATIONS_PER_SETTING
                    or result.get("total_replications") != EXPECTED_SETTINGS * DEFAULT_REPLICATIONS_PER_SETTING
                    or result.get("root_seed") != ROOT_SEED
                    or result.get("task_sha256") != TASK_SHA256
                    or result.get("instruction_sha256") != INSTRUCTION_SHA256
                    or result.get("panel_source_sha256") != PANEL_SOURCE_SHA256
                    or result.get("dev_panel_sha256") != DEV_PANEL_SHA256
                    or isinstance(result.get("metric"), bool)
                    or not isinstance(result.get("metric"), (int, float))
                    or not math.isfinite(result["metric"])
                    or not 0.0 <= result["metric"] <= 1.0):
                raise PublicShortestCIError("public shortest-CI aggregate does not match its frozen scope")
            return result
    except OSError:
        raise PublicShortestCIError("could not prepare isolated public shortest-CI DEV candidate") from None


def main() -> int:
    if len(sys.argv) == 5 and sys.argv[1] == "--candidate-worker":
        return _candidate_worker(Path(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4]))
    if (len(sys.argv) == 8 and sys.argv[1] == "--evaluate-public-panel"
            and sys.argv[2] == "--candidate" and sys.argv[4] == "--app-root"
            and sys.argv[6] == "--replications-per-setting"):
        try:
            result = evaluate_public_panel(
                candidate_path=Path(sys.argv[3]), app_root=Path(sys.argv[5]),
                replications_per_setting=int(sys.argv[7]),
            )
        except (PublicShortestCIError, ValueError, OSError):
            return 2
        sys.stdout.write(RESULT_PREFIX + json.dumps(result, sort_keys=True, separators=(",", ":")) + "\n")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
