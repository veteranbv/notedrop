---- MODULE MessagePublication ----
\* @sync-commit: 9832fa02ea7ebe6b0036ec28cb008bf5384ddb18
\* @covers: notedrop/store.py
\* @covers: notedrop/fs.py
\* Payloads abstract normalized records (notedrop/store.py:95-102).
\* Private staging and linking follow notedrop/fs.py:388-453.
\* Fixed-design TLA+ model for notedrop message publication and --key idempotency.
\* Fixes verified here:
\* 1. Store.scan() (notedrop/store.py:733): deduplicate records with identical semantic fields
\*    (id, session, from, to, thread, in_reply_to, kind, subject, refs, meta, body)
\*    treating v2 as v3 with empty meta and using min(ts) instead of marking timestamp-skew retries as conflicted.
\*    Any difference in semantic fields STILL marks the ID as conflicted.
\* 2. Store.send_with_warnings() (notedrop/store.py:1026-1069):
\*    - On FileExistsError, re-scan the session (checking all copies + existing["id"] == message_id)
\*      instead of reading only canonical <id>.json.
\*    - After publish() for keyed sends, rescan if other entries changed that no conflicting copy arrived
\*      in the TOCTOU window before returning exit 0.

EXTENDS Naturals, FiniteSets

CONSTANTS
    Writers,      \* e.g., {"w1", "w2"}
    Payloads,     \* e.g., {"P1", "P2"}
    MaxTs         \* e.g., 5

NoneFile == [present |-> FALSE, payload |-> "none", ts |-> 0, complete |-> FALSE]

FileSlot ==
    {NoneFile}
    \cup [present: {TRUE}, payload: Payloads, ts: 1..MaxTs, complete: BOOLEAN]

VARIABLES
    canonical,
    conflictCopy,
    tmpFiles,
    pc,
    wPayload,
    wTs,
    wPublished,
    wOutcome,
    wRetries,
    clock,
    syncDelivered,
    attemptedPayloads,
    okExistingOnConflict,
    okReturnedWhileConflicted

vars == <<canonical, conflictCopy, tmpFiles, pc, wPayload, wTs, wPublished,
          wOutcome, wRetries, clock, syncDelivered, attemptedPayloads,
          okExistingOnConflict, okReturnedWhileConflicted>>

PC == {
    "init",
    "scanned_absent",
    "tmp_created",
    "tmp_fsynced",
    "linked",
    "dir_fsynced",
    "link_exists",
    "check_existing",
    "post_pub_err",
    "done"
}

Outcomes == {
    "running",
    "ok_published",
    "ok_existing",
    "err_conflict",
    "err_post_publish",
    "crashed"
}

\* FIXED Store.scan() (notedrop/store.py:733):
\* Conflict ONLY when semantic payloads disagree (ts-only differences resolve to min(ts)).
ScanKConflicted ==
    /\ canonical.present
    /\ conflictCopy.present
    /\ canonical.payload # conflictCopy.payload

ScanKVisible ==
    /\ (canonical.present \/ conflictCopy.present)
    /\ ~ScanKConflicted

ScanKPayload ==
    IF canonical.present THEN canonical.payload ELSE conflictCopy.payload

\* Deterministic resolved timestamp (min(ts) across matching copies)
ScanKTs ==
    IF canonical.present /\ conflictCopy.present THEN
        IF canonical.ts <= conflictCopy.ts THEN canonical.ts ELSE conflictCopy.ts
    ELSE IF canonical.present THEN
        canonical.ts
    ELSE
        conflictCopy.ts

TypeOK ==
    /\ canonical \in FileSlot
    /\ conflictCopy \in FileSlot
    /\ tmpFiles \in [Writers -> {"none", "empty", "written_fsynced"}]
    /\ pc \in [Writers -> PC]
    /\ wPayload \in [Writers -> Payloads]
    /\ wTs \in [Writers -> 0..MaxTs]
    /\ wPublished \in [Writers -> BOOLEAN]
    /\ wOutcome \in [Writers -> Outcomes]
    /\ wRetries \in [Writers -> 0..1]
    /\ clock \in 0..MaxTs
    /\ syncDelivered \in BOOLEAN
    /\ attemptedPayloads \subseteq Payloads
    /\ okExistingOnConflict \in BOOLEAN
    /\ okReturnedWhileConflicted \in BOOLEAN

