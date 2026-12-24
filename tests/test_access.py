"""epc doctor's checks of the agents' accounts, the team and the organization."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from typing import Any

import hoststub
import test_epicycle
from test_settings import REPO
from test_settings import HostCase
from test_settings import SessionCase

from epicycle import agent
from epicycle import config
from epicycle import provider

ORG = "owner"
APP = "agents[bot]"
AGENT = "octo-agent"
RULES = f"https://github.com/{REPO}/settings/rules"
ACCESS = f"https://github.com/{REPO}/settings/access"


def setUpModule() -> None:
    test_epicycle.setUpModule()


def tearDownModule() -> None:
    test_epicycle.tearDownModule()


class AccessCase(SessionCase):
    """An organization's repo with the account AGENT on it and a team of persons, numbered 1."""

    def setUp(self) -> None:
        super().setUp()
        self.host.organization(ORG)
        self.host.member(ORG, AGENT)
        self.host.permission(REPO, AGENT, "write")
        self.host.team(REPO, 1, "captains")
        self.host.answers[f"/repos/{REPO}/rules/branches/main"] = []

    def lines(self, accounts: tuple[str, ...] = (AGENT,), app: str | None = None) -> list[str]:
        session = provider.Session(provider.GitHub(), "token")
        found = session.access(REPO, session.repo(REPO), accounts, app)
        self.assertEqual(self.host.writes, [])
        return [
            *found.differs,
            *session.host.team_lines(found.faults),
            *(f"unread {name}: {why}" for name, why in found.unread),
        ]


class TeamApprovalTest(AccessCase):
    NO_TEAM = (
        f"{REPO}'s main asks no team's approval of every file; require one approval of a team for "
        f"the pattern * by a ruleset that only admins bypass, {RULES}"
    )

    def test_an_organizations_repo_an_agent_account_can_write_to_asks_a_team_approval(
        self,
    ) -> None:
        self.assertEqual(self.lines(accounts=(), app=APP), [self.NO_TEAM])
        self.assertEqual(self.lines(), [self.NO_TEAM])
        self.host.permission(REPO, AGENT, "read")
        self.assertEqual(
            self.lines(),
            [f"{REPO} gives the agent account {AGENT} the role read; give it Write in {ACCESS}"],
        )

    def test_an_entry_counts_for_every_file_with_an_approval_in_a_ruleset_only_admins_bypass(
        self,
    ) -> None:
        other_role = {"actor_type": "RepositoryRole", "actor_id": 4, "bypass_mode": "always"}
        org_admin = {"actor_type": "OrganizationAdmin", "bypass_mode": "always"}
        sound = {"team": 1}
        cases: tuple[tuple[str, list[dict[str, Any]], list[str]], ...] = (
            ("sound", [sound], []),
            ("empty bypass list", [{"team": 1, "bypass": ()}], []),
            ("organization admins bypass", [{"team": 1, "bypass": (org_admin,)}], []),
            ("another pattern", [{"team": 1, "patterns": ("*", "docs/*")}], [self.NO_TEAM]),
            ("no approval", [{"team": 1, "approvals": 0}], [self.NO_TEAM]),
            ("another role bypasses", [{"team": 1, "bypass": (other_role,)}], [self.NO_TEAM]),
            ("one of two sound", [{"team": 9, "ruleset": 8}, sound], []),
            (
                "bypass list left out",
                [{"team": 1, "bypass": None}],
                [f"unread team approval: {provider.GitHub.ADMIN_READ}"],
            ),
        )
        for name, entries, lines in cases:
            with self.subTest(name):
                self.host.answers[f"/repos/{REPO}/rules/branches/main"] = []
                for entry in entries:
                    self.host.team_approval(REPO, **entry)
                self.assertEqual(self.lines(), lines)

    def test_a_team_that_cannot_approve_for_a_person_gives_a_line(self) -> None:
        self.host.team_approval(REPO, 1)
        ruleset = f"{RULES}/7"
        team = f"{REPO}'s main asks the approval of the team captains"
        members = "https://github.com/orgs/owner/teams/captains"
        for name, change, line in (
            (
                "read",
                lambda: self.host.team(REPO, 1, "captains", role="read"),
                f"{team}, which has the role read; give it Write in {ACCESS}",
            ),
            (
                "an agent",
                lambda: self.host.team(REPO, 1, "captains", members=("carol", "Octo-Agent")),
                f"{team}, which holds the agent account Octo-Agent; remove it at {members}",
            ),
            (
                "empty",
                lambda: self.host.team(REPO, 1, "captains", members=()),
                f"{team}, which holds no person; add one at {members}",
            ),
            (
                "not found",
                lambda: None,
                f"{REPO}'s main asks the approval of team 1, which is not among owner's teams you "
                f"see, as a deleted or hidden one; name a team of persons in {ruleset}",
            ),
        ):
            with self.subTest(name):
                self.host.answers[f"/orgs/{ORG}/teams"] = []
                change()
                self.assertEqual(self.lines(), [line])

    def test_a_team_and_its_members_are_found_past_the_first_page(self) -> None:
        self.host.team_approval(REPO, 1)
        self.host.team(
            REPO, 1, "captains", members=(*(f"person{n}" for n in range(100)), "octo-agent")
        )
        teams = self.host.answers[f"/orgs/{ORG}/teams"]
        teams[:0] = [{"id": 100 + n, "slug": f"other{n}", "name": "other"} for n in range(100)]
        self.assertEqual(
            self.lines(),
            [
                f"{REPO}'s main asks the approval of the team captains, which holds the agent "
                f"account {AGENT}; remove it at https://github.com/orgs/owner/teams/captains"
            ],
        )


