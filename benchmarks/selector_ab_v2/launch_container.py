"""Host-side, digest-selected launcher for the selector campaign container."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from benchmarks.selector_ab_v2.preflight import PreflightError, launch_container


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--image", required=True, help="local Docker image reference to inspect")
    parser.add_argument("--seed", required=True, type=int)
    parser.add_argument("--arm", required=True, choices=("llm", "deterministic"))
    parser.add_argument("--ordinal", required=True, type=int, choices=(1, 2))
    args = parser.parse_args(argv)
    try:
        return launch_container(
            Path(args.manifest), args.image,
            seed=args.seed, arm=args.arm, ordinal=args.ordinal,
        )
    except PreflightError as exc:
        print(f"PREFLIGHT_BLOCKED: {exc}", file=sys.stderr)
        return 78


if __name__ == "__main__":
    raise SystemExit(main())
