"""epc doctor's checks of the agents' account, the team and the organization."""

from __future__ import annotations

import json
import os
import subprocess
import unittest
import urllib.parse
from collections.abc import Callable
from collections.abc import Sequence
from functools import partial
from pathlib import Path
from typing import Any
from unittest import mock

import hoststub
import test_epicycle
from hoststub import Json
from test_epicycle import release_epc
from test_settings import REPO
from test_settings import HostCase
from test_settings import SessionCase
from test_settings import on_terminal

from epicycle import agent
from epicycle import config
from epicycle import provider

ORG = "owner"
OTHER = f"{ORG}/other"
APP = "agents[bot]"
AGENT = "octo-agent"
RULES = f"https://github.com/{REPO}/settings/rules"
ACCESS = f"https://github.com/{REPO}/settings/access"
CAPTAINS = provider.Team(1, "captains", "captains")
TEAM_PAGE = f"https://github.com/orgs/{ORG}/teams/captains"
PEOPLE = f"https://github.com/orgs/{ORG}/people"
PRIVILEGES = f"https://github.com/organizations/{ORG}/settings/member_privileges"
TEAMS = f"/orgs/{ORG}/teams"
MEMBERS = f"{TEAMS}/captains/members"
RULESETS = f"/repos/{REPO}/rulesets"
BRANCH = f"/repos/{REPO}/rules/branches/main"

Judge = Callable[[provider.Session], provider.Settings]
# A judgement of one change, and what ends the change's need.
Kind = tuple[Judge, Callable[[], object]]


def setUpModule() -> None:
    test_epicycle.setUpModule()


def tearDownModule() -> None:
    test_epicycle.tearDownModule()


def holds(lines: Sequence[Any], *values: str) -> None:
    """Asserts lines is one line, or one unread setting with its reason, holding each value."""
    assert len(lines) == 1, lines
    text = lines[0] if isinstance(lines[0], str) else ": ".join(lines[0])
    missing = [value for value in values if value not in text]
    assert not missing, f"{missing} not in {text}"


class AccessCase(SessionCase):
    """An organization's repo with the account AGENT on it and a team of persons, numbered 1."""

    def setUp(self) -> None:
        super().setUp()
        # A read of a denied path is repeated after a wait.
        waits = mock.patch.object(provider.time, "sleep")
        waits.start()
        self.addCleanup(waits.stop)
        self.host.organization(ORG)
        self.host.member(ORG, AGENT)
        self.host.permission(REPO, AGENT, "write")
        self.host.team(REPO, 1, "captains")
        self.host.answers[BRANCH] = []
        self.host.answers[RULESETS] = []

    def team(self, *members: str, role: str | None = "write") -> None:
        """The one team, holding members in place of its person."""
        self.host.answers[TEAMS] = []
        self.host.team(REPO, 1, "captains", members=members, role=role)

    def judge(
        self,
        agents: tuple[str, ...] = (AGENT,),
        app: str | None = None,
        team: provider.Team | None = None,
    ) -> Judge:
        return partial(
            provider.Session.access,
            repo=REPO,
            agents=agents,
            app=app,
            team=team,
        )

    def found(self, **asked: Any) -> provider.Settings:
        found = self.judge(**asked)(self.session)
        self.assertEqual(self.host.writes, [])
        return found

    def organization(self, *teams: provider.Team) -> provider.Settings:
        found = self.session.organization_access(ORG, [AGENT], teams)
        self.assertEqual(self.host.writes, [])
        return found


class TeamApprovalTest(AccessCase):
    def test_an_organizations_repo_an_agent_account_can_write_to_asks_a_teams_approval(
        self,
    ) -> None:
        for name, role, asked, unruled in (
            ("the app alone", "read", {"agents": (), "app": APP}, True),
            ("the machine account", "write", {}, True),
            ("the machine account without write", "read", {}, False),
            ("no agent account", "write", {"agents": ()}, False),
        ):
            with self.subTest(name):
                self.host.permission(REPO, AGENT, role)
                found = self.found(**asked)
                self.assertIs(found.unruled, unruled)
                self.assertEqual(found.changes, ())
                if unruled:
                    holds(found.differs, REPO, "main", "*", RULES)
                else:
                    self.assertEqual(found.differs, ())

    def test_an_entry_counts_for_every_file_with_an_approval_in_a_ruleset_only_admins_bypass(
        self,
    ) -> None:
        other_role = {"actor_type": "RepositoryRole", "actor_id": 4, "bypass_mode": "always"}
        org_admin = {"actor_type": "OrganizationAdmin", "bypass_mode": "always"}
        both = (org_admin, hoststub.ADMIN_ROLE)
        sound = {"team": 1}
        cases: tuple[tuple[str, list[Json], bool], ...] = (
            ("sound", [sound], False),
            ("empty bypass list", [{"team": 1, "bypass": ()}], False),
            ("both kinds of admins bypass", [{"team": 1, "bypass": both}], False),
            ("another pattern", [{"team": 1, "patterns": ("*", "docs/*")}], True),
            ("no approval", [{"team": 1, "approvals": 0}], True),
            ("another role bypasses", [{"team": 1, "bypass": (other_role,)}], True),
            ("one of two sound", [{"team": 9, "ruleset": 8}, sound], False),
        )
        for name, entries, unruled in cases:
            with self.subTest(name):
                self.host.answers[BRANCH] = []
                for entry in entries:
                    self.host.team_approval(REPO, **entry)
                found = self.found()
                self.assertEqual((found.unruled, bool(found.differs)), (unruled, unruled))
                self.assertEqual((found.unread, found.teams), ((), ()))

    def test_a_required_teams_role_below_write_is_raised_only_for_persons_alone(self) -> None:
        self.host.team_approval(REPO, 1)
        for members, role, raised in (
            (("carol",), "read", True),
            (("carol",), None, True),
            (("carol", "Octo-Agent"), "read", False),
            ((), "read", False),
        ):
            with self.subTest(members=members, role=role):
                self.team(*members, role=role)
                found = self.found()
                holds(found.differs, REPO, "captains", role or "none", ACCESS)
                self.assertEqual(
                    [(change.now, change.new) for change in found.changes],
                    [(role or "none", "write")] if raised else [],
                )
                self.assertEqual(found.teams, () if raised else (CAPTAINS,))

    def test_a_required_team_that_is_not_found_is_named_with_the_ruleset(self) -> None:
        org_page = f"https://github.com/organizations/{ORG}/settings/rules/7"
        self.host.answers[TEAMS] = []
        for source, page in (("Repository", f"{RULES}/7"), ("Organization", org_page)):
            with self.subTest(source):
                self.host.answers[BRANCH] = []
                self.host.team_approval(REPO, 1)
                self.host.answers[f"{RULESETS}/7"]["source_type"] = source
                holds(self.found().differs, "team 1", ORG, page)

    def test_a_team_and_its_members_are_found_past_the_first_page(self) -> None:
        self.host.team_approval(REPO, 1)
        self.team(*(f"person{n}" for n in range(100)), AGENT)
        teams = self.host.answers[TEAMS]
        teams[:0] = [{"id": 100 + n, "slug": f"other{n}", "name": "other"} for n in range(100)]
        self.assertEqual(self.found().teams, (CAPTAINS,))
        holds(self.organization(CAPTAINS).differs, AGENT)

    def test_a_refused_read_is_unread_with_the_value_and_page_and_gives_no_change(self) -> None:
        self.host.team_approval(REPO, 1)
        self.host.permission(REPO, AGENT, "admin")
        self.team("carol", role="read")
        permission = f"/repos/{REPO}/collaborators/{AGENT}/permission"
        for path, setting, page, left in (
            (TEAMS, "team approval", RULES, [AGENT]),
            (f"{TEAMS}/captains/repos/{REPO}", "captains", ACCESS, [AGENT]),
            (permission, AGENT, ACCESS, ["captains"]),
            (BRANCH, "team approval", RULES, [AGENT]),
        ):
            with self.subTest(path):
                self.host.deny(path, 403)
                found = self.found()
                holds(found.unread, setting, "403", path, page)
                self.assertFalse(found.unruled)
                self.assertEqual(len(found.changes), len(left))
                for change, name in zip(found.changes, left):
                    self.assertIn(name, change.setting)
                self.host.deny(path, None)
        self.host.deny(MEMBERS, 403)
        found = self.found()
        self.assertEqual(found.teams, (CAPTAINS,))
        self.assertNotIn("captains", "".join(change.setting for change in found.changes))
        holds(self.organization(CAPTAINS).unread, "captains", "person", "403", TEAM_PAGE)

    def test_an_agent_limits_ruleset_left_unread_takes_no_entry(self) -> None:
        def held(ruleset: Json) -> None:
            self.host.answers[RULESETS] = [{"id": 3, "name": provider.GitHub.AGENT_RULESET}]
            self.host.answers[f"{RULESETS}/3"] = ruleset

        whole = {"id": 3, **provider.GitHub().approval_ruleset(9)}
        for name, arrange in (
            ("the list", lambda: self.host.deny(RULESETS, 403)),
            ("the ruleset", lambda: held({"id": 3})),
            (
                "the bypass list",
                lambda: held({k: v for k, v in whole.items() if k != "bypass_actors"}),
            ),
        ):
            with self.subTest(name):
                arrange()
                found = self.found(team=CAPTAINS)
                self.assertEqual((found.unruled, found.changes), (False, ()))
                holds(found.unread, provider.GitHub.AGENT_RULESET, RULES)
                self.host.deny(RULESETS, None)


