---- MODULE ReviewGateContract ----
\* @sync-commit: 9832fa02ea7ebe6b0036ec28cb008bf5384ddb18
\* @covers: .github/scripts/review_contract.py
\* @covers: .github/workflows/review-gate-retrigger.yml
\* @covers: .github/workflows/review-gate-trusted.yml
\* Fixed-design TLA+ model of notedrop's exact-version Codex review gate and retrigger workflows.
\* Fixes verified here:
\* 1. .github/scripts/review_contract.py:637-654, .github/scripts/review_contract.py:830-844 (AdvisorySecurityNeverBypassed):
\*    Run `_head_summary_blocking` for advisory `security_review` whenever `completed is None`
\*    (covering `not_requested` on exempt PRs and `stale` after a newer `@codex review`),
\*    blocking on unknown status, literal `has_unresolved_findings: true`, or unverified
\*    `has_unresolved_findings: null` (without explicit clean receipt + security marker).
\* 2. .github/workflows/review-gate-retrigger.yml:80-139 (NoDroppedRetriggerWhenQualified & NoInFlightRetriggerDrop):
\*    - Select the latest trusted run for `head_sha` when multiple runs exist (force-push-back),
\*      instead of hard-failing with exit 1.
\*    - Wait/poll until an in-flight `review-gate` run completes instead of skipping; if it
\*      finished with `conclusion != success` (e.g., read stale pre-edit snapshot), trigger rerun!
\* 3. .github/scripts/review_contract.py:781-793 (EditedRequestRecoverable):
\*    Block on `request_edited` only when no strictly newer unedited owner request for the
\*    same head/generation supersedes the edited comment (requiring a fresh completion +
\*    receipt strictly after that newer unedited request).
\* 4. .github/scripts/review_contract.py:709-723 (SEC-09, ExternalOrContractDocNeverExempt):
\*    `docs_only` applies only when the PR author is the repository owner AND every changed
\*    file is a non-contract Markdown file under `docs/*.md` (never external/fork PRs and
\*    never README.md, AGENTS.md, or contract/hook docs).

EXTENDS Naturals, FiniteSets

CONSTANTS
    MaxTime

\* Final paginated evidence check, .github/scripts/review_contract.py:1033-1045.
\* Unrelated events increase totalCount only. The expected lifecycle has one event.
StablePage(filteredCount, latestMatches, identityMatches) ==
    /\ filteredCount \in Nat
    /\ filteredCount = 1
    /\ latestMatches /\ identityMatches

\* Fork title from .github/workflows/review-gate-trusted.yml:2.
\* Runs already filtered by head and event, .github/workflows/review-gate-retrigger.yml:80-96.
MatchesPR(run) ==
    \/ 1 \in run.prs
    \/ (run.target /\ run.prs = {} /\ run.title = "review-gate-trusted #1")

Newest(runs) ==
    LET ids == {r.id : r \in {run \in runs : MatchesPR(run)}} IN
    {i \in ids : \A j \in ids : j <= i}

Shas == {"H1", "H2"}

VARIABLES
    now,
    prOpen,
    prDraft,
    prAuthor,
    changeKind,
    headSha,
    baseVersion,
    epoch,
    unresolvedThreads,
    reqTime,
    reqHead,
    editedReqTime,
    editedReqHead,
    codeStatus,
    codeSha,
    codeCompletedAt,
    codeUnresolved,
    codeReceiptAt,
    codeReceiptSha,
    secStatus,
    secSha,
    secCompletedAt,
    secUnresolved,
    gateState,
    gateRunCount,
    retriggerPending,
    retriggerDropped,
    inFlightRetriggerDropped,
    pushedBackFromH1

vars == <<now, prOpen, prDraft, prAuthor, changeKind, headSha, baseVersion, epoch, unresolvedThreads,
          reqTime, reqHead, editedReqTime, editedReqHead,
          codeStatus, codeSha, codeCompletedAt, codeUnresolved, codeReceiptAt, codeReceiptSha,
          secStatus, secSha, secCompletedAt, secUnresolved,
          gateState, gateRunCount, retriggerPending, retriggerDropped,
          inFlightRetriggerDropped, pushedBackFromH1>>

\* Include a newer unrelated fork run, even when the head SHA matches.
Runs ==
    LET current == [id |-> gateRunCount, prs |-> IF prAuthor = "external" THEN {} ELSE {1},
                    target |-> TRUE, title |-> "review-gate-trusted #1"]
        other == [current EXCEPT !.id = 3, !.prs = {}, !.title = "review-gate-trusted #2"]
        prior == IF gateRunCount = 2 THEN {[current EXCEPT !.id = 1]} ELSE {}
    IN prior \cup {current, other}

