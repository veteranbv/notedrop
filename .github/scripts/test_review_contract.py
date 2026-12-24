# Vendored copy of the shared review-contract smoke test. Do not edit here;
# change it at its source and re-vendor.
# Standard-library smoke test for the vendored review contract; the full
# conformance matrix runs at the source (tools/tests/test_review_contract.py).
"""The vendored contract loads uninstalled and still qualifies review evidence.

The fixture is real Codex evidence with every identity replaced by a synthetic
one (owner, repository, PR, commits, comment IDs, links); markers, timing and
SHA relationships are unchanged.
"""

from __future__ import annotations

import ast
import copy
import importlib.util
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
CONTRACT = HERE / "review_contract.py"
QUALIFICATION = HERE / "review_qualification.py"
FIXTURE = HERE / "fixtures" / "codex_review" / "synthetic_review.json"

_spec = importlib.util.spec_from_file_location("review_contract", CONTRACT)
assert _spec is not None and _spec.loader is not None
rc = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = rc  # dataclasses resolve annotations via sys.modules
_spec.loader.exec_module(rc)

_qspec = importlib.util.spec_from_file_location("review_qualification", QUALIFICATION)
assert _qspec is not None and _qspec.loader is not None
rq = importlib.util.module_from_spec(_qspec)
sys.modules[_qspec.name] = rq
_qspec.loader.exec_module(rq)

TRAILER = "Co-Authored-By: Claude <noreply@example.test>"
DEPENDABOT_EMAIL = "49699333+dependabot[bot]@users.noreply.github.com"


def _base() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _request(snapshot: dict) -> dict:
    return next(c for c in snapshot["comments"] if c["body"].startswith("@codex"))


def _summary_comment(snapshot: dict) -> dict:
    return next(
        c
        for c in snapshot["comments"]
        if c["author"] == rc.BOT_LOGIN
        and c["body"].startswith("<!-- codex-pull-request-review-summary -->")
    )


def _replace_summary_state(snapshot: dict, state: dict) -> None:
    comment = _summary_comment(snapshot)
    encoded = json.dumps(state, sort_keys=True, separators=(",", ":"))
    comment["body"] = rc._STATE_RE.sub(f"<!-- codex-review-state:v1 {encoded} -->", comment["body"])


def _exempt_docs_snapshot() -> dict:
    snapshot = _base()
    snapshot["pr_author"] = snapshot["owner"]
    snapshot["changed_files"] = ["docs/sync.md"]
    snapshot["has_renamed_files"] = False
    snapshot["comments"].remove(_request(snapshot))
    return snapshot


def _dependabot_snapshot(title: str = "Bump foo from 1.2.3 to 1.2.4") -> dict:
    snapshot = _base()
    snapshot["pr_author"] = "dependabot[bot]"
    snapshot["title"] = title
    snapshot["changed_files"] = ["uv.lock"]
    snapshot["has_renamed_files"] = False
    snapshot["comments"] = []
    snapshot["commits"] = [
        {
            "sha": snapshot["head_sha"],
            "message": title,
            "author_email": DEPENDABOT_EMAIL,
            "committer_email": DEPENDABOT_EMAIL,
        }
    ]
    return snapshot