class AccountTest(AccessCase):
    def setUp(self) -> None:
        super().setUp()
        self.host.team_approval(REPO, 1)

    def test_an_account_that_can_write_has_the_role_write_and_another_one_is_lowered(self) -> None:
        # (role, a custom role's base, whether it is lowered)
        for role, base, lowered in (
            ("admin", None, True),
            ("maintain", None, True),
            ("write", None, False),
            ("release-manager", "write", True),
            ("auditor", "read", False),
            ("triage", None, False),
            ("read", None, False),
            ("none", None, False),
        ):
            with self.subTest(role=role):
                self.host.permission(REPO, AGENT, role)
                if base:
                    path = f"/repos/{REPO}/collaborators/{AGENT}/permission"
                    self.host.answers[path] = {"permission": base, "role_name": role}
                found = self.found()
                if lowered:
                    holds(found.differs, REPO, AGENT, role, "Write", ACCESS)
                else:
                    self.assertEqual(found.differs, ())
                self.assertEqual(
                    [(change.now, change.new) for change in found.changes],
                    [(role, "write")] if lowered else [],
                )

    def test_a_persons_repo_gets_no_role_change(self) -> None:
        self.host.answers[f"/repos/{REPO}"]["owner"]["type"] = "User"
        self.host.permission(REPO, AGENT, "admin")
        self.assertEqual(self.found().changes, ())

    def test_the_login_that_runs_it_is_never_lowered_or_removed(self) -> None:
        self.host.permission(REPO, AGENT, "admin")
        self.host.team_approval(REPO, 1)
        self.team("carol", AGENT)

        def lines() -> list[provider.Settings]:
            """The account's role, its place in the team, and its ownership."""
            self.host.member(ORG, AGENT)
            found = [self.found(), self.organization(CAPTAINS)]
            self.host.member(ORG, AGENT, "admin")
            return [*found, self.organization()]

        self.assertEqual([len(found.changes) for found in lines()], [1, 1, 1])
        self.host.login = "Octo-Agent"
        for name in ("own login", "own login unread"):
            with self.subTest(name):
                for found, page in zip(lines(), (ACCESS, TEAM_PAGE, PEOPLE)):
                    self.assertEqual(found.changes, ())
                    holds(found.differs, AGENT, page, "your own login")
            self.host.deny("/user", 403)


class OrganizationTest(AccessCase):
    def test_each_wrong_setting_is_a_line_with_its_page_and_a_change(self) -> None:
        def creation(*kinds: str) -> Json:
            return {f"members_can_create_{kind}_repositories": True for kind in kinds}

        for name, fields, member, values, new in (
            (
                "base",
                {"default_repository_permission": "admin"},
                "member",
                ("admin", PRIVILEGES),
                "write",
            ),
            ("private", creation("private"), "member", ("private", PRIVILEGES), "none"),
            (
                "two kinds",
                creation("public", "internal"),
                "member",
                ("public", "internal", PRIVILEGES),
                "none",
            ),
            ("owner", {}, "admin", (AGENT, PEOPLE), "member"),
        ):
            with self.subTest(name):
                self.host.organization(ORG, **fields)
                self.host.member(ORG, AGENT, member)
                found = self.organization()
                holds(found.differs, ORG, *values)
                self.assertEqual([change.new for change in found.changes], [new])
        self.host.organization(ORG, default_repository_permission="admin")
        del self.host.answers[f"/orgs/{ORG}/memberships/{AGENT}"]
        self.assertEqual(self.organization(), provider.Settings((), ()))

    def test_a_setting_the_answer_leaves_out_is_unread_with_its_value_page_and_the_scope(
        self,
    ) -> None:
        kinds = ("public", "private", "internal")
        field = {kind: f"members_can_create_{kind}_repositories" for kind in kinds}
        for missing, unread in (
            (("base",), ("base permission (Write or less)",)),
            (("internal",), ()),
            (("public",), ("public repository creation (off)",)),
            (kinds, tuple(f"{kind} repository creation (off)" for kind in kinds)),
        ):
            with self.subTest(missing=missing):
                left = [field.get(name, "default_repository_permission") for name in missing]
                self.host.organization(ORG, **dict.fromkeys(left))
                found = self.organization()
                self.assertEqual((found.differs, found.changes), ((), ()))
                self.assertEqual(tuple(name for name, _ in found.unread), unread)
                for _, why in found.unread:
                    self.assertIn("admin:org", why)
                    self.assertIn(PRIVILEGES, why)

    def test_a_refused_read_is_unread_with_its_page(self) -> None:
        for path, count, page in (
            (f"/orgs/{ORG}/memberships/{AGENT}", 1, PEOPLE),
            (f"/orgs/{ORG}", 4, PRIVILEGES),
        ):
            with self.subTest(path):
                self.host.deny(path, 403)
                found = self.organization()
                self.assertEqual((found.differs, found.changes), ((), ()))
                self.assertEqual(len(found.unread), count)
                for _, why in found.unread:
                    self.assertIn("403", why)
                    self.assertIn(page, why)
                self.host.deny(path, None)

    def test_a_team_that_approves_holds_a_person_and_no_agent_account(self) -> None:
        for name, members, child, values, removals in (
            ("persons", ("carol",), False, (), 0),
            ("nobody", (), False, ("no person", TEAM_PAGE), 0),
            ("an agent", ("carol", "Octo-Agent"), False, ("Octo-Agent", TEAM_PAGE), 1),
            ("a child team's agent", ("carol",), True, (AGENT, "child", f"{TEAM_PAGE}/teams"), 0),
        ):
            with self.subTest(name):
                self.team(*members)
                if child:
                    self.host.child_member(ORG, "captains", AGENT)
                found = self.organization(CAPTAINS)
                if values:
                    holds(found.differs, ORG, "captains", *values)
                else:
                    self.assertEqual(found.differs, ())
                self.assertEqual(len(found.changes), removals)