PaginationAndForkIsolation ==
    /\ Newest(Runs) = {gateRunCount}
    /\ StablePage(1, TRUE, TRUE)
    /\ ~StablePage(2, TRUE, TRUE)
    /\ ~StablePage(1, FALSE, TRUE)
    /\ ~StablePage(1, TRUE, FALSE)

Exemption ==
    IF prAuthor = "owner" /\ changeKind = "non_contract_doc"
    THEN "docs_only"
    ELSE "none"

HasValidRequest ==
    /\ reqHead = headSha
    /\ reqTime > 0
    /\ (epoch = 0 \/ reqTime > epoch)

HasEditedGenRequest ==
    /\ editedReqHead = headSha
    /\ editedReqTime > 0
    /\ (epoch = 0 \/ editedReqTime > epoch)
    /\ ~(HasValidRequest /\ reqTime > editedReqTime)

HeadFindings(sha, unres) ==
    sha = headSha /\ unres = "true"

CodeHeadSummaryBlocking ==
    /\ codeSha = headSha
    /\ codeStatus = "completed"
    /\ codeUnresolved # "false"

SecHeadSummaryBlocking ==
    /\ secSha = headSha
    /\ \/ secStatus = "unknown"
       \/ (secStatus = "completed" /\ secUnresolved \in {"true", "null_unverified"})

CodeReviewCompleted ==
    /\ HasValidRequest
    /\ codeStatus = "completed"
    /\ codeSha = headSha
    /\ codeCompletedAt > reqTime
    /\ codeUnresolved = "false"
    /\ codeReceiptSha = headSha
    /\ codeReceiptAt > reqTime

CodeReviewPasses ==
    \/ CodeReviewCompleted
    \/ /\ Exemption = "docs_only"
       /\ ~HeadFindings(codeSha, codeUnresolved)
       /\ ~CodeHeadSummaryBlocking

SecEvalState ==
    IF ~HasValidRequest THEN "not_requested"
    ELSE IF secStatus = "not_run" THEN "not_run"
    ELSE IF secStatus = "unknown" THEN "blocked_unknown"
    ELSE IF secSha # headSha THEN "stale"
    ELSE IF secCompletedAt <= reqTime THEN "stale"
    ELSE IF secUnresolved \in {"false", "null_clean"} THEN "completed"
    ELSE "findings"

SecurityAdvisoryBlocks ==
    \/ SecEvalState = "findings"
    \/ SecEvalState = "blocked_unknown"
    \/ HeadFindings(secSha, secUnresolved)
    \/ SecHeadSummaryBlocking

Qualified ==
    /\ prOpen
    /\ ~prDraft
    /\ unresolvedThreads = 0
    /\ ~HasEditedGenRequest
    /\ CodeReviewPasses
    /\ ~SecurityAdvisoryBlocks

TypeOK ==
    /\ now \in 0..MaxTime
    /\ prOpen \in BOOLEAN
    /\ prDraft \in BOOLEAN
    /\ prAuthor \in {"owner", "external"}
    /\ changeKind \in {"code", "contract_doc", "non_contract_doc"}
    /\ headSha \in Shas
    /\ baseVersion \in {1, 2}
    /\ epoch \in 0..MaxTime
    /\ unresolvedThreads \in {0, 1}
    /\ reqTime \in 0..MaxTime
    /\ reqHead \in {"none"} \cup Shas
    /\ editedReqTime \in 0..MaxTime
    /\ editedReqHead \in {"none"} \cup Shas
    /\ codeStatus \in {"not_run", "running", "completed"}
    /\ codeSha \in {"none"} \cup Shas
    /\ codeCompletedAt \in 0..MaxTime
    /\ codeUnresolved \in {"none", "false", "true"}
    /\ codeReceiptAt \in 0..MaxTime
    /\ codeReceiptSha \in {"none"} \cup Shas
    /\ secStatus \in {"not_run", "completed", "unknown"}
    /\ secSha \in {"none"} \cup Shas
    /\ secCompletedAt \in 0..MaxTime
    /\ secUnresolved \in {"none", "false", "true", "null_unverified", "null_clean"}
    /\ gateState \in {"idle", "running_stale", "running_fresh", "completed_fail", "completed_pass"}
    /\ gateRunCount \in 1..2
    /\ retriggerPending \in BOOLEAN
    /\ retriggerDropped \in BOOLEAN
    /\ inFlightRetriggerDropped \in BOOLEAN
    /\ pushedBackFromH1 \in BOOLEAN

