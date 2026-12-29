---- MODULE ReadReceiptLifecycle ----
\* @covers: notedrop/store.py
\* @covers: notedrop/fs.py
\* Fixed-design TLA+ model of notedrop read-receipt lifecycle.
\* Not modeled: signals. The receipt directory is reached through fs.directory()
\* (notedrop/fs.py:173-197), which never closes one descriptor twice when interrupted.
\* Fixes verified here:
\* 1. Store._ack_with_snapshot() (notedrop/store.py:1544-1588):
\*    - Pre-validate all existing receipt paths in `dict.fromkeys(message_ids)` via
\*      `read_bytes(fd, mid, 0)` (ignoring FileNotFoundError) BEFORE creating any new
\*      receipt file, eliminating partial mutations on deterministic invalid-receipt errors.
\*    - Wrap receipt creation in `try: ... finally: os.fsync(fd)` so
\*      any partial write created before an unexpected error is still fsynced.
\* 2. Store.ack_matching() (`ack --all`, notedrop/store.py:1599-1626):
\*    - Identify invalid-receipt IDs during `_read_receipt_state`, keep their warnings,
\*      and exclude them from the batch passed to `_ack_with_snapshot()` so one corrupt receipt does
\*      not permanently wedge `ack --all` for other valid unread messages (while explicit
\*      `ack <corrupt_id>` still fails closed with exit 2).

EXTENDS Naturals, FiniteSets

Msgs == {"m1", "m2"}

ReceiptState == {
    "absent",
    "empty_unfsynced",
    "empty_fsynced",
    "invalid_symlink",
    "invalid_nonempty"
}

VARIABLES
    msgDisk,
    receiptA,
    receiptB,
    ackMode,
    ackPc,
    ackTargets,
    ackOutcome,
    ackCreatedAny,
    inboxPc,
    inboxValidSnap,
    inboxUnread,
    inboxWroteReceipt

vars == <<msgDisk, receiptA, receiptB, ackMode, ackPc, ackTargets, ackOutcome,
          ackCreatedAny, inboxPc, inboxValidSnap, inboxUnread, inboxWroteReceipt>>

TypeOK ==
    /\ msgDisk \in [Msgs -> {"valid", "conflicted"}]
    /\ receiptA \in [Msgs -> ReceiptState]
    /\ receiptB \in [Msgs -> ReceiptState]
    /\ ackMode \in {"explicit_both", "ack_all"}
    /\ ackPc \in {"init", "scanned_all", "eligible_checked", "prevalidated", "wrote_first", "done"}
    /\ ackTargets \subseteq Msgs
    /\ ackOutcome \in {"running", "ok", "err_not_eligible", "err_invalid_receipt", "crashed"}
    /\ ackCreatedAny \in BOOLEAN
    /\ inboxPc \in {"idle", "scanned", "done"}
    /\ inboxValidSnap \subseteq Msgs
    /\ inboxUnread \subseteq Msgs
    /\ inboxWroteReceipt \in BOOLEAN

Init ==
    /\ msgDisk = [m \in Msgs |-> "valid"]
    \* A retry can start with both receipts present after a failed directory sync.
    /\ receiptA \in ([Msgs -> {"absent", "empty_fsynced", "invalid_symlink", "invalid_nonempty"}]
                     \cup {[m \in Msgs |-> "empty_unfsynced"]})
    /\ receiptB = [m \in Msgs |-> "absent"]
    /\ ackMode \in {"explicit_both", "ack_all"}
    /\ ackPc = "init"
    /\ ackTargets = {}
    /\ ackOutcome = "running"
    /\ ackCreatedAny = FALSE
    /\ inboxPc = "idle"
    /\ inboxValidSnap = {}
    /\ inboxUnread = {}
    /\ inboxWroteReceipt = FALSE

IsValidReceipt(r) == r \in {"empty_unfsynced", "empty_fsynced"}
IsInvalidReceipt(r) == r \in {"invalid_symlink", "invalid_nonempty"}

AckAllScanInbox ==
    /\ ackMode = "ack_all"
    /\ ackPc = "init"
    /\ LET ackableUnread == {m \in Msgs : msgDisk[m] = "valid" /\ receiptA[m] = "absent"} IN
       IF ackableUnread = {} THEN
           /\ ackTargets' = {}
           /\ ackPc' = "done"
           /\ ackOutcome' = "ok"
       ELSE
           /\ ackTargets' = ackableUnread
           /\ ackPc' = "scanned_all"
           /\ UNCHANGED ackOutcome
    /\ UNCHANGED <<msgDisk, receiptA, receiptB, ackMode, ackCreatedAny,
                   inboxPc, inboxValidSnap, inboxUnread, inboxWroteReceipt>>

