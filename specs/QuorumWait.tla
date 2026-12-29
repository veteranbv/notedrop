---- MODULE QuorumWait ----
\* @covers: notedrop/store.py
\* @covers: notedrop/cli.py
\* Quorum and final timeout scan in notedrop/store.py:1397-1458.
\* Partial output and missing peers in notedrop/cli.py:1992-2019.
\* Permanent TLA+ model of notedrop quorum `wait --expect P1,P2` (exit codes 0/3/4/130/143).
\* Models Store.wait(..., expect={"P1", "P2"}) with two expected peers plus an optional
\* unrelated/unreadable file, baseline fp-before-inbox ordering, quorum settle, warning
\* settle, concurrent acks, conflict copies, deadline truncation, and partial timeout return.
\*
\* Properties verified here:
\* 1. QuorumWaitNeverAcknowledges: wait never creates or mutates read receipts.
\* 2. Exit0RequiresFullQuorum: exit 0 only occurs when BOTH P1 and P2 have valid unread
\*    messages at delivery and both are returned.
\* 3. NoSwallowedNewWarningOnQuorumDrop: if a conflict or unreadable file arrives during
\*    quorum settle and breaks quorum, the new warning is never absorbed into knownWarnings.
\* 4. NoExit3OnTruncatedSettle: exit 3 requires a full non-truncated settle window with a
\*    persisting new warning and unmet quorum.
\* 5. TimeoutNeverDropsPartialQuorum: exit 4 returns the exact valid unread partial peer
\*    subset from the final timeout check without dropping arrived peers.

EXTENDS Integers, FiniteSets

CONSTANTS
    MaxDirVer

Peers == {"P1", "P2"}
Warnings == {"W_conflict_P1", "W_conflict_P2", "W_bad"}

VARIABLES
    msg,
    receipts,
    externalAcks,
    badFile,
    dirVersion,
    pc,
    fp,
    knownWarnings,
    initialWarnings,
    beforeNew,
    attempt,
    needsRescan,
    hasDeadline,
    deadlinePassed,
    settleTruncated,
    exitCode,
    returnedMsgs,
    waitWroteReceipt

vars == <<msg, receipts, externalAcks, badFile, dirVersion, pc, fp,
          knownWarnings, initialWarnings, beforeNew, attempt, needsRescan,
          hasDeadline, deadlinePassed, settleTruncated, exitCode,
          returnedMsgs, waitWroteReceipt>>

PC == {
    "init_fp",
    "init_inbox",
    "loop",
    "scan_attempt",
    "quorum_settling",
    "quorum_settle_fp",
    "quorum_settle_inbox",
    "warn_settling",
    "warn_after_fp",
    "warn_after_inbox",
    "done"
}

ValidUnread ==
    {p \in Peers : msg[p] = "valid" /\ p \notin receipts}

QuorumMet ==
    ValidUnread = Peers

InboxWarnings ==
    (IF msg["P1"] = "conflicted" THEN {"W_conflict_P1"} ELSE {})
    \cup (IF msg["P2"] = "conflicted" THEN {"W_conflict_P2"} ELSE {})
    \cup (IF badFile \in {"partial_transient", "malformed_persistent"} THEN {"W_bad"} ELSE {})

TypeOK ==
    /\ msg \in [Peers -> {"absent", "valid", "conflicted"}]
    /\ receipts \subseteq Peers
    /\ externalAcks \subseteq Peers
    /\ \A p \in receipts : msg[p] # "absent"
    /\ badFile \in {"absent", "partial_transient", "malformed_persistent", "unrelated_valid"}
    /\ dirVersion \in 0..MaxDirVer
    /\ pc \in PC
    /\ fp \in 0..MaxDirVer
    /\ knownWarnings \subseteq Warnings
    /\ initialWarnings \subseteq Warnings
    /\ beforeNew \subseteq Warnings
    /\ attempt \in 0..1
    /\ needsRescan \in BOOLEAN
    /\ hasDeadline \in BOOLEAN
    /\ deadlinePassed \in BOOLEAN
    /\ settleTruncated \in BOOLEAN
    /\ exitCode \in {-1, 0, 3, 4, 130, 143}
    /\ returnedMsgs \subseteq Peers
    /\ waitWroteReceipt \in BOOLEAN