class UnreadTest(AccessCase):
    def refused(self, path: str, found: list[str], setting: str) -> None:
        """found is one unread line of setting, its reason naming the refused path."""
        self.assertEqual(len(found), 1, found)
        self.assertTrue(found[0].startswith(f"unread {setting}: "), found)
        self.assertIn(path, found[0])
        self.assertIn("403", found[0])

    def test_a_refused_read_of_the_team_is_unread(self) -> None:
        self.host.team_approval(REPO, 1)
        teams = f"/orgs/{ORG}/teams"
        for name, path in (
            ("teams", teams),
            ("members", f"{teams}/captains/members"),
            ("role on the repo", f"{teams}/captains/repos/{REPO}"),
        ):
            with self.subTest(name):
                self.host.deny(path, 403)
                self.refused(path, self.lines(), "team approval")
                self.host.deny(path, None)

    def test_an_account_whose_role_is_refused_is_unread_and_still_asks_a_team_approval(
        self,
    ) -> None:
        path = f"/repos/{REPO}/collaborators/{AGENT}/permission"
        self.host.deny(path, 403)
        found = self.lines()
        self.assertEqual(found[:1], [TeamApprovalTest.NO_TEAM])
        self.refused(path, found[1:], f"{AGENT}'s role")

    def test_a_refused_read_of_the_organization_is_unread(self) -> None:
        for name, path, setting in (
            (
                "membership",
                f"/orgs/{ORG}/memberships/{AGENT}",
                "agent accounts' membership",
            ),
            ("organization", f"/orgs/{ORG}", "base permission, repository creation"),
        ):
            with self.subTest(name):
                self.host.deny(path, 403)
                found = provider.Session(provider.GitHub(), "token").organization_access(
                    ORG, [AGENT]
                )
                self.assertEqual(found.differs, ())
                self.refused(path, [f"unread {what}: {why}" for what, why in found.unread], setting)
                self.host.deny(path, None)


