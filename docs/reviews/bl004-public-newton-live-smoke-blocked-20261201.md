# BL-004 public Newton DEV live smoke: blocked

**Result: not launched.** The requested 300–600 second genuine public DEV
integration smoke could not safely start on this host. No provider, evaluator,
Harbor arm, or queue dispatch was invoked, and there is no live outcome to
claim for Champion durability, lease fencing, UNKNOWN handling, deadline, or
recovery.

## Source and preflight evidence

- Requested clean HEAD: `852bb9e03a3f3690984cc492ff7b4651f66ce9bf`.
- Initial `git status --short --branch`: clean worktree on
  `codex/live-e2e-bl049-diagnostics` (branch ahead 8); only this report was
  added afterward.
- Recorded at `2026-12-01T10:02:33+05:00` on Linux x86_64.
- `systemctl --user is-system-running` returned `running`.
- `systemctl --user show user@1000.service -p Delegate -p ControlGroup`
  returned `Delegate=no` and an empty `ControlGroup`.
- `/proc/self/cgroup` places this process in
  `/user.slice/user-1000.slice/user@1000.service/orca_ptys_orca_daemon_857bddec_95ab_456b_b0a4_8e194bc9429e.slice/orca_pty_orca_daemon_857bddec_95ab_456b_b0a4_8e194bc9429e_67.scope`.
- `/sys/fs/cgroup` is cgroup v2, mounted read-write, and `systemctl --user
  show -p Version` reports systemd `261.3-1-manjaro`. These facts do not
  establish a delegated writable service subtree; `Delegate=no` explicitly
  fails the required delegation check.

The BL-004 contract requires a validated delegated cgroup v2 root and a
systemd-managed per-fence reaper; managed process launch fails closed without
that OS boundary. I did not change manager settings or bypass the protection.

## Run disposition

No live command, runtime configuration, output directory, or run log was
created. In particular, there are no timestamps or outcomes for live model or
evaluator calls because no calls occurred. Rerun only on a host where the user
service manager provides a validated delegated cgroup v2 subtree with the
required controls. Then use a fresh pinned public Newton DEV fixture and a
single bounded launch with no automatic retry and no HOLDOUT.
