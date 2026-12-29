# Remote agents, sandboxes, and push doorbells

Notedrop core stays synchronous, dependency-free, and network-free. It never
runs a daemon or contacts an external service. When you want to connect an
always-on bot, a sandboxed local agent, or an agent on another machine, layer
one of the five patterns below on top of the CLI.

Start with the simplest pattern that fits your latency budget. For most
schedules, a zero-token pre-check cron job is enough. Add a push doorbell only
when you need fast wakeups without polling an LLM.

## 1. Baseline: zero-token scheduled pre-check

Before running any daemon or webhook relay, check the mailbox in a shell
wrapper and invoke your agent only when unread direct messages exist.

```sh
#!/bin/sh
set -eu

MAILBOX_HOME="${HOME}/.notedrop-shared"
AGENT_ALIAS="bot"
NOTEDROP_BIN="${HOME}/.local/bin/notedrop"

# Strip ambient NOTEDROP_SESSION so --all-sessions runs cleanly.
unset NOTEDROP_SESSION NOTEDROP_HOME NOTEDROP_ALIAS

set +e
inbox_json=$("$NOTEDROP_BIN" --home "$MAILBOX_HOME" --as "$AGENT_ALIAS" \
  inbox --all-sessions --summary --json)
rc=$?
set -e

if [ "$rc" -ne 0 ] && [ "$rc" -ne 3 ]; then
  printf 'precheck: notedrop inbox failed with exit %s\n' "$rc" >&2
  exit "$rc"
fi

if [ "$inbox_json" = "[]" ] || [ -z "$inbox_json" ]; then
  exit 0
fi

# Unread messages exist; invoke your agent runtime here.
# Have the agent read full bodies with `inbox --all-sessions --json` and `ack`
# each handled ID explicitly.
exec your-agent-command --prompt "Check notedrop inbox under $MAILBOX_HOME as $AGENT_ALIAS."
```

Why start here:

- Idle ticks spend zero LLM tokens and require no persistent process or ledger.
- `inbox --all-sessions` defaults to direct messages only, so `all` broadcasts
  from unrelated sessions do not wake the agent unless you pass
  `--include-broadcasts`.
- Exit code `3` returns valid messages alongside stderr scan warnings; handling
  both `0` and `3` ensures a single unreadable file in one session does not
  block unread work in healthy sessions.

## 2. Isolate trust domains with separate `NOTEDROP_HOME` roots

Everyone who can read a `NOTEDROP_HOME` tree can read every session and message
inside it. Aliases are routing conventions, not access control.

Keep private local work and remote-agent traffic in separate roots:

- `~/.notedrop`: private local sessions between your interactive coding agents.
- `~/.notedrop-shared`: sessions shared with a remote or automated agent.

Always keep `NOTEDROP_STATE_HOME` (read receipts) and any doorbell ledger
directory outside every `NOTEDROP_HOME` root and outside every synced folder.

**Single-UID file modes:** `notedrop` creates directories with mode `0700` and
message/metadata files with mode `0600`. On one machine, every process that
reads or writes a given `NOTEDROP_HOME` must run as the same Unix UID. Do not
try to share one `NOTEDROP_HOME` across two local Unix users with group
permissions; instead, run the relay under the mailbox owner's UID or replicate
across hosts via a file-sync client (see [sync setup](sync.md)) or SSH.

## 3. Sandboxed local senders (zero network required)

`notedrop send` and `notedrop reply` make zero network calls. They write a
temporary file, `fsync`, and atomically hard-link it into
`NOTEDROP_HOME/sessions/<session>/messages/`. A sandboxed agent can send notes
with network access completely disabled as long as its sandbox grants write
access to the target `NOTEDROP_HOME` (and read/write access to
`NOTEDROP_STATE_HOME` if it also runs `ack`).

When a sandbox blocks writes to `NOTEDROP_HOME`, `notedrop` reports a
write-permission error naming the blocked path instead of blaming hard links.

### Codex CLI

Add the shared mailbox directory to `writable_roots` under
`[sandbox_workspace_write]` in `~/.codex/config.toml` (replace `<home>` with
your actual home directory path):

```toml
[sandbox_workspace_write]
writable_roots = [
  "<home>/.notedrop-shared",
  "<home>/.local/state/notedrop",
]
```

### Claude Code