class ReviewContractSmokeTest(unittest.TestCase):
    def assert_blocked(self, snapshot: dict, reason: str) -> None:
        verdict = rc.evaluate(snapshot)
        self.assertFalse(verdict.qualified)
        self.assertIn(reason, verdict.reasons)

    def test_evidence_qualifies(self) -> None:
        verdict = rc.evaluate(_base())
        self.assertTrue(verdict.qualified, verdict.reasons)

    def test_contract_is_standard_library_only(self) -> None:
        tree = ast.parse(CONTRACT.read_text(encoding="utf-8"))
        modules = {
            alias.name.split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        } | {
            (node.module or "").split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.level == 0
        }
        self.assertLessEqual(modules, set(sys.stdlib_module_names))

    def test_missing_owner_request_blocks(self) -> None:
        snapshot = _base()
        snapshot["comments"].remove(_request(snapshot))
        verdict = rc.evaluate(snapshot)
        self.assertFalse(verdict.qualified)

    def test_request_from_someone_else_blocks(self) -> None:
        snapshot = _base()
        _request(snapshot)["author"] = "someone-else"
        self.assertFalse(rc.evaluate(snapshot).qualified)

    def test_edited_request_blocks(self) -> None:
        snapshot = _base()
        _request(snapshot)["edited"] = True
        self.assertFalse(rc.evaluate(snapshot).qualified)

    def test_request_for_another_head_does_not_authorize(self) -> None:
        snapshot = _base()
        head = snapshot["head_sha"]
        _request(snapshot)["body"] = f"@codex review {'0' * 40}\nThe new head is {head}."
        self.assertFalse(rc.evaluate(snapshot).qualified)

    def test_new_head_invalidates_review(self) -> None:
        snapshot = _base()
        snapshot["head_sha"] = "0" * 40
        self.assertFalse(rc.evaluate(snapshot).qualified)

    def test_unresolved_thread_blocks(self) -> None:
        snapshot = _base()
        snapshot["unresolved_threads"] = 1
        self.assert_blocked(snapshot, "unresolved_threads")

    def test_ai_attribution_blocks(self) -> None:
        snapshot = copy.deepcopy(_base())
        snapshot["commits"][0]["message"] += f"\n\n{TRAILER}"
        self.assertFalse(rc.evaluate(snapshot).qualified)

    # F-2 / SEC-06: advisory security_review and exempt code_review summary integrity
    def test_exempt_advisory_security_null_findings_without_clean_receipt_blocks(self) -> None:
        snapshot = _exempt_docs_snapshot()
        head = snapshot["head_sha"]
        # Remove clean security receipt so null findings are unverified.
        snapshot["comments"] = [
            c for c in snapshot["comments"] if "Codex Security Review" not in c["body"]
        ]
        _replace_summary_state(
            snapshot,
            {
                "code_review": {
                    "commit_sha": head,
                    "has_any_findings": False,
                    "has_unresolved_findings": False,
                    "status": "completed",
                },
                "security_review": {
                    "commit_sha": head,
                    "has_any_findings": None,
                    "has_unresolved_findings": None,
                    "status": "completed",
                },
            },
        )
        self.assert_blocked(snapshot, "security_review:findings_unknown")

    def test_exempt_advisory_security_null_findings_with_clean_receipt_passes(self) -> None:
        snapshot = _exempt_docs_snapshot()
        head = snapshot["head_sha"]
        _replace_summary_state(
            snapshot,
            {
                "code_review": {
                    "commit_sha": head,
                    "has_any_findings": False,
                    "has_unresolved_findings": False,
                    "status": "completed",
                },
                "security_review": {
                    "commit_sha": head,
                    "has_any_findings": None,
                    "has_unresolved_findings": None,
                    "status": "completed",
                },
            },
        )
        verdict = rc.evaluate(snapshot)
        self.assertTrue(verdict.qualified, verdict.reasons)

    def test_exempt_advisory_security_unknown_status_blocks(self) -> None:
        snapshot = _exempt_docs_snapshot()
        head = snapshot["head_sha"]
        _replace_summary_state(
            snapshot,
            {
                "code_review": {
                    "commit_sha": head,
                    "has_any_findings": False,
                    "has_unresolved_findings": False,
                    "status": "completed",
                },
                "security_review": {
                    "commit_sha": head,
                    "has_any_findings": None,
                    "has_unresolved_findings": None,
                    "status": "failed",
                },
            },
        )
        self.assert_blocked(snapshot, "security_review:summary_kind_unknown")

    def test_exempt_advisory_security_missing_entry_blocks(self) -> None:
        snapshot = _exempt_docs_snapshot()
        head = snapshot["head_sha"]
        _replace_summary_state(
            snapshot,
            {
                "code_review": {
                    "commit_sha": head,
                    "has_any_findings": False,
                    "has_unresolved_findings": False,
                    "status": "completed",
                },
            },
        )
        self.assert_blocked(snapshot, "security_review:summary_kind_missing")

    def test_exempt_advisory_security_row_contradiction_blocks(self) -> None:
        snapshot = _exempt_docs_snapshot()
        summary = _summary_comment(snapshot)
        summary["body"] = summary["body"].replace(
            "| 🔒 **Security Review** | ✅ **Completed**",
            "| 🔒 **Security Review** | ⏳ **Running**",
        )
        self.assert_blocked(snapshot, "security_review:summary_row_contradicts_state")

    def test_stale_advisory_security_null_findings_without_clean_receipt_blocks(self) -> None:
        snapshot = _base()
        head = snapshot["head_sha"]
        # Security review completed at 05:13:33; move owner request after security completion
        # while keeping code review completion + receipt after the newer request.
        req = _request(snapshot)
        req["created_at"] = "2026-10-27T05:14:00Z"
        summary = _summary_comment(snapshot)
        summary["body"] = summary["body"].replace(
            "2026-10-27T05:12:38.822039Z",
            "2026-10-27T05:15:00.000000Z",
        )
        for comment in snapshot["comments"]:
            if comment["id"] == 1003:
                comment["created_at"] = "2026-10-27T05:14:59Z"
        # Drop clean security receipt so null findings cannot be verified clean.
        snapshot["comments"] = [
            c for c in snapshot["comments"] if "Codex Security Review" not in c["body"]
        ]
        _replace_summary_state(
            snapshot,
            {
                "code_review": {
                    "commit_sha": head,
                    "has_any_findings": False,
                    "has_unresolved_findings": False,
                    "status": "completed",
                },
                "security_review": {
                    "commit_sha": head,
                    "has_any_findings": None,
                    "has_unresolved_findings": None,
                    "status": "completed",
                },
            },
        )
        self.assert_blocked(snapshot, "security_review:findings_unknown")

    def test_exempt_code_review_missing_entry_and_row_contradiction_block(self) -> None:
        missing_snap = _exempt_docs_snapshot()
        head = missing_snap["head_sha"]
        _replace_summary_state(
            missing_snap,
            {
                "security_review": {
                    "commit_sha": head,
                    "has_any_findings": False,
                    "has_unresolved_findings": False,
                    "status": "completed",
                },
            },
        )
        self.assert_blocked(missing_snap, "code_review:summary_kind_missing")

        contradict_snap = _exempt_docs_snapshot()
        summary = _summary_comment(contradict_snap)
        summary["body"] = summary["body"].replace(
            "| 📝 **Code Review** | ✅ **Completed**",
            "| 📝 **Code Review** | ⏳ **Running**",
        )
        self.assert_blocked(contradict_snap, "code_review:summary_row_contradicts_state")

    # F-6 / SEC-17: exact Dependabot email regex in _identity_violations
    def test_spoofed_dependabot_substring_email_blocks(self) -> None:
        for spoofed in (
            "12345+evil-dependabot[bot]@users.noreply.github.com",
            "99999999+dependabot[bot]@users.noreply.github.com",
            "evildependabot[bot]@users.noreply.github.com",
        ):
            with self.subTest(email=spoofed):
                snapshot = copy.deepcopy(_base())
                snapshot["commits"][0]["author_email"] = spoofed
                self.assert_blocked(snapshot, f"non_owner_commit:{snapshot['head_sha'][:7]}")

    def test_exact_dependabot_emails_allowed(self) -> None:
        for valid in (
            "49699333+dependabot[bot]@users.noreply.github.com",
            "dependabot[bot]@users.noreply.github.com",
        ):
            with self.subTest(email=valid):
                snapshot = copy.deepcopy(_base())
                snapshot["commits"][0]["author_email"] = valid
                snapshot["commits"][0]["committer_email"] = valid
                verdict = rc.evaluate(snapshot)
                self.assertTrue(verdict.qualified, verdict.reasons)

    # F-5 / SEC-07: dependabot_minor_or_patch commit identity & all-semver validation
    def test_dependabot_exemption_requires_all_commits_from_dependabot(self) -> None:
        ok_snap = _dependabot_snapshot()
        self.assertEqual(rc.review_exemption(ok_snap), "dependabot_minor_or_patch")
        self.assertTrue(rc.evaluate(ok_snap).qualified)

        # Real GitHub Dependabot commits use GitHub web-flow committer noreply@github.com.
        webflow_snap = _dependabot_snapshot()
        webflow_snap["commits"][0]["committer_email"] = "noreply@github.com"
        self.assertEqual(rc.review_exemption(webflow_snap), "dependabot_minor_or_patch")
        self.assertTrue(rc.evaluate(webflow_snap).qualified)

        webflow_upper = _dependabot_snapshot()
        webflow_upper["commits"][0]["committer_email"] = "NOREPLY@GITHUB.COM"
        self.assertEqual(rc.review_exemption(webflow_upper), "dependabot_minor_or_patch")

        # Non-Dependabot author with GitHub web-flow committer must NOT be exempted.
        non_dep_author = _dependabot_snapshot()
        non_dep_author["commits"][0]["author_email"] = "1+example-owner@users.noreply.github.com"
        non_dep_author["commits"][0]["committer_email"] = "noreply@github.com"
        self.assertIsNone(rc.review_exemption(non_dep_author))

        empty_commits = _dependabot_snapshot()
        empty_commits["commits"] = []
        self.assertIsNone(rc.review_exemption(empty_commits))

        mixed_commits = _dependabot_snapshot()
        mixed_commits["commits"].append(
            {
                "sha": "1" * 40,
                "message": "Extra non-dependabot commit",
                "author_email": "1+example-owner@users.noreply.github.com",
                "committer_email": "1+example-owner@users.noreply.github.com",
            }
        )
        self.assertIsNone(rc.review_exemption(mixed_commits))

        non_dep_committer = _dependabot_snapshot()
        non_dep_committer["commits"][0]["committer_email"] = (
            "1+example-owner@users.noreply.github.com"
        )
        self.assertIsNone(rc.review_exemption(non_dep_committer))

    def test_dependabot_exemption_checks_all_semver_matches_and_zero_major(self) -> None:
        # Multi-bump title containing a major bump must not be exempted.
        multi_major = _dependabot_snapshot("Bump a from 1.0.0 to 1.0.1 and b from 1.0.0 to 2.0.0")
        self.assertIsNone(rc.review_exemption(multi_major))

        # Keyword + major bump in title must not be exempted.
        keyword_major = _dependabot_snapshot("Bump minor-and-patch from 1.0.0 to 2.0.0")
        self.assertIsNone(rc.review_exemption(keyword_major))

        # 0.x minor bump is breaking in SemVer and must not be exempted.
        zero_minor = _dependabot_snapshot("Bump foo from 0.1.0 to 0.2.0")
        self.assertIsNone(rc.review_exemption(zero_minor))

        # 0.x patch bump is allowed.
        zero_patch = _dependabot_snapshot("Bump foo from 0.1.0 to 0.1.1")
        self.assertEqual(rc.review_exemption(zero_patch), "dependabot_minor_or_patch")

        # A group title names no versions, so the commit message decides.
        for version, exemption in (("0.14.2", "dependabot_minor_or_patch"), ("0.15.0", None)):
            group = _dependabot_snapshot("Bump the minor-and-patch group with 1 update")
            self.assertIsNone(rc.review_exemption(group))
            group["commits"][0]["message"] = (
                f"Updates `ruff` from 0.14.1 to {version}\n\n---\n"
                "updated-dependencies:\n- dependency-name: ruff\n...\n"
            )
            self.assertEqual(rc.review_exemption(group), exemption)

        # Multi-bump where every bump is minor/patch is allowed.
        multi_ok = _dependabot_snapshot("Bump a from 1.0.0 to 1.1.0 and b from 0.2.1 to 0.2.2")
        self.assertEqual(rc.review_exemption(multi_ok), "dependabot_minor_or_patch")

        # 4-part PEP 440/typeshed minor/patch bumps are allowed; downgrades, major,
        # 5-part, pre-release/suffixed, and 0.x minor bumps remain gated.
        self.assertEqual(
            rc.review_exemption(
                _dependabot_snapshot(
                    "chore(deps-dev): bump types-pyyaml from 6.0.12.20261122 to 6.0.12.20261206"
                )
            ),
            "dependabot_minor_or_patch",
        )
        self.assertEqual(
            rc.review_exemption(_dependabot_snapshot("Bump foo from 0.1.0.1 to 0.1.0.2")),
            "dependabot_minor_or_patch",
        )
        self.assertIsNone(
            rc.review_exemption(_dependabot_snapshot("Bump foo from 0.1.0.1 to 0.2.0.1"))
        )
        self.assertIsNone(
            rc.review_exemption(
                _dependabot_snapshot("Bump foo from 6.0.12.20261206 to 6.0.12.20261122")
            )
        )
        self.assertIsNone(
            rc.review_exemption(
                _dependabot_snapshot("Bump minor-and-patch: foo from 1.2.3.1 to 1.2.3.2-rc1")
            )
        )
        self.assertIsNone(
            rc.review_exemption(
                _dependabot_snapshot("Bump minor-and-patch: foo from 1.2.3.1 to 1.2.3.1.5")
            )
        )

    # F-7: edited request filtered in _latest_request and recoverable via newer unedited request
    def test_edited_request_ignored_by_latest_request_and_recoverable(self) -> None:
        # Edited request alone must block and NOT report code_review completed.
        edited_only = _base()
        _request(edited_only)["edited"] = True
        verdict = rc.evaluate(edited_only)
        self.assertFalse(verdict.qualified)
        self.assertIn("request_edited", verdict.reasons)
        self.assertNotEqual(verdict.kinds["code_review"].state, "completed")

        # Posting a strictly newer unedited request after both created_at and
        # last_edited_at recovers cleanly with fresh review + receipt.
        recovered = _base()
        old_req = _request(recovered)
        old_req["edited"] = True
        old_req["created_at"] = "2026-10-27T05:10:37Z"
        old_req["last_edited_at"] = "2026-10-27T05:10:38Z"
        recovered["comments"].append(
            {
                "id": 1005,
                "author": recovered["owner"],
                "author_type": "User",
                "created_at": "2026-10-27T05:10:39Z",
                "edited": False,
                "body": f"@codex review {recovered['head_sha']}",
            }
        )
        verdict = rc.evaluate(recovered)
        self.assertTrue(verdict.qualified, verdict.reasons)
        self.assertEqual(verdict.requests["code_review"]["id"], 1005)

        # Fail closed if edited request has created_at < latest < last_edited_at.
        edited_after_latest = copy.deepcopy(recovered)
        _request(edited_after_latest)["last_edited_at"] = "2026-10-27T05:10:45Z"
        self.assert_blocked(edited_after_latest, "request_edited")

        # Fail closed if edited=True and last_edited_at is missing.
        missing_edited_at = copy.deepcopy(recovered)
        del _request(missing_edited_at)["last_edited_at"]
        self.assert_blocked(missing_edited_at, "request_edited")

        # Verify GraphQL _comment() preserves lastEditedAt in last_edited_at.
        parsed_comment = rc._comment(
            {
                "databaseId": 77,
                "createdAt": "2026-10-27T05:10:37Z",
                "lastEditedAt": "2026-10-27T05:10:38Z",
                "body": "hello",
                "author": {"__typename": "User", "login": "example-owner"},
            }
        )
        self.assertTrue(parsed_comment["edited"])
        self.assertEqual(parsed_comment["last_edited_at"], "2026-10-27T05:10:38Z")

        # An edited request newer than an earlier unedited request must still block.
        newer_edited = _base()
        newer_edited["comments"].append(
            {
                "id": 1006,
                "author": newer_edited["owner"],
                "author_type": "User",
                "created_at": "2026-10-27T05:10:40Z",
                "last_edited_at": "2026-10-27T05:10:41Z",
                "edited": True,
                "body": f"@codex review {newer_edited['head_sha']}",
            }
        )
        self.assert_blocked(newer_edited, "request_edited")

        # When a lifecycle epoch exists, an edited request with missing, unparseable,
        # or epoch-equal timestamps must fail closed; explicit pre-epoch edits qualify.
        for created_at, edited_at in (
            ("2026-10-27T04:00:00Z", "2026-10-27T05:00:00Z"),
            ("2026-10-27T04:00:00Z", None),
            ("invalid-timestamp", "2026-10-27T04:05:00Z"),
        ):
            with self.subTest(created_at=created_at, edited_at=edited_at):
                snap = _exempt_docs_snapshot()
                snap["lifecycle_events"] = [
                    {"type": "ReopenedEvent", "created_at": "2026-10-27T05:00:00Z"}
                ]
                item: dict = {
                    "id": 1007,
                    "author": snap["owner"],
                    "author_type": "User",
                    "created_at": created_at,
                    "edited": True,
                    "body": f"@codex review {snap['head_sha']}",
                }
                if edited_at is not None:
                    item["last_edited_at"] = edited_at
                snap["comments"].append(item)
                self.assert_blocked(snap, "request_edited")

        pre_epoch_ok = _exempt_docs_snapshot()
        pre_epoch_ok["lifecycle_events"] = [
            {"type": "ReopenedEvent", "created_at": "2026-10-27T05:00:00Z"}
        ]
        pre_epoch_ok["comments"].append(
            {
                "id": 1008,
                "author": pre_epoch_ok["owner"],
                "author_type": "User",
                "created_at": "2026-10-27T04:00:00Z",
                "last_edited_at": "2026-10-27T04:05:00Z",
                "edited": True,
                "body": f"@codex review {pre_epoch_ok['head_sha']}",
            }
        )
        verdict = rc.evaluate(pre_epoch_ok)
        self.assertTrue(verdict.qualified, verdict.reasons)

    def test_pre_epoch_clean_security_receipt_does_not_certify_post_epoch_null_findings(
        self,
    ) -> None:
        snapshot = _exempt_docs_snapshot()
        head = snapshot["head_sha"]
        # Clean security receipt was posted at 05:13:32Z BEFORE lifecycle reset at 05:14:00Z.
        snapshot["lifecycle_events"] = [
            {"type": "BaseRefChangedEvent", "created_at": "2026-10-27T05:14:00Z"}
        ]
        summary = _summary_comment(snapshot)
        summary["body"] = summary["body"].replace(
            "2026-10-27T05:13:33.587046Z",
            "2026-10-27T05:15:00.000000Z",
        )
        _replace_summary_state(
            snapshot,
            {
                "code_review": {
                    "commit_sha": head,
                    "has_any_findings": False,
                    "has_unresolved_findings": False,
                    "status": "completed",
                },
                "security_review": {
                    "commit_sha": head,
                    "has_any_findings": None,
                    "has_unresolved_findings": None,
                    "status": "completed",
                },
            },
        )
        self.assert_blocked(snapshot, "security_review:findings_unknown")

        # Once a post-epoch clean receipt arrives, it qualifies cleanly.
        for comment in snapshot["comments"]:
            if comment["id"] == 1004:
                comment["created_at"] = "2026-10-27T05:14:59Z"
        verdict = rc.evaluate(snapshot)
        self.assertTrue(verdict.qualified, verdict.reasons)

    def test_exempt_advisory_security_not_run_passes(self) -> None:
        snapshot = _exempt_docs_snapshot()
        head = snapshot["head_sha"]
        summary = _summary_comment(snapshot)
        summary["body"] = rc._SECURITY_MARKER_RE.sub("", summary["body"])
        summary["body"] = "\n".join(
            line for line in summary["body"].splitlines() if "**Security Review**" not in line
        )
        _replace_summary_state(
            snapshot,
            {
                "code_review": {
                    "commit_sha": head,
                    "has_any_findings": False,
                    "has_unresolved_findings": False,
                    "status": "completed",
                },
                "security_review": {
                    "commit_sha": None,
                    "has_any_findings": None,
                    "has_unresolved_findings": None,
                    "status": None,
                },
            },
        )
        verdict = rc.evaluate(snapshot)
        self.assertTrue(verdict.qualified, verdict.reasons)

    # SEC-09: docs_only requires owner author and non-contract docs/*.md paths
    def test_docs_only_exemption_allows_owner_non_contract_docs(self) -> None:
        snapshot = _base()
        snapshot["pr_author"] = snapshot["owner"]
        snapshot["changed_files"] = ["docs/sync.md"]
        snapshot["has_renamed_files"] = False
        snapshot["comments"] = []
        self.assertEqual(rc.review_exemption(snapshot), "docs_only")
        verdict = rc.evaluate(snapshot)
        self.assertTrue(verdict.qualified, verdict.reasons)
        self.assertEqual(verdict.exemption, "docs_only")

    def test_docs_only_exemption_rejects_external_or_missing_pr_author(self) -> None:
        for pr_author in ("external-contributor", "", None):
            with self.subTest(pr_author=pr_author):
                snapshot = _base()
                if pr_author is None:
                    snapshot.pop("pr_author", None)
                else:
                    snapshot["pr_author"] = pr_author
                snapshot["changed_files"] = ["docs/sync.md"]
                snapshot["has_renamed_files"] = False
                snapshot["comments"] = []
                self.assertIsNone(rc.review_exemption(snapshot))
                self.assert_blocked(snapshot, "code_review:request_missing")

        # External PRs touching docs/sync.md still qualify once owner-requested
        # Codex review completes normally.
        reviewed_external = _base()
        reviewed_external["pr_author"] = "external-contributor"
        reviewed_external["changed_files"] = ["docs/sync.md"]
        reviewed_external["has_renamed_files"] = False
        self.assertIsNone(rc.review_exemption(reviewed_external))
        verdict = rc.evaluate(reviewed_external)
        self.assertTrue(verdict.qualified, verdict.reasons)
        self.assertIsNone(verdict.exemption)

    def test_docs_only_exemption_rejects_contract_and_hook_docs(self) -> None:
        blocked_paths = (
            "README.md",
            "docs/protocol.md",
            "docs/commands.md",
            "docs/host-integrations.md",
            "docs/ci.md",
            "AGENTS.md",
            "docs/AGENTS.md",
            "docs/./ci.md",
            "docs//protocol.md",
            "docs/../README.md",
        )
        for path in blocked_paths:
            with self.subTest(path=path):
                snapshot = _base()
                snapshot["pr_author"] = snapshot["owner"]
                snapshot["changed_files"] = [path]
                snapshot["has_renamed_files"] = False
                snapshot["comments"] = []
                self.assertIsNone(rc.review_exemption(snapshot))
                self.assert_blocked(snapshot, "code_review:request_missing")

        # Mixing an exempt doc with a contract doc requires full Codex review.
        mixed = _base()
        mixed["pr_author"] = mixed["owner"]
        mixed["changed_files"] = ["docs/sync.md", "docs/protocol.md"]
        mixed["has_renamed_files"] = False
        mixed["comments"] = []
        self.assertIsNone(rc.review_exemption(mixed))
        self.assert_blocked(mixed, "code_review:request_missing")

    # F-14: review_qualification.gh catches TimeoutExpired inside retry loop
    def test_qualification_gh_retries_on_timeout_and_raises_runtime_error(self) -> None:
        with (
            mock.patch.object(
                rq.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(cmd=["gh", "api"], timeout=60),
            ) as run_mock,
            mock.patch.object(rq.time, "sleep") as sleep_mock,
            self.assertRaises(RuntimeError) as ctx,
        ):
            rq.gh(["api", "graphql"])
        self.assertEqual(run_mock.call_count, rq.ATTEMPTS)
        self.assertEqual(sleep_mock.call_count, rq.ATTEMPTS - 1)
        self.assertIn("timed out", str(ctx.exception))

    def test_final_query_uses_filtered_count_for_paginated_lifecycle_check(self) -> None:
        query = rc._final_query()
        self.assertIn("filteredCount", query)
        self.assertNotIn("totalCount", query)

        head = "a" * 40
        base = "b" * 40

        def make_page(files_nodes: list[dict], *, has_next: bool) -> dict:
            return {
                "data": {
                    "repository": {
                        "owner": {"__typename": "User", "login": "example-owner"},
                        "pullRequest": {
                            "state": "OPEN",
                            "isDraft": False,
                            "headRefOid": head,
                            "baseRefName": "main",
                            "baseRefOid": base,
                            "title": "Large paginated PR",
                            "body": "",
                            "author": {"__typename": "User", "login": "example-owner"},
                            "comments": {"pageInfo": {"hasNextPage": False}, "nodes": []},
                            "reviews": {"pageInfo": {"hasNextPage": False}, "nodes": []},
                            "reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": []},
                            "commits": {"pageInfo": {"hasNextPage": False}, "nodes": []},
                            "files": {
                                "pageInfo": {
                                    "hasNextPage": has_next,
                                    "endCursor": "c1" if has_next else None,
                                },
                                "nodes": files_nodes,
                            },
                            "timelineItems": {"pageInfo": {"hasNextPage": False}, "nodes": []},
                        },
                    }
                }
            }

        def make_final(filtered_count: object) -> dict:
            return {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "state": "OPEN",
                            "isDraft": False,
                            "headRefOid": head,
                            "baseRefName": "main",
                            "baseRefOid": base,
                            "timelineItems": {
                                "filteredCount": filtered_count,
                                "totalCount": 42,
                                "nodes": [],
                            },
                        }
                    }
                }
            }

        pages = [
            make_page([{"path": "a.py", "changeType": "MODIFIED"}], has_next=True),
            make_page([{"path": "b.py", "changeType": "ADDED"}], has_next=False),
            make_final(0),
        ]
        snap = rc.collect(lambda _args: pages.pop(0), "example-owner/notedrop", 1)
        self.assertTrue(snap["complete"])
        self.assertEqual(snap["changed_files"], ["a.py", "b.py"])

        for bad_count in (None, False, True, "0", 1):
            with self.subTest(bad_count=bad_count):
                bad_pages = [
                    make_page([{"path": "a.py", "changeType": "MODIFIED"}], has_next=True),
                    make_page([{"path": "b.py", "changeType": "ADDED"}], has_next=False),
                    make_final(bad_count),
                ]
                with self.assertRaisesRegex(rc.EvidenceError, "lifecycle changed"):
                    rc.collect(lambda _args, seq=bad_pages: seq.pop(0), "example-owner/notedrop", 1)


if __name__ == "__main__":
    unittest.main()
