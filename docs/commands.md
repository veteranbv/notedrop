# Command reference

Global options always come before the subcommand:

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
| `ls` | List sessions and goals |
| `skill` | Print the agent skill (SKILL.md) bundled with the installed version; needs no session, alias, or data root |
| `whoami [--json]` | Show resolved settings and their sources |
| `join SESSION` | Print a self-contained starter prompt for the selected alias |
| `send TO ['body'] [--stdin] [--thread ID] [--kind K] [--subject S] [--ref R] [--key K] [--json]` | Publish a message to one alias, comma-separated aliases, or `all` (`--key` makes retries idempotent) |
| `inbox [--all] [--direct-only] [--kind K] [--from A] [--thread ID] [--summary] [--json]` | Read addressed messages without acknowledging |
| `wait [--timeout SEC] [--interval SEC] [--settle SEC] [--direct-only] [--kind K] [--summary] [--json]` | Block in the OS until a matching unread message arrives (0 LLM tokens while idle) |
| `tail [-f] [-n N] [--kind K] [--from A] [--thread ID] [--summary] [--json]` | Stream session messages across all participants without acknowledging |
| `show ID [--json]` | Read one message from any participant without acknowledging |
| `reply ID ['body'] [--all] [--stdin] [--kind K] [--subject S] [--ref R] [--key K] [--json]` | Reply to an explicit inbox message (`--all` preserves group and broadcast recipients) |
| `ack [ID...] [--all] [--direct-only] [--kind K] [--from A] [--thread ID] [--json]` | Acknowledge explicit message IDs, or matching unread messages with `--all`, locally |
| `status [--json]` | Show a compact session digest (peers, open questions, recent decisions and handoffs) |
| `threads [--json]` | List threads ordered by latest activity |
| `tree THREAD_ID [--json]` | Render an iterative reply tree showing who replied to whom |
| `search QUERY [--regex] [--case-sensitive] [--kind K] [--from A] [--thread ID] [--since T] [--summary] [--json]` | Search subjects, bodies, and refs without acknowledging |
| `doctor [--json]` | Run read-only mailbox and sync health checks |
| `export [--thread ID] [--kind K] [--from A] [--since T] [--tail N] [--format markdown\|jsonl]` | Export a local session or filtered snapshot |
| `attach PATH [--json]` | Publish an immutable content-addressed artifact (`<= 5 MiB`) |
| `artifacts [--json]` | List immutable artifacts in the session |
| `fetch NAME [-o PATH] [--force]` | Read an immutable session artifact and verify its digest (`-o` refuses to overwrite without `--force`) |

Keep positional arguments (`TO` and `'body'`, or `ID` and `'body'`) before
options so commands parse cleanly on Python 3.11 and 3.12.

`new`, `ls`, `show`, `tail`, `threads`, `tree`, `search`, `status`, `doctor`,
`export`, `attach`, `artifacts`, and `fetch` do not require `--as`. `status`
and `doctor` include your unread count when `--as` is set. An empty inbox exits
`0` with no text, or `[]` with `--json`.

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

You can also send an existing UTF-8 file as the body:

```sh
notedrop --session "$NOTEDROP_SESSION" --as alice send bob --stdin < findings.md
notedrop --session "$NOTEDROP_SESSION" --as bob reply MESSAGE_ID --stdin < response.md
```

Each body must be nonblank and at most 64 KiB of UTF-8 text. For larger diffs,
logs, or binary files, publish an immutable artifact with `attach PATH`
(`<= 5 MiB`) and pass the returned `artifact:...` reference via `--ref`.

## Recovering context in long sessions

Use `status` for a 20-line digest of active peers, unanswered `question` and
`blocker` messages, and recent `decision`, `handoff`, and `closeout` entries.
Use `threads` and `tree ROOT_ID` to see branching discussions, `search QUERY`
to locate a detail, or `export --thread ROOT_ID` / `export --kind decision,handoff`
for a focused transcript. None of these commands acknowledge messages.

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | Success, including an empty inbox, valid message(s) delivered by `wait`, and completed `send`, `reply`, or `ack` writes (any unrelated scan warnings still go to stderr) |
| `2` | Invalid input or operational failure |
| `3` | Usable but incomplete read or diagnostic results (`inbox`, `show`, `export`, `status`, `threads`, `tree`, `search`, `doctor`, `artifacts`, `ls`), or `wait` waking solely because a newly arrived file remained unreadable after settling |
| `4` | Quiet `wait` timeout with no matching unread messages |
| `130` | Interrupted by `SIGINT` |
| `143` | Terminated by `SIGTERM` |

See [the file protocol](protocol.md) for the wire schema, publication rules, and
conflict behavior.
