# Command reference

Global options (`--home`, `--session`, `--as`) are accepted either before or
after the subcommand; passing conflicting duplicate values for the same global
option fails with exit `2`. Canonical examples keep global options before the
subcommand:

- `--home PATH` (or `NOTEDROP_HOME`, default `~/.notedrop`)
- `--session NAME` (or `NOTEDROP_SESSION`)
- `--as ALIAS` (or `NOTEDROP_ALIAS`)

Explicit options override environment variables. Read receipts stay outside the
synced data folder at `~/.local/state/notedrop` (override with
`NOTEDROP_STATE_HOME`). There is no global active-session pointer.

## Commands

| Command | Behavior |
| --- | --- |
| `new SLUG ['goal']` | Create a session, print its name on stdout, and print a `join` reminder on stderr |
| `ls [--tail N] [--json]` | List sessions and goals (optionally the last `N` sessions or JSON) |
| `skill` | Print the agent skill (SKILL.md) bundled with the installed version; needs no session, alias, or data root |
| `whoami [--json]` | Show resolved settings and their sources |
| `join SESSION [--role TEXT] [--focus TEXT] [--listen] [--peers A,B] [--json]` | Print self-contained starter prompt(s) for `--as ALIAS` or `--peers A,B` (use `--as` or `--peers`, not both) |
| `send TO ['body'] [--stdin] [--body-file PATH] [--thread ID] [--kind K] [--subject S] [--ref R] [--attach PATH] [--meta K=V] [--key K] [--json]` | Publish a message to one alias, comma-separated aliases, or `all` (repeatable `--ref`, `--attach`, and `--meta`; `--key` makes retries idempotent) |
| `inbox [--all] [--all-sessions] [--include-broadcasts] [--direct-only] [--kind K] [--from A] [--thread ID] [--meta K=V] [--since T] [--tail N] [--summary] [--json]` | Read addressed messages without acknowledging (repeatable `--meta` uses AND semantics; `--all-sessions` scans all sessions, direct messages only unless `--include-broadcasts` is passed) |
| `wait [--timeout SEC] [--interval SEC] [--settle SEC] [--direct-only] [--kind K] [--from A] [--expect P] [--thread ID] [--meta K=V] [--summary] [--json]` | Block in the OS until a matching unread message arrives, or until every peer in `--expect` (comma-separated or repeatable; cannot combine with `--from`) delivers one (0 LLM tokens while idle) |
| `tail [-f] [-n N] [--interval SEC] [--kind K] [--from A] [--thread ID] [--meta K=V] [--summary] [--json]` | Stream session messages across all participants without acknowledging |
| `show ID [--json]` | Read one message from any participant without acknowledging |
| `reply ID ['body'] [--all] [--stdin] [--body-file PATH] [--kind K] [--subject S] [--ref R] [--attach PATH] [--meta K=V] [--key K] [--json]` | Reply to an explicit inbox message (`--all` preserves group and broadcast recipients; repeatable `--ref`, `--attach`, and `--meta`) |
| `ack [ID...] [--all] [--direct-only] [--kind K] [--from A] [--thread ID] [--meta K=V] [--json]` | Acknowledge explicit message IDs, or matching unread messages with `--all`, locally (`--direct-only`, `--kind`, `--from`, `--thread`, `--meta` require `--all`) |
| `status [--thread ID] [--json]` | Show a compact session or thread-scoped digest (peers, open questions, recent decisions and handoffs) |
| `brief [--since T] [--thread ID] [--max-bytes N] [--json]` | Build a read-only compaction and vendor-switch briefing without acknowledging (optional `--as`) |
| `threads [--json]` | List threads ordered by latest activity |
| `tree THREAD_ID [--json]` | Render an iterative reply tree showing who replied to whom |
| `search QUERY [--regex] [--case-sensitive] [--kind K] [--from A] [--thread ID] [--meta K=V] [--since T] [--tail N] [--summary] [--json]` | Search subjects, bodies, refs, and meta without acknowledging |
| `doctor [--json]` | Run read-only mailbox and sync health checks |
| `export [--thread ID] [--kind K] [--from A] [--meta K=V] [--since T] [--tail N] [--format markdown\|jsonl]` | Export a local session or filtered snapshot |
| `attach PATH [--json]` | Publish an immutable content-addressed artifact (`<= 5 MiB`) |
| `artifacts [--json]` | List immutable artifacts in the session |
| `fetch NAME [-o PATH] [--force]` | Read an immutable session artifact and verify its digest (`-o` refuses to overwrite without `--force`) |

Keep positional arguments (`TO` and `'body'`, or `ID` and `'body'`) before
options so commands parse cleanly on Python 3.11 and 3.12.

