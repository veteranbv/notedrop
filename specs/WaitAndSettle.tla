---- MODULE WaitAndSettle ----
\* @covers: notedrop/store.py
\* @covers: notedrop/cli.py
\* The two readable files stand for different expected peers after filtering.
\* Terminal states commit the result before output (notedrop/cli.py:1992-2019).
\* A missing session fails before any wait state is entered (notedrop/cli.py:1760).
\* A --thread value that is a reply's own ID also fails outside this model (notedrop/store.py:1119).
\* That can only happen while no message matches, so it never discards a result.
\* A reader that closes stdout does not change that result (notedrop/cli.py:2145-2155).
\* Fixed-design TLA+ model of notedrop `wait` (exit codes 0/3/4/130/143).
\* Fixes verified here:
\* 1. notedrop/store.py:1482-1489 (MsgSettleInbox): when result.messages becomes empty during
\*    message settle (concurrent ack or conflict copy arriving for m1), do NOT
\*    blindly execute `known_warnings.update(result.warnings)`. Fall through to
\*    the new-warning check so newly arrived conflicts / malformed files settle
\*    and wake `wait` with exit code 3 instead of being swallowed forever.
\* 2. notedrop/store.py:1501-1507 (WarnSettleTruncatedByDeadline): if remaining < settle_window,
\*    sleep remaining and invoke `_final_timeout_check()` (exit 0 or exit 4 timeout),
\*    never returning premature exit 3 after an incomplete settle window.

EXTENDS Integers, FiniteSets

CONSTANTS
    MaxDirVer

Warnings == {"W_conflict_m1", "W_bad"}

VARIABLES
    expectBoth,
    m1,
    badFile,
    dirVersion,
    pc,
    fp,
    knownWarnings,
    initialWarnings,
    attempt,
    hasDeadline,
    deadlinePassed,
    settleTruncated,
    exitCode,
    deliveredMsg,
    waitWroteReceipt

vars == <<expectBoth, m1, badFile, dirVersion, pc, fp, knownWarnings, initialWarnings,
          attempt, hasDeadline, deadlinePassed, settleTruncated, exitCode,
          deliveredMsg, waitWroteReceipt>>

PC == {
    "init_fp",
    "init_inbox",
    "loop",
    "scan_attempt",
    "msg_settling",
    "msg_settle_fp",
    "msg_settle_inbox",
    "warn_settling",
    "warn_after_fp",
    "warn_after_inbox",
    "done"
}

InboxHasMsg ==
    m1 = "valid_unread" \/ badFile = "healed_unread"

Ready ==
    IF expectBoth THEN m1 = "valid_unread" /\ badFile = "healed_unread"
    ELSE InboxHasMsg

InboxWarnings ==
    (IF m1 = "conflicted" THEN {"W_conflict_m1"} ELSE {})
    \cup (IF badFile \in {"partial_transient", "malformed_persistent"} THEN {"W_bad"} ELSE {})

TypeOK ==
    /\ expectBoth \in BOOLEAN
    /\ m1 \in {"absent", "valid_unread", "valid_acked", "conflicted"}
    /\ badFile \in {"absent", "partial_transient", "malformed_persistent", "healed_unread"}
    /\ dirVersion \in 0..MaxDirVer
    /\ pc \in PC
    /\ fp \in 0..MaxDirVer
    /\ knownWarnings \subseteq Warnings
    /\ initialWarnings \subseteq Warnings
    /\ attempt \in 0..2
    /\ hasDeadline \in BOOLEAN
    /\ deadlinePassed \in BOOLEAN
    /\ settleTruncated \in BOOLEAN
    /\ exitCode \in {-1, 0, 3, 4, 130, 143}
    /\ deliveredMsg \in BOOLEAN
    /\ waitWroteReceipt \in BOOLEAN

Init ==
    /\ expectBoth \in BOOLEAN
    /\ m1 \in {"absent", "valid_acked"}
    /\ badFile = "absent"
    /\ dirVersion = 0
    /\ pc = "init_fp"
    /\ fp = 0
    /\ knownWarnings = {}
    /\ initialWarnings = {}
    /\ attempt = 0
    /\ hasDeadline \in BOOLEAN
    /\ deadlinePassed = FALSE
    /\ settleTruncated = FALSE
    /\ exitCode = -1
    /\ deliveredMsg = FALSE
    /\ waitWroteReceipt = FALSE

BaselineFP ==
    /\ pc = "init_fp"
    /\ fp' = dirVersion
    \* Only files present at the baseline can supply preexisting warnings.
    /\ initialWarnings' = InboxWarnings
    /\ pc' = "init_inbox"
    /\ UNCHANGED <<expectBoth, m1, badFile, dirVersion, knownWarnings, attempt,
                   hasDeadline, deadlinePassed, settleTruncated, exitCode,
                   deliveredMsg, waitWroteReceipt>>

