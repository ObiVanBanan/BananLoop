"""Import the vendored dispatch gate for local checks or the installed CLI."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


def _gate_module():
    try:
        from bananloop import dispatch_gate
        return dispatch_gate
    except ImportError:
        # Unit tests use the isolated selector package source while the main
        # checkout's editable BananLoop package is a different version.
        path = Path(__file__).parent / "docker_context/bananloop/src/bananloop/dispatch_gate.py"
        spec = importlib.util.spec_from_file_location("_selector_dispatch_gate", path)
        if spec is None or spec.loader is None:
            raise RuntimeError("selector dispatch gate source is unavailable")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module


_gate = _gate_module()
PreflightError = _gate.PreflightError
validate_pins = _gate.validate_pins
validate_attestation = _gate.validate_attestation
validate_runtime = _gate.validate_runtime
dispatch_after_preflight = _gate.dispatch_after_preflight
campaign_preflight_main = _gate.campaign_preflight_main
launch_container = _gate.launch_container


if __name__ == "__main__":
    raise SystemExit(campaign_preflight_main())
