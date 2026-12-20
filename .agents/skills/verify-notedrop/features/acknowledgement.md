# Feature: Acknowledgement

## Sub-features

- Explicit local acknowledgement via `notedrop ack <id> --json`.
- Recipient isolation: acknowledging as `bob` removes `<id>` from `bob`'s
  unread `inbox` while keeping it visible in `bob`'s `inbox --all` and leaving
  peer `carol`'s unread `inbox` untouched.
- Storage boundary isolation: receipts live as 0-byte regular files under
  `<NOTEDROP_STATE_HOME>/<root_id>/<session>/<alias>/<id>` and never appear
  under `NOTEDROP_HOME`.

## How to get to it (user POV)

1. Create an isolated session and send a multi-recipient message:
   `notedrop --session <session> --as alice send bob,carol '...' --kind decision --json`.
2. Confirm both `bob` and `carol` list the message in `inbox --json`.
3. Run `notedrop --session <session> --as bob ack <id> --json`.
4. Confirm `bob`'s `inbox --json` is now empty while `bob`'s
   `inbox --all --json` still returns the message.
5. Confirm `carol`'s `inbox --json` still returns the message as unread.

## Driving it with verify_notedrop.py

```sh
python3 .agents/skills/verify-notedrop/scripts/verify_notedrop.py --feature acknowledgement
```

The harness verifies pre-ack unread visibility for both `bob` and `carol`,
acknowledges as `bob`, checks post-ack `inbox` and `inbox --all` for `bob` and
`inbox` for `carol`, asserts `bob`'s 0-byte non-symlink receipt file exists in
`NOTEDROP_STATE_HOME`, asserts `carol` has no receipts, and asserts zero
receipt files leaked into `NOTEDROP_HOME`.

## Gotchas

- `ack` rejects message IDs that are not addressed to the acknowledging alias
  (exit `2`); test peer isolation with a multi-recipient (`bob,carol`) or
  broadcast (`all`) message.
- Changing `NOTEDROP_HOME` (even via a different canonical path) changes
  `<root_id>` (SHA-256 of resolved `NOTEDROP_HOME`), creating a distinct local
  receipt namespace.
- `NOTEDROP_STATE_HOME` cannot overlap `NOTEDROP_HOME`; overlapping paths fail
  with exit `2`.
