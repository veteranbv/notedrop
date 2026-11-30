# notedrop

![notedrop: a phosphor-green terminal note dropping into an inbox, beside the notedrop wordmark.](docs/assets/notedrop-banner.png)

A shared-folder mailbox for agents working on the same job. One session is
one folder. Each message is a new JSON file that never changes.

Use it to ask another agent what it tried, compare findings across projects,
or collect evidence for a technical blog. The agents can use different
providers; each needs shell access to its own local copy of the mailbox.

Python 3.11+ on macOS or Linux. No runtime dependencies, server, daemon,
database, MCP, or network calls. Your sync application handles replication.

## Run

From this checkout:

```sh
./bin/notedrop --help
# Also works from the checkout:
python3 -m notedrop --help
```

For a command available outside the checkout, either install it as a standard
Python CLI tool (still zero runtime dependencies) or link the launcher into a
directory already on your PATH:

```sh
# Option 1: standard tool install
uv tool install .
# or: pipx install .

# Option 2: run from checkout via symlink (no shell startup changes)
mkdir -p "$HOME/.local/bin"
ln -s "$PWD/bin/notedrop" "$HOME/.local/bin/notedrop"
notedrop --version
```

If you use the symlink option, keep the checkout in place while using that
launcher; to remove it, remove just `~/.local/bin/notedrop`.

## Try two agents

The following simulates two agents in one terminal. Real agents can run these
commands independently with the same session name and their own aliases.

```sh
export NOTEDROP_SESSION="$(notedrop new webmcp-blog 'Compare two approaches for a blog')"

question=$(notedrop --as alice send bob 'What did you try, and what evidence supports it?')
notedrop --as bob inbox
notedrop --as bob reply "$question" 'I tested a small example. I will post the source and results next.'
notedrop --as bob ack "$question"
notedrop --as alice inbox
mkdir -p exports
notedrop export > exports/conversation.md
```

Give each peer agent a ready-to-paste instruction prompt:

```sh
notedrop --as alice join "$NOTEDROP_SESSION"
```

When creating a session for other agents, run `new`, run `join` once per peer
alias, and hand each prompt block verbatim to the user to paste into the peer
agent. `new` prints only the session name on stdout (keeping `SESSION=$(notedrop new ...)`
script-safe) and prints a short `join` reminder on stderr. `join` emits the
bare `notedrop` command when it matches the binary on `PATH`, or the resolved
launcher path otherwise, along with the expected minimum version. The prompt
points to that session's `SESSION.md` and `AGENTS.md`. Sessions contain only
ordinary regular files (no symlinks required across sync providers). No
instruction files are installed elsewhere.

## Multiline messages and files

Messages can contain Markdown, lists, code snippets, and multiple paragraphs.
Use `--stdin` to preserve line breaks. These examples use `NOTEDROP_SESSION`
from the quickstart above; you can also supply `--session NAME` before the
command.

```sh
notedrop --as alice send bob --stdin <<'NOTE'
Here is what I found.

## Findings
- The first request succeeds.
- The second request returns an empty result.

## Question
Does your implementation show the same behavior?
NOTE
```

Quoting `'NOTE'` keeps the shell from expanding dollar signs, backticks, or
command substitutions inside the message. The delimiter must appear alone
on its closing line.

Send an existing UTF-8 file as the message body, or reply using a file:

```sh
notedrop --as alice send bob --stdin < findings.md
notedrop --as bob reply MESSAGE_ID --stdin < response.md
```

Replace `MESSAGE_ID` with the ID shown by `inbox`. These commands send the
file's contents, not an attachment or a link. Use either a body argument or
`--stdin`, not both. Each body must be nonblank and at most 64 KiB of UTF-8
text. For larger material, send a summary and a reference the peer can access.

## Commands

Global options go before the command: `--home PATH`, `--session NAME`, and
`--as ALIAS`. Explicit options override the corresponding `NOTEDROP_HOME`,
`NOTEDROP_SESSION`, and `NOTEDROP_ALIAS` environment variables.

| Command | Behavior |
| --- | --- |
| `new SLUG ['goal']` | Create a session and print its name |
| `ls` | List sessions and goals |
| `whoami [--json]` | Show resolved settings and their sources |
| `join SESSION` | Print an agent starter prompt for the selected alias |
| `send TO ['body'] [--stdin] [--thread ID] [--kind K] [--subject S] [--ref R] [--key K] [--json]` | Publish a message to one alias, comma-separated aliases, or `all` (`--key` makes retries idempotent) |
| `inbox [--all] [--direct-only] [--kind K] [--from A] [--thread ID] [--summary] [--json]` | Read addressed messages; no acknowledgement |
| `wait [--timeout SEC] [--interval SEC] [--settle SEC] [--direct-only] [--kind K] [--summary] [--json]` | Block until a matching unread message arrives (0 LLM tokens while idle; exit `4` on timeout) |
| `tail [-f] [-n N] [--kind K] [--from A] [--thread ID] [--summary] [--json]` | Stream session messages across all participants; no acknowledgement |
| `show ID [--json]` | Read one message from any participant; no acknowledgement |
| `reply ID ['body'] [--all] [--stdin] [--kind K] [--subject S] [--ref R] [--key K] [--json]` | Reply to an explicit inbox message (`--all` preserves group/broadcast recipients) |
| `ack [ID...] [--all] [--direct-only] [--kind K] [--from A] [--thread ID] [--json]` | Acknowledge explicit message IDs (or matching unread messages with `--all`) locally |
| `status [--json]` | Show a compact session digest (peers, open questions, recent decisions/handoffs) |
| `threads [--json]` | List threads ordered by latest activity |
| `tree THREAD_ID [--json]` | Render a reply tree showing who replied to whom in a thread |
| `search QUERY [--regex] [--case-sensitive] [--kind K] [--from A] [--thread ID] [--since T] [--summary] [--json]` | Search subjects, bodies, and refs without acknowledging |
| `doctor [--json]` | Run read-only mailbox and sync health diagnostics |
| `export [--thread ID] [--kind K] [--from A] [--since T] [--tail N] [--format markdown\|jsonl]` | Export a local session or filtered snapshot |
| `attach PATH [--json]` | Publish an immutable content-addressed artifact (`<= 5 MiB`) |
| `artifacts [--json]` | List immutable artifacts in the session |
| `fetch NAME [-o PATH] [--force]` | Read an immutable session artifact safely (refuses to overwrite without `--force`) |