class AccountTest(AccessCase):
    def test_a_named_account_has_the_role_write(self) -> None:
        self.host.team_approval(REPO, 1)
        for role in ("admin", "read"):
            with self.subTest(role=role):
                self.host.permission(REPO, AGENT, role)
                self.assertEqual(
                    self.lines(),
                    [
                        f"{REPO} gives the agent account {AGENT} the role {role}; "
                        f"give it Write in {ACCESS}"
                    ],
                )
        self.host.deny(
            f"/repos/{REPO}/collaborators/{AGENT}/permission", 404, f"{AGENT} is not a user"
        )
        self.assertEqual(
            self.lines(),
            [
                f"{REPO}'s accounts holds {AGENT}, which is no GitHub user; correct it in epicycle.json"
            ],
        )

    def test_a_custom_role_based_on_maintain_counts_as_maintain(self) -> None:
        self.host.team_approval(REPO, 1)
        self.host.answers[f"/repos/{REPO}/collaborators/{AGENT}/permission"] = {
            "permission": "write",
            "role_name": "release-manager",
            "user": {"permissions": {"admin": False, "maintain": True, "push": True}},
        }
        self.assertEqual(
            self.lines(),
            [
                f"{REPO} gives the agent account {AGENT} the role maintain; give it Write in {ACCESS}"
            ],
        )

    def test_a_named_account_that_owns_the_organization_is_named_with_the_people_page(
        self,
    ) -> None:
        self.host.member(ORG, AGENT, "admin")
        self.host.permission(REPO, AGENT, "admin")
        self.host.team_approval(REPO, 1)
        session = provider.Session(provider.GitHub(), "token")
        self.assertEqual(self.lines(), [])
        self.assertEqual(
            session.organization_access(ORG, [AGENT]).differs,
            (
                f"{ORG} counts the agent account {AGENT} as an owner; make it a member at "
                f"https://github.com/orgs/{ORG}/people",
            ),
        )

    def test_an_organizations_answer_without_the_base_permission_is_unread(self) -> None:
        self.host.organization(ORG, default_repository_permission=None)
        self.host.member(ORG, AGENT)
        found = provider.Session(provider.GitHub(), "token").organization_access(ORG, [AGENT])
        self.assertEqual(found.differs, ())
        self.assertEqual(found.unread, (("base permission", provider.GitHub.OWNER_READ),))

    def test_an_organizations_answer_without_the_internal_field_alone_has_no_internal_repos(
        self,
    ) -> None:
        public, private, internal = (
            f"members_can_create_{kind}_repositories" for kind in ("public", "private", "internal")
        )
        for missing, unread in (
            ((internal,), []),
            ((public,), ["public"]),
            ((private,), ["private"]),
            ((public, internal), ["public", "internal"]),
            ((public, private, internal), ["public", "private", "internal"]),
        ):
            with self.subTest(missing=missing):
                self.host.organization(ORG, **dict.fromkeys(missing))
                found = provider.Session(provider.GitHub(), "token").organization_access(
                    ORG, [AGENT]
                )
                self.assertEqual(found.differs, ())
                self.assertEqual(
                    [name for name, _ in found.unread],
                    [f"{kind} repository creation" for kind in unread],
                )


class AccountsFieldTest(unittest.TestCase):
    def test_accounts_that_is_no_list_of_logins_is_refused_with_its_form(self) -> None:
        for value, refused in (
            ([AGENT, "Octo_Agent2"], False),
            ([], False),
            (AGENT, True),
            ([1], True),
            (["agents[bot]"], True),
            (["a/b"], True),
            (None, True),
        ):
            with self.subTest(value=value):
                expected = [f"accounts must be a list of GitHub logins: {config.ACCOUNTS_SHAPE}"]
                self.assertEqual(config.problems({"accounts": value}), expected if refused else [])


class AppPermissionsTest(unittest.TestCase):
    def test_a_lacked_and_an_extra_permission_are_each_worded_apart(self) -> None:
        lacking = {k: v for k, v in agent.PERMISSIONS.items() if k != "checks"}
        for asked, words in (
            (lacking, "does not ask for checks: read"),
            (
                {**lacking, "administration": "write"},
                "asks for administration: write; does not ask for checks: read",
            ),
        ):
            with self.subTest(words):
                [(_, line)] = agent.permission_lines("agents", {"permissions": asked}, "PAGE")
                self.assertIn(f" agents {words}; ", line)
                self.assertTrue(line.endswith(" PAGE"), line)