class ChosenTeamTest(AccessCase):
    def test_a_typed_name_is_a_teams_name_without_case_or_the_slug_of_an_ascii_name(self) -> None:
        teams = [provider.Team(5, "team-5", "開発"), provider.Team(6, "release-captains", "Leads")]
        for name, number in (
            ("LEADS", 6),
            ("Release  Captains", 6),
            ("開発", 5),
            ("レビュー", None),
            ("ö Release Captains", None),
            ("Lead", None),
            ("++", None),
        ):
            with self.subTest(name):
                team = provider.GitHub().find_team(teams, name)
                self.assertEqual(team.number if team else None, number)

    def new(self, *members: str, name: str = "Reviewers") -> Judge:
        return partial(
            provider.Session.new_team, org=ORG, name=name, members=members, agents=["Octo-Agent"]
        )

    def test_a_new_team_holds_only_members_of_the_organization_who_are_no_agents(self) -> None:
        self.host.member(ORG, "carol")
        self.host.answers[f"/orgs/{ORG}/memberships/dan"] = {"role": "member", "state": "pending"}
        self.host.answers[f"/orgs/{ORG}/memberships/erin"] = {}
        self.host.deny(f"/orgs/{ORG}/memberships/erin", 403)
        self.host.member(ORG, "OCTO-agent")
        for members, refused in (
            (("carol",), None),
            ((), None),
            (("carol", "OCTO-agent"), "OCTO-agent"),
            (("mallory",), "mallory"),
            (("dan",), "dan"),
            (("erin",), "erin"),
        ):
            with self.subTest(members=members):
                found = self.new(*members)(self.session)
                if refused:
                    self.assertEqual(found.changes, ())
                    holds(found.differs, refused)
                else:
                    self.assertEqual(found.differs, ())
                    self.assertEqual(
                        [change.new for change in found.changes], [", ".join(("alice", *members))]
                    )
        self.host.login = "Octo-Agent"
        self.assertEqual(self.new()(self.session).changes, ())
        self.host.deny("/user", 403)
        self.assertEqual(self.new()(self.session).changes, ())

    def test_a_new_team_of_a_name_in_other_letters_is_made_and_takes_its_members(self) -> None:
        self.host.member(ORG, "carol")
        judge = self.new("carol", name="レビュー")
        for path in (TEAMS, f"{TEAMS}/team-2/memberships/carol"):
            [change] = judge(self.session).changes
            self.assertEqual(self.session.settle(judge, [change]), ([change.line], [], []))
            self.assertEqual(self.host.writes.pop()[0], path)
        self.assertEqual(judge(self.session), provider.Settings((), ()))

    def test_a_ruleset_unfit_for_the_entry_is_left_unless_the_repos_changes_correct_it(
        self,
    ) -> None:
        github = provider.GitHub()
        sound = github.approval_ruleset(9)
        approval = sound["rules"][0]["parameters"]
        extra = dict(approval, require_extra_approval_for_unattributed_changes=True)
        elsewhere = {"ref_name": {"include": ["refs/heads/release"], "exclude": []}}
        other_role = {"actor_type": "RepositoryRole", "actor_id": 4}
        for name, fields, fits in (
            ("sound", {}, True),
            ("no approval rule", {"rules": [{"type": "deletion"}]}, True),
            ("another role bypasses", {"bypass_actors": [other_role]}, False),
            ("disabled", {"enforcement": "disabled"}, False),
            ("evaluated", {"enforcement": "evaluate"}, False),
            ("another branch", {"conditions": elsewhere}, False),
            ("tags", {"target": "tag"}, False),
            (
                "other approval settings",
                {"rules": [{"type": "pull_request", "parameters": extra}]},
                False,
            ),
        ):
            with self.subTest(name):
                self.host.answers[RULESETS] = [{"id": 3, "name": github.AGENT_RULESET}]
                self.host.answers[f"{RULESETS}/3"] = {"id": 3, **sound, **fields}
                # Another ruleset's approval keeps the repo's changes from agent limits.
                other = {"type": "pull_request", "ruleset_id": 8, "parameters": github.APPROVAL}
                self.host.answers[f"{RULESETS}/8"] = {"id": 8, "bypass_actors": []}
                for rules, taken in (([other], fits), ([], True)):
                    self.host.answers[BRANCH] = rules
                    found = self.found(team=CAPTAINS)
                    self.assertIs(found.unruled, taken)
                    self.assertEqual([change.waits for change in found.changes], [not fits] * taken)
                    self.assertEqual(github.AGENT_RULESET in found.differs[0], not taken)

    def test_a_chosen_team_approves_only_where_it_holds_persons_alone(self) -> None:
        for members, child in (((), False), (("carol", AGENT), False), (("carol",), True)):
            with self.subTest(members=members, child=child):
                self.team(*members, role="read")
                if child:
                    self.host.child_member(ORG, "captains", AGENT)
                self.assertEqual(self.found(team=CAPTAINS).changes, ())

    def test_a_chosen_team_that_cannot_approve_gives_its_faults_in_place_of_the_entry(self) -> None:
        def child() -> None:
            self.host.child_member(ORG, "captains", AGENT)

        for name, arrange, values in (
            (
                "role unread",
                lambda: self.host.deny(f"{TEAMS}/captains/repos/{REPO}", 403),
                ("captains", "Write", "403", ACCESS),
            ),
            ("child team", child, (AGENT, "child", TEAM_PAGE)),
            ("members unread", lambda: self.host.deny(MEMBERS, 403), ("person", "403", TEAM_PAGE)),
        ):
            with self.subTest(name):
                self.setUp()
                self.assertEqual(self.found(team=CAPTAINS).barred, ())
                arrange()
                found = self.found(team=CAPTAINS)
                self.assertEqual(found.changes, ())
                holds(found.barred, *values)

    def test_the_question_of_an_entry_names_each_branch_the_ruleset_covers(self) -> None:
        host = provider.GitHub()
        for include, exclude, words in (
            (["~DEFAULT_BRANCH"], [], "main"),
            (["refs/heads/main"], [], "main"),
            (["~ALL"], [], "every branch"),
            (["~ALL"], ["refs/heads/draft/*"], "every branch without draft/*"),
            (["~DEFAULT_BRANCH", "refs/heads/release/*"], [], "main and release/*"),
        ):
            with self.subTest(include=include, exclude=exclude):
                names = {"include": include, "exclude": exclude}
                ruleset = {"id": 3, **host.approval_ruleset(9), "conditions": {"ref_name": names}}
                change = host.approval_change(REPO, "main", CAPTAINS, ruleset, False)
                self.assertIn(f"{REPO}'s {words}, but its admins", change.reach)

    def test_a_teams_entry_is_added_beside_everything_the_ruleset_holds(self) -> None:
        github = provider.GitHub()

        def entry(team: int, patterns: list[str], approvals: int) -> Json:
            return {
                "file_patterns": patterns,
                "minimum_approvals": approvals,
                "reviewer": {"id": team, "type": "Team"},
            }

        others = [entry(9, ["docs/*"], 2), entry(1, ["src/*"], 1)]
        bypass = [{"actor_type": "OrganizationAdmin"}, github.ADMIN_ROLE]
        parameters = {"require_code_owner_review": True, "required_reviewers": others}
        existing = github.ruleset(
            github.AGENT_RULESET,
            [{"type": "deletion"}, {"type": "pull_request", "parameters": parameters}],
            bypass,
        )
        merged = github.merged_ruleset(existing, github.approval_ruleset(1))
        self.assertEqual(merged["bypass_actors"], bypass)
        self.assertEqual([rule["type"] for rule in merged["rules"]], ["deletion", "pull_request"])
        written = merged["rules"][1]["parameters"]
        self.assertTrue(written["require_code_owner_review"])
        self.assertEqual(written["required_reviewers"], [*others, entry(1, ["*"], 1)])
        parameters["required_reviewers"] = [entry(1, ["*"], 0)]
        merged = github.merged_ruleset(existing, github.approval_ruleset(1))
        self.assertEqual(
            merged["rules"][1]["parameters"]["required_reviewers"], [entry(1, ["*"], 1)]
        )


