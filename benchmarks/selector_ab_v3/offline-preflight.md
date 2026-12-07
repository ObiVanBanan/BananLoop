# BL-006 replacement offline preflight

Status: **BLOCKED BEFORE LIVE EXECUTION**. This is an offline readiness artifact, not a run receipt, historical replay, benchmark result, or completion claim.

## Frozen intent and pins available

- Candidate source revision: `59056c8a4471a09e0eeb1b90f2962f2b5d6e45ca`.
- Public task input SHA-256 values: `TASK.md` `03d5b78aac838ddcef46428817dabdc5e1fa23029f8f34cefbd7eb4bada008d7`; `README.md` `f685ec24af2742b45e989453ce76c99cf88484de665ddae910aab32e008c4b5c`; `evaluator.py` `8311cb1a34196e3b97282f5bfea3b1a63a93d2a482591bc610f1c03b447030eb`; `matcher.py` `9483c9a49f983c94d273d2f71b663c1a84d54d3fd574b8da44de1c86aed2800d`.
- Replacement portfolio file SHA-256: `5a0f4a020d835520c613d15c2491271240c39cc8b7d2062f25ccf4923edc2be2`.
- Approved model alias: `gpt-6-luna`; immutable provider revision unavailable and owner accepted this limitation. It must remain disclosed; this does not establish a provider request count or token usage.
- Pulled runtime base: `node@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb` (Debian 12 Bookworm, amd64). This is only the base image, not a finalized experiment image.
- Intended design envelope, if admitted: two identical five-pair runs, 10 campaigns/run, maximum 15 application-level Codex invocations and 20 trial evaluator calls/run; aggregate 30 invocations, 40 evaluator calls, 7,200 seconds, $0 separately billed API cost. Internal provider requests and subscription tokens remain unknown unless Codex exposes them. No diagnostic/model call is authorized by this envelope.

No complete frozen manifest or final runtime image was created because the sandbox gate below failed. Therefore the image pin and budget above are preparatory pins, not proof that the entire runtime was frozen.

## Zero-dispatch admission tests

Command:

```text
/home/sonik/orca/workspaces/BananLoop/bl046-offline-resume-followup/.venv/bin/python -m pytest -q tests/test_selector_ab_v3_admission.py
```

Result: **15 passed**. One synthetic valid case reached only an injected fake dispatcher; 14 pin-substitution cases (manifest digest, source SHA/dirty tree, task/evaluator/portfolio/profile, image/Python/Codex versions, model, slot, nonempty state, and missing source pin) raised `AdmissionError` with zero fake-dispatch calls. These unit tests are not model/provider execution evidence and do not replace a real frozen manifest.

## Reproducible sandbox blocker

Base-image identity: `node@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb`; `Seccomp: 2` inside an ordinary container. Host reports `kernel.unprivileged_userns_clone=1` and `user.max_user_namespaces=127470`.

1. With Docker's built-in default seccomp profile, the offline command
   `docker run --rm --user 1000:1000 node@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb unshare -Ur true`
   returned `unshare: unshare failed: Operation not permitted`.
2. The exact Moby v29.8.2 default profile was fetched from `moby/moby/docker-v29.8.2/vendor/github.com/moby/profiles/seccomp/default.json` (SHA-256 `536529b665dd0972c37bfb569f5d4ac8a53592e7b00752bc39ff063ca9864c74`). Adding only an unconditional `unshare` allow rule produced profile SHA-256 `0633dd74043919a7c6e6ced843e74ca967a44de5c43846a972724d2e40e39096`; `unshare -Ur true` then exited 0.
3. Built an isolated test image from the pinned base with Bubblewrap 0.8.0 and util-linux, no project code, task fixture, auth, or credentials. Under default seccomp, offline `bwrap --ro-bind / / --dev /dev --proc /proc --tmpfs /tmp --unshare-all /bin/true` returned `No permissions to create new namespace`.
4. A temporary profile based on the same Moby default, with only `unshare`, `clone`, `mount`, `umount2`, and `pivot_root` allowed (SHA-256 `7147c3a4518567e83a5d57053cb7aa1adf77bfbaf3b2e959dd32d0efb548b960`), advanced Bubblewrap further but failed at `Can't mount proc on /newroot/proc: Operation not permitted`.
5. Repeating the same offline Bubblewrap probe with `seccomp=unconfined`, with no model, no network, non-privileged container, and no credentials, still failed to mount `/proc` with `Operation not permitted`.

Thus default seccomp alone is not the full blocker: allowing namespace syscalls does not make the nested Bubblewrap filesystem sandbox work on this host. `seccomp=unconfined` also did not resolve the mount failure. A different supported Linux runtime/host configuration is needed before model calls; weakening or bypassing the sandbox would not provide equivalent isolation. No Codex model call, evaluator trial, or campaign was started.

## Consultation and boundary

The existing ChatGPT consultation is [План приёмки BL-046](https://chatgpt.com/c/6b167648-c434-83eb-a7c0-e0157ce72913). Its latest advice was to diagnose the failure offline, prefer a supported Linux environment, and require explicit owner acceptance for an unconfined profile; it also states that an unconfined run must not be described as equivalent to default seccomp. This environment could not complete the Bubblewrap sandbox even in the no-network, no-credentials unconfined probe, so changing only the seccomp profile would not unblock the requested two runs.

## Next concrete options

1. Run the exact frozen manifest and image on a supported Linux host where the tested Codex workspace-write/Bubblewrap sandbox works with a documented security profile; then preserve both run receipts.
2. Have the runtime/security owner provide an approved, testable nested-sandbox configuration for this host and re-run all offline gates before any model dispatch.

Do not treat this preflight, the prior v2 work, or the portfolio as a historical replay of the missing selector; no historical replay claim is made here.
