# File protocol v1

Notedrop stores messages as immutable UTF-8 JSON files. Any tool can read the
documented format. The CLI creates files; it does not migrate or repair them.

## Session

```text
<NOTEDROP_HOME>/sessions/YYYYMMDD-HHMM-slug-8hex/
  session.json
  SESSION.md
  AGENTS.md
  messages/
    <32-hex-message-id>.json
  artifacts/                      # created on demand by `attach`
    <64-hex-sha256>-<safe-name>   # legacy <16-hex-sha256>-<safe-name> readable read-only
```

The prefix uses local time, and the random suffix reduces cross-machine name
collisions. Local collisions are retried. Slugs are 1-40 lowercase ASCII
letters, digits, or hyphens, starting and ending in a letter or digit.
Name timestamps are labels, not synchronization clocks.

`session.json` contains exactly `v` (integer 1), `name`, `created` (Unix epoch
milliseconds), and `goal` (UTF-8 text, at most 64 KiB). It is published last
during creation. Remote sync can still deliver these files in any order.
Missing metadata or a missing messages directory is an operational error;
the reader can retry once synchronization completes. `ls` and
`inbox --all-sessions` report invalid sessions and continue reading valid
ones with exit code 3.

`SESSION.md` records the initial goal and labeled fields for any unspecified
deliverable and success criteria. Record subsequent decisions in messages.
`AGENTS.md` is self-contained. Sessions contain only ordinary regular files
(no symlinks). No file depends on a relative path back to the code repository.

## Message

The CLI publishes schema `v: 3` messages (requiring notedrop `0.4.0+` to read)
and preserves read-only compatibility with existing `v: 1` (string `to`,
omitting `kind`, `subject`, `refs`, and `meta`) and `v: 2` (omitting `meta`)
messages without ever rewriting published files.

```json
{
  "v": 3,
  "id": "0195012345677abc8def0123456789ab",
  "session": "20260101-1200-demo-collab-1a2b3c4d",
  "ts": 1767268800000,
  "from": "alice",
  "to": ["bob", "carol"],
  "thread": "0195012345677abc8def0123456789ab",
  "in_reply_to": null,
  "kind": "question",
  "subject": "Compare discovery and client findings",
  "refs": ["src/client.py@a1b2c3d"],
  "meta": {"phase": "review", "task": "client-audit"},
  "body": "What worked, and where is the evidence?"
}
```

All fields are required; unknown fields or versions are rejected. Timestamps
are integer Unix epoch milliseconds between 1970 and the end of year 9999.
The CLI creates time-sortable RFC 9562 UUIDv7 IDs; readers accept any 32
lowercase hex characters for message, thread, and parent IDs. New threads use
their first message's ID. Replies address the explicit parent's author (or all
participants with `reply --all`, preserving `["all"]` on broadcasts) and
preserve its thread ID. `send --thread ID` can add to a thread whose root is
not available locally. A reader does not reject an otherwise valid reply
because its parent is missing. Display ordering uses `(ts, id)` within a session and `(ts, id, session)`
across sessions in `inbox --all-sessions`, and is not causal ordering.

Aliases match `^[a-z0-9][a-z0-9._-]{0,63}$`. `to` is a non-empty list of 1 to
64 unique recipient aliases; `["all"]` is reserved for broadcasts and cannot
be combined with specific aliases. Own broadcasts are excluded from the
sender's inbox. A direct message including yourself in `to` is allowed. In
`inbox --all-sessions`, direct messages only are returned by default so
broadcasts from unrelated sessions do not appear unless
`--include-broadcasts` is explicitly passed. The
sender always comes from the resolved CLI identity. That convention does not
prevent impersonation outside the CLI.

`kind` is one of `note`, `question`, `handoff`, `decision`, `blocker`, or
`closeout`. `subject` is `null` or a nonblank single-line UTF-8 string of at
most 200 bytes. `refs` is a list of 0 to 32 nonblank single-line UTF-8 strings
of at most 512 bytes each. `meta` is a JSON object mapping 0 to 16 keys
matching `^[a-z][a-z0-9._-]{0,63}$` to nonblank single-line UTF-8 string values
of at most 256 bytes each, stored with keys sorted deterministically (`{}` when
no metadata is supplied).

Bodies must be nonblank and at most 65,536 UTF-8 bytes. Stdin (`--stdin`) and
`--body-file PATH` preserve newlines; specify one explicitly (or pass a body
argument). The entire JSON file is bounded to 512 KiB before parsing, allowing
JSON escaping overhead. Duplicate JSON keys, nonfinite numbers, invalid UTF-8,
deep parse failures, and non-regular files are diagnosed. Hidden files and
names not ending in `.json` are ignored.