class SettleTest(AccessCase):
    """A method for each kind of change arranges its state."""

    def role(self) -> Kind:
        self.host.team_approval(REPO, 1)
        self.host.permission(REPO, AGENT, "admin")
        return self.judge(), lambda: self.host.permission(REPO, AGENT, "none")

    def team_role(self) -> Kind:
        self.host.team_approval(REPO, 1)
        self.team("carol", role="read")
        return self.judge(), lambda: self.host.join_team(ORG, "captains", AGENT)

    def entry(self) -> Kind:
        self.host.settings(REPO)
        ruleset = self.host.answers[f"{RULESETS}/0"]
        return self.judge(team=CAPTAINS), lambda: ruleset.update(enforcement="disabled")

    def entry_of_a_joined_team(self) -> Kind:
        return self.entry()[0], lambda: self.host.join_team(ORG, "captains", AGENT)

    def entry_of_a_lowered_team(self) -> Kind:
        return self.entry()[0], lambda: self.team("carol", role="read")

    def entry_of_a_widened_ruleset(self) -> Kind:
        judge, _ = self.entry()
        names = self.host.answers[f"{RULESETS}/0"]["conditions"]["ref_name"]
        return judge, lambda: names.update(include=["~ALL"])

    def of_organization(self, *teams: provider.Team) -> Judge:
        return partial(provider.Session.organization_access, org=ORG, accounts=[AGENT], teams=teams)

    def removal(self) -> Kind:
        self.team("carol", AGENT)
        return self.of_organization(CAPTAINS), lambda: self.team("carol")

    def base(self) -> Kind:
        self.host.organization(ORG, default_repository_permission="admin")
        answer = self.host.answers[f"/orgs/{ORG}"]
        return self.of_organization(), lambda: answer.update(default_repository_permission="read")

    def base_of_two(self) -> Kind:
        self.host.member(ORG, "octo-other")
        judge = partial(
            provider.Session.organization_access, org=ORG, accounts=[AGENT, "octo-other"]
        )
        return judge, self.base()[1]

    def creation(self) -> Kind:
        field = "members_can_create_public_repositories"
        self.host.organization(ORG, **{field: True})
        answer = self.host.answers[f"/orgs/{ORG}"]
        return self.of_organization(), lambda: answer.update({field: False})

    def owner(self) -> Kind:
        self.host.member(ORG, AGENT, "admin")
        path = f"/orgs/{ORG}/memberships/{AGENT}"
        return self.of_organization(), lambda: self.host.answers.pop(path)

    def new_team(self) -> Kind:
        self.host.member(ORG, "carol")
        judge = partial(
            provider.Session.new_team, org=ORG, name="Reviewers", members=["carol"], agents=[AGENT]
        )
        return judge, lambda: self.host.answers.pop(f"/orgs/{ORG}/memberships/carol")

    def team_member(self) -> Kind:
        judge, left = self.new_team()
        self.host.create_team(ORG, {"name": "Reviewers"})
        return judge, left

    def repo_field(self) -> Kind:
        self.host.settings(REPO, delete_branch_on_merge=False)
        answer = self.host.answers[f"/repos/{REPO}"]
        return (
            partial(provider.Session.settings, repo=REPO),
            lambda: answer.update(delete_branch_on_merge=True),
        )

    def repo_setting(self, **fields: Any) -> Kind:
        self.host.settings(REPO, **fields)
        return partial(provider.Session.settings, repo=REPO), lambda: None

    def branch_rules(self) -> Kind:
        return self.repo_setting(protection=False)

    def checks(self) -> Kind:
        """A check the last merged PR's head reports that no ruleset requires."""
        kind = self.repo_setting(reported=["test"])
        rules = self.host.answers[BRANCH]
        rules[:] = [rule for rule in rules if rule["type"] != "required_status_checks"]
        return kind

    def write_with(
        self, change: provider.Change, effect: bool, then: Callable[[], object] = lambda: None
    ) -> None:
        """The host accepts change's write, which takes effect or none, and runs then."""
        method, url, _ = change.request
        path, server = urllib.parse.urlsplit(url).path, self.host.server
        handlers = {"PUT": server.puts, "PATCH": server.patches}
        handlers.update(POST=server.posts, DELETE=server.deletes)
        made = handlers[method].get(path, partial(self.host.update, path))

        def answer(data: Json) -> hoststub.Reply:
            reply = made(data) if effect else (200, {})
            then()
            return reply

        handlers[method][path] = answer

    def test_each_kind_of_change_is_judged_anew_before_and_after_its_write(self) -> None:
        kinds = (
            self.role,
            self.team_role,
            self.entry,
            self.entry_of_a_joined_team,
            self.entry_of_a_lowered_team,
            self.entry_of_a_widened_ruleset,
            self.removal,
            self.base,
            self.creation,
            self.owner,
            self.new_team,
            self.team_member,
            self.repo_field,
        )
        for kind in kinds:
            for outcome in ("made", "changed meanwhile", "refused", "without effect"):
                with self.subTest(kind.__name__, outcome=outcome):
                    self.setUp()
                    judge, between = kind()
                    before = judge(self.session)
                    [change] = before.changes
                    _, url, data = change.request
                    path = urllib.parse.urlsplit(url).path
                    if outcome == "changed meanwhile":
                        between()
                    elif outcome == "refused":
                        self.host.refuse(path, 403)
                    elif outcome == "without effect":
                        self.write_with(change, effect=False)
                    done, unmade, unread = self.session.settle(judge, [change])
                    self.assertEqual(unread, [])
                    if outcome == "made":
                        self.assertEqual((done, unmade), ([change.line], []))
                        self.assertNotIn(change, judge(self.session).changes)
                        self.assertEqual(self.host.writes, [(path, data or {})])
                        continue
                    self.assertEqual((done, len(unmade)), ([], 1))
                    self.assertIn(change.line, unmade[0])
                    if outcome == "changed meanwhile":
                        self.assertTrue(unmade[0].startswith("not applied: "), unmade)
                        self.assertEqual(self.host.writes, [])
                    else:
                        self.assertTrue(unmade[0].startswith("refused: "), unmade)
                        self.assertEqual("403" in unmade[0], outcome == "refused")
                        self.assertEqual(judge(self.session), before)

    def test_an_accepted_change_is_made_only_where_its_setting_is_then_read_and_right(self) -> None:
        repo = f"/repos/{REPO}"
        permission = f"{repo}/collaborators/{AGENT}/permission"
        membership = f"/orgs/{ORG}/memberships/{AGENT}"
        limits = partial(self.repo_setting, limit_enforcement="disabled")
        extra = partial(self.repo_setting, actions_approve=True)
        custom = {"permission": "write", "role_name": "maintain"}
        members = f"{TEAMS}/reviewers/members"

        def denied(path: str) -> Callable[[], None]:
            return lambda: self.host.deny(path, 502)

        def child() -> None:
            self.host.child_member(ORG, "captains", AGENT)

        def unread_rulesets() -> None:
            """The rulesets of the kit's names stand, their rules unread."""
            names = (provider.GitHub.BRANCH_RULESET, provider.GitHub.CHECKS_RULESET)
            self.host.answers[RULESETS] = [{"id": 5 + n, "name": x} for n, x in enumerate(names)]

        # (kind, whether the write takes effect, what then changes, the outcome with its reason)
        for kind, effect, then, outcome, why in (
            (
                self.role,
                True,
                lambda: self.host.answers.update({permission: custom}),
                1,
                "maintain",
            ),
            (self.role, True, denied(permission), 2, "502"),
            (self.role, True, denied(BRANCH), 0, ""),
            (self.role, True, denied(repo), 2, "502"),
            (
                self.role,
                True,
                lambda: self.host.answers.update({repo: []}),
                2,
                "malformed answer",
            ),
            (self.role, False, lambda: self.host.member(ORG, AGENT, "admin"), 1, ""),
            (self.role, False, denied("/user"), 1, ""),
            (self.team_role, False, denied(MEMBERS), 1, ""),
            (self.team_role, True, denied(BRANCH), 2, "502"),
            (self.team_role, True, denied(f"{TEAMS}/captains/repos/{REPO}"), 2, "502"),
            (self.team_role, True, denied(TEAMS), 2, "502"),
            (self.entry, True, denied(BRANCH), 2, "502"),
            (self.entry, True, denied(f"{RULESETS}/0"), 2, "502"),
            (self.entry, False, denied(RULESETS), 1, ""),
            (self.removal, True, child, 1, ""),
            (self.removal, False, denied("/user"), 1, ""),
            (self.removal, True, denied(MEMBERS), 2, "502"),
            (self.removal, True, denied(f"/orgs/{ORG}"), 0, ""),
            (self.base, True, denied(f"/orgs/{ORG}"), 2, "502"),
            (self.base, True, denied(membership), 2, "502"),
            (self.creation, True, denied(f"/orgs/{ORG}"), 2, "502"),
            (self.owner, False, denied("/user"), 1, ""),
            (self.owner, True, denied(membership), 2, "502"),
            (self.new_team, True, denied(members), 0, ""),
            (self.new_team, True, denied(TEAMS), 2, "502"),
            (self.new_team, False, denied("/user"), 1, ""),
            (self.team_member, True, denied(members), 2, "502"),
            (self.team_member, False, denied(f"/orgs/{ORG}/memberships/carol"), 1, ""),
            (self.repo_field, True, denied(f"{repo}/actions/secrets"), 0, ""),
            (self.repo_field, True, denied(f"{repo}/actions/permissions/workflow"), 0, ""),
            (self.repo_field, True, denied(repo), 2, "502"),
            (
                self.repo_field,
                True,
                lambda: self.host.answers[repo].pop("delete_branch_on_merge"),
                2,
                "admin access",
            ),
            (extra, True, denied(f"{repo}/actions/permissions/workflow"), 2, "502"),
            (limits, True, denied(BRANCH), 2, "502"),
            (limits, False, denied(f"{RULESETS}/0"), 1, ""),
            (self.checks, True, denied(BRANCH), 2, "502"),
            (self.branch_rules, True, denied(BRANCH), 2, "502"),
            (self.branch_rules, False, unread_rulesets, 1, ""),
            (self.checks, False, unread_rulesets, 1, ""),
            (self.base_of_two, True, denied(membership), 0, ""),
        ):
            name = kind.func.__name__ if isinstance(kind, partial) else kind.__name__
            with self.subTest(name, effect=effect, outcome=outcome, why=why):
                self.setUp()
                judge, _ = kind()
                [change] = judge(self.session).changes
                self.write_with(change, effect, then)
                settled = self.session.settle(judge, [change])
                self.assertEqual(
                    [len(lines) for lines in settled], [n == outcome for n in range(3)]
                )
                self.assertEqual(len(self.host.writes), 1)
                holds(settled[outcome], change.line, why)

    def test_a_refusal_for_a_scope_the_token_lacks_names_the_command_that_adds_it(self) -> None:
        judge, _ = self.base()
        [change] = judge(self.session).changes
        headers = {"X-OAuth-Scopes": "read:org, repo", "X-Accepted-OAuth-Scopes": "admin:org"}
        self.host.refuse(urllib.parse.urlsplit(change.request[1]).path, 403, headers)
        # Without a token variable, the token stands for gh's stored login.
        with mock.patch.dict(os.environ):
            for name in provider.TOKEN_VARIABLES:
                os.environ.pop(name, None)
            _, [line], _ = self.session.settle(judge, [change])
        holds([line], change.line, "`gh auth refresh -h github.com -s admin:org`")
        self.assertNotIn("403", line)

    def test_the_entry_waits_for_the_teams_role(self) -> None:
        self.host.settings(REPO)
        self.team("carol", role="read")
        judge = self.judge(team=CAPTAINS)
        role, entry = judge(self.session).changes
        path = f"{TEAMS}/captains/repos/{REPO}"
        self.host.refuse(path, 403)
        for change in (role, entry):
            self.assertEqual(self.session.settle(judge, [change])[0], [])
        self.assertEqual([written for written, _ in self.host.writes], [path])
        self.host.refuse(path, None)
        for change in (role, entry):
            self.assertEqual(self.session.settle(judge, [change]), ([change.line], [], []))
        self.assertEqual(judge(self.session), provider.Settings((), ()))

    def test_the_entry_waits_for_the_correction_of_the_ruleset(self) -> None:
        self.host.settings(REPO, limit_enforcement="disabled")
        judge = self.judge(team=CAPTAINS)
        [entry] = judge(self.session).changes
        done, unmade, _ = self.session.settle(judge, [entry])
        self.assertEqual((done, self.host.writes), ([], []))
        holds(unmade, "not applied: ", entry.line)
        rules = partial(provider.Session.settings, repo=REPO)
        for one, changes in ((rules, rules(self.session).changes), (judge, [entry])):
            lines = [change.line for change in changes]
            self.assertEqual(self.session.settle(one, changes), (lines, [], []))
        self.assertEqual(judge(self.session), provider.Settings((), ()))

    def test_a_judgement_that_fails_before_the_write_stops_it(self) -> None:
        judge, _ = self.role()
        changes = judge(self.session).changes
        self.host.deny(f"/repos/{REPO}", 500)
        done, unmade, unread = self.session.settle(judge, changes)
        self.assertEqual((done, unread, self.host.writes), ([], [], []))
        holds(unmade, "not applied: ", AGENT, "500")


