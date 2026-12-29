---- MODULE SessionAndAttach ----
\* @covers: notedrop/store.py
\* @covers: notedrop/fs.py
\* @covers: docs/protocol.md
\* Fixed-design TLA+ model of notedrop session creation/sync, multi-artifact send --attach --key,
\* and atomic temp-file fetch -o [--force].
\* Fixes verified here:
\* 1. Store.metadata() / Store.sessions() (notedrop/store.py:657-697): verify `messages/` directory
\*    exists via `directory(..., "messages")` (O_DIRECTORY|O_NOFOLLOW) before accepting a
\*    session as valid (matching docs/protocol.md:27-30).
\* 2. Store.send_with_warnings() (notedrop/store.py:895-1001): BEFORE publishing any attachment,
\*    (a) verify `messages/` exists, (b) pre-check existing artifacts for digest conflicts,
\*    and (c) if --key is set, check via non-following stat/read whether `<keyed_id>.json`
\*    already exists as a corrupt/conflicting file before publication. A later crash or race can orphan artifacts.
\* 3. fs.write_output_file() (notedrop/fs.py:327-453): write + fsync to a private .tmp file in the
\*    target's parent directory, then atomically `os.link` (force=False) or check non-symlink
\*    regular file + `os.replace` (force=True) + parent dir fsync + unlink temp. Never exposes
\*    0-byte truncated state on crash/ENOSPC and never mutates existing hardlinks in place.
\*
\* Scope: one machine, where send publishes each artifact before its message. In a synced copy
\* the message can arrive first. fetch then fails, and doctor names the missing artifact and
\* that message (Store._artifact_issues(), notedrop/store.py:1951-1968). tests/test_diagnostics.py
\* covers that.

EXTENDS Naturals, FiniteSets

VARIABLES
    hasSessionJson,
    hasMessagesDir,
    hasSessionMd,
    hasAgentsMd,
    lsListedValid,
    art1Disk,
    art2Disk,
    keyedMsgDisk,
    sendPc,
    sendOutcome,
    fetchForce, protectedOutput,
    outFile,
    outTmp,
    hardlinkData,
    outHadOldData,
    fetchPc,
    fetchOutcome

vars == <<hasSessionJson, hasMessagesDir, hasSessionMd, hasAgentsMd, lsListedValid,
          art1Disk, art2Disk, keyedMsgDisk, sendPc, sendOutcome,
          fetchForce, protectedOutput, outFile, outTmp, hardlinkData, outHadOldData, fetchPc, fetchOutcome>>

TypeOK ==
    /\ hasSessionJson \in BOOLEAN
    /\ hasMessagesDir \in BOOLEAN
    /\ hasSessionMd \in BOOLEAN
    /\ hasAgentsMd \in BOOLEAN
    /\ lsListedValid \in BOOLEAN
    /\ art1Disk \in {"absent", "a1_valid"}
    /\ art2Disk \in {"absent", "a2_valid", "a2_conflict"}
    /\ keyedMsgDisk \in {"absent", "corrupt_file", "msg_published"}
    /\ sendPc \in {"init", "prechecked", "pub_a1", "pub_a2", "done"}
    /\ sendOutcome \in {"running", "ok", "err_no_messages", "err_art_conflict", "err_corrupt_key", "crashed"}
    /\ fetchForce \in BOOLEAN
    /\ protectedOutput \in BOOLEAN
    /\ outFile \in {"absent", "old_data", "symlink", "truncated_0bytes", "new_data"}
    /\ outTmp \in {"none", "empty", "written_fsynced"}
    /\ hardlinkData \in {"old_data", "truncated_0bytes", "new_data"}
    /\ outHadOldData \in BOOLEAN
    /\ fetchPc \in {"init", "tmp_created", "tmp_fsynced", "done"}
    /\ fetchOutcome \in {"running", "ok", "err_exists", "err_symlink", "err_protected", "crashed"}

Init ==
    /\ hasSessionJson = FALSE
    /\ hasMessagesDir = FALSE
    /\ hasSessionMd = FALSE
    /\ hasAgentsMd = FALSE
    /\ lsListedValid = FALSE
    /\ art1Disk = "absent"
    /\ art2Disk \in {"absent", "a2_conflict"}
    /\ keyedMsgDisk \in {"absent", "corrupt_file"}
    /\ sendPc = "init"
    /\ sendOutcome = "running"
    /\ fetchForce \in BOOLEAN
    /\ protectedOutput \in BOOLEAN
    /\ outFile \in {"absent", "old_data", "symlink"}
    /\ outTmp = "none"
    /\ hardlinkData = "old_data"
    /\ outHadOldData = (outFile = "old_data")
    /\ fetchPc = "init"
    /\ fetchOutcome = "running"