Readers inspect all other `.json` files, including provider-renamed copies.
Identical validated records with one ID (including retries that match on every
field except `ts`) appear once, deduplicated deterministically by keeping the
earliest `ts`. A v2 record compares equal to an otherwise identical v3
record with empty `meta`. Both files retain their original schema. Any other
disagreement on schema version or a field other than
`ts` under the same ID excludes that ID. A diagnostic listing the
conflicting filenames is emitted. Invalid
files remain untouched and are retried on the next invocation. A snapshot
with skipped records returns exit code 3 while retaining valid output.

## Artifacts

`attach PATH` publishes an immutable, content-addressed regular file under
`sessions/<session>/artifacts/<sha256>-<safe-name>` (full 64-hex SHA-256 digest
and lowercased sanitized basename, at most 5 MiB) using the same exclusive
atomic publication as messages. Existing legacy 16-hex artifacts remain readable
and listable without migration; `fetch` verifies the full 64-hex digest on new
artifacts and the 16-hex prefix on legacy ones. Re-attaching identical bytes
under the same sanitized name is idempotent. `send --attach PATH` and
`reply --attach PATH` publish immutable artifacts using the same `attach`
contract and append their `artifact:...` references to `refs`. `artifacts` lists
regular artifact files without following symlinks, and `fetch` reads them via
`O_NOFOLLOW`. `doctor` checks the digest of every artifact and reports those that
a message names but that are not in the session, which is normal while they sync.

## Publication

The writer exclusively creates a private `.tmp` file inside the messages
directory. It writes, flushes, and fsyncs the content, then uses `os.link` to
add the final filename atomically. Unlike replacement, this operation fails
if the destination already exists, including a symlink. It fsyncs the
directory and removes the temporary name. Published content is never edited.

The temporary and final names briefly refer to the same completed file.
Persistent hard links are not part of the replicated format. A sync client
only needs to copy ordinary regular files. After a crash, leftover `.tmp`
files are ignored (and reported by `doctor`). The CLI does not remove unknown
temporary files because another process could still own them.

When `--key TOKEN` is supplied to `send` or `reply`, the CLI derives a
deterministic 32-hex ID with `hashlib.sha256(payload).hexdigest()[:32]`.
`payload` is the UTF-8 encoding of `notedrop:v2:key`, a NUL byte, the session
name, a NUL byte, the sender, a NUL byte, and the key. It checks validated
records by ID across the messages directory (including provider-renamed
copies) before publishing. If that message already exists with identical
content fields (`from`, `to`, `thread`, `in_reply_to`, `kind`, `subject`,
`refs`, `meta`, `body`), including pre-0.4.0 records with legacy 16-hex or
raw-case attachment refs and `v: 2` records when `meta` is empty, the CLI
returns the existing record idempotently without modifying published files; if
two identical retries publish copies differing only in `ts`, readers
deduplicate them deterministically by earliest `ts`. If the key was reused for
different content or refers to a conflicted ID, the CLI fails with exit code
`2`.

A crash or conflicting publication after attachment publication can leave
unreferenced immutable artifacts. Retrying identical content can reuse them.

Directory descriptors and `O_NOFOLLOW` prevent following symlinks beneath
configured data and state roots. Regular-file checks and nonblocking opens
also avoid treating devices or FIFOs as messages. Configured roots themselves
are resolved explicitly, allowing a user-chosen path through a symlink.
`fetch -o PATH` writes via `O_NOFOLLOW` and `O_EXCL` by default, refusing to
overwrite an existing file unless `--force` is supplied. Both modes refuse
destinations inside the configured data or state root, including paths through
symlinks. A directory containing `session.json` and `messages/` also protects
its entire subtree when fetching from a different data root.

If a filesystem cannot publish safely, the command fails without a fallback
that replaces existing files. If an error occurs after publication, the
diagnostic identifies that uncertainty. Inspect the message before retrying.
An interruption or lost stdout can also leave a successfully published file.
There is no exactly-once send retry contract or remote-delivery guarantee.
fsync is not a promise against every hardware failure or provider behavior.

## Acknowledgements

The local state tree is:

```text
<NOTEDROP_STATE_HOME>/<sha256-of-resolved-data-root>/<session>/<alias>/<message-id>
```

