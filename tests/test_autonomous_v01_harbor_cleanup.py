from __future__ import annotations

import subprocess
import math

import json
from threading import Barrier
from types import SimpleNamespace

import pytest

from benchmarks.autonomous_v01 import harbor_cleanup
from benchmarks.autonomous_v01.harbor_cleanup import (
    arm_project_prefix,
    cleanup_arm_resources,
    cleanup_compose_project,
)

PROJECT = "trial-a17"
CID = "a" * 64
CID_2 = "b" * 64
CID_NEW = "c" * 64
LABEL = "com.docker.compose.project"


class DockerMock:
    def __init__(self, *, label=PROJECT, failure=None, remains=False, lowercase_absence=False):
        self.label = label
        self.failure = failure
        self.remains = remains
        self.lowercase_absence = lowercase_absence
        self.calls = []
        self.removed = []
        self.list_outputs = None
        self.inspect_count = 0

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        args = argv[1:]
        if self.failure == "list" and args[:2] == ["ps", "-aq"]:
            return self.result(1, stderr="daemon unavailable")
        if args[:2] == ["ps", "-aq"]:
            if self.list_outputs is not None:
                output = self.list_outputs.pop(0) if self.list_outputs else ""
                return self.result(0, stdout=output)
            if self.removed and not self.remains:
                return self.result(0)
            return self.result(0, stdout=f"{CID}\n")
        if args[0] == "inspect" and "--format" in args:
            self.inspect_count += 1
            if self.failure == "inspect":
                return self.result(1, stderr="daemon unavailable")
            if self.failure == "second_inspect" and self.inspect_count == 2:
                return self.result(1, stderr="daemon unavailable")
            return self.result(0, stdout=f"{self.label}\n")
        if args[:2] == ["rm", "-f"]:
            self.removed.append(args[2])
            if self.failure == "remove":
                return self.result(1, stderr="remove failed")
            return self.result(0)
        if args[0] == "inspect":
            if self.remains:
                return self.result(0, stdout=CID)
            if self.lowercase_absence:
                return self.result(1, stderr=f"error: no such object: {args[1]}")
            return self.result(1, stderr=f"Error: No such object: {args[1]}")
        raise AssertionError(f"unexpected docker command: {argv}")

    @staticmethod
    def result(returncode, stdout="", stderr=""):
        return subprocess.CompletedProcess([], returncode, stdout, stderr)


def test_rejects_wrong_label_without_removing_any_container():
    docker = DockerMock(label="some-other-project")

    result = cleanup_compose_project(PROJECT, run=docker)

    assert result["status"] == "UNKNOWN"
    assert docker.removed == []
    assert not any(call[1:3] == ["rm", "-f"] for call in docker.calls)


def test_empty_and_invalid_project_ids_fail_closed_without_docker_calls():
    for project_id in ("", "../unsafe", "UPPER", "has spaces"):
        docker = DockerMock()
        result = cleanup_compose_project(project_id, run=docker)
        assert result["status"] == "UNKNOWN"
        assert docker.calls == []


def test_command_failure_is_unknown_and_does_not_remove():
    docker = DockerMock(failure="list")

    result = cleanup_compose_project(PROJECT, run=docker)

    assert result["status"] == "UNKNOWN"
    assert docker.removed == []


def test_removes_exact_project_container_and_verifies_absence():
    docker = DockerMock()

    result = cleanup_compose_project(PROJECT, run=docker)

    assert result == {"status": "CLEANED", "removed": [CID]}
    assert docker.removed == [CID]
    assert ["docker", "rm", "-f", CID] in docker.calls
    assert ["docker", "inspect", CID] in docker.calls


def test_accepts_exact_lowercase_docker_no_such_object_message():
    docker = DockerMock(lowercase_absence=True)

    result = cleanup_compose_project(PROJECT, run=docker)

    assert result == {"status": "CLEANED", "removed": [CID]}


def test_never_deletes_unrelated_container_even_if_it_appears_in_list():
    docker = DockerMock(label="unrelated")

    result = cleanup_compose_project(PROJECT, run=docker)

    assert result["status"] == "UNKNOWN"
    assert docker.removed == []


def test_failure_to_confirm_absence_returns_unknown():
    docker = DockerMock(remains=True)

    result = cleanup_compose_project(PROJECT, run=docker)

    assert result["status"] == "UNKNOWN"
    assert result["removed"] == []


def test_partial_failure_preserves_confirmed_removed_ids():
    docker = DockerMock(failure="second_inspect")
    docker.list_outputs = [f"{CID}\n{CID_2}\n", ""]

    result = cleanup_compose_project(PROJECT, run=docker)

    assert result["status"] == "UNKNOWN"
    assert result["removed"] == [CID]
    assert docker.removed == [CID]


