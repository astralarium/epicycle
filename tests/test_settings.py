"""epc doctor's read of each repo's settings on its code host and epc host setup's changes,
against a stub GitHub API on 127.0.0.1; the repo is test_epicycle's fixture consumer, the primary
checkout of a one-repo workspace that passes epc doctor, its origin on GitHub."""

import json
import os
import shutil
import subprocess
import unittest

import hoststub
import test_epicycle
from hoststub import HostStub
from test_epicycle import EPC, KitTest, git

REPO = "owner/consumer"
SHA = "f" * 40
PULL_REQUESTS = "Settings > General > Pull Requests"
RULESETS = "Settings > Rules > Rulesets"


def setUpModule():
    test_epicycle.setUpModule()


def tearDownModule():
    test_epicycle.tearDownModule()


class HostCase(KitTest):
    """The workspace and the stub host serving its repo."""

    def setUp(self):
        super().setUp()
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        self.host.repo(REPO)
        self.ws = self.consumer().parent.parent
        config = json.loads((self.ws / "epicycle.json").read_text())
        config["repos"]["consumer"]["remotes"]["origin"] = f"https://github.com/{REPO}.git"
        (self.ws / "epicycle.json").write_text(json.dumps(config, indent=2) + "\n")
        self.env = dict(self.env, **self.host.env())

    def doctor(self):
        """The lines epc doctor prints about the repo's settings, after checking it passed, printed
        nothing on stderr and wrote nothing."""
        run = self.epc(self.ws, "doctor")
        self.assertEqual(self.host.writes, [])
        self.assertEqual(run.stderr, "")
        return [line for line in run.stdout.splitlines() if REPO in line]


