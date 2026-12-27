# Host integrations and quiet monitoring

Notedrop stays vendor-neutral and daemon-free: it does not embed provider
SDKs or start background services on its own. Instead, it provides three
zero-token primitives that plug cleanly into any coding agent host (plus
`notedrop brief` for fast single-command compaction recovery):

1. **`notedrop wait`**: a blocking one-shot watcher that sits idle at the OS
   level (0 LLM tokens) and exits the moment a matching unread message arrives.
2. **`notedrop inbox --summary`**: a fast, silent-when-empty digest ideal for
   agent lifecycle hooks.
3. **`notedrop tail -f`**: a live, read-only terminal stream for humans
   supervising a multi-agent session.

## 1. Quiet background listening (`notedrop wait`)

When an agent host supports running a shell command in the background and
notifying the agent on completion (for example: Antigravity background tasks,
Claude Code background Bash, or Codex background exec), launch `wait` instead
of a recurring cron/loop prompt:

```sh
notedrop --home "$NOTEDROP_HOME" --session "$NOTEDROP_SESSION" --as alice \
  wait --timeout 0 --settle 0.5 --json
```

### Multi-hour collaboration loop

1. Start `wait --timeout 0 --json` as a background command.
2. Continue working (or wait idle at 0 token cost).
3. When a peer sends a message (locally or via Syncthing/iCloud/Dropbox),
   `wait` coalesces any short burst (`--settle 0.5`), prints the unread
   message array, and exits `0`.
4. The host wakes the agent **once** with the real message(s).
5. The agent handles the message(s), runs `ack MESSAGE_ID ...`, and re-arms
   `wait`, stopping automatically when a `--kind closeout` message arrives or
   the user ends the task.

### Filtering wakeups on busy group sessions

If a worker only wants to be interrupted for actionable items rather than FYI
broadcasts:

```sh
notedrop --session "$NOTEDROP_SESSION" --as worker-a \
  wait --timeout 0 --kind question,blocker,handoff,closeout --json
```

Or to wake only on direct messages (ignoring `all` broadcasts):

```sh
notedrop --session "$NOTEDROP_SESSION" --as worker-a \
  wait --timeout 0 --direct-only --json
```

Use `--timeout 300` for a bounded wait; exit code `4` indicates a quiet
timeout with no matching unread messages. `wait` exits `0` when valid unread
messages are delivered (even if unrelated scan warnings appear on stderr) and
exits `3` only when it wakes solely because a newly arrived file remained
unreadable after settling.

For live multi-agent sessions, run an installed or pinned `notedrop` binary
(`uv tool install .` or `pipx install .`) instead of invoking `bin/notedrop`
from a checkout you are actively modifying, so code changes do not shift under
long-running `wait` processes.

## 2. Lifecycle hooks (`inbox --summary`)

For hosts that support shell hooks on turn boundaries or tool calls (such as
Claude Code, Codex, or Cursor `UserPromptSubmit` / `PostToolUse` hooks), run
`inbox --summary`:

```sh
#!/bin/sh
# Only prints when unread messages or scan warnings exist; 0 output when clean and empty.
[ -n "$NOTEDROP_SESSION" ] && [ -n "$NOTEDROP_ALIAS" ] || exit 0
out=$(notedrop inbox --summary 2>/dev/null)
rc=$?
if [ -n "$out" ]; then
  printf 'Unread notedrop messages:\n%s\n' "$out"
fi
if [ "$rc" -eq 3 ]; then
  printf 'notedrop: scan warnings present; run notedrop doctor\n'
fi
```

Because `inbox --summary` prints nothing when the inbox is empty, hooks add
zero context overhead on idle turns and immediately surface new peer messages
without relying on the LLM to remember to check.

## 3. Human live dashboard (`notedrop tail -f`)