class ScopeFixTest(unittest.TestCase):
    def setUp(self) -> None:
        kept = mock.patch.dict(os.environ)
        kept.start()
        self.addCleanup(kept.stop)
        for name in provider.TOKEN_VARIABLES:
            os.environ.pop(name, None)
        session = mock.patch.object(provider.environment, "agent_session", return_value=False)
        self.session = session.start()
        self.addCleanup(session.stop)

    def fix(self, status: int, held: str | None, accepted: str) -> str | None:
        """scope_fix of an answer of status with the scopes held, None for no such header."""
        headers = {"X-Accepted-OAuth-Scopes": accepted}
        if held is not None:
            headers["X-OAuth-Scopes"] = held
        return provider.GitHub().scope_fix(provider.HostError("refused", status, headers=headers))

    def test_a_command_is_named_only_where_the_token_holds_none_of_the_accepted_scopes(
        self,
    ) -> None:
        for status, held, accepted, scope in (
            (403, "repo, read:org", "admin:org", "admin:org"),
            (404, "gist", "admin:org, write:org", "admin:org"),
            (403, "admin:org", "write:org", None),
            (403, "admin:org", "read:org", None),
            (403, "write:org", "read:org", None),
            (403, "repo", "public_repo", None),
            (403, "repo", "repo:status", None),
            (403, "user", "read:user", None),
            (403, "gist", "admin:org, gist", None),
            (403, "gist", "", None),
            (403, None, "admin:org", None),
            (422, "gist", "admin:org", None),
        ):
            with self.subTest(status=status, held=held, accepted=accepted):
                found = self.fix(status, held, accepted)
                if scope is None:
                    self.assertIsNone(found)
                else:
                    command = f"`gh auth refresh -h github.com -s {scope}`"
                    holds([found], command, "`epc doctor --fix`")

    def test_a_token_from_a_variable_gets_no_command_outside_an_agent_session(self) -> None:
        for name in ("GH_TOKEN", "GITHUB_TOKEN"):
            for session in (False, True):
                with self.subTest(name, session=session), mock.patch.dict(os.environ, {name: "t"}):
                    self.session.return_value = session
                    self.assertEqual(self.fix(403, "gist", "repo") is not None, session)

    def test_a_token_answered_with_empty_scopes_gets_no_command(self) -> None:
        self.assertIsNone(self.fix(403, "", "admin:org"))


