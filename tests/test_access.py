"""epc doctor's checks of the agents' accounts, the team and the organization."""

from __future__ import annotations

import dataclasses
import json
import subprocess
import unittest
from pathlib import Path
from typing import Any

import hoststub
import test_epicycle
from test_epicycle import EPC
from test_settings import REPO
from test_settings import HostCase
from test_settings import SessionCase
from test_settings import on_terminal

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
                [step] = found.steps
                self.assertNotIn("403", step)
                self.assertIn("Write or less", step)
                self.assertIn(f"https://github.com/organizations/{ORG}/settings/", step)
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


class ChangeTest(AccessCase):
    def changes(self) -> list[str]:
        session = provider.Session(provider.GitHub(), "token")
        found = session.access(REPO, session.repo(REPO), [AGENT], None)
        removals = session.host.team_changes(found.faults)
        return [change.line for change in [*found.changes, *removals]]

    def test_a_role_below_write_and_each_role_on_a_persons_repo_stay(self) -> None:
        self.host.team_approval(REPO, 1)
        for role in ("write", "triage", "read", "none"):
            with self.subTest(role=role):
                self.host.permission(REPO, AGENT, role)
                self.assertEqual(self.changes(), [])
        self.host.answers[f"/repos/{REPO}"]["owner"]["type"] = "User"
        for role in ("admin", "maintain"):
            with self.subTest(person=role):
                self.host.permission(REPO, AGENT, role)
                self.assertEqual(self.changes(), [])

    def test_a_teams_role_stays_while_the_team_may_hold_an_agent_account(self) -> None:
        self.host.team_approval(REPO, 1)
        raised = f"{REPO}: give the team captains the role Write"
        removed = f"{ORG}: remove the agent account {AGENT} from the team captains"
        self.host.team(REPO, 1, "captains", role=None)
        self.assertEqual(self.changes(), [raised])
        self.host.answers[f"/orgs/{ORG}/teams"] = []
        self.host.team(REPO, 1, "captains", members=("carol", AGENT), role="read")
        self.assertEqual(self.changes(), [removed])
        self.host.deny(f"/orgs/{ORG}/teams/captains/members", 403)
        self.assertEqual(self.changes(), [])

    def test_an_account_leaves_a_team_of_two_repos_by_one_change(self) -> None:
        fault = provider.TeamFault(ORG, "captains", "captains", f"{REPO}'s main", (AGENT,))
        other = dataclasses.replace(fault, asked=f"{ORG}/other's main")
        self.assertEqual(len(provider.GitHub().team_changes([fault, other])), 1)


class SettleTest(AccessCase):
    def test_a_change_is_not_made_once_what_the_question_named_no_longer_holds(self) -> None:
        self.host.team_approval(REPO, 1)
        self.host.permission(REPO, AGENT, "admin")
        self.host.answers[f"/orgs/{ORG}/teams"] = []
        self.host.team(REPO, 1, "captains", members=("carol", AGENT), role="read")
        session = provider.Session(provider.GitHub(), "token")
        found = session.access(REPO, session.repo(REPO), [AGENT], None)
        [removal] = session.host.team_changes(found.faults)
        [role] = found.changes
        self.host.member(ORG, AGENT, "admin")
        anew = provider.Session(provider.GitHub(), "token")
        [owner] = anew.organization_access(ORG, [AGENT]).changes
        self.host.answers[f"/orgs/{ORG}/teams"] = []
        self.host.team(REPO, 1, "captains", role="read")
        session = provider.Session(provider.GitHub(), "token")
        [raised] = session.access(REPO, session.repo(REPO), [], APP).changes
        membership = f"/orgs/{ORG}/teams/captains/memberships/{AGENT}"
        for name, change, between in (
            (
                "owner gone",
                owner,
                lambda: self.host.answers.pop(f"/orgs/{ORG}/memberships/{AGENT}"),
            ),
            ("role lowered", role, lambda: self.host.permission(REPO, AGENT, "none")),
            ("left the team", removal, lambda: self.host.answers.pop(membership)),
            (
                "team raised",
                raised,
                lambda: self.host.team_role(
                    REPO, f"/orgs/{ORG}/teams/captains/repos/{REPO}", "admin"
                ),
            ),
        ):
            with self.subTest(name):
                between()
                step = session.settle(change)
                assert step is not None
                self.assertIn("changed since it was read", step)
                self.assertEqual(self.host.writes, [])

    def test_a_team_that_took_an_agent_account_in_keeps_its_role(self) -> None:
        self.host.team_approval(REPO, 1)
        self.host.answers[f"/orgs/{ORG}/teams"] = []
        self.host.team(REPO, 1, "captains", role="read")
        session = provider.Session(provider.GitHub(), "token")
        [raised] = session.access(REPO, session.repo(REPO), [AGENT], None).changes
        self.host.answers[f"/orgs/{ORG}/teams/captains/members"].append({"login": AGENT})
        self.assertIsNotNone(session.settle(raised))
        self.assertEqual(self.host.writes, [])