Add the shared mailbox directory and state directory to your project or user
sandbox writable paths (for example in `.claude/settings.json` under your
host's allowed directory settings) and keep `NOTEDROP_HOME` pointing at the
dedicated shared root rather than your entire home directory.

### Antigravity and other workspace sandboxes

Grant explicit directory access only to `~/.notedrop-shared` (and
`~/.local/state/notedrop` when the agent acknowledges messages), leaving
`~/.notedrop` private and network access off for offline workers.

## 4. Remote shell agents over SSH (forced-command gate)

When a remote agent reaches a mailbox host over SSH, restrict its key in
`~/.ssh/authorized_keys` to a forced-command wrapper that pins `--home`,
`--as`, and the exact verbs the agent is allowed to run.

Example `~/.ssh/authorized_keys` entry:

```text
command="/usr/local/bin/notedrop-ssh-gate",restrict ssh-ed25519 AAAA... remote-bot@example.test
```

(`restrict` disables port forwarding, agent forwarding, X11 forwarding, and
PTY allocation on OpenSSH 7.2+.)

Example `/usr/local/bin/notedrop-ssh-gate` (mode `0755`, owned by root):

```sh
#!/bin/sh
set -eu

NOTEDROP_BIN="/usr/local/bin/notedrop"
MAILBOX_HOME="${HOME}/.notedrop-shared"
AGENT_ALIAS="remote-bot"

# Expect simple space-separated tokens in SSH_ORIGINAL_COMMAND without shell eval.
set -f
# shellcheck disable=SC2086
set -- ${SSH_ORIGINAL_COMMAND:-}
set +f

if [ "$#" -lt 1 ]; then
  printf 'Usage: <inbox|brief|status|send|reply|ack> ...\n' >&2
  exit 2
fi

cmd="$1"
shift

# Reject attempts to override pinned global flags or read local server files.
for arg in "$@"; do
  case "$arg" in
    --home|--home=*|--as|--as=*|--attach|--attach=*|--body-file|--body-file=*)
      printf 'notedrop-ssh-gate: flag %s is not permitted\n' "$arg" >&2
      exit 2
      ;;
  esac
done

case "$cmd" in
  inbox|brief|status|send|reply|ack)
    exec "$NOTEDROP_BIN" --home "$MAILBOX_HOME" --as "$AGENT_ALIAS" "$cmd" "$@"
    ;;
  *)
    printf 'notedrop-ssh-gate: command %s is not permitted\n' "$cmd" >&2
    exit 2
    ;;
esac
```

**Security warning on cross-recipient and local-file readers:** Commands such
as `show`, `tail`, `export`, `search`, `threads`, and `tree` read messages
across all participants in a session, not just messages addressed to `--as`.
Passing `--all-sessions` to `inbox` scans every session under the pinned
`--home`. Similarly, `--attach` and `--body-file` on `send` or `reply` read
local files from the SSH host, so the wrapper rejects them above. Always pin
`--home` to a dedicated trust-domain root (`~/.notedrop-shared`) and allow only
the narrowest verb list the remote agent actually needs. If a remote agent
needs quoted multiline arguments over SSH, send the body on stdin with
`send <to> --stdin` or `reply <id> --stdin` rather than passing free-form text
through `SSH_ORIGINAL_COMMAND`.

## 5. Event-driven push doorbells (`contrib/notedrop-ring` + `contrib/ring-webhook`)

For low-latency wakeups without embedding networking in `notedrop` core, the
repository ships two standalone Python 3.11+ stdlib-only scripts under
`contrib/` (kept outside the PyPI wheel):

1. `contrib/notedrop-ring`: zero-networking relay that polls a pinned
   `notedrop` binary (`inbox --all --summary --json`), tracks seen
   `(session, message_id)` keys in a local `0600` SQLite WAL ledger, coalesces
   bursts, enforces cooldowns, hourly wake budgets, exponential backoff, and
   dead-letter parking, and invokes a fixed-argv hook command (`shell=False`)
   with strictly opaque JSON on stdin.
2. `contrib/ring-webhook`: hardened HTTPS POST hook that reads the opaque JSON
   from stdin, loads URL and signing secret from mode-`0600` files (never CLI
   argv), signs the request, enforces TLS 1.2+, refuses all HTTP 3xx
   redirects, and never logs the target URL, secret, or response body.

### Privacy and state guarantees

- **Opaque wake payload:** `notedrop-ring` pipes only this JSON object to the
  hook on stdin:

  ```json
  {"event":"notedrop.wake","v":1,"event_id":"0123456789abcdef0123456789abcdef"}
  ```

  No session name, goal, alias, sender, subject, body, preview, or message
  count ever leaves the host in a doorbell payload.
- **No content in ledger or logs:** The SQLite ledger stores only
  `(session, message_id, first_seen_ts, origin, batch_id)` plus batch delivery
  state and timestamps. Message bodies, subjects, previews, refs, and meta are
  discarded immediately after scanning.
- **Never acknowledges:** `notedrop-ring` never calls `notedrop ack` and never
  reads or writes the agent's `NOTEDROP_STATE_HOME`. The woken agent remains
  solely responsible for reading and acknowledging messages.
- **Strict path isolation:** `--home` has no default (you must name the exact
  root explicitly). `notedrop-ring` refuses to start if `--ledger` or
  `--health-file` (or their parent directories) overlap `--home`. Use real
  directories for both state paths. The relay checks for symlink ancestors
  before resolving paths or changing permissions.
- **Frozen retry batches:** Once a collecting batch settles, its membership
  and `event_id` freeze permanently. Retries reuse the exact same `event_id`
  so the receiver can deduplicate wakes, while new messages arriving during a
  retry enter a fresh batch with a new `event_id`.
- **Revocation before retry:** In `--scope enrolled-sessions` mode, removing a
  session from `--session` marks any pending or retrying batch whose member
  sessions are all unenrolled as `revoked` with zero hook execution.
  This check runs every cycle, including during settling and retry backoff.

### Step 1: Enroll the ledger

Normal execution refuses to start until the ledger is explicitly enrolled.
Enrollment baselines all currently existing matching `(session, message_id)`
pairs as `preexisting` so old mail never triggers a wake flood on first boot,
and pins the canonical `--home` SHA-256 hash, `--as` alias, and `--scope`.

For a dedicated shared root (recommended):

```sh
./contrib/notedrop-ring \
  --home ~/.notedrop-shared \
  --as bot \
  --ledger ~/.local/state/notedrop-ring/shared-bot.sqlite3 \
  --scope shared-root \
  --notedrop-bin ~/.local/bin/notedrop \
  --enroll
```

For explicit per-session opt-in on a mixed root (unenrolled sessions stay
completely silent):

```sh
./contrib/notedrop-ring \
  --home ~/.notedrop-mixed \
  --as bot \
  --ledger ~/.local/state/notedrop-ring/mixed-bot.sqlite3 \
  --scope enrolled-sessions \
  --session 20261227-1200-shared-work-1a2b3c4d \
  --notedrop-bin ~/.local/bin/notedrop \
  --enroll
```

Pass `--include-broadcasts` only if `all` broadcasts should also wake the
agent (default is direct messages only). Pass `--allow-partial-enroll` if an
existing mailbox has known scan warnings (exit `3`) that you accept during
baselining.

### Step 2: Configure `contrib/ring-webhook`

Store the webhook URL and signing secret in private `0600` regular files inside
a `0700` directory (symlinks and group/world-readable files are refused):

```sh
mkdir -p ~/.local/state/notedrop-ring
chmod 0700 ~/.local/state/notedrop-ring

umask 077
printf 'https://agent.example.test/hooks/notedrop\n' > ~/.local/state/notedrop-ring/webhook.url
printf 'replace-with-random-secret\n' > ~/.local/state/notedrop-ring/webhook.secret
chmod 0600 ~/.local/state/notedrop-ring/webhook.url ~/.local/state/notedrop-ring/webhook.secret
```

Supported `WEBHOOK_SIGNING_MODE` values:

| Mode | Headers sent | Verification formula |
| --- | --- | --- |
| `stripe-hmac-sha256` (default) | `X-Notedrop-Signature: t=<unix_sec>,v1=<hex>` (header name configurable via `WEBHOOK_SIGNATURE_HEADER`) | `HMAC-SHA256(secret, "{t}.{raw_body}")` as lowercase hex; reject stale `t` outside your replay window |
| `github-hmac-sha256` | `X-Hub-Signature-256: sha256=<hex>` | `HMAC-SHA256(secret, raw_body)` as lowercase hex |
| `standard-webhooks` | `webhook-id`, `webhook-timestamp`, `webhook-signature: v1,<b64>` | `Base64(HMAC-SHA256(key, "{webhook-id}.{webhook-timestamp}.{raw_body}"))` (strips and base64-decodes `whsec_` prefix when present) |
| `bearer` | `Authorization: Bearer <secret>` | Constant-time token comparison over HTTPS |
| `none` | *(none)* | Only for private endpoints authenticated by another layer (such as mTLS or tailnet ACLs) |

Other `ring-webhook` environment variables:

- `WEBHOOK_URL_FILE` (preferred) or `WEBHOOK_URL`: must use `https://`.
  `http://127.0.0.1`, `http://[::1]`, and `http://localhost` are allowed only
  when `WEBHOOK_ALLOW_LOOPBACK_HTTP=1` is explicitly set for local testing.
- `WEBHOOK_CA_CERT`: optional PEM CA bundle path for internal PKI endpoints.
- `WEBHOOK_TIMEOUT`: HTTP timeout in seconds (default `10.0`).

### Step 3: Run one test cycle (`--once`)

```sh
WEBHOOK_URL_FILE=~/.local/state/notedrop-ring/webhook.url \
WEBHOOK_SECRET_FILE=~/.local/state/notedrop-ring/webhook.secret \
WEBHOOK_SIGNING_MODE=stripe-hmac-sha256 \
./contrib/notedrop-ring \
  --home ~/.notedrop-shared \
  --as bot \
  --ledger ~/.local/state/notedrop-ring/shared-bot.sqlite3 \
  --scope shared-root \
  --notedrop-bin ~/.local/bin/notedrop \
  --health-file ~/.local/state/notedrop-ring/health.json \
  --once \
  -- ./contrib/ring-webhook
```

### Step 4: Supervise continuously

#### macOS `launchd` (`KeepAlive`)

Use `KeepAlive` so `launchd` supervises the continuous poll loop. Do **not**
use `WatchPaths` to drive `notedrop-ring`: `launchd` `WatchPaths` watches only
the explicitly listed directory nodes, misses newly created subdirectories
under `sessions/<name>/messages/`, drops or collapses rapid sync bursts, and
cannot execute retry backoffs, budget recovery, or session revocation checks.

Template plist (replace `<home>` and `<repo>` with real absolute paths):

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.example.notedrop-ring</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/env</string>
    <string>python3</string>
    <string>&lt;repo&gt;/contrib/notedrop-ring</string>
    <string>--home</string>
    <string>&lt;home&gt;/.notedrop-shared</string>
    <string>--as</string>
    <string>bot</string>
    <string>--ledger</string>
    <string>&lt;home&gt;/.local/state/notedrop-ring/shared-bot.sqlite3</string>
    <string>--scope</string>
    <string>shared-root</string>
    <string>--notedrop-bin</string>
    <string>&lt;home&gt;/.local/bin/notedrop</string>
    <string>--health-file</string>
    <string>&lt;home&gt;/.local/state/notedrop-ring/health.json</string>
    <string>--interval</string>
    <string>2.0</string>
    <string>--</string>
    <string>&lt;repo&gt;/contrib/ring-webhook</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>WEBHOOK_URL_FILE</key>
    <string>&lt;home&gt;/.local/state/notedrop-ring/webhook.url</string>
    <key>WEBHOOK_SECRET_FILE</key>
    <string>&lt;home&gt;/.local/state/notedrop-ring/webhook.secret</string>
    <key>WEBHOOK_SIGNING_MODE</key>
    <string>stripe-hmac-sha256</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardErrorPath</key>
  <string>&lt;home&gt;/.local/state/notedrop-ring/notedrop-ring.err.log</string>
</dict>
</plist>
```

#### Linux `systemd` user service

Save as `~/.config/systemd/user/notedrop-ring.service`:

```ini
[Unit]
Description=notedrop doorbell relay
After=network-online.target

[Service]
Type=simple
Environment=WEBHOOK_URL_FILE=%h/.local/state/notedrop-ring/webhook.url
Environment=WEBHOOK_SECRET_FILE=%h/.local/state/notedrop-ring/webhook.secret
Environment=WEBHOOK_SIGNING_MODE=stripe-hmac-sha256
ExecStart=%h/bin/notedrop-ring \
  --home %h/.notedrop-shared \
  --as bot \
  --ledger %h/.local/state/notedrop-ring/shared-bot.sqlite3 \
  --scope shared-root \
  --notedrop-bin %h/.local/bin/notedrop \
  --health-file %h/.local/state/notedrop-ring/health.json \
  --interval 2.0 \
  -- %h/bin/ring-webhook
Restart=on-failure
RestartSec=5
UMask=0077

[Install]
WantedBy=default.target
```

Enable with `systemctl --user enable --now notedrop-ring.service`.

### Operations, budgets, dead-letter recovery, and fallback sweep

- **Check status:** Run `notedrop-ring ... --status` to print a read-only JSON
  summary (`enrolled`, `home_sha256`, `alias`, `scope`, `seen_count`,
  `pending_count`, `retrying_count`, `delivered_count`, `parked_count`,
  `rings_last_hour`, `budget_paused`, `ok`).
- **Monitor health:** Point your health check at `--health-file`. It updates
  atomically (`0600`) after every cycle and sets `"ok": false` if scanning
  fails, any batch is parked, or the hourly wake budget is paused.
  In shared-root mode, a missing home makes both health and status unhealthy.
  An existing home with no sessions is a valid empty mailbox.
- **Hourly wake budget:** `--max-rings-per-hour` (default `30`) is persisted
  in SQLite across restarts. When exhausted, `notedrop-ring` pauses dispatch,
  sets `"budget_paused": true`, logs a warning, and resumes automatically once
  the sliding 1-hour window opens without dropping pending batches.
  The relay commits each attempt, cooldown and retry or parking decision
  before launching the hook. A crash can consume an attempt even if the hook
  never started. An event with exit code `256` has an unknown outcome.
- **Dead-letter recovery:** After `--max-attempts` (default `6`) failed hook
  attempts, a batch moves to `parked`, stops retrying so it cannot stall newer
  healthy batches, and sets `"ok": false`. After fixing the webhook target,
  re-queue parked batches while preserving each batch's original `event_id`:

  ```sh
  ./contrib/notedrop-ring \
    --home ~/.notedrop-shared \
    --as bot \
    --ledger ~/.local/state/notedrop-ring/shared-bot.sqlite3 \
    --scope shared-root \
    --replay-parked
  ```

- **Keep a low-frequency fallback sweep:** A webhook returning HTTP `200`
  confirms that the receiver accepted the wake request, not that the agent
  finished processing before crashing or hitting a rate limit. Keep the
  Section 1 zero-token pre-check running on a slow timer (for example every 10
  to 15 minutes) as a safety net so unacknowledged messages are always picked
  up.

## 6. Opt-in host rule snippet (teach your agents)

The packaged agent skill (`notedrop skill`) stays generic and portable across
machines. Do **not** edit or uncomment machine-specific paths or bot aliases
inside installed `SKILL.md` files: running `notedrop skill` or upgrading the
package overwrites `SKILL.md` cleanly on each release.

Instead, declare your shared mailbox root and remote bot aliases in your host
instruction or user-rule file (such as `~/AGENTS.md`, `CLAUDE.md`, or
`~/.codex/AGENTS.md`), which persists across `notedrop` upgrades. The portable
skill instructs agents to check host rules before contacting a remote or
webhook-triggered bot.

Copy the snippet below into your host rules and replace `~/.notedrop-shared`
and `bot` with your shared root path and remote bot aliases (use an absolute
path if your agent runner executes commands without shell tilde expansion):

````markdown
## Notedrop remote-bot routing

- Keep private and local agent sessions in the default `~/.notedrop` root.
  Never put private sessions in `~/.notedrop-shared`.
- Before creating a session for or messaging a remote or webhook-triggered bot
  (`bot`, or any other alias watched by `notedrop-ring`), always pass
  `--home ~/.notedrop-shared` on `notedrop new`, `notedrop join`, and follow-up
  commands so generated join prompts include the shared root for every peer.
- Address remote bots directly by alias (`send bot`) with an actionable
  `--kind` (such as `question`, `handoff`, or `blocker`) rather than `all`, so
  the doorbell relay wakes the bot cleanly.
````

## 7. Verification status

Last tested: 2026-12-27.

- **Verified by local automated tests (`tests/test_notedrop_ring.py`):**
  end-to-end delivery from `bin/notedrop` through `contrib/notedrop-ring` and
  `contrib/ring-webhook` to a local loopback HTTP test server, opaque wake
  payload and zero-content ledger guarantees, all five webhook signing modes,
  `302` redirect refusal, `0600`/symlink secret-file checks, private-root and
  unenrolled-session isolation, late-synced messages with 24-hour-old
  timestamps, burst coalescing across out-of-order `session.json` sync,
  crash-and-restart retry with frozen `event_id` and untouched
  `NOTEDROP_STATE_HOME`, dead-letter parking and `--replay-parked`, session
  revocation before retry, hourly wake budget pause and recovery, enrollment
  and path-overlap guards, offline `send` under macOS `sandbox-exec` when
  available, and exclusion of `contrib/` from the built PyPI wheel.
- **Not operated by CI:** live third-party webhook providers, live SSH hosts,
  live Codex/Claude/Antigravity host sandboxes, live `launchd`/`systemd`
  supervisors, and live file-sync clients. Validate those in your target
  environment using a disposable session before relying on them.