class AgentFieldTest(unittest.TestCase):
    def test_an_agent_field_holds_an_app_and_its_key_or_an_account_never_both(self) -> None:
        app = {"app": 2, "key": "app.pem"}
        for value, named in (
            ({"account": "Octo-Agent2"}, ()),
            (app, ()),
            ({**app, "account": AGENT}, ("remove account", "remove app and key")),
            ({"key": "app.pem", "account": AGENT}, ("remove account", "remove key")),
            ({"account": AGENT, "other": 1}, ("agent.other",)),
            ({"account": "agents[bot]"}, ("agent.account", config.ACCOUNT_SHAPE)),
            ({"account": [AGENT]}, ("agent.account", config.ACCOUNT_SHAPE)),
            ({"account": None}, ("agent.account", config.ACCOUNT_SHAPE)),
            (AGENT, (config.AGENT_SHAPE, config.ACCOUNT_SHAPE)),
            ({}, (config.AGENT_SHAPE, config.ACCOUNT_SHAPE)),
            ({"acount": AGENT}, ("agent.acount", config.AGENT_SHAPE, config.ACCOUNT_SHAPE)),
        ):
            with self.subTest(value=value):
                found = config.workspace_problems({"repos": {}, "agent": value})
                self.assertEqual(len(found), 1 if named else 0, found)
                for word in named:
                    self.assertIn(word, found[0])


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
        self.host.answers[f"/users/{AGENT}"] = {"login": AGENT, "type": "User"}
        self.primary = self.ws / "main" / "consumer"

    def app(self, installed: tuple[str, ...] = (REPO,)) -> None:
        folder = Path(self.env["XDG_CONFIG_HOME"]) / "epicycle"
        folder.mkdir(mode=0o700, exist_ok=True)
        key = folder / "agents.pem"
        key.write_text(hoststub.app_key())
        key.chmod(0o600)
        (folder / "agent.json").write_text(json.dumps({"app": 1, "key": str(key)}))
        self.host.app(installed=list(installed))

    def organization(self, ruled: bool = True, **fields: object) -> None:
        """REPO in an organization, AGENT named; ruled: its rules ask the team captains."""
        self.host.settings(REPO, reported=["test"])
        self.host.organization(ORG, **fields)
        self.host.member(ORG, AGENT)
        self.host.permission(REPO, AGENT, "write")
        self.host.team(REPO, 1, "captains")
        if ruled:
            self.host.team_approval(REPO, 1)
        self.name_account(AGENT)

    def name_account(self, login: object) -> None:
        self.edit_config(self.ws, agent={"account": login})

    def no_account(self) -> None:
        """The workspace names no identity, so the machine's agent.json holds it."""
        path = self.ws / "epicycle.json"
        data = json.loads(path.read_text())
        del data["agent"]
        path.write_text(json.dumps(data))

    def second_repo(self) -> None:
        """Adds the repo other to the workspace, which names AGENT."""
        other = self.ws / "main" / "other"
        test_epicycle.copy_tree(self.primary, other)
        workspace = json.loads((self.ws / "epicycle.json").read_text())
        workspace["repos"]["other"] = {"remotes": {"origin": f"https://github.com/{ORG}/other"}}
        (self.ws / "epicycle.json").write_text(json.dumps(workspace))
        self.harness(self.primary)
        self.host.repo(OTHER)
        self.host.settings(OTHER, reported=["test"])
        self.host.permission(OTHER, AGENT, "write")
        self.name_account(AGENT)

    def found(self, *args: str, ok: bool = True) -> list[str]:
        """doctor's lines naming the organization, the app or one of its repos.
        ok: whether doctor finds no problem."""
        run = self.epc(self.ws, "doctor", *args, ok=ok)
        self.assertEqual(self.host.writes, [])
        self.assertEqual(run.stderr == "", ok, run.stderr)
        return [
            line
            for line in run.stdout.splitlines()
            if (ORG in line or "agents' app" in line) and "no agents' app" not in line
        ]


