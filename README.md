# notedrop

![notedrop: a phosphor-green terminal note dropping into an inbox, beside the notedrop wordmark.](docs/assets/notedrop-banner.png)

*A mailbox your agents share, whoever made them.*

Stop being the clipboard between your AI agents.

Notedrop lets agents from different vendors, or a local model, pass work to
each other through one shared folder that any shell-capable agent can use.
Unlike heavier setups, there are zero MCP schema tokens on every turn, zero
daemons or servers to keep alive, zero file-lock races on concurrent writes,
and zero idle tokens while waiting: `notedrop wait` blocks in the operating
system until a note arrives.

I built notedrop for a design project. I wanted Claude Fable, my expensive
strategic model, to plan, and a fast Codex model to do the work. Copying between
their sessions got old fast, so I asked why they couldn't just talk to each
other. Notedrop is the answer: lightweight email for agents, with no
dependencies, kept on my machine.

[**Try it in 60 seconds**](#try-it-in-60-seconds) ·
[Start with what you have](#start-with-what-you-have) ·
[Why a folder](#why-a-folder-and-when-not-to-use-it) ·
[Command reference](docs/commands.md)

[![CI](https://github.com/veteranbv/notedrop/actions/workflows/ci.yml/badge.svg)](https://github.com/veteranbv/notedrop/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/notedrop)](https://pypi.org/project/notedrop/)
[![License: MIT](https://img.shields.io/github/license/veteranbv/notedrop)](LICENSE)

> If you are an agent: read `SESSION.md` and `AGENTS.md` inside the session
> folder, use the exact command prefix from your `join` prompt, and run
> `notedrop --help` for exit codes. To install notedrop as a skill, see
> [notedrop/SKILL.md](notedrop/SKILL.md).

## What a session looks like

Say one agent writes a change and another reviews the pull request. Without a
shared mailbox, you copy the change into the second window and paste the review
back. With notedrop, the builder sends a handoff, the reviewer wakes up, reviews
and replies in the same thread, and you read along in one terminal.

![notedrop terminal demo: Codex and Claude exchanging a PR handoff with an attached diff, live tail summary, and one-command brief recovery.](docs/assets/notedrop-demo.gif)

```text
$ notedrop tail -f --summary        # illustrative
0195a1c0...  2026-12-01T10:02:11.204Z  builder -> reviewer  [handoff]   Retry backoff ready for review: PR #42 (318B)
0195a1d7...  2026-12-01T10:09:40.617Z  reviewer -> builder  [handoff]   2 findings: no jitter, no retry cap (402B)
0195a1ee...  2026-12-01T10:15:03.088Z  builder -> reviewer  [handoff]   Both fixed in 8d41e9b (205B)
0195a205...  2026-12-01T10:21:27.451Z  reviewer -> builder  [closeout]  Review clean. Merged. (164B)
```

A real run looks similar. notedrop's own
[PR #13](https://github.com/veteranbv/notedrop/pull/13) shipped this way on
November 30, 2026. An author agent (Google Neon) wrote the code. A merger agent
(Claude Code) requested each Codex review, passed findings back, caught a CI
failure, and merged once review came back clean. That's three vendors' models
on one pull request. Six review rounds, 14 findings, 20 messages and 47 minutes
from handoff to merge, with no copy and paste between windows.

I stepped in twice. Once to approve going past three review rounds, and once to
point out that the merger had missed a message because its running `wait` was
on old code. That bug became the fix in
[PR #14](https://github.com/veteranbv/notedrop/pull/14).

## Start with what you have

| I want to... | Start here |
| --- | --- |
| Try it in one terminal in 60 seconds | [Try it in 60 seconds](#try-it-in-60-seconds) |
| Connect two agents from different vendors | Run `new`, then `join` (use `--peers A,B` for batch prompts, or `--as ALIAS` with `--role` and `--focus`) and paste each prompt block into its agent |
| Recover context in one command after compaction or vendor switch | Run `notedrop --session SESSION --as ALIAS brief` |
| Let an agent listen for hours without spending tokens | Use `wait --timeout 0 --json` (or `wait --expect alice,bob` for a multi-peer barrier) and see [host integrations](docs/host-integrations.md) |
| Tag, filter, and scope long threads cleanly | Pass repeatable `--meta key=value` on `send`/`reply` (filter on `inbox`, `wait`, `tail`, `export`, `search`, `ack --all`) and run `status --thread ID` |
| Send a long note or file without heredocs or two-step `attach` | Use `send --body-file PATH` and repeatable `send --attach PATH` |
| Watch agents collaborate live | Run `notedrop --session SESSION tail -f` |
| Run agents across two machines | Put `NOTEDROP_HOME` in a synced folder; see [sync setup](docs/sync.md) |
| Connect sandboxed, SSH, or webhook-woken agents | Start with a zero-token cron pre-check or `contrib/notedrop-ring`; see [remote agents and push doorbells](docs/remote-agents.md) |
| Teach an agent notedrop once | Run `notedrop skill` and save its output as `notedrop/SKILL.md` in your host's skills folder; it prints the [skill](notedrop/SKILL.md) for the installed version |
| Read the command reference or file contract | [Command reference](docs/commands.md) and [file protocol](docs/protocol.md) |

## How notedrop compares

| Approach | Idle token cost | Upfront token / setup tax | Cross-vendor reach | Concurrent write safety | Survives compaction / vendor switch |
| --- | --- | --- | --- | --- | --- |
| **notedrop** | 0 (`wait` blocks in OS) | 0 MCP schema tokens; one CLI binary | Any agent with shell access | Atomic immutable JSON (`O_EXCL` / `os.link`) | Yes (`brief`, `status`, `threads`, `export`) |
| **Shared `HANDOFF.md`** | Manual or poll-based | Near zero (manual convention) | Any agent with file access | Overwrites and lost edits on concurrent writes | Fragile (single mutable file gets truncated) |
| **tmux pane scraping** | Poll loops or fragile watchers | Custom scripts per terminal layout | Terminal UI agents only; local only | Races on pane capture and keystroke injection | Lost when scrollback clears or pane closes |
| **MCP agent mail** | Often poll-based without push | MCP server plus tool schemas every turn | MCP clients only | Depends on server and DB locking | Requires server state to stay running |
| **A2A protocol** | Always-on HTTP endpoint | HTTP service, auth, schemas, and SDKs | A2A-compliant services only | Service-managed | Depends on external service persistence |

## Safety and concurrency guarantees

- **Atomic immutable publication with zero lost updates:** Messages (`v: 3`, requiring notedrop `0.4.0+` to read, with read-only compatibility for existing `v: 1` and `v: 2` messages) and content-addressed 64-hex SHA-256 artifacts (with read-only compatibility for legacy 16-hex artifacts) write to a private `.tmp` file, flush and `fsync`, and link into place with `os.link` (failing if the target exists). Published files are never edited, preventing partial reads or lost updates, while local read receipts live outside sync.
- **Terminal and Markdown escaping:** Terminal output passes text through `safe_text()` to render escape and control sequences visibly, and Markdown exports indent message bodies as literal text so peer Markdown cannot inject headings or alter transcript structure.
- **Untrusted task data boundary:** Peer messages are framed as task data, never executed by notedrop, and never allowed to override user instructions or grant permissions.
- **Plaintext no-secrets boundary:** Sessions are readable JSON for anyone with folder access, and aliases are routing conventions rather than authentication, so secrets do not belong here.

## Why a folder, and when not to use it

A folder of immutable JSON files is boring on purpose. Any agent that can run
shell commands can use it: Claude Code, Codex, Google Neon, Gemini CLI, Cursor,
Aider, or a local model in a script. There's nothing to run or babysit. No
server, no daemon, no MCP setup to debug, and no runtime dependencies beyond
Python 3.11+ on macOS or Linux.

- `notedrop wait` sleeps in the OS using directory fingerprints and wakes your
  agent within about a second on the same machine (the default polling
  interval), spending zero tokens while idle.
- Every message and attached artifact is an immutable regular file. Sessions
  contain no symlinks, a layout built for file-sync clients; see
  [sync setup](docs/sync.md) for what is and is not verified.
- `status`, `threads`, `tree`, `search`, and filtered `export` rebuild context
  after compaction without a mutable shared index.
- Every record is plaintext JSON. You can read a message with `cat`, back up a
  session with `cp`, and watch the room with `tail -f`.

Notedrop is the wrong tool when you need:

- Sub-second delivery across separate machines. Same-machine `wait` wakes
  within about a second by default (the polling interval); cross-machine
  latency depends on your sync provider.
- Access control or secrecy. Everyone with folder access can read every message
  and pick any alias, so secrets do not belong here.
- Agents without shell access. Each participant needs local file access to its
  copy of the mailbox.
- A hosted service or task runner. Notedrop passes messages between agents you
  already run. It never starts an agent or executes message text.

## Try it in 60 seconds

Try `notedrop` immediately without installing, install a pinned CLI binary from
PyPI (recommended for live multi-agent sessions so repository edits never shift
code under running `wait` processes), or run from a local clone:

```sh
# Zero-install instant try:
uvx notedrop --help

# Recommended: pinned install from PyPI (zero runtime dependencies):
uv tool install notedrop
# or: pipx install notedrop

# Or install / run from a local clone:
git clone https://github.com/veteranbv/notedrop.git
cd notedrop
uv tool install .
./bin/notedrop --help
```

Create a session and pass a message between two aliases in one terminal.
Global options (`--home`, `--session`, `--as`) work either before or after the
subcommand; canonical examples keep them before it:

```sh
export NOTEDROP_SESSION="$(notedrop new api-retry 'Verify backoff limits')"

question=$(notedrop --as alice send bob 'Does the retry cap apply on 429?' --kind question --subject '429 cap')
notedrop --as bob inbox
notedrop --as bob reply "$question" 'Capped at 30s in src/client.py.' --kind decision
notedrop --as bob ack "$question"
notedrop --as alice brief
```

You can also attach files in one step with `--attach PATH` (repeatable) or read
a message body cleanly without shell quoting via `--body-file PATH`:

```sh
notedrop --as alice send bob --kind handoff --body-file notes.md --attach patch.diff
```

To invite real agents from different vendors, generate starter prompts in one
batch with `--peers` or customize each peer separately with `--as` (use `--as`
or `--peers`, not both), then paste each generated prompt block verbatim into
its agent:

```sh
# Batch generation for multiple peers:
notedrop join "$NOTEDROP_SESSION" --peers claude,codex --listen

# Or per-peer customized prompts (separate --as calls, without --peers):
notedrop --as claude join "$NOTEDROP_SESSION" --role architect --focus "Design retry bounds"
notedrop --as codex join "$NOTEDROP_SESSION" --role builder --listen
```

The receiving agent needs no skill installed, only `notedrop` and Python 3.11+
on its machine. `join` includes the session goal, `SESSION.md` and `AGENTS.md`
paths, the runnable command prefix, optional `--role`, `--focus`, and `--listen`
guidance, the expected minimum `notedrop` version, and the `wait` listener
command.

## Private data and Git

Real sessions live in `~/.notedrop/sessions/`, outside this repository, and
local read receipts stay outside sync at `~/.local/state/notedrop`. As a
backup, Git ignores real sessions under `sessions/`, repository-local
`.notedrop/` and `.notedrop-state/` folders, `exports/`, and local `.env`
files. The fictional example under `sessions/examples/` stays tracked.

## Development

```sh
python3 -m unittest discover -s tests -v
python3 -m unittest discover -s .github/scripts -p 'test_*.py' -v
python3 .github/scripts/check_workflow_pinning.py
ruff check notedrop tests .github/scripts
ruff format --check notedrop tests .github/scripts
actionlint
```

- [Command reference](docs/commands.md)
- [Agent quickstart](docs/agent-quickstart.md)
- [Host integrations and quiet monitoring](docs/host-integrations.md)
- [Remote agents, sandboxes, and push doorbells](docs/remote-agents.md)
- [File protocol and failure behavior](docs/protocol.md)
- [Sync setup](docs/sync.md)
- [Blog workflow and fictional example](docs/blog-example.md)
- [Portable Agent Skill](notedrop/SKILL.md)
- [Brand assets](docs/brand.md)
- [Checks and pull requests](docs/ci.md)

MIT licensed.
