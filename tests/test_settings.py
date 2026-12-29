"""epc doctor's read of each repo's settings on its code host, and epc doctor --fix's changes."""

from __future__ import annotations

import contextlib
import json
import os
import pty
import re
import select
import shutil
import subprocess
import threading
import unittest
import urllib.parse
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest import mock

import hoststub
import test_epicycle
from hoststub import HostStub
from hoststub import Json
from test_epicycle import KitTest
from test_epicycle import git
from test_epicycle import release_epc

from epicycle import doctor
from epicycle import environment
from epicycle import hooks
from epicycle import provider

TOKEN = environment.Secret("token", "the test")

REPO = "owner/consumer"
SHA = "f" * 40
PULL_REQUESTS = "Settings > General > Pull Requests"
RULESETS = "Settings > Rules > Rulesets"
WORKFLOW = f"/repos/{REPO}/actions/permissions/workflow"
APPROVING_ACTIONS = (
    f"{REPO}'s Actions approve pull requests; turn off Allow GitHub Actions to create and approve "
    "pull requests in Settings > Actions > General"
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
            test_epicycle.copy_tree(test_epicycle.template() / folder, self.dir / folder)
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


def differing(host: HostStub, **fields: Any) -> None:
    fields.setdefault("has_issues", False)
    fields.setdefault("delete_branch_on_merge", False)
    host.settings(REPO, reported=["test"], protection=False, **fields)
    host.check_run(REPO, SHA, "lint")


class SessionCase(unittest.TestCase):
    """A Session of the host stub, without a workspace."""

    def setUp(self) -> None:
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        self.host.repo(REPO)
        patched = mock.patch.dict(os.environ, self.host.env())
        patched.start()
        self.addCleanup(patched.stop)

    @property
    def session(self) -> provider.Session:
        """A Session that has read nothing."""
        return provider.Session(provider.GitHub(), TOKEN)

    def differs(self) -> list[str]:
        """The settings that differ, then the line naming the unread ones; asserts no write."""
        found = self.session.settings(REPO)
        self.assertEqual(self.host.writes, [])
        return [*found.differs, *doctor.unread_lines(REPO, found)]


class SettingsTest(HostCase):
    def test_epc_doctor_names_each_repository_setting_that_differs_from_the_kits_with_its_fix(
        self,
    ) -> None:
        self.host.settings(
            REPO,
            reported=["test"],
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
                f"epc doctor: needs user: main/consumer: {REPO} keeps head branches after a merge; turn on Automatically delete head "
                f"branches in {PULL_REQUESTS}",
                f"epc doctor: needs user: main/consumer: {REPO}'s main allows force pushes; block them in {RULESETS}",
                f"epc doctor: needs user: main/consumer: {REPO}'s main allows its deletion; restrict deletions in {RULESETS}",
                f"epc doctor: needs user: main/consumer: {REPO}'s main lets admins bypass its protection; turn on Do not allow "
                "bypassing the above settings in Settings > Branches, or give the rules by a ruleset",
                f"epc doctor: needs user: main/consumer: {REPO}'s main does not require checks that a merged PR's head reports: lint; "
                f"require them in a ruleset, {RULESETS}",
            ],
        )
        self.host.settings(REPO, reported=["test"], protection=False)
        self.assertEqual(
            self.doctor(),
            [
                f"epc doctor: needs user: main/consumer: {REPO}'s main takes changes without a pull request; require one in {RULESETS}",
                f"epc doctor: needs user: main/consumer: {REPO}'s main allows force pushes; block them in {RULESETS}",
                f"epc doctor: needs user: main/consumer: {REPO}'s main allows its deletion; restrict deletions in {RULESETS}",
                f"epc doctor: needs user: main/consumer: {REPO}'s main does not require checks that a merged PR's head reports: lint; "
                f"require them in a ruleset, {RULESETS}",
            ],
        )

    def test_epc_doctor_names_epc_doctor_fix_for_a_repo_whose_settings_it_can_change(
        self,
    ) -> None:
        differing(self.host)
        self.assertIn(
            "epc doctor: needs user: main/consumer: to apply these settings, run `epc doctor --fix` in a terminal "
            "outside an agent session\n",
            self.epc(self.ws, "doctor").stdout,
        )

    def test_epc_doctor_names_a_setting_it_cannot_read_as_unread(self) -> None:
        self.host.settings(
            REPO,
            reported=["test"],
            delete_branch_on_merge=None,
        )
        self.host.deny(
            f"/repos/{REPO}/branches/main/protection", 403, "Must have admin rights to Repository."
        )
        self.host.deny(f"/repos/{REPO}/commits/{SHA}/check-runs", 403)
        self.assertEqual(
            self.doctor(),
            [
                f"epc doctor: needs user: main/consumer: cannot read some settings of {REPO}: "
                "head branch deletion, pull request required, force pushes blocked, deletion restricted, "
                "admins included: only a token with admin access can read these settings; required checks: 403 Forbidden from "
                f"{self.host.url}/repos/{REPO}/commits/{SHA}/check-runs?per_page=100: denied"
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
                f"epc doctor: needs user: main/consumer: cannot read some settings of {REPO}: admins included: only a token with admin access "
                "can read these settings"
            ],
        )
        self.host.down()
        self.assertEqual(
            self.doctor(),
            [
                f"epc doctor: note: main/consumer: cannot read {REPO}'s settings: 503 Service Unavailable from {self.host.url}"
                f"/repos/{REPO}"
            ],
        )

    def test_epc_doctor_notes_a_setting_a_host_error_leaves_unread(self) -> None:
        self.host.settings(REPO, reported=["test"])
        self.host.deny(f"/repos/{REPO}/commits/{SHA}/check-runs", 503)
        [line] = self.doctor()
        self.assertTrue(
            line.startswith(
                f"epc doctor: note: main/consumer: cannot read some settings of {REPO}: required checks: 503 "
            ),
            line,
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


class SessionSettingsTest(SessionCase):
    def test_settings_names_a_ruleset_admins_can_bypass_as_a_setting_that_differs(self) -> None:
        self.host.settings(
            REPO,
            reported=["test"],
            rules=["pull_request", "non_fast_forward", "deletion"],
            bypass=["RepositoryRole"],
            protection=False,
        )
        self.assertEqual(
            self.differs(),
            [
                f"{REPO}'s main lets its ruleset's bypass list skip the rules; empty the bypass "
                f"list in {RULESETS}"
            ],
        )

    def test_settings_names_a_rule_only_a_ruleset_admins_can_bypass_gives_beside_a_protection_including_admins(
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
            self.differs(),
            [
                f"{REPO}'s main lets its ruleset's bypass list skip the rules; empty the bypass "
                f"list in {RULESETS}"
            ],
        )

    def test_settings_names_a_plan_without_the_rulesets_and_branch_protection_apis_as_lacking_them_in_one_line(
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
            self.differs(),
            [
                f"cannot read some settings of {REPO}: pull request required, force pushes blocked, "
                "deletion restricted, admins included, required checks, agent limits: the repository's plan lacks the "
                "API; upgrade the plan or make the repository public"
            ],
        )

    def test_settings_passes_a_ruleset_admins_can_bypass_beside_a_full_protection_including_admins(
        self,
    ) -> None:
        self.host.settings(
            REPO,
            reported=["test"],
            rules=["pull_request", "non_fast_forward", "deletion"],
            bypass=["RepositoryRole"],
        )
        self.assertEqual(self.differs(), [])

    def test_settings_names_the_required_checks_of_a_repo_with_no_merged_pr_as_unread(
        self,
    ) -> None:
        self.host.settings(REPO, merged=None)
        self.assertEqual(
            self.differs(),
            [f"cannot read some settings of {REPO}: required checks: no PR merged into main"],
        )

    SECRET_FIX = "move the secret to an environment deploying only from main"

    def environment_secret(self, environment: str) -> str:
        return (
            f"{REPO}'s Actions secret DEPLOY of the environment {environment} is "
            f"readable by a workflow on a branch or tag besides main; {self.SECRET_FIX}"
        )

    def test_settings_names_a_repo_level_actions_secret_with_its_fix(self) -> None:
        self.host.settings(REPO, reported=["test"])
        self.host.secret(REPO, "TOKEN")
        self.assertEqual(
            self.differs(),
            [
                f"{REPO}'s Actions secret TOKEN is readable by a workflow on any branch; "
                f"{self.SECRET_FIX}"
            ],
        )

    def test_settings_names_a_secret_of_an_environment_whose_deployment_branches_reach_past_the_default_branch(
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
            self.differs(),
            [self.environment_secret(name) for name in ("anywhere", "protected", "release")],
        )

    def test_settings_names_a_secret_of_an_environment_holding_a_tag_rule(self) -> None:
        self.host.settings(REPO, reported=["test"])
        self.host.environment(REPO, "tags", [("main", "branch"), ("v*", "tag")])
        self.host.secret(REPO, "DEPLOY", "tags")
        self.assertEqual(self.differs(), [self.environment_secret("tags")])

    def test_settings_passes_a_secret_of_an_environment_deploying_from_the_default_branch_alone(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"])
        self.host.environment(REPO, "production", [("main", "branch")])
        self.host.secret(REPO, "DEPLOY", "production")
        self.assertEqual(self.differs(), [])

    def test_settings_names_the_secrets_unread_where_the_users_token_cannot_read_them(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"])
        for path in (f"/repos/{REPO}/actions/secrets", f"/repos/{REPO}/environments"):
            with self.subTest(path=path):
                self.host.deny(path, 403, "Resource not accessible by integration")
                self.assertEqual(
                    self.differs(),
                    [
                        f"cannot read some settings of {REPO}: Actions secrets: only a token with admin access "
                        "can read these settings"
                    ],
                )
                self.host.deny(path, None)

    LIMITS = (
        f"{REPO}'s main has no rule requiring an approval of a PR's last push "
        "that only the repository admin role bypasses; require one approval, of the last push too, dismissed "
        f"by a new push and with the extra approval for unattributed changes off, by a ruleset only the repository admin role bypasses in {RULESETS}"
    )
    NO_PULL_REQUEST = (
        f"{REPO}'s main takes changes without a pull request; require one in {RULESETS}"
    )

    def test_settings_names_nothing_for_a_default_branch_whose_ruleset_gives_the_approval_rule_the_repository_admin_role_its_one_bypass_actor(
        self,
    ) -> None:
        self.host.settings(
            REPO, reported=["test"], limits=[hoststub.ADMIN_ROLE], approval=hoststub.APPROVAL
        )
        self.assertEqual(self.differs(), [])

    def test_settings_names_nothing_for_an_approval_rule_whose_ruleset_holds_an_empty_bypass_list(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"], limits=[])
        self.assertEqual(self.differs(), [])

    def test_settings_counts_an_approval_rule_requiring_two_approvals(self) -> None:
        self.host.settings(
            REPO,
            reported=["test"],
            approval=dict(hoststub.APPROVAL, required_approving_review_count=2),
        )
        self.assertEqual(self.differs(), [])

    def test_settings_counts_an_approval_rule_given_by_a_ruleset_under_another_name_the_repo_holding_no_agent_limits_ruleset(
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
        self.assertEqual(self.differs(), [])

    def test_settings_counts_a_pull_request_rule_leaving_out_the_extra_approval_for_unattributed_changes_as_an_approval_rule(
        self,
    ) -> None:
        approval = {
            key: value
            for key, value in hoststub.APPROVAL.items()
            if key != "require_extra_approval_for_unattributed_changes"
        }
        self.host.settings(REPO, reported=["test"], approval=approval)
        self.assertEqual(self.differs(), [])

    def test_settings_names_a_default_branch_without_an_approval_rule_with_its_fix_in_settings_rules_rulesets_in_a_line_saying_nothing_of_what_the_bot_merges(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"], limits=None)
        self.assertEqual(self.differs(), [self.LIMITS])
        self.assertNotIn("bot", self.LIMITS)
        self.assertNotIn("merge", self.LIMITS)

    def test_settings_names_a_default_branch_whose_pull_request_rule_requires_no_approval_one_whose_rule_leaves_the_last_push_unapproved_and_one_whose_rule_keeps_an_approval_past_a_push(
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
                self.assertEqual(self.differs(), [self.LIMITS])
                self.assertIn(
                    "with the extra approval for unattributed changes off", self.differs()[0]
                )

    def test_settings_names_a_default_branch_holding_an_update_rule_and_no_approval_rule_as_without_an_approval_rule(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"], approval=None, limit_rules=["update"])
        self.assertEqual(self.differs(), [self.LIMITS])

    def test_settings_names_nothing_for_a_default_branch_whose_agent_limits_ruleset_holds_the_approval_rule_and_an_update_rule(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"], limit_rules=["update"])
        self.assertEqual(self.differs(), [])

    def test_settings_names_an_approval_rule_whose_bypass_list_holds_an_app_the_write_role_or_the_write_role_beside_the_repository_admin_role(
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
                self.assertEqual(self.differs(), [self.LIMITS])

    def test_settings_names_the_agent_limits_unread_where_its_rulesets_bypass_list_fails_to_read(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"])
        self.host.deny(f"/repos/{REPO}/rulesets/0", 403, "Must have admin rights to Repository.")
        self.assertEqual(
            self.differs(),
            [
                f"cannot read some settings of {REPO}: agent limits: only a token with admin access can read these settings"
            ],
        )

    def test_settings_counts_the_pull_request_rule_of_an_approval_ruleset_holding_an_empty_bypass_list_among_the_default_branch_rules(
        self,
    ) -> None:
        self.host.settings(
            REPO,
            reported=["test"],
            rules=["non_fast_forward", "deletion"],
            limits=[],
            protection=False,
        )
        self.assertEqual(self.differs(), [])

    def test_settings_names_a_default_branch_whose_one_pull_request_rule_an_approval_ruleset_admins_bypass_gives_as_taking_changes_without_a_pull_request_and_names_no_bypass_list_to_empty(
        self,
    ) -> None:
        self.host.settings(
            REPO, reported=["test"], rules=["non_fast_forward", "deletion"], protection=False
        )
        self.assertEqual(self.differs(), [self.NO_PULL_REQUEST])

    def test_settings_names_an_agent_limits_ruleset_the_repository_admin_role_bypasses_whose_pull_request_rule_requires_no_approval_as_without_an_approval_rule_and_names_no_bypass_list_to_empty(
        self,
    ) -> None:
        self.host.settings(
            REPO,
            reported=["test"],
            rules=["non_fast_forward", "deletion"],
            protection=False,
            approval=dict(hoststub.APPROVAL, required_approving_review_count=0),
        )
        self.assertEqual(self.differs(), [self.NO_PULL_REQUEST, self.LIMITS])

    def test_settings_names_the_force_push_and_deletion_rules_of_a_ruleset_whose_pull_request_rule_it_skips_as_rules_the_fix_creates(
        self,
    ) -> None:
        self.host.settings(
            REPO, reported=["test"], limit_rules=["non_fast_forward", "deletion"], protection=False
        )
        self.assertEqual(
            self.differs(),
            [
                self.NO_PULL_REQUEST,
                f"{REPO}'s main allows force pushes; block them in {RULESETS}",
                f"{REPO}'s main allows its deletion; restrict deletions in {RULESETS}",
            ],
        )

    def test_settings_names_the_force_push_and_deletion_rules_of_an_agent_limits_ruleset_the_repository_admin_role_alone_bypasses_holding_no_pull_request_rule_as_rules_the_fix_creates(
        self,
    ) -> None:
        self.host.settings(
            REPO,
            reported=["test"],
            approval=None,
            limit_rules=["non_fast_forward", "deletion"],
            protection=False,
        )
        lines = self.differs()
        self.assertEqual(
            lines,
            [
                self.NO_PULL_REQUEST,
                f"{REPO}'s main allows force pushes; block them in {RULESETS}",
                f"{REPO}'s main allows its deletion; restrict deletions in {RULESETS}",
                self.LIMITS,
            ],
        )
        self.assertNotIn("empty the bypass list", "\n".join(lines))

    def test_settings_asks_an_agent_limits_ruleset_holding_an_empty_bypass_list_and_no_approval_rule_for_the_rule_by_a_ruleset_whose_bypass_list_is_empty(
        self,
    ) -> None:
        self.host.settings(
            REPO, reported=["test"], limits=[], approval=None, limit_rules=["update"]
        )
        self.assertEqual(
            self.differs(),
            [
                self.LIMITS.replace(
                    "only the repository admin role bypasses in", "whose bypass list is empty in"
                )
            ],
        )

    def test_settings_names_a_repo_whose_actions_approve_pull_requests_with_its_fix_in_settings_actions_general(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"], actions_approve=True)
        self.assertEqual(self.differs(), [APPROVING_ACTIONS])

    def test_settings_names_nothing_for_a_repo_whose_actions_approve_no_pull_request(
        self,
    ) -> None:
        self.host.settings(
            REPO, reported=["test"], actions_approve=False, workflow_permissions="write"
        )
        self.assertEqual(self.differs(), [])
        self.assertIn(WORKFLOW, self.host.requests)

    def test_settings_names_no_actions_approval_setting_differing_or_unread_for_a_repo_the_stubs_repo_answers_by_default(
        self,
    ) -> None:
        lines = self.differs()
        self.assertTrue(lines)
        self.assertIn(WORKFLOW, self.host.requests)
        self.assertEqual([line for line in lines if "Actions approv" in line], [])

    def test_settings_names_the_actions_approval_setting_unread_where_its_token_cannot_read_it(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"], actions_approve=True)
        self.host.deny(WORKFLOW, 403, "Resource not accessible by integration")
        self.assertEqual(
            self.differs(),
            [
                f"cannot read some settings of {REPO}: Actions approvals: only a token with admin access "
                "can read these settings"
            ],
        )


class RefusalTest(SessionCase):
    """The text of a HostError for a request that the host refuses."""

    PATH = f"/repos/{REPO}/issues/7"
    # Its form in a URL differs.
    SECRET = environment.Secret("dummy/token=", "the test")

    def refused(self, status: int, body: object, path: str = PATH) -> str:
        """The error of a PATCH of path that the host answers with status and body."""
        self.host.server.patches[path] = lambda data: (status, body)
        with self.assertRaises(provider.HostError) as caught:
            self.session.get(self.host.url + path, "PATCH", {"title": "A title"})
        return str(caught.exception)

    def test_a_refusal_gives_the_status_the_url_and_the_hosts_reasons(self) -> None:
        errors = [{"message": "No commits between a and b"}, {"code": "custom"}, "Base is gone"]
        said = self.refused(422, {"message": "Validation Failed", "errors": errors})
        self.assertRegex(said, r"\A422 ")
        for part in (
            self.host.url + self.PATH,
            "Validation Failed",
            "No commits between a and b",
            "Base is gone",
        ):
            self.assertIn(part, said)

    def test_a_reason_stands_once_beside_the_status_line_and_the_url(self) -> None:
        url = self.host.url + self.PATH
        for reason, end in (("Not Found", url), ("issues", f"{url}: issues")):
            with self.subTest(reason):
                said = self.refused(404, {"message": reason})
                self.assertEqual(said, f"404 Not Found from {end}")

    def test_a_refusal_without_a_json_object_gives_the_status_and_the_url(self) -> None:
        for detail in ("", "<html>", "[" * 100_000, '"text"', '{"message": 7, "errors": 8}'):
            with self.subTest(detail[:30]):
                self.assertEqual(provider.refusal_reason(detail), "")
        self.assertRegex(
            self.refused(502, None), rf"\A502 .* from {re.escape(self.host.url + self.PATH)}\Z"
        )

    def test_a_reason_with_a_line_break_and_an_escape_code_is_one_escaped_line(self) -> None:
        said = self.refused(403, {"message": "No\n\x1b[31maccess\x07"})
        self.assertIn(r"No\n\x1b[31maccess\x07", said)
        self.assertTrue(said.isprintable())

    def test_a_redirected_write_of_a_repo_says_that_the_repo_moved(self) -> None:
        for status in (301, 307, 308):
            with self.subTest(status):
                said = self.refused(status, {"message": "Moved Permanently"}, f"/repos/{REPO}")
                self.assertIn(f"{REPO} moved to another name or owner; correct its remote", said)
                self.assertNotIn("epicycle.json", said)

    def test_a_redirected_write_of_an_issue_names_both_moves_and_the_check(self) -> None:
        said = self.refused(301, {"message": "Moved Permanently"})
        self.assertIn(
            f"the issue moved to another repo, or {REPO} to another name or owner; "
            "open the issue on GitHub",
            said,
        )

    def test_a_read_whose_redirects_do_not_end_claims_no_move(self) -> None:
        self.host.deny(self.PATH, 302, "Found", headers={"Location": self.PATH})
        with self.assertRaises(provider.HostError) as caught:
            self.session.get(self.host.url + self.PATH)
        self.assertEqual(caught.exception.status, 302)
        self.assertNotIn("another name", str(caught.exception))

    def test_a_refusals_text_leaves_out_the_requests_token(self) -> None:
        token = self.SECRET.reveal()
        quoted = urllib.parse.quote(token, safe="")
        escaped = "".join(f"\\u{ord(c):04x}" for c in token)
        for case, phrase, headers, body in (
            ("the message", "Bad Request", {}, json.dumps({"message": f"Got Bearer {token}."})),
            ("an error", "Bad Request", {}, json.dumps({"errors": [{"message": token}]})),
            ("a quoted token", "Bad Request", {}, json.dumps({"message": f"?t={quoted}&u"})),
            ("an escaped token", "Bad Request", {}, f'{{"message": "Got {escaped}"}}'),
            ("the status line", f"Got {token}", {}, ""),
            ("a header", "Forbidden", {"X-Accepted-OAuth-Scopes": token}, ""),
        ):

            def reply(
                handler: hoststub.Handler,
                phrase: str = phrase,
                headers: Mapping[str, str] = headers,
                body: str = body,
            ) -> None:
                handler.send_response(403, phrase)
                for name, value in {**headers, "X-OAuth-Scopes": "gist"}.items():
                    handler.send_header(name, value)
                handler.send_header("Content-Length", str(len(body)))
                handler.end_headers()
                handler.wfile.write(body.encode())

            session = provider.Session(provider.GitHub(), self.SECRET)
            with (
                self.subTest(case),
                mock.patch.object(hoststub.Handler, "do_PATCH", reply),
                mock.patch.object(provider.GitHub, "token_variable", return_value=None),
                self.assertRaises(provider.HostError) as caught,
            ):
                session.get(self.host.url + self.PATH, "PATCH", {})
            error = caught.exception
            with mock.patch.object(provider.GitHub, "token_variable", return_value=None):
                fix = provider.GitHub().scope_fix(error)
            for text in (str(error), error.without_url(), str(fix)):
                self.assertNotIn(token, text)
                self.assertNotIn(quoted, text)
            self.assertIn("<secret>", f"{error}{fix}")

    def test_an_error_after_an_answer_leaves_out_the_requests_token(self) -> None:
        token = self.SECRET.reveal()
        session = provider.Session(provider.GitHub(), self.SECRET)
        errors = {"errors": [{"type": "X", "message": f"Got {token}"}]}

        def answered(handler: hoststub.Handler) -> None:
            handler.send_response(200)
            handler.send_header("Link", f'<http://other.invalid/?t={token}>; rel="next"')
            handler.send_header("Content-Length", "2")
            handler.end_headers()
            handler.wfile.write(b"[]")

        def garbled(handler: hoststub.Handler) -> None:
            handler.wfile.write(f"{token}\r\n".encode())
            handler.close_connection = True

        url = self.host.url + self.PATH
        self.host.server.posts["/graphql"] = lambda data: (200, errors)
        for case, reply, call in (
            ("the next page", answered, lambda: session.get(url, "PATCH", {})),
            ("no HTTP answer", garbled, lambda: session.get(url, "PATCH", {})),
            (
                "GraphQL",
                garbled,
                lambda: session.graphql(REPO, (f"{self.host.url}/graphql", {"query": "{ a }"})),
            ),
        ):
            with (
                self.subTest(case),
                mock.patch.object(hoststub.Handler, "do_PATCH", reply),
                self.assertRaises(provider.HostError) as caught,
            ):
                call()
            self.assertNotIn(token, str(caught.exception))
            self.assertIn("<secret>", str(caught.exception))

    def test_a_graphql_refusal_gives_each_reason_on_one_line(self) -> None:
        errors = [{"type": "X", "message": "First\nreason"}, {"message": "Second"}]
        host = provider.GitHub()
        said = str(host.graphql_error("https://host.invalid/graphql", errors, {}))
        for part in ("https://host.invalid/graphql", "First", "reason", "Second"):
            self.assertIn(part, said)
        self.assertTrue(said.isprintable())


def on_terminal(
    command: list[str],
    cwd: str | Path,
    env: Mapping[str, str],
    answer: str | Sequence[str] | None = None,
    merged: bool = False,
) -> tuple[int, str, str]:
    """Returns (exit status, what the terminal shows, stderr).
    answer is typed at each question, one ending "[y/N] " or "): ";
    a sequence answers one question each, in order.
    merged puts stderr on the terminal too, and returns none."""
    main, terminal = pty.openpty()
    try:
        process = subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            stdin=terminal,
            stdout=terminal,
            stderr=terminal if merged else subprocess.PIPE,
        )
    finally:
        os.close(terminal)
    shown = b""
    typed = [answer] if isinstance(answer, str) else list(answer or ())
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
            if typed and shown.endswith((b"[y/N] ", b"): ")):
                os.write(main, typed.pop(0).encode())
    finally:
        os.close(main)
    stderr = ""
    if process.stderr is not None:
        stderr = process.stderr.read().decode()
        process.stderr.close()
    return process.wait(60), shown.decode().replace("\r\n", "\n"), stderr


def drain(main: int) -> None:
    """Reads the pty at main until its terminal closes: a full pty blocks the command writing it."""
    with contextlib.suppress(OSError):
        while os.read(main, 4096):
            pass


class FixLines:
    """The lines of the changes, as Session gives them and epc doctor --fix prints them."""

    GIVES = "a pull request, blocked force pushes and restricted deletion, its bypass list empty"
    BRANCH_RULES = f"{REPO}'s main: create a ruleset requiring {GIVES}"
    CHECKS = f"{REPO}'s main: create a ruleset requiring the checks lint, test"
    CHANGES = [
        f"{REPO}: turn issues on",
        f"{REPO}: turn head branch deletion on",
        BRANCH_RULES,
        CHECKS,
    ]
    ASK = "! Apply these changes? [y/N] "
    PLANNED = [f"epc doctor: ok: to apply: {change}" for change in CHANGES]
    APPLIED = [
        f"epc doctor: ok: applied: {REPO}: turn issues on",
        f"epc doctor: ok: applied: {REPO}: turn head branch deletion on",
        f"epc doctor: ok: applied: {BRANCH_RULES}",
        f"epc doctor: ok: applied: {CHECKS}",
    ]
    # The same changes and their outcomes at a terminal.
    ASKED = [
        f"! {REPO} issues: off → on",
        f"  reaches everyone working in {REPO}",
        f"! {REPO} head branch deletion: off → on",
        f"  reaches everyone working in {REPO}",
        f"! {REPO}'s main ruleset default branch rules: none → requiring {GIVES}",
        f"  reaches everyone who pushes to {REPO}'s main, admins included",
        f"! {REPO}'s main ruleset required checks: none → requiring the checks lint, test",
        f"  reaches everyone who pushes to {REPO}'s main, admins included",
    ]
    DONE = [line.replace("epc doctor: ok:", "✓") for line in APPLIED]
    APPROVES = "one approval, of the last push too and dismissed by a new push"
    CREATE_LIMITS = (
        f"{REPO}'s main: create a ruleset requiring {APPROVES}, only admins bypassing it"
    )
    UPDATE = f"{REPO}'s main: update ruleset 0, agent limits, to require"


class DoctorFixTest(FixLines, HostCase):
    def fix(
        self, *args: str, answer: str | None = None, ok: bool = True
    ) -> subprocess.CompletedProcess[str]:
        command = [str(release_epc(test_epicycle.TMP, self.release)), "doctor", "--fix", *args]
        env = dict(self.env, NO_COLOR="1")
        run = subprocess.CompletedProcess(command, *on_terminal(command, self.ws, env, answer))
        self.assertEqual(run.returncode == 0, ok, run.stdout + run.stderr)
        return run

    def piped(self, *args: str, ok: bool = True) -> subprocess.CompletedProcess[str]:
        run = subprocess.run(
            [release_epc(test_epicycle.TMP, self.release), "doctor", "--fix", *args],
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
        differing(self.host, **fields)

    def report(self) -> list[str]:
        """The lines doctor prints after --fix."""
        return self.epc(self.ws, "doctor").stdout.splitlines()

    def shown(self) -> list[str]:
        """report's lines as a terminal marks them, without the advice to run --fix,
        which the report of --fix leaves out."""
        return [
            line.replace("epc doctor: needs user:", "!")
            .replace("epc doctor: note: ", "")
            .replace("epc doctor: ok:", "✓")
            for line in self.report()
            if "run `epc doctor --fix`" not in line
        ]

    def test_epc_doctor_fix_on_a_terminal_prints_each_change_asks_apply_these_changes_y_n_and_applies_them_on_y(
        self,
    ) -> None:
        self.differing()
        run = self.fix(answer="y\n")
        self.assertEqual(
            run.stdout.splitlines(),
            [*self.ASKED, f"{self.ASK}y", *self.DONE, *self.shown()],
        )
        self.assertEqual(run.stderr, "")
        writes = self.host.writes
        self.assertEqual(
            writes[0],
            (f"/repos/{REPO}", {"has_issues": True, "delete_branch_on_merge": True}),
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

    def test_epc_doctor_fix_writes_the_kits_missing_hooks(self) -> None:
        primary = self.ws / "main" / "consumer"
        git("config", "--remove-section", "hook.epc-pre-commit", cwd=primary)
        self.piped()
        self.assertEqual(hooks.problems(primary), [])

    def test_epc_doctor_fix_applies_the_changes_on_yes_in_any_case(self) -> None:
        for answer in ("yes", "YES", "Yes", "Y"):
            with self.subTest(answer=answer):
                self.differing(fork=True, has_issues=False)
                del self.host.writes[:]
                run = self.fix(answer=f"{answer}\n")
                self.assertIn(f"✓ applied: {REPO}: turn issues on\n", run.stdout)
                self.assertEqual(self.host.writes, [(f"/repos/{REPO}", {"has_issues": True})])

    def test_epc_doctor_fix_prints_none_applied_and_writes_nothing_on_n_on_an_empty_answer_and_at_the_end_of_input(
        self,
    ) -> None:
        self.differing()
        report = self.shown()
        for name, answer in (("n", "n\n"), ("an empty answer", "\n"), ("the end of input", "\x04")):
            with self.subTest(answer=name):
                run = self.fix(answer=answer)
                self.assertIn(self.ASK, run.stdout)
                self.assertEqual(
                    run.stdout.splitlines()[-len(report) - 1 :],
                    ["none applied", *report],
                )
                self.assertEqual(self.host.writes, [])

    def test_epc_doctor_fix_yes_applies_the_changes_unasked(self) -> None:
        self.differing()
        run = self.fix("--yes")
        self.assertEqual(run.stdout.splitlines(), [*self.ASKED, *self.DONE, *self.shown()])
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])
        self.differing(fork=True, has_issues=False)
        lines = self.piped("--yes").stdout.splitlines()
        issues = [
            f"epc doctor: ok: to apply: {REPO}: turn issues on",
            f"epc doctor: ok: applied: {REPO}: turn issues on",
        ]
        self.assertEqual(lines, [*issues, *self.report()])

    def check_no_setting_applied(self, run: subprocess.CompletedProcess[str]) -> None:
        """The local fixes ran and the report names the differences; no setting changed."""
        self.assertTrue(self.link.is_symlink())
        self.assertNotIn(self.ASK, run.stdout)
        self.assertNotIn("applied", run.stdout)
        self.assertIn(f"{REPO} has issues off", run.stdout)
        self.assertEqual(self.host.writes, [])

    def unlink(self) -> None:
        self.link = self.ws / ".claude" / "skills" / "skill-one"
        self.link.unlink()

    def test_epc_doctor_fix_without_a_terminal_or_yes_fixes_locally_and_applies_no_setting(
        self,
    ) -> None:
        self.differing()
        self.unlink()
        self.check_no_setting_applied(self.piped())
        for on in ("stdin", "stdout"):
            with self.subTest(terminal=on):
                main, terminal = pty.openpty()
                stdin, typed, stdout = (
                    (terminal, None, subprocess.PIPE) if on == "stdin" else (None, "y\n", terminal)
                )
                reader = threading.Thread(target=drain, args=(main,))
                reader.start()
                try:
                    run = subprocess.run(
                        [release_epc(test_epicycle.TMP, self.release), "doctor", "--fix"],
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
                    os.close(terminal)
                    reader.join()
                    os.close(main)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(self.host.writes, [])

    def test_epc_doctor_fix_in_an_agent_session_fixes_locally_and_applies_no_setting(
        self,
    ) -> None:
        self.differing()
        # An agent session has the user's token from gh alone.
        self.host.stored = "token"
        self.host.cli(self.dir)
        env = dict(self.env, PATH=f"{self.dir}:{self.env['PATH']}")
        for session, name, fix in (
            ("EPICYCLE_AGENT", "at a terminal", self.fix),
            ("EPICYCLE_AGENT", "--yes", lambda: self.fix("--yes")),
            ("EPICYCLE_AGENT", "--yes piped", lambda: self.piped("--yes")),
            ("CLAUDECODE", "--yes piped", lambda: self.piped("--yes")),
        ):
            with self.subTest(name, session=session):
                self.env = {**env, session: "1"}
                self.unlink()
                run = fix()
                self.assertTrue(self.link.is_symlink())
                self.assertNotIn(self.ASK, run.stdout)
                self.assertNotIn("applied", run.stdout)
                self.assertLessEqual({path for path, _ in self.host.writes}, {"/stub/gh"})

    def test_epc_doctor_fix_yes_applies_no_setting_on_a_config_epc_sync_refuses(self) -> None:
        self.differing()
        path = self.ws / "epicycle.json"
        path.write_text(json.dumps(dict(json.loads(path.read_text()), unknown=1)))
        run = self.fix("--yes", ok=False)
        self.assertIn("unknown", run.stdout + run.stderr)
        self.assertEqual(self.host.writes, [])

    def test_epc_doctor_yes_without_fix_is_a_usage_error_naming_fix(self) -> None:
        run = self.epc(self.ws, "doctor", "--yes", ok=False)
        self.assertEqual((run.returncode, run.stdout), (2, ""), run.stderr)
        self.assertIn("--yes needs --fix", run.stderr)
        self.assertIn("`epc doctor -h`", run.stderr)
        self.assertEqual(self.host.authorizations, [])

    def test_epc_doctor_fi_is_a_usage_error(self) -> None:
        run = self.epc(self.ws, "doctor", "--fi", ok=False)
        self.assertEqual((run.returncode, run.stdout), (2, ""), run.stderr)
        self.assertIn("--fi", run.stderr)
        self.assertIn("`epc -h`", run.stderr)
        self.assertEqual(self.host.authorizations, [])

    def test_epc_doctor_fix_leaves_an_unread_setting_to_the_report_and_exits_0(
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
        self.assertEqual(run.stdout.splitlines(), self.shown())
        self.assertIn(f"cannot read some settings of {REPO}: admins included", run.stdout)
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
        self.assertIn(
            f"epc doctor: failed: main/broken: cannot read {broken}'s settings: 500 Internal Server "
            f"Error from {self.host.url}/repos/{broken}: broken\n",
            run.stderr,
        )
        self.assertLessEqual(set(self.DONE), set(run.stdout.splitlines()))

    def test_epc_doctor_fix_asks_and_writes_nothing_for_a_repo_holding_the_kits_settings(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"])
        self.host.status(REPO, SHA, "test", "success")
        run = self.fix(answer=None)
        self.assertEqual(run.stdout.splitlines(), self.shown())
        self.assertEqual(self.host.writes, [])

    def test_epc_doctor_fix_reads_and_changes_settings_with_the_users_token_where_an_app_is_configured(
        self,
    ) -> None:
        self.differing()
        self.host.app(installed=[REPO])
        self.env = dict(self.env, **self.host.app_env(), GH_TOKEN="gho_user")
        self.assertIn(self.APPLIED[3], self.piped("--yes").stdout)
        self.assertEqual(self.host.minted, [])
        # The report's checks of the app read with the app's own token, and writes do not.
        self.assertEqual(
            {auth for method, _, auth in self.host.authorizations if method != "GET"},
            {"Bearer gho_user"},
        )
        self.assertIn("Bearer gho_user", {auth for _, path, auth in self.host.authorizations})

    def test_epc_doctor_fix_reports_a_change_the_host_refuses_applies_the_rest_and_exits_1(
        self,
    ) -> None:
        self.differing()
        self.host.refuse(f"/repos/{REPO}", 403)
        run = self.fix(answer="y\n", ok=False)
        self.assertEqual(run.returncode, 1)
        failed = run.stderr.splitlines()
        self.assertEqual(len(failed), 2)
        for line, change in zip(failed, self.CHANGES):
            self.assertIn("main/consumer", line)
            self.assertIn(change, line)
            self.assertIn("403", line)
        self.assertLessEqual(set(self.DONE[2:]), set(run.stdout.splitlines()))
        self.assertNotIn("✓ v", run.stdout)

    def test_epc_doctor_fix_prints_the_actions_approval_change_among_its_changes_turns_it_off_in_one_write_holding_the_default_workflow_permissions_it_read_and_doctor_then_names_nothing(
        self,
    ) -> None:
        self.host.settings(
            REPO,
            reported=["test"],
            has_issues=False,
            actions_approve=True,
            workflow_permissions="write",
        )
        run = self.fix(answer="y\n")
        self.assertEqual(
            run.stdout.splitlines(),
            [
                *self.ASKED[:2],
                f"! {REPO} Actions approvals: on → off",
                f"  reaches every workflow of {REPO}",
                f"{self.ASK}y",
                f"✓ applied: {REPO}: turn issues on",
                f"✓ applied: {REPO}: turn Actions approvals off",
                *self.shown(),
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

    def test_epc_doctor_and_epc_doctor_fix_leave_a_forks_actions_approval_setting_unread_and_unchanged_its_actions_approving_pull_requests(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"], fork=True, actions_approve=True)
        self.assertEqual(self.doctor(), [])
        self.assertEqual(self.fix().stdout.splitlines(), self.shown())
        self.assertNotIn(WORKFLOW, self.host.requests)
        self.assertEqual(self.host.writes, [])
        self.assertIs(self.host.answers[WORKFLOW]["can_approve_pull_request_reviews"], True)

    def test_epc_doctor_and_epc_doctor_fix_leave_the_actions_approval_setting_of_a_repo_without_epicycle_json_unread_and_unchanged_its_actions_approving_pull_requests(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"], actions_approve=True)
        self.leave_kit()
        self.assertEqual(self.doctor(), [])
        self.assertEqual(self.fix().stdout.splitlines(), self.shown())
        self.assertNotIn(WORKFLOW, self.host.requests)
        self.assertEqual(self.host.writes, [])
        self.assertIs(self.host.answers[WORKFLOW]["can_approve_pull_request_reviews"], True)

    def leave_kit(self) -> None:
        primary = self.ws / "main" / "consumer"
        git("rm", "-q", "epicycle.json", cwd=primary)
        git("commit", "-qm", "chore: leave epicycle", cwd=primary)
        self.harness(primary)

    def test_epc_doctor_names_no_repository_setting_of_a_repo_without_epicycle_json(self) -> None:
        self.differing()
        self.leave_kit()
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_fix_plans_no_change_to_a_repo_without_epicycle_json(self) -> None:
        self.differing()
        self.leave_kit()
        self.assertEqual(self.fix().stdout.splitlines(), self.shown())
        self.assertEqual(self.host.writes, [])

    def test_epc_doctor_fix_changes_nothing_in_a_repo_whose_primary_checkout_is_missing(
        self,
    ) -> None:
        self.differing()
        shutil.rmtree(self.ws / "main" / "consumer")
        self.assertNotIn(self.ASK, self.fix(ok=False).stdout)
        self.assertEqual(self.host.writes, [])

    def test_epc_doctor_names_a_repo_with_issues_off_and_a_fork_without_epicycle_json_too(
        self,
    ) -> None:
        line = (
            f"epc doctor: needs user: main/consumer: {REPO} has issues off; turn on Issues in Settings > General > "
            "Features"
        )
        self.differing(has_issues=False)
        self.assertIn(line, self.doctor())
        self.differing(fork=True, has_issues=False)
        self.assertEqual(self.doctor(), [line])
        self.leave_kit()
        self.assertEqual(self.doctor(), [line])
        lines = self.fix(answer="n\n").stdout.splitlines()
        declined = [
            f"! {REPO} issues: off → on",
            f"  reaches everyone working in {REPO}",
            f"{self.ASK}n",
            "none applied",
        ]
        self.assertEqual(lines, [*declined, *self.shown()])

    def test_epc_doctor_names_none_of_a_forks_merge_protection_or_ruleset_settings(self) -> None:
        self.differing(fork=True, has_issues=True)
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_fix_turns_a_forks_issues_on_and_leaves_its_branch_rules_and_merge_settings(
        self,
    ) -> None:
        self.differing(fork=True, has_issues=False)
        run = self.fix(answer="y\n")
        applied = [
            f"! {REPO} issues: off → on",
            f"  reaches everyone working in {REPO}",
            f"{self.ASK}y",
            f"✓ applied: {REPO}: turn issues on",
        ]
        self.assertEqual(run.stdout.splitlines(), [*applied, *self.shown()])
        self.assertEqual(self.host.writes, [(f"/repos/{REPO}", {"has_issues": True})])
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])


class SessionApplyTest(FixLines, SessionCase):
    def differing(self, **fields: Any) -> None:
        differing(self.host, **fields)

    def ruleset_write(self, name: str) -> Json:
        return next(data for _, data in self.host.writes if data.get("name") == name)

    def changes(self) -> tuple[provider.Change, ...]:
        """The changes of a repo whose settings all read."""
        found = self.session.settings(REPO)
        self.assertEqual(found.unread, ())
        return found.changes

    def settle(self, changes: Sequence[provider.Change]) -> tuple[list[str], list[str]]:
        done, unmade, unread = self.session.settle(lambda session: session.settings(REPO), changes)
        self.assertEqual(unread, [])
        return done, unmade

    def apply(self) -> tuple[list[str], list[str]]:
        """Applies every change, none failing; returns (their lines, a line per change made)."""
        changes = self.changes()
        done, unmade = self.settle(changes)
        self.assertEqual(unmade, [])
        return [change.line for change in changes], done

    def test_apply_creates_the_default_branch_rules_where_the_agent_limits_ruleset_alone_gives_a_pull_request_rule(
        self,
    ) -> None:
        self.host.settings(
            REPO, reported=["test"], rules=["non_fast_forward", "deletion"], protection=False
        )
        self.assertEqual(self.apply(), ([self.BRANCH_RULES], [self.BRANCH_RULES]))
        ((path, data),) = self.host.writes
        self.assertEqual(
            (path, data["name"], data["bypass_actors"]),
            (f"/repos/{REPO}/rulesets", "default branch rules", []),
        )
        del self.host.writes[:]
        self.assertEqual(self.differs(), [])

    def test_settings_names_nothing_for_a_repo_holding_the_default_branch_rules_and_the_agent_limits_ruleset_apply_creates(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"], limits=None, protection=False)
        self.apply()
        self.assertEqual(
            [data["name"] for _, data in self.host.writes], ["default branch rules", "agent limits"]
        )
        del self.host.writes[:]
        self.assertEqual(self.differs(), [])

    def test_apply_creates_the_agent_limits_ruleset_requiring_one_approval_of_the_last_push_too_and_dismissed_by_a_push_the_repository_admin_role_its_one_bypass_actor_and_then_nothing_differs(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"], limits=None)
        self.assertEqual(self.apply(), ([self.CREATE_LIMITS], [self.CREATE_LIMITS]))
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
        self.assertEqual(self.differs(), [])

    def test_apply_writes_require_extra_approval_for_unattributed_changes_false_in_the_approval_rule_and_in_the_default_branch_rules_pull_request_rule(
        self,
    ) -> None:
        self.differing(limits=None)
        self.apply()
        for name in ("agent limits", "default branch rules"):
            with self.subTest(ruleset=name):
                (parameters,) = [
                    rule["parameters"]
                    for rule in self.ruleset_write(name)["rules"]
                    if rule["type"] == "pull_request"
                ]
                self.assertIs(parameters["require_extra_approval_for_unattributed_changes"], False)

    def test_apply_turns_off_the_extra_approval_for_unattributed_changes_of_an_agent_limits_rulesets_pull_request_rule(
        self,
    ) -> None:
        self.host.settings(
            REPO,
            reported=["test"],
            approval=dict(hoststub.APPROVAL, require_extra_approval_for_unattributed_changes=True),
        )
        self.apply()
        ((path, data),) = self.host.writes
        self.assertEqual(data["rules"], [{"type": "pull_request", "parameters": hoststub.APPROVAL}])
        del self.host.writes[:]
        self.assertEqual(self.differs(), [])

    def test_apply_lists_the_agent_limits_ruleset_change_with_no_line_on_merging(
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
                self.assertEqual([found.line for found in self.changes()], [change])
                self.assertEqual(self.host.writes, [])

    def test_apply_gives_an_agent_limits_ruleset_holding_an_update_rule_alone_the_approval_rule_and_keeps_its_update_rule(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"], approval=None, limit_rules=["update"])
        change = f"{self.UPDATE} {self.APPROVES}, only admins bypassing it"
        self.assertEqual(self.apply(), ([change], [change]))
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
        self.assertEqual(self.differs(), [])

    def test_apply_brings_an_agent_limits_rulesets_pull_request_rule_to_the_approval_rule_keeping_a_higher_approval_count_and_its_other_parameters(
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
        _, done = self.apply()
        change = (
            f"{self.UPDATE} 2 approvals, of the last push too and dismissed by a new push, only admins "
            "bypassing it"
        )
        self.assertEqual(done[-1], change)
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
        self.assertEqual(self.differs(), [])

    def test_apply_gives_an_agent_limits_ruleset_bypassed_by_another_actor_the_repository_admin_role_alone(
        self,
    ) -> None:
        self.host.settings(
            REPO,
            reported=["test"],
            limits=[{"actor_id": 9, "actor_type": "Integration", "bypass_mode": "always"}],
        )
        _, done = self.apply()
        self.assertEqual(
            done[-1],
            f"{self.UPDATE} {self.APPROVES}, only admins bypassing it",
        )
        ((path, data),) = self.host.writes
        self.assertEqual(
            (path, data["bypass_actors"]), (f"/repos/{REPO}/rulesets/0", [hoststub.ADMIN_ROLE])
        )
        del self.host.writes[:]
        self.assertEqual(self.differs(), [])

    def test_apply_keeps_the_empty_bypass_list_of_an_agent_limits_ruleset_it_updates(
        self,
    ) -> None:
        self.host.settings(
            REPO, reported=["test"], limits=[], approval=None, limit_rules=["update"]
        )
        _, done = self.apply()
        self.assertEqual(
            done[-1],
            f"{self.UPDATE} {self.APPROVES}, its bypass list empty",
        )
        ((path, data),) = self.host.writes
        self.assertEqual((path, data["bypass_actors"]), (f"/repos/{REPO}/rulesets/0", []))
        del self.host.writes[:]
        self.assertEqual(self.differs(), [])

    def test_apply_keeps_an_agent_limits_bypass_list_holding_the_repository_admin_role_alone_in_another_bypass_mode(
        self,
    ) -> None:
        admins = dict(hoststub.ADMIN_ROLE, bypass_mode="pull_request")
        self.host.settings(
            REPO, reported=["test"], limits=[admins], approval=None, limit_rules=["update"]
        )
        change = f"{self.UPDATE} {self.APPROVES}, only admins bypassing it"
        self.assertEqual(self.apply(), ([change], [change]))
        ((path, data),) = self.host.writes
        self.assertEqual((path, data["bypass_actors"]), (f"/repos/{REPO}/rulesets/0", [admins]))
        del self.host.writes[:]
        self.assertEqual(self.differs(), [])

    def test_apply_creates_the_default_branch_rules_where_the_agent_limits_ruleset_alone_gives_them_and_then_nothing_differs(
        self,
    ) -> None:
        self.host.settings(
            REPO, reported=["test"], limit_rules=["non_fast_forward", "deletion"], protection=False
        )
        self.assertEqual(self.apply(), ([self.BRANCH_RULES], [self.BRANCH_RULES]))
        del self.host.writes[:]
        self.assertEqual(self.differs(), [])

    def test_apply_changes_nothing_of_a_limited_default_branch_whose_agent_limits_ruleset_holds_an_update_rule_too(
        self,
    ) -> None:
        self.host.settings(REPO, reported=["test"], limit_rules=["update"])
        self.host.status(REPO, SHA, "test", "success")
        self.assertEqual(self.apply(), ([], []))
        self.assertEqual(self.host.writes, [])

    def test_apply_changes_nothing_of_a_limited_default_branch_whose_agent_limits_ruleset_is_disabled_and_leaves_it_disabled(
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
        self.assertEqual(self.apply(), ([], []))
        self.assertEqual(self.host.writes, [])
        self.assertEqual(self.host.answers[f"/repos/{REPO}/rulesets/0"]["enforcement"], "disabled")

    def test_apply_leaves_the_default_branch_rules_bypass_list_empty(self) -> None:
        self.differing(limits=None)
        self.apply()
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
        self.assertEqual(self.differs(), [])

    def test_apply_updates_its_checks_ruleset_once_a_new_check_appears(self) -> None:
        self.differing()
        self.apply()
        self.host.check_run(REPO, SHA, "build")
        del self.host.writes[:]
        _, done = self.apply()
        self.assertEqual(
            done[-1],
            f"{REPO}'s main: update ruleset 3, "
            "required checks, to require the checks build, lint, test",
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
        self.assertEqual(self.differs(), [])

    def test_apply_empties_the_bypass_list_of_its_branch_rules_ruleset_and_keeps_its_rules(
        self,
    ) -> None:
        self.differing()
        self.apply()
        self.host.answers[f"/repos/{REPO}/rulesets/2"]["bypass_actors"] = [
            {"actor_type": "RepositoryRole", "bypass_mode": "always"}
        ]
        del self.host.writes[:]
        _, done = self.apply()
        self.assertEqual(
            done[-1],
            f"{REPO}'s main: update ruleset 2, default branch rules, to require {self.GIVES}",
        )
        ((path, data),) = self.host.writes
        self.assertEqual(
            (path, data["bypass_actors"], [rule["type"] for rule in data["rules"]]),
            (f"/repos/{REPO}/rulesets/2", [], ["pull_request", "non_fast_forward", "deletion"]),
        )
        del self.host.writes[:]
        self.assertEqual(self.differs(), [])

    def test_apply_enables_a_disabled_ruleset_of_the_kits_name_adds_the_default_branch_and_then_nothing_differs(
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
        planned, done = self.apply()
        self.assertIn(change, planned)
        self.assertEqual(done[-1], change)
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
        self.assertEqual(self.differs(), [])

    def test_apply_leaves_an_organization_ruleset_of_the_kits_name_alone_and_creates_the_repos_own(
        self,
    ) -> None:
        self.differing()
        self.host.org_ruleset(REPO, "required checks")
        _, done = self.apply()
        self.assertEqual(done[-1], self.CHECKS)
        self.assertEqual(
            [path for path, _ in self.host.writes],
            [f"/repos/{REPO}", f"/repos/{REPO}/rulesets", f"/repos/{REPO}/rulesets"],
        )
        del self.host.writes[:]
        self.assertEqual(self.differs(), [])

    def test_session_apply_reports_an_actions_approval_write_the_host_refuses_and_makes_the_changes_after_it(
        self,
    ) -> None:
        self.differing(actions_approve=True)
        self.host.refuse(WORKFLOW, 403)
        changes = self.changes()
        workflow = [change for change in changes if WORKFLOW in change.request[1]]
        self.assertEqual(len(workflow), 1)
        rest = [change for change in changes if change not in workflow]
        done, [refused] = self.settle(workflow + rest)
        self.assertIn(workflow[0].line, refused)
        self.assertIn("403", refused)
        self.assertEqual(
            done, [line.removeprefix("epc doctor: ok: applied: ") for line in self.APPLIED]
        )


class ShownChangeTest(unittest.TestCase):
    def test_a_ruleset_change_shows_what_the_ruleset_holds_and_whom_the_written_bypass_list_reaches(
        self,
    ) -> None:
        host = provider.GitHub()
        approval = {"type": "pull_request", "parameters": dict(host.PULL_REQUEST, **host.APPROVAL)}
        checks = {
            "type": "required_status_checks",
            "parameters": {"required_status_checks": [{"context": "lint"}]},
        }
        admins = [host.ADMIN_ROLE]
        for name, rules, bypass, existing, now, reach in (
            (
                host.AGENT_RULESET,
                [approval],
                admins,
                {"enforcement": "active", "rules": [], "bypass_actors": []},
                "active, with no rules",
                ", admins included",
            ),
            (
                host.CHECKS_RULESET,
                [checks],
                [],
                {
                    "enforcement": "disabled",
                    "rules": [{"type": "deletion"}, {"type": "pull_request"}],
                    "bypass_actors": admins,
                },
                "disabled, with deletion, pull request",
                ", but its admins",
            ),
        ):
            with self.subTest(name):
                wanted = host.ruleset(name, rules, bypass)
                [change] = host.ruleset_change(
                    REPO, "main", wanted, {name: dict(existing, id=7)}, "it"
                )
                self.assertEqual(change.now, now)
                self.assertEqual(change.reach, f"everyone who pushes to {REPO}'s main{reach}")

    def test_a_ruleset_whose_rules_are_unread_is_not_written(self) -> None:
        host = provider.GitHub()
        listed = {"id": 7, "name": host.AGENT_RULESET, "enforcement": "active"}
        wanted = host.approval_ruleset(1)
        named = {host.AGENT_RULESET: listed}
        self.assertEqual(host.ruleset_change(REPO, "main", wanted, named, "it"), [])


class BranchRulesetsTest(unittest.TestCase):
    def test_a_rule_lacking_its_id_beside_one_holding_it_gives_none(self) -> None:
        rules = [{"type": "deletion", "ruleset_id": 1}, {"type": "deletion"}]
        self.assertIsNone(provider.GitHub().branch_rulesets(rules))


if __name__ == "__main__":
    unittest.main()
