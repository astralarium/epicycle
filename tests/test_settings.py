"""epc doctor's read of each repo's settings on its code host, and epc doctor --fix's changes."""

from __future__ import annotations

import json
import os
import pty
import select
import shutil
import subprocess
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest import mock

import hoststub
import test_epicycle
import test_setup
from hoststub import HostStub
from hoststub import Json
from test_epicycle import EPC
from test_epicycle import KitTest
from test_epicycle import git

from epicycle import provider

REPO = "owner/consumer"
SHA = "f" * 40
PULL_REQUESTS = "Settings > General > Pull Requests"
RULESETS = "Settings > Rules > Rulesets"
WORKFLOW = f"/repos/{REPO}/actions/permissions/workflow"
APPROVING_ACTIONS = (
    f"epc doctor: main/consumer: {REPO}'s Actions approve pull requests; turn off Allow GitHub "
    "Actions to create and approve pull requests in Settings > Actions > General"
)


def setUpModule() -> None:
    test_epicycle.setUpModule()


def tearDownModule() -> None:
    test_epicycle.tearDownModule()


class HostCase(KitTest):
    def setUp(self) -> None:
        super().setUp()
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        self.host.repo(REPO)
        self.ws = self.dir / "ws"
        for folder in ("ws", "cache"):
            test_epicycle.copy_tree(test_setup.template() / folder, self.dir / folder)
        self.harness(self.ws / "main" / "consumer")
        config = json.loads((self.ws / "epicycle.json").read_text())
        config["repos"]["consumer"]["remotes"]["origin"] = f"https://github.com/{REPO}.git"
        (self.ws / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        self.env = dict(self.env, **self.host.env())

    def doctor(self) -> list[str]:
        run = self.epc(self.ws, "doctor")
        self.assertEqual(self.host.writes, [])
        self.assertEqual(run.stderr, "")
        return [line for line in run.stdout.splitlines() if REPO in line]


class SettingsTest(HostCase):
    def test_epc_doctor_names_each_repository_setting_that_differs_from_the_kits_with_its_fix(
        self,
    ) -> None:
        self.host.settings(
            REPO,
            reported=["test"],
            allow_merge_commit=False,
            allow_squash_merge=True,
            allow_rebase_merge=True,
            allow_auto_merge=True,
            delete_branch_on_merge=False,
            protection={
                "allow_force_pushes": {"enabled": True},
                "allow_deletions": {"enabled": True},
                "enforce_admins": {"enabled": False},
            },
        )
        self.host.check_run(REPO, SHA, "lint")
        self.assertEqual(
            self.doctor(),
            [
                f"epc doctor: main/consumer: {REPO} refuses merge commits; allow them in {PULL_REQUESTS}",
                f"epc doctor: main/consumer: {REPO} allows squash merging; turn it off in {PULL_REQUESTS}",
                f"epc doctor: main/consumer: {REPO} allows rebase merging; turn it off in {PULL_REQUESTS}",
                f"epc doctor: main/consumer: {REPO} allows auto-merge; turn it off in {PULL_REQUESTS}",
                f"epc doctor: main/consumer: {REPO} keeps head branches after a merge; turn on Automatically delete head "
                f"branches in {PULL_REQUESTS}",
                f"epc doctor: main/consumer: {REPO}'s main allows force pushes; block them in {RULESETS}",
                f"epc doctor: main/consumer: {REPO}'s main allows its deletion; restrict deletions in {RULESETS}",
                f"epc doctor: main/consumer: {REPO}'s main lets admins bypass its protection; turn on Do not allow "
                "bypassing the above settings in Settings > Branches, or give the rules by a ruleset",
                f"epc doctor: main/consumer: {REPO}'s main requires no check lint of those a merged PR's head reports; "
                f"require them in a ruleset, {RULESETS}",
            ],
        )
        self.host.settings(REPO, reported=["test"], protection=False)
        self.assertEqual(
            self.doctor(),
            [
                f"epc doctor: main/consumer: {REPO}'s main takes changes without a pull request; require one in {RULESETS}",
                f"epc doctor: main/consumer: {REPO}'s main allows force pushes; block them in {RULESETS}",
                f"epc doctor: main/consumer: {REPO}'s main allows its deletion; restrict deletions in {RULESETS}",
                f"epc doctor: main/consumer: {REPO}'s main requires no check lint of those a merged PR's head reports; "
                f"require them in a ruleset, {RULESETS}",
            ],
        )

    def test_epc_doctor_names_a_ruleset_admins_can_bypass_as_a_setting_that_differs(self) -> None:
        self.host.settings(
            REPO,
            reported=["test"],
            rules=["pull_request", "non_fast_forward", "deletion"],
            bypass=["RepositoryRole"],
            protection=False,
        )
        self.assertEqual(
            self.doctor(),
            [
                f"epc doctor: main/consumer: {REPO}'s main lets its ruleset's bypass list skip the rules; empty the bypass "
                f"list in {RULESETS}"
            ],
        )

    def test_epc_doctor_names_a_rule_only_a_ruleset_admins_can_bypass_gives_beside_a_protection_including_admins(
        self,
    ) -> None:
        self.host.settings(
            REPO,
            reported=["test"],
            rules=["pull_request"],
            bypass=["RepositoryRole"],
            protection={"required_pull_request_reviews": None},
        )
        self.assertEqual(
            self.doctor(),
            [
                f"epc doctor: main/consumer: {REPO}'s main lets its ruleset's bypass list skip the rules; empty the bypass "
                f"list in {RULESETS}"
            ],
        )

    def test_epc_doctor_names_a_plan_without_the_rulesets_and_branch_protection_apis_as_lacking_them_in_one_line(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"])
        for path in (
            f"/repos/{REPO}/rules/branches/main",
            f"/repos/{REPO}/rulesets",
            f"/repos/{REPO}/branches/main/protection",
        ):
            self.host.deny(
                path,
                403,
                "Upgrade to GitHub Pro or make this repository public to enable this feature.",
            )
        self.assertEqual(
            self.doctor(),
            [
                f"epc doctor: main/consumer: {REPO}'s settings unread: pull request required, force pushes blocked, "
                "deletion restricted, admins included, required checks, agent limits: the repository's plan lacks the "
                "API; upgrade the plan or make the repository public"
            ],
        )

    def test_epc_doctor_passes_a_ruleset_admins_can_bypass_beside_a_full_protection_including_admins(
        self,
    ) -> None:
        self.host.settings(
            REPO,
            reported=["test"],
            rules=["pull_request", "non_fast_forward", "deletion"],
            bypass=["RepositoryRole"],
        )
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_names_a_setting_it_cannot_read_as_unread(self) -> None:
        self.host.settings(
            REPO,
            reported=["test"],
            allow_merge_commit=None,
            allow_squash_merge=None,
            allow_rebase_merge=None,
            allow_auto_merge=None,
            delete_branch_on_merge=None,
        )
        self.host.deny(
            f"/repos/{REPO}/branches/main/protection", 403, "Must have admin rights to Repository."
        )
        self.host.deny(f"/repos/{REPO}/commits/{SHA}/check-runs", 403)
        self.assertEqual(
            self.doctor(),
            [
                f"epc doctor: main/consumer: {REPO}'s settings unread: merge commits, squash merging, rebase merging, "
                "auto-merge, head branch deletion, pull request required, force pushes blocked, deletion restricted, "
                "admins included: a token with admin access reads these settings; required checks: 403 Forbidden from "
                f"{self.host.url}/repos/{REPO}/commits/{SHA}/check-runs?per_page=100"
            ],
        )
        self.host.deny(f"/repos/{REPO}/commits/{SHA}/check-runs", None)
        self.host.settings(
            REPO,
            reported=["test"],
            rules=["pull_request", "non_fast_forward", "deletion"],
            bypass=None,
            protection=False,
        )
        self.assertEqual(
            self.doctor(),
            [
                f"epc doctor: main/consumer: {REPO}'s settings unread: admins included: a token with admin access reads "
                "these settings"
            ],
        )
        self.host.down()
        self.assertEqual(
            self.doctor(),
            [
                f"epc doctor: main/consumer: {REPO}'s settings are unread: 503 Service Unavailable from {self.host.url}"
                f"/repos/{REPO}"
            ],
        )

    def test_epc_doctor_names_the_required_checks_of_a_repo_with_no_merged_pr_as_unread(
        self,
    ) -> None:
        self.host.settings(REPO, merged=None)
        self.assertEqual(
            self.doctor(),
            [
                f"epc doctor: main/consumer: {REPO}'s settings unread: required checks: no PR merged into main"
            ],
        )

    SECRET_FIX = "move the secret to an environment deploying from main alone"

    def environment_secret(self, environment: str) -> str:
        return (
            f"epc doctor: main/consumer: {REPO}'s Actions secret DEPLOY of the environment {environment} is "
            f"readable by a workflow on a branch or tag besides main; {self.SECRET_FIX}"
        )

    def test_epc_doctor_names_a_repo_level_actions_secret_with_its_fix(self) -> None:
        self.host.settings(REPO, reported=["test"])
        self.host.secret(REPO, "TOKEN")
        self.assertEqual(
            self.doctor(),
            [
                f"epc doctor: main/consumer: {REPO}'s Actions secret TOKEN is readable by a workflow on any branch; "
                f"{self.SECRET_FIX}"
            ],
        )

    def test_epc_doctor_names_a_secret_of_an_environment_whose_deployment_branches_reach_past_the_default_branch(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"])
        for name, policies, protected in (
            ("anywhere", None, False),
            ("protected", None, True),
            ("release", [("main", "branch"), ("release/*", "branch")], False),
        ):
            self.host.environment(REPO, name, policies, protected)
            self.host.secret(REPO, "DEPLOY", name)
        self.assertEqual(
            self.doctor(),
            [self.environment_secret(name) for name in ("anywhere", "protected", "release")],
        )

    def test_epc_doctor_names_a_secret_of_an_environment_holding_a_tag_rule(self) -> None:
        self.host.settings(REPO, reported=["test"])
        self.host.environment(REPO, "tags", [("main", "branch"), ("v*", "tag")])
        self.host.secret(REPO, "DEPLOY", "tags")
        self.assertEqual(self.doctor(), [self.environment_secret("tags")])

    def test_epc_doctor_passes_a_secret_of_an_environment_deploying_from_the_default_branch_alone(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"])
        self.host.environment(REPO, "production", [("main", "branch")])
        self.host.secret(REPO, "DEPLOY", "production")
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_names_the_secrets_unread_where_the_users_token_cannot_read_them(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"])
        for path in (f"/repos/{REPO}/actions/secrets", f"/repos/{REPO}/environments"):
            with self.subTest(path=path):
                self.host.deny(path, 403, "Resource not accessible by integration")
                self.assertEqual(
                    self.doctor(),
                    [
                        f"epc doctor: main/consumer: {REPO}'s settings unread: Actions secrets: a token with admin access "
                        "reads these settings"
                    ],
                )
                self.host.deny(path, None)

    LIMITS = (
        f"epc doctor: main/consumer: {REPO}'s main holds no rule requiring an approval of a PR's last push "
        "that the repository admin role alone bypasses; require one approval, of the last push too, dismissed "
        f"by a new push and with the extra approval for unattributed changes off, by a ruleset the repository admin role alone bypasses in {RULESETS}"
    )
    NO_PULL_REQUEST = (
        f"epc doctor: main/consumer: {REPO}'s main takes changes without a pull request; require one in "
        f"{RULESETS}"
    )

    def test_epc_doctor_names_nothing_for_a_default_branch_whose_ruleset_gives_the_approval_rule_the_repository_admin_role_its_one_bypass_actor(
        self,
    ) -> None:
        self.host.settings(
            REPO, reported=["test"], limits=[hoststub.ADMIN_ROLE], approval=hoststub.APPROVAL
        )
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_names_nothing_for_an_approval_rule_whose_ruleset_holds_an_empty_bypass_list(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"], limits=[])
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_counts_an_approval_rule_requiring_two_approvals(self) -> None:
        self.host.settings(
            REPO,
            reported=["test"],
            approval=dict(hoststub.APPROVAL, required_approving_review_count=2),
        )
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_counts_an_approval_rule_given_by_a_ruleset_under_another_name_the_repo_holding_no_agent_limits_ruleset(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"], limits=None)
        self.host.create_ruleset(
            REPO,
            {
                "name": "review gate",
                "target": "branch",
                "enforcement": "active",
                "bypass_actors": [hoststub.ADMIN_ROLE],
                "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
                "rules": [{"type": "pull_request", "parameters": hoststub.APPROVAL}],
            },
        )
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_counts_a_pull_request_rule_leaving_out_the_extra_approval_for_unattributed_changes_as_an_approval_rule(
        self,
    ) -> None:
        approval = {
            key: value
            for key, value in hoststub.APPROVAL.items()
            if key != "require_extra_approval_for_unattributed_changes"
        }
        self.host.settings(REPO, reported=["test"], approval=approval)
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_names_a_default_branch_without_an_approval_rule_with_its_fix_in_settings_rules_rulesets_in_a_line_saying_nothing_of_what_the_bot_merges(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"], limits=None)
        self.assertEqual(self.doctor(), [self.LIMITS])
        self.assertNotIn("bot", self.LIMITS)
        self.assertNotIn("merge", self.LIMITS)

    def test_epc_doctor_names_a_default_branch_whose_pull_request_rule_requires_no_approval_one_whose_rule_leaves_the_last_push_unapproved_and_one_whose_rule_keeps_an_approval_past_a_push(
        self,
    ) -> None:
        for name, parameters in (
            ("no approval", {"required_approving_review_count": 0}),
            ("the last push unapproved", {"require_last_push_approval": False}),
            ("an approval kept past a push", {"dismiss_stale_reviews_on_push": False}),
            (
                "an extra approval required for unattributed changes",
                {"require_extra_approval_for_unattributed_changes": True},
            ),
        ):
            with self.subTest(rule=name):
                self.host.settings(
                    REPO, reported=["test"], approval=dict(hoststub.APPROVAL, **parameters)
                )
                self.assertEqual(self.doctor(), [self.LIMITS])
                self.assertIn(
                    "with the extra approval for unattributed changes off", self.doctor()[0]
                )

    def test_epc_doctor_names_a_default_branch_holding_an_update_rule_and_no_approval_rule_as_without_an_approval_rule(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"], approval=None, limit_rules=["update"])
        self.assertEqual(self.doctor(), [self.LIMITS])

    def test_epc_doctor_names_nothing_for_a_default_branch_whose_agent_limits_ruleset_holds_the_approval_rule_and_an_update_rule(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"], limit_rules=["update"])
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_names_an_approval_rule_whose_bypass_list_holds_an_app_the_write_role_or_the_write_role_beside_the_repository_admin_role(
        self,
    ) -> None:
        app = {"actor_id": 9, "actor_type": "Integration", "bypass_mode": "always"}
        write = {"actor_id": 4, "actor_type": "RepositoryRole", "bypass_mode": "always"}
        for name, limits in (
            ("an app", [app]),
            ("the write role", [write]),
            ("the admin role and the write role", [hoststub.ADMIN_ROLE, write]),
        ):
            with self.subTest(bypass=name):
                self.host.settings(REPO, reported=["test"], limits=limits)
                self.assertEqual(self.doctor(), [self.LIMITS])

    def test_epc_doctor_names_the_agent_limits_unread_where_its_rulesets_bypass_list_fails_to_read(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"])
        self.host.deny(f"/repos/{REPO}/rulesets/0", 403, "Must have admin rights to Repository.")
        self.assertEqual(
            self.doctor(),
            [
                f"epc doctor: main/consumer: {REPO}'s settings unread: agent limits: a token with admin access reads these settings"
            ],
        )

    def test_epc_doctor_counts_the_pull_request_rule_of_an_approval_ruleset_holding_an_empty_bypass_list_among_the_default_branch_rules(
        self,
    ) -> None:
        self.host.settings(
            REPO,
            reported=["test"],
            rules=["non_fast_forward", "deletion"],
            limits=[],
            protection=False,
        )
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_names_a_default_branch_whose_one_pull_request_rule_an_approval_ruleset_admins_bypass_gives_as_taking_changes_without_a_pull_request_and_names_no_bypass_list_to_empty(
        self,
    ) -> None:
        self.host.settings(
            REPO, reported=["test"], rules=["non_fast_forward", "deletion"], protection=False
        )
        self.assertEqual(self.doctor(), [self.NO_PULL_REQUEST])

    def test_epc_doctor_names_an_agent_limits_ruleset_the_repository_admin_role_bypasses_whose_pull_request_rule_requires_no_approval_as_without_an_approval_rule_and_names_no_bypass_list_to_empty(
        self,
    ) -> None:
        self.host.settings(
            REPO,
            reported=["test"],
            rules=["non_fast_forward", "deletion"],
            protection=False,
            approval=dict(hoststub.APPROVAL, required_approving_review_count=0),
        )
        self.assertEqual(self.doctor(), [self.NO_PULL_REQUEST, self.LIMITS])

    def test_epc_doctor_names_the_force_push_and_deletion_rules_of_a_ruleset_whose_pull_request_rule_it_skips_as_rules_the_fix_creates(
        self,
    ) -> None:
        self.host.settings(
            REPO, reported=["test"], limit_rules=["non_fast_forward", "deletion"], protection=False
        )
        self.assertEqual(
            self.doctor(),
            [
                self.NO_PULL_REQUEST,
                f"epc doctor: main/consumer: {REPO}'s main allows force pushes; block them in {RULESETS}",
                f"epc doctor: main/consumer: {REPO}'s main allows its deletion; restrict deletions in {RULESETS}",
            ],
        )

    def test_epc_doctor_names_the_force_push_and_deletion_rules_of_an_agent_limits_ruleset_the_repository_admin_role_alone_bypasses_holding_no_pull_request_rule_as_rules_the_fix_creates(
        self,
    ) -> None:
        self.host.settings(
            REPO,
            reported=["test"],
            approval=None,
            limit_rules=["non_fast_forward", "deletion"],
            protection=False,
        )
        lines = self.doctor()
        self.assertEqual(
            lines,
            [
                self.NO_PULL_REQUEST,
                f"epc doctor: main/consumer: {REPO}'s main allows force pushes; block them in {RULESETS}",
                f"epc doctor: main/consumer: {REPO}'s main allows its deletion; restrict deletions in {RULESETS}",
                self.LIMITS,
            ],
        )
        self.assertNotIn("empty the bypass list", "\n".join(lines))

    def test_epc_doctor_asks_an_agent_limits_ruleset_holding_an_empty_bypass_list_and_no_approval_rule_for_the_rule_by_a_ruleset_whose_bypass_list_is_empty(
        self,
    ) -> None:
        self.host.settings(
            REPO, reported=["test"], limits=[], approval=None, limit_rules=["update"]
        )
        self.assertEqual(
            self.doctor(),
            [
                self.LIMITS.replace(
                    "the repository admin role alone bypasses in", "whose bypass list is empty in"
                )
            ],
        )

    def test_epc_doctor_prints_no_settings_line_for_a_repo_whose_settings_match(self) -> None:
        self.host.settings(REPO, reported=["test"])
        self.host.status(REPO, SHA, "test", "success")
        self.assertEqual(self.doctor(), [])
        self.host.settings(
            REPO,
            reported=["test"],
            rules=["pull_request", "non_fast_forward", "deletion"],
            protection=False,
        )
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_names_a_repo_whose_actions_approve_pull_requests_with_its_fix_in_settings_actions_general(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"], actions_approve=True)
        self.assertEqual(self.doctor(), [APPROVING_ACTIONS])

    def test_epc_doctor_names_nothing_for_a_repo_whose_actions_approve_no_pull_request(
        self,
    ) -> None:
        self.host.settings(
            REPO, reported=["test"], actions_approve=False, workflow_permissions="write"
        )
        self.assertEqual(self.doctor(), [])
        self.assertIn(WORKFLOW, self.host.requests)

    def test_epc_doctor_names_no_actions_approval_setting_differing_or_unread_for_a_repo_the_stubs_repo_answers_by_default(
        self,
    ) -> None:
        lines = self.doctor()
        self.assertTrue(lines)
        self.assertIn(WORKFLOW, self.host.requests)
        self.assertEqual([line for line in lines if "Actions approv" in line], [])

    def test_epc_doctor_names_the_actions_approval_setting_unread_where_its_token_cannot_read_it(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"], actions_approve=True)
        self.host.deny(WORKFLOW, 403, "Resource not accessible by integration")
        self.assertEqual(
            self.doctor(),
            [
                f"epc doctor: main/consumer: {REPO}'s settings unread: Actions approvals: a token with admin access reads "
                "these settings"
            ],
        )


def on_terminal(
    command: list[str], cwd: str | Path, env: Mapping[str, str], answer: str | None = None
) -> tuple[int, str, str]:
    """Returns (exit status, what the terminal shows, stderr)."""
    main, terminal = pty.openpty()
    try:
        process = subprocess.Popen(
            command, cwd=cwd, env=env, stdin=terminal, stdout=terminal, stderr=subprocess.PIPE
        )
    finally:
        os.close(terminal)
    shown, typed = b"", answer is None
    try:
        while True:
            ready, _, _ = select.select([main], [], [], 60)
            if not ready:
                process.kill()
                raise AssertionError(f"the terminal showed nothing new within 60s: {shown!r}")
            try:
                chunk = os.read(main, 4096)
            except OSError:  # the terminal closed with the command's exit
                break
            if not chunk:
                break
            shown += chunk
            if not typed and shown.endswith(b"[y/N] "):
                assert answer is not None
                os.write(main, answer.encode())
                typed = True
    finally:
        os.close(main)
    assert process.stderr is not None
    stderr = process.stderr.read().decode()
    process.stderr.close()
    return process.wait(60), shown.decode().replace("\r\n", "\n"), stderr


class DoctorFixTest(HostCase):
    GIVES = "a pull request, blocked force pushes and restricted deletion, its bypass list empty"
    BRANCH_RULES = f"{REPO}'s main: create a ruleset requiring {GIVES}"
    CHECKS = f"{REPO}'s main: create a ruleset requiring the checks lint, test"
    CHANGES = [
        f"{REPO}: turn squash merging off",
        f"{REPO}: turn auto-merge off",
        BRANCH_RULES,
        CHECKS,
    ]
    ASK = "epc doctor: Apply these changes? [y/N] "
    APPLIED = [
        f"epc doctor: applied: {REPO}: turn squash merging off",
        f"epc doctor: applied: {REPO}: turn auto-merge off",
        f"epc doctor: applied: {BRANCH_RULES}: ruleset 2",
        f"epc doctor: applied: {CHECKS}: ruleset 3",
    ]
    IN_SESSION = "ask the user to run `epc doctor --fix`"

    def fix(
        self, *args: str, answer: str | None = None, ok: bool = True
    ) -> subprocess.CompletedProcess[str]:
        command = [str(EPC), "doctor", "--fix", *args]
        run = subprocess.CompletedProcess(command, *on_terminal(command, self.ws, self.env, answer))
        self.assertEqual(run.returncode == 0, ok, run.stdout + run.stderr)
        return run

    def piped(self, *args: str, ok: bool = True) -> subprocess.CompletedProcess[str]:
        run = subprocess.run(
            [str(EPC), "doctor", "--fix", *args],
            cwd=self.ws,
            env=self.env,
            capture_output=True,
            text=True,
            input="y\n",
            timeout=60,
        )
        self.assertEqual(run.returncode == 0, ok, run.stdout + run.stderr)
        return run

    def differing(self, **fields: Any) -> None:
        self.host.settings(
            REPO,
            reported=["test"],
            allow_squash_merge=True,
            allow_auto_merge=True,
            protection=False,
            **fields,
        )
        self.host.check_run(REPO, SHA, "lint")

    def test_epc_doctor_writes_nothing_for_a_repo_whose_settings_differ(self) -> None:
        self.differing()
        self.assertTrue(self.doctor())
        self.assertEqual(self.host.writes, [])

    def test_epc_doctor_fix_on_a_terminal_prints_each_change_asks_apply_these_changes_y_n_and_applies_them_on_y(
        self,
    ) -> None:
        self.differing()
        run = self.fix(answer="y\n")
        self.assertEqual(
            run.stdout.splitlines(),
            [*(f"epc doctor: {change}" for change in self.CHANGES), f"{self.ASK}y", *self.APPLIED],
        )
        self.assertEqual(run.stderr, "")
        writes = self.host.writes
        self.assertEqual(
            writes[0], (f"/repos/{REPO}", {"allow_squash_merge": False, "allow_auto_merge": False})
        )
        self.assertEqual(
            [
                (path, data["bypass_actors"], [rule["type"] for rule in data["rules"]])
                for path, data in writes[1:]
            ],
            [
                (f"/repos/{REPO}/rulesets", [], ["pull_request", "non_fast_forward", "deletion"]),
                (f"/repos/{REPO}/rulesets", [], ["required_status_checks"]),
            ],
        )
        self.assertEqual(
            writes[2][1]["rules"][0]["parameters"]["required_status_checks"],
            [{"context": "lint"}, {"context": "test"}],
        )
        del writes[:]
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_fix_applies_the_changes_on_yes_in_any_case(self) -> None:
        for answer in ("yes", "YES", "Yes", "Y"):
            with self.subTest(answer=answer):
                self.differing(fork=True, has_issues=False)
                del self.host.writes[:]
                run = self.fix(answer=f"{answer}\n")
                self.assertEqual(
                    run.stdout.splitlines()[-1], f"epc doctor: applied: {REPO}: turn issues on"
                )
                self.assertEqual(self.host.writes, [(f"/repos/{REPO}", {"has_issues": True})])

    def test_epc_doctor_fix_prints_none_applied_and_writes_nothing_on_n_on_an_empty_answer_and_at_the_end_of_input(
        self,
    ) -> None:
        self.differing()
        for name, answer in (("n", "n\n"), ("an empty answer", "\n"), ("the end of input", "\x04")):
            with self.subTest(answer=name):
                run = self.fix(answer=answer)
                self.assertIn(self.ASK, run.stdout)
                self.assertEqual(run.stdout.splitlines()[-1], "epc doctor: none applied")
                self.assertEqual(self.host.writes, [])

    def test_epc_doctor_fix_yes_applies_the_changes_unasked(self) -> None:
        self.differing()
        run = self.fix("--yes")
        self.assertEqual(
            run.stdout.splitlines(),
            [*(f"epc doctor: {change}" for change in self.CHANGES), *self.APPLIED],
        )
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])
        self.differing(fork=True, has_issues=False)
        self.assertEqual(
            self.piped("--yes").stdout.splitlines(),
            [f"epc doctor: {REPO}: turn issues on", f"epc doctor: applied: {REPO}: turn issues on"],
        )

    def test_epc_doctor_fix_without_a_terminal_and_without_yes_refuses_in_one_line_naming_epc_doctor_fix_yes_reading_and_writing_nothing_on_the_host(
        self,
    ) -> None:
        self.differing()
        refusal = "epc doctor: --fix asks at a terminal; run `epc doctor --fix --yes` to apply the changes unasked\n"
        run = self.piped(ok=False)
        self.assertEqual((run.returncode, run.stdout, run.stderr), (1, "", refusal))
        for on in ("stdin", "stdout"):
            with self.subTest(terminal=on):
                main, terminal = pty.openpty()
                stdin, typed, stdout = (
                    (terminal, None, subprocess.PIPE) if on == "stdin" else (None, "y\n", terminal)
                )
                try:
                    run = subprocess.run(
                        [str(EPC), "doctor", "--fix"],
                        cwd=self.ws,
                        env=self.env,
                        stderr=subprocess.PIPE,
                        text=True,
                        timeout=60,
                        stdin=stdin,
                        input=typed,
                        stdout=stdout,
                    )
                finally:
                    os.close(main)
                    os.close(terminal)
                self.assertEqual((run.returncode, run.stderr), (1, refusal))
        self.assertEqual(self.host.authorizations, [])

    def test_epc_doctor_fix_in_an_agent_session_refuses_in_one_line_naming_the_user_as_changing_the_settings_and_a_run_in_a_terminal_outside_the_agent_session_reading_and_writing_nothing_on_the_host(
        self,
    ) -> None:
        self.differing()
        self.env = dict(self.env, EPICYCLE_AGENT="1")
        run = self.fix(ok=False)
        self.assertEqual((run.returncode, run.stdout), (1, ""))
        self.assertIn(self.IN_SESSION, run.stderr)
        self.assertEqual(self.host.authorizations, [])

    def test_epc_doctor_fix_yes_in_an_agent_session_refuses_the_same(self) -> None:
        self.differing()
        self.env = dict(self.env, EPICYCLE_AGENT="1")
        for run in (self.fix("--yes", ok=False), self.piped("--yes", ok=False)):
            self.assertEqual((run.returncode, run.stdout), (1, ""))
            self.assertIn(self.IN_SESSION, run.stderr)
        self.assertEqual(self.host.authorizations, [])

    def test_epc_doctor_yes_without_fix_is_a_usage_error_naming_fix(self) -> None:
        run = self.epc(self.ws, "doctor", "--yes", ok=False)
        self.assertEqual(
            (run.returncode, run.stdout, run.stderr),
            (2, "", "epc doctor: --yes needs --fix; epc doctor -h prints its usage\n"),
        )
        self.assertEqual(self.host.authorizations, [])

    def test_epc_doctor_fi_is_a_usage_error(self) -> None:
        run = self.epc(self.ws, "doctor", "--fi", ok=False)
        self.assertEqual(
            (run.returncode, run.stdout, run.stderr),
            (2, "", "epc: unrecognized arguments: --fi; epc -h prints its usage\n"),
        )
        self.assertEqual(self.host.authorizations, [])

    def test_epc_doctor_fix_names_an_unread_setting_finds_nothing_to_fix_among_the_settings_read_and_exits_0(
        self,
    ) -> None:
        self.host.settings(
            REPO,
            reported=["test"],
            rules=["pull_request", "non_fast_forward", "deletion"],
            bypass=None,
            protection=False,
        )
        run = self.fix()
        self.assertEqual(
            run.stdout.splitlines(),
            [
                f"epc doctor: {REPO}'s settings unread: admins included: a token with admin access reads these settings",
                "epc doctor: nothing to fix among the settings read",
            ],
        )
        self.assertEqual(self.host.writes, [])

    def test_epc_doctor_fix_names_a_repo_whose_settings_fail_to_read_reads_the_others_and_exits_1(
        self,
    ) -> None:
        broken = "owner/broken"
        config = json.loads((self.ws / "epicycle.json").read_text())
        config["repos"] = {
            "broken": {"remotes": {"origin": f"https://github.com/{broken}.git"}},
            **config["repos"],
        }
        (self.ws / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        self.host.repo(broken)
        self.host.deny(f"/repos/{broken}", 500, "broken")
        self.differing()
        run = self.fix("--yes", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertEqual(
            run.stderr,
            f"epc doctor: main/broken: {broken}'s settings are unread: 500 Internal Server "
            f"Error from {self.host.url}/repos/{broken}\n",
        )
        self.assertEqual(run.stdout.splitlines()[-4:], self.APPLIED)

    def test_epc_doctor_fix_prints_nothing_to_fix_for_a_repo_holding_the_kits_settings_and_asks_nothing(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"])
        self.host.status(REPO, SHA, "test", "success")
        run = self.fix(answer=None)
        self.assertEqual(run.stdout.splitlines(), ["epc doctor: nothing to fix"])
        self.assertEqual(self.host.writes, [])

    def test_epc_doctor_fix_reads_and_changes_settings_with_the_users_token_where_an_app_is_configured(
        self,
    ) -> None:
        self.differing()
        self.host.app(installed=[REPO])
        self.env = dict(self.env, **self.host.app_env(), GH_TOKEN="gho_user")
        self.assertIn(f"epc doctor: applied: {self.CHECKS}: ruleset 3", self.piped("--yes").stdout)
        self.assertEqual(self.host.minted, [])
        self.assertEqual(
            {auth for _, path, auth in self.host.authorizations if path.startswith("/repos/")},
            {"Bearer gho_user"},
        )

    APPROVES = "one approval, of the last push too and dismissed by a new push"
    CREATE_LIMITS = (
        f"{REPO}'s main: create a ruleset requiring {APPROVES}, the repository admin role its one bypass "
        "actor"
    )
    UPDATE = f"{REPO}'s main: update ruleset 0, agent limits, to require"

    def ruleset_write(self, name: str) -> Json:
        return next(data for _, data in self.host.writes if data.get("name") == name)

    def test_epc_doctor_fix_creates_the_default_branch_rules_where_the_agent_limits_ruleset_alone_gives_a_pull_request_rule(
        self,
    ) -> None:
        self.host.settings(
            REPO, reported=["test"], rules=["non_fast_forward", "deletion"], protection=False
        )
        run = self.fix("--yes")
        self.assertEqual(
            run.stdout.splitlines(),
            [
                f"epc doctor: {self.BRANCH_RULES}",
                f"epc doctor: applied: {self.BRANCH_RULES}: ruleset 2",
            ],
        )
        ((path, data),) = self.host.writes
        self.assertEqual(
            (path, data["name"], data["bypass_actors"]),
            (f"/repos/{REPO}/rulesets", "default branch rules", []),
        )
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_names_nothing_for_a_repo_holding_the_default_branch_rules_and_the_agent_limits_ruleset_epc_doctor_fix_creates(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"], limits=None, protection=False)
        self.fix("--yes")
        self.assertEqual(
            [data["name"] for _, data in self.host.writes], ["default branch rules", "agent limits"]
        )
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_fix_creates_the_agent_limits_ruleset_requiring_one_approval_of_the_last_push_too_and_dismissed_by_a_push_the_repository_admin_role_its_one_bypass_actor_and_doctor_then_names_nothing(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"], limits=None)
        run = self.fix("--yes")
        self.assertEqual(
            run.stdout.splitlines(),
            [
                f"epc doctor: {self.CREATE_LIMITS}",
                f"epc doctor: applied: {self.CREATE_LIMITS}: ruleset 2",
            ],
        )
        ((path, data),) = self.host.writes
        self.assertEqual(path, f"/repos/{REPO}/rulesets")
        self.assertEqual(
            data,
            {
                "name": "agent limits",
                "target": "branch",
                "enforcement": "active",
                "bypass_actors": [hoststub.ADMIN_ROLE],
                "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
                "rules": [
                    {
                        "type": "pull_request",
                        "parameters": {
                            "required_approving_review_count": 1,
                            "require_last_push_approval": True,
                            "dismiss_stale_reviews_on_push": True,
                            "require_code_owner_review": False,
                            "required_review_thread_resolution": False,
                            "require_extra_approval_for_unattributed_changes": False,
                        },
                    }
                ],
            },
        )
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_fix_writes_require_extra_approval_for_unattributed_changes_false_in_the_approval_rule_and_in_the_default_branch_rules_pull_request_rule(
        self,
    ) -> None:
        self.differing(limits=None)
        self.fix("--yes")
        for name in ("agent limits", "default branch rules"):
            with self.subTest(ruleset=name):
                (parameters,) = [
                    rule["parameters"]
                    for rule in self.ruleset_write(name)["rules"]
                    if rule["type"] == "pull_request"
                ]
                self.assertIs(parameters["require_extra_approval_for_unattributed_changes"], False)

    def test_epc_doctor_fix_turns_off_the_extra_approval_for_unattributed_changes_of_an_agent_limits_rulesets_pull_request_rule(
        self,
    ) -> None:
        self.host.settings(
            REPO,
            reported=["test"],
            approval=dict(hoststub.APPROVAL, require_extra_approval_for_unattributed_changes=True),
        )
        self.fix("--yes")
        ((path, data),) = self.host.writes
        self.assertEqual(data["rules"], [{"type": "pull_request", "parameters": hoststub.APPROVAL}])
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_fix_lists_the_agent_limits_ruleset_change_with_no_line_on_merging(
        self,
    ) -> None:
        empty = f"{self.UPDATE} {self.APPROVES}, its bypass list empty"
        for name, limits, change in (
            ("none", None, self.CREATE_LIMITS),
            ("empty bypass list", [], empty),
        ):
            with self.subTest(limits=name):
                self.host.settings(
                    REPO, reported=["test"], limits=limits, approval=None, limit_rules=["update"]
                )
                run = self.fix(answer="n\n")
                self.assertEqual(
                    run.stdout.splitlines(),
                    [f"epc doctor: {change}", f"{self.ASK}n", "epc doctor: none applied"],
                )

    def test_epc_doctor_fix_gives_an_agent_limits_ruleset_holding_an_update_rule_alone_the_approval_rule_and_keeps_its_update_rule(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"], approval=None, limit_rules=["update"])
        run = self.fix("--yes")
        change = f"{self.UPDATE} {self.APPROVES}, the repository admin role its one bypass actor"
        self.assertEqual(
            run.stdout.splitlines(),
            [f"epc doctor: {change}", f"epc doctor: applied: {change}: ruleset 0"],
        )
        ((path, data),) = self.host.writes
        self.assertEqual(
            (path, data["bypass_actors"], data["rules"]),
            (
                f"/repos/{REPO}/rulesets/0",
                [hoststub.ADMIN_ROLE],
                [{"type": "update"}, {"type": "pull_request", "parameters": hoststub.APPROVAL}],
            ),
        )
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_fix_brings_an_agent_limits_rulesets_pull_request_rule_to_the_approval_rule_keeping_a_higher_approval_count_and_its_other_parameters(
        self,
    ) -> None:
        held = {
            "required_approving_review_count": 2,
            "dismiss_stale_reviews_on_push": False,
            "require_code_owner_review": True,
            "require_last_push_approval": False,
            "required_review_thread_resolution": True,
            "allowed_merge_methods": ["merge"],
        }
        self.host.settings(REPO, reported=["test"], approval=held)
        run = self.fix("--yes")
        change = (
            f"{self.UPDATE} 2 approvals, of the last push too and dismissed by a new push, the repository admin "
            "role its one bypass actor"
        )
        self.assertEqual(run.stdout.splitlines()[-1], f"epc doctor: applied: {change}: ruleset 0")
        ((path, data),) = self.host.writes
        self.assertEqual(
            data["rules"],
            [
                {
                    "type": "pull_request",
                    "parameters": dict(
                        held,
                        dismiss_stale_reviews_on_push=True,
                        require_last_push_approval=True,
                        require_extra_approval_for_unattributed_changes=False,
                    ),
                }
            ],
        )
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_fix_gives_an_agent_limits_ruleset_bypassed_by_another_actor_the_repository_admin_role_alone(
        self,
    ) -> None:
        self.host.settings(
            REPO,
            reported=["test"],
            limits=[{"actor_id": 9, "actor_type": "Integration", "bypass_mode": "always"}],
        )
        run = self.fix("--yes")
        self.assertEqual(
            run.stdout.splitlines()[-1],
            f"epc doctor: applied: {self.UPDATE} {self.APPROVES}, the "
            "repository admin role its one bypass actor: ruleset 0",
        )
        ((path, data),) = self.host.writes
        self.assertEqual(
            (path, data["bypass_actors"]), (f"/repos/{REPO}/rulesets/0", [hoststub.ADMIN_ROLE])
        )
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_fix_keeps_the_empty_bypass_list_of_an_agent_limits_ruleset_it_updates(
        self,
    ) -> None:
        self.host.settings(
            REPO, reported=["test"], limits=[], approval=None, limit_rules=["update"]
        )
        run = self.fix("--yes")
        self.assertEqual(
            run.stdout.splitlines()[-1],
            f"epc doctor: applied: {self.UPDATE} {self.APPROVES}, its bypass list empty: ruleset 0",
        )
        ((path, data),) = self.host.writes
        self.assertEqual((path, data["bypass_actors"]), (f"/repos/{REPO}/rulesets/0", []))
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_fix_keeps_an_agent_limits_bypass_list_holding_the_repository_admin_role_alone_in_another_bypass_mode(
        self,
    ) -> None:
        admins = dict(hoststub.ADMIN_ROLE, bypass_mode="pull_request")
        self.host.settings(
            REPO, reported=["test"], limits=[admins], approval=None, limit_rules=["update"]
        )
        run = self.fix("--yes")
        change = f"{self.UPDATE} {self.APPROVES}, the repository admin role its one bypass actor"
        self.assertEqual(
            run.stdout.splitlines(),
            [f"epc doctor: {change}", f"epc doctor: applied: {change}: ruleset 0"],
        )
        ((path, data),) = self.host.writes
        self.assertEqual((path, data["bypass_actors"]), (f"/repos/{REPO}/rulesets/0", [admins]))
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_fix_creates_the_default_branch_rules_where_the_agent_limits_ruleset_alone_gives_them_and_doctor_then_names_nothing(
        self,
    ) -> None:
        self.host.settings(
            REPO, reported=["test"], limit_rules=["non_fast_forward", "deletion"], protection=False
        )
        run = self.fix("--yes")
        self.assertEqual(
            run.stdout.splitlines(),
            [
                f"epc doctor: {self.BRANCH_RULES}",
                f"epc doctor: applied: {self.BRANCH_RULES}: ruleset 2",
            ],
        )
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_fix_changes_nothing_of_a_limited_default_branch_whose_agent_limits_ruleset_holds_an_update_rule_too(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"], limit_rules=["update"])
        self.host.status(REPO, SHA, "test", "success")
        self.assertEqual(self.fix().stdout.splitlines(), ["epc doctor: nothing to fix"])
        self.assertEqual(self.host.writes, [])

    def test_epc_doctor_fix_changes_nothing_of_a_limited_default_branch_whose_agent_limits_ruleset_is_disabled_and_leaves_it_disabled(
        self,
    ) -> None:
        self.host.settings(
            REPO, reported=["test"], limit_rules=["update"], limit_enforcement="disabled"
        )
        self.host.create_ruleset(
            REPO,
            {
                "name": "review gate",
                "target": "branch",
                "enforcement": "active",
                "bypass_actors": [],
                "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
                "rules": [{"type": "pull_request", "parameters": hoststub.APPROVAL}],
            },
        )
        self.assertEqual(self.fix().stdout.splitlines(), ["epc doctor: nothing to fix"])
        self.assertEqual(self.host.writes, [])
        self.assertEqual(self.host.answers[f"/repos/{REPO}/rulesets/0"]["enforcement"], "disabled")

    def test_epc_doctor_fix_leaves_the_default_branch_rules_bypass_list_empty(self) -> None:
        self.differing(limits=None)
        self.fix("--yes")
        made = {
            data["name"]: data["bypass_actors"] for _, data in self.host.writes if "name" in data
        }
        self.assertEqual(
            made,
            {
                "default branch rules": [],
                "required checks": [],
                "agent limits": [hoststub.ADMIN_ROLE],
            },
        )
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_fix_updates_its_checks_ruleset_once_a_new_check_appears(self) -> None:
        self.differing()
        self.fix("--yes")
        self.host.check_run(REPO, SHA, "build")
        del self.host.writes[:]
        run = self.fix(answer="y\n")
        self.assertEqual(
            run.stdout.splitlines()[-1],
            f"epc doctor: applied: {REPO}'s main: update ruleset 3, "
            "required checks, to require the checks build, lint, test: "
            "ruleset 3",
        )
        ((path, data),) = self.host.writes
        self.assertEqual(path, f"/repos/{REPO}/rulesets/3")
        self.assertEqual(
            data["rules"],
            [
                {
                    "type": "required_status_checks",
                    "parameters": {
                        "strict_required_status_checks_policy": False,
                        "required_status_checks": [
                            {"context": "lint"},
                            {"context": "test"},
                            {"context": "build"},
                        ],
                    },
                }
            ],
        )
        self.assertEqual(
            data["conditions"], {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}}
        )
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_fix_empties_the_bypass_list_of_its_branch_rules_ruleset_and_keeps_its_rules(
        self,
    ) -> None:
        self.differing()
        self.fix("--yes")
        self.host.answers[f"/repos/{REPO}/rulesets/2"]["bypass_actors"] = [
            {"actor_type": "RepositoryRole", "bypass_mode": "always"}
        ]
        del self.host.writes[:]
        run = self.fix(answer="y\n")
        self.assertEqual(
            run.stdout.splitlines()[-1],
            f"epc doctor: applied: {REPO}'s main: update ruleset 2, "
            f"default branch rules, to require {self.GIVES}: ruleset 2",
        )
        ((path, data),) = self.host.writes
        self.assertEqual(
            (path, data["bypass_actors"], [rule["type"] for rule in data["rules"]]),
            (f"/repos/{REPO}/rulesets/2", [], ["pull_request", "non_fast_forward", "deletion"]),
        )
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_fix_enables_a_disabled_ruleset_of_the_kits_name_adds_the_default_branch_and_doctor_then_names_nothing(
        self,
    ) -> None:
        self.differing()
        self.host.create_ruleset(
            REPO,
            {
                "name": "required checks",
                "target": "branch",
                "enforcement": "disabled",
                "bypass_actors": [],
                "conditions": {"ref_name": {"include": ["refs/heads/release"], "exclude": []}},
                "rules": [
                    {
                        "type": "required_status_checks",
                        "parameters": {"required_status_checks": [{"context": "test"}]},
                    }
                ],
            },
        )
        change = (
            f"{REPO}'s main: update ruleset 2, required checks, to require the checks lint, test; enable the ruleset; "
            "add the default branch to the ruleset's targets"
        )
        run = self.fix(answer="y\n")
        self.assertIn(f"epc doctor: {change}", run.stdout.splitlines())
        self.assertEqual(run.stdout.splitlines()[-1], f"epc doctor: applied: {change}: ruleset 2")
        path, data = self.host.writes[-1]
        self.assertEqual(path, f"/repos/{REPO}/rulesets/2")
        self.assertEqual(
            (data["enforcement"], data["target"], data["conditions"]),
            (
                "active",
                "branch",
                {"ref_name": {"include": ["refs/heads/release", "~DEFAULT_BRANCH"], "exclude": []}},
            ),
        )
        self.assertEqual(
            data["rules"][0]["parameters"]["required_status_checks"],
            [{"context": "test"}, {"context": "lint"}],
        )
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_fix_leaves_an_organization_ruleset_of_the_kits_name_alone_and_creates_the_repos_own(
        self,
    ) -> None:
        self.differing()
        self.host.org_ruleset(REPO, "required checks")
        run = self.fix(answer="y\n")
        self.assertEqual(
            run.stdout.splitlines()[-1], f"epc doctor: applied: {self.CHECKS}: ruleset 4"
        )
        self.assertEqual(
            [path for path, _ in self.host.writes],
            [f"/repos/{REPO}", f"/repos/{REPO}/rulesets", f"/repos/{REPO}/rulesets"],
        )
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_fix_reports_a_change_the_host_refuses_applies_the_rest_and_exits_1(
        self,
    ) -> None:
        self.differing()
        self.host.refuse(f"/repos/{REPO}", 403)
        run = self.fix(answer="y\n", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertEqual(
            run.stderr.splitlines(),
            [
                f"epc doctor: failed: {REPO}: turn {name} off: 403 Forbidden from {self.host.url}/repos/{REPO}"
                for name in ("squash merging", "auto-merge")
            ],
        )
        self.assertEqual(run.stdout.splitlines()[-2:], self.APPLIED[2:])

    def test_epc_doctor_fix_prints_the_actions_approval_change_among_its_changes_turns_it_off_in_one_write_holding_the_default_workflow_permissions_it_read_and_doctor_then_names_nothing(
        self,
    ) -> None:
        self.host.settings(
            REPO,
            reported=["test"],
            allow_squash_merge=True,
            actions_approve=True,
            workflow_permissions="write",
        )
        run = self.fix(answer="y\n")
        self.assertEqual(
            run.stdout.splitlines(),
            [
                f"epc doctor: {REPO}: turn squash merging off",
                f"epc doctor: {REPO}: turn Actions approvals off",
                f"{self.ASK}y",
                f"epc doctor: applied: {REPO}: turn squash merging off",
                f"epc doctor: applied: {REPO}: turn Actions approvals off",
            ],
        )
        self.assertEqual(
            [write for write in self.host.writes if write[0] == WORKFLOW],
            [
                (
                    WORKFLOW,
                    {
                        "default_workflow_permissions": "write",
                        "can_approve_pull_request_reviews": False,
                    },
                )
            ],
        )
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_fix_reports_an_actions_approval_write_the_host_refuses_applies_its_other_changes_and_exits_1(
        self,
    ) -> None:
        self.differing(actions_approve=True)
        self.host.refuse(WORKFLOW, 403)
        run = self.fix(answer="y\n", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertEqual(
            run.stderr.splitlines(),
            [
                f"epc doctor: failed: {REPO}: turn Actions approvals off: 403 Forbidden from {self.host.url}{WORKFLOW}"
            ],
        )
        self.assertEqual(run.stdout.splitlines()[-4:], self.APPLIED)

    def test_session_apply_reports_an_actions_approval_write_the_host_refuses_and_makes_the_changes_after_it(
        self,
    ) -> None:
        self.differing(actions_approve=True)
        self.host.refuse(WORKFLOW, 403)
        with mock.patch.dict(os.environ, self.host.env()):
            session = provider.Session(provider.GitHub(), "token")
            changes = session.settings(REPO).changes
            workflow = [change for change in changes if change.workflow]
            done, failed = session.apply(
                REPO, workflow + [change for change in changes if not change.workflow]
            )
        self.assertEqual(
            failed,
            [f"{REPO}: turn Actions approvals off: 403 Forbidden from {self.host.url}{WORKFLOW}"],
        )
        self.assertEqual(
            done, [line.removeprefix("epc doctor: applied: ") for line in self.APPLIED]
        )

    def test_epc_doctor_and_epc_doctor_fix_leave_a_forks_actions_approval_setting_unread_and_unchanged_its_actions_approving_pull_requests(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"], fork=True, actions_approve=True)
        self.assertEqual(self.doctor(), [])
        self.assertEqual(self.fix().stdout.splitlines(), ["epc doctor: nothing to fix"])
        self.assertNotIn(WORKFLOW, self.host.requests)
        self.assertEqual(self.host.writes, [])
        self.assertIs(self.host.answers[WORKFLOW]["can_approve_pull_request_reviews"], True)

    def test_epc_doctor_and_epc_doctor_fix_leave_the_actions_approval_setting_of_a_repo_without_epicycle_json_unread_and_unchanged_its_actions_approving_pull_requests(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"], actions_approve=True)
        self.unmanaged()
        self.assertEqual(self.doctor(), [])
        self.assertEqual(self.fix().stdout.splitlines(), ["epc doctor: nothing to fix"])
        self.assertNotIn(WORKFLOW, self.host.requests)
        self.assertEqual(self.host.writes, [])
        self.assertIs(self.host.answers[WORKFLOW]["can_approve_pull_request_reviews"], True)

    def unmanaged(self) -> None:
        primary = self.ws / "main" / "consumer"
        git("rm", "-q", "epicycle.json", cwd=primary)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "chore: leave epicycle", cwd=primary)
        self.harness(primary)

    def test_epc_doctor_names_no_repository_setting_of_a_repo_without_epicycle_json(self) -> None:
        self.differing()
        self.unmanaged()
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_fix_plans_no_change_to_a_repo_without_epicycle_json(self) -> None:
        self.differing()
        self.unmanaged()
        self.assertEqual(self.fix().stdout.splitlines(), ["epc doctor: nothing to fix"])
        self.assertEqual(self.host.writes, [])

    def test_epc_doctor_names_no_repository_setting_of_a_repo_whose_primary_checkout_holds_an_untracked_epicycle_json(
        self,
    ) -> None:
        self.differing()
        primary = self.ws / "main" / "consumer"
        git("rm", "-q", "--cached", "epicycle.json", cwd=primary)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "chore: leave epicycle", cwd=primary)
        self.harness(primary)
        self.assertTrue((primary / "epicycle.json").is_file())
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_fix_changes_nothing_in_a_repo_whose_primary_checkout_is_missing(
        self,
    ) -> None:
        self.differing()
        shutil.rmtree(self.ws / "main" / "consumer")
        self.assertEqual(self.fix().stdout.splitlines(), ["epc doctor: nothing to fix"])
        self.assertEqual(self.host.writes, [])

    def test_epc_doctor_names_a_fork_with_issues_off_whether_or_not_it_holds_epicycle_json(
        self,
    ) -> None:
        self.differing(fork=True, has_issues=False)
        line = (
            f"epc doctor: main/consumer: {REPO} is a fork with issues off; turn on Issues in Settings > General > "
            "Features"
        )
        self.assertEqual(self.doctor(), [line])
        self.unmanaged()
        self.assertEqual(self.doctor(), [line])
        self.assertEqual(
            self.fix(answer="n\n").stdout.splitlines(),
            [f"epc doctor: {REPO}: turn issues on", f"{self.ASK}n", "epc doctor: none applied"],
        )

    def test_epc_doctor_names_none_of_a_forks_merge_protection_or_ruleset_settings(self) -> None:
        self.differing(fork=True, allow_merge_commit=False, delete_branch_on_merge=False)
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_fix_turns_a_forks_issues_on_and_leaves_its_branch_rules_and_merge_settings(
        self,
    ) -> None:
        self.differing(fork=True, has_issues=False)
        run = self.fix(answer="y\n")
        self.assertEqual(
            run.stdout.splitlines(),
            [
                f"epc doctor: {REPO}: turn issues on",
                f"{self.ASK}y",
                f"epc doctor: applied: {REPO}: turn issues on",
            ],
        )
        self.assertEqual(self.host.writes, [(f"/repos/{REPO}", {"has_issues": True})])
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])


class BranchRulesetsTest(unittest.TestCase):
    def test_a_rule_lacking_its_id_beside_one_holding_it_gives_none(self) -> None:
        rules = [{"type": "deletion", "ruleset_id": 1}, {"type": "deletion"}]
        self.assertIsNone(provider.GitHub().branch_rulesets(rules))


if __name__ == "__main__":
    unittest.main()
