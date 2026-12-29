"""The limits that keep the agents' login from merging its own PRs, as epc doctor reads them."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest import mock

import hoststub
import test_epicycle
from hoststub import Json
from test_provider import REPO
from test_provider import SessionCase

from epicycle import agent
from epicycle import config
from epicycle import doctor
from epicycle import style

ORG = "owner"
AGENT = "octo-agent"
WEB = f"https://github.com/{REPO}"
RULES, ACCESS = f"{WEB}/settings/rules", f"{WEB}/settings/access"
APP_PAGE = "https://github.com/settings/apps/agents/permissions"
RULESET = f"/repos/{REPO}/rulesets/0"
BRANCH = f"/repos/{REPO}/rules/branches/main"
WORKFLOW = f"/repos/{REPO}/actions/permissions/workflow"
INSTALLATION = f"/repos/{REPO}/installation"
ROLE = f"/repos/{REPO}/collaborators/{AGENT}/permission"
TEAMS = f"/orgs/{ORG}/teams"
WRITE_ROLE = {"actor_type": "RepositoryRole", "actor_id": 4, "bypass_mode": "always"}
APP_ACTOR = {"actor_type": "Integration", "actor_id": 9, "bypass_mode": "always"}


class LimitsCase(SessionCase):
    """An organization's repo with the four limits in place, where agents write as the app."""

    def setUp(self) -> None:
        super().setUp()
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        self.kit = self.root / "main" / "consumer" / "epicycle.json"
        self.kit.parent.mkdir(parents=True)
        self.kit.write_text("{}")
        entry = {"remotes": {"origin": f"https://github.com/{REPO}.git"}}
        (self.root / "epicycle.json").write_text(json.dumps({"repos": {"consumer": entry}}))
        (self.root / "tools").mkdir()
        env = {
            **test_epicycle.ENV,
            **self.host.env(),
            "PATH": self.host.cli(self.root / "tools"),
        }
        patched = mock.patch.dict(os.environ, env, clear=True)
        patched.start()
        self.addCleanup(patched.stop)
        self.in_place()

    def in_place(self) -> None:
        self.host.repo(REPO)
        self.host.settings(REPO)
        self.host.organization(ORG)
        self.host.team(REPO, 1, "captains")
        self.host.team_approval(REPO, 1)
        self.host.app(installed=[REPO])
        os.environ.update(self.host.app_env())

    def as_account(self, role: str = "write") -> None:
        """Agents write as the machine account AGENT."""
        self.host.account(AGENT)
        self.host.permission(REPO, AGENT, role)
        os.environ.update(self.host.account_env(AGENT))

    def as_person(self) -> None:
        self.host.answers[f"/repos/{REPO}"]["owner"]["type"] = "User"

    def no_admin(self) -> None:
        self.host.answers[f"/repos/{REPO}"]["permissions"]["admin"] = False

    def no_team(self) -> None:
        self.host.answers[BRANCH] = [
            rule for rule in self.host.answers[BRANCH] if rule["ruleset_id"] == 0
        ]

    def found(self, account: str | None = None) -> list[style.Finding]:
        agent.ACCOUNT_USERS.clear()
        found = doctor.limits(config.load_workspace(self.root), account)
        written = [
            path for path, _ in self.host.writes if not path.endswith(("/access_tokens", "/gh"))
        ]
        self.assertEqual(written, [])
        return found

    def check(
        self, found: list[style.Finding], limit: str, *values: str, kind: str = style.FAILED
    ) -> None:
        """found is one line on the repo, holding each value."""
        self.assertEqual(
            [(line.kind, line.limit, line.repo) for line in found],
            [(kind, limit, "consumer")],
            found,
        )
        for value in values:
            self.assertIn(value, found[0].text)