AckScanEligible ==
    /\ (ackMode = "explicit_both" /\ ackPc = "init") \/ (ackMode = "ack_all" /\ ackPc = "scanned_all")
    /\ LET targets == IF ackMode = "explicit_both" THEN {"m1", "m2"} ELSE ackTargets
           eligible == {m \in Msgs : msgDisk[m] = "valid"}
       IN
       /\ ackTargets' = targets
       /\ IF ~(targets \subseteq eligible) THEN
              /\ ackPc' = "done"
              /\ ackOutcome' = "err_not_eligible"
          ELSE
              /\ ackPc' = "eligible_checked"
              /\ UNCHANGED ackOutcome
    /\ UNCHANGED <<msgDisk, receiptA, receiptB, ackMode, ackCreatedAny,
                   inboxPc, inboxValidSnap, inboxUnread, inboxWroteReceipt>>

AckPreValidateReceipts ==
    /\ ackPc = "eligible_checked"
    /\ IF \E m \in ackTargets : IsInvalidReceipt(receiptA[m]) THEN
           /\ ackPc' = "done"
           /\ ackOutcome' = "err_invalid_receipt"
       ELSE
           /\ ackPc' = "prevalidated"
           /\ UNCHANGED ackOutcome
    /\ UNCHANGED <<msgDisk, receiptA, receiptB, ackMode, ackTargets, ackCreatedAny,
                   inboxPc, inboxValidSnap, inboxUnread, inboxWroteReceipt>>

\* Another local process wins O_EXCL after validation but has not synced.
ConcurrentLocalCreate ==
    /\ ackPc = "prevalidated"
    /\ "m1" \in ackTargets
    /\ receiptA["m1"] = "absent"
    /\ receiptA' = [receiptA EXCEPT !["m1"] = "empty_unfsynced"]
    /\ UNCHANGED <<msgDisk, receiptB, ackMode, ackPc, ackTargets, ackCreatedAny,
                   ackOutcome, inboxPc, inboxValidSnap, inboxUnread, inboxWroteReceipt>>

AckWriteFirst ==
    /\ ackPc = "prevalidated"
    /\ IF "m1" \in ackTargets THEN
           IF receiptA["m1"] = "absent" THEN
               /\ receiptA' = [receiptA EXCEPT !["m1"] = "empty_unfsynced"]
               /\ ackCreatedAny' = TRUE
               /\ ackPc' = "wrote_first"
               /\ UNCHANGED ackOutcome
           ELSE IF IsValidReceipt(receiptA["m1"]) THEN
               /\ ackPc' = "wrote_first"
               /\ UNCHANGED <<receiptA, ackCreatedAny, ackOutcome>>
           ELSE
               /\ ackPc' = "done"
               /\ ackOutcome' = "err_invalid_receipt"
               /\ UNCHANGED <<receiptA, ackCreatedAny>>
       ELSE
           /\ ackPc' = "wrote_first"
           /\ UNCHANGED <<receiptA, ackCreatedAny, ackOutcome>>
    /\ UNCHANGED <<msgDisk, receiptB, ackMode, ackTargets,
                   inboxPc, inboxValidSnap, inboxUnread, inboxWroteReceipt>>

AckWriteSecondAndFsync ==
    /\ ackPc = "wrote_first"
    /\ IF "m2" \in ackTargets THEN
           IF receiptA["m2"] = "absent" THEN
               /\ receiptA' = [m \in Msgs |->
                      IF m = "m2" \/ receiptA[m] = "empty_unfsynced"
                      THEN "empty_fsynced"
                      ELSE receiptA[m]]
               /\ ackCreatedAny' = TRUE
               /\ ackPc' = "done"
               /\ ackOutcome' = "ok"
           ELSE IF IsValidReceipt(receiptA["m2"]) THEN
               /\ receiptA' = [m \in Msgs |->
                      IF receiptA[m] = "empty_unfsynced" THEN "empty_fsynced" ELSE receiptA[m]]
               /\ ackPc' = "done"
               /\ ackOutcome' = "ok"
               /\ UNCHANGED ackCreatedAny
           ELSE
               /\ receiptA' = [m \in Msgs |->
                      IF receiptA[m] = "empty_unfsynced" THEN "empty_fsynced" ELSE receiptA[m]]
               /\ ackPc' = "done"
               /\ ackOutcome' = "err_invalid_receipt"
               /\ UNCHANGED ackCreatedAny
       ELSE
           /\ receiptA' = [m \in Msgs |->
                  IF receiptA[m] = "empty_unfsynced" THEN "empty_fsynced" ELSE receiptA[m]]
           /\ ackPc' = "done"
           /\ ackOutcome' = "ok"
           /\ UNCHANGED ackCreatedAny
    /\ UNCHANGED <<msgDisk, receiptB, ackMode, ackTargets,
                   inboxPc, inboxValidSnap, inboxUnread, inboxWroteReceipt>>

