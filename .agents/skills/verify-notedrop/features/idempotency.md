# Feature: Idempotency

## Sub-features

- Deterministic message ID publication via `send --key <token>`.
- Safe identical retry returning exit `0` and the exact original message record
  without mutating or duplicating files in `messages/`.
- Conflicting reuse of the same `--key` with different payload failing closed
  with exit `2`, empty stdout, and a clear diagnostic on stderr.
- Recipient inbox observing exactly one logical delivery.

## How to get to it (user POV)

1. Create an isolated session with `notedrop new <slug> <goal>`.
2. Publish a keyed message:
   `notedrop --session <session> --as alice send bob '...' --kind handoff --subject '...' --meta attempt=logical-1 --key wave2-idempotent-key --json`.
3. Re-run the exact same command and verify exit `0` with identical `id` and `ts`.
4. Re-run with the same `--key` and a different body; verify exit `2` with no
   stdout and an error mentioning that the key was already used for a different
   message.
5. Inspect `notedrop --session <session> --as bob inbox --json` and verify one
   message appears.

## Driving it with verify_notedrop.py

```sh
python3 .agents/skills/verify-notedrop/scripts/verify_notedrop.py --feature idempotency
```

The harness snapshots `(inode, sha256)` for every `.json` file under
`messages/` after the first send, confirms an identical retry leaves the
record and directory snapshot identical, confirms a conflicting retry exits `2`
with empty stdout and unchanged `messages/`, and confirms `bob`'s inbox
contains exactly one logical message.

## Gotchas

- `--key` is scoped to `(session, sender, key)`. A different sender alias
  reusing the same `--key` string derives a distinct deterministic ID.
- Any semantic field difference (`to`, `thread`, `in_reply_to`, `kind`,
  `subject`, `refs`, `meta`, or `body`) counts as a conflict and exits `2`.
- Published files are immutable: even when an identical retry succeeds, the
  original file inode, bytes, and timestamp remain untouched.