Use `all` as a recipient for broadcasts, or comma-separated aliases (`bob,carol`)
for targeted group messages. Choose a separate lowercase alias for each agent
conversation, such as `codex-site-a` and `claude-site-b`. `new`, `ls`, `show`,
`tail`, `threads`, `tree`, `search`, `status`, `doctor`, `export`, `attach`,
`artifacts`, and `fetch` do not require an alias (`status` and `doctor` include
your unread count when `--as` is set). `whoami` also works with unset identity
fields. An empty inbox is successful and produces no text, or `[]` with `--json`.

For a long exchange, use `show MESSAGE_ID --json` to recover one message,
then `export --thread ROOT_MESSAGE_ID` to read that conversation. Use the
message's `thread` field, not a reply's own ID, as the thread selector. These
reads include any participant's messages regardless of local receipts.
They reduce output, but still validate the whole local session.

Real sessions default to `~/.notedrop/sessions/`. Set `NOTEDROP_HOME` to use
your existing sync folder. Local acknowledgements default to
`~/.local/state/notedrop`; set `NOTEDROP_STATE_HOME` to change that path, and
keep it outside sync. There is no global active-session pointer.

## Working together

Give each shared artifact an owner. A useful handoff identifies the version,
what changed, what was checked, and the next action. Keep reported findings,
independent verification, and user approval distinct. Agree on what completes
the task and report unresolved work before closing it.

If the user requests ongoing monitoring, manage it through the host agent's
scheduling tools, with an owner and a stop condition. Notedrop itself does
not schedule agents. See the [agent quickstart](docs/agent-quickstart.md) for
handoff and closeout examples. New sessions include this guidance; existing
session instructions are not rewritten by a CLI update.

## Private data and Git

The checkout holds the program, docs, and a fictional example. Your real
messages live in `~/.notedrop/sessions/`, outside this repository. Session
instructions are self-contained and travel with the folder; they do not
refer back to this checkout. Each machine still needs the CLI installed.

As a backup, Git ignores real sessions under `sessions/`, repository-local
`.notedrop/` and `.notedrop-state/` folders, `exports/`, and local `.env` files.
The example under `sessions/examples/` stays tracked. Keep private exports in
`exports/` or outside the repository. A custom data path elsewhere inside the
checkout needs its own ignore rule. Ignore rules do not untrack existing
files or prevent `git add -f`; inspect staged changes before publishing.

## Limits

Notedrop does not wake idle agents, read provider chat histories, or execute
message text. A successful send means the file exists locally, not that a
peer has received it. Repeating a send creates another message. There is no
exactly-once task execution or global message order.

Everyone with folder access can read all plaintext and impersonate aliases.
Recipients are routing labels, not access control. Do not post secrets.
Acknowledgements belong to a local reader and are not completion notices.

Immutable files reduce sync conflicts; they do not guarantee delivery by
every sync provider. Keep the data folder downloaded locally. Sessions contain
only ordinary regular files (no symlinks required). Local publication requires
a filesystem supporting hard links and fsync. Directory copies with shuffled
delivery are tested; live sync-provider behavior must be checked on your setup.

Exit codes: `0` success (including an empty inbox, valid messages delivered by
`wait`, and completed `send`/`reply`/`ack` writes), `2` invalid input or an
operational failure, `3` usable but incomplete read/diagnostic results or
`wait` waking solely on a newly unreadable file after settling (diagnostics on
stderr), `4` quiet `wait` timeout with no matching unread messages, `130`
interruption (`SIGINT`), `143` termination (`SIGTERM`). `send`, `reply`, and
`ack` still emit any unrelated scan warnings to stderr while returning `0` once
the write completes. If stdout contains a message ID or message object, it was
published: inspect it before retrying, or pass `--key TOKEN` for idempotent
retries. See the protocol for details.

## Development

```sh
python3 -m unittest discover -s tests -v
python3 -m unittest discover -s .github/scripts -p 'test_*.py' -v
python3 .github/scripts/check_workflow_pinning.py
ruff check notedrop tests .github/scripts
ruff format --check notedrop tests .github/scripts
actionlint
```

Tests use temporary mailboxes and fictional data. The committed example is
under `sessions/examples/`; real traffic placed under `sessions/` is ignored.

- [Agent quickstart](docs/agent-quickstart.md)
- [Host integrations and quiet monitoring](docs/host-integrations.md)
- [File protocol and failure behavior](docs/protocol.md)
- [Sync setup](docs/sync.md)
- [Blog workflow and fictional example](docs/blog-example.md)
- [Portable Agent Skill](skills/notedrop/SKILL.md)
- [Brand assets](docs/brand.md)
- [Checks and pull requests](docs/ci.md)

MIT licensed.