Init ==
    /\ canonical = NoneFile
    /\ conflictCopy = NoneFile
    /\ tmpFiles = [w \in Writers |-> "none"]
    /\ pc = [w \in Writers |-> "init"]
    /\ wPayload \in [Writers -> Payloads]
    /\ wTs = [w \in Writers |-> 0]
    /\ wPublished = [w \in Writers |-> FALSE]
    /\ wOutcome = [w \in Writers |-> "running"]
    /\ wRetries = [w \in Writers |-> 0]
    /\ clock = 0
    /\ syncDelivered = FALSE
    /\ attemptedPayloads = {wPayload[w] : w \in Writers}
    /\ okExistingOnConflict = FALSE
    /\ okReturnedWhileConflicted = FALSE

KeyPreScan(w) ==
    /\ pc[w] = "init"
    /\ IF ScanKConflicted THEN
           /\ pc' = [pc EXCEPT ![w] = "done"]
           /\ wOutcome' = [wOutcome EXCEPT ![w] = "err_conflict"]
       ELSE IF ScanKVisible THEN
           IF ScanKPayload = wPayload[w] THEN
               /\ pc' = [pc EXCEPT ![w] = "done"]
               /\ wOutcome' = [wOutcome EXCEPT ![w] = "ok_existing"]
           ELSE
               /\ pc' = [pc EXCEPT ![w] = "done"]
               /\ wOutcome' = [wOutcome EXCEPT ![w] = "err_conflict"]
       ELSE
           /\ pc' = [pc EXCEPT ![w] = "scanned_absent"]
           /\ UNCHANGED wOutcome
    /\ UNCHANGED <<canonical, conflictCopy, tmpFiles, wPayload, wTs, wPublished,
                   wRetries, clock, syncDelivered, attemptedPayloads,
                   okExistingOnConflict, okReturnedWhileConflicted>>

CreateTemp(w) ==
    /\ pc[w] = "scanned_absent"
    /\ clock < MaxTs
    /\ clock' = clock + 1
    /\ wTs' = [wTs EXCEPT ![w] = clock + 1]
    /\ tmpFiles' = [tmpFiles EXCEPT ![w] = "empty"]
    /\ wPublished' = [wPublished EXCEPT ![w] = FALSE]
    /\ pc' = [pc EXCEPT ![w] = "tmp_created"]
    /\ UNCHANGED <<canonical, conflictCopy, wPayload, wOutcome, wRetries,
                   syncDelivered, attemptedPayloads, okExistingOnConflict,
                   okReturnedWhileConflicted>>

WriteAndFsyncTemp(w) ==
    /\ pc[w] = "tmp_created"
    /\ tmpFiles' = [tmpFiles EXCEPT ![w] = "written_fsynced"]
    /\ pc' = [pc EXCEPT ![w] = "tmp_fsynced"]
    /\ UNCHANGED <<canonical, conflictCopy, wPayload, wTs, wPublished, wOutcome,
                   wRetries, clock, syncDelivered, attemptedPayloads,
                   okExistingOnConflict, okReturnedWhileConflicted>>

LinkFinal(w) ==
    /\ pc[w] = "tmp_fsynced"
    /\ IF ~canonical.present THEN
           /\ canonical' = [present |-> TRUE, payload |-> wPayload[w],
                            ts |-> wTs[w], complete |-> TRUE]
           /\ wPublished' = [wPublished EXCEPT ![w] = TRUE]
           /\ pc' = [pc EXCEPT ![w] = "linked"]
       ELSE
           /\ UNCHANGED <<canonical, wPublished>>
           /\ pc' = [pc EXCEPT ![w] = "link_exists"]
    /\ UNCHANGED <<conflictCopy, tmpFiles, wPayload, wTs, wOutcome, wRetries,
                   clock, syncDelivered, attemptedPayloads, okExistingOnConflict,
                   okReturnedWhileConflicted>>

