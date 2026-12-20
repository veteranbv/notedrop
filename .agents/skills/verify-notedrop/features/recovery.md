# Feature: Recovery

## Sub-features

- Exact unread and acknowledged state preservation across fresh restarted CLI
  processes with zero in-memory state.
- Consistent read-only recovery views across `inbox`, `inbox --all`, `status`,
  `brief`, and `doctor`.
- Clean teardown of temporary `NOTEDROP_HOME` and `NOTEDROP_STATE_HOME`
  directories while preserving captured external evidence artifacts.

## How to get to it (user POV)

1. Create an isolated session and send two messages from `alice` to `bob`
   (`msg1` and `msg2`).
2. Acknowledge only `msg1` as `bob` (`notedrop --session <session> --as bob ack <msg1>`).
3. In fresh CLI processes pointing at the same `NOTEDROP_HOME` and
   `NOTEDROP_STATE_HOME`:
   - `notedrop --session <session> --as bob inbox --json` shows only `msg2`.
   - `notedrop --session <session> --as bob inbox --all --json` shows both `msg1` and `msg2`.
   - `notedrop --session <session> --as bob status --json` reports `message_count == 2` and `unread_count == 1`.
   - `notedrop --session <session> --as bob brief --json` reports `unread_count == 1` with `msg2` in `unread`.
   - `notedrop --session <session> --as bob doctor --json` reports `ok == true`, `unread_count == 1`, `tmp_files == []`, and `issues == []`.
4. Remove the temporary mailbox and state directories once verification ends.

## Driving it with verify_notedrop.py

```sh
python3 .agents/skills/verify-notedrop/scripts/verify_notedrop.py --feature recovery
```

The harness executes every command in an independent subprocess with a clean
environment containing only the isolated temp roots, asserts exact unread and
acknowledged agreement across all five recovery commands, and confirms clean
teardown in `summary.json` (`cleanup.temp_removed: true`) without touching
external `--evidence-dir` artifacts.

## Gotchas

- Passing `--as` is optional for `status`, `brief`, and `doctor`; omitting
  `--as` causes `unread_count` to be `null` (or omitted in `doctor`), so
  always supply `--as <alias>` when verifying unread recovery counts.
- Leftover `.tmp` files in `sessions/<session>/` or `messages/` show up in
  `doctor --json` under `tmp_files`; clean runs must report `tmp_files == []`.
- If `--evidence-dir` is placed inside the temporary directory, cleanup would
  conflict with proof preservation, so `verify_notedrop.py` rejects overlapping
  evidence directories with exit `2`.