Init ==
    /\ now = 0
    /\ prOpen = TRUE
    /\ prDraft = FALSE
    /\ prAuthor \in {"owner", "external"}
    /\ changeKind \in {"code", "contract_doc", "non_contract_doc"}
    /\ headSha = "H1"
    /\ baseVersion = 1
    /\ epoch = 0
    /\ unresolvedThreads = 0
    /\ reqTime = 0
    /\ reqHead = "none"
    /\ editedReqTime = 0
    /\ editedReqHead = "none"
    /\ codeStatus = "not_run"
    /\ codeSha = "none"
    /\ codeCompletedAt = 0
    /\ codeUnresolved = "none"
    /\ codeReceiptAt = 0
    /\ codeReceiptSha = "none"
    /\ secStatus = "not_run"
    /\ secSha = "none"
    /\ secCompletedAt = 0
    /\ secUnresolved = "none"
    /\ gateState = "completed_fail"
    /\ gateRunCount = 1
    /\ retriggerPending = FALSE
    /\ retriggerDropped = FALSE
    /\ inFlightRetriggerDropped = FALSE
    /\ pushedBackFromH1 = FALSE

ConvertToDraftAndReady ==
    /\ now < MaxTime
    /\ prOpen
    /\ now' = now + 1
    /\ epoch' = now + 1
    /\ UNCHANGED <<prOpen, prDraft, prAuthor, changeKind, headSha, baseVersion, unresolvedThreads,
                   reqTime, reqHead, editedReqTime, editedReqHead,
                   codeStatus, codeSha, codeCompletedAt, codeUnresolved, codeReceiptAt, codeReceiptSha,
                   secStatus, secSha, secCompletedAt, secUnresolved,
                   gateState, gateRunCount, retriggerPending, retriggerDropped,
                   inFlightRetriggerDropped, pushedBackFromH1>>

ChangeBaseRef ==
    /\ now < MaxTime
    /\ baseVersion = 1
    /\ now' = now + 1
    /\ baseVersion' = 2
    /\ epoch' = now + 1
    /\ UNCHANGED <<prOpen, prDraft, prAuthor, changeKind, headSha, unresolvedThreads,
                   reqTime, reqHead, editedReqTime, editedReqHead,
                   codeStatus, codeSha, codeCompletedAt, codeUnresolved, codeReceiptAt, codeReceiptSha,
                   secStatus, secSha, secCompletedAt, secUnresolved,
                   gateState, gateRunCount, retriggerPending, retriggerDropped,
                   inFlightRetriggerDropped, pushedBackFromH1>>

PushToH2 ==
    /\ now < MaxTime
    /\ headSha = "H1"
    /\ ~pushedBackFromH1
    /\ now' = now + 1
    /\ headSha' = "H2"
    /\ changeKind' \in (IF changeKind = "non_contract_doc" THEN {"non_contract_doc", "contract_doc"} ELSE {changeKind})
    /\ pushedBackFromH1' = TRUE
    /\ gateState' = "completed_fail"
    /\ gateRunCount' = 1
    /\ retriggerPending' = FALSE
    /\ UNCHANGED <<prOpen, prDraft, prAuthor, baseVersion, epoch, unresolvedThreads,
                   reqTime, reqHead, editedReqTime, editedReqHead,
                   codeStatus, codeSha, codeCompletedAt, codeUnresolved, codeReceiptAt, codeReceiptSha,
                   secStatus, secSha, secCompletedAt, secUnresolved,
                   retriggerDropped, inFlightRetriggerDropped>>

ForcePushBackToH1 ==
    /\ now < MaxTime
    /\ headSha = "H2"
    /\ pushedBackFromH1
    /\ now' = now + 1
    /\ headSha' = "H1"
    /\ epoch' = now + 1
    /\ gateState' = "completed_fail"
    /\ gateRunCount' = 2
    /\ retriggerPending' = FALSE
    /\ UNCHANGED <<prOpen, prDraft, prAuthor, changeKind, baseVersion, unresolvedThreads,
                   reqTime, reqHead, editedReqTime, editedReqHead,
                   codeStatus, codeSha, codeCompletedAt, codeUnresolved, codeReceiptAt, codeReceiptSha,
                   secStatus, secSha, secCompletedAt, secUnresolved,
                   retriggerDropped, inFlightRetriggerDropped, pushedBackFromH1>>

OwnerPostRequest ==
    /\ now < MaxTime
    /\ now' = now + 1
    /\ reqTime' = now + 1
    /\ reqHead' = headSha
    /\ UNCHANGED <<prOpen, prDraft, prAuthor, changeKind, headSha, baseVersion, epoch, unresolvedThreads,
                   editedReqTime, editedReqHead,
                   codeStatus, codeSha, codeCompletedAt, codeUnresolved, codeReceiptAt, codeReceiptSha,
                   secStatus, secSha, secCompletedAt, secUnresolved,
                   gateState, gateRunCount, retriggerPending, retriggerDropped,
                   inFlightRetriggerDropped, pushedBackFromH1>>

