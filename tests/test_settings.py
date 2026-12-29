"""epc doctor's read of each repo's settings on its code host, and epc doctor --fix's changes."""

from __future__ import annotations

import json
import os
import pty
import shutil
import subprocess
import threading
import unittest
from collections.abc import Sequence
from typing import Any

import hoststub
import test_epicycle
from hoststub import HostStub
from test_doctor import HostCase
from test_doctor import drain
from test_doctor import on_terminal
from test_epicycle import git
from test_epicycle import release_epc
from test_provider import REPO
from test_provider import SessionCase

from epicycle import hooks
from epicycle import provider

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


def differing(host: HostStub, **fields: Any) -> None:
    fields.setdefault("limits", None)
    host.settings(REPO, actions_approve=True, **fields)


class SettingsCase(HostCase):
    def leave_kit(self) -> None:
        primary = self.ws / "main" / "consumer"
        git("rm", "-q", "epicycle.json", cwd=primary)
        git("commit", "-qm", "chore: leave epicycle", cwd=primary)
        self.harness(primary)


class SettingsTest(SettingsCase):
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
        self.host.settings(REPO)
        self.host.deny(f"/repos/{REPO}/rulesets/0", 403, "Must have admin rights to Repository.")
        self.assertEqual(
            self.doctor(),
            [
                f"epc doctor: needs user: main/consumer: cannot read some settings of {REPO}: "
                "agent limits: only a token with admin access can read these settings"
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
        self.host.settings(REPO)
        self.host.deny(f"/repos/{REPO}/rules/branches/main", 503)
        [line] = self.doctor()
        self.assertTrue(
            line.startswith(
                f"epc doctor: note: main/consumer: cannot read some settings of {REPO}: agent limits: 503 "
            ),
            line,
        )

    def test_epc_doctor_notes_the_secrets_that_workflows_on_other_branches_read(self) -> None:
        self.host.settings(REPO)
        for name in ("TOKEN", "KEY"):
            self.host.secret(REPO, name)
        self.host.environment(REPO, "anywhere")
        self.host.environment(REPO, "production", [("main", "branch")])
        for name in ("anywhere", "production"):
            self.host.secret(REPO, "DEPLOY", name)
        [line] = self.doctor()
        self.assertTrue(line.startswith("epc doctor: note: main/consumer: "), line)
        self.assertIn(" 3 Actions secrets ", line)

    def test_epc_doctor_names_issues_off_with_the_command_that_turns_them_on(self) -> None:
        for name, fork, kit in (
            ("a repo", False, True),
            ("a fork", True, True),
            ("a fork without epicycle.json", True, False),
        ):
            with self.subTest(name):
                # A fork's other settings give no line.
                limits = None if fork else [hoststub.ADMIN_ROLE]
                self.host.settings(
                    REPO, limits=limits, actions_approve=fork, fork=fork, has_issues=False
                )
                if not kit:
                    self.leave_kit()
                [line] = self.doctor()
                self.assertTrue(line.startswith("epc doctor: needs user: main/consumer: "), line)
                self.assertIn(f"`gh repo edit {REPO} --enable-issues`", line)


class SessionSettingsTest(SessionCase):
    def test_settings_names_a_plan_without_the_rulesets_api_in_one_line(
        self,
    ) -> None:
        self.host.settings(REPO)
        for path in (
            f"/repos/{REPO}/rules/branches/main",
            f"/repos/{REPO}/rulesets",
        ):
            self.host.deny(
                path,
                403,
                "Upgrade to GitHub Pro or make this repository public to enable this feature.",
            )
        self.assertEqual(
            self.differs(),
            [
                f"cannot read some settings of {REPO}: agent limits: the repository's plan "
                "lacks the API; upgrade the plan or make the repository public"
            ],
        )

    def test_settings_counts_the_secrets_of_each_environment_open_to_another_branch(self) -> None:
        for name, policies, protected, count in (
            ("anywhere", None, False, 1),
            ("protected", None, True, 1),
            ("branches", [("main", "branch"), ("release/*", "branch")], False, 1),
            ("tags", [("main", "branch"), ("v*", "tag")], False, 1),
            ("production", [("main", "branch")], False, 0),
        ):
            with self.subTest(name):
                self.host.repo(REPO)
                self.host.environment(REPO, name, policies, protected)
                self.host.secret(REPO, "DEPLOY", name)
                self.assertEqual(self.session.open_secrets(REPO, "main"), count)

    def test_settings_gives_no_line_for_secrets_the_host_does_not_show(self) -> None:
        self.host.settings(REPO)
        self.host.secret(REPO, "TOKEN")
        self.host.environment(REPO, "release", [("v*", "tag")])
        self.host.secret(REPO, "DEPLOY", "release")
        environment = f"/repos/{REPO}/environments/release"
        self.host.deny(f"/repos/{REPO}/actions/secrets", 403)
        for path in (
            f"/repos/{REPO}/environments",
            f"{environment}/secrets",
            f"{environment}/deployment-branch-policies",
        ):
            with self.subTest(path):
                self.host.deny(path, 403)
                found = self.session.settings(REPO)
                self.assertEqual((found.notes, found.unread), ((), ()))
                self.host.deny(path, None)
        with self.subTest("a malformed answer"):
            self.host.answers[f"/repos/{REPO}/environments"] = {"environments": [{"id": 1}]}
            found = self.session.settings(REPO)
            self.assertEqual((found.notes, found.unread), ((), ()))

    LIMITS = (
        f"{REPO}'s main has no rule requiring an approval of a PR's last push "
        "that only the repository admin role bypasses; require one approval, of the last push too, dismissed "
        f"by a new push and with the extra approval for unattributed changes off, by a ruleset only the repository admin role bypasses in {RULESETS}"
    )

    def test_settings_names_nothing_for_a_default_branch_whose_ruleset_gives_the_approval_rule_the_repository_admin_role_its_one_bypass_actor(
        self,
    ) -> None:
        self.host.settings(REPO, limits=[hoststub.ADMIN_ROLE], approval=hoststub.APPROVAL)
        self.assertEqual(self.differs(), [])

    def test_settings_names_nothing_for_an_approval_rule_whose_ruleset_holds_an_empty_bypass_list(
        self,
    ) -> None:
        self.host.settings(REPO, limits=[])
        self.assertEqual(self.differs(), [])

    def test_settings_counts_an_approval_rule_requiring_two_approvals(self) -> None:
        self.host.settings(
            REPO,
            approval=dict(hoststub.APPROVAL, required_approving_review_count=2),
        )
        self.assertEqual(self.differs(), [])

    def test_settings_counts_an_approval_rule_given_by_a_ruleset_under_another_name_the_repo_holding_no_agent_limits_ruleset(
        self,
    ) -> None:
        self.host.settings(REPO, limits=None)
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
        self.host.settings(REPO, approval=approval)
        self.assertEqual(self.differs(), [])

    def test_settings_names_a_default_branch_without_an_approval_rule_with_its_fix_in_settings_rules_rulesets_in_a_line_saying_nothing_of_what_the_bot_merges(
        self,
    ) -> None:
        self.host.settings(REPO, limits=None)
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
                self.host.settings(REPO, approval=dict(hoststub.APPROVAL, **parameters))
                self.assertEqual(self.differs(), [self.LIMITS])
                self.assertIn(
                    "with the extra approval for unattributed changes off", self.differs()[0]
                )

    def test_settings_names_a_default_branch_holding_an_update_rule_and_no_approval_rule_as_without_an_approval_rule(
        self,
    ) -> None:
        self.host.settings(REPO, approval=None, limit_rules=["update"])
        self.assertEqual(self.differs(), [self.LIMITS])

    def test_settings_names_nothing_for_a_default_branch_whose_agent_limits_ruleset_holds_the_approval_rule_and_an_update_rule(
        self,
    ) -> None:
        self.host.settings(REPO, limit_rules=["update"])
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
                self.host.settings(REPO, limits=limits)
                self.assertEqual(self.differs(), [self.LIMITS])

    def test_settings_names_the_agent_limits_unread_where_its_rulesets_bypass_list_fails_to_read(
        self,
    ) -> None:
        self.host.settings(REPO)
        self.host.deny(f"/repos/{REPO}/rulesets/0", 403, "Must have admin rights to Repository.")
        self.assertEqual(
            self.differs(),
            [
                f"cannot read some settings of {REPO}: agent limits: only a token with admin access can read these settings"
            ],
        )

    def test_settings_asks_an_agent_limits_ruleset_holding_an_empty_bypass_list_and_no_approval_rule_for_the_rule_by_a_ruleset_whose_bypass_list_is_empty(
        self,
    ) -> None:
        self.host.settings(REPO, limits=[], approval=None, limit_rules=["update"])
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
        self.host.settings(REPO, actions_approve=True)
        self.assertEqual(self.differs(), [APPROVING_ACTIONS])

    def test_settings_names_nothing_for_a_repo_whose_actions_approve_no_pull_request(
        self,
    ) -> None:
        self.host.settings(REPO, actions_approve=False, workflow_permissions="write")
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
        self.host.settings(REPO, actions_approve=True)
        self.host.deny(WORKFLOW, 403, "Resource not accessible by integration")
        self.assertEqual(
            self.differs(),
            [
                f"cannot read some settings of {REPO}: Actions approvals: only a token with admin access "
                "can read these settings"
            ],
        )


class FixLines:
    """The lines of the changes, as Session gives them and epc doctor --fix prints them."""

    APPROVES = "one approval, of the last push too and dismissed by a new push"
    CREATE_LIMITS = (
        f"{REPO}'s main: create a ruleset requiring {APPROVES}, only admins bypassing it"
    )
    UPDATE = f"{REPO}'s main: update ruleset 0, agent limits, to require"
    CHANGES = [CREATE_LIMITS, f"{REPO}: turn Actions approvals off"]
    ASK = "! Apply these changes? [y/N] "
    # The same changes and their outcomes at a terminal.
    ASKED = [
        f"! {REPO}'s main ruleset agent limits: none → requiring {APPROVES}, only admins bypassing it",
        f"  reaches everyone who pushes to {REPO}'s main, but its admins",
        f"! {REPO} Actions approvals: on → off",
        f"  reaches every workflow of {REPO}",
    ]
    DONE = [f"✓ applied: {change}" for change in CHANGES]


class DoctorFixTest(FixLines, SettingsCase):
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
        self.differing(workflow_permissions="write")
        run = self.fix(answer="y\n")
        self.assertEqual(
            run.stdout.splitlines(),
            [*self.ASKED, f"{self.ASK}y", *self.DONE, *self.shown()],
        )
        self.assertEqual(run.stderr, "")
        writes = self.host.writes
        self.assertEqual(
            writes,
            [
                (f"/repos/{REPO}/rulesets", provider.GitHub().approval_ruleset()),
                (
                    WORKFLOW,
                    {
                        "default_workflow_permissions": "write",
                        "can_approve_pull_request_reviews": False,
                    },
                ),
            ],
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
                self.host.settings(REPO, actions_approve=True)
                del self.host.writes[:]
                run = self.fix(answer=f"{answer}\n")
                self.assertIn(f"{self.DONE[1]}\n", run.stdout)
                self.assertEqual([path for path, _ in self.host.writes], [WORKFLOW])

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

    def check_no_setting_applied(self, run: subprocess.CompletedProcess[str]) -> None:
        """The local fixes ran and the report names the differences; no setting changed."""
        self.assertTrue(self.link.is_symlink())
        self.assertNotIn(self.ASK, run.stdout)
        self.assertNotIn("applied", run.stdout)
        self.assertIn("run `epc doctor --fix`", run.stdout)
        self.assertEqual(self.host.writes, [])

    def unlink(self) -> None:
        self.link = self.ws / ".claude" / "skills" / "skill-one"
        self.link.unlink()

    def test_epc_doctor_fix_without_a_terminal_fixes_locally_and_applies_no_setting(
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
        for session in ("EPICYCLE_AGENT", "CLAUDECODE"):
            with self.subTest(session=session):
                self.env = {**env, session: "1"}
                self.unlink()
                run = self.fix(answer="y\n")
                self.assertTrue(self.link.is_symlink())
                self.assertNotIn(self.ASK, run.stdout)
                self.assertNotIn("applied", run.stdout)
                self.assertLessEqual({path for path, _ in self.host.writes}, {"/stub/gh"})

    def test_epc_doctor_fi_is_a_usage_error(self) -> None:
        run = self.epc(self.ws, "doctor", "--fi", ok=False)
        self.assertEqual((run.returncode, run.stdout), (2, ""), run.stderr)
        self.assertIn("--fi", run.stderr)
        self.assertIn("`epc -h`", run.stderr)
        self.assertEqual(self.host.authorizations, [])

    def test_epc_doctor_fix_leaves_an_unread_setting_to_the_report_and_exits_0(
        self,
    ) -> None:
        self.host.settings(REPO)
        self.host.deny(f"/repos/{REPO}/rulesets/0", 403)
        run = self.fix()
        self.assertEqual(run.stdout.splitlines(), self.shown())
        self.assertIn(f"cannot read some settings of {REPO}: agent limits", run.stdout)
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
        run = self.fix(answer="y\n", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn(
            f"epc doctor: failed: main/broken: cannot read {broken}'s settings: 500 Internal Server "
            f"Error from {self.host.url}/repos/{broken}: broken\n",
            run.stderr,
        )
        self.assertLessEqual(set(self.DONE), set(run.stdout.splitlines()))

    def test_epc_doctor_fix_reads_and_changes_settings_with_the_users_token_where_an_app_is_configured(
        self,
    ) -> None:
        self.differing()
        self.host.app(installed=[REPO])
        self.env = dict(self.env, **self.host.app_env(), GH_TOKEN="gho_user")
        self.assertIn(self.DONE[0], self.fix(answer="y\n").stdout)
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
        self.host.refuse(f"/repos/{REPO}/rulesets", 403)
        run = self.fix(answer="y\n", ok=False)
        self.assertEqual(run.returncode, 1)
        [line] = run.stderr.splitlines()
        for word in ("main/consumer", self.CHANGES[0], "403"):
            self.assertIn(word, line)
        self.assertIn(self.DONE[1], run.stdout.splitlines())

    def test_epc_doctor_and_epc_doctor_fix_leave_a_forks_actions_approval_setting_unread_and_unchanged_its_actions_approving_pull_requests(
        self,
    ) -> None:
        self.host.settings(REPO, fork=True, actions_approve=True)
        self.assertEqual(self.doctor(), [])
        self.assertEqual(self.fix().stdout.splitlines(), self.shown())
        self.assertNotIn(WORKFLOW, self.host.requests)
        self.assertEqual(self.host.writes, [])
        self.assertIs(self.host.answers[WORKFLOW]["can_approve_pull_request_reviews"], True)

    def test_epc_doctor_and_epc_doctor_fix_leave_the_actions_approval_setting_of_a_repo_without_epicycle_json_unread_and_unchanged_its_actions_approving_pull_requests(
        self,
    ) -> None:
        self.host.settings(REPO, actions_approve=True)
        self.leave_kit()
        self.assertEqual(self.doctor(), [])
        self.assertEqual(self.fix().stdout.splitlines(), self.shown())
        self.assertNotIn(WORKFLOW, self.host.requests)
        self.assertEqual(self.host.writes, [])
        self.assertIs(self.host.answers[WORKFLOW]["can_approve_pull_request_reviews"], True)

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


class SessionApplyTest(FixLines, SessionCase):
    def differing(self, **fields: Any) -> None:
        differing(self.host, **fields)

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

    def test_apply_creates_the_agent_limits_ruleset_requiring_one_approval_of_the_last_push_too_and_dismissed_by_a_push_the_repository_admin_role_its_one_bypass_actor_and_then_nothing_differs(
        self,
    ) -> None:
        self.host.settings(REPO, limits=None)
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

    def test_apply_turns_off_the_extra_approval_for_unattributed_changes_of_an_agent_limits_rulesets_pull_request_rule(
        self,
    ) -> None:
        self.host.settings(
            REPO,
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
                self.host.settings(REPO, limits=limits, approval=None, limit_rules=["update"])
                self.assertEqual([found.line for found in self.changes()], [change])
                self.assertEqual(self.host.writes, [])

    def test_apply_gives_an_agent_limits_ruleset_holding_an_update_rule_alone_the_approval_rule_and_keeps_its_update_rule(
        self,
    ) -> None:
        self.host.settings(REPO, approval=None, limit_rules=["update"])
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
        self.host.settings(REPO, approval=held)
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
        self.host.settings(REPO, limits=[], approval=None, limit_rules=["update"])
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
        self.host.settings(REPO, limits=[admins], approval=None, limit_rules=["update"])
        change = f"{self.UPDATE} {self.APPROVES}, only admins bypassing it"
        self.assertEqual(self.apply(), ([change], [change]))
        ((path, data),) = self.host.writes
        self.assertEqual((path, data["bypass_actors"]), (f"/repos/{REPO}/rulesets/0", [admins]))
        del self.host.writes[:]
        self.assertEqual(self.differs(), [])

    def test_apply_enables_the_disabled_agent_limits_and_adds_the_default_branch(self) -> None:
        self.host.settings(REPO, limit_enforcement="disabled")
        names = self.host.answers[f"/repos/{REPO}/rulesets/0"]["conditions"]["ref_name"]
        names["include"] = ["refs/heads/release"]
        change = (
            f"{self.UPDATE} {self.APPROVES}, only admins bypassing it; enable the ruleset; "
            "add the default branch to the ruleset's targets"
        )
        self.assertEqual(self.apply(), ([change], [change]))
        ((path, data),) = self.host.writes
        self.assertEqual(path, f"/repos/{REPO}/rulesets/0")
        self.assertEqual(
            (data["enforcement"], data["target"], data["conditions"]),
            (
                "active",
                "branch",
                {"ref_name": {"include": ["refs/heads/release", "~DEFAULT_BRANCH"], "exclude": []}},
            ),
        )
        del self.host.writes[:]
        self.assertEqual(self.differs(), [])

    def test_apply_leaves_an_organizations_agent_limits_alone_and_creates_the_repos_own(
        self,
    ) -> None:
        self.host.settings(REPO, limits=None)
        self.host.org_ruleset(REPO, "agent limits")
        self.assertEqual(self.apply(), ([self.CREATE_LIMITS], [self.CREATE_LIMITS]))
        self.assertEqual([path for path, _ in self.host.writes], [f"/repos/{REPO}/rulesets"])
        del self.host.writes[:]
        self.assertEqual(self.differs(), [])

    def test_apply_changes_nothing_of_a_limited_default_branch_whose_agent_limits_ruleset_holds_an_update_rule_too(
        self,
    ) -> None:
        self.host.settings(REPO, limit_rules=["update"])
        self.assertEqual(self.apply(), ([], []))
        self.assertEqual(self.host.writes, [])

    def test_apply_changes_nothing_of_a_limited_default_branch_whose_agent_limits_ruleset_is_disabled_and_leaves_it_disabled(
        self,
    ) -> None:
        self.host.settings(REPO, limit_rules=["update"], limit_enforcement="disabled")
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

    def test_session_apply_reports_an_actions_approval_write_the_host_refuses_and_makes_the_changes_after_it(
        self,
    ) -> None:
        self.differing()
        self.host.refuse(WORKFLOW, 403)
        limits, workflow = self.changes()
        done, [refused] = self.settle([workflow, limits])
        self.assertIn(workflow.line, refused)
        self.assertIn("403", refused)
        self.assertEqual(done, [limits.line])


class ShownChangeTest(unittest.TestCase):
    def test_a_ruleset_change_shows_what_the_ruleset_holds_and_whom_the_written_bypass_list_reaches(
        self,
    ) -> None:
        host = provider.GitHub()
        wanted = host.approval_ruleset()
        for rules, enforcement, bypass, now, reach in (
            ([], "active", [], "active, with no rules", ", admins included"),
            (
                [{"type": "deletion"}, {"type": "pull_request"}],
                "disabled",
                [host.ADMIN_ROLE],
                "disabled, with deletion, pull request",
                ", but its admins",
            ),
        ):
            with self.subTest(now):
                existing = {"id": 7, "name": host.AGENT_RULESET, "enforcement": enforcement}
                existing.update(rules=rules, bypass_actors=bypass)
                [change] = host.ruleset_change(REPO, "main", wanted, existing, "it")
                self.assertEqual(change.now, now)
                self.assertEqual(change.reach, f"everyone who pushes to {REPO}'s main{reach}")

    def test_a_ruleset_whose_rules_are_unread_is_not_written(self) -> None:
        host = provider.GitHub()
        listed = {"id": 7, "name": host.AGENT_RULESET, "enforcement": "active"}
        wanted = host.approval_ruleset()
        self.assertEqual(host.ruleset_change(REPO, "main", wanted, listed, "it"), [])


if __name__ == "__main__":
    unittest.main()