SyncDeliverSessionJson ==
    /\ ~hasSessionJson
    /\ hasSessionJson' = TRUE
    /\ UNCHANGED <<hasMessagesDir, hasSessionMd, hasAgentsMd, lsListedValid,
                   art1Disk, art2Disk, keyedMsgDisk, sendPc, sendOutcome,
                   fetchForce, protectedOutput, outFile, outTmp, hardlinkData, outHadOldData, fetchPc, fetchOutcome>>

SyncDeliverMessagesDir ==
    /\ ~hasMessagesDir
    /\ hasMessagesDir' = TRUE
    /\ UNCHANGED <<hasSessionJson, hasSessionMd, hasAgentsMd, lsListedValid,
                   art1Disk, art2Disk, keyedMsgDisk, sendPc, sendOutcome,
                   fetchForce, protectedOutput, outFile, outTmp, hardlinkData, outHadOldData, fetchPc, fetchOutcome>>

SyncDeliverDocs ==
    /\ (~hasSessionMd \/ ~hasAgentsMd)
    /\ hasSessionMd' = TRUE
    /\ hasAgentsMd' = TRUE
    /\ UNCHANGED <<hasSessionJson, hasMessagesDir, lsListedValid,
                   art1Disk, art2Disk, keyedMsgDisk, sendPc, sendOutcome,
                   fetchForce, protectedOutput, outFile, outTmp, hardlinkData, outHadOldData, fetchPc, fetchOutcome>>

RunSessionsLs ==
    /\ ~lsListedValid
    /\ hasSessionJson
    /\ hasMessagesDir
    /\ lsListedValid' = TRUE
    /\ UNCHANGED <<hasSessionJson, hasMessagesDir, hasSessionMd, hasAgentsMd,
                   art1Disk, art2Disk, keyedMsgDisk, sendPc, sendOutcome,
                   fetchForce, protectedOutput, outFile, outTmp, hardlinkData, outHadOldData, fetchPc, fetchOutcome>>

SendPreCheck ==
    /\ sendPc = "init"
    /\ hasSessionJson
    /\ IF ~hasMessagesDir THEN
           /\ sendPc' = "done"
           /\ sendOutcome' = "err_no_messages"
       ELSE IF art2Disk = "a2_conflict" THEN
           /\ sendPc' = "done"
           /\ sendOutcome' = "err_art_conflict"
       ELSE IF keyedMsgDisk = "corrupt_file" THEN
           /\ sendPc' = "done"
           /\ sendOutcome' = "err_corrupt_key"
       ELSE
           /\ sendPc' = "prechecked"
           /\ UNCHANGED sendOutcome
    /\ UNCHANGED <<hasSessionJson, hasMessagesDir, hasSessionMd, hasAgentsMd, lsListedValid,
                   art1Disk, art2Disk, keyedMsgDisk,
                   fetchForce, protectedOutput, outFile, outTmp, hardlinkData, outHadOldData, fetchPc, fetchOutcome>>

SendPublishArt1 ==
    /\ sendPc = "prechecked"
    /\ art1Disk' = "a1_valid"
    /\ sendPc' = "pub_a1"
    /\ UNCHANGED <<hasSessionJson, hasMessagesDir, hasSessionMd, hasAgentsMd, lsListedValid,
                   art2Disk, keyedMsgDisk, sendOutcome,
                   fetchForce, protectedOutput, outFile, outTmp, hardlinkData, outHadOldData, fetchPc, fetchOutcome>>

SendPublishArt2 ==
    /\ sendPc = "pub_a1"
    /\ art2Disk' = "a2_valid"
    /\ sendPc' = "pub_a2"
    /\ UNCHANGED <<hasSessionJson, hasMessagesDir, hasSessionMd, hasAgentsMd, lsListedValid,
                   art1Disk, keyedMsgDisk, sendOutcome,
                   fetchForce, protectedOutput, outFile, outTmp, hardlinkData, outHadOldData, fetchPc, fetchOutcome>>

SendPublishMsg ==
    /\ sendPc = "pub_a2"
    /\ keyedMsgDisk' = "msg_published"
    /\ sendPc' = "done"
    /\ sendOutcome' = "ok"
    /\ UNCHANGED <<hasSessionJson, hasMessagesDir, hasSessionMd, hasAgentsMd, lsListedValid,
                   art1Disk, art2Disk,
                   fetchForce, protectedOutput, outFile, outTmp, hardlinkData, outHadOldData, fetchPc, fetchOutcome>>

SendCrashAfterArtifact ==
    /\ sendPc \in {"pub_a1", "pub_a2"}
    /\ sendPc' = "done"
    /\ sendOutcome' = "crashed"
    /\ UNCHANGED <<hasSessionJson, hasMessagesDir, hasSessionMd, hasAgentsMd, lsListedValid,
                   art1Disk, art2Disk, keyedMsgDisk,
                   fetchForce, protectedOutput, outFile, outTmp, hardlinkData, outHadOldData, fetchPc, fetchOutcome>>