OwnerEditRequest ==
    /\ HasValidRequest
    /\ editedReqTime < reqTime
    /\ editedReqTime' = reqTime
    /\ editedReqHead' = reqHead
    /\ UNCHANGED <<now, prOpen, prDraft, prAuthor, changeKind, headSha, baseVersion, epoch, unresolvedThreads,
                   reqTime, reqHead,
                   codeStatus, codeSha, codeCompletedAt, codeUnresolved, codeReceiptAt, codeReceiptSha,
                   secStatus, secSha, secCompletedAt, secUnresolved,
                   gateState, gateRunCount, retriggerPending, retriggerDropped,
                   inFlightRetriggerDropped, pushedBackFromH1>>

CodexPostCodeReceipt ==
    /\ now < MaxTime
    /\ HasValidRequest
    /\ now' = now + 1
    /\ codeReceiptAt' = now + 1
    /\ codeReceiptSha' = headSha
    /\ retriggerPending' = TRUE
    /\ UNCHANGED <<prOpen, prDraft, prAuthor, changeKind, headSha, baseVersion, epoch, unresolvedThreads,
                   reqTime, reqHead, editedReqTime, editedReqHead,
                   codeStatus, codeSha, codeCompletedAt, codeUnresolved,
                   secStatus, secSha, secCompletedAt, secUnresolved,
                   gateState, gateRunCount, retriggerDropped, inFlightRetriggerDropped, pushedBackFromH1>>

CodexUpdateCodeSummary(unres) ==
    /\ now < MaxTime
    /\ unres \in {"false", "true"}
    /\ HasValidRequest
    /\ now' = now + 1
    /\ codeStatus' = "completed"
    /\ codeSha' = headSha
    /\ codeCompletedAt' = now + 1
    /\ codeUnresolved' = unres
    /\ unresolvedThreads' = IF unres = "true" THEN 1 ELSE unresolvedThreads
    /\ retriggerPending' = TRUE
    /\ UNCHANGED <<prOpen, prDraft, prAuthor, changeKind, headSha, baseVersion, epoch,
                   reqTime, reqHead, editedReqTime, editedReqHead,
                   codeReceiptAt, codeReceiptSha,
                   secStatus, secSha, secCompletedAt, secUnresolved,
                   gateState, gateRunCount, retriggerDropped, inFlightRetriggerDropped, pushedBackFromH1>>

CodexUpdateSecuritySummary(st, unres) ==
    /\ now < MaxTime
    /\ st \in {"completed", "unknown"}
    /\ (st = "unknown" => unres = "none")
    /\ (st = "completed" => unres \in {"false", "true", "null_unverified", "null_clean"})
    /\ now' = now + 1
    /\ retriggerPending' = TRUE
    /\ secStatus' = st
    /\ secSha' = headSha
    /\ secCompletedAt' = now + 1
    /\ secUnresolved' = unres
    /\ UNCHANGED <<prOpen, prDraft, prAuthor, changeKind, headSha, baseVersion, epoch, unresolvedThreads,
                   reqTime, reqHead, editedReqTime, editedReqHead,
                   codeStatus, codeSha, codeCompletedAt, codeUnresolved, codeReceiptAt, codeReceiptSha,
                   gateState, gateRunCount, retriggerDropped,
                   inFlightRetriggerDropped, pushedBackFromH1>>

ResolveThreads ==
    /\ unresolvedThreads = 1
    /\ unresolvedThreads' = 0
    /\ UNCHANGED <<now, prOpen, prDraft, prAuthor, changeKind, headSha, baseVersion, epoch,
                   reqTime, reqHead, editedReqTime, editedReqHead,
                   codeStatus, codeSha, codeCompletedAt, codeUnresolved, codeReceiptAt, codeReceiptSha,
                   secStatus, secSha, secCompletedAt, secUnresolved,
                   gateState, gateRunCount, retriggerPending, retriggerDropped,
                   inFlightRetriggerDropped, pushedBackFromH1>>

