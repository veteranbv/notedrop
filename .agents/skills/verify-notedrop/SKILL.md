---
name: verify-notedrop
description: >-
  Empirical runtime verification skill for the notedrop CLI and file-based
  mailbox. Drives real subprocesses against isolated temporary NOTEDROP_HOME
  and NOTEDROP_STATE_HOME directories, captures JSON proof artifacts, and
  verifies delivery, idempotency, acknowledgement isolation, and restart
  recovery. Use before merging CLI, store, or fs changes.
---

# Verify notedrop

Run the real `notedrop` CLI across independent subprocesses against fresh
temporary directories so you observe actual filesystem publication, blocking
`wait` delivery, `--key` idempotency, per-recipient receipt isolation, and
cold-process recovery. Never drive `~/.notedrop` or `~/.local/state/notedrop`.

## Launch

`notedrop` is a zero-dependency synchronous CLI (Python 3.11+ on macOS or
Linux). No build step, daemon, or background server is required; invoke the
checkout launcher `bin/notedrop` with explicit isolated directories:

```sh
TMP_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/notedrop-manual-XXXXXX")"
mkdir -m 700 "$TMP_ROOT/home" "$TMP_ROOT/state"
export NOTEDROP_HOME="$TMP_ROOT/home"
export NOTEDROP_STATE_HOME="$TMP_ROOT/state"
unset NOTEDROP_SESSION NOTEDROP_ALIAS

python3 bin/notedrop --version
SESSION="$(python3 bin/notedrop new smoke-check 'Isolated runtime check')"
```

Readiness check: `python3 bin/notedrop doctor --json` exits `0` with
`"ok": true` and `"state_outside_home": true`, and `python3 bin/notedrop
whoami --json` confirms both `home` and `state_home` point inside `$TMP_ROOT`.

For scripted runs, `.agents/skills/verify-notedrop/scripts/verify_notedrop.py`
allocates fresh disjoint temporary directories per invocation, strips inherited
`NOTEDROP_*` variables, verifies readiness, drives the mapped features, and
removes the temporary directories on exit.

## Doctor

Run the read-only doctor check before driving features:

```sh
python3 .agents/skills/verify-notedrop/scripts/verify_notedrop.py --feature doctor
```

Pass criteria:
- `bin/notedrop --version` prints `notedrop <version>` and exits `0`.
- `whoami --json` reports `home.source == "NOTEDROP_HOME"` and
  `state_home.source == "NOTEDROP_STATE_HOME"`, both resolving inside the
  run's temporary root and disjoint from `~/.notedrop` and
  `~/.local/state/notedrop`.
- `doctor --json` exits `0` with `"ok": true`, `"state_outside_home": true`,
  and `"issues": []`.

## Drive

Run the complete four-feature empirical verification suite:

```sh
python3 .agents/skills/verify-notedrop/scripts/verify_notedrop.py
```

Run a single mapped feature while iterating:

```sh
python3 .agents/skills/verify-notedrop/scripts/verify_notedrop.py --feature delivery
python3 .agents/skills/verify-notedrop/scripts/verify_notedrop.py --feature idempotency
python3 .agents/skills/verify-notedrop/scripts/verify_notedrop.py --feature acknowledgement
python3 .agents/skills/verify-notedrop/scripts/verify_notedrop.py --feature recovery
```

Feature map index: [features/README.md](features/README.md).

## Evidence

Pass `--evidence-dir PATH` (outside the harness temp root) to persist machine-
readable proof artifacts that survive cleanup:

```sh
EVIDENCE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/notedrop-evidence-XXXXXX")"
python3 .agents/skills/verify-notedrop/scripts/verify_notedrop.py \
  --evidence-dir "$EVIDENCE_DIR"
```

Captured artifacts in `$EVIDENCE_DIR`:
- `summary.json`: overall `ok` boolean, verified feature list, cleanup report
  (`temp_removed: true`, `terminated_child_pids`), and any error detail.
- `doctor.json`: CLI version, `whoami --json`, and `doctor --json` output.
- `delivery.json`, `idempotency.json`, `acknowledgement.json`, `recovery.json`:
  exact CLI argv, exit codes, stdout/stderr transcripts, elapsed durations,
  published message IDs, and on-disk filesystem and receipt assertions.

Every feature exercises real CLI processes and real files on local POSIX
storage without mocking `store` or `fs`. Local execution verifies POSIX
filesystem semantics only; cloud sync provider replication (iCloud Drive,
Dropbox, Syncthing, OneDrive) remains outside this local harness and is
documented separately in `docs/sync.md`.

## Cleanup

`verify_notedrop.py` tears down its own state in a `finally` block regardless
of pass or failure:
- Only child subprocesses spawned by the harness (such as `wait`, started in
  their own session via `start_new_session=True`) are terminated by tracked
  process group ID (`SIGTERM`, then `SIGKILL` after 3s). The harness never
  kills processes by name.
- Only the per-run `temp_root` containing temporary `NOTEDROP_HOME` and
  `NOTEDROP_STATE_HOME` is removed (`shutil.rmtree`).
- Captured artifacts in `--evidence-dir` are verified to reside outside
  `temp_root` and are never deleted by cleanup.
- Pass `--keep-temp` only when inspecting a failure manually, then delete the
  reported `temp_root` path once finished.

For manual Launch sessions:

```sh
rm -rf "$TMP_ROOT"
unset NOTEDROP_HOME NOTEDROP_STATE_HOME NOTEDROP_SESSION NOTEDROP_ALIAS
```

## Helpers

| Script | Purpose | Exact Invocation |
| --- | --- | --- |
| [scripts/verify_notedrop.py](scripts/verify_notedrop.py) | Isolated doctor, feature driver, proof capture, and teardown (stdlib-only, bounded 15s default timeout per subprocess) | `python3 .agents/skills/verify-notedrop/scripts/verify_notedrop.py [--feature {all,doctor,delivery,idempotency,acknowledgement,recovery}] [--evidence-dir PATH] [--python PATH] [--timeout SEC] [--keep-temp]` |

## Maintenance

Keep this skill, its feature map, and `verify_notedrop.py` aligned with CLI
and storage behavior as `notedrop` evolves. Re-run the full verification pass
and review the feature map periodically using the `maintain-verification-skill`
workflow whenever commands, exit codes, or receipt layouts change.