InitialInbox ==
    /\ pc = "init_inbox"
    /\ IF Ready THEN
           /\ pc' = "done"
           /\ exitCode' = 0
           /\ deliveredMsg' = TRUE
           /\ UNCHANGED <<knownWarnings, initialWarnings>>
       ELSE
           /\ pc' = "loop"
           /\ knownWarnings' = InboxWarnings \cap initialWarnings
           /\ UNCHANGED initialWarnings
           /\ UNCHANGED <<exitCode, deliveredMsg>>
    /\ UNCHANGED <<expectBoth, m1, badFile, dirVersion, fp, attempt, hasDeadline,
                   deadlinePassed, settleTruncated, waitWroteReceipt>>

LoopTimeout ==
    /\ pc = "loop"
    /\ hasDeadline
    /\ deadlinePassed
    /\ IF Ready THEN
           /\ exitCode' = 0
           /\ deliveredMsg' = TRUE
       ELSE
           /\ exitCode' = 4
           /\ deliveredMsg' = InboxHasMsg
    /\ pc' = "done"
    /\ UNCHANGED <<expectBoth, m1, badFile, dirVersion, fp, knownWarnings, initialWarnings,
                   attempt, hasDeadline, deadlinePassed, settleTruncated,
                   waitWroteReceipt>>

LoopPollUnchanged ==
    /\ pc = "loop"
    /\ ~(hasDeadline /\ deadlinePassed)
    /\ dirVersion = fp
    /\ deadlinePassed' \in (IF hasDeadline THEN {FALSE, TRUE} ELSE {FALSE})
    /\ UNCHANGED <<expectBoth, m1, badFile, dirVersion, pc, fp, knownWarnings, initialWarnings,
                   attempt, hasDeadline, settleTruncated, exitCode, deliveredMsg,
                   waitWroteReceipt>>

LoopPollChanged ==
    /\ pc = "loop"
    /\ ~(hasDeadline /\ deadlinePassed)
    /\ dirVersion # fp
    /\ fp' = dirVersion
    /\ attempt' = 0
    /\ settleTruncated' = FALSE
    /\ pc' = "scan_attempt"
    /\ UNCHANGED <<expectBoth, m1, badFile, dirVersion, knownWarnings, initialWarnings,
                   hasDeadline, deadlinePassed, exitCode, deliveredMsg,
                   waitWroteReceipt>>

ScanAttempt ==
    /\ pc = "scan_attempt"
    /\ IF Ready THEN
           /\ pc' = "msg_settling"
           /\ UNCHANGED <<exitCode, deliveredMsg>>
       ELSE IF (InboxWarnings \ knownWarnings) = {} THEN
           /\ pc' = "loop"
           /\ UNCHANGED <<exitCode, deliveredMsg>>
       ELSE
           /\ pc' = "warn_settling"
           /\ UNCHANGED <<exitCode, deliveredMsg>>
    /\ UNCHANGED <<expectBoth, m1, badFile, dirVersion, fp, knownWarnings, initialWarnings,
                   attempt, hasDeadline, deadlinePassed, settleTruncated,
                   waitWroteReceipt>>

MsgSettleSleepDone ==
    /\ pc = "msg_settling"
    /\ deadlinePassed' \in (IF hasDeadline THEN {deadlinePassed, TRUE} ELSE {FALSE})
    /\ pc' = "msg_settle_fp"
    /\ UNCHANGED <<expectBoth, m1, badFile, dirVersion, fp, knownWarnings, initialWarnings,
                   attempt, hasDeadline, settleTruncated, exitCode, deliveredMsg,
                   waitWroteReceipt>>

MsgSettleFP ==
    /\ pc = "msg_settle_fp"
    /\ fp' = dirVersion
    /\ pc' = "msg_settle_inbox"
    /\ UNCHANGED <<expectBoth, m1, badFile, dirVersion, knownWarnings, initialWarnings, attempt,
                   hasDeadline, deadlinePassed, settleTruncated, exitCode,
                   deliveredMsg, waitWroteReceipt>>

\* FIXED notedrop/store.py:1482-1489: do NOT swallow new warnings into known_warnings!
MsgSettleInbox ==
    /\ pc = "msg_settle_inbox"
    /\ IF Ready THEN
           /\ pc' = "done"
           /\ exitCode' = 0
           /\ deliveredMsg' = TRUE
       ELSE IF (InboxWarnings \ knownWarnings) = {} THEN
           /\ pc' = "loop"
           /\ UNCHANGED <<exitCode, deliveredMsg>>
       ELSE
           /\ pc' = "warn_settling"
           /\ UNCHANGED <<exitCode, deliveredMsg>>
    /\ UNCHANGED <<expectBoth, m1, badFile, dirVersion, fp, knownWarnings, initialWarnings,
                   attempt, hasDeadline, deadlinePassed, settleTruncated,
                   waitWroteReceipt>>