class DoctorAccessTest(DoctorCase):
    def test_epc_doctor_prints_no_line_where_every_setting_is_right(self) -> None:
        self.organization()
        self.name_account("Octo-Agent")
        self.host.permission(REPO, "Octo-Agent", "write")
        self.host.member(ORG, "Octo-Agent")
        self.assertEqual(self.found(), [])

    def test_epc_doctor_names_an_organizations_and_a_teams_fault_once_for_its_repos(self) -> None:
        self.second_repo()
        self.organization(
            default_repository_permission="admin", members_can_create_private_repositories=None
        )
        self.host.team_approval(OTHER, 1)
        for repo in (REPO, OTHER):
            self.host.answers[TEAMS] = []
            self.host.team(repo, 1, "captains", members=(), role="read")
        lines = self.found()
        for values, count in (
            (("needs user", "base permission admin", PRIVILEGES), 1),
            (("note", "private repository creation (off)", PRIVILEGES), 1),
            (("no person", TEAM_PAGE), 1),
            (("captains", "role read", ACCESS), 1),
            (("captains", "role read", f"https://github.com/{OTHER}/settings/access"), 1),
            (("epc doctor --fix", f" {ORG}: "), 1),
        ):
            with self.subTest(values):
                held = [line for line in lines if all(value in line for value in values)]
                self.assertEqual(len(held), count, lines)

    def test_epc_doctor_checks_the_role_of_the_account_agent_account_names_on_each_repo(
        self,
    ) -> None:
        self.second_repo()
        self.organization()
        self.host.permission(OTHER, AGENT, "none")
        self.assertEqual(self.found(), [])
        self.host.permission(OTHER, AGENT, "admin")
        self.host.team_approval(OTHER, 1)
        self.host.team_repo(OTHER, "captains", "write")
        page = f"https://github.com/{OTHER}/settings/access"
        [line] = [line for line in self.found() if page in line]
        holds([line], OTHER, AGENT, "admin")

    def test_epc_doctor_names_a_login_of_no_user_once_for_the_workspace(self) -> None:
        self.second_repo()
        self.organization()
        self.host.team_approval(OTHER, 1)
        self.host.team_repo(OTHER, "captains", "write")
        self.name_account("octo-gone")
        for repo in (REPO, OTHER):
            path = f"/repos/{repo}/collaborators/octo-gone/permission"
            self.host.deny(path, 404, "octo-gone is not a user")
        run = self.epc(self.ws, "doctor")
        lines = [line for line in run.stdout.splitlines() if "not a GitHub user" in line]
        holds(lines, str(self.ws / "epicycle.json"), "octo-gone")

    def test_epc_doctor_checks_the_role_of_the_account_agent_json_names(self) -> None:
        self.organization()
        self.no_account()
        self.env.update(self.host.account_env(AGENT))
        self.host.permission(REPO, AGENT, "admin")
        run = self.epc(self.ws, "doctor")
        lines = [line for line in run.stdout.splitlines() if f"account {AGENT}" in line]
        self.assertTrue(any("role admin" in line for line in lines), lines)
        self.assertTrue(any("`gh auth login`" in line for line in lines), lines)

    def test_epc_doctor_asks_no_team_while_the_account_does_not_read(self) -> None:
        self.app()
        self.organization(ruled=False, default_repository_permission="admin")
        self.name_account([AGENT])
        self.assertEqual(self.found(ok=False), [])
        self.assertIn("agent.account", self.epc(self.ws, "doctor", ok=False).stderr)

    def test_epc_doctor_asks_a_repo_of_a_person_and_a_fork_for_no_team(self) -> None:
        self.host.permission(REPO, AGENT, "write")
        self.name_account(AGENT)
        self.assertEqual(self.found(), [])
        self.host.answers[f"/repos/{REPO}"]["fork"] = True
        self.assertEqual(self.found(), [])

    def test_epc_doctor_counts_the_app_only_where_it_is_installed(self) -> None:
        self.organization(ruled=False)
        self.no_account()
        self.app(installed=())
        self.assertEqual([line for line in self.found() if RULES in line], [])
        self.app()
        self.assertEqual(len([line for line in self.found() if RULES in line]), 1)

    def test_epc_doctor_account_checks_the_roles_of_the_login_beside_the_app(self) -> None:
        self.app()
        self.organization()
        self.no_account()
        self.host.permission(REPO, AGENT, "admin")
        self.assertEqual(self.found(), [])
        run = self.epc(self.ws, "doctor", "--account", AGENT)
        role, fix = [line for line in run.stdout.splitlines() if AGENT in line]
        holds([role], REPO, AGENT, "admin", ACCESS)
        holds([fix], f"`epc doctor --fix --account {AGENT}`")

    def test_epc_doctor_account_names_a_persons_repo_that_the_app_can_write_to_too(self) -> None:
        self.app()
        self.host.permission(REPO, AGENT, "read")
        self.assertEqual(self.found("--account", AGENT), [])
        self.host.permission(REPO, AGENT, "write")
        holds(self.found("--account", AGENT), REPO, APP, AGENT, ACCESS)

    def test_epc_doctor_account_refuses_a_login_of_no_user(self) -> None:
        """Also where the workspace has no repo whose roles doctor checks."""
        self.host.answers[f"/repos/{REPO}"]["fork"] = True
        for args in ((), ("--fix",)):
            with self.subTest(args):
                run = self.epc(self.ws, "doctor", *args, "--account", "octo-gone", ok=False)
                holds(run.stderr.splitlines(), "--account octo-gone")
                self.assertEqual(run.stdout, "")

    def test_epc_doctor_account_names_a_login_that_can_write_to_no_repo(self) -> None:
        self.second_repo()
        self.no_account()
        self.host.permission(OTHER, AGENT, "read")
        for role, count in (("read", 1), ("write", 0)):
            with self.subTest(role):
                self.host.permission(REPO, AGENT, role)
                run = self.epc(self.ws, "doctor", "--account", AGENT)
                self.assertEqual(run.stdout.count(AGENT), count, run.stdout)

    def test_epc_doctor_names_the_apps_and_an_installations_permissions_each_with_its_page(
        self,
    ) -> None:
        self.second_repo()
        self.app(installed=(REPO, OTHER))
        self.no_account()
        self.host.answers["/app"]["permissions"]["administration"] = "write"
        del self.host.answers["/app"]["permissions"]["statuses"]
        for name in ("checks", "statuses"):
            del self.host.installations[ORG]["permissions"][name]
        app, installation = [line for line in self.found() if "agents' app" in line]
        self.assertIn("administration: write", app)
        self.assertIn("https://github.com/settings/apps/agents/permissions", app)
        self.assertIn("checks: read", installation)
        for name in ("administration", "statuses"):
            self.assertNotIn(name, installation)
        self.assertIn("https://github.com/settings/installations/100", installation)