class TeamRulesetTest(AccessCase):
    def test_a_teams_entry_is_added_beside_everything_the_ruleset_holds(self) -> None:
        github = provider.GitHub()

        def entry(team: int, patterns: list[str], approvals: int) -> dict[str, Any]:
            reviewer = {"id": team, "type": "Team"}
            return {
                "file_patterns": patterns,
                "minimum_approvals": approvals,
                "reviewer": reviewer,
            }

        others = [entry(9, ["docs/*"], 2), entry(1, ["src/*"], 1)]
        bypass = [{"actor_type": "OrganizationAdmin"}, github.ADMIN_ROLE]
        existing = github.ruleset(
            github.AGENT_RULESET,
            [
                {"type": "deletion"},
                {
                    "type": "pull_request",
                    "parameters": {
                        "require_code_owner_review": True,
                        "required_reviewers": others,
                    },
                },
            ],
            bypass,
        )
        merged = github.merged_ruleset(existing, github.approval_ruleset(1))
        self.assertEqual(merged["bypass_actors"], bypass)
        self.assertEqual([rule["type"] for rule in merged["rules"]], ["deletion", "pull_request"])
        parameters = merged["rules"][1]["parameters"]
        self.assertTrue(parameters["require_code_owner_review"])
        self.assertEqual(parameters["required_reviewers"], [*others, entry(1, ["*"], 1)])
        existing["rules"][1]["parameters"]["required_reviewers"] = [entry(1, ["*"], 0)]
        merged = github.merged_ruleset(existing, github.approval_ruleset(1))
        self.assertEqual(
            merged["rules"][1]["parameters"]["required_reviewers"], [entry(1, ["*"], 1)]
        )

    def test_the_ruleset_is_not_written_once_the_team_or_the_bypass_list_no_longer_fits(
        self,
    ) -> None:
        team = provider.Team(1, "captains", "captains")
        github = provider.GitHub()
        other_role = {"actor_type": "RepositoryRole", "actor_id": 4}
        rulesets = f"/repos/{REPO}/rulesets"
        self.host.answers[rulesets] = []

        sound = github.approval_ruleset(1)
        sound["rules"][0]["parameters"]["required_reviewers"] = []
        parameters = sound["rules"][0]["parameters"]
        extra = dict(parameters, require_extra_approval_for_unattributed_changes=True)
        elsewhere = {"ref_name": {"include": ["refs/heads/release"], "exclude": []}}

        def held(**fields: object) -> None:
            self.host.answers[rulesets] = [{"id": 3, "name": github.AGENT_RULESET}]
            answer = {**sound, "id": 3, **fields}
            self.host.answers[f"{rulesets}/3"] = {
                key: value for key, value in answer.items() if value is not None
            }

        for name, change, words in (
            (
                "an agent joined",
                lambda: self.host.team(REPO, 1, "captains", members=("carol", AGENT)),
                "it changed since it was read",
            ),
            (
                "no person left",
                lambda: self.host.team(REPO, 1, "captains", members=()),
                "it changed since it was read",
            ),
            (
                "role lowered",
                lambda: self.host.team(REPO, 1, "captains", role="read"),
                "it changed since it was read",
            ),
            ("another bypass", lambda: held(bypass_actors=[other_role]), "more than admins"),
            ("bypass list left out", lambda: held(bypass_actors=None), "bypass list is unread"),
            ("disabled", lambda: held(enforcement="disabled"), "enable the ruleset"),
            ("another branch", lambda: held(conditions=elsewhere), "add the default branch"),
            (
                "other approval settings",
                lambda: held(rules=[{"type": "pull_request", "parameters": extra}]),
                "change its approval settings",
            ),
        ):
            with self.subTest(name):
                self.host.team(REPO, 1, "captains")
                held()
                session = provider.Session(github, "token")
                entry = github.approval_change(REPO, "main", ORG, team, [AGENT])
                change()
                step = session.settle(entry) or ""
                self.assertIn(words, step)
                self.assertNotIn("reading it again failed", step)
                self.assertEqual(self.host.writes, [])
        self.host.team(REPO, 1, "captains")
        held()
        self.host.server.puts[f"{rulesets}/3"] = lambda data: (200, data)
        entry = github.approval_change(REPO, "main", ORG, team, [AGENT])
        self.assertIsNone(provider.Session(github, "token").settle(entry))
        self.assertEqual([path for path, _ in self.host.writes], [f"{rulesets}/3"])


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


