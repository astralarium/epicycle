"""The limits that keep the agents' login from merging its own PRs:
as epc doctor reads them and as epc doctor --fix sets them."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock

import hoststub
from cases import AGENT
from cases import ORG
from cases import DoctorCase
from cases import SessionCase
from hoststub import Json
from kit import ENV
from kit import PROVIDER_REPO as REPO
from kit import git
from kit import on_terminal
from kit import release_epc
from kit import tmp

from epicycle import agent
from epicycle import config
from epicycle import doctor
from epicycle import hooks
from epicycle import provider
from epicycle import style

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
FIX = "`epc doctor --fix`"
ADMINS = provider.GitHub.ADMIN_ROLE


def add_workflow(primary: Path, init: bool = False) -> None:
    """Commits a workflow that checks PRs in primary, a new repo where init."""
    (primary / ".github" / "workflows").mkdir(parents=True)
    (primary / ".github" / "workflows" / "ci.yml").write_text("on: pull_request\n")
    if init:
        git("init", "-q", "-b", "main", cwd=primary)
    git("add", ".github", cwd=primary)
    git("commit", "-qm", "ci: add a workflow", cwd=primary)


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
            **ENV,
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
        self,
        found: list[style.Finding],
        *values: str,
        kind: str = style.FAILED,
    ) -> None:
        """found is one line on the repo, about a limit and holding each value."""
        self.assertEqual(
            [(line.kind, line.limit, line.repo) for line in found],
            [(kind, True, "consumer")],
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
            (no_approval, ("last push", "main", FIX)),
            (lambda: self.as_account("admin"), (AGENT, "admin", ACCESS)),
            (permission, ("administration", APP_PAGE)),
            (actions, ("GitHub Actions", FIX)),
            (self.no_team, ("team", FIX)),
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
                    self.check(found, *values)
                    # Only the app's owner can change its permissions.
                    self.assertIs(found[0].admin, admin or arrange is permission)
                    command = "epc doctor --fix" if FIX in values else None
                    self.assertEqual(found[0].command, command)

    def test_in_an_agent_session_the_line_asks_the_user_to_run_the_command(self) -> None:
        self.no_team()
        # An agent session has the user's token from gh alone.
        self.host.stored = "token"
        os.environ["EPICYCLE_AGENT"] = "1"
        [found] = self.found()
        self.assertEqual(found.command, "epc doctor --fix")
        self.assertIn(f"ask the user to run {FIX}", found.text)
        with self.subTest("a user who does not administer the repo"):
            self.no_admin()
            [found] = [line for line in self.found() if line.kind == style.FAILED]
            self.assertIn(f"ask an admin of {REPO} to run {FIX}", found.text)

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
                    self.check(found, FIX)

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
                        [] if bypass == "never" else [True] * 2,
                    )

    def test_the_answer_on_a_hidden_bypass_list_covers_the_workspaces_login_alone(self) -> None:
        self.host.permission(REPO, AGENT, "write")
        self.assertEqual(self.found(AGENT), [])
        self.no_admin()
        actions, *others = self.found()
        self.assertEqual(others, [])
        found = self.found(AGENT)
        self.assertEqual(len(found), 3)
        self.assertIn(actions, found)
        for line in found:
            self.check([line], REPO, "`epc doctor`", kind=style.NOTE)
        with self.subTest("the workspace's login can bypass it"):
            self.host.agents_bypass = "always"
            failed = [line for line in self.found(AGENT) if line.kind == style.FAILED]
            self.assertEqual(len(failed), 2, failed)
            self.check(failed[:1], "last push")
            self.check(failed[1:], "team")
            self.host.agents_bypass = "never"
        with self.subTest("the account is the workspace's login"):
            self.as_account()
            self.assertEqual(self.found(AGENT), [actions])
        with self.subTest("another account than the workspace's"):
            other = "octo-other"
            self.host.permission(REPO, other, "write")
            found = self.found(other)
            self.assertEqual([line.kind for line in found], [style.NOTE] * 3, found)
            self.assertIn(actions, found)

    def test_an_account_in_the_team_misses_the_limit_where_the_bypass_list_is_hidden(self) -> None:
        self.host.permission(REPO, AGENT, "write")
        self.host.permission(REPO, "octo-other", "write")
        self.host.join_team(ORG, "captains", AGENT)
        self.no_admin()
        page = f"https://github.com/orgs/{ORG}/teams/captains"
        for name, arrange, account in (
            ("the account given", lambda: None, AGENT),
            ("the workspace's, beside another", self.as_account, "octo-other"),
        ):
            with self.subTest(name):
                arrange()
                failed = [line for line in self.found(account) if line.kind == style.FAILED]
                self.check(failed, AGENT, page, "team")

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
                            self.check(failed, reason)
                        if not admin and path != f"/repos/{REPO}":
                            asked = (REPO, "`epc doctor`")
                            self.check(notes, *asked, kind=style.NOTE)
                        else:
                            self.assertEqual(notes, [])

    def test_an_installation_whose_account_has_no_login_is_unread(self) -> None:
        self.no_team()
        self.host.installations[ORG]["permissions"]["administration"] = "write"
        self.host.installations[ORG]["account"] = {"slug": "enterprise", "id": 1}
        failed = [line for line in self.found() if "malformed answer" in line.text]
        self.check(failed, f"{WEB}/settings/installations")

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
                self.check(failed, "the reason", RULES)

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
                    self.check(found, AGENT, role, ACCESS, f"orgs/{ORG}/people")

    def test_a_permission_of_the_installation_counts_until_it_is_gone(self) -> None:
        held = self.host.installations[ORG]["permissions"]
        for name in ("administration", "organization_administration", "members"):
            with self.subTest(name):
                held[name] = "write"
                self.check(self.found(), name, APP_PAGE)
                self.host.deny("/app", 503)
                page = f"{WEB}/settings/installations"
                self.check(self.found(), name, page)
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
        self.check(self.found(), AGENT, page)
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
                self.check(self.found(), FIX, "team")

    def test_a_persons_repo_asks_no_team_and_takes_one_login_that_can_write(self) -> None:
        self.no_team()
        self.as_person()
        self.host.permission(REPO, AGENT, "read")
        self.assertEqual([line.kind for line in self.found(AGENT)], [style.NOTE])
        self.host.permission(REPO, AGENT, "write")
        self.assertEqual(self.found(), [])
        self.check(self.found(AGENT), "app", AGENT, ACCESS)

    def test_an_account_given_that_can_write_to_no_repo_is_named(self) -> None:
        self.host.permission(REPO, AGENT, "read")
        [note] = self.found(AGENT)
        self.assertEqual((note.kind, note.repo, note.limit), (style.NOTE, None, False))
        self.assertIn(AGENT, note.text)

    def test_a_login_of_no_user_is_unread_with_githubs_reason(self) -> None:
        self.as_account()
        self.host.deny(ROLE, 404, f"{AGENT} is not a user")
        self.check(self.found(), f"{AGENT} is not a user", ACCESS)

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
        self.check(self.found(), "`epc doctor`", kind=style.NOTE)

    def test_a_plan_without_rulesets_gives_one_note_and_no_further_read(self) -> None:
        self.host.deny(BRANCH, 403, "Upgrade to GitHub Pro or make this repository public.")
        self.host.requests.clear()
        self.check(self.found(), kind=style.NOTE)
        self.assertEqual(len(self.host.requests), 2)

    def test_a_repo_without_the_kit_has_the_limits_where_the_agents_login_can_write(self) -> None:
        self.kit.unlink()

        def installed_elsewhere() -> None:
            self.host.app(installed=())

        for name, arrange, writes in (
            ("the app", lambda: None, True),
            ("the app elsewhere", installed_elsewhere, False),
            ("an account", self.as_account, True),
            ("an account that reads", lambda: self.as_account("read"), False),
            ("a hidden role", lambda: self.host.deny(ROLE, 403, "the reason"), False),
            ("an unread role", lambda: self.host.deny(ROLE, 500, "the reason"), True),
        ):
            with self.subTest(name):
                arrange()
                self.host.settings(REPO, limits=[APP_ACTOR])
                self.host.team_approval(REPO, 1)
                found = [line for line in self.found() if line.command]
                if writes:
                    self.check(found, "last push", FIX)
                else:
                    self.assertEqual(found, [])

    def test_a_repo_without_the_kit_has_one_note_for_a_user_who_does_not_administer_it(
        self,
    ) -> None:
        self.no_admin()
        in_place = self.found()
        self.host.answers[BRANCH].pop(0)
        self.assertGreater(len(self.found()), 1)
        self.kit.unlink()
        self.check(self.found(), "merge", REPO, kind=style.NOTE)
        self.in_place()
        self.no_admin()
        self.assertEqual(self.found(), in_place)

    def test_no_limit_is_read_of_a_fork_or_without_a_login(self) -> None:
        def broken() -> None:
            folder = Path(os.environ["XDG_CONFIG_HOME"]) / "epicycle"
            (folder / "agent.json").write_text("{")

        arranged: tuple[tuple[str, Callable[[], object]], ...] = (
            ("a fork", lambda: self.host.answers[f"/repos/{REPO}"].update(fork=True)),
            ("no login", lambda: os.environ.update(self.host.env())),
            ("a login whose config fails", broken),
        )
        for name, arrange in arranged:
            with self.subTest(name):
                self.in_place()
                arrange()
                self.assertEqual(self.found(), [])
                self.assertNotIn(BRANCH, self.host.requests)

    def test_a_repo_is_unread_where_the_user_has_no_login(self) -> None:
        del os.environ["GH_TOKEN"]
        self.check(self.found(), REPO, "`gh auth login`")


class FixCase(LimitsCase):
    """`epc doctor --fix`, as the user at a terminal answers it."""

    def fix(
        self,
        *answers: str,
        meanwhile: Callable[[], object] = lambda: None,
        recommended: bool = False,
    ) -> str:
        """What the user reads, who gives one of answers to each question.
        meanwhile: what happens on the host before the last one.
        recommended: as with --recommended."""
        left = list(answers)

        def answer() -> str:
            if len(left) == 1:
                meanwhile()
            return left.pop(0)

        agent.ACCOUNT_USERS.clear()
        out = io.StringIO()
        os.environ["NO_COLOR"] = "1"
        with mock.patch("builtins.input", answer), contextlib.redirect_stdout(out):
            with contextlib.redirect_stderr(out):
                doctor.fix_github(config.load_workspace(self.root), None, recommended)
        self.assertEqual(left, [], out.getvalue())
        return out.getvalue()

    def written(self) -> list[tuple[str, Any]]:
        """The changes on GitHub since the last call."""
        writes = [
            write for write in self.host.writes if not write[0].endswith(("/access_tokens", "/gh"))
        ]
        self.host.writes.clear()
        return writes

    def paths(self) -> list[str]:
        return [path for path, _ in self.written()]

    def three_missing(self) -> None:
        for number in (1, 8):  # what a case before made
            self.host.answers.pop(f"/repos/{REPO}/rulesets/{number}", None)
        self.host.settings(REPO, limits=None, actions_approve=True, workflow_permissions="write")


class FixTest(FixCase):
    """The missing limits, as the user at a terminal has them set."""

    def test_a_new_team_and_one_yes_set_every_missing_limit(self) -> None:
        self.three_missing()
        shown = self.fix("Reviewers", "y")
        for name in ("Reviewers", "alice"):
            self.assertIn(name, shown)
        writes = self.written()
        self.assertEqual(
            writes,
            [
                (TEAMS, {"name": "Reviewers", "privacy": "closed"}),
                (f"{TEAMS}/reviewers/repos/{REPO}", {"permission": "push"}),
                (f"/repos/{REPO}/rulesets", provider.GitHub().agent_ruleset(None, 2)),
                (
                    WORKFLOW,
                    {
                        "default_workflow_permissions": "write",
                        "can_approve_pull_request_reviews": False,
                    },
                ),
            ],
        )
        self.assertEqual(self.found(), [])

    def test_two_repos_of_an_organization_share_the_teams_question(self) -> None:
        other = f"{ORG}/other"
        path = self.root / "epicycle.json"
        data = json.loads(path.read_text())
        data["repos"]["other"] = {"remotes": {"origin": f"https://github.com/{other}.git"}}
        path.write_text(json.dumps(data))
        (self.root / "main" / "other").mkdir()
        self.host.repo(other)
        self.host.settings(other)
        self.host.organization(ORG)
        self.host.app(installed=[REPO, other])
        self.no_team()
        self.fix("Reviewers", "y")
        paths = self.paths()
        self.assertEqual(paths.count(TEAMS), 1)
        for repo in (REPO, other):
            self.assertIn(f"/repos/{repo}/rulesets/0", paths)
            self.assertIn(f"{TEAMS}/reviewers/repos/{repo}", paths)
        self.assertEqual(self.found(), [])

    def test_a_team_that_exists_gets_write_only_where_it_has_less(self) -> None:
        role_path = f"{TEAMS}/captains/repos/{REPO}"
        for role, raised in ((None, True), ("read", True), ("write", False), ("maintain", False)):
            with self.subTest(role):
                self.in_place()
                self.no_team()
                self.host.team_repo(REPO, "captains", role)
                shown = self.fix("Captains", "yes")
                for value in ("alice", f"https://github.com/orgs/{ORG}/teams/captains"):
                    self.assertIn(value, shown)
                self.assertEqual(self.paths(), [role_path] * raised + [RULESET])
                self.assertEqual(self.found(), [])

    def test_a_team_that_cannot_approve_is_refused_and_the_other_limits_are_set(self) -> None:
        def joined() -> None:
            self.host.join_team(ORG, "captains", "Octo-Agent")

        members = f"{TEAMS}/captains/members"

        def empty() -> None:
            self.host.answers[members] = []

        def on_the_second_page() -> None:
            self.host.answers[members] = [hoststub.user(f"user-{n}") for n in range(100)]
            joined()

        def unread() -> None:
            self.host.deny(members, 500, "the reason")

        page = f"https://github.com/orgs/{ORG}/teams/captains"
        for arrange, words in (
            (joined, (AGENT, page)),
            (on_the_second_page, (AGENT, page)),
            (empty, ("captains", page)),
            (unread, ("captains", "the reason")),
        ):
            for name, before, meanwhile in (
                ("before", arrange, lambda: None),
                ("while the question is open", lambda: None, arrange),
            ):
                with self.subTest(arrange.__name__, when=name):
                    self.host.deny(members, None)
                    self.in_place()
                    self.three_missing()
                    self.as_account()
                    before()
                    shown = self.fix("captains", "y", meanwhile=meanwhile)
                    for word in words:
                        self.assertIn(word, shown)
                    writes = self.written()
                    self.assertEqual(
                        [path for path, _ in writes], [f"/repos/{REPO}/rulesets", WORKFLOW]
                    )
                    self.assertEqual(writes[0][1], provider.GitHub().agent_ruleset(None, None))
                    self.check(self.found(), FIX, "team")

    def test_a_team_that_agent_limits_asks_already_is_kept_without_a_question(self) -> None:
        def approved_elsewhere() -> None:
            gate = {**provider.GitHub().agent_ruleset(None, None), "name": "review gate"}
            self.host.create_ruleset(REPO, gate)

        def joined() -> None:
            self.as_account()
            self.host.join_team(ORG, "captains", AGENT)

        whole = provider.GitHub().agent_ruleset(None, 1)
        release = {"ref_name": {"include": ["refs/heads/release"], "exclude": []}}
        both = {"ref_name": {"include": ["refs/heads/release", "~DEFAULT_BRANCH"], "exclude": []}}
        app, admins = {"bypass_actors": [APP_ACTOR]}, {"bypass_actors": [ADMINS]}
        for name, arrange, held, answers, written in (
            ("an app bypasses", lambda: None, app, ["y"], admins),
            ("another branch", lambda: None, {"conditions": release}, ["y"], {"conditions": both}),
            ("only the team's limit is missing", approved_elsewhere, app, ["y"], admins),
            ("the agents' account is in the team", joined, app, ["Reviewers", "y"], None),
        ):
            with self.subTest(name):
                self.in_place()
                self.no_team()
                self.host.update_ruleset(REPO, 0, {**whole, **held})
                arrange()
                self.fix(*answers)
                writes = self.written()
                if written is not None:
                    self.assertEqual(writes, [(RULESET, {**whole, **written})])
                self.assertEqual(self.found(), [])

    def test_a_repo_that_moved_is_changed_under_its_new_name(self) -> None:
        self.host.answers["/repos/alice/consumer"] = self.host.answers[f"/repos/{REPO}"]
        path = self.root / "epicycle.json"
        path.write_text(path.read_text().replace(REPO, "alice/consumer"))
        self.no_team()
        self.fix("captains", "y")
        self.assertEqual(self.paths(), [RULESET])
        self.assertEqual(self.found(), [])

    def test_without_a_yes_nothing_changes(self) -> None:
        self.three_missing()
        for answers in (("Reviewers", "n"), ("Reviewers", ""), ("", "no")):
            with self.subTest(answers):
                self.fix(*answers)
                self.assertEqual(self.written(), [])

    def test_a_ruleset_of_another_name_or_out_of_force_is_left_alone(self) -> None:
        self.host.settings(REPO, limits=[APP_ACTOR])
        self.host.team_approval(REPO, 1)
        ruleset = self.host.answers[RULESET]
        whole = {**ruleset, **provider.GitHub().agent_ruleset(None, None)}

        def excluding(pattern: str, include: str = "~ALL") -> Json:
            return {"conditions": {"ref_name": {"include": [include], "exclude": [pattern]}}}

        # None of them gives the default branch a rule.
        self.host.answers[BRANCH].pop(0)
        for name, fields in (
            ("disabled", {"enforcement": "disabled"}),
            ("only evaluates", {"enforcement": "evaluate"}),
            ("of tags", {"target": "tag"}),
            ("excludes the default branch", excluding("refs/heads/main")),
            ("excludes it by a pattern", excluding("refs/heads/m*")),
            ("excludes it by its keyword", excluding("~DEFAULT_BRANCH")),
            ("excludes and lacks it", excluding("refs/heads/main", "refs/heads/release")),
            ("its rules are not in the answer", {"rules": None}),
        ):
            with self.subTest(name):
                held = {**whole, **fields}
                self.host.answers[RULESET] = {
                    field: value for field, value in held.items() if value is not None
                }
                self.assertEqual(self.fix(), "")
                self.assertEqual(self.written(), [])
                self.check(self.found(), f"{RULES}/0")
        with self.subTest("another name, and an organization's agent limits"):
            self.host.org_ruleset(REPO, "agent limits")
            self.host.settings(REPO, limits=[APP_ACTOR])
            self.host.team_approval(REPO, 1)
            self.host.answers[RULESET]["name"] = "review gate"
            self.fix("y")
            self.assertEqual(self.paths(), [f"/repos/{REPO}/rulesets"])
            self.assertEqual(self.found(), [])

    def test_the_second_limit_and_a_user_who_is_no_admin_get_no_change(self) -> None:
        self.as_account("admin")
        self.assertEqual((self.fix(), self.written()), ("", []))
        self.check(self.found(), ACCESS)
        self.in_place()
        self.three_missing()
        self.no_admin()
        self.assertEqual((self.fix(), self.written()), ("", []))

    def test_a_change_that_is_no_longer_due_or_was_not_listed_is_not_made(self) -> None:
        self.three_missing()

        def team() -> None:
            self.host.team_approval(REPO, 1, ruleset=8)

        def workflow() -> None:
            self.host.answers[WORKFLOW]["can_approve_pull_request_reviews"] = False

        def ruleset() -> None:
            self.host.create_ruleset(REPO, provider.GitHub().agent_ruleset(None, 1))

        def bypassed_ruleset() -> None:
            held = provider.GitHub().agent_ruleset(None, 1)
            self.host.create_ruleset(REPO, {**held, "bypass_actors": [APP_ACTOR]})

        rulesets = f"/repos/{REPO}/rulesets"
        role = f"{TEAMS}/reviewers/repos/{REPO}"
        for meanwhile, paths, missing in (
            (workflow, [TEAMS, role, rulesets], 0),
            (ruleset, [WORKFLOW], 0),
            (bypassed_ruleset, [WORKFLOW], 2),
            (team, [rulesets, WORKFLOW], 0),
        ):
            with self.subTest(meanwhile.__name__):
                self.in_place()
                self.three_missing()
                self.fix("Reviewers", "y", meanwhile=meanwhile)
                self.assertEqual(self.paths(), paths)
                self.assertEqual(len(self.found()), missing)

    def test_a_refused_change_is_named_with_its_reason_and_the_others_are_made(self) -> None:
        rulesets, role = f"/repos/{REPO}/rulesets", f"{TEAMS}/reviewers/repos/{REPO}"
        for path, paths, team in (
            (TEAMS, [TEAMS, rulesets, WORKFLOW], None),
            (role, [TEAMS, role, rulesets, WORKFLOW], None),
            (rulesets, [TEAMS, role, rulesets, WORKFLOW], 2),
            (WORKFLOW, [TEAMS, role, rulesets, WORKFLOW], 2),
        ):
            with self.subTest(path):
                self.in_place()
                self.three_missing()
                self.host.refuse(path, 409)
                lines = [line for line in self.fix("Reviewers", "y").splitlines() if "409" in line]
                self.assertEqual(len(lines), 1, lines)
                self.assertIn("refused", lines[0])
                writes = self.written()
                self.assertEqual([written for written, _ in writes], paths)
                asked = provider.GitHub().agent_ruleset(None, team)
                self.assertIn((rulesets, asked), writes)
                self.host.refuse(path, None)

    def test_a_scope_that_the_login_lacks_is_named_by_the_command_that_adds_it(self) -> None:
        self.three_missing()
        del os.environ["GH_TOKEN"]
        self.host.stored = "token"
        headers = {"X-OAuth-Scopes": "repo", "X-Accepted-OAuth-Scopes": "read:org"}
        self.host.deny(TEAMS, 403, headers=headers)
        self.assertIn("`gh auth refresh -h github.com -s read:org`", self.fix("y"))
        self.assertEqual(self.paths(), [f"/repos/{REPO}/rulesets", WORKFLOW])
        self.host.deny(TEAMS, None)
        self.host.refuse(TEAMS, 403, {**headers, "X-Accepted-OAuth-Scopes": "write:org"})
        self.assertIn("`gh auth refresh -h github.com -s write:org`", self.fix("Reviewers", "y"))

    def test_a_team_whose_role_cannot_be_read_is_not_asked(self) -> None:
        self.three_missing()
        self.host.deny(f"{TEAMS}/captains/repos/{REPO}", 500, "the reason")
        self.assertIn("the reason", self.fix("captains", "y"))
        written = self.written()
        self.assertIn(
            (f"/repos/{REPO}/rulesets", provider.GitHub().agent_ruleset(None, None)), written
        )

    def test_the_agents_account_changes_nothing_and_is_told_the_login_to_switch_to(self) -> None:
        self.as_account()
        path = self.root / "epicycle.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "user": "alice"}))
        self.host.gh_users["alice"] = "gho_alice"
        del os.environ["GH_TOKEN"]
        self.host.stored = self.host.gh_users[AGENT]
        self.no_admin()
        with self.subTest("only a note"):
            self.assertEqual(self.fix(), "")
        self.three_missing()
        for admin in (False, True):
            with self.subTest(admin=admin):
                self.host.answers[f"/repos/{REPO}"]["permissions"]["admin"] = admin
                self.assertIn("`gh auth switch --user alice`", self.fix())
                self.assertEqual(self.written(), [])
        self.host.deny("/user", 403)
        self.assertIn("failed: ", self.fix())
        self.assertEqual(self.written(), [])

    def test_the_questions_escape_what_the_host_and_the_user_name(self) -> None:
        self.no_team()
        self.host.add_team(ORG, 2, "leads", "Leads\n\u202e", ["carol"])
        shown = self.fix("New\u202e", "n")
        self.assertIn(r"Leads\n\u202e", shown)
        self.assertIn(r"New\u202e", shown)
        self.assertTrue(shown.replace("\n", "").isprintable())


class SettingsFixTest(FixCase):
    """The recommended settings, as the user at a terminal has them set."""

    REPO_PATH = f"/repos/{REPO}"
    SENT = {"delete_branch_on_merge": True, "allow_auto_merge": True}

    def lacking(self) -> None:
        self.host.answers[self.REPO_PATH].update(dict.fromkeys(self.SENT, False))

    def test_fix_alone_writes_no_setting_and_marks_no_line(self) -> None:
        self.three_missing()
        self.lacking()
        shown = self.fix("captains", "y")
        self.assertNotIn(self.REPO_PATH, self.paths())
        self.assertNotIn("required: ", shown)
        self.assertNotIn("recommended: ", shown)

    def test_with_the_limits_in_place_the_settings_are_listed_and_set(self) -> None:
        self.lacking()
        shown = self.fix("y", recommended=True)
        self.assertEqual(shown.count("recommended: "), 2, shown)
        self.assertEqual(self.written(), [(self.REPO_PATH, {name: True}) for name in self.SENT])

    def test_a_no_writes_nothing_and_names_the_run_for_the_required_changes_alone(
        self,
    ) -> None:
        self.three_missing()
        self.lacking()
        shown = self.fix("captains", "n", recommended=True)
        self.assertEqual(self.written(), [])
        self.assertIn(FIX, shown)
        self.in_place()
        self.lacking()
        self.assertNotIn(FIX, self.fix("n", recommended=True))
        self.assertEqual(self.written(), [])

    def test_a_refused_limit_or_setting_is_named_and_the_others_are_made(self) -> None:
        rulesets = f"/repos/{REPO}/rulesets"
        for path, refused in ((rulesets, 1), (self.REPO_PATH, 2)):
            with self.subTest(path):
                self.three_missing()
                self.lacking()
                self.host.refuse(path, 409)
                shown = self.fix("captains", "y", recommended=True)
                lines = [line for line in shown.splitlines() if "409" in line]
                self.assertEqual(len(lines), refused, shown)
                self.assertIn("refused", lines[0])
                paths = self.paths()
                for other in (rulesets, WORKFLOW, self.REPO_PATH):
                    self.assertIn(other, paths)
                self.host.refuse(path, None)

    def test_a_setting_set_while_the_question_is_open_is_not_written_again(self) -> None:
        self.lacking()

        def meanwhile() -> None:
            self.host.answers[self.REPO_PATH]["allow_auto_merge"] = True

        self.fix("y", meanwhile=meanwhile, recommended=True)
        self.assertEqual(self.written(), [(self.REPO_PATH, {"delete_branch_on_merge": True})])

    def test_the_recommended_changes_are_those_of_a_repo_with_the_kit_that_the_user_administers(
        self,
    ) -> None:
        answer = self.host.answers[self.REPO_PATH]
        methods = {
            "allow_squash_merge": True,
            "allow_merge_commit": False,
            "allow_rebase_merge": True,
        }
        for name, fields, kit, sent in (
            ("lacks a part of the merge methods", {}, True, [{"allow_rebase_merge": False}]),
            ("without the kit", {}, False, []),
            ("a fork", {"fork": True}, True, []),
            ("not administered", {"permissions": {"admin": False, "push": True}}, True, []),
        ):
            with self.subTest(name):
                self.in_place()
                answer = self.host.answers[self.REPO_PATH]
                answer.update(methods, **fields)
                self.kit.unlink(missing_ok=True)
                if kit:
                    self.kit.write_text("{}")
                changes = doctor.settings_in_reach(config.load_workspace(self.root), {}).changes
                self.assertEqual([change.request[2] for change in changes], sent)
                self.assertEqual([change.recommended for change in changes], [True] * len(sent))
        self.assertEqual(self.written(), [])

    def test_an_adoption_merged_on_github_alone_gets_its_settings(self) -> None:
        self.kit.unlink()
        self.host.file(REPO, "epicycle.json", "{}")
        self.lacking()
        self.fix("y", recommended=True)
        self.assertEqual(self.written(), [(self.REPO_PATH, {name: True}) for name in self.SENT])

    def test_a_repo_without_its_primary_checkout_gets_its_settings_and_limits(self) -> None:
        shutil.rmtree(self.kit.parent)
        self.host.file(REPO, "epicycle.json", "{}")
        self.three_missing()
        self.lacking()
        self.fix("captains", "y", recommended=True)
        written = self.written()
        self.assertIn(f"/repos/{REPO}/rulesets", [path for path, _ in written])
        for name in self.SENT:
            self.assertIn((self.REPO_PATH, {name: True}), written)

    def test_the_agents_account_sets_no_setting_and_is_told_the_login_to_switch_to(self) -> None:
        self.as_account()
        path = self.root / "epicycle.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "user": "alice"}))
        self.host.gh_users["alice"] = "gho_alice"
        del os.environ["GH_TOKEN"]
        self.host.stored = self.host.gh_users[AGENT]
        self.lacking()
        self.no_admin()
        self.assertIn("`gh auth switch --user alice`", self.fix(recommended=True))
        self.assertEqual(self.written(), [])

    def test_a_user_who_administers_no_repo_is_asked_nothing(self) -> None:
        self.lacking()
        self.no_admin()
        self.assertEqual((self.fix(recommended=True), self.written()), ("", []))

    def test_a_private_repo_whose_plan_lacks_rulesets_is_not_offered_auto_merge(self) -> None:
        self.lacking()
        self.host.answers[self.REPO_PATH]["private"] = True
        self.host.deny(BRANCH, 403, "Upgrade to GitHub Pro or make this repository public")
        workspace = config.load_workspace(self.root)
        _, missing, *_ = doctor.recommendations(workspace, "consumer", {})
        self.assertEqual([flags for flags, _ in missing], ["--delete-branch-on-merge"])
        self.fix("y", recommended=True)
        self.assertEqual(self.written(), [(self.REPO_PATH, {"delete_branch_on_merge": True})])

    def test_a_setting_that_github_answers_unchanged_is_not_reported_as_made(self) -> None:
        self.lacking()
        self.host.server.patches[self.REPO_PATH] = lambda data: (
            200,
            self.host.answers[self.REPO_PATH],
        )
        shown = self.fix("y", recommended=True)
        lines = [line for line in shown.splitlines() if "does not show it" in line]
        self.assertEqual(len(lines), 2, shown)
        self.assertNotIn("made: owner", shown.replace("not made: ", ""))


class RequiredChecksFixTest(FixCase):
    """The ruleset that requires the repo's checks, as the user at a terminal has it created."""

    RULESETS = f"/repos/{REPO}/rulesets"
    CREATED = {
        "name": "required checks",
        "target": "branch",
        "enforcement": "active",
        "bypass_actors": [],
        "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
        "rules": [
            {
                "type": "required_status_checks",
                "parameters": {
                    "strict_required_status_checks_policy": False,
                    "required_status_checks": [{"context": "test", "integration_id": 15368}],
                },
            }
        ],
    }

    def setUp(self) -> None:
        super().setUp()
        add_workflow(self.kit.parent, init=True)
        # For the read of the workflows.
        os.environ["PATH"] += os.pathsep + ENV["PATH"]
        self.host.answers[f"/repos/{REPO}/branches/main"] = {
            "protection": {"required_status_checks": {"contexts": []}}
        }
        self.merged(1)

    def merged(self, number: int, conclusion: str = "success") -> None:
        self.host.pull(REPO, number, "alice", merged=True)
        self.host.check_run(REPO, f"{number:040x}", "test", conclusion=conclusion)

    def test_one_yes_creates_the_ruleset_and_the_next_run_lists_nothing(self) -> None:
        limits = dict(self.host.answers[RULESET])
        shown = self.fix("y", recommended=True)
        self.assertIn("`test`", shown)
        self.assertEqual(self.written(), [(self.RULESETS, self.CREATED)])
        self.assertEqual(self.host.answers[RULESET], limits)
        self.assertEqual(self.fix(recommended=True), "")

    def test_the_checks_are_listed_as_recommended_and_made_after_the_limits(self) -> None:
        self.three_missing()
        self.host.answers[f"/repos/{REPO}"]["delete_branch_on_merge"] = False
        shown = self.fix("captains", "y", recommended=True)
        (line,) = [line for line in shown.splitlines() if "`test`" in line and "made" not in line]
        self.assertTrue(line.strip().startswith("recommended: "), line)
        written = self.written()
        self.assertEqual(written[-1], (self.RULESETS, self.CREATED))
        self.assertEqual([path for path, _ in written].count(self.RULESETS), 2)

    def test_fix_alone_and_a_no_create_no_ruleset(self) -> None:
        self.host.requests.clear()
        self.assertEqual(self.fix(), "")
        self.assertFalse([path for path in self.host.requests if "/pulls" in path])
        self.assertIn("`test`", self.fix("n", recommended=True))
        self.assertEqual(self.written(), [])

    def test_a_change_of_the_checks_while_the_question_is_open_creates_nothing(self) -> None:
        required = {
            "type": "required_status_checks",
            "parameters": {"required_status_checks": [{"context": "ci"}]},
            "ruleset_id": 9,
        }
        rules = list(self.host.answers[BRANCH])
        for name, meanwhile in (
            ("a check is required", lambda: self.host.answers.update({BRANCH: [*rules, required]})),
            ("one more PR passed", lambda: self.merged(2)),
            ("a PR failed the check", lambda: self.merged(3, "failure")),
        ):
            with self.subTest(name):
                self.host.pulls[REPO].clear()
                self.host.answers[BRANCH] = rules
                self.merged(1)
                self.fix("y", meanwhile=meanwhile, recommended=True)
                self.assertEqual(self.written(), [])

    def test_an_answer_without_what_was_sent_is_not_reported_as_made(self) -> None:
        for name, differs in (
            ("without the rule", {"rules": []}),
            ("with a bypass", {"bypass_actors": [ADMINS]}),
        ):
            with self.subTest(name):

                def answered(data: Json, differs: Json = differs) -> tuple[int, Json]:
                    return 201, {**data, "id": 5, **differs}

                self.host.server.posts[self.RULESETS] = answered
                shown = self.fix("y", recommended=True)
                self.assertIn("not made: ", shown)
                self.assertNotIn("made: owner", shown.replace("not made: ", ""))

    def test_an_adoption_merged_on_github_alone_gets_the_ruleset(self) -> None:
        self.kit.unlink()
        for name, text, unread in (
            ("a check.feature", '{"check": {"task": "true", "feature": "make all"}}', []),
            ("not valid", "{", ["consumer"]),
        ):
            with self.subTest(name):
                self.host.file(REPO, "epicycle.json", text)
                found = doctor.settings_in_reach(config.load_workspace(self.root), {})
                self.assertEqual((found.changes, list(found.unread)), ([], unread))
        self.host.file(REPO, "epicycle.json", "{}")
        self.fix("y", recommended=True)
        self.assertEqual(self.written(), [(self.RULESETS, self.CREATED)])

    def test_the_epicycle_json_on_github_decides_over_an_older_one_here(self) -> None:
        ws = config.load_workspace(self.root)
        self.assertEqual(len(doctor.settings_in_reach(ws, {}).changes), 1)
        self.host.file(REPO, "epicycle.json", '{"check": {"task": "true", "feature": "make all"}}')
        self.assertEqual(doctor.settings_in_reach(ws, {}).changes, [])

    def test_a_failed_read_of_the_checks_keeps_the_settings_and_names_the_repo(self) -> None:
        self.host.answers[f"/repos/{REPO}"]["delete_branch_on_merge"] = False
        for name, arrange in (
            ("refused", lambda: self.host.deny(f"/repos/{REPO}/pulls", 500, "the reason")),
            ("malformed", lambda: self.host.answers.update({self.RULESETS: [{}]})),
        ):
            with self.subTest(name):
                self.host.deny(f"/repos/{REPO}/pulls", None)
                arrange()
                found = doctor.settings_in_reach(config.load_workspace(self.root), {})
                self.assertEqual([change.request[0] for change in found.changes], ["PATCH"])
                self.assertEqual(list(found.unread), ["consumer"])