WarnSettleImmediateTimeout ==
    /\ pc = "warn_settling"
    /\ hasDeadline
    /\ deadlinePassed
    /\ IF Ready THEN
           /\ exitCode' = 0
           /\ deliveredMsg' = TRUE
       ELSE
           /\ exitCode' = 4
           /\ deliveredMsg' = InboxHasMsg
    /\ pc' = "done"
    /\ UNCHANGED <<expectBoth, m1, badFile, dirVersion, fp, knownWarnings, initialWarnings,
                   attempt, hasDeadline, deadlinePassed, settleTruncated,
                   waitWroteReceipt>>

WarnSettleFullSleep ==
    /\ pc = "warn_settling"
    /\ ~(hasDeadline /\ deadlinePassed)
    /\ settleTruncated' = FALSE
    /\ pc' = "warn_after_fp"
    /\ UNCHANGED <<expectBoth, m1, badFile, dirVersion, fp, knownWarnings, initialWarnings,
                   attempt, hasDeadline, deadlinePassed, exitCode, deliveredMsg,
                   waitWroteReceipt>>

\* FIXED notedrop/store.py:1501-1507: if remaining < settle_window, sleep remaining and run
\* _final_timeout_check() (exit 0 if readable by deadline, else exit 4 timeout).
WarnSettleTruncatedByDeadline ==
    /\ pc = "warn_settling"
    /\ hasDeadline
    /\ ~deadlinePassed
    /\ deadlinePassed' = TRUE
    /\ settleTruncated' = TRUE
    /\ IF Ready THEN
           /\ exitCode' = 0
           /\ deliveredMsg' = TRUE
       ELSE
           /\ exitCode' = 4
           /\ deliveredMsg' = InboxHasMsg
    /\ pc' = "done"
    /\ UNCHANGED <<expectBoth, m1, badFile, dirVersion, fp, knownWarnings, initialWarnings,
                   attempt, hasDeadline, waitWroteReceipt>>

WarnAfterFP ==
    /\ pc = "warn_after_fp"
    /\ IF dirVersion # fp THEN
           IF attempt < 2 THEN
               /\ fp' = dirVersion
               /\ attempt' = attempt + 1
               /\ pc' = "scan_attempt"
           ELSE
               /\ UNCHANGED <<fp, attempt>>
               /\ pc' = "loop"
       ELSE
           /\ UNCHANGED <<fp, attempt>>
           /\ pc' = "warn_after_inbox"
    /\ UNCHANGED <<expectBoth, m1, badFile, dirVersion, knownWarnings, initialWarnings,
                   hasDeadline, deadlinePassed, settleTruncated, exitCode,
                   deliveredMsg, waitWroteReceipt>>

WarnAfterInbox ==
    /\ pc = "warn_after_inbox"
    /\ IF Ready THEN
           /\ pc' = "done"
           /\ exitCode' = 0
           /\ deliveredMsg' = TRUE
           /\ UNCHANGED attempt
       ELSE IF (InboxWarnings \ knownWarnings) # {} THEN
           /\ pc' = "done"
           /\ exitCode' = 3
           /\ deliveredMsg' = FALSE
           /\ UNCHANGED attempt
       ELSE IF attempt < 2 THEN
           /\ attempt' = attempt + 1
           /\ pc' = "scan_attempt"
           /\ UNCHANGED <<exitCode, deliveredMsg>>
       ELSE
           /\ pc' = "loop"
           /\ UNCHANGED <<attempt, exitCode, deliveredMsg>>
    /\ UNCHANGED <<expectBoth, m1, badFile, dirVersion, fp, knownWarnings, initialWarnings,
                   hasDeadline, deadlinePassed, settleTruncated, waitWroteReceipt>>

RecvSIGINT ==
    /\ pc # "done"
    /\ pc' = "done"
    /\ exitCode' = 130
    /\ deliveredMsg' = FALSE
    /\ UNCHANGED <<expectBoth, m1, badFile, dirVersion, fp, knownWarnings, initialWarnings,
                   attempt, hasDeadline, deadlinePassed, settleTruncated,
                   waitWroteReceipt>>

RecvSIGTERM ==
    /\ pc # "done"
    /\ pc' = "done"
    /\ exitCode' = 143
    /\ deliveredMsg' = FALSE
    /\ UNCHANGED <<expectBoth, m1, badFile, dirVersion, fp, knownWarnings, initialWarnings,
                   attempt, hasDeadline, deadlinePassed, settleTruncated,
                   waitWroteReceipt>>

