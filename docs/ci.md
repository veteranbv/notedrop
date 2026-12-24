# Checks and pull requests

Changes to notedrop go through a pull request. Keep changes focused, include
regression tests for behavior changes, and run the relevant checks below.
Using the CLI does not require GitHub or a Codex account.

## Local checks

Run from the repository root with Python 3.11+, Git, Ruff 0.12.7, actionlint
1.7.12, zizmor 1.31.1, ShellCheck, and Java + `tla2tools.jar` available:

```sh
python3 -m unittest discover -s tests -v
python3 .agents/skills/verify-notedrop/scripts/verify_notedrop.py
python3 -m unittest discover -s .github/scripts -p 'test_*.py' -v
python3 .github/scripts/check_workflow_pinning.py
python3 .github/scripts/check_tla.py specs --coverage --fail-on-dead-actions
ruff check notedrop tests .github/scripts bin/notedrop properties .agents/skills/verify-notedrop/scripts
ruff format --check notedrop tests .github/scripts bin/notedrop properties .agents/skills/verify-notedrop/scripts
actionlint
zizmor --offline .github
```

To run the isolated Hypothesis property suite locally without adding runtime
dependencies to `notedrop`, install `.github/property-requirements.txt` into a
disposable virtual environment with `--require-hashes --no-deps` and run:

```sh
HYPOTHESIS_PROFILE=ci pytest -p no:cacheprovider properties -v
```

Product tests use temporary mailboxes and fictional data. Review-gate tests
evaluate recorded, redacted review evidence and the workflow files; they do
not contact GitHub. Never use personal mailboxes or credentials as test
fixtures.

Ruff checks Python errors, import ordering, common bug patterns, security
rules, and formatting. It does not perform static type checking. Actionlint
validates workflows and uses ShellCheck for embedded shell. The
action-reference checker scans both `.github/workflows/*.{yml,yaml}` and
`.github/actions/**/action.{yml,yaml}`, enforces full lowercase 40-character
commit SHAs for external actions and `@sha256:<64-hex>` digests for
`docker://` references, allows `pull_request_target` only in
`review-gate-trusted.yml` and `dependabot-auto-merge.yml`, and disallows
`workflow_run`. `check_tla.py` runs TLC model checking on every `.tla`/`.cfg`
specification pair under `specs/` (`MessagePublication.tla`, `QuorumWait.tla`,
`ReadReceiptLifecycle.tla`, `ReviewGateContract.tla`, `SessionAndAttach.tla`,
`WaitAndSettle.tla`, and `WaitClaim.tla`). `QuorumWait.tla` models quorum `wait --expect`
across two expected peers plus optional unrelated or unreadable files,
verifying zero-ack (`QuorumWaitNeverAcknowledges`), full-quorum exit `0`
(`Exit0RequiresFullQuorum`), non-swallowed warnings when a conflict or corrupt
file breaks quorum during settle (`NoSwallowedNewWarningOnQuorumDrop`), no
premature exit `3` after a deadline-truncated settle
(`NoExit3OnTruncatedSettle`), and faithful partial-quorum delivery on timeout
exit `4` (`TimeoutNeverDropsPartialQuorum`). `ReviewGateContract.tla` models
the review gate and retrigger workflows, including
`ExternalOrContractDocNeverExempt`. zizmor audits `.github` offline for
privileged triggers, injection, credential persistence, and permissions; an
intentional finding carries an inline `# zizmor: ignore[...]` with its reason.

## Required checks

- `ci` combines Python 3.11 and 3.14 package-free unit tests and isolated
  empirical CLI verification on macOS and Linux with an isolated deterministic
  Hypothesis `property-tests` job (installed from hash-pinned
  `.github/property-requirements.txt`), lint, formatting, review-gate
  regression tests, TLA+ model checking, and workflow validation. Every
  component job and matrix entry must succeed. Pull requests that touch only
  regular non-executable (`100644`) `docs/*.md` files outside contract and
  security docs (`README.md`, `docs/protocol.md`, `docs/commands.md`,
  `docs/host-integrations.md`, `docs/ci.md`, and `AGENTS.md`) and outside
  `docs/agent-quickstart.md`, which a test reads, skip the `tests`,
  `property-tests`, and `quality` jobs; symlinks, executable mode changes, and
  any other paths run the full suite. `.github/workflows/property-explore.yml`
  runs deeper weekly exploration (`HYPOTHESIS_PROFILE=explore`, 500 examples)
  with a rotating UTC-date seed (or manual `workflow_dispatch` seed replay).
- `review-gate` is a short, one-shot check of the current PR head. It never
  waits for a model. It passes only when the repository owner's
  `@codex review` request names the exact current head commit, Codex has
  posted a typed code-review completion and receipt for that commit after the
  request, and every review thread is resolved. Security review is advisory:
  it is not required, but unresolved findings or unrecognized, missing,
  contradictory, or unverified-null security summary entries on the current
  head block (including on exempt PRs or when a security summary predates a
  newer code-review request). Reactions and clean-sounding prose do not count
  as review evidence. Untyped Codex failure comments after a receipt fail
  closed across review kinds.