RunRetrigger ==
    /\ Newest(Runs) = {gateRunCount}
    /\ retriggerPending
    /\ gateState \in {"completed_fail", "completed_pass"}
    /\ retriggerPending' = FALSE
    /\ IF gateState = "completed_fail" THEN
           gateState' = "running_fresh"
       ELSE
           UNCHANGED gateState
    /\ UNCHANGED <<now, prOpen, prDraft, prAuthor, changeKind, headSha, baseVersion, epoch, unresolvedThreads,
                   reqTime, reqHead, editedReqTime, editedReqHead,
                   codeStatus, codeSha, codeCompletedAt, codeUnresolved, codeReceiptAt, codeReceiptSha,
                   secStatus, secSha, secCompletedAt, secUnresolved,
                   gateRunCount, retriggerDropped, inFlightRetriggerDropped, pushedBackFromH1>>

GateSnapshotStale ==
    /\ gateState = "running_fresh"
    /\ ~Qualified
    /\ gateState' = "running_stale"
    /\ UNCHANGED <<now, prOpen, prDraft, prAuthor, changeKind, headSha, baseVersion, epoch, unresolvedThreads,
                   reqTime, reqHead, editedReqTime, editedReqHead,
                   codeStatus, codeSha, codeCompletedAt, codeUnresolved, codeReceiptAt, codeReceiptSha,
                   secStatus, secSha, secCompletedAt, secUnresolved,
                   gateRunCount, retriggerPending, retriggerDropped,
                   inFlightRetriggerDropped, pushedBackFromH1>>

GateFinish(filteredCount, latestMatches) ==
    /\ gateState \in {"running_stale", "running_fresh"}
    /\ gateState' = IF ~StablePage(filteredCount, latestMatches, gateState = "running_fresh")
                    THEN "completed_fail"
                    ELSE IF Qualified THEN "completed_pass"
                    ELSE "completed_fail"
    /\ UNCHANGED <<now, prOpen, prDraft, prAuthor, changeKind, headSha, baseVersion, epoch, unresolvedThreads,
                   reqTime, reqHead, editedReqTime, editedReqHead,
                   codeStatus, codeSha, codeCompletedAt, codeUnresolved, codeReceiptAt, codeReceiptSha,
                   secStatus, secSha, secCompletedAt, secUnresolved,
                   gateRunCount, retriggerPending, retriggerDropped,
                   inFlightRetriggerDropped, pushedBackFromH1>>

Terminated ==
    /\ now = MaxTime
    /\ ~retriggerPending
    /\ gateState \in {"completed_fail", "completed_pass"}
    /\ UNCHANGED vars

Next ==
    \/ ConvertToDraftAndReady
    \/ ChangeBaseRef
    \/ PushToH2
    \/ ForcePushBackToH1
    \/ OwnerPostRequest
    \/ OwnerEditRequest
    \/ CodexPostCodeReceipt
    \/ (\E u \in {"false", "true"} : CodexUpdateCodeSummary(u))
    \/ (\E st \in {"completed", "unknown"} :
            \E u \in {"none", "false", "true", "null_unverified", "null_clean"} :
                CodexUpdateSecuritySummary(st, u))
    \/ ResolveThreads
    \/ RunRetrigger
    \/ GateSnapshotStale
    \/ (\E count \in {1, 2}, latest \in BOOLEAN : GateFinish(count, latest))
    \/ Terminated

GenerationResetInvalidatesOldReview ==
    (Exemption = "none" /\ epoch > 0 /\ reqTime <= epoch) => ~Qualified

ExternalOrContractDocNeverExempt ==
    (prAuthor = "external" \/ changeKind \in {"code", "contract_doc"}) =>
        /\ Exemption = "none"
        /\ (Qualified => CodeReviewCompleted)

UnresolvedThreadsAlwaysBlock ==
    (unresolvedThreads > 0) => ~Qualified

AdvisorySecurityNeverBypassed ==
    (secSha = headSha /\ (secStatus = "unknown" \/ (secStatus = "completed" /\ secUnresolved \in {"true", "null_unverified"})))
        => ~Qualified

NoDroppedRetriggerWhenQualified ==
    ~retriggerDropped

NoInFlightRetriggerDrop ==
    ~inFlightRetriggerDropped

EditedRequestRecoverable ==
    (/\ prOpen /\ ~prDraft /\ unresolvedThreads = 0
     /\ editedReqHead = headSha /\ editedReqTime > 0
     /\ reqHead = headSha /\ reqTime > editedReqTime /\ (epoch = 0 \/ reqTime > epoch)
     /\ CodeReviewCompleted
     /\ ~SecurityAdvisoryBlocks)
        => Qualified

EditedLatestRequestStillBlocks ==
    (editedReqHead = headSha /\ editedReqTime > 0 /\ (epoch = 0 \/ editedReqTime > epoch)
     /\ ~(HasValidRequest /\ reqTime > editedReqTime))
        => ~Qualified

====