class RulesetTest(unittest.TestCase):
    HOST = provider.GitHub()

    def asked(self, team: int, patterns: list[str], approvals: int) -> Json:
        return {
            "file_patterns": patterns,
            "minimum_approvals": approvals,
            "reviewer": {"id": team, "type": "Team"},
        }

    def test_a_new_ruleset_asks_all_that_the_limits_need(self) -> None:
        parameters = {**hoststub.APPROVAL, "required_reviewers": [self.asked(7, ["*"], 1)]}
        self.assertEqual(
            self.HOST.agent_ruleset(None, 7),
            {
                "name": "agent limits",
                "target": "branch",
                "enforcement": "active",
                "bypass_actors": [
                    {"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "pull_request"}
                ],
                "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
                "rules": [
                    {"type": "pull_request", "parameters": parameters},
                    {"type": "deletion"},
                    {"type": "non_fast_forward"},
                ],
            },
        )

    def test_a_correction_adds_what_the_ruleset_lacks_and_keeps_the_rest(self) -> None:
        whole = self.HOST.agent_ruleset(None, None)
        pull = whole["rules"][0]["parameters"]
        others = [self.asked(9, ["*"], 1), self.asked(1, ["src/*"], 1)]
        owners = [{"actor_type": "OrganizationAdmin", "bypass_mode": "always"}]
        always = [{**ADMINS, "bypass_mode": "always"}]
        two = {"type": "pull_request", "parameters": {"required_approving_review_count": 2}}

        def names(*include: str) -> Json:
            return {"ref_name": {"include": list(include), "exclude": ["refs/heads/x"]}}

        def rules(**parameters: object) -> list[Json]:
            return [{"type": "pull_request", "parameters": {**pull, **parameters}}]

        rest = whole["rules"][1:]
        # (name, a field, as it is, as it is written)
        for name, field, held, written in (
            ("another rule", "rules", [{"type": "update"}], [{"type": "update"}, *whole["rules"]]),
            (
                "two approvals, neither of the last push nor dismissed",
                "rules",
                [two],
                [*rules(required_approving_review_count=2), *rest],
            ),
            (
                "a stricter parameter",
                "rules",
                rules(require_code_owner_review=True, allowed_merge_methods=["merge"]),
                [*rules(require_code_owner_review=True, allowed_merge_methods=["merge"]), *rest],
            ),
            (
                "the extra approval",
                "rules",
                [*rules(require_extra_approval_for_unattributed_changes=True), *rest],
                None,
            ),
            (
                "another team",
                "rules",
                rules(required_reviewers=others),
                [*rules(required_reviewers=others), *rest],
            ),
            ("the default branch", "conditions", names("~DEFAULT_BRANCH", "refs/heads/r"), None),
            ("every branch", "conditions", names("~ALL"), None),
            (
                "another branch",
                "conditions",
                names("refs/heads/r"),
                names("refs/heads/r", "~DEFAULT_BRANCH"),
            ),
            ("nobody bypasses", "bypass_actors", [], None),
            ("admins bypass", "bypass_actors", always + owners, None),
            ("the write role", "bypass_actors", [*always, WRITE_ROLE], [ADMINS]),
            ("an app", "bypass_actors", [APP_ACTOR], [ADMINS]),
        ):
            with self.subTest(name):
                found = self.HOST.agent_ruleset({"id": 3, **whole, field: held}, None)
                self.assertEqual(found, {**whole, field: held if written is None else written})

    def test_a_team_is_added_beside_the_others_and_asked_once(self) -> None:
        whole = self.HOST.agent_ruleset(None, None)
        other = self.asked(9, ["*"], 2)
        for held, written in (
            ([other], [other, self.asked(1, ["*"], 1)]),
            ([self.asked(1, ["src/*"], 1)], [self.asked(1, ["src/*"], 1), self.asked(1, ["*"], 1)]),
            ([self.asked(1, ["*"], 0), other], [other, self.asked(1, ["*"], 1)]),
            ([self.asked(1, ["*"], 2)], [self.asked(1, ["*"], 2)]),
        ):
            with self.subTest(held):
                parameters = {**whole["rules"][0]["parameters"], "required_reviewers": held}
                rules = [{"type": "pull_request", "parameters": parameters}]
                found = self.HOST.agent_ruleset({**whole, "rules": rules}, 1)
                self.assertEqual(found["rules"][0]["parameters"]["required_reviewers"], written)

    def test_the_line_names_only_what_a_correction_changes(self) -> None:
        whole = self.HOST.agent_ruleset(None, None)
        self.assertEqual(self.HOST.agent_ruleset(whole, None), whole)
        for field, held, word in (
            ("bypass_actors", [APP_ACTOR], "bypass"),
            ("conditions", {}, "default branch"),
            ("rules", whole["rules"][1:], "approval"),
            ("rules", whole["rules"][:1], "force push"),
        ):
            with self.subTest(word):
                old = {**whole, field: held}
                line = self.HOST.ruleset_line(REPO, old, self.HOST.agent_ruleset(old, None), None)
                for other in ("bypass", "default branch", "approval", "force push"):
                    self.assertEqual(other in line, other == word, line)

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
                team = self.HOST.find_team(teams, name)
                self.assertEqual(team.number if team else None, number)


class DoctorFixTest(DoctorCase):
    """epc doctor --fix, run as a command."""

    def setUp(self) -> None:
        super().setUp()
        self.organization()
        self.host.settings(REPO, limits=None, actions_approve=True)
        self.command = [
            str(release_epc(tmp(), self.release)),
            "doctor",
            "--fix",
        ]

    def test_at_a_terminal_it_asks_and_its_exit_status_is_that_of_the_limits(self) -> None:
        self.host.refuse(WORKFLOW, 409)
        env = {**self.env, "NO_COLOR": "1"}
        code, shown, failed = on_terminal(self.command, self.ws, env, ["captains\n", "y\n"])
        self.assertEqual(code, 1, shown)
        self.assertIn("409", failed)
        self.host.refuse(WORKFLOW, None)
        code, shown, failed = on_terminal(self.command, self.ws, env, ["y\n"])
        self.assertEqual((code, failed), (0, ""), shown)

    def test_one_yes_sets_the_limits_and_then_the_settings(self) -> None:
        self.host.answers[f"/repos/{REPO}"].update(
            delete_branch_on_merge=False, allow_auto_merge=False
        )
        env = {**self.env, "NO_COLOR": "1"}
        command = [*self.command, "--recommended"]
        code, shown, failed = on_terminal(command, self.ws, env, ["captains\n", "y\n"])
        self.assertEqual((code, failed), (0, ""), shown)
        marks = [
            line.split()[0]
            for line in shown.splitlines()
            if line.lstrip().startswith(("required: ", "recommended: "))
        ]
        self.assertEqual(marks, sorted(marks, reverse=True), shown)
        self.assertEqual(marks.count("recommended:"), 2, shown)
        self.assertIn("required:", marks)
        paths = [path for path, _ in self.host.writes]
        self.assertEqual(paths[-2:], [f"/repos/{REPO}"] * 2)
        self.assertNotIn(f"/repos/{REPO}", paths[:-2])
        self.assertNotIn("recommendation", shown)

    def test_an_agent_session_and_a_missing_terminal_change_nothing_on_github(self) -> None:
        # An agent session has the user's token from gh alone.
        self.host.stored = "token"
        self.env["PATH"] = f"{self.host.cli(self.dir)}:{self.env['PATH']}"
        primary = self.ws / "main" / "consumer"
        for name, options, limits in (
            ("an agent session", [], True),
            ("no terminal", [], True),
            ("an agent session", ["--recommended"], True),
            ("no terminal", ["--recommended"], True),
            ("no terminal", ["--account", "octo-agent"], True),
            ("an agent session", ["--recommended"], False),
        ):
            with self.subTest(name, options=options, limits=limits):
                if not limits:
                    self.host.settings(REPO)
                    self.host.team_approval(REPO, 1)
                    self.host.answers[f"/repos/{REPO}"]["delete_branch_on_merge"] = False
                command = [*self.command, *options]
                asked = " ".join(["epc doctor --fix", *options])
                git("config", "--remove-section", "hook.epc-pre-commit", cwd=primary)
                if name == "no terminal":
                    run = subprocess.run(
                        command,
                        cwd=self.ws,
                        env=self.env,
                        input="captains\ny\n",
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    code, shown = run.returncode, run.stdout
                else:
                    env = {**self.env, "EPICYCLE_AGENT": "1"}
                    code, shown, failed = on_terminal(command, self.ws, env, ["captains\n", "y\n"])
                    shown += failed
                self.assertEqual(code, int(limits), shown)
                self.assertIn(f"ask the user to run `{asked}`", shown)
                self.assertLessEqual({path for path, _ in self.host.writes}, {"/stub/gh"})
                self.assertEqual(hooks.problems(primary), [])

    def test_an_agent_session_and_a_missing_terminal_create_no_ruleset_for_the_checks(
        self,
    ) -> None:
        self.host.settings(REPO)
        self.host.team_approval(REPO, 1)
        add_workflow(self.ws / "main" / "consumer")
        self.host.pull(REPO, 1, "alice", merged=True)
        self.host.check_run(REPO, f"{1:040x}", "test")
        self.host.answers[f"/repos/{REPO}/branches/main"] = {
            "protection": {"required_status_checks": {"contexts": []}}
        }
        # An agent session has the user's token from gh alone.
        self.host.stored = "token"
        self.env["PATH"] = f"{self.host.cli(self.dir)}:{self.env['PATH']}"
        command = [*self.command, "--recommended"]
        for name, extra in (("no terminal", {}), ("an agent session", {"EPICYCLE_AGENT": "1"})):
            with self.subTest(name):
                run = subprocess.run(
                    command,
                    cwd=self.ws,
                    env={**self.env, **extra},
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertIn("ask the user to run `epc doctor --fix --recommended`", run.stdout)
                self.assertLessEqual({path for path, _ in self.host.writes}, {"/stub/gh"})

    def test_without_a_terminal_only_the_agents_login_is_taken_to_hide_who_administers(
        self,
    ) -> None:
        self.host.settings(REPO)
        self.host.team_approval(REPO, 1)
        answer = self.host.answers[f"/repos/{REPO}"]
        answer["delete_branch_on_merge"] = False
        answer["permissions"]["admin"] = False
        for login, named in (("octo-agent", True), ("alice", False)):
            with self.subTest(login):
                self.host.account(login, "token")
                run = subprocess.run(
                    [*self.command, "--recommended"],
                    cwd=self.ws,
                    env=self.env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual("ask the user to run" in run.stdout, named, run.stdout)

    def test_a_failed_read_of_a_repo_adopted_on_github_alone_is_named(self) -> None:
        self.host.answers[f"/repos/{REPO}"]["delete_branch_on_merge"] = False
        (self.ws / "main" / "consumer" / "epicycle.json").unlink()
        self.host.deny(f"/repos/{REPO}/contents/epicycle.json", 500, "the reason")
        command = [*self.command, "--recommended"]
        _, shown, failed = on_terminal(command, self.ws, self.env, ["captains\n", "n\n"])
        run = subprocess.run(
            command,
            cwd=self.ws,
            env=self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        )
        for name, output in (("a terminal", shown + failed), ("none", run.stdout + run.stderr)):
            with self.subTest(name):
                lines = [line for line in output.splitlines() if "the reason" in line]
                self.assertEqual(len(lines), 1, output)
                self.assertIn(REPO, lines[0])

    def test_a_repo_that_cannot_be_read_is_named_once(self) -> None:
        self.host.deny(f"/repos/{REPO}", 500, "the reason")
        for options in ([], ["--recommended"]):
            with self.subTest(options=options):
                code, shown, failed = on_terminal([*self.command, *options], self.ws, self.env)
                self.assertEqual(code, 1)
                lines = [line for line in (shown + failed).splitlines() if "the reason" in line]
                self.assertEqual(len([line for line in lines if "whether" not in line]), 1, lines)


class UnreadSettingsTest(LimitsCase):
    def test_a_repo_that_a_finding_names_with_another_time_is_not_named_again(self) -> None:
        workspace = config.load_workspace(self.root)
        first, second = (
            provider.HostError("403 Forbidden", 403, headers={"Retry-After": wait})
            for wait in ("60", "90")
        )
        self.assertNotEqual(str(first), str(second))
        held = style.Finding(style.FAILED, f"cannot read {REPO}: {second}", "consumer")
        self.assertEqual(doctor.unread_settings(workspace, {"consumer": first}, [held]), [])
        [note] = doctor.unread_settings(workspace, {"consumer": first}, [])
        self.assertIn(REPO, note.text)


class RemarksTest(LimitsCase):
    def remarks(self) -> list[style.Finding]:
        return doctor.remarks(config.load_workspace(self.root), "consumer", {})

    def test_issues_off_are_named_with_the_command_that_turns_them_on(self) -> None:
        self.host.answers[f"/repos/{REPO}"]["has_issues"] = False
        for name, fork, kit in (
            ("a repo", False, True),
            ("a fork", True, True),
            ("a fork without epicycle.json", True, False),
        ):
            with self.subTest(name):
                self.host.answers[f"/repos/{REPO}"]["fork"] = fork
                if not kit:
                    self.kit.unlink()
                [line] = self.remarks()
                command = f"gh repo edit {REPO} --enable-issues"
                self.assertEqual((line.kind, line.command), (style.NEEDS, command))
                self.assertIn(f"`{command}`", line.text)
                with mock.patch.object(style, "ask", lambda step: f"ask the user to {step}"):
                    [line] = self.remarks()
                self.assertIn(f"ask the user to run `{command}`", line.text)
        self.host.answers[f"/repos/{REPO}"]["fork"] = False
        self.assertEqual(self.remarks(), [])

    def test_the_secrets_of_the_repo_and_of_each_environment_open_to_other_branches_count(
        self,
    ) -> None:
        for name, policies, protected, count in (
            ("anywhere", None, False, 2),
            ("protected", None, True, 2),
            ("branches", [("main", "branch"), ("release/*", "branch")], False, 2),
            ("tags", [("main", "branch"), ("v*", "tag")], False, 2),
            ("production", [("main", "branch")], False, 1),
        ):
            with self.subTest(name):
                self.host.repo(REPO)
                self.host.secret(REPO, "TOKEN")
                self.host.environment(REPO, name, policies, protected)
                self.host.secret(REPO, "DEPLOY", name)
                [line] = self.remarks()
                self.assertEqual(line.kind, style.NOTE)
                self.assertIn(f" {count} Actions secret", line.text)

    def test_a_secret_of_the_organization_shared_with_the_repo_counts(self) -> None:
        self.host.secret(REPO, "SHARED", organization=True)
        [line] = self.remarks()
        self.assertIn(" 1 Actions secret ", line.text)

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