class LimitsTest(LimitsCase):
    def test_the_four_limits_in_place_give_no_line_in_few_requests(self) -> None:
        # One of the requests reads the team's ruleset, which can be that of the approval.
        for name, arrange, count in (
            ("the app", lambda: None, 6),
            ("an account", self.as_account, 8),
        ):
            with self.subTest(name):
                arrange()
                self.host.requests.clear()
                self.assertEqual(self.found(), [])
                self.assertEqual(len(self.host.requests), count, self.host.requests)

    def test_each_limit_alone_missing_gives_its_line_and_asks_who_can_set_it(self) -> None:
        def no_approval() -> None:
            self.host.answers[BRANCH].pop(0)

        def permission() -> None:
            self.host.installations[ORG]["permissions"]["administration"] = "write"

        def actions() -> None:
            self.host.answers[WORKFLOW]["can_approve_pull_request_reviews"] = True

        for arrange, values in (
            (no_approval, ("main", RULES)),
            (lambda: self.as_account("admin"), (AGENT, "admin", ACCESS)),
            (permission, ("administration", APP_PAGE)),
            (actions, ("GitHub Actions", f"{WEB}/settings/actions")),
            (self.no_team, ("a team", RULES)),
        ):
            for admin in (True, False):
                if arrange is actions and not admin:
                    continue
                with self.subTest(values, admin=admin):
                    self.in_place()
                    arrange()
                    if not admin:
                        self.no_admin()
                    found = [line for line in self.found() if line.kind == style.FAILED]
                    self.check(found, style.MISSING, *values)
                    self.assertIs(found[0].admin, admin)
                    # Only the app's owner can change its permissions.
                    asks = not admin and arrange is not permission
                    self.assertEqual("ask an admin of" in found[0].text, asks)

    def test_the_approval_counts_by_its_rule_and_by_who_can_bypass_its_ruleset(self) -> None:
        extra = {"require_extra_approval_for_unattributed_changes": True}
        for name, parameters, bypass, holds in (
            ("two approvals", {"required_approving_review_count": 2}, [], True),
            ("a stricter rule", extra, [hoststub.ADMIN_ROLE], True),
            ("owners bypass", {}, [{"actor_type": "OrganizationAdmin"}], True),
            ("without the last push", {"require_last_push_approval": False}, [], False),
            ("without dismissal", {"dismiss_stale_reviews_on_push": False}, [], False),
            ("no approval", {"required_approving_review_count": 0}, [], False),
            ("the write role bypasses", {}, [hoststub.ADMIN_ROLE, WRITE_ROLE], False),
            ("an app bypasses", {}, [APP_ACTOR], False),
        ):
            with self.subTest(name):
                approval = {**hoststub.APPROVAL, **parameters}
                self.host.settings(REPO, limits=bypass, approval=approval)
                self.host.team_approval(REPO, 1)
                found = self.found()
                if holds:
                    self.assertEqual(found, [])
                else:
                    self.check(found, style.MISSING, RULES)

    def test_one_ruleset_of_any_name_or_of_the_organization_is_enough(self) -> None:
        self.host.settings(REPO, limits=[APP_ACTOR])
        self.host.team_approval(REPO, 1)
        self.host.org_ruleset(REPO, "review gate")
        rule = {"type": "pull_request", "parameters": hoststub.APPROVAL, "ruleset_id": 8}
        self.host.answers[BRANCH].append(rule)
        self.assertEqual(self.found(), [])

    def test_without_the_bypass_list_the_agents_own_token_reads_whether_they_can_bypass(
        self,
    ) -> None:
        self.no_admin()
        for login, arrange in (("the app", lambda: None), ("an account", self.as_account)):
            arrange()
            for bypass in ("never", "always", "pull_requests_only", "exempt"):
                with self.subTest(login, bypass=bypass):
                    self.host.agents_bypass = bypass
                    failed = [line for line in self.found() if line.kind == style.FAILED]
                    # Both rulesets, that of the approval and that of the team, are bypassed.
                    self.assertEqual(
                        [line.limit for line in failed],
                        [] if bypass == "never" else [style.MISSING] * 2,
                    )

    def test_a_failed_read_fails_with_its_reason_and_the_actions_setting_only_for_an_admin(
        self,
    ) -> None:
        for path in (
            INSTALLATION,  # first, as the agents' login is the app until as_account
            f"/repos/{REPO}",
            BRANCH,
            RULESET,
            WORKFLOW,
            ROLE,
            TEAMS,
            f"{TEAMS}/captains/members",
        ):
            for admin in (True, False):
                if path == INSTALLATION and not admin:
                    continue  # the agents' token, which reads the rules there, fails too
                for reason in ("the reason", "Upgrade to GitHub Enterprise", "malformed answer"):
                    if path == BRANCH and reason.startswith("Upgrade"):
                        continue  # the plan has no rulesets
                    with self.subTest(path, admin=admin, reason=reason):
                        self.in_place()
                        if path != INSTALLATION:
                            self.as_account()
                        if not admin:
                            self.no_admin()
                        if reason == "malformed answer":
                            self.host.answers[path] = ["x"]
                        else:
                            self.host.deny(path, 403, reason)
                        found = self.found()
                        self.host.deny(path, None)
                        failed = [line for line in found if line.kind == style.FAILED]
                        notes = [line for line in found if line.kind == style.NOTE]
                        if admin or path != WORKFLOW:
                            self.check(failed, style.UNREAD, reason)
                        if not admin and path != f"/repos/{REPO}":
                            asked = ("GitHub Actions", "ask an admin", "`epc doctor`")
                            self.check(notes, style.UNREAD, *asked, kind=style.NOTE)
                        else:
                            self.assertEqual(notes, [])

    def test_an_installation_whose_account_has_no_login_is_unread(self) -> None:
        self.no_team()
        self.host.installations[ORG]["permissions"]["administration"] = "write"
        self.host.installations[ORG]["account"] = {"slug": "enterprise", "id": 1}
        failed = [line for line in self.found() if "permissions" in line.text]
        self.check(failed, style.UNREAD, "malformed answer", f"{WEB}/settings/installations")

    def test_a_ruleset_that_cannot_be_read_leaves_the_limit_to_the_others(self) -> None:
        self.as_account()
        self.host.org_ruleset(REPO, "review gate")
        rule = {"type": "pull_request", "parameters": hoststub.APPROVAL, "ruleset_id": 8}
        self.host.answers[BRANCH].append(rule)
        read = self.host.answers[RULESET]
        self.host.answers[RULESET] = ["x"]
        self.assertEqual(self.found(), [])
        self.host.gh_users.clear()
        self.host.deny(f"/repos/{REPO}/rulesets/8", 500, "the reason")
        self.no_admin()
        hidden = {name: value for name, value in read.items() if name != "bypass_actors"}
        for name, refusal in (("hidden", None), ("a proxy", "is not enabled for this session")):
            with self.subTest(name):
                self.host.answers[RULESET] = hidden
                self.host.deny(RULESET, 403 if refusal else None, refusal or "")
                failed = [line for line in self.found() if line.kind == style.FAILED]
                self.check(failed, style.UNREAD, "the reason", RULES)

    def test_an_account_has_write_or_a_lesser_role_of_githubs_own(self) -> None:
        self.as_account()
        for role, base, holds in (
            ("admin", "admin", False),
            ("maintain", "write", False),
            ("release-manager", "write", False),
            ("auditor", "read", False),
            ("write", "write", True),
            ("triage", "read", True),
            ("read", "read", True),
            ("", "none", True),
        ):
            with self.subTest(role):
                self.host.answers[ROLE] = {"permission": base, "role_name": role}
                found = self.found()
                if holds:
                    self.assertEqual(found, [])
                else:
                    self.check(found, style.MISSING, AGENT, role, ACCESS, f"orgs/{ORG}/people")

    def test_a_permission_of_the_installation_counts_until_it_is_gone(self) -> None:
        held = self.host.installations[ORG]["permissions"]
        for name in ("administration", "organization_administration", "members"):
            with self.subTest(name):
                held[name] = "write"
                self.check(self.found(), style.MISSING, name, APP_PAGE)
                self.host.deny("/app", 503)
                page = f"{WEB}/settings/installations"
                self.check(self.found(), style.MISSING, name, page)
                self.host.deny("/app", None)
                held[name] = "read"
                self.assertEqual(self.found(), [])

    def test_a_login_without_write_access_needs_no_team(self) -> None:
        self.no_team()
        self.host.app(installed=())
        self.assertEqual(self.found(), [])
        self.as_account("read")
        self.assertEqual(self.found(), [])

    def test_the_team_has_no_account_of_agents_and_only_admins_bypass_its_ruleset(self) -> None:
        self.as_account()
        self.host.join_team(ORG, "captains", "Octo-Agent")
        page = f"https://github.com/orgs/{ORG}/teams/captains"
        self.check(self.found(), style.MISSING, AGENT, page)
        entries: tuple[tuple[str, Json], ...] = (
            ("others bypass", {"bypass": [WRITE_ROLE]}),
            ("some files", {"patterns": ["docs/*"]}),
            ("no approval", {"approvals": 0}),
        )
        for name, entry in entries:
            with self.subTest(name):
                self.in_place()
                self.as_account()
                self.no_team()
                self.host.team_approval(REPO, 1, **entry)
                self.check(self.found(), style.MISSING, "a team", RULES)

    def test_a_persons_repo_asks_no_team_and_takes_one_login_that_can_write(self) -> None:
        self.no_team()
        self.as_person()
        self.host.permission(REPO, AGENT, "read")
        self.assertEqual([line.kind for line in self.found(AGENT)], [style.NOTE])
        self.host.permission(REPO, AGENT, "write")
        self.assertEqual(self.found(), [])
        self.check(self.found(AGENT), style.MISSING, "app", AGENT, ACCESS)

    def test_an_account_given_that_can_write_to_no_repo_is_named(self) -> None:
        self.host.permission(REPO, AGENT, "read")
        [note] = self.found(AGENT)
        self.assertEqual((note.kind, note.repo, note.limit), (style.NOTE, None, None))
        self.assertIn(AGENT, note.text)

    def test_a_login_of_no_user_is_unread_with_githubs_reason(self) -> None:
        self.as_account()
        self.host.deny(ROLE, 404, f"{AGENT} is not a user")
        self.check(self.found(), style.UNREAD, f"{AGENT} is not a user", ACCESS)

    def test_without_the_bypass_list_and_a_token_of_agents_only_an_admins_run_fails(self) -> None:
        self.as_account()
        self.host.gh_users.clear()
        for ruleset in (0, 7):
            del self.host.answers[f"/repos/{REPO}/rulesets/{ruleset}"]["bypass_actors"]
        self.assertEqual({line.kind for line in self.found()}, {style.FAILED})
        self.no_admin()
        found = self.found()
        self.assertEqual({line.kind for line in found}, {style.NOTE})
        self.assertEqual(len(found), 3)

    def test_a_cloud_session_leaves_the_team_to_the_users_machine(self) -> None:
        self.as_account()
        os.environ.update(self.host.cloud_env("cse_first"))
        note = "ask the user to run `epc doctor` on their machine"
        self.check(self.found(), style.UNREAD, note, kind=style.NOTE)

    def test_a_plan_without_rulesets_gives_one_note_and_no_further_read(self) -> None:
        self.host.deny(BRANCH, 403, "Upgrade to GitHub Pro or make this repository public.")
        self.host.requests.clear()
        self.check(self.found(), style.MISSING, "plan", "the guard", kind=style.NOTE)
        self.assertEqual(len(self.host.requests), 2)

    def test_no_limit_is_read_of_a_fork_without_the_kit_or_without_a_login(self) -> None:
        def broken() -> None:
            folder = Path(os.environ["XDG_CONFIG_HOME"]) / "epicycle"
            (folder / "agent.json").write_text("{")

        arranged: tuple[tuple[str, Callable[[], object]], ...] = (
            ("a fork", lambda: self.host.answers[f"/repos/{REPO}"].update(fork=True)),
            ("no epicycle.json", self.kit.unlink),
            ("no login", lambda: os.environ.update(self.host.env())),
            ("a login whose config fails", broken),
        )
        for name, arrange in arranged:
            with self.subTest(name):
                self.in_place()
                self.kit.write_text("{}")
                arrange()
                self.assertEqual(self.found(), [])
                self.assertNotIn(BRANCH, self.host.requests)

    def test_a_repo_is_unread_where_the_user_has_no_login(self) -> None:
        del os.environ["GH_TOKEN"]
        self.check(self.found(), style.UNREAD, REPO, "`gh auth login`")


class RemarksTest(LimitsCase):
    def test_secrets_that_the_host_does_not_show_give_no_line(self) -> None:
        self.host.secret(REPO, "TOKEN")
        self.host.environment(REPO, "release", [("v*", "tag")])
        self.host.secret(REPO, "DEPLOY", "release")
        environments = f"/repos/{REPO}/environments"
        workspace = config.load_workspace(self.root)
        self.assertEqual(len(doctor.remarks(workspace, "consumer", {})), 1)
        self.host.deny(f"/repos/{REPO}/actions/secrets", 403)
        for path in (
            environments,
            f"{environments}/release/secrets",
            f"{environments}/release/deployment-branch-policies",
        ):
            with self.subTest(path):
                self.host.deny(path, 403)
                self.assertEqual(doctor.remarks(workspace, "consumer", {}), [])
                self.host.deny(path, None)
        with self.subTest("a malformed answer"):
            self.host.answers[environments] = {"environments": [{"id": 1}]}
            self.assertEqual(doctor.remarks(workspace, "consumer", {}), [])


if __name__ == "__main__":
    unittest.main()