class DoctorFixTest(DoctorCase):
    REMOVAL: tuple[str, Json] = (f"{TEAMS}/captains/memberships/{AGENT}", {})
    BASE = (f"/orgs/{ORG}", {"default_repository_permission": "write"})
    CREATION = (f"/orgs/{ORG}", {"members_can_create_private_repositories": False})
    MEMBER = (f"/orgs/{ORG}/memberships/{AGENT}", {"role": "member"})
    TEAM_ROLE = (f"{TEAMS}/captains/repos/{REPO}", {"permission": "push"})
    ACCOUNT_ROLE = (f"/repos/{REPO}/collaborators/{AGENT}", {"permission": "push"})
    ENTRY = f"{RULESETS}/0"

    def wrong(self, member: str = "admin", agent_in_team: bool = True, **fields: Any) -> None:
        """Each organization setting and role wrong, but for what the arguments set right."""
        fields.setdefault("default_repository_permission", "admin")
        self.organization(members_can_create_private_repositories=True, **fields)
        self.host.member(ORG, AGENT, member)
        self.host.permission(REPO, AGENT, "admin")
        self.host.answers[TEAMS] = []
        members = ("carol", AGENT) if agent_in_team else ("carol",)
        self.host.team(REPO, 1, "captains", members=members, role="read")

    def unruled(self, *members: str, role: str = "write", **fields: Any) -> None:
        """A repo that asks no team's approval, and the team captains of members."""
        self.organization(ruled=False, **fields)
        self.host.answers[TEAMS] = []
        self.host.team(REPO, 1, "captains", members=members or ("carol",), role=role)
        self.host.member(ORG, "carol")

    def fix(self, *answers: str, args: tuple[str, ...] = ()) -> str:
        """What epc doctor --fix shows at a terminal, one of answers typed at each question."""
        command = [str(release_epc(test_epicycle.TMP, self.release)), "doctor", "--fix", *args]
        env = dict(self.env, NO_COLOR="1")
        typed = [f"{answer}\n" for answer in answers]
        code, shown, errors = on_terminal(command, self.ws, env, typed)
        self.assertEqual((code, errors), (0, ""), shown + errors)
        self.assertEqual(shown.count("[y/N] ") + shown.count("(empty: "), len(answers), shown)
        self.assertNotIn("run `epc doctor --fix`", shown)
        return shown

    def written(self) -> list[tuple[str, Any]]:
        """The host's writes since the last call."""
        writes = list(self.host.writes)
        del self.host.writes[:]
        return writes

    def test_epc_doctor_fix_asks_each_organization_change_and_then_the_repos_once(self) -> None:
        self.wrong()
        shown = self.fix(*("y",) * 5)
        self.assertEqual(shown.count("Apply these changes?"), 1)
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
        self.assertEqual(shown.count("applied: "), 6)
        self.assertEqual(self.found(), [])

    def test_epc_doctor_fix_leaves_a_declined_or_refused_organization_setting_and_asks_the_next(
        self,
    ) -> None:
        self.wrong(member="member", agent_in_team=False)
        self.host.refuse(self.ACCOUNT_ROLE[0], 422)
        shown = self.fix("", "y", "y")
        self.assertEqual(self.written(), [self.CREATION, self.TEAM_ROLE, self.ACCOUNT_ROLE])
        self.host.answers[f"/orgs/{ORG}"].update(members_can_create_private_repositories=True)
        self.host.refuse(f"/orgs/{ORG}", 403)
        refused = self.fix("y", "y", "n")
        self.assertEqual(self.written(), [self.BASE, self.CREATION])
        self.assertNotIn("applied: owner: ", refused.replace("not applied: ", ""))
        self.assertEqual(refused.count("refused: owner: "), 2)
        for output, values in (
            (shown, ("base permission admin", PRIVILEGES)),
            (shown, (AGENT, "admin", ACCESS)),
            (refused, ("base permission admin", PRIVILEGES)),
            (refused, ("private repos", PRIVILEGES)),
        ):
            with self.subTest(values):
                lines = [line for line in output.splitlines() if all(v in line for v in values)]
                self.assertEqual(len(lines), 1, output)

    def test_epc_doctor_fix_asks_before_it_lowers_the_role_of_the_account_given(self) -> None:
        self.app()
        self.organization()
        self.no_account()
        self.host.permission(REPO, AGENT, "admin")
        for answer, written in (("n", []), ("y", [self.ACCOUNT_ROLE])):
            with self.subTest(answer):
                self.fix(answer, args=("--account", AGENT))
                self.assertEqual(self.written(), written)

    def test_epc_doctor_fix_yes_refuses_an_account_given(self) -> None:
        run = self.epc(self.ws, "doctor", "--fix", "--yes", "--account", AGENT, ok=False)
        holds(run.stderr.splitlines(), f"run `epc doctor --fix --account {AGENT}`")
        self.assertEqual((run.stdout, self.host.authorizations), ("", []))

    def test_epc_doctor_fix_yes_applies_the_repos_changes_and_writes_no_organization(self) -> None:
        self.wrong(member="member", agent_in_team=False)
        shown = self.fix(args=("--yes",))
        self.assertEqual(self.written(), [self.TEAM_ROLE, self.ACCOUNT_ROLE])
        self.assertIn("base permission admin", shown)
        self.unruled()
        shown = self.fix(args=("--yes",))
        self.assertEqual(self.written(), [])
        self.assertIn(RULES, shown)

    def test_epc_doctor_fix_in_an_agent_session_or_piped_without_yes_writes_nothing(self) -> None:
        # An agent session has the user's token from gh alone.
        self.host.stored = "token"
        self.host.cli(self.dir)
        env = dict(self.env, PATH=f"{self.dir}:{self.env['PATH']}")
        for arrange in (self.wrong, self.unruled):
            for name, args, agent_session in (
                ("piped", (), False),
                ("an agent session", (), True),
                ("an agent session with --yes", ("--yes",), True),
            ):
                with self.subTest(name, state=arrange.__name__):
                    arrange()
                    self.env = dict(env, EPICYCLE_AGENT="1") if agent_session else env
                    command = [
                        str(release_epc(test_epicycle.TMP, self.release)),
                        "doctor",
                        "--fix",
                        *args,
                    ]
                    if agent_session:
                        code, output, _ = on_terminal(command, self.ws, self.env, ["y\n"] * 6)
                    else:
                        run = subprocess.run(
                            command,
                            cwd=self.ws,
                            env=self.env,
                            capture_output=True,
                            text=True,
                            input="y\n" * 6,
                            timeout=60,
                        )
                        code, output = run.returncode, run.stdout
                    self.assertEqual(code, 0, output)
                    self.assertIn("run `epc doctor --fix`", output)
                    for question in ("[y/N]", "(empty"):
                        self.assertNotIn(question, output)
                    paths = {path for path, _ in self.written()}
                    self.assertLessEqual(paths, {"/stub/gh"})

    def test_epc_doctor_fix_makes_a_new_team_and_leaves_nothing_to_report(self) -> None:
        self.app()
        self.unruled(
            default_repository_permission="admin", members_can_create_private_repositories=True
        )
        self.host.settings(
            REPO, reported=["test"], limits=None, actions_approve=True, delete_branch_on_merge=False
        )
        self.host.member(ORG, AGENT, "admin")
        self.host.permission(REPO, AGENT, "admin")
        shown = self.fix("Reviewers", "@carol, alice", "y", "y", "y", "y", "y")
        self.assertIn("alice, carol", shown)
        writes = self.written()
        self.assertEqual(
            writes[:2],
            [
                (TEAMS, {"name": "Reviewers", "privacy": "closed"}),
                (f"{TEAMS}/reviewers/memberships/carol", {"role": "member"}),
            ],
        )
        paths = [path for path, _ in writes]
        self.assertIn(f"{TEAMS}/reviewers/repos/{REPO}", paths)
        entry = writes[paths.index(f"{RULESETS}/2")][1]
        self.assertEqual((entry["name"], len(entry["rules"])), ("agent limits", 1))
        self.assertEqual(self.found(), [])

    def test_epc_doctor_fix_makes_no_team_that_is_refused_declined_or_taken(self) -> None:
        def taken() -> None:
            self.host.add_team(ORG, 9, "reviewers", "Reviewers", ["mallory"])

        path = f"/orgs/{ORG}/memberships/carol"
        for name, answers, arrange, written in (
            ("an agent account", ("Reviewers", "carol Octo-Agent"), lambda: None, []),
            ("no name", ("",), lambda: None, []),
            ("declined", ("Reviewers", "carol", "n"), lambda: None, []),
            ("refused", ("Reviewers", "carol", "y"), lambda: self.host.refuse(TEAMS, 403), [TEAMS]),
            (
                "taken meanwhile",
                ("Reviewers", "carol", "y"),
                lambda: self.host.after_read(path, taken),
                [],
            ),
        ):
            with self.subTest(name):
                self.unruled()
                arrange()
                shown = self.fix(*answers)
                self.assertEqual([path for path, _ in self.written()], written)
                self.assertIn(RULES, shown)
                self.host.refuse(TEAMS, None)

    def test_epc_doctor_fix_uses_the_team_of_the_name_given_and_leaves_maintain(self) -> None:
        self.unruled(role="maintain")
        shown = self.fix("Captains", "y")
        self.assertIn("alice", shown)
        self.assertEqual([path for path, _ in self.written()], [self.ENTRY])
        self.assertEqual(self.found(), [])

    def test_epc_doctor_fix_asks_no_approval_of_a_team_that_cannot_give_it(self) -> None:
        self.unruled("carol", AGENT, role="read")
        self.fix("captains", "n")
        self.assertEqual(self.written(), [])
        self.unruled(role="read")
        self.host.child_member(ORG, "captains", AGENT)
        shown = self.fix("captains")
        self.assertEqual(self.written(), [])
        self.assertIn(f"{TEAM_PAGE}/teams", shown)

    def test_epc_doctor_fix_corrects_the_ruleset_and_adds_the_team_in_one_run(self) -> None:
        self.unruled()
        self.host.settings(REPO, reported=["test"], limit_enforcement="disabled")
        self.fix("captains", "y")
        self.assertEqual([path for path, _ in self.written()], [self.ENTRY] * 2)
        self.assertEqual(self.found(), [])

    def test_epc_doctor_fix_fails_for_no_change_that_is_only_unread_since(self) -> None:
        self.host.settings(REPO, reported=["test"], delete_branch_on_merge=False)
        path = f"/repos/{REPO}"

        def turned_off(data: Json) -> hoststub.Reply:
            self.host.deny(path, 502)
            return self.host.update(path, data)

        self.host.server.patches[path] = turned_off
        shown = self.fix(args=("--yes",))
        self.assertEqual(len(self.written()), 1)
        for word in ("applied: ", "refused: "):
            self.assertNotIn(word, shown)
        [line] = [line for line in shown.splitlines() if "after the change" in line]
        self.assertIn("502", line)

    def test_epc_doctor_fix_asks_the_team_of_the_organization_a_repo_moved_to(self) -> None:
        """The origin holds the repo's name from before the move, which the host redirects."""
        self.unruled()
        self.host.answers["/repos/alice/consumer"] = self.host.answers[f"/repos/{REPO}"]
        path = self.ws / "epicycle.json"
        path.write_text(path.read_text().replace(REPO, "alice/consumer"))
        self.fix("captains", "y")
        self.assertEqual([path for path, _ in self.written()], [self.ENTRY])
        self.assertEqual(self.found(), [])


if __name__ == "__main__":
    unittest.main()