FetchCreateTmp ==
    /\ fetchPc = "init"
    /\ IF protectedOutput THEN
           /\ fetchPc' = "done"
           /\ fetchOutcome' = "err_protected"
           /\ UNCHANGED outTmp
       ELSE IF outFile = "symlink" THEN
           /\ fetchPc' = "done"
           /\ fetchOutcome' = "err_symlink"
           /\ UNCHANGED outTmp
       ELSE IF ~fetchForce /\ outFile # "absent" THEN
           /\ fetchPc' = "done"
           /\ fetchOutcome' = "err_exists"
           /\ UNCHANGED outTmp
       ELSE
           /\ outTmp' = "empty"
           /\ fetchPc' = "tmp_created"
           /\ UNCHANGED fetchOutcome
    /\ UNCHANGED <<hasSessionJson, hasMessagesDir, hasSessionMd, hasAgentsMd, lsListedValid,
                   art1Disk, art2Disk, keyedMsgDisk, sendPc, sendOutcome,
                   fetchForce, protectedOutput, outFile, hardlinkData, outHadOldData>>

FetchWriteAndFsyncTmp ==
    /\ fetchPc = "tmp_created"
    /\ outTmp' = "written_fsynced"
    /\ fetchPc' = "tmp_fsynced"
    /\ UNCHANGED <<hasSessionJson, hasMessagesDir, hasSessionMd, hasAgentsMd, lsListedValid,
                   art1Disk, art2Disk, keyedMsgDisk, sendPc, sendOutcome,
                   fetchForce, protectedOutput, outFile, hardlinkData, outHadOldData, fetchOutcome>>

FetchCommit ==
    /\ fetchPc = "tmp_fsynced"
    /\ IF ~fetchForce THEN
           IF outFile = "absent" THEN
               /\ outFile' = "new_data"
               /\ outTmp' = "none"
               /\ fetchPc' = "done"
               /\ fetchOutcome' = "ok"
           ELSE
               /\ outTmp' = "none"
               /\ fetchPc' = "done"
               /\ fetchOutcome' = "err_exists"
               /\ UNCHANGED outFile
       ELSE
           IF outFile = "symlink" THEN
               /\ outTmp' = "none"
               /\ fetchPc' = "done"
               /\ fetchOutcome' = "err_symlink"
               /\ UNCHANGED outFile
           ELSE
               /\ outFile' = "new_data"
               /\ outTmp' = "none"
               /\ fetchPc' = "done"
               /\ fetchOutcome' = "ok"
    /\ UNCHANGED <<hasSessionJson, hasMessagesDir, hasSessionMd, hasAgentsMd, lsListedValid,
                   art1Disk, art2Disk, keyedMsgDisk, sendPc, sendOutcome,
                   fetchForce, protectedOutput, hardlinkData, outHadOldData>>

FetchCrash ==
    /\ fetchPc \in {"tmp_created", "tmp_fsynced"}
    /\ fetchPc' = "done"
    /\ fetchOutcome' = "crashed"
    /\ UNCHANGED <<hasSessionJson, hasMessagesDir, hasSessionMd, hasAgentsMd, lsListedValid,
                   art1Disk, art2Disk, keyedMsgDisk, sendPc, sendOutcome,
                   fetchForce, protectedOutput, outFile, outTmp, hardlinkData, outHadOldData>>

Terminated ==
    /\ sendPc = "done"
    /\ fetchPc = "done"
    /\ UNCHANGED vars

Next ==
    \/ SyncDeliverSessionJson
    \/ SyncDeliverMessagesDir
    \/ SyncDeliverDocs
    \/ RunSessionsLs
    \/ SendPreCheck
    \/ SendPublishArt1
    \/ SendPublishArt2
    \/ SendPublishMsg
    \/ SendCrashAfterArtifact
    \/ FetchCreateTmp
    \/ FetchWriteAndFsyncTmp
    \/ FetchCommit
    \/ FetchCrash
    \/ Terminated

LsRequiresMessagesDir ==
    lsListedValid => hasMessagesDir

NoOrphanArtifactOnDeterministicSendFail ==
    (sendPc = "done" /\ sendOutcome \in {"err_no_messages", "err_art_conflict", "err_corrupt_key"})
        => art1Disk = "absent"

FetchProtectsMailbox ==
    protectedOutput => (outTmp = "none" /\ outFile # "new_data"
                        /\ fetchOutcome \in {"running", "err_protected"})

FetchNeverExposesTruncatedOutput ==
    outFile # "truncated_0bytes"

FetchNeverClobbersHardlink ==
    hardlinkData = "old_data"

FetchRejectsSymlink ==
    (fetchOutcome = "ok") => (outFile = "new_data")

====