def test_new_container_after_initial_list_makes_result_unknown():
    docker = DockerMock()
    docker.list_outputs = [f"{CID}\n", f"{CID_NEW}\n"]

    result = cleanup_compose_project(PROJECT, run=docker)

    assert result["status"] == "UNKNOWN"
    assert result["removed"] == [CID]
    assert docker.removed == [CID]


class ArmDockerMock:
    def __init__(self, arm_id, *, late_container=False):
        prefix = arm_project_prefix(arm_id)
        self.objects = {
            "container": {CID: {"project": prefix + "__trial__agent", "running": True},
                          CID_2: {"project": "unrelated__trial__agent", "running": True}},
            "network": {"owned-net": {"project": prefix + "__trial__agent"},
                        "other-net": {"project": "unrelated__trial__agent"}},
            "volume": {"owned-vol": {"project": prefix + "__trial__agent"},
                       "other-vol": {"project": "unrelated__trial__agent"}},
        }
        self.calls = []
        self.hide_container_once = late_container
        self.volume_busy_once = late_container

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        args = argv[1:]
        if args[0:2] == ["ps", "-aq"]:
            if self.hide_container_once:
                self.hide_container_once = False
                return self.result("")
            return self.result("\n".join(self.objects["container"]))
        if args[0:3] == ["network", "ls", "-q"]:
            return self.result("\n".join(self.objects["network"]))
        if args[0:3] == ["volume", "ls", "-q"]:
            return self.result("\n".join(self.objects["volume"]))
        if args[0] == "inspect" and "--format" in args:
            index = args.index("--format")
            template, object_ids = args[index + 1], args[index + 2:]
            rows = []
            for object_id in object_ids:
                match = next(((kind, items[object_id]) for kind, items in self.objects.items()
                              if object_id in items), None)
                if match is None:
                    return self.result("", 1, "No such object")
                kind, obj = match
                labels = {LABEL: obj["project"]}
                if kind == "container" and "Config.Labels" in template:
                    rows.append(json.dumps(labels) + "|" + str(obj["running"]).lower())
                elif kind == "container":
                    rows.append(str(obj["running"]).lower())
                else:
                    rows.append(json.dumps(labels))
            return self.result("\n".join(rows))
        if args[0] == "kill":
            self.objects["container"][args[-1]]["running"] = False
            return self.result(args[-1])
        if args[0] == "rm":
            self.objects["container"].pop(args[-1])
            return self.result(args[-1])
        if args[0] in {"network", "volume"} and args[1] == "rm":
            if args[0] == "volume" and self.volume_busy_once:
                self.volume_busy_once = False
                return self.result("", 1, "volume is in use")
            self.objects[args[0]].pop(args[2])
            return self.result(args[2])
        raise AssertionError(f"unexpected Docker command: {argv}")

    @staticmethod
    def result(stdout="", returncode=0, stderr=""):
        return subprocess.CompletedProcess([], returncode, stdout, stderr)


def test_arm_cleanup_stops_and_removes_only_exact_arm_scoped_compose_resources():
    arm_id = "pair-88-bananloop_full"
    docker = ArmDockerMock(arm_id)

    result = cleanup_arm_resources(arm_id, creators_quiescent=True, run=docker,
                                   stop_timeout=4.9, arm_deadline_epoch=99.0,
                                   wall_clock=lambda: 100.0)

    assert result["status"] == "CLEANED"
    assert result["stop_deadline_epoch"] == 104.0
    assert result["started_at_utc"] and result["finished_at_utc"]
    assert set(result["containers_confirmed_stopped_at_utc"]) == {CID}
    assert result["stopped"] == [CID]
    assert {(item["kind"], item["id"]) for item in result["removed"]} == {
        ("container", CID), ("network", "owned-net"), ("volume", "owned-vol"),
    }
    assert docker.objects["container"] == {CID_2: {"project": "unrelated__trial__agent", "running": True}}
    assert "other-net" in docker.objects["network"]
    assert "other-vol" in docker.objects["volume"]
    kill_calls = [kwargs["timeout"] for argv, kwargs in docker.calls if argv[1] == "kill"]
    assert kill_calls and all(0 < timeout <= 4 for timeout in kill_calls)
    assert all(kwargs["timeout"] <= 15 for _, kwargs in docker.calls)


