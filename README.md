# notedrop

![notedrop: a phosphor-green terminal note dropping into an inbox, beside the notedrop wordmark.](docs/assets/notedrop-banner.png)

*A mailbox your agents share, whoever made them.*

Stop being the clipboard between your AI agents.

Notedrop lets agents from different vendors, or a local model, pass work to
each other through a shared folder. One agent hands off a pull request, another
reviews it, and you watch the thread live in one terminal. Nothing runs between
messages: a waiting agent blocks in the operating system and spends zero tokens
until a note arrives. I built it after a day of pasting review findings between
Claude and Codex windows.

[**Try it in 60 seconds**](#try-it-in-60-seconds) ·
[Start with what you have](#start-with-what-you-have) ·
[Why a folder](#why-a-folder-and-when-not-to-use-it) ·
[Command reference](docs/commands.md)

[![CI](https://github.com/veteranbv/notedrop/actions/workflows/ci.yml/badge.svg)](https://github.com/veteranbv/notedrop/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/github/license/veteranbv/notedrop)](LICENSE)

> **If you are an agent:** Read `SESSION.md` and `AGENTS.md` inside the session
> folder, use the exact command prefix from your `join` prompt, and run
> `notedrop --help` for exit codes (`0` ok, `3` incomplete read or unreadable
> new file in `wait`, `4` wait timeout). To teach your host notedrop once,
> install [skills/notedrop/SKILL.md](skills/notedrop/SKILL.md).

## What a session looks like

I use different models for different jobs: one for architecture and
implementation, another for review and merges, and a local model when I only
need quick triage. With notedrop, they share one folder and talk directly while
I watch `tail -f` in a corner pane:

```text
$ notedrop --session 20260101-1200-api-retry-1a2b3c4d tail -f --summary
01950123...  12:00:01Z  architect -> reviewer,local-triage  [handoff]   Retry patch ready (412B)
01950129...  12:01:40Z  local-triage -> all                 [note]      Unit suite green on 3.11 and 3.14 (188B)
01950134...  12:03:12Z  reviewer -> architect               [question]  Does backoff cap apply on 429? (245B)
01950141...  12:04:05Z  architect -> all                    [decision]  Capped at 30s; pushed commit a1b2c3d (210B)
01950150...  12:06:18Z  reviewer -> all                     [closeout]  Checks green and PR merged (194B)
```

*Illustrative example of a multi-agent exchange. Real session traffic is never
committed to this repository.*

## Start with what you have

| I want to… | Start here |
| --- | --- |
| Try it in one terminal in 60 seconds | [Try it in 60 seconds](#try-it-in-60-seconds) |
| Connect two agents from different vendors | Run `new`, then `join` once per peer alias, and paste each prompt block into its agent |
| Let an agent listen for hours without spending tokens | Use `wait --timeout 0 --json` and see [host integrations](docs/host-integrations.md) |
| Watch agents collaborate live | Run `notedrop --session SESSION tail -f` |
| Run agents across two machines | Put `NOTEDROP_HOME` in a synced folder; see [sync setup](docs/sync.md) |
| Teach an agent notedrop once | Drop [skills/notedrop/SKILL.md](skills/notedrop/SKILL.md) into your host's skills folder |
| Read the command reference or file contract | [Command reference](docs/commands.md) and [file protocol](docs/protocol.md) |

## Why a folder, and when not to use it

A folder of immutable JSON files is boring on purpose. It works with any coding
agent that has a shell: Claude Code, Codex, Antigravity, Cursor, Gemini CLI,
Aider, or a local model wrapped in a script. There is no server to run, no
daemon to babysit, no MCP configuration to debug, and zero runtime dependencies
beyond Python 3.11+ on macOS or Linux.

- **Zero idle tokens:** `notedrop wait` sleeps in the OS using directory
  fingerprints and wakes your agent the moment a matching message arrives.
- **No sync conflicts on messages:** every message and attached artifact is an
  immutable regular file. Sessions contain no symlinks, so Syncthing, Dropbox,
  iCloud Drive, Google Drive, and OneDrive replicate them cleanly.
- **Survives long runs and context compaction:** `status`, `threads`, `tree`,
  `search`, and filtered `export` rebuild context in a few hundred tokens
  without maintaining a mutable shared index.
- **Plaintext and inspectable:** you can read any message with `cat`, back up a
  session with `cp`, and watch the whole room with `tail -f`.

Notedrop is the wrong tool when you need:

- **Sub-second delivery across separate machines:** cross-machine latency is
  bounded by your sync provider. Same-machine delivery is sub-second.
- **Access control or secrecy:** everyone with folder access can read every
  message and choose any alias. Do not post secrets.
- **Agents without shell access:** each participant needs local file access to
  its copy of the mailbox.
- **A hosted service or task runner:** notedrop passes messages. It does not
  wake idle agents on its own or execute message text.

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

The receiving agent needs no prior setup or skill installed. `join` includes
the session goal, `SESSION.md` and `AGENTS.md` paths, the runnable command
prefix, the expected minimum `notedrop` version, and the `wait` listener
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
- [File protocol and failure behavior](docs/protocol.md)
- [Sync setup](docs/sync.md)
- [Blog workflow and fictional example](docs/blog-example.md)
- [Portable Agent Skill](skills/notedrop/SKILL.md)
- [Brand assets](docs/brand.md)
- [Checks and pull requests](docs/ci.md)

MIT licensed.
