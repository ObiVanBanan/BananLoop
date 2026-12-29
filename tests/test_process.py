from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

from bananloop.process import ProcessCancelled, ProcessError, process_control, run_process
from bananloop.token_budget import parse_codex_usage


def test_process_error_includes_stdout_and_stderr(tmp_path: Path):
    script = tmp_path / "fail.py"
    script.write_text(
        "import sys\n"
        "print('visible stdout')\n"
        "print('visible stderr', file=sys.stderr)\n"
        "raise SystemExit(7)\n",
        encoding="utf-8",
    )

    with pytest.raises(ProcessError) as excinfo:
        run_process([sys.executable, str(script)], cwd=tmp_path, timeout=5)

    message = str(excinfo.value)
    assert "exit code 7" in message
    assert "visible stdout" in message
    assert "visible stderr" in message
    assert excinfo.value.result is not None
    assert excinfo.value.result.returncode == 7


def test_binary_run_process_preserves_stdin_and_stdout_bytes(tmp_path: Path):
    script = tmp_path / "binary_echo.py"
    script.write_text(
        "import sys\n"
        "sys.stdout.buffer.write(sys.stdin.buffer.read())\n",
        encoding="utf-8",
    )
    payload = b"before\r\nafter\r\n\xff"
    result = run_process(
        [sys.executable, str(script)], cwd=tmp_path, timeout=5,
        input_bytes=payload, binary=True,
    )
    assert result.stdout == payload
    assert result.stderr == b""


@pytest.mark.parametrize("reason", ["timeout", "stop"])
def test_cancellation_stops_child_work(tmp_path: Path, reason):
    ready = tmp_path / "ready"
    escaped = tmp_path / "escaped"
    child = tmp_path / "child.py"
    child.write_text(
        "from pathlib import Path\nimport time\n"
        f"Path({str(ready)!r}).write_text('ready')\n"
        "time.sleep(2)\n"
        f"Path({str(escaped)!r}).write_text('child survived')\n",
        encoding="utf-8",
    )
    parent = tmp_path / "parent.py"
    parent.write_text(
        "import subprocess,sys,time\n"
        f"subprocess.Popen([sys.executable, {str(child)!r}])\n"
        "time.sleep(30)\n", encoding="utf-8",
    )
    control = lambda: "USER_STOPPED" if reason == "stop" and ready.exists() else None
    with process_control(control):
        with pytest.raises(ProcessCancelled if reason == "stop" else ProcessError):
            run_process([sys.executable, str(parent)], cwd=tmp_path,
                        timeout=10 if reason == "stop" else 1)
    assert ready.exists()
    time.sleep(2.1)
    assert not escaped.exists(), "child kept running after its action was cancelled"


def test_timeout_preserves_partial_jsonl_terminal_usage_receipt(tmp_path: Path):
    script = tmp_path / "receipt_then_stall.py"
    script.write_text(
        "import json,time\n"
        "print(json.dumps({'type':'turn.completed','usage':{"
        "'input_tokens':17,'output_tokens':5,'cached_input_tokens':9}}),flush=True)\n"
        "time.sleep(10)\n",
        encoding="utf-8",
    )

    with pytest.raises(ProcessError, match="process timed out") as excinfo:
        run_process([sys.executable, str(script)], cwd=tmp_path, timeout=0.3)

    assert excinfo.value.result is not None
    assert parse_codex_usage(excinfo.value.result.stdout) == {
        "input_tokens": 17,
        "output_tokens": 5,
        "cached_input_tokens": 9,
    }


def test_timeout_without_terminal_receipt_remains_usage_unknown(tmp_path: Path):
    script = tmp_path / "incomplete_turn_then_stall.py"
    script.write_text(
        "import time\nprint('{\"type\":\"turn.started\"}',flush=True)\n"
        "time.sleep(10)\n",
        encoding="utf-8",
    )

    with pytest.raises(ProcessError, match="process timed out") as excinfo:
        run_process([sys.executable, str(script)], cwd=tmp_path, timeout=0.3)

    assert excinfo.value.result is not None
    assert parse_codex_usage(excinfo.value.result.stdout) is None