Init ==
    /\ msg \in [Peers -> {"absent", "valid"}]
    /\ receipts \in SUBSET {p \in Peers : msg[p] = "valid"}
    /\ externalAcks = receipts
    /\ badFile \in {"absent", "malformed_persistent"}
    /\ dirVersion = 0
    /\ pc = "init_fp"
    /\ fp = 0
    /\ knownWarnings = {}
    /\ initialWarnings = {}
    /\ beforeNew = {}
    /\ attempt = 0
    /\ needsRescan = FALSE
    /\ hasDeadline \in BOOLEAN
    /\ deadlinePassed = FALSE
    /\ settleTruncated = FALSE
    /\ exitCode = -1
    /\ returnedMsgs = {}
    /\ waitWroteReceipt = FALSE

BaselineFP ==
    /\ pc = "init_fp"
    /\ fp' = dirVersion
    \* Only files present at the baseline can supply preexisting warnings.
    /\ initialWarnings' = InboxWarnings
    /\ pc' = "init_inbox"
    /\ UNCHANGED <<msg, receipts, externalAcks, badFile, dirVersion,
                   knownWarnings, beforeNew, attempt, needsRescan,
                   hasDeadline, deadlinePassed, settleTruncated, exitCode,
                   returnedMsgs, waitWroteReceipt>>

InitialInbox ==
    /\ pc = "init_inbox"
    /\ IF QuorumMet THEN
           /\ pc' = "done"
           /\ exitCode' = 0
           /\ returnedMsgs' = ValidUnread
           /\ UNCHANGED <<knownWarnings, initialWarnings>>
       ELSE
           /\ pc' = "loop"
           /\ knownWarnings' = InboxWarnings \cap initialWarnings
           /\ UNCHANGED initialWarnings
           /\ UNCHANGED <<exitCode, returnedMsgs>>
    /\ UNCHANGED <<msg, receipts, externalAcks, badFile, dirVersion, fp,
                   beforeNew, attempt, needsRescan, hasDeadline, deadlinePassed,
                   settleTruncated, waitWroteReceipt>>

LoopTimeout ==
    /\ pc = "loop"
    /\ hasDeadline
    /\ deadlinePassed
    /\ IF QuorumMet THEN
           /\ exitCode' = 0
           /\ returnedMsgs' = ValidUnread
       ELSE
           /\ exitCode' = 4
           /\ returnedMsgs' = ValidUnread
    /\ pc' = "done"
    /\ UNCHANGED <<msg, receipts, externalAcks, badFile, dirVersion, fp,
                   knownWarnings, initialWarnings, beforeNew, attempt, needsRescan,
                   hasDeadline, deadlinePassed, settleTruncated, waitWroteReceipt>>

LoopPollUnchanged ==
    /\ pc = "loop"
    /\ ~(hasDeadline /\ deadlinePassed)
    /\ ~needsRescan
    /\ dirVersion = fp
    /\ deadlinePassed' \in (IF hasDeadline THEN {FALSE, TRUE} ELSE {FALSE})
    /\ UNCHANGED <<msg, receipts, externalAcks, badFile, dirVersion, pc, fp,
                   knownWarnings, initialWarnings, beforeNew, attempt, needsRescan,
                   hasDeadline, settleTruncated, exitCode, returnedMsgs, waitWroteReceipt>>