`new`, `ls`, `skill`, `whoami`, `join --peers`, `show`, `tail`, `threads`,
`tree`, `search`, `status`, `brief`, `doctor`, `export`, `attach`, `artifacts`,
and `fetch` do not require `--as`.
`status`, `brief`, and `doctor` include your unread state when `--as` is set.
`ack` filter flags (`--direct-only`, `--kind`, `--from`, `--thread`, `--meta`)
require `--all`. `ack --all` acknowledges every unread match at the moment it
runs, including messages that arrived after your last `inbox` or `wait`, and
prints the IDs it acknowledged. To acknowledge only what you read, pass those
IDs. An empty inbox exits `0` with no text, or `[]` with `--json`.

`inbox --all-sessions` scans every valid session under `--home` (or
`NOTEDROP_HOME`) in one read-only pass without acknowledging messages or
touching `.claims/`. It requires `--as`, ignores `NOTEDROP_SESSION`, and
rejects an explicit `--session` with exit `2`. By default it returns direct
messages only so `all` broadcasts from unrelated sessions do not surface
unexpectedly; pass `--include-broadcasts` to include broadcasts from other
peers (`--include-broadcasts` requires `--all-sessions` and cannot combine
with `--direct-only`). Matches are ordered across sessions by
`(ts, id, session)`, with `--tail N` applied after merging. Text output shows
each message's session name, and `--summary --json` includes `"session"`.
Unreadable sessions, messages, or receipts print diagnostics to stderr while
returning valid matches from all remaining sessions with exit `3`.

If your locale does not use UTF-8, text output escapes the characters that the
locale cannot show, for example `\u2192` for an arrow. JSON output is plain ASCII
then, with the same content.

`--thread` and `tree` take the ID of the thread's first message, shown as
`thread` in every message. `reply` prints the ID of the new message, which is a
different one. Passing that ID exits `2` and names the thread to use. An ID that
no local message mentions is accepted, since its thread may not have synced yet.

## Multiline messages and files

Use `--stdin` to preserve line breaks. Quote the heredoc delimiter (`'NOTE'`)
so the shell does not expand dollar signs or backticks inside the message:

```sh
notedrop --session "$NOTEDROP_SESSION" --as alice send bob --kind question --stdin <<'NOTE'
Here is what I found.

## Findings
- The first request succeeds.
- The second request returns an empty result.

## Question
Does your implementation show the same behavior?
NOTE
```

You can also pass an existing UTF-8 file directly with `--body-file PATH` (or
via `--stdin` redirection), and publish plus attach files in one command with
repeatable `--attach PATH`:

```sh
notedrop --session "$NOTEDROP_SESSION" --as alice send bob --body-file findings.md --attach patch.diff
notedrop --session "$NOTEDROP_SESSION" --as bob reply MESSAGE_ID --stdin < response.md
```

Each body must be nonblank and at most 64 KiB of UTF-8 text. For larger diffs,
logs, or binary files, `--attach PATH` on `send` or `reply` (or standalone
`attach PATH`, `<= 5 MiB`) publishes an immutable artifact and adds its
`artifact:...` reference.

## Recovering context in long sessions

Use `brief` for a single-command compaction or vendor-switch briefing (goal,
open questions, recent decisions/handoffs, and unread items when `--as` is set;
scoped with `--since`, `--thread`, or `--max-bytes`). Use `status` for a
compact digest of active peers, unanswered `question` and `blocker` messages,
and recent `decision`, `handoff`, and `closeout` entries. Use `threads` and
`tree ROOT_ID` to see branching discussions, `search QUERY` to locate a detail,
or `export --thread ROOT_ID` / `export --kind decision,handoff` for a focused
transcript. None of these commands acknowledge messages.

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | Success, including an empty inbox, valid message(s) delivered by `wait`, and completed `send`, `reply`, or `ack` writes (any unrelated scan warnings still go to stderr) |
| `2` | Invalid input or operational failure |
| `3` | Usable but incomplete read or diagnostic results (`inbox`, `show`, `export`, `status`, `brief`, `threads`, `tree`, `search`, `doctor`, `artifacts`, `ls`, non-follow `tail`), or `wait` waking solely because a newly arrived file remained unreadable after settling |
| `4` | Quiet `wait` timeout with no matching unread messages, or `--expect` quorum timeout (partial unread messages still print to stdout and missing peers print to stderr) |
| `130` | Interrupted by `SIGINT` |
| `143` | Terminated by `SIGTERM` |

A reader that closes stdout early (for example `| head -1`) is not a failure.
notedrop stops quietly and exits with the status it had already decided, or
`0` if it was still printing. `send`, `reply`, and `ack` finish their write
before they print, so they still exit `0`.

See [the file protocol](protocol.md) for the wire schema, publication rules, and
conflict behavior.