class DoctorAccessTest(HostCase):
    def setUp(self) -> None:
        super().setUp()
        self.host.settings(REPO, reported=["test"])
        self.host.status(REPO, "f" * 40, "test", "success")
        self.primary = self.ws / "main" / "consumer"

    def app(self, **answers: object) -> None:
        folder = Path(self.env["XDG_CONFIG_HOME"]) / "epicycle"
        folder.mkdir(mode=0o700, exist_ok=True)
        key = folder / "agents.pem"
        key.write_text(hoststub.app_key())
        key.chmod(0o600)
        (folder / "agent.json").write_text(json.dumps({"app": 1, "key": str(key)}))
        self.host.app(installed=[REPO])

    def organization(self, **fields: object) -> None:
        self.host.organization(ORG, **fields)
        self.host.member(ORG, AGENT)
        self.host.permission(REPO, AGENT, "write")
        self.host.team(REPO, 1, "release-captains")
        self.host.team_approval(REPO, 1)

    def second_repo(self) -> None:
        """Adds the repo other to the workspace; both repos list AGENT."""
        other = self.ws / "main" / "other"
        test_epicycle.copy_tree(self.primary, other)
        workspace = json.loads((self.ws / "epicycle.json").read_text())
        workspace["repos"]["other"] = {"remotes": {"origin": f"https://github.com/{ORG}/other"}}
        (self.ws / "epicycle.json").write_text(json.dumps(workspace))
        self.harness(self.primary)
        self.host.repo(f"{ORG}/other")
        self.host.permission(f"{ORG}/other", AGENT, "write")
        for path in (self.primary, other):
            self.edit_config(path, accounts=[AGENT])

    def found(self) -> list[str]:
        """doctor's lines naming the organization, the app or one of its repos."""
        run = self.epc(self.ws, "doctor")
        self.assertEqual(self.host.writes, [])
        self.assertEqual(run.stderr, "")
        return [
            line
            for line in run.stdout.splitlines()
            if (ORG in line or "agents' app" in line) and "no agents' app" not in line
        ]

    def test_epc_doctor_prints_no_line_where_every_setting_is_right(self) -> None:
        self.app()
        self.organization()
        self.edit_config(self.primary, accounts=["Octo-Agent"])
        self.host.permission(REPO, "Octo-Agent", "write")
        self.host.member(ORG, "Octo-Agent")
        self.assertEqual(self.found(), [])

    def test_epc_doctor_names_an_organizations_settings_once_for_its_repos_and_only_for_a_member(
        self,
    ) -> None:
        self.second_repo()
        self.organization(
            default_repository_permission="admin", members_can_create_private_repositories=True
        )
        page = f"https://github.com/organizations/{ORG}/settings/member_privileges"
        lines = [
            f"epc doctor: needs user: {ORG} gives its members the base permission admin; "
            f"set Write or less in {page}",
            f"epc doctor: needs user: {ORG} lets its members create private repos; allow none in {page}",
        ]
        self.assertEqual([line for line in self.found() if page in line], lines)
        del self.host.answers[f"/orgs/{ORG}/memberships/{AGENT}"]
        self.assertEqual([line for line in self.found() if page in line], [])

    def test_epc_doctor_names_a_teams_own_fault_once_and_its_role_for_each_repo(self) -> None:
        self.second_repo()
        self.organization()
        other = f"{ORG}/other"
        self.host.team_approval(other, 1)
        for repo in (REPO, other):
            self.host.team(repo, 1, "release-captains", members=(), role="read")
        # team() adds the team to the organization at each call.
        del self.host.answers[f"/orgs/{ORG}/teams"][1:]
        lines = self.found()
        team = "the approval of the team release-captains"
        self.assertEqual(
            [line for line in lines if "holds no person" in line],
            [
                f"epc doctor: needs user: {REPO}'s main and {other}'s main ask {team}, which holds "
                f"no person; add one at https://github.com/orgs/{ORG}/teams/release-captains"
            ],
        )
        self.assertEqual(len([line for line in lines if "has the role read" in line]), 2, lines)

    def test_epc_doctor_names_a_second_agent_account_on_a_persons_repo_with_both_ways_out(
        self,
    ) -> None:
        self.host.permission(REPO, AGENT, "write")
        self.edit_config(self.primary, accounts=[AGENT])
        self.assertEqual(self.found(), [])
        self.app()
        self.assertEqual(
            self.found(),
            [
                f"epc doctor: needs user: main/consumer: {REPO} is a person's repo with 2 agent "
                f"accounts, {APP}, {AGENT}; it takes one: move it to an organization, or take a "
                f"listed account's access away in Settings > Collaborators, {ACCESS}, and remove "
                "it from accounts"
            ],
        )
        self.host.answers[f"/repos/{REPO}"]["fork"] = True
        self.assertEqual(self.found(), [])
        self.host.answers[f"/repos/{REPO}"]["fork"] = False
        self.edit_config(self.primary, accounts=[])
        self.assertEqual(self.found(), [])

    def test_epc_doctor_names_the_apps_and_an_installations_permissions_each_with_its_page(
        self,
    ) -> None:
        self.app()
        self.host.answers["/app"]["permissions"]["administration"] = "write"
        del self.host.installations[ORG]["permissions"]["checks"]
        self.assertEqual(
            self.found(),
            [
                "epc doctor: needs user: the agents' app agents asks for administration: write; give it "
                "the permissions epc asks for at https://github.com/settings/apps/agents/permissions",
                "epc doctor: needs user: the agents' app agents's installation on owner lacks "
                "checks: read, which the app asks for; accept it at "
                "https://github.com/settings/installations/100",
            ],
        )


if __name__ == "__main__":
    unittest.main()
