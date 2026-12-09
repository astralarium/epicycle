"""epc doctor's read of each repo's settings on its code host, against a stub GitHub API on
127.0.0.1; the repo is test_epicycle's fixture consumer, the primary checkout of a one-repo
workspace that passes epc doctor, its origin on GitHub."""

import json
import unittest

import test_epicycle
from hoststub import HostStub
from test_epicycle import KitTest

REPO = "owner/consumer"
SHA = "f" * 40
PULL_REQUESTS = "Settings > General > Pull Requests"
RULESETS = "Settings > Rules > Rulesets"


def setUpModule():
    test_epicycle.setUpModule()


def tearDownModule():
    test_epicycle.tearDownModule()


class SettingsTest(KitTest):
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

    def test_epc_doctor_prints_no_settings_line_for_a_repo_whose_settings_match(self):
        self.host.settings(REPO, reported=["test"])
        self.host.status(REPO, SHA, "test", "success")
        self.assertEqual(self.doctor(), [])
        self.host.settings(REPO, reported=["test"], rules=["pull_request", "non_fast_forward", "deletion"],
                           protection=False)
        self.assertEqual(self.doctor(), [])


if __name__ == "__main__":
    unittest.main()