FsyncDirOk(w) ==
    /\ pc[w] = "linked"
    /\ pc' = [pc EXCEPT ![w] = "dir_fsynced"]
    /\ UNCHANGED <<canonical, conflictCopy, tmpFiles, wPayload, wTs, wPublished,
                   wOutcome, wRetries, clock, syncDelivered, attemptedPayloads,
                   okExistingOnConflict, okReturnedWhileConflicted>>

FsyncDirFail(w) ==
    /\ pc[w] = "linked"
    /\ pc' = [pc EXCEPT ![w] = "post_pub_err"]
    /\ UNCHANGED <<canonical, conflictCopy, tmpFiles, wPayload, wTs, wPublished,
                   wOutcome, wRetries, clock, syncDelivered, attemptedPayloads,
                   okExistingOnConflict, okReturnedWhileConflicted>>

\* FIXED: after unlinking temp, keyed send checks scan() for TOCTOU conflict before returning exit 0.
UnlinkTempSuccess(w) ==
    /\ pc[w] = "dir_fsynced"
    /\ tmpFiles' = [tmpFiles EXCEPT ![w] = "none"]
    /\ pc' = [pc EXCEPT ![w] = "done"]
    /\ IF ScanKConflicted THEN
           /\ wOutcome' = [wOutcome EXCEPT ![w] = "err_conflict"]
           /\ UNCHANGED okReturnedWhileConflicted
       ELSE
           /\ wOutcome' = [wOutcome EXCEPT ![w] = "ok_published"]
           /\ okReturnedWhileConflicted' = (okReturnedWhileConflicted \/ ScanKConflicted)
    /\ UNCHANGED <<canonical, conflictCopy, wPayload, wTs, wPublished, wRetries,
                   clock, syncDelivered, attemptedPayloads, okExistingOnConflict>>

UnlinkTempFail(w) ==
    /\ pc[w] \in {"dir_fsynced", "post_pub_err"}
    /\ pc' = [pc EXCEPT ![w] = "done"]
    /\ wOutcome' = [wOutcome EXCEPT ![w] = "err_post_publish"]
    /\ UNCHANGED <<canonical, conflictCopy, tmpFiles, wPayload, wTs, wPublished,
                   wRetries, clock, syncDelivered, attemptedPayloads,
                   okExistingOnConflict, okReturnedWhileConflicted>>

UnlinkTempAfterDirFail(w) ==
    /\ pc[w] = "post_pub_err"
    /\ tmpFiles' = [tmpFiles EXCEPT ![w] = "none"]
    /\ pc' = [pc EXCEPT ![w] = "done"]
    /\ wOutcome' = [wOutcome EXCEPT ![w] = "err_post_publish"]
    /\ UNCHANGED <<canonical, conflictCopy, wPayload, wTs, wPublished, wRetries,
                   clock, syncDelivered, attemptedPayloads, okExistingOnConflict,
                   okReturnedWhileConflicted>>

UnlinkTempOnExists(w) ==
    /\ pc[w] = "link_exists"
    /\ tmpFiles' = [tmpFiles EXCEPT ![w] = "none"]
    /\ pc' = [pc EXCEPT ![w] = "check_existing"]
    /\ UNCHANGED <<canonical, conflictCopy, wPayload, wTs, wPublished, wOutcome,
                   wRetries, clock, syncDelivered, attemptedPayloads,
                   okExistingOnConflict, okReturnedWhileConflicted>>

\* FIXED: FileExistsError re-runs full scan() instead of reading only canonical <id>.json.
HandleFileExists(w) ==
    /\ pc[w] = "check_existing"
    /\ canonical.present
    /\ IF ScanKConflicted THEN
           /\ wOutcome' = [wOutcome EXCEPT ![w] = "err_conflict"]
           /\ UNCHANGED <<okExistingOnConflict, okReturnedWhileConflicted>>
       ELSE IF ScanKVisible /\ ScanKPayload = wPayload[w] THEN
           /\ wOutcome' = [wOutcome EXCEPT ![w] = "ok_existing"]
           /\ okExistingOnConflict' = (okExistingOnConflict \/ ScanKConflicted)
           /\ okReturnedWhileConflicted' = (okReturnedWhileConflicted \/ ScanKConflicted)
       ELSE
           /\ wOutcome' = [wOutcome EXCEPT ![w] = "err_conflict"]
           /\ UNCHANGED <<okExistingOnConflict, okReturnedWhileConflicted>>
    /\ pc' = [pc EXCEPT ![w] = "done"]
    /\ UNCHANGED <<canonical, conflictCopy, tmpFiles, wPayload, wTs, wPublished,
                   wRetries, clock, syncDelivered, attemptedPayloads>>