Each acknowledgement is an empty regular file created exclusively. This
makes overlapping acknowledgements idempotent without a shared set rewrite.
Receipt paths must not be symlinks. Invalid receipts produce diagnostics and
leave the corresponding message unread. `ack` validates every requested ID
against valid, locally available messages addressed to the selected reader.
If a disk error interrupts a multi-ID ack, a subset may exist; retrying the
same IDs is safe. On a partial batch error, stderr lists receipts written or
verified before failure. If directory sync fails, durability is uncertain.
An explicit retry syncs the directory even if all receipts already exist.

`inbox`, `wait`, `tail`, `show`, `reply`, `status`, `brief`, `threads`, `tree`,
`search`, `doctor`, and `export` do not acknowledge.
Only `wait` needs local coordination state. It takes a nonblocking exclusive
lock on `<state_home>/<root_id>/<session>/.claims/<alias>/` while waiting.
A second waiter with the same local identity exits 2. Empty directories
remain after exit, but the lock releases on close or process death. `join`
checks active waits, local receipt directories and message participants
without reserving the alias, and a wait that starts during that check is not
refused. Time spent waiting for a join probe counts toward `--timeout`.
Warnings are advisory. Separate state roots
and other machines cannot see the lock. Use distinct aliases for each agent.

Wait polls message files. External receipt changes alone do not trigger a
rescan until another message change or the final timeout check. Once wait
starts emitting its result, interruption cannot change the selected exit code.

Changing the local data-root path or local state directory creates a separate
reader namespace, so messages can appear unread again. Sync only the data
tree, not the state tree. The CLI rejects state at or beneath the data root;
it cannot discover whether an external application also syncs your state.

## Output and exits

`send` and `reply` print a message ID, or the full record with `--json`.
`inbox --json` prints an array (and `--summary --json` includes `"session"`
for each item; `inbox --all-sessions` text output also shows each message's
session name). `show ID --json` prints one message object.
`whoami --json` prints values and sources.
Read diagnostics go to stderr (`doctor` writes its structured report and issues
to stdout). Terminal inbox output escapes control characters.
Markdown export indents bodies as literal text, keeping peer Markdown from
changing transcript structure. JSONL export retains message records. Both
exports cover the whole locally available session, regardless of receipts,
unless `--thread ID` selects only messages whose `thread` field equals ID.
Source references remain in the bodies; the CLI never fetches them.

`show ID` and `export --thread ID` require full 32-character lowercase hex
IDs. They need no alias and can read messages between any participants.
Both use the same complete validated scan as unfiltered export, retaining
duplicate/conflict handling, ordering, and warnings even for unrelated files.
Filtering reduces output, not scan cost. A missing root does not prevent a
thread export from returning replies already present locally.

An empty thread export succeeds: JSONL emits nothing, and Markdown emits a
snapshot header with the requested thread ID. This does not prove the thread
is complete or nonexistent remotely. `show` exits 2 with no stdout if its
message is missing, invalid, or conflicted; scan warnings still go to stderr.
A valid result with scan warnings returns 3, including an empty thread export.

- 0: operation succeeded, including an empty inbox, valid message(s) delivered
  by `wait`, and completed `send`, `reply`, or `ack` writes (any unrelated scan
  warnings still go to stderr).
- 2: invalid input or operational failure. A write error after publication
  reports that the final file may already exist.
- 3: usable but incomplete read/diagnostic results (`inbox`, `show`, `export`,
  `status`, `brief`, `threads`, `tree`, `search`, `doctor`, `artifacts`, `ls`,
  non-follow `tail`), or `wait` waking solely because a newly arrived file
  remained unreadable after settling with no valid messages delivered; read
  commands explain omitted records on stderr, while `doctor` writes its
  structured report and issues to stdout.
- 4: `wait` timed out with no matching unread messages, or timed out before
  every peer listed in `--expect` delivered an unread message (when `--expect`
  is used, any partial unread messages that arrived are still written to stdout
  and missing peers are reported on stderr).
- 130: interruption (`SIGINT`); check for publication before retrying a write.
- 143: termination (`SIGTERM`); clean shutdown for cancelled background waits.

`send`, `reply`, and `ack` return `0` when the requested write or
acknowledgement completes, even if unrelated malformed files exist in the
session (diagnostics still go to stderr). Receiving a message ID or JSON object
on stdout confirms local publication. Never treat every nonzero exit as a failed
send.

The Python storage module is internal. This document and the CLI are the v1
interoperability contract.
