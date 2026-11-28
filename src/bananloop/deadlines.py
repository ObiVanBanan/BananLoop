"""Campaign deadline helpers with inherited monotonic watchdog support."""
from __future__ import annotations

import math
import os
import time


def remaining_seconds(deadline_epoch: float) -> int:
    """Return whole seconds until an epoch deadline, preferring the parent's monotonic clock."""
    inherited_epoch = os.environ.get("BANANLOOP_ARM_DEADLINE_EPOCH")
    inherited_monotonic = os.environ.get("BANANLOOP_ARM_DEADLINE_MONOTONIC")
    try:
        epoch_value = float(deadline_epoch)
        if inherited_epoch is not None and inherited_monotonic is not None:
            parent_epoch = float(inherited_epoch)
            parent_monotonic = float(inherited_monotonic)
            if (math.isfinite(parent_epoch) and math.isfinite(parent_monotonic)
                    and math.isclose(parent_epoch, epoch_value, rel_tol=0.0, abs_tol=1e-6)):
                return int(parent_monotonic - time.monotonic())
        return int(epoch_value - time.time())
    except (TypeError, ValueError, OverflowError):
        return 0


def deadline_reached(deadline_epoch: float) -> bool:
    return remaining_seconds(deadline_epoch) < 1