AckCrash ==
    /\ ackPc \in {"scanned_all", "eligible_checked", "prevalidated", "wrote_first"}
    /\ ackPc' = "done"
    /\ ackOutcome' = "crashed"
    /\ UNCHANGED <<msgDisk, receiptA, receiptB, ackMode, ackTargets, ackCreatedAny,
                   inboxPc, inboxValidSnap, inboxUnread, inboxWroteReceipt>>

InboxScan ==
    /\ inboxPc = "idle"
    /\ inboxValidSnap' = {m \in Msgs : msgDisk[m] = "valid"}
    /\ inboxPc' = "scanned"
    /\ UNCHANGED <<msgDisk, receiptA, receiptB, ackMode, ackPc, ackTargets, ackOutcome,
                   ackCreatedAny, inboxUnread, inboxWroteReceipt>>

InboxReadReceipts ==
    /\ inboxPc = "scanned"
    /\ inboxUnread' = {m \in inboxValidSnap : ~IsValidReceipt(receiptA[m])}
    /\ inboxPc' = "done"
    /\ UNCHANGED <<msgDisk, receiptA, receiptB, ackMode, ackPc, ackTargets, ackOutcome,
                   ackCreatedAny, inboxValidSnap, inboxWroteReceipt>>

SyncConflict(m) ==
    /\ msgDisk[m] = "valid"
    /\ msgDisk' = [msgDisk EXCEPT ![m] = "conflicted"]
    /\ UNCHANGED <<receiptA, receiptB, ackMode, ackPc, ackTargets, ackOutcome,
                   ackCreatedAny, inboxPc, inboxValidSnap, inboxUnread, inboxWroteReceipt>>

MachineBAck(m) ==
    /\ msgDisk[m] = "valid"
    /\ receiptB[m] = "absent"
    /\ receiptB' = [receiptB EXCEPT ![m] = "empty_fsynced"]
    /\ UNCHANGED <<msgDisk, receiptA, ackMode, ackPc, ackTargets, ackOutcome,
                   ackCreatedAny, inboxPc, inboxValidSnap, inboxUnread, inboxWroteReceipt>>

Terminated ==
    /\ ackPc = "done"
    /\ inboxPc = "done"
    /\ UNCHANGED vars

Next ==
    \/ AckAllScanInbox
    \/ AckScanEligible
    \/ AckPreValidateReceipts
    \/ ConcurrentLocalCreate
    \/ AckWriteFirst
    \/ AckWriteSecondAndFsync
    \/ AckCrash
    \/ InboxScan
    \/ InboxReadReceipts
    \/ (\E m \in Msgs : SyncConflict(m))
    \/ (\E m \in Msgs : MachineBAck(m))
    \/ Terminated

SuccessfulBatchSynced ==
    ackOutcome = "ok" => \A m \in ackTargets : receiptA[m] = "empty_fsynced"

InboxNeverAcknowledges ==
    ~inboxWroteReceipt

InvalidReceiptNeverMarksRead ==
    (inboxPc = "done") =>
        \A m \in inboxValidSnap : IsInvalidReceipt(receiptA[m]) => (m \in inboxUnread)

NoPartialUnfsyncedAckOnValidationError ==
    (ackPc = "done" /\ ackOutcome = "err_invalid_receipt") =>
        /\ ~ackCreatedAny
        /\ \A m \in Msgs : receiptA[m] # "empty_unfsynced"

AckAllNotWedgedByOneCorruptReceipt ==
    ~(ackMode = "ack_all" /\ ackPc = "done" /\ ackOutcome = "err_invalid_receipt"
      /\ \E m \in Msgs : msgDisk[m] = "valid" /\ receiptA[m] = "absent")

ExplicitAckStillRejectsInvalidReceipt ==
    (ackMode = "explicit_both" /\ ackPc = "done" /\ ackOutcome = "ok") =>
        \A m \in Msgs : ~IsInvalidReceipt(receiptA[m])

====