class DoctorCase(HostCase):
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


class DoctorAccessTest(DoctorCase):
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


class DoctorFixAccessTest(DoctorCase):
    """The account AGENT, admin of the repo, in an organization with a team of the role Read."""

    ASK = "[y/N] "
    TEAM = f"/orgs/{ORG}/teams/release-captains"
    REMOVAL: tuple[str, dict[str, Any]] = (f"{TEAM}/memberships/{AGENT}", {})
    BASE = (f"/orgs/{ORG}", {"default_repository_permission": "write"})
    CREATION = (
        f"/orgs/{ORG}",
        {
            "members_can_create_public_repositories": False,
            "members_can_create_private_repositories": False,
        },
    )
    MEMBER = (f"/orgs/{ORG}/memberships/{AGENT}", {"role": "member"})
    TEAM_ROLE = (f"{TEAM}/repos/{REPO}", {"permission": "push"})
    ACCOUNT_ROLE = (f"/repos/{REPO}/collaborators/{AGENT}", {"permission": "push"})

    def wrong(self, member: str = "admin", agent_in_team: bool = True, **fields: object) -> None:
        """Each organization setting and role wrong, but for what the arguments set right."""
        settings: dict[str, object] = {
            "default_repository_permission": "admin",
            "members_can_create_public_repositories": True,
            "members_can_create_private_repositories": True,
        }
        self.organization(**{**settings, **fields})
        self.host.member(ORG, AGENT, member)
        self.host.permission(REPO, AGENT, "admin")
        self.host.answers[f"/orgs/{ORG}/teams"] = []
        members = ("carol", AGENT) if agent_in_team else ("carol",)
        self.host.team(REPO, 1, "release-captains", members=members, role="read")
        self.edit_config(self.primary, accounts=[AGENT])

    def fix(
        self, *args: str, answers: tuple[str, ...] | None = None
    ) -> subprocess.CompletedProcess[str]:
        """epc doctor --fix at a terminal, typing one of answers at each question."""
        command = [str(EPC), "doctor", "--fix", *args]
        env = dict(self.env, NO_COLOR="1")
        typed = None if answers is None else [f"{answer}\n" for answer in answers]
        run = subprocess.CompletedProcess(command, *on_terminal(command, self.ws, env, typed))
        self.assertEqual((run.returncode, run.stderr), (0, ""), run.stdout)
        return run

    def piped(self) -> subprocess.CompletedProcess[str]:
        """epc doctor --fix without a terminal, y typed ahead for each question."""
        run = subprocess.run(
            [str(EPC), "doctor", "--fix"],
            cwd=self.ws,
            env=self.env,
            capture_output=True,
            text=True,
            input="y\n" * 6,
            timeout=60,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        return run

    def written(self) -> list[tuple[str, Any]]:
        """The host's writes since the last call."""
        writes = list(self.host.writes)
        del self.host.writes[:]
        return writes

    def test_epc_doctor_fix_asks_each_organization_change_and_then_the_repos_once(self) -> None:
        self.wrong()
        run = self.fix(answers=("y",) * 5)
        self.assertEqual(run.stdout.count(self.ASK), 5, run.stdout)
        for held in (
            f"{ORG} team release-captains, {AGENT}: member",
            f"reaches {AGENT}, in each repo of the team release-captains",
            f"{ORG} base permission: admin",
            f"reaches every member, in each repo of {ORG}",
            f"{ORG} role of {AGENT}: owner",
            f"reaches {AGENT}, in the whole organization",
            f"{REPO} role of the team release-captains: read",
            f"{REPO} role of {AGENT}: admin",
        ):
            self.assertIn(held, run.stdout)
        self.assertEqual(
            self.written(),
            [
                self.REMOVAL,
                self.BASE,
                self.CREATION,
                self.MEMBER,
                self.TEAM_ROLE,
                self.ACCOUNT_ROLE,
            ],
        )
        self.assertEqual(self.found(), [])

    def test_epc_doctor_fix_leaves_an_organization_setting_on_no_and_asks_the_next(self) -> None:
        for answer in ("n", ""):
            with self.subTest(answer=answer):
                self.wrong(member="member", agent_in_team=False)
                run = self.fix(answers=(answer, "y", "n"))
                self.assertEqual(self.written(), [self.CREATION])
                self.assertIn(f"{ORG} gives its members the base permission admin", run.stdout)

    def test_epc_doctor_fix_yes_applies_the_repos_changes_and_writes_no_organization(self) -> None:
        for held, writes in ((False, [self.TEAM_ROLE, self.ACCOUNT_ROLE]), (True, None)):
            with self.subTest(agent_in_team=held):
                self.wrong(member="member", agent_in_team=held)
                run = self.fix("--yes")
                self.assertNotIn(self.ASK, run.stdout)
                self.assertEqual(self.written(), writes or [self.ACCOUNT_ROLE])
                for line in ("base permission admin", "lets its members create"):
                    self.assertIn(line, run.stdout)

    def test_epc_doctor_fix_in_an_agent_session_or_piped_without_yes_writes_nothing(self) -> None:
        self.wrong()
        env = self.env
        for name, args, agent_session, terminal in (
            ("piped", (), False, False),
            ("an agent session at a terminal", (), True, True),
            ("an agent session with --yes", ("--yes",), True, True),
        ):
            with self.subTest(name):
                self.env = dict(env, EPICYCLE_AGENT="1") if agent_session else env
                if terminal:
                    output = self.fix(*args).stdout
                else:
                    output = self.piped().stdout
                self.assertNotIn(self.ASK, output)
                self.assertEqual(self.written(), [])

    def test_epc_doctor_fix_names_a_role_another_grant_keeps_above_write_as_a_step(self) -> None:
        self.wrong(member="member", agent_in_team=False)
        self.host.server.puts[self.ACCOUNT_ROLE[0]] = lambda data: (204, None)
        lines = self.fix("--yes").stdout.splitlines()
        [step] = [line for line in lines if "another grant keeps the role admin" in line]
        self.assertIn(f"the role Write on {REPO} at {ACCESS}", step)
        self.assertEqual([line for line in lines if "applied:" in line and AGENT in line], [])

    def test_epc_doctor_fix_prints_a_refused_or_unread_change_as_a_step_and_goes_on(self) -> None:
        self.wrong(member="member", members_can_create_private_repositories=None)
        self.host.refuse(self.REMOVAL[0], 403)
        self.host.refuse(self.ACCOUNT_ROLE[0], 422)
        run = self.fix(answers=("y",) * 4)
        lines = run.stdout.splitlines()
        privileges = f"https://github.com/organizations/{ORG}/settings/member_privileges"
        for words, page in (
            ("create no private repos", privileges),
            ("remove the agent account", f"https://github.com/orgs/{ORG}/teams/release-captains"),
            ("the role Write", ACCESS),
        ):
            with self.subTest(words):
                steps = [line for line in lines if words in line and page in line]
                self.assertTrue(any(line.startswith("! ") for line in steps), run.stdout)
        self.assertEqual(
            self.written(),
            [
                self.REMOVAL,
                self.BASE,
                (f"/orgs/{ORG}", {"members_can_create_public_repositories": False}),
                self.ACCOUNT_ROLE,
            ],
        )

    def test_epc_doctor_names_epc_doctor_fix_for_the_lines_it_can_settle(self) -> None:
        self.wrong()
        lines = self.found()
        apply = "to apply these settings, run `epc doctor --fix`"
        self.assertIn(f"epc doctor: needs user: {ORG}: {apply}", "\n".join(lines))
        self.wrong(member="member", agent_in_team=False)
        run = self.epc(self.ws, "doctor")
        self.assertEqual(run.stdout.count(f"main/consumer: {apply}"), 1, run.stdout)

    def test_epc_doctor_fix_keeps_the_role_of_a_team_holding_another_repos_account(self) -> None:
        self.app()
        self.second_repo()
        self.organization()
        self.edit_config(self.primary, accounts=[])
        self.host.answers[f"/orgs/{ORG}/teams"] = []
        self.host.team(REPO, 1, "release-captains", members=("carol", AGENT), role="read")
        lines = self.fix("--yes").stdout
        self.assertEqual(self.written(), [])
        self.assertIn(f"holds the agent account {AGENT}", lines)

    def test_epc_doctor_fix_prints_a_step_for_each_unread_role_and_team_setting(self) -> None:
        self.wrong(member="member", agent_in_team=False)
        role = f"/repos/{REPO}/collaborators/{AGENT}/permission"
        for path, words, page in (
            (role, f"give the agent account {AGENT} the role Write", ACCESS),
            (f"{self.TEAM}/repos/{REPO}", "give the team release-captains the role Write", ACCESS),
            (
                f"{self.TEAM}/members",
                "no agent account in the team",
                f"https://github.com/orgs/{ORG}/teams/release-captains",
            ),
            (f"/orgs/{ORG}", "base permission to Write or less", "settings/member_privileges"),
        ):
            for name in ("--yes", "piped"):
                with self.subTest(path, form=name):
                    self.wrong(member="member", agent_in_team=False)
                    self.host.deny(path, 403)
                    run = self.fix("--yes") if name == "--yes" else self.piped()
                    lines = run.stdout.splitlines()
                    steps = [line for line in lines if words in line and "it is unread" in line]
                    self.assertEqual(len(steps), 1, lines)
                    self.assertIn(page, steps[0])
                    written = [written for written, _ in self.written()]
                    self.assertNotIn(self.BASE[0], written)
                    if name == "piped":
                        self.assertEqual(written, [])
                    self.host.deny(path, None)

    def test_epc_doctor_fix_names_a_lowered_role_it_cannot_read_back_as_a_step(self) -> None:
        self.wrong(member="member", agent_in_team=False)
        permission = f"/repos/{REPO}/collaborators/{AGENT}/permission"
        self.host.server.puts[self.ACCOUNT_ROLE[0]] = lambda data: (
            self.host.deny(permission, 403) or (204, None)
        )
        lines = self.fix("--yes").stdout.splitlines()
        [step] = [line for line in lines if "the role is unread after the change" in line]
        self.assertIn(ACCESS, step)
        self.assertEqual([line for line in lines if "applied:" in line and AGENT in line], [])

    def test_epc_doctor_fix_prints_a_step_for_an_organization_change_not_taken(self) -> None:
        self.wrong(member="member", agent_in_team=False)
        path = f"/orgs/{ORG}"
        self.host.server.patches[path] = lambda data: (200, self.host.answers[path])
        output = self.fix(answers=("y", "y", "n")).stdout
        self.assertEqual(output.count("the host did not take the change"), 2, output)
        self.assertNotIn("applied:", output)

    def test_epc_doctor_fix_leaves_the_login_that_runs_it(self) -> None:
        self.wrong()
        self.host.login = "Octo-Agent"
        output = self.fix(answers=("y", "y", "y")).stdout
        self.assertEqual(self.written(), [self.BASE, self.CREATION, self.TEAM_ROLE][:2])
        self.assertIn("is your own login", output)
        self.host.answers[f"/orgs/{ORG}/teams/release-captains/members"] = [{"login": "carol"}]
        self.host.member(ORG, AGENT)
        self.fix("--yes")
        self.assertEqual(self.written(), [self.TEAM_ROLE])
        self.host.deny("/user", 403)
        output = self.fix("--yes").stdout
        self.assertEqual(self.written(), [])
        self.assertIn("your own login is unread", output)


class DoctorFixTeamTest(DoctorCase):
    """An organization's repo without a team's approval, the account AGENT on it."""

    TEAMS = f"/orgs/{ORG}/teams"
    TEAM = f"{TEAMS}/release-captains"
    RULESET = f"/repos/{REPO}/rulesets/0"

    def unruled(
        self, members: tuple[str, ...] = ("carol",), role: str = "read", **fields: object
    ) -> None:
        self.organization(**fields)
        rules = f"/repos/{REPO}/rules/branches/main"
        self.host.answers[rules] = [r for r in self.host.answers[rules] if r["ruleset_id"] != 7]
        del self.host.answers[f"/repos/{REPO}/rulesets/7"]
        self.host.answers[self.TEAMS] = []
        self.host.team(REPO, 1, "release-captains", members=members, role=role)
        self.host.member(ORG, "carol")
        self.edit_config(self.primary, accounts=[AGENT])

    def fix(self, *answers: str) -> str:
        command = [str(EPC), "doctor", "--fix"]
        env = dict(self.env, NO_COLOR="1")
        typed = [f"{answer}\n" for answer in answers]
        code, shown, errors = on_terminal(command, self.ws, env, typed)
        self.assertEqual((code, errors), (0, ""), shown)
        return shown

    def paths(self) -> list[str]:
        """The paths of the host's writes since the last call."""
        paths = [path for path, _ in self.host.writes]
        del self.host.writes[:]
        return paths

    def asked(self) -> set[int]:
        """The teams whose approval the repo's rules ask."""
        rules = self.host.answers[f"/repos/{REPO}/rules/branches/main"]
        return {team for _, team in provider.GitHub().team_entries(rules)}

    def steps(self, shown: str) -> list[str]:
        return [line for line in shown.splitlines() if "require one approval of it" in line]

    def test_epc_doctor_fix_makes_a_new_team_and_leaves_nothing_to_report(self) -> None:
        self.app()
        self.host.settings(
            REPO, reported=["test"], limits=None, actions_approve=True, allow_merge_commit=True
        )
        self.unruled(
            default_repository_permission="admin",
            members_can_create_private_repositories=True,
        )
        self.host.member(ORG, AGENT, "admin")
        self.host.permission(REPO, AGENT, "admin")
        shown = self.fix("Reviewers", "carol", "y", "y", "y", "y", "y")
        self.assertIn("teams of owner: release-captains", shown)
        self.assertIn("You, alice, would be one", shown)
        self.assertEqual(
            self.host.writes[:2],
            [
                (self.TEAMS, {"name": "Reviewers", "privacy": "closed"}),
                (f"{self.TEAMS}/reviewers/memberships/carol", {"role": "member"}),
            ],
        )
        self.assertEqual(
            self.paths()[-2:],
            [f"{self.TEAMS}/reviewers/repos/{REPO}", f"/repos/{REPO}/rulesets/2"],
        )
        self.assertEqual(self.asked(), {2})
        self.assertEqual(self.found(), [])

    def test_epc_doctor_fix_uses_the_team_of_the_name_given_and_leaves_maintain(self) -> None:
        self.unruled(role="maintain")
        shown = self.fix("Release-Captains", "y")
        self.assertIn("You, alice, are not in the team release-captains", shown)
        self.assertEqual(self.paths(), [self.RULESET])
        self.assertEqual(self.asked(), {1})
        self.assertEqual(self.found(), [])

    def test_epc_doctor_fix_refuses_an_existing_team_without_a_person(self) -> None:
        for members in ((), (AGENT,)):
            with self.subTest(members=members):
                self.unruled(members=members)
                shown = self.fix("release-captains")
                self.assertIn("holds no person", shown)
                self.assertEqual(len(self.steps(shown)), 1, shown)
                self.assertEqual(self.paths(), [])

    def test_epc_doctor_fix_leaves_the_ruleset_and_gives_one_step_where_the_team_cannot_approve(
        self,
    ) -> None:
        role = f"{self.TEAM}/repos/{REPO}"
        removal = f"{self.TEAM}/memberships/{AGENT}"
        for name, members, answers, written in (
            ("no to removing the agent", ("carol", AGENT), ("release-captains", "n"), []),
            ("refused role", ("carol",), ("release-captains", "y"), [role]),
        ):
            with self.subTest(name):
                self.unruled(members=members)
                self.host.refuse(role, 403)
                shown = self.fix(*answers)
                self.assertEqual(len(self.steps(shown)), 1, shown)
                self.assertNotIn(removal, [path for path, _ in self.host.writes])
                self.assertEqual(self.paths(), written)

    def test_epc_doctor_fix_makes_no_team_with_an_agent_account_or_a_login_outside(
        self,
    ) -> None:
        self.unruled()
        self.host.answers[f"/orgs/{ORG}/memberships/dan"] = {"role": "member", "state": "pending"}
        for member, words in (
            (AGENT, "is an agent account"),
            ("mallory", "is no member of owner"),
            ("dan", "is no member of owner"),
        ):
            with self.subTest(member):
                shown = self.fix("reviewers", f"carol {member}")
                self.assertIn(f"{member} {words}", shown)
                self.assertEqual(len(self.steps(shown)), 1, shown)
                self.assertEqual(self.paths(), [])
        self.host.login = "Octo-Agent"
        self.assertIn("it would hold you", self.fix("reviewers"))
        self.assertEqual(self.paths(), [])

    def leave(self, login: str) -> None:
        self.host.answers.pop(f"/orgs/{ORG}/memberships/{login}", None)

    def test_epc_doctor_fix_makes_no_team_once_a_member_left_since_the_answer(self) -> None:
        self.unruled()
        self.host.after_read(f"/orgs/{ORG}/memberships/carol", lambda: self.leave("carol"))
        shown = self.fix("reviewers", "carol", "y")
        self.assertIn("carol is no member of owner", shown)
        self.assertNotIn("applied:", shown)
        self.assertEqual(self.paths(), [])

    def test_epc_doctor_fix_invites_no_member_who_left_once_the_team_is_made(self) -> None:
        self.unruled()

        def make(data: dict[str, Any]) -> tuple[int, object]:
            self.leave("carol")
            return self.host.create_team(ORG, data)

        self.host.server.posts[self.TEAMS] = make
        shown = self.fix("reviewers", "carol", "y", "n")
        self.assertIn("not made, as carol is no member of owner", shown)
        self.assertEqual(self.paths(), [self.TEAMS])

    def test_epc_doctor_fix_prints_a_refused_team_or_member_as_a_step(self) -> None:
        member = f"{self.TEAMS}/reviewers/memberships/carol"
        for name, path, words, made in (
            ("team", self.TEAMS, "make the new team reviewers: you, carol", False),
            ("member", member, "add carol to the team reviewers", True),
        ):
            with self.subTest(name):
                self.unruled()
                self.host.refuse(path, 403)
                shown = self.fix("reviewers", "carol", "y", "n")
                [step] = [line for line in shown.splitlines() if words in line]
                self.assertIn("the change was refused: 403", step)
                self.assertEqual("applied: owner: make the team" in shown, made, shown)
                self.paths()
                self.host.refuse(path, None)

    def test_epc_doctor_fix_names_a_ruleset_that_did_not_take_the_team_as_a_step(self) -> None:
        self.unruled(role="write")
        answer = self.host.answers[self.RULESET]
        self.host.server.puts[self.RULESET] = lambda data: (200, answer)
        shown = self.fix("release-captains", "y")
        [step] = self.steps(shown)
        self.assertIn("the host did not take the change", step)
        self.assertNotIn("applied:", shown)

    def test_epc_doctor_fix_takes_another_spelling_of_a_team_as_that_team(self) -> None:
        self.unruled(role="write")
        shown = self.fix("Release  Captains", "y")
        self.assertIn("is the team release-captains of owner", shown)
        self.assertEqual(self.paths(), [self.RULESET])

    def test_epc_doctor_fix_makes_no_team_on_an_empty_name_or_a_no(self) -> None:
        self.unruled()
        for name, answers in (("skipped", ("",)), ("no", ("reviewers", "", "n"))):
            with self.subTest(name):
                shown = self.fix(*answers)
                self.assertEqual(len(self.steps(shown)), 1, shown)
                self.assertEqual(self.paths(), [])

    def test_epc_doctor_fix_without_a_terminal_or_with_yes_asks_no_team(self) -> None:
        self.unruled()
        for args in (("--yes",), ()):
            with self.subTest(args=args):
                run = subprocess.run(
                    [str(EPC), "doctor", "--fix", *args],
                    cwd=self.ws,
                    env=self.env,
                    capture_output=True,
                    text=True,
                    input="release-captains\ny\n",
                    timeout=60,
                )
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertNotIn("(empty", run.stdout)
                self.assertEqual(len(self.steps(run.stdout)), 1, run.stdout)
                self.assertEqual(self.paths(), [])


if __name__ == "__main__":
    unittest.main()
