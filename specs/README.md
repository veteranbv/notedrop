# NoteDrop state models

Run from the repository root with Java and a local `tla2tools.jar`. Set
`TLA2TOOLS_JAR` if the jar is outside the runner's search paths.

    python3 .github/scripts/check_tla.py specs
    python3 .github/scripts/check_tla.py specs --coverage --fail-on-dead-actions

The second command matches CI. It passes `-coverage 1` to TLC, prints
coverage at one-minute intervals and at completion, and fails closed if
coverage output is missing, incomplete, empty, or reports any action with
zero total executions. Each model runs in a temporary directory with its
matching configuration. A terminal self-loop can produce no new distinct
states (`0:N` with `N > 0`) and still passes; `0:0` fails the check.

| Model | What it checks |
| --- | --- |
| MessagePublication | Private staging, atomic linking and keyed retries. Payloads represent semantic fields after v2 and v3 comparison. |
| SessionAndAttach | Session visibility, attachment prechecks and atomic fetch. A crash after an artifact write can leave an unreferenced file. |
| ReadReceiptLifecycle | Receipt validation, a competing local creator before the first write, directory sync and independent readers. |
| WaitClaim | The local lock behind one wait per alias, with two waits and two joins. A join that only looks never turns a wait away. |
| WaitAndSettle | Message fingerprints, warning retries, deadlines, interruption and partial results with two expected peers. Removing a receipt alone leaves the fingerprint unchanged. |
| QuorumWait | Which expected peers remain readable after settling or timing out, including conflicts and concurrent acknowledgements. |
| ReviewGateContract | Review generations, advisory findings, paginated evidence and selection of the newest matching trusted run, including forks. |

The models explore bounded inputs from the paired `.cfg` files. WaitAndSettle
and QuorumWait start after acquiring the local claim and treat output as one
terminal step.
Subprocess tests cover actual locks and signals. The review model uses a
one-event lifecycle page and synthetic run records. Python tests cover
malformed API values. Local checks do not exercise live sync providers,
GitHub or physical disk write caches.

## Keeping models current

Each `@covers` names one repository-relative source path. The drift check
compares it with the last commit that changed the model. So a change to a covered
file and the update of its model belong in the same pull request: check each line
reference against its surrounding function, update transitions and invariants
together, and run both test suites and TLC with coverage.

No model has an `@sync-commit`. With a pinned commit, the check on `main` failed
after each change to a covered file, until a second pull request moved the pin.