LoopPollChanged ==
    /\ pc = "loop"
    /\ ~(hasDeadline /\ deadlinePassed)
    /\ (needsRescan \/ dirVersion # fp)
    /\ fp' = dirVersion
    /\ needsRescan' = FALSE
    /\ attempt' = 0
    /\ settleTruncated' = FALSE
    /\ beforeNew' = {}
    /\ pc' = "scan_attempt"
    /\ UNCHANGED <<msg, receipts, externalAcks, badFile, dirVersion,
                   knownWarnings, initialWarnings, hasDeadline, deadlinePassed,
                   exitCode, returnedMsgs, waitWroteReceipt>>

ScanAttempt ==
    /\ pc = "scan_attempt"
    /\ IF QuorumMet THEN
           /\ pc' = "quorum_settling"
           /\ UNCHANGED <<fp, knownWarnings, beforeNew>>
       ELSE IF (InboxWarnings \ knownWarnings) = {} THEN
           /\ knownWarnings' = knownWarnings \cap InboxWarnings
           /\ beforeNew' = {}
           /\ pc' = "loop"
           /\ UNCHANGED fp
       ELSE
           /\ fp' = dirVersion
           /\ beforeNew' = InboxWarnings \ knownWarnings
           /\ pc' = "warn_settling"
           /\ UNCHANGED knownWarnings
    /\ UNCHANGED <<msg, receipts, externalAcks, badFile, dirVersion, initialWarnings,
                   attempt, needsRescan, hasDeadline, deadlinePassed, settleTruncated,
                   exitCode, returnedMsgs, waitWroteReceipt>>

QuorumSettleSleepDone ==
    /\ pc = "quorum_settling"
    /\ deadlinePassed' \in (IF hasDeadline THEN {deadlinePassed, TRUE} ELSE {FALSE})
    /\ pc' = "quorum_settle_fp"
    /\ UNCHANGED <<msg, receipts, externalAcks, badFile, dirVersion, fp,
                   knownWarnings, initialWarnings, beforeNew, attempt, needsRescan,
                   hasDeadline, settleTruncated, exitCode, returnedMsgs, waitWroteReceipt>>

QuorumSettleFP ==
    /\ pc = "quorum_settle_fp"
    /\ fp' = dirVersion
    /\ pc' = "quorum_settle_inbox"
    /\ UNCHANGED <<msg, receipts, externalAcks, badFile, dirVersion,
                   knownWarnings, initialWarnings, beforeNew, attempt, needsRescan,
                   hasDeadline, deadlinePassed, settleTruncated, exitCode,
                   returnedMsgs, waitWroteReceipt>>

QuorumSettleInbox ==
    /\ pc = "quorum_settle_inbox"
    /\ IF QuorumMet THEN
           /\ pc' = "done"
           /\ exitCode' = 0
           /\ returnedMsgs' = ValidUnread
           /\ UNCHANGED <<fp, knownWarnings, beforeNew>>
       ELSE IF (InboxWarnings \ knownWarnings) = {} THEN
           /\ knownWarnings' = knownWarnings \cap InboxWarnings
           /\ beforeNew' = {}
           /\ pc' = "loop"
           /\ UNCHANGED <<fp, exitCode, returnedMsgs>>
       ELSE
           /\ fp' = dirVersion
           /\ beforeNew' = InboxWarnings \ knownWarnings
           /\ pc' = "warn_settling"
           /\ UNCHANGED <<knownWarnings, exitCode, returnedMsgs>>
    /\ UNCHANGED <<msg, receipts, externalAcks, badFile, dirVersion, initialWarnings,
                   attempt, needsRescan, hasDeadline, deadlinePassed, settleTruncated,
                   waitWroteReceipt>>

WarnSettleImmediateTimeout ==
    /\ pc = "warn_settling"
    /\ hasDeadline
    /\ deadlinePassed
    /\ IF QuorumMet THEN
           /\ exitCode' = 0
           /\ returnedMsgs' = ValidUnread
       ELSE
           /\ exitCode' = 4
           /\ returnedMsgs' = ValidUnread
    /\ beforeNew' = {}
    /\ pc' = "done"
    /\ UNCHANGED <<msg, receipts, externalAcks, badFile, dirVersion, fp,
                   knownWarnings, initialWarnings, attempt, needsRescan,
                   hasDeadline, deadlinePassed, settleTruncated, waitWroteReceipt>>

WarnSettleFullSleep ==
    /\ pc = "warn_settling"
    /\ ~(hasDeadline /\ deadlinePassed)
    /\ deadlinePassed' \in (IF hasDeadline THEN {deadlinePassed, TRUE} ELSE {FALSE})
    /\ settleTruncated' = FALSE
    /\ pc' = "warn_after_fp"
    /\ UNCHANGED <<msg, receipts, externalAcks, badFile, dirVersion, fp,
                   knownWarnings, initialWarnings, beforeNew, attempt, needsRescan,
                   hasDeadline, exitCode, returnedMsgs, waitWroteReceipt>>

WarnSettleTruncatedByDeadline ==
    /\ pc = "warn_settling"
    /\ hasDeadline
    /\ ~deadlinePassed
    /\ deadlinePassed' = TRUE
    /\ settleTruncated' = TRUE
    /\ beforeNew' = {}
    /\ IF QuorumMet THEN
           /\ exitCode' = 0
           /\ returnedMsgs' = ValidUnread
       ELSE
           /\ exitCode' = 4
           /\ returnedMsgs' = ValidUnread
    /\ pc' = "done"
    /\ UNCHANGED <<msg, receipts, externalAcks, badFile, dirVersion, fp,
                   knownWarnings, initialWarnings, attempt, needsRescan,
                   hasDeadline, waitWroteReceipt>>

WarnAfterFP ==
    /\ pc = "warn_after_fp"
    /\ IF dirVersion # fp THEN
           IF attempt < 1 THEN
               /\ fp' = dirVersion
               /\ attempt' = attempt + 1
               /\ beforeNew' = {}
               /\ pc' = "scan_attempt"
               /\ UNCHANGED needsRescan
           ELSE
               /\ needsRescan' = TRUE
               /\ beforeNew' = {}
               /\ pc' = "loop"
               /\ UNCHANGED <<fp, attempt>>
       ELSE
           /\ pc' = "warn_after_inbox"
           /\ UNCHANGED <<fp, attempt, beforeNew, needsRescan>>
    /\ UNCHANGED <<msg, receipts, externalAcks, badFile, dirVersion,
                   knownWarnings, initialWarnings, hasDeadline, deadlinePassed,
                   settleTruncated, exitCode, returnedMsgs, waitWroteReceipt>>

WarnAfterInbox ==
    /\ pc = "warn_after_inbox"
    /\ IF QuorumMet THEN
           /\ pc' = "done"
           /\ exitCode' = 0
           /\ returnedMsgs' = ValidUnread
           /\ beforeNew' = {}
           /\ UNCHANGED <<knownWarnings, attempt, needsRescan>>
       ELSE IF ((InboxWarnings \ knownWarnings) \cap beforeNew) # {} THEN
           /\ pc' = "done"
           /\ exitCode' = 3
           /\ returnedMsgs' = {}
           /\ beforeNew' = {}
           /\ UNCHANGED <<knownWarnings, attempt, needsRescan>>
       ELSE IF (InboxWarnings \ knownWarnings) = {} THEN
           /\ knownWarnings' = knownWarnings \cap InboxWarnings
           /\ beforeNew' = {}
           /\ pc' = "loop"
           /\ UNCHANGED <<attempt, needsRescan, exitCode, returnedMsgs>>
       ELSE IF attempt < 1 THEN
           /\ attempt' = attempt + 1
           /\ beforeNew' = {}
           /\ pc' = "scan_attempt"
           /\ UNCHANGED <<knownWarnings, needsRescan, exitCode, returnedMsgs>>
       ELSE
           /\ needsRescan' = TRUE
           /\ beforeNew' = {}
           /\ pc' = "loop"
           /\ UNCHANGED <<knownWarnings, attempt, exitCode, returnedMsgs>>
    /\ UNCHANGED <<msg, receipts, externalAcks, badFile, dirVersion, fp,
                   initialWarnings, hasDeadline, deadlinePassed, settleTruncated,
                   waitWroteReceipt>>

RecvSIGINT ==
    /\ pc # "done"
    /\ pc' = "done"
    /\ exitCode' = 130
    /\ returnedMsgs' = {}
    /\ beforeNew' = {}
    /\ UNCHANGED <<msg, receipts, externalAcks, badFile, dirVersion, fp,
                   knownWarnings, initialWarnings, attempt, needsRescan,
                   hasDeadline, deadlinePassed, settleTruncated, waitWroteReceipt>>

RecvSIGTERM ==
    /\ pc # "done"
    /\ pc' = "done"
    /\ exitCode' = 143
    /\ returnedMsgs' = {}
    /\ beforeNew' = {}
    /\ UNCHANGED <<msg, receipts, externalAcks, badFile, dirVersion, fp,
                   knownWarnings, initialWarnings, attempt, needsRescan,
                   hasDeadline, deadlinePassed, settleTruncated, waitWroteReceipt>>

ArriveValid(p) ==
    /\ pc # "done"
    /\ msg[p] = "absent"
    /\ dirVersion < MaxDirVer
    /\ msg' = [msg EXCEPT ![p] = "valid"]
    /\ dirVersion' = dirVersion + 1
    /\ UNCHANGED <<receipts, externalAcks, badFile, pc, fp,
                   knownWarnings, initialWarnings, beforeNew, attempt, needsRescan,
                   hasDeadline, deadlinePassed, settleTruncated, exitCode,
                   returnedMsgs, waitWroteReceipt>>

ArriveConflict(p) ==
    /\ pc # "done"
    /\ msg[p] = "valid"
    /\ dirVersion < MaxDirVer
    /\ msg' = [msg EXCEPT ![p] = "conflicted"]
    /\ dirVersion' = dirVersion + 1
    /\ UNCHANGED <<receipts, externalAcks, badFile, pc, fp,
                   knownWarnings, initialWarnings, beforeNew, attempt, needsRescan,
                   hasDeadline, deadlinePassed, settleTruncated, exitCode,
                   returnedMsgs, waitWroteReceipt>>

ConcurrentAck(p) ==
    /\ pc # "done"
    /\ msg[p] = "valid"
    /\ p \notin receipts
    /\ receipts' = receipts \cup {p}
    /\ externalAcks' = externalAcks \cup {p}
    /\ UNCHANGED <<msg, badFile, dirVersion, pc, fp,
                   knownWarnings, initialWarnings, beforeNew, attempt, needsRescan,
                   hasDeadline, deadlinePassed, settleTruncated, exitCode,
                   returnedMsgs, waitWroteReceipt>>

ArriveTransientBad ==
    /\ pc # "done"
    /\ badFile = "absent"
    /\ dirVersion < MaxDirVer
    /\ badFile' = "partial_transient"
    /\ dirVersion' = dirVersion + 1
    /\ UNCHANGED <<msg, receipts, externalAcks, pc, fp,
                   knownWarnings, initialWarnings, beforeNew, attempt, needsRescan,
                   hasDeadline, deadlinePassed, settleTruncated, exitCode,
                   returnedMsgs, waitWroteReceipt>>

HealTransientBad ==
    /\ pc # "done"
    /\ badFile = "partial_transient"
    /\ dirVersion < MaxDirVer
    /\ badFile' = "unrelated_valid"
    /\ dirVersion' = dirVersion + 1
    /\ UNCHANGED <<msg, receipts, externalAcks, pc, fp,
                   knownWarnings, initialWarnings, beforeNew, attempt, needsRescan,
                   hasDeadline, deadlinePassed, settleTruncated, exitCode,
                   returnedMsgs, waitWroteReceipt>>

ArrivePersistentBad ==
    /\ pc # "done"
    /\ badFile = "absent"
    /\ dirVersion < MaxDirVer
    /\ badFile' = "malformed_persistent"
    /\ dirVersion' = dirVersion + 1
    /\ UNCHANGED <<msg, receipts, externalAcks, pc, fp,
                   knownWarnings, initialWarnings, beforeNew, attempt, needsRescan,
                   hasDeadline, deadlinePassed, settleTruncated, exitCode,
                   returnedMsgs, waitWroteReceipt>>

ArriveUnrelatedValid ==
    /\ pc # "done"
    /\ badFile = "absent"
    /\ dirVersion < MaxDirVer
    /\ badFile' = "unrelated_valid"
    /\ dirVersion' = dirVersion + 1
    /\ UNCHANGED <<msg, receipts, externalAcks, pc, fp,
                   knownWarnings, initialWarnings, beforeNew, attempt, needsRescan,
                   hasDeadline, deadlinePassed, settleTruncated, exitCode,
                   returnedMsgs, waitWroteReceipt>>

Terminated ==
    /\ pc = "done"
    /\ UNCHANGED vars

Next ==
    \/ BaselineFP
    \/ InitialInbox
    \/ LoopTimeout
    \/ LoopPollUnchanged
    \/ LoopPollChanged
    \/ ScanAttempt
    \/ QuorumSettleSleepDone
    \/ QuorumSettleFP
    \/ QuorumSettleInbox
    \/ WarnSettleImmediateTimeout
    \/ WarnSettleFullSleep
    \/ WarnSettleTruncatedByDeadline
    \/ WarnAfterFP
    \/ WarnAfterInbox
    \/ RecvSIGINT
    \/ RecvSIGTERM
    \/ (\E p \in Peers : ArriveValid(p))
    \/ (\E p \in Peers : ArriveConflict(p))
    \/ (\E p \in Peers : ConcurrentAck(p))
    \/ ArriveTransientBad
    \/ HealTransientBad
    \/ ArrivePersistentBad
    \/ ArriveUnrelatedValid
    \/ Terminated

QuorumWaitNeverAcknowledges ==
    /\ ~waitWroteReceipt
    /\ receipts = externalAcks

Exit0RequiresFullQuorum ==
    (exitCode = 0) => (returnedMsgs = Peers /\ ValidUnread = Peers)

NoSwallowedNewWarningOnQuorumDrop ==
    \A w \in Warnings : (w \in InboxWarnings /\ w \notin initialWarnings) => (w \notin knownWarnings)

NoExit3OnTruncatedSettle ==
    (exitCode = 3) => (~settleTruncated /\ (InboxWarnings \ knownWarnings) # {} /\ ~QuorumMet /\ returnedMsgs = {})

TimeoutNeverDropsPartialQuorum ==
    (exitCode = 4) => (returnedMsgs = ValidUnread /\ ~QuorumMet)

====
