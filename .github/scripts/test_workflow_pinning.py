"""Exercise the policy with valid pins and realistic accidental regressions."""

import re
import tempfile
import unittest
from pathlib import Path

from check_workflow_pinning import (
    TRUSTED_PRT_WORKFLOWS,
    Violation,
    format_violations,
    scan_workflows,
)

WORKFLOWS = Path(__file__).resolve().parents[1] / "workflows"


class WorkflowPolicyTest(unittest.TestCase):
    def test_rejects_tags_branches_and_missing_refs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "ci.yml").write_text(
                "steps:\n"
                "  - uses: actions/checkout@v4\n"
                "  - uses: actions/setup-python@main\n"
                "  - uses: owner/action\n"
                f"  - uses: 'owner/action@{'a' * 40}' # release\n"
                "  - uses: ./local-action\n"
                "# - uses: ignored/comment@main\n",
                encoding="utf-8",
            )
            self.assertEqual([v.line for v in scan_workflows(root)], [2, 3, 4])

    def test_pull_request_target_only_in_trusted_gate(self):
        files = {
            "review-gate-trusted.yml": "on:\n  pull_request_target:\n    types: [opened]\n",
            "block.yml": "name: x\non:\n  push:\n  pull_request_target:\njobs: {}\n",
            "inline.yml": "on: [push, pull_request_target]\n",
            "quoted.yml": "'on':\n  - 'pull_request_target'\n",
            "mention.yml": (
                "# pull_request_target is not used here\n"
                "on:\n"
                "  pull_request:  # not pull_request_target\n"
                "jobs:\n"
                "  a:\n"
                "    if: github.event_name != 'pull_request_target'\n"
            ),
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, text in files.items():
                (root / name).write_text(text, encoding="utf-8")
            found = sorted((v.path.name, v.line) for v in scan_workflows(root))
        self.assertEqual(found, [("block.yml", 4), ("inline.yml", 1), ("quoted.yml", 2)])

    def test_repository_workflows_pass(self):
        self.assertEqual(scan_workflows(WORKFLOWS), [])

    def test_review_gate_runs_only_trusted_default_branch_code(self):
        workflow = (WORKFLOWS / "review-gate-trusted.yml").read_text(encoding="utf-8")
        self.assertFalse((WORKFLOWS / "review-gate.yml").exists())
        self.assertIn("pull_request_target:", workflow)
        # One check suite per head: reopen/ready reruns reuse the existing job.
        self.assertIn("types: [opened, synchronize]", workflow)
        # The evaluator comes from the default-branch tip, never the PR head
        # or the base branch the PR chose.
        self.assertIn("ref: ${{ github.sha }}", workflow)
        self.assertNotIn("ref: ${{ github.event.pull_request.head", workflow)
        self.assertNotIn("ref: ${{ github.event.pull_request.base.sha }}", workflow)
        self.assertIn("persist-credentials: false", workflow)
        self.assertIn("python3 -I", workflow)
        self.assertIn("permissions: {}", workflow)
        self.assertNotIn(": write", workflow)

    def test_review_gate_retrigger_admits_only_codex_bot(self):
        workflow = (WORKFLOWS / "review-gate-retrigger.yml").read_text(encoding="utf-8")
        triggers = workflow.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
        # issue_comment only: a pull_request_review trigger would run the PR's copy.
        self.assertIn("issue_comment:", triggers)
        self.assertNotIn("pull_request_review", triggers)
        self.assertEqual(workflow.count("user.login == 'chatgpt-codex-connector[bot]'"), 1)
        self.assertNotIn("github.repository_owner", workflow)
        self.assertNotIn("actions/checkout", workflow)
        for body in ("comment.body", "review.body"):
            self.assertNotIn(f"${{{{ github.event.{body} }}}}", workflow)
        self.assertIn('!= "open"', workflow)
        self.assertNotIn('"status":"completed"},"security_review"', workflow)
        self.assertIn('"status":"completed"', workflow)
        self.assertIn("max_by(.id)", workflow)
        self.assertNotIn("--repo veteranbv/notedrop", workflow)
        self.assertNotIn('conclusion}" = "success"', workflow)

    def test_rejects_unpinned_docker_and_uppercase_sha(self):
        valid_digest = "a" * 64
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "ci.yml").write_text(
                "steps:\n"
                "  - uses: docker://alpine:latest\n"
                "  - uses: docker://alpine@sha256:deadbeef\n"
                f"  - uses: docker://alpine@sha256:{'A' * 64}\n"
                f"  - uses: docker://alpine:3.20@sha256:{valid_digest}\n"
                f"  - uses: owner/action@{'A' * 40}\n"
                f"  - uses: owner/action@{'a' * 40}\n",
                encoding="utf-8",
            )
            self.assertEqual([v.line for v in scan_workflows(root)], [2, 3, 4, 6])

    def test_scans_composite_actions_under_github_actions(self):
        with tempfile.TemporaryDirectory() as directory:
            gh_dir = Path(directory) / ".github"
            wf_dir = gh_dir / "workflows"
            action_dir = gh_dir / "actions" / "helper"
            wf_dir.mkdir(parents=True)
            action_dir.mkdir(parents=True)
            (wf_dir / "ci.yml").write_text(
                f"steps:\n  - uses: actions/checkout@{'a' * 40}\n",
                encoding="utf-8",
            )
            (action_dir / "action.yml").write_text(
                "runs:\n"
                "  using: composite\n"
                "  steps:\n"
                "    - uses: actions/checkout@v4\n"
                "    - uses: docker://alpine:latest\n"
                f"    - uses: actions/setup-python@{'b' * 40}\n",
                encoding="utf-8",
            )
            found = [(v.path.name, v.line) for v in scan_workflows(wf_dir)]
        self.assertEqual(found, [("action.yml", 4), ("action.yml", 5)])

    def test_workflow_run_is_always_disallowed(self):
        files = {
            "review-gate-trusted.yml": "on:\n  workflow_run:\n    workflows: [CI]\n",
            "other.yml": "on: [push, workflow_run]\n",
            "comment.yml": "on:\n  push:  # workflow_run mentioned in comment\n",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, text in files.items():
                (root / name).write_text(text, encoding="utf-8")
            found = sorted((v.path.name, v.line, v.value) for v in scan_workflows(root))
        self.assertEqual(
            found,
            [
                ("other.yml", 1, "workflow_run"),
                ("review-gate-trusted.yml", 2, "workflow_run"),
            ],
        )

    def test_format_violations_footer_lists_all_trusted_prt_workflows(self):
        formatted = format_violations(
            [Violation(Path(".github/workflows/bad.yml"), 3, "pull_request_target", "disallowed")]
        )
        for workflow_name in sorted(TRUSTED_PRT_WORKFLOWS):
            self.assertIn(workflow_name, formatted)
        self.assertIn("workflow_run", formatted)

    def test_dependabot_auto_merge_security_invariants(self):
        workflow = (WORKFLOWS / "dependabot-auto-merge.yml").read_text(encoding="utf-8")
        self.assertIn("permissions: {}", workflow)
        self.assertIn("concurrency:", workflow)
        self.assertIn("github.event.pull_request.user.id == 49699333", workflow)
        self.assertIn("github.event.pull_request.user.login == 'dependabot[bot]'", workflow)
        self.assertIn(
            "github.event.pull_request.head.repo.full_name == github.repository",
            workflow,
        )
        self.assertIn("steps.metadata.outputs.package-ecosystem == 'github-actions'", workflow)
        self.assertNotIn("!= 'docker-compose'", workflow)
        self.assertNotIn("!= 'opentofu'", workflow)
        self.assertNotIn("actions/checkout", workflow)

    def test_ci_and_release_guardrail_invariants(self):
        ci = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("\npermissions: {}\n", ci)
        listed = re.search(r"^ +(README\.md\|\S+)\)$", ci, re.MULTILINE)
        self.assertIsNotNone(listed)
        full_ci_docs = set(listed.group(1).split("|"))
        self.assertLessEqual(
            {"docs/protocol.md", "docs/commands.md", "docs/host-integrations.md", "docs/ci.md"},
            full_ci_docs,
        )
        # A docs-only change skips the tests, so a document they read must run full CI.
        read_by_tests = {
            f"docs/{name}"
            for path in (WORKFLOWS.parents[1] / "tests").glob("test_*.py")
            for name in re.findall(
                r'"docs(?:/|" / ")([\w-]+\.md)"', path.read_text(encoding="utf-8")
            )
        }
        self.assertIn("docs/agent-quickstart.md", read_by_tests)
        self.assertLessEqual(read_by_tests, full_ci_docs)
        self.assertNotIn("AGENTS\\.md", ci)
        self.assertIn("--no-renames --raw", ci)
        self.assertIn('ruff" check notedrop tests .github/scripts bin/notedrop', ci)
        self.assertIn('ruff" format --check notedrop tests .github/scripts bin/notedrop', ci)
        self.assertIn('zizmor" --offline .github\n', ci)
        self.assertIn("check_spec_drift.py --repo . --strict", ci)
        self.assertIn("check_tla.py specs --coverage --fail-on-dead-actions", ci)
        self.assertIn("verify_notedrop.py", ci)
        self.assertIn("property-tests:", ci)
        self.assertIn("HYPOTHESIS_PROFILE: ci", ci)
        self.assertIn("--require-hashes", ci)
        self.assertIn(".github/property-requirements.txt", ci)
        tests_job = ci.split("\n  tests:\n", 1)[1].split("\n  property-tests:\n", 1)[0]
        self.assertNotIn("pip install", tests_job)

        explore = (WORKFLOWS / "property-explore.yml").read_text(encoding="utf-8")
        self.assertIn("\npermissions: {}\n", explore)
        self.assertIn("persist-credentials: false", explore)
        self.assertIn("HYPOTHESIS_PROFILE: explore", explore)
        self.assertIn("--require-hashes", explore)
        self.assertIn(".github/property-requirements.txt", explore)
        self.assertIn("--hypothesis-seed=", explore)
        self.assertNotIn('${{ inputs.seed }}"', explore)

        release = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
        self.assertIn("tarfile", release)
        self.assertIn("/LICENSE", release)
        self.assertIn("requires-dist:", release)
        self.assertIn("--no-deps --no-index", release)

        dependabot = (WORKFLOWS.parent / "dependabot.yml").read_text(encoding="utf-8")
        self.assertIn("cooldown:", dependabot)
        self.assertIn("default-days: 7", dependabot)


if __name__ == "__main__":
    unittest.main()