class SettingsTest(HostCase):

    def test_epc_doctor_names_each_repository_setting_that_differs_from_the_kits_with_its_fix(self):
        self.host.settings(REPO, reported=["test"], allow_merge_commit=False, allow_squash_merge=True,
                           allow_rebase_merge=True, allow_auto_merge=True, delete_branch_on_merge=False,
                           protection={"allow_force_pushes": {"enabled": True}, "allow_deletions": {"enabled": True},
                                       "enforce_admins": {"enabled": False}})
        self.host.check_run(REPO, SHA, "lint")
        self.assertEqual(self.doctor(), [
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
            f"require them in a ruleset, {RULESETS}"])
        self.host.settings(REPO, reported=["test"], protection=False)
        self.assertEqual(self.doctor(), [
            f"epc doctor: main/consumer: {REPO}'s main takes changes without a pull request; require one in {RULESETS}",
            f"epc doctor: main/consumer: {REPO}'s main allows force pushes; block them in {RULESETS}",
            f"epc doctor: main/consumer: {REPO}'s main allows its deletion; restrict deletions in {RULESETS}",
            f"epc doctor: main/consumer: {REPO}'s main requires no check lint of those a merged PR's head reports; "
            f"require them in a ruleset, {RULESETS}"])

    def test_epc_doctor_names_a_ruleset_admins_can_bypass_as_a_setting_that_differs(self):
        self.host.settings(REPO, reported=["test"], rules=["pull_request", "non_fast_forward", "deletion"],
                           bypass=["RepositoryRole"], protection=False)
        self.assertEqual(self.doctor(), [
            f"epc doctor: main/consumer: {REPO}'s main lets its ruleset's bypass list skip the rules; empty the bypass "
            f"list in {RULESETS}"])

    def test_epc_doctor_names_a_rule_only_a_ruleset_admins_can_bypass_gives_beside_a_protection_including_admins(self):
        self.host.settings(REPO, reported=["test"], rules=["pull_request"], bypass=["RepositoryRole"],
                           protection={"required_pull_request_reviews": None})
        self.assertEqual(self.doctor(), [
            f"epc doctor: main/consumer: {REPO}'s main lets its ruleset's bypass list skip the rules; empty the bypass "
            f"list in {RULESETS}"])

    def test_epc_doctor_passes_a_ruleset_admins_can_bypass_beside_a_full_protection_including_admins(self):
        self.host.settings(REPO, reported=["test"], rules=["pull_request", "non_fast_forward", "deletion"],
                           bypass=["RepositoryRole"])
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_names_a_setting_it_cannot_read_as_unread(self):
        self.host.settings(REPO, reported=["test"], allow_merge_commit=None, allow_squash_merge=None,
                           allow_rebase_merge=None, allow_auto_merge=None, delete_branch_on_merge=None)
        self.host.deny(f"/repos/{REPO}/branches/main/protection", 403, "Must have admin rights to Repository.")
        self.host.deny(f"/repos/{REPO}/commits/{SHA}/check-runs", 403)
        self.assertEqual(self.doctor(), [
            f"epc doctor: main/consumer: {REPO}'s settings unread: merge commits, squash merging, rebase merging, "
            "auto-merge, head branch deletion, pull request required, force pushes blocked, deletion restricted, "
            "admins included: a token with admin access reads them; required checks: 403 Forbidden from "
            f"{self.host.url}/repos/{REPO}/commits/{SHA}/check-runs?per_page=100"])
        self.host.deny(f"/repos/{REPO}/commits/{SHA}/check-runs", None)
        self.host.settings(REPO, reported=["test"], rules=["pull_request", "non_fast_forward", "deletion"],
                           bypass=None, protection=False)
        self.assertEqual(self.doctor(), [
            f"epc doctor: main/consumer: {REPO}'s settings unread: admins included: a token with admin access reads "
            "them"])
        self.host.down()
        self.assertEqual(self.doctor(), [
            f"epc doctor: main/consumer: {REPO}'s settings are unread: 503 Service Unavailable from {self.host.url}"
            f"/repos/{REPO}"])

    def test_epc_doctor_names_the_required_checks_of_a_repo_with_no_merged_pr_as_unread(self):
        self.host.settings(REPO, merged=None)
        self.assertEqual(self.doctor(), [
            f"epc doctor: main/consumer: {REPO}'s settings unread: required checks: no PR merged into main"])

    SECRET_FIX = "move it to an environment deploying from main alone"

    def environment_secret(self, environment):
        """The doctor line of the secret DEPLOY of environment."""
        return (f"epc doctor: main/consumer: {REPO}'s Actions secret DEPLOY of the environment {environment} is "
                f"readable by a workflow on a branch or tag besides main; {self.SECRET_FIX}")

    def test_epc_doctor_names_a_repo_level_actions_secret_with_its_fix(self):
        self.host.settings(REPO, reported=["test"])
        self.host.secret(REPO, "TOKEN")
        self.assertEqual(self.doctor(), [
            f"epc doctor: main/consumer: {REPO}'s Actions secret TOKEN is readable by a workflow on any branch; "
            f"{self.SECRET_FIX}"])

    def test_epc_doctor_names_a_secret_of_an_environment_whose_deployment_branches_reach_past_the_default_branch(self):
        self.host.settings(REPO, reported=["test"])
        for name, policies, protected in (("anywhere", None, False), ("protected", None, True),
                                          ("release", [("main", "branch"), ("release/*", "branch")], False)):
            self.host.environment(REPO, name, policies, protected)
            self.host.secret(REPO, "DEPLOY", name)
        self.assertEqual(self.doctor(), [self.environment_secret(name) for name in ("anywhere", "protected", "release")])

    def test_epc_doctor_names_a_secret_of_an_environment_holding_a_tag_rule(self):
        self.host.settings(REPO, reported=["test"])
        self.host.environment(REPO, "tags", [("main", "branch"), ("v*", "tag")])
        self.host.secret(REPO, "DEPLOY", "tags")
        self.assertEqual(self.doctor(), [self.environment_secret("tags")])

    def test_epc_doctor_passes_a_secret_of_an_environment_deploying_from_the_default_branch_alone(self):
        self.host.settings(REPO, reported=["test"])
        self.host.environment(REPO, "production", [("main", "branch")])
        self.host.secret(REPO, "DEPLOY", "production")
        self.assertEqual(self.doctor(), [])

    def test_epc_doctor_names_the_secrets_unread_where_the_users_token_cannot_read_them(self):
        self.host.settings(REPO, reported=["test"])
        for path in (f"/repos/{REPO}/actions/secrets", f"/repos/{REPO}/environments"):
            with self.subTest(path=path):
                self.host.deny(path, 403, "Resource not accessible by integration")
                self.assertEqual(self.doctor(), [
                    f"epc doctor: main/consumer: {REPO}'s settings unread: Actions secrets: a token with admin access "
                    "reads them"])
                self.host.deny(path, None)

    def test_epc_doctor_names_a_default_branch_without_the_agent_limits_ruleset(self):
        self.host.settings(REPO, reported=["test"], limits=None)
        self.assertEqual(self.doctor(), [
            f"epc doctor: main/consumer: {REPO}'s main lets the agents' bot update it; restrict its updates to the "
            f"repository admin role by a ruleset, {RULESETS}"])

    def test_epc_doctor_names_an_update_rule_whose_bypass_list_holds_another_actor_than_the_repository_admin_role(self):
        write = {"actor_id": 4, "actor_type": "RepositoryRole", "bypass_mode": "always"}
        line = (f"epc doctor: main/consumer: {REPO}'s main lets the agents' bot update it; restrict its updates to the "
                f"repository admin role by a ruleset, {RULESETS}")
        for name, fields in (("an app", {"rules": ["update"], "bypass": ["Integration"], "limits": None}),
                             ("the write role", {"limits": [write]}),
                             ("the admin role and the write role", {"limits": [hoststub.ADMIN_ROLE, write]}),
                             ("no actor", {"limits": []})):
            with self.subTest(bypass=name):
                self.host.settings(REPO, reported=["test"], **fields)
                self.assertEqual(self.doctor(), [line])

    def test_epc_doctor_prints_no_settings_line_for_a_repo_whose_settings_match(self):
        self.host.settings(REPO, reported=["test"])
        self.host.status(REPO, SHA, "test", "success")
        self.assertEqual(self.doctor(), [])
        self.host.settings(REPO, reported=["test"], rules=["pull_request", "non_fast_forward", "deletion"],
                           protection=False)
        self.assertEqual(self.doctor(), [])