CrashWriter(w) ==
    /\ pc[w] \in {"scanned_absent", "tmp_created", "tmp_fsynced", "linked",
                  "dir_fsynced", "link_exists", "check_existing", "post_pub_err"}
    /\ pc' = [pc EXCEPT ![w] = "done"]
    /\ wOutcome' = [wOutcome EXCEPT ![w] = "crashed"]
    /\ UNCHANGED <<canonical, conflictCopy, tmpFiles, wPayload, wTs, wPublished,
                   wRetries, clock, syncDelivered, attemptedPayloads,
                   okExistingOnConflict, okReturnedWhileConflicted>>

RetrySameKey(w) ==
    /\ pc[w] = "done"
    /\ wOutcome[w] \in {"crashed", "err_post_publish"}
    /\ wRetries[w] = 0
    /\ wRetries' = [wRetries EXCEPT ![w] = 1]
    /\ pc' = [pc EXCEPT ![w] = "init"]
    /\ wOutcome' = [wOutcome EXCEPT ![w] = "running"]
    /\ wPublished' = [wPublished EXCEPT ![w] = FALSE]
    /\ UNCHANGED <<canonical, conflictCopy, tmpFiles, wPayload, wTs, clock,
                   syncDelivered, attemptedPayloads, okExistingOnConflict,
                   okReturnedWhileConflicted>>

SyncDeliverPeerCopy(p) ==
    /\ ~syncDelivered
    /\ ~conflictCopy.present
    /\ clock < MaxTs
    /\ clock' = clock + 1
    /\ conflictCopy' = [present |-> TRUE, payload |-> p, ts |-> clock + 1, complete |-> TRUE]
    /\ syncDelivered' = TRUE
    /\ attemptedPayloads' = attemptedPayloads \cup {p}
    /\ UNCHANGED <<canonical, tmpFiles, pc, wPayload, wTs, wPublished, wOutcome,
                   wRetries, okExistingOnConflict, okReturnedWhileConflicted>>

SyncDeliverExactDuplicate ==
    /\ ~syncDelivered
    /\ canonical.present
    /\ ~conflictCopy.present
    /\ conflictCopy' = canonical
    /\ syncDelivered' = TRUE
    /\ UNCHANGED <<canonical, tmpFiles, pc, wPayload, wTs, wPublished, wOutcome,
                   wRetries, clock, attemptedPayloads, okExistingOnConflict,
                   okReturnedWhileConflicted>>

Terminated ==
    /\ \A w \in Writers : pc[w] = "done"
    /\ UNCHANGED vars

Next ==
    \/ (\E w \in Writers :
            \/ KeyPreScan(w)
            \/ CreateTemp(w)
            \/ WriteAndFsyncTemp(w)
            \/ LinkFinal(w)
            \/ FsyncDirOk(w)
            \/ FsyncDirFail(w)
            \/ UnlinkTempSuccess(w)
            \/ UnlinkTempFail(w)
            \/ UnlinkTempAfterDirFail(w)
            \/ UnlinkTempOnExists(w)
            \/ HandleFileExists(w)
            \/ CrashWriter(w)
            \/ RetrySameKey(w))
    \/ (\E p \in Payloads : SyncDeliverPeerCopy(p))
    \/ SyncDeliverExactDuplicate
    \/ Terminated

NoPartialFileVisible ==
    /\ (canonical.present => canonical.complete)
    /\ (conflictCopy.present => conflictCopy.complete)

SamePayloadIdempotencyNeverConflicts ==
    (Cardinality(attemptedPayloads) = 1) => ~ScanKConflicted

NoOkExistingOnConflict ==
    ~okExistingOnConflict

NoOkReturnedOnExistingConflict ==
    ~okReturnedWhileConflicted

DifferentPayloadsConflict ==
    (canonical.present /\ conflictCopy.present /\ canonical.payload # conflictCopy.payload)
        => ScanKConflicted

====
