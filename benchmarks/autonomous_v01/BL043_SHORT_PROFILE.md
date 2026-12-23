# BL-043 short series profile and daily budget API

The legacy production-series profile remains 3600 seconds per arm. The
separate BL-043 profile identifier is `BL-043-12x2-600s-v1`; its two arms each
receive a 600-second deadline measured from that arm's own start. Only a
manifest that pins this profile may use the short deadline.

## Offline daily budget API

The durable SQLite ledger is available for offline orchestration integration.
Use the shared path resolver, never a ledger under a per-run result root. Set
`BANANLOOP_BL043_DAILY_LEDGER` to override the default
`~/.local/state/bananloop/bl043/daily-budget.sqlite3` path:

```python
from pathlib import Path
from benchmarks.autonomous_v01.daily_budget import DailyBudgetLedger, resolve_daily_ledger_path

ledger = DailyBudgetLedger(resolve_daily_ledger_path())
try:
    ledger.charge("prep:2026-12-23:trial-1", 180, category="preparation")
    reservation = ledger.reserve_pair(
        "trial-1", profile_id="BL-043-12x2-600s-v1"
    )
    if not reservation["created"]:
        raise RuntimeError("pair was already reserved; do not start it again")
    # Dispatch both arms as a pair, each with a fresh 600-second deadline.
    # Charge scoring and cleanup with unique stable IDs when they complete.
    print(ledger.snapshot())
finally:
    ledger.close()
```

The reservation charges 1200 arm seconds plus the requested per-pair overhead
reserve atomically before either arm launches. Production integration charges
measured pre-dispatch preparation and reserves another 360 seconds for scoring
and cleanup. It refuses to start if that reserve
does not fit before local midnight or within the daily 5400-second limit.
Preparation, scoring and other completed work are charged using stable unique
IDs. Repeating an operation ID is idempotent. Do not retry a consumed/UNKNOWN
pair on a later day: the original durable reservation remains in the ledger,
and the repeated call returns `created=False`.
New work on a later Yekaterinburg calendar day uses that day's remaining budget.
Clock rollback fails closed. The production batch path uses this ledger before
consuming the one-use handoff/authorization and before either arm starts.

## Profile CLI

Use the same profile for preparation and preflight:

```sh
python -m benchmarks.autonomous_v01.runner prepare --execution-profile BL-043-12x2-600s-v1 \
  --catalogue benchmarks/autonomous_v01/task-catalogue.json --out manifest.json \
  --seed 43 --model gpt-6-luna --reasoning medium --codex-version "$CODEX_VERSION"
python -m benchmarks.autonomous_v01.runner preflight --execution-profile BL-043-12x2-600s-v1 \
  --catalogue benchmarks/autonomous_v01/task-catalogue.json --out preflight.json
```

Omitting `--execution-profile` preserves the legacy 3600-second behavior.
Short-profile manifests carry a separate profile ID and digest.

Offline API verification:

```sh
uv run --with pytest python -m pytest -q tests/test_autonomous_v01_daily_budget.py
```

### CARPS diagnostic pair

The diagnostic path reserves 1,980 seconds atomically before launching Direct.
This covers two 600-second arms, two 360-second frozen scoring subprocess
windows and 60 seconds of cleanup. Preparation and excess overhead are charged
separately. The reservation must still fit before local midnight at launch.
The production series scores after global freeze and has a separate schedule.