`review_contract.py` supports two narrow Codex-review exemptions that waive
only waiting for a code-review receipt (never lifecycle, thread, attribution,
identity, or summary-finding checks): `docs_only` (PRs authored by the
repository owner with no renamed files that touch only non-contract `docs/*.md`
files, excluding `README.md`, `AGENTS.md`, `docs/protocol.md`,
`docs/commands.md`, `docs/host-integrations.md`, and `docs/ci.md`; external or
fork PRs and contract-doc changes never qualify) and
`dependabot_minor_or_patch` (non-`.github/` manifest updates where
every commit is authored by exact Dependabot identity and committed by
Dependabot or GitHub's `noreply@github.com` web-flow committer, and every
SemVer bump is a non-breaking minor/patch bump, with `0.x` restricted to
patch updates; the versions come from the PR title or, for a group, from
Dependabot's commit message).

The gate also rejects AI attribution lines (such as `Co-Authored-By` or
"Generated with" naming an AI tool) in commits, the PR title, and the PR
description, and commits authored or committed by an app or bot account
(exact `dependabot[bot]` noreply identity excepted).

The main branch also requires all review conversations to be resolved,
including advisory findings, and the PR branch to be up to date. These
requirements apply to administrators too. Address review feedback before
merging; do not bypass failed checks.

Contributors do not need to configure Codex. The repository owner requests
review by posting a standalone comment that names the full current
40-character head SHA:

```text
@codex review FULL_CURRENT_HEAD_SHA
```

A short SHA, another user's request, an un-superseded edited request, or a
review of a previous head does not satisfy the gate. If an owner request was
edited, posting a strictly newer unedited `@codex review` for the same head
(after both the edited comment's creation and last edit time) and completing
a fresh review and receipt afterward recovers cleanly without resetting the
generation. Marking a draft ready, reopening, force-pushing, or
changing the base starts a new review generation, so earlier requests and
reviews no longer count. After pushing changes, ask the owner for a fresh
review.

## Maintaining the workflows

External actions use full lowercase 40-character commit SHAs. Dependabot
proposes action updates; Ruff, zizmor, actionlint, and `tla2tools.jar`
downloads use pinned versions and SHA-256 checksums. Update each tool's
version and checksum together, and verify the release.

`dependabot-auto-merge.yml` runs on `pull_request_target` without checking out
PR code and enables GitHub squash auto-merge only for same-repository
Dependabot (`user.id == 49699333`, `dependabot[bot]`) minor and patch updates
in the explicitly allowlisted `github-actions` ecosystem. Because `.github/`
paths are excluded from review exemptions, those PRs still require an
owner-requested Codex review before auto-merge can complete.

The gate checks out only its two evaluator files
(`.github/scripts/review_qualification.py` and `review_contract.py`) from the
default-branch tip (`github.sha`), never the PR head or the PR's chosen base
branch, without persisted credentials, and runs them with `python3 -I` and a
read-only token. It never checks out PR code, so a proposed evaluator change
cannot replace the established evaluator for that PR. Workflow changes still
require careful maintainer review.

`review-gate-retrigger` re-runs the existing gate job in place on
`issue_comment` events when Codex posts a review receipt (`created`) or
records a completed review in its typed summary (`edited`), rather than
creating a duplicate required check. It does not use `pull_request_review`
(which runs PR code). Only the Codex bot's events on open PRs start it, and it
never checks out PR code or interpolates comment bodies into shell. When
multiple runs exist for the same head SHA (such as after a force-push back),
it selects the newest matching run; when a matching run is still in flight, it
polls boundedly until completion, verifies the PR is still open on the same
head SHA, and triggers one fresh rerun so newly arrived receipts or advisory
findings are always evaluated. Resolving a thread, marking ready,
reopening, and missed events do not trigger it; the maintainer's tooling
re-runs the existing gate job afterward.

`review-gate-retrigger` is not a required check. Branch protection lives in
GitHub settings, separately from these workflow files. Fork maintainers must
choose their own required checks and configure Codex if retaining this gate.
The current authorization policy uses the repository owner's login; an
organization-owned fork needs an explicit trusted-maintainer policy.

## Publishing releases

`.github/workflows/release.yml` runs on published GitHub Releases (`release:
[published]`) and uses PyPI OIDC Trusted Publishing so no long-lived API token
is stored in repository secrets:

- The `build` job runs with read-only `contents: read` permission, verifies that
  the release tag matches `v<notedrop.__version__>`, runs the full unit test
  suite, builds the sdist and wheel with `uv build`, verifies that
  `notedrop/SKILL.md` is packaged in both the wheel and sdist (along with
  `LICENSE` in the sdist), verifies the wheel `METADATA` contains zero
  `Requires-Dist:` entries, smoke-tests installing and running the wheel
  offline in an isolated virtualenv (`notedrop --help` and `notedrop skill`),
  and uploads `dist/`.
- The `publish` job runs in the `pypi` GitHub Environment with only
  `id-token: write`, downloads the built `dist/` artifact, and publishes it via
  pinned `pypa/gh-action-pypi-publish`.

All actions in `release.yml` are pinned to full 40-character commit SHAs and
checked by `check_workflow_pinning.py`, `zizmor`, and `actionlint`.