@pytest.mark.parametrize("stop_failure", [False, True])
def test_arm_cleanup_attempts_both_stops_concurrently_before_slow_removal(
    monkeypatch, stop_failure,
):
    arm_id = "pair-88-bananloop_full"
    docker = ArmDockerMock(arm_id)
    docker.objects["container"][CID_NEW] = {
        "project": arm_project_prefix(arm_id) + "__trial__env", "running": True,
    }
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(harbor_cleanup, "time", SimpleNamespace(monotonic=lambda: clock.now))

    def finish_stop_delay():
        clock.now += 3.0

    both_kills_started = Barrier(2, action=finish_stop_delay)
    removal_starts = []

    def run(argv, **kwargs):
        if argv[1] == "kill":
            both_kills_started.wait(timeout=2)
            if stop_failure and argv[-1] == CID:
                return docker.result("", 1, "container stop failed")
        if argv[1] == "rm":
            for object_id in (CID, CID_NEW):
                obj = docker.objects["container"].get(object_id)
                assert obj is None or not obj["running"]
            removal_starts.append(clock.now)
            clock.now += 3.0
        return docker(argv, **kwargs)

    result = cleanup_arm_resources(
        arm_id, creators_quiescent=True, run=run, wall_clock=lambda: 100.0 + clock.now,
    )

    assert set(result["stopped"]) == ({CID_NEW} if stop_failure else {CID, CID_NEW})
    assert docker.objects["container"][CID_2]["running"]
    if stop_failure:
        assert result["status"] == "UNKNOWN"
        assert result["removed"] == []
        assert removal_starts == []
    else:
        assert result["status"] == "CLEANED"
        assert removal_starts == [3.0, 6.0]
        assert set(result["containers_confirmed_stopped_at_utc"].values()) == {
            "1970-01-01T00:01:43+00:00",
        }
        assert {CID, CID_NEW}.isdisjoint(docker.objects["container"])


def test_arm_cleanup_rejects_stop_confirmation_arriving_after_cutoff(monkeypatch):
    arm_id = "pair-88-bananloop_full"
    docker = ArmDockerMock(arm_id)
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(harbor_cleanup, "time", SimpleNamespace(monotonic=lambda: clock.now))

    def run(argv, **kwargs):
        result = docker(argv, **kwargs)
        if argv[1:4] == ["inspect", "--format", "{{.State.Running}}"]:
            clock.now = 5.001
        return result

    result = cleanup_arm_resources(
        arm_id, creators_quiescent=True, run=run, wall_clock=lambda: 100.0 + clock.now,
    )

    assert result["status"] == "UNKNOWN"
    assert "stop was not confirmed in time" in result["error"]
    assert result["containers_confirmed_stopped_at_utc"] == {}
    assert result["removed"] == []


def test_arm_cleanup_rejects_invalid_arm_before_touching_docker():
    docker = ArmDockerMock("pair-1-bananloop_full")

    result = cleanup_arm_resources("../foreign-arm", creators_quiescent=True, run=docker)

    assert result["status"] == "UNKNOWN"
    assert docker.calls == []


def test_arm_cleanup_requires_creator_quiescence_proof_before_inventory():
    docker = ArmDockerMock("pair-88-bananloop_full")

    result = cleanup_arm_resources("pair-88-bananloop_full", run=docker)

    assert result["status"] == "UNKNOWN"
    assert "creators are not proven quiescent" in result["error"]
    assert docker.calls == []


def test_arm_cleanup_returns_unknown_on_daemon_failure_with_timeout(monkeypatch):
    now = math.nextafter(256.0, -math.inf)
    assert (now + 15.0) - now > 15.0
    monkeypatch.setattr(harbor_cleanup, "time", SimpleNamespace(monotonic=lambda: now))

    def unavailable(argv, **kwargs):
        assert kwargs["timeout"] <= 15
        return subprocess.CompletedProcess(argv, 1, "", "Cannot connect to Docker daemon")

    result = cleanup_arm_resources(
        "pair-88-bananloop_full", creators_quiescent=True, run=unavailable,
        wall_clock=lambda: 100.0,
    )

    assert result["status"] == "UNKNOWN"
    assert "Docker daemon" in result["error"]


def test_arm_scope_is_deterministic_and_distinct():
    assert arm_project_prefix("pair-1-bananloop_full") == arm_project_prefix("pair-1-bananloop_full")
    assert arm_project_prefix("pair-1-bananloop_full") != arm_project_prefix("pair-2-bananloop_full")


def test_arm_cleanup_retries_resources_created_by_a_queued_compose_request():
    arm_id = "pair-88-bananloop_full"
    docker = ArmDockerMock(arm_id, late_container=True)

    result = cleanup_arm_resources(arm_id, creators_quiescent=True, run=docker)

    assert result["status"] == "CLEANED"
    assert result["stopped"] == [CID]
    assert {(item["kind"], item["id"]) for item in result["removed"]} == {
        ("container", CID), ("network", "owned-net"), ("volume", "owned-vol"),
    }