class HostSetupTest(HostCase):
    GIVES = "a pull request, blocked force pushes and restricted deletion, its bypass list empty"
    BRANCH_RULES = f"{REPO}'s main: create a ruleset requiring {GIVES}"
    CHECKS = f"{REPO}'s main: create a ruleset requiring the checks lint, test"

    def setup(self, *args, answer=None, ok=True):
        """epc host setup run with args, answer typed at its prompt."""
        run = subprocess.run([str(EPC), "host", "setup", *args], cwd=self.ws, env=self.env, capture_output=True,
                             text=True, input=answer or "")
        self.assertEqual(run.returncode == 0, ok, run.stdout + run.stderr)
        return run

    def differing(self, **fields):
        """Settings that differ in two repo fields, the branch rules and a check, beside fields."""
        self.host.settings(REPO, reported=["test"], allow_squash_merge=True, allow_auto_merge=True,
                           protection=False, **fields)
        self.host.check_run(REPO, SHA, "lint")

    def test_epc_host_setup_dry_run_prints_each_change_and_writes_nothing(self):
        self.differing()
        run = self.setup("--dry-run")
        self.assertEqual(run.stdout.splitlines(), [
            f"epc host setup: {REPO}: turn squash merging off",
            f"epc host setup: {REPO}: turn auto-merge off",
            f"epc host setup: {self.BRANCH_RULES}",
            f"epc host setup: {self.CHECKS}",
            "epc host setup: 4 changes; --dry-run makes none"])
        self.assertEqual(self.host.writes, [])

    def test_epc_host_setup_names_an_unread_setting_and_finds_nothing_to_change_among_the_settings_read(self):
        self.host.settings(REPO, reported=["test"], rules=["pull_request", "non_fast_forward", "deletion"],
                           bypass=None, protection=False)
        self.assertEqual(self.setup().stdout.splitlines(), [
            f"epc host setup: {REPO}'s settings unread: admins included: a token with admin access reads them",
            "epc host setup: nothing to change among the settings read"])
        self.assertEqual(self.host.writes, [])

    def test_epc_host_setup_yes_makes_the_changes_unasked(self):
        self.differing()
        run = self.setup("--yes")
        self.assertNotIn("? [y/N]", run.stdout)
        self.assertEqual(run.stdout.splitlines()[-4:], [
            f"epc host setup: made: {REPO}: turn squash merging off",
            f"epc host setup: made: {REPO}: turn auto-merge off",
            f"epc host setup: made: {self.BRANCH_RULES}: ruleset 2",
            f"epc host setup: made: {self.CHECKS}: ruleset 3"])
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])

    def test_epc_host_setup_reads_and_changes_settings_with_the_users_token_where_an_app_is_configured(self):
        self.differing()
        self.host.app(installed=[REPO])
        stubs = self.dir / "stubs"
        stubs.mkdir()
        self.host.cli(stubs)
        self.host.stored = "gho_stored"
        self.env = dict(self.env, **self.host.app_env(), EPICYCLE_AGENT="1", GH_TOKEN="ghs_other",
                        PATH=f"{stubs}{os.pathsep}{self.env['PATH']}")
        self.assertIn(f"epc host setup: made: {self.CHECKS}: ruleset 3", self.setup("--yes").stdout)
        self.assertEqual(self.host.minted, [])
        self.assertEqual({auth for _, path, auth in self.host.authorizations if path.startswith("/repos/")},
                         {"Bearer gho_stored"})

    def test_epc_host_setup_without_yes_still_asks_before_making_a_change(self):
        self.differing()
        run = self.setup()
        self.assertIn("epc host setup: make the 4 changes? [y/N] ", run.stdout)
        self.assertEqual(run.stdout.splitlines()[-1], "epc host setup: none made")
        self.assertEqual(self.host.writes, [])

    def test_epc_host_setup_refuses_dry_run_with_yes(self):
        run = self.setup("--dry-run", "--yes", ok=False)
        self.assertIn("not allowed with argument", run.stderr)

    ADMIN_ROLE = {"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"}
    LIMITS = f"{REPO}'s main: create a ruleset requiring restricted updates, the repository admin role its one bypass actor"

    def test_epc_host_setup_creates_the_agent_limits_ruleset_restricting_updates_of_the_default_branch_the_repository_admin_role_its_one_bypass_actor_and_names_the_users_merge_with_admin(self):
        self.host.settings(REPO, reported=["test"], limits=None)
        run = self.setup("--yes")
        self.assertEqual(run.stdout.splitlines(), [
            f"epc host setup: {self.LIMITS}",
            f"epc host setup: {REPO}'s main then takes merges from repository admins alone: the user merges with the "
            "merge box's bypass or gh pr merge --merge --admin",
            f"epc host setup: made: {self.LIMITS}: ruleset 2"])
        (path, data), = self.host.writes
        self.assertEqual(path, f"/repos/{REPO}/rulesets")
        self.assertEqual(data, {
            "name": "agent limits", "target": "branch", "enforcement": "active", "bypass_actors": [self.ADMIN_ROLE],
            "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}}, "rules": [{"type": "update"}]})
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])

    def test_epc_host_setup_gives_an_agent_limits_ruleset_bypassed_by_another_actor_the_repository_admin_role_alone(self):
        self.host.settings(REPO, reported=["test"], limits=[{"actor_id": 9, "actor_type": "Integration",
                                                             "bypass_mode": "always"}])
        run = self.setup("--yes")
        self.assertEqual(run.stdout.splitlines()[-1], f"epc host setup: made: {REPO}'s main: update ruleset 0, agent "
                                                      "limits, to require restricted updates, the repository admin "
                                                      "role its one bypass actor: ruleset 0")
        (path, data), = self.host.writes
        self.assertEqual((path, data["bypass_actors"]), (f"/repos/{REPO}/rulesets/0", [hoststub.ADMIN_ROLE]))
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])

    def test_epc_host_setup_leaves_the_default_branch_rules_bypass_list_empty(self):
        self.differing(limits=None)
        self.setup("--yes")
        made = {data["name"]: data["bypass_actors"] for _, data in self.host.writes if "name" in data}
        self.assertEqual(made, {"default branch rules": [], "required checks": [], "agent limits": [self.ADMIN_ROLE]})
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])

    def test_development_mds_repository_settings_name_the_agent_limits_ruleset_and_the_actions_secrets(self):
        text = (test_epicycle.ROOT / "DEVELOPMENT.md").read_text()
        section = " ".join(text.split("## Repository settings", 1)[1].split("\n## ", 1)[0].split())
        for said in ("`agent limits`", "the repository admin role its one bypass actor",
                     "`gh pr merge --merge --admin`", "Actions secret"):
            with self.subTest(said=said):
                self.assertIn(said, section)

    def test_development_mds_repository_settings_names_the_dry_run_the_users_confirmation_and_yes(self):
        text = (test_epicycle.ROOT / "DEVELOPMENT.md").read_text()
        section = " ".join(text.split("## Repository settings", 1)[1].split("\n## ", 1)[0].split())
        for said in ("`epc host setup --dry-run`", "the user confirms them", "`epc host setup --yes`"):
            with self.subTest(said=said):
                self.assertIn(said, section)

    def test_epc_host_setup_applies_the_changes_once_confirmed(self):
        self.differing()
        self.assertEqual(self.setup(answer="n\n").stdout.splitlines()[-1], "epc host setup: none made")
        self.assertEqual(self.host.writes, [])
        run = self.setup(answer="y\n")
        self.assertEqual(run.stdout.splitlines()[-4:], [
            f"epc host setup: made: {REPO}: turn squash merging off",
            f"epc host setup: made: {REPO}: turn auto-merge off",
            f"epc host setup: made: {self.BRANCH_RULES}: ruleset 2",
            f"epc host setup: made: {self.CHECKS}: ruleset 3"])
        writes = self.host.writes
        self.assertEqual(writes[0], (f"/repos/{REPO}", {"allow_squash_merge": False, "allow_auto_merge": False}))
        self.assertEqual([(path, data["bypass_actors"], [rule["type"] for rule in data["rules"]])
                          for path, data in writes[1:]],
                         [(f"/repos/{REPO}/rulesets", [], ["pull_request", "non_fast_forward", "deletion"]),
                          (f"/repos/{REPO}/rulesets", [], ["required_status_checks"])])
        self.assertEqual(writes[2][1]["rules"][0]["parameters"]["required_status_checks"],
                         [{"context": "lint"}, {"context": "test"}])
        del writes[:]
        self.assertEqual(self.doctor(), [])

    def test_epc_host_setup_updates_its_checks_ruleset_once_a_new_check_appears(self):
        self.differing()
        self.setup(answer="y\n")
        self.host.check_run(REPO, SHA, "build")
        del self.host.writes[:]
        run = self.setup(answer="y\n")
        self.assertEqual(run.stdout.splitlines()[-1], f"epc host setup: made: {REPO}'s main: update ruleset 3, "
                                                      "required checks, to require the checks build, lint, test: "
                                                      "ruleset 3")
        (path, data), = self.host.writes
        self.assertEqual(path, f"/repos/{REPO}/rulesets/3")
        self.assertEqual(data["rules"], [{"type": "required_status_checks", "parameters": {
            "strict_required_status_checks_policy": False,
            "required_status_checks": [{"context": "lint"}, {"context": "test"}, {"context": "build"}]}}])
        self.assertEqual(data["conditions"], {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}})
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])

    def test_epc_host_setup_empties_the_bypass_list_of_its_branch_rules_ruleset_and_keeps_its_rules(self):
        self.differing()
        self.setup(answer="y\n")
        self.host.answers[f"/repos/{REPO}/rulesets/2"]["bypass_actors"] = [
            {"actor_type": "RepositoryRole", "bypass_mode": "always"}]
        del self.host.writes[:]
        run = self.setup(answer="y\n")
        self.assertEqual(run.stdout.splitlines()[-1], f"epc host setup: made: {REPO}'s main: update ruleset 2, "
                                                      f"default branch rules, to require {self.GIVES}: ruleset 2")
        (path, data), = self.host.writes
        self.assertEqual((path, data["bypass_actors"], [rule["type"] for rule in data["rules"]]),
                         (f"/repos/{REPO}/rulesets/2", [], ["pull_request", "non_fast_forward", "deletion"]))
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])

    def test_epc_host_setup_enables_a_disabled_ruleset_of_the_kits_name_adds_the_default_branch_and_doctor_then_names_nothing(self):
        self.differing()
        self.host.create_ruleset(REPO, {
            "name": "required checks", "target": "branch", "enforcement": "disabled", "bypass_actors": [],
            "conditions": {"ref_name": {"include": ["refs/heads/release"], "exclude": []}},
            "rules": [{"type": "required_status_checks", "parameters": {
                "required_status_checks": [{"context": "test"}]}}]})
        change = (f"{REPO}'s main: update ruleset 2, required checks, to require the checks lint, test; enable it; "
                  "add the default branch to it")
        self.assertIn(f"epc host setup: {change}", self.setup("--dry-run").stdout.splitlines())
        run = self.setup(answer="y\n")
        self.assertEqual(run.stdout.splitlines()[-1], f"epc host setup: made: {change}: ruleset 2")
        path, data = self.host.writes[-1]
        self.assertEqual(path, f"/repos/{REPO}/rulesets/2")
        self.assertEqual((data["enforcement"], data["target"], data["conditions"]), (
            "active", "branch", {"ref_name": {"include": ["refs/heads/release", "~DEFAULT_BRANCH"], "exclude": []}}))
        self.assertEqual(data["rules"][0]["parameters"]["required_status_checks"],
                         [{"context": "test"}, {"context": "lint"}])
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])

    def test_epc_host_setup_leaves_an_organization_ruleset_of_the_kits_name_alone_and_creates_the_repos_own(self):
        self.differing()
        self.host.org_ruleset(REPO, "required checks")
        run = self.setup(answer="y\n")
        self.assertEqual(run.stdout.splitlines()[-1], f"epc host setup: made: {self.CHECKS}: ruleset 4")
        self.assertEqual([path for path, _ in self.host.writes],
                         [f"/repos/{REPO}", f"/repos/{REPO}/rulesets", f"/repos/{REPO}/rulesets"])
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])

    def test_epc_host_setup_reports_a_change_the_host_refuses_and_makes_the_rest(self):
        self.differing()
        self.host.refuse(f"/repos/{REPO}", 403)
        run = self.setup(answer="y\n", ok=False)
        self.assertEqual(run.stderr.splitlines(), [
            f"epc host setup: failed: {REPO}: turn {name} off: 403 Forbidden from {self.host.url}/repos/{REPO}"
            for name in ("squash merging", "auto-merge")])
        self.assertEqual(run.stdout.splitlines()[-2:], [f"epc host setup: made: {self.BRANCH_RULES}: ruleset 2",
                                                        f"epc host setup: made: {self.CHECKS}: ruleset 3"])

    def unmanaged(self):
        """Makes the repo unmanaged, its primary checkout's HEAD holding no epicycle.json, and rewrites
        the harness."""
        primary = self.ws / "main" / "consumer"
        git("rm", "-q", "epicycle.json", cwd=primary)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "chore: leave epicycle", cwd=primary)
        self.harness(primary)

    def test_epc_doctor_names_no_repository_setting_of_a_repo_without_epicycle_json(self):
        self.differing()
        self.unmanaged()
        self.assertEqual(self.doctor(), [])

    def test_epc_host_setup_plans_no_change_to_a_repo_without_epicycle_json(self):
        self.differing()
        self.unmanaged()
        self.assertEqual(self.setup("--dry-run").stdout.splitlines(), ["epc host setup: nothing to change"])
        self.assertEqual(self.host.writes, [])

    def test_epc_doctor_names_no_repository_setting_of_a_repo_whose_primary_checkout_holds_an_untracked_epicycle_json(self):
        self.differing()
        primary = self.ws / "main" / "consumer"
        git("rm", "-q", "--cached", "epicycle.json", cwd=primary)
        git("-c", "core.hooksPath=/dev/null", "commit", "-qm", "chore: leave epicycle", cwd=primary)
        self.harness(primary)
        self.assertTrue((primary / "epicycle.json").is_file())
        self.assertEqual(self.doctor(), [])

    def test_epc_host_setup_plans_no_change_to_a_repo_whose_primary_checkout_is_missing(self):
        self.differing()
        shutil.rmtree(self.ws / "main" / "consumer")
        self.assertEqual(self.setup("--dry-run").stdout.splitlines(), ["epc host setup: nothing to change"])
        self.assertEqual(self.host.writes, [])

    def test_epc_doctor_names_a_fork_with_issues_off_whether_or_not_it_holds_epicycle_json(self):
        self.differing(fork=True, has_issues=False)
        line = f"epc doctor: main/consumer: {REPO} is a fork with issues off; turn on Issues in Settings > General > " \
               "Features"
        self.assertEqual(self.doctor(), [line])
        self.unmanaged()
        self.assertEqual(self.doctor(), [line])
        self.assertEqual(self.setup("--dry-run").stdout.splitlines(), [
            f"epc host setup: {REPO}: turn issues on", "epc host setup: 1 change; --dry-run makes none"])

    def test_epc_doctor_names_none_of_a_forks_merge_protection_or_ruleset_settings(self):
        self.differing(fork=True, allow_merge_commit=False, delete_branch_on_merge=False)
        self.assertEqual(self.doctor(), [])

    def test_epc_host_setup_turns_a_forks_issues_on_and_leaves_its_branch_rules_and_merge_settings(self):
        self.differing(fork=True, has_issues=False)
        run = self.setup(answer="y\n")
        self.assertEqual(run.stdout.splitlines()[-1], f"epc host setup: made: {REPO}: turn issues on")
        self.assertEqual(self.host.writes, [(f"/repos/{REPO}", {"has_issues": True})])
        del self.host.writes[:]
        self.assertEqual(self.doctor(), [])

    def test_epc_host_setup_dry_run_on_a_fork_prints_the_issues_change_alone(self):
        self.differing(fork=True, has_issues=False)
        self.assertEqual(self.setup("--dry-run").stdout.splitlines(), [
            f"epc host setup: {REPO}: turn issues on", "epc host setup: 1 change; --dry-run makes none"])
        self.assertEqual(self.host.writes, [])


if __name__ == "__main__":
    unittest.main()