ArriveValidM1 ==
    /\ pc # "done"
    /\ m1 = "absent"
    /\ dirVersion < MaxDirVer
    /\ m1' = "valid_unread"
    /\ dirVersion' = dirVersion + 1
    /\ UNCHANGED <<expectBoth, badFile, pc, fp, knownWarnings, initialWarnings, attempt,
                   hasDeadline, deadlinePassed, settleTruncated, exitCode,
                   deliveredMsg, waitWroteReceipt>>

ArriveConflictM1 ==
    /\ pc # "done"
    /\ m1 \in {"valid_unread", "valid_acked"}
    /\ dirVersion < MaxDirVer
    /\ m1' = "conflicted"
    /\ dirVersion' = dirVersion + 1
    /\ UNCHANGED <<expectBoth, badFile, pc, fp, knownWarnings, initialWarnings, attempt,
                   hasDeadline, deadlinePassed, settleTruncated, exitCode,
                   deliveredMsg, waitWroteReceipt>>

ConcurrentAckM1 ==
    /\ pc # "done"
    /\ m1 = "valid_unread"
    /\ m1' = "valid_acked"
    /\ UNCHANGED <<expectBoth, badFile, dirVersion, pc, fp, knownWarnings, initialWarnings,
                   attempt, hasDeadline, deadlinePassed, settleTruncated,
                   exitCode, deliveredMsg, waitWroteReceipt>>

\* External receipt deletion leaves the message fingerprint unchanged.
RemoveReceipt ==
    /\ pc # "done"
    /\ m1 = "valid_acked"
    /\ m1' = "valid_unread"
    /\ UNCHANGED <<expectBoth, badFile, dirVersion, pc, fp, knownWarnings, initialWarnings,
                   attempt, hasDeadline, deadlinePassed, settleTruncated,
                   exitCode, deliveredMsg, waitWroteReceipt>>

ArriveTransientBad ==
    /\ pc # "done"
    /\ badFile = "absent"
    /\ dirVersion < MaxDirVer
    /\ badFile' = "partial_transient"
    /\ dirVersion' = dirVersion + 1
    /\ UNCHANGED <<expectBoth, m1, pc, fp, knownWarnings, initialWarnings, attempt,
                   hasDeadline, deadlinePassed, settleTruncated, exitCode,
                   deliveredMsg, waitWroteReceipt>>

HealTransientBad ==
    /\ pc # "done"
    /\ badFile = "partial_transient"
    /\ dirVersion < MaxDirVer
    /\ badFile' = "healed_unread"
    /\ dirVersion' = dirVersion + 1
    /\ UNCHANGED <<expectBoth, m1, pc, fp, knownWarnings, initialWarnings, attempt,
                   hasDeadline, deadlinePassed, settleTruncated, exitCode,
                   deliveredMsg, waitWroteReceipt>>

ArrivePersistentBad ==
    /\ pc # "done"
    /\ badFile = "absent"
    /\ dirVersion < MaxDirVer
    /\ badFile' = "malformed_persistent"
    /\ dirVersion' = dirVersion + 1
    /\ UNCHANGED <<expectBoth, m1, pc, fp, knownWarnings, initialWarnings, attempt,
                   hasDeadline, deadlinePassed, settleTruncated, exitCode,
                   deliveredMsg, waitWroteReceipt>>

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
    \/ MsgSettleSleepDone
    \/ MsgSettleFP
    \/ MsgSettleInbox
    \/ WarnSettleImmediateTimeout
    \/ WarnSettleFullSleep
    \/ WarnSettleTruncatedByDeadline
    \/ WarnAfterFP
    \/ WarnAfterInbox
    \/ RecvSIGINT
    \/ RecvSIGTERM
    \/ ArriveValidM1
    \/ ArriveConflictM1
    \/ ConcurrentAckM1
    \/ RemoveReceipt
    \/ ArriveTransientBad
    \/ HealTransientBad
    \/ ArrivePersistentBad
    \/ Terminated

WaitNeverAcknowledges ==
    ~waitWroteReceipt

ExitCodeMatchesDelivery ==
    /\ (exitCode = 0 => (Ready /\ deliveredMsg))
    /\ (exitCode = 4 => (~Ready /\ (deliveredMsg = InboxHasMsg)))
    /\ (exitCode \in {3, 130, 143} => ~deliveredMsg)

NoSwallowedNewWarning ==
    \A w \in Warnings : (w \in InboxWarnings /\ w \notin initialWarnings) => (w \notin knownWarnings)

NoExit3OnTruncatedSettle ==
    (exitCode = 3) => ~settleTruncated

Exit3HasNewWarning ==
    (exitCode = 3) => ((InboxWarnings \ knownWarnings) # {})

====