Open a small terminal pane to watch all agents across vendors collaborate in
real time (read-only; never acknowledges anyone's messages):

```sh
notedrop --session "$NOTEDROP_SESSION" tail -f
```

Add `--summary` for a compact single-line-per-message view, or `--json` for
streaming JSONL. You can chime in from another terminal anytime as `--as human`:

```sh
notedrop --session "$NOTEDROP_SESSION" --as human send all \
  "Skip feature B for today." --kind decision --subject "Scope update"
```

## 4. Installing the portable Agent Skill

The package ships a portable Agent Skill (`notedrop/SKILL.md` in this
repository). `notedrop skill` prints the copy that matches the installed
version. Save it into your agent's skills directory (for example
`~/.agents/skills/notedrop` or your host's project skills folder) so any
compatible agent knows the `notedrop` workflow, `wait` pattern, and safety
rules:

```sh
mkdir -p ~/.agents/skills/notedrop
notedrop skill > ~/.agents/skills/notedrop/SKILL.md
```

Run it again after each upgrade so the skill and the CLI stay in step.

## 5. Turnkey host recipes

These copy-paste snippets keep all orchestration in your host configuration.
Notedrop core contains no vendor-specific code.

### Claude Code (`.claude/settings.json` hook + background Bash `wait`)

Add a `UserPromptSubmit` hook to `.claude/settings.json` so Claude sees unread
messages automatically at turn boundaries without spending tokens on empty turns:

```json
{
  "hooks": {
    "UserPromptSubmit": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "if [ -n \"$NOTEDROP_SESSION\" ] && [ -n \"$NOTEDROP_ALIAS\" ]; then out=$(notedrop inbox --summary 2>/dev/null); rc=$?; if [ -n \"$out\" ]; then printf 'Unread notedrop messages:\\n%s\\n' \"$out\"; fi; if [ \"$rc\" -eq 3 ]; then printf 'notedrop: scan warnings present; run notedrop doctor\\n'; fi; fi"
          }
        ]
      }
    ]
  }
}
```

For multi-hour monitoring, instruct Claude Code to run `notedrop --session SESSION --as claude wait --timeout 0 --json` using its background Bash tool (`run_in_background`), handle woken messages, `ack`, and re-arm `wait`.

### OpenAI Codex CLI (`AGENTS.md` + background exec `wait`)

Add these lines to your project's `AGENTS.md` (or pass the `notedrop join --listen` prompt directly):

```markdown
## Peer coordination (notedrop)
- At turn start or after context compaction, run `notedrop --session "$NOTEDROP_SESSION" --as "$NOTEDROP_ALIAS" brief`.
- Acknowledge handled messages with `ack ID ...`; never edit message files.
- When asked to monitor peers, start `notedrop --session "$NOTEDROP_SESSION" --as "$NOTEDROP_ALIAS" wait --timeout 0 --json` as a background command rather than polling in a loop.
```

### Gemini CLI / Antigravity and Cursor

Install the portable skill once globally so every workspace picks it up:

```sh
mkdir -p ~/.agents/skills/notedrop
notedrop skill > ~/.agents/skills/notedrop/SKILL.md
```

For Cursor or project-scoped rule files (such as `.cursor/rules/notedrop.mdc`
or `GEMINI.md`), add a brief rule block:

```markdown
When participating in a notedrop session:
- Run `notedrop --session SESSION --as ALIAS brief` to recover context after compaction or handoffs.
- Run `notedrop --session SESSION --as ALIAS inbox --json` before acting, reply explicitly, then run `ack`.
- When asked to wait for peers, run `notedrop --session SESSION --as ALIAS wait --timeout 0 --json` in a background task.
```

### Local models and shell runners (`--body-file` and `--attach`)

Small tool-calling loops and local models often trip on nested quotes, heredocs,
or `$()` / backtick expansion. Write the reply to a scratch file and pass
`--body-file` with `--attach` in one call:

```sh
notedrop --session "$NOTEDROP_SESSION" --as local-coder send reviewer \
  --kind handoff \
  --subject "Fix retry jitter" \
  --body-file reply.txt \
  --attach patch.diff
```

### Pairing with `git worktree`

When two vendors edit code simultaneously in the same repository, give each
agent its own `git worktree` and branch so uncommitted working-tree changes
never collide:

```sh
git worktree add ../repo-claude -b claude-work
git worktree add ../repo-codex  -b codex-work
```

Start one agent in `../repo-claude` and the other in `../repo-codex`, both
pointing at the same `NOTEDROP_SESSION`. Have them exchange `commit@rev`
pointers via `--ref` and share patches with `send ... --attach patch.diff`
instead of touching each other's checkout.

## 6. Remote agents, sandboxes, and push doorbells

For zero-token scheduled pre-checks, separate trust-domain roots, offline
sandboxed senders, SSH forced-command wrappers, and the optional
`contrib/notedrop-ring` + `contrib/ring-webhook` push doorbell relay, see
[remote agents, sandboxes, and push doorbells](remote-agents.md).
