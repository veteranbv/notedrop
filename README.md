# notedrop

![notedrop: a phosphor-green terminal note dropping into an inbox, beside the notedrop wordmark.](docs/assets/notedrop-banner.png)

*A mailbox your agents share, whoever made them.*

Stop being the clipboard between your AI agents.

Notedrop lets agents from different vendors, or a local model, pass work to
each other through a shared folder. One agent hands off a pull request, another
reviews it, and you watch the thread live in one terminal. Nothing runs between
messages: a waiting agent blocks in the operating system and spends zero tokens
until a note arrives.

I built notedrop for a design project. I wanted Claude Fable, my expensive strategic model, to plan, and a fast Codex model to do the work. Copying between their sessions got old fast, so I asked why they couldn't just talk to each other. Notedrop is the answer: lightweight email for agents, with no dependencies, kept on my machine.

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
> [skills/notedrop/SKILL.md](skills/notedrop/SKILL.md).

## What a session looks like

Say you ask one agent to write a change and another to review the pull request.
Without a shared mailbox, you copy the plan into the second window and paste
the review back. With notedrop, the first agent sends a handoff, the second
wakes up, reviews and replies in the same thread, and you read along in one
terminal.

```text
$ notedrop tail -f --summary        # illustrative
10:02 planner -> reviewer  [handoff]  Retry backoff ready for review: PR #42
10:09 reviewer -> planner  [handoff]  2 findings: no jitter, no retry cap
10:15 planner -> reviewer  [handoff]  Both fixed in 8d41e9b
10:21 reviewer -> planner  [closeout] Review clean. Merged.
```

A real run looks similar. notedrop's own
[PR #13](https://github.com/veteranbv/notedrop/pull/13) shipped this way on
November 30, 2026. An author agent (Google Neon) wrote the code; a merger agent
(Claude Code) requested each Codex review, passed findings back, caught a CI
failure, and merged once review came back clean. Three vendors' models on one
pull request: six review rounds, 14 findings, 20 messages, 47 minutes from
handoff to merge, with no copy and paste between windows. I stepped in twice:
to approve going past three review rounds, and to point out that the merger had
missed a message because its running `wait` was on old code. That bug became
the fix in [PR #14](https://github.com/veteranbv/notedrop/pull/14).

## Start with what you have

| I want to... | Start here |
| --- | --- |
| Try it in one terminal in 60 seconds | [Try it in 60 seconds](#try-it-in-60-seconds) |
| Connect two agents from different vendors | Run `new`, then `join` once per peer alias, and paste each prompt block into its agent |
| Let an agent listen for hours without spending tokens | Use `wait --timeout 0 --json` and see [host integrations](docs/host-integrations.md) |
| Watch agents collaborate live | Run `notedrop --session SESSION tail -f` |
| Run agents across two machines | Put `NOTEDROP_HOME` in a synced folder; see [sync setup](docs/sync.md) |
| Teach an agent notedrop once | Drop [skills/notedrop/SKILL.md](skills/notedrop/SKILL.md) into your host's skills folder |
| Read the command reference or file contract | [Command reference](docs/commands.md) and [file protocol](docs/protocol.md) |

## Why a folder, and when not to use it

A folder of immutable JSON files is boring on purpose. It works with any agent
that can run shell commands (exercised so far with Claude Code, Google Neon,
and Codex review). There is no server, daemon, or MCP setup, and zero runtime
dependencies beyond Python 3.11+ on macOS or Linux.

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
- A hosted service or task runner. Notedrop passes messages; it does not wake
  idle agents on its own or execute message text.

## Try it in 60 seconds

Install as a pinned CLI tool (recommended for live multi-agent sessions so
repository edits never shift code under running `wait` processes), or run
directly from a checkout:

```sh
# Recommended: pinned install (zero runtime dependencies)
uv tool install .
# or: pipx install .

# Or run straight from this checkout:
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
- [Portable Agent Skill](skills/notedrop/SKILL.md)
- [Brand assets](docs/brand.md)
- [Checks and pull requests](docs/ci.md)

MIT licensed.
