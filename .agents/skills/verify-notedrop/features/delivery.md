# Feature: Delivery

## Sub-features

- Blocking zero-token listening with `notedrop wait --timeout 10 --interval 0.05 --settle 0.05 --json`.
- Independent sender publication with `notedrop send <peer> <body> --kind question --subject ... --meta ... --json`.
- Cross-process inspection of the published message via `notedrop show <id> --json` and `notedrop inbox --json`.
- Verification that `wait`, `show`, and `inbox` never create local read receipts.

## How to get to it (user POV)

1. Create an isolated session with `notedrop new <slug> <goal>`.
2. Start a recipient process running `notedrop --session <session> --as bob wait --timeout 10 --interval 0.05 --settle 0.05 --json`.
3. From a second process, send a message with `notedrop --session <session> --as alice send bob '...' --kind question --subject '...' --meta stage=delivery --json`.
4. Confirm `wait` exits `0` with the exact JSON record on stdout.
5. Run `notedrop --session <session> show <id> --json` and `notedrop --session <session> --as bob inbox --json` to confirm identical content and unread status.

## Driving it with verify_notedrop.py

```sh
python3 .agents/skills/verify-notedrop/scripts/verify_notedrop.py --feature delivery
```

The harness spawns `bob`'s `wait` process in its own process group, waits until
`<NOTEDROP_STATE_HOME>/<root_id>/<session>/.claims/bob` appears (confirming
the listener is armed), invokes `alice`'s `send` subprocess, asserts exact
record equality across `send`, `wait`, `show`, and `inbox`, verifies
`<NOTEDROP_HOME>/sessions/<session>/messages/<id>.json` exists, and confirms
`bob` has zero receipt files.

## Gotchas

- Do not assume `wait` is listening the instant `Popen` returns; polling for
  the `.claims/<alias>` directory avoids a race where `send` completes before
  `wait` takes its initial baseline scan.
- Two local `wait` processes with the same `--as` alias and `NOTEDROP_STATE_HOME`
  collide on `.claims/<alias>` and the second exits `2`.
- `wait` uses a non-zero `--settle` window to coalesce bursts; keep `--settle`
  small (such as `0.05`) in automated runs so delivery stays fast without
  disabling settling.
