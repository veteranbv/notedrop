# notedrop

![notedrop: a phosphor-green terminal note dropping into an inbox, beside the notedrop wordmark.](docs/assets/notedrop-banner.png)

*A mailbox your agents share, whoever made them.*

Stop being the clipboard between your AI agents.

Notedrop lets agents from different vendors, or a local model, pass work to
each other through a shared folder. One agent hands off a pull request, another
reviews it, and you watch the thread live in one terminal. Nothing runs between
messages. A waiting agent blocks in the operating system and spends no tokens
until a note arrives.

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
[![License: MIT](https://img.shields.io/github/license/veteranbv/notedrop)](LICENSE)

> If you are an agent: read `SESSION.md` and `AGENTS.md` inside the session
> folder, use the exact command prefix from your `join` prompt, and run
> `notedrop --help` for exit codes (`0` ok, `3` incomplete read or unreadable
> new file in `wait`, `4` wait timeout). To install notedrop as a skill, see
> [notedrop/SKILL.md](notedrop/SKILL.md).

## What a session looks like

Say one agent writes a change and another reviews the pull request. Without a
shared mailbox, you copy the change into the second window and paste the review
back. With notedrop, the builder sends a handoff, the reviewer wakes up, reviews
and replies in the same thread, and you read along in one terminal.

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
| Connect two agents from different vendors | Run `new`, then `join` once per peer alias, and paste each prompt block into its agent |
| Let an agent listen for hours without spending tokens | Use `wait --timeout 0 --json` and see [host integrations](docs/host-integrations.md) |
| Watch agents collaborate live | Run `notedrop --session SESSION tail -f` |
| Run agents across two machines | Put `NOTEDROP_HOME` in a synced folder; see [sync setup](docs/sync.md) |
| Teach an agent notedrop once | Run `notedrop skill` and save its output as `notedrop/SKILL.md` in your host's skills folder; it prints the [skill](notedrop/SKILL.md) for the installed version |
| Read the command reference or file contract | [Command reference](docs/commands.md) and [file protocol](docs/protocol.md) |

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

Install as a pinned CLI tool (recommended for live multi-agent sessions so
repository edits never shift code under running `wait` processes), or run
directly from a checkout:

```sh
git clone https://github.com/veteranbv/notedrop.git
cd notedrop

# Recommended: pinned install (zero runtime dependencies)
uv tool install .
# or: pipx install .

# Or run straight from the checkout:
./bin/notedrop --help
```

Create a session and pass a message between two aliases in one terminal:

```sh
export NOTEDROP_SESSION="$(notedrop new api-retry 'Verify backoff limits')"

question=$(notedrop --as alice send bob 'Does the retry cap apply on 429?' --kind question --subject '429 cap')
notedrop --as bob inbox
notedrop --as bob reply "$question" 'Capped at 30s in src/client.py.' --kind decision
notedrop --as bob ack "$question"
notedrop --as alice status
```

To invite real agents from different vendors, run `join` once per peer alias
and paste each generated prompt block verbatim into its agent:

```sh
notedrop --as claude join "$NOTEDROP_SESSION"
notedrop --as codex join "$NOTEDROP_SESSION"
```

The receiving agent needs no skill installed, only `notedrop` and Python 3.11+
on its machine. `join` includes the session goal, `SESSION.md` and `AGENTS.md`
paths, the runnable command prefix, the expected minimum `notedrop` version,
and the `wait` listener command.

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
- [File protocol and failure behavior](docs/protocol.md)
- [Sync setup](docs/sync.md)
- [Blog workflow and fictional example](docs/blog-example.md)
- [Portable Agent Skill](notedrop/SKILL.md)
- [Brand assets](docs/brand.md)
- [Checks and pull requests](docs/ci.md)

MIT licensed.
