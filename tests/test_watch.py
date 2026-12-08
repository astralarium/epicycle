"""epc watch: the poll of the code host while every open task waits on the user, against a stub
API on 127.0.0.1."""

import datetime
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
GITCONFIG = ROOT / "tests" / "fixtures" / "gitconfig"
DELIVER = ROOT / "skills" / "deliver" / "SKILL.md"
sys.path.insert(0, str(ROOT / "lib"))
from epicycle import provider, watch  # noqa: E402

# The watch's since; OLD precedes it, LATER follows it.
SINCE = "2026-01-01T00:00:00Z"
OLD = "2025-12-31T00:00:00Z"
LATER = "2026-01-01T00:05:00Z"


def stamp(seconds):
    """The ISO 8601 UTC time seconds from now."""
    return (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=seconds)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def entry(number, *, pr=False, state="open", labels=(), comments=0, updated=OLD, merged=False):
    """One entry of GitHub's issues list."""
    data = {"number": number, "title": f"item {number}", "state": state, "comments": comments,
            "labels": [{"name": name} for name in labels], "updated_at": updated}
    if pr:
        data["pull_request"] = {"merged_at": updated if merged else None}
        data["draft"] = state == "open"
    return data


class Stub(BaseHTTPRequestHandler):
    """GitHub's issues endpoints of owner's repos over server.entries, each of the repo its "repo" key
    names (default: repo), filtering on since, labels and state, with an
    ETag of each answer. Each request first takes the next of server.faults: False passes, None
    drops the connection, (status, headers) answers with them."""

    def do_GET(self):
        server = self.server
        server.requests.append((self.path, dict(self.headers)))
        if server.faults:
            fault = server.faults.pop(0)
            if fault is False:
                pass
            elif fault is None:
                self.close_connection = True
                return
            else:
                return self.fail(*fault)
        path, _, query = self.path.partition("?")
        params = {key: values[0] for key, values in urllib.parse.parse_qs(query).items()}
        match = re.fullmatch(r"/repos/owner/([^/]+)/issues(?:/(\d+))?", path)
        if not match:
            return self.answer(404, None)
        held = [e for e in server.entries if e.get("repo", "repo") == match.group(1)]
        if match.group(2):
            found = [e for e in held if e["number"] == int(match.group(2))]
            return self.answer(200, found[0]) if found else self.answer(404, None)
        entries = [e for e in held
                   if e["updated_at"] >= params.get("since", "")
                   and params.get("state", "all") in ("all", e["state"])
                   and ("labels" not in params or params["labels"] in [label["name"] for label in e["labels"]])]
        self.answer(200, entries)

    def fail(self, status, headers):
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()

    def answer(self, status, data):
        if status != 200:
            self.send_response(status)
            self.end_headers()
            return
        body = json.dumps(data).encode()
        etag = '"' + hashlib.sha1(body).hexdigest() + '"'
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("ETag", etag)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def scratch_repo(scratch, origin, **variables):
    """A git repository at scratch with origin, and the environment to run in it."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=str(GITCONFIG), GIT_CONFIG_NOSYSTEM="1", **variables)
    subprocess.run(["git", "init", "-q", scratch], env=env, check=True)
    subprocess.run(["git", "-C", scratch, "remote", "add", "origin", origin], env=env, check=True)
    return env


class WatchTest(unittest.TestCase):
    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), Stub)
        self.server.entries, self.server.requests, self.server.faults = [], [], []
        thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.api = f"http://127.0.0.1:{self.server.server_port}"
        self.host = provider.GitHub()
        self.err = io.StringIO()

    def sleeper(self, steps, sleeps):
        """A sleep whose n-th call runs steps[n] and records its seconds in sleeps."""

        def sleep(seconds):
            if len(sleeps) < len(steps):
                steps[len(sleeps)]()
            sleeps.append(seconds)
            self.assertLess(len(sleeps), 1000, "the watcher missed the change")

        return sleep

    def run_watch(self, prs, steps, **options):
        """Watches prs from SINCE; the n-th sleep runs steps[n], then the stub stays as it is."""
        sleeps = []
        options.setdefault("schedule", lambda idle: 0)
        with mock.patch.dict(os.environ, EPICYCLE_GITHUB_API=self.api):
            changed = watch.watch(self.host, "owner/repo", self.host.headers("token"), set(prs), SINCE,
                                  sleep=self.sleeper(steps, sleeps), err=self.err, **options)
        return [str(item) for item in changed], sleeps

    def polls(self):
        """The headers of each request of the since poll."""
        return [headers for path, headers in self.server.requests if "since=" in path]

    def set(self, *entries):
        return lambda: setattr(self.server, "entries", list(entries))

    def epc_watch(self, scratch, origin, *prs, **variables):
        env = scratch_repo(scratch, origin, **variables)
        arguments = [arg for pr in prs for arg in ("--pr", str(pr))]
        return subprocess.run([sys.executable, ROOT / "bin" / "epc", "watch", *arguments], cwd=scratch,
                              env=env, capture_output=True, text=True, timeout=30)

    def test_the_watcher_exits_0_and_names_the_item_when_a_stub_apis_issue_list_changes(self):
        self.server.entries = [entry(3, pr=True)]
        out = io.StringIO()
        with tempfile.TemporaryDirectory(prefix="epicycle-") as scratch:
            env = scratch_repo(scratch, "git@github.com:owner/repo.git", EPICYCLE_GITHUB_API=self.api,
                               GH_TOKEN="token")
            with mock.patch.dict(os.environ, env, clear=True):
                status = watch.main(["3"], scratch, out=out, err=self.err, schedule=lambda idle: 0,
                                    sleep=lambda seconds: self.set(
                                        entry(3, pr=True, state="closed", merged=True, updated=stamp(1)))())
        self.assertEqual(status, 0, self.err.getvalue())
        self.assertEqual(out.getvalue(), "pr #3 merged comments=0 labels=: item 3\n")
        path, headers = self.server.requests[-1]
        self.assertTrue(path.startswith("/repos/owner/repo/issues?state=all&"), path)
        self.assertIn("&since=", path)
        self.assertEqual(headers["Authorization"], "Bearer token")

    def test_a_change_stamped_behind_a_local_clock_running_ahead_is_reported(self):
        self.server.entries = [entry(3, pr=True)]
        out = io.StringIO()
        with tempfile.TemporaryDirectory(prefix="epicycle-") as scratch:
            env = scratch_repo(scratch, "git@github.com:owner/repo.git", EPICYCLE_GITHUB_API=self.api,
                               GH_TOKEN="token")
            with mock.patch.dict(os.environ, env, clear=True):
                status = watch.main(["3"], scratch, out=out, err=self.err, schedule=lambda idle: 0,
                                    sleep=lambda seconds: self.set(entry(3, pr=True, comments=1, updated=stamp(-30)))())
        self.assertEqual(status, 0, self.err.getvalue())
        self.assertEqual(out.getvalue(), "pr #3 draft comments=1 labels=: item 3\n")

    def test_the_watcher_reports_an_item_updated_after_its_since_though_its_start_read_holds_the_change(self):
        merged = entry(4, pr=True, state="closed", merged=True, updated=stamp(-300))
        self.server.entries = [entry(3, pr=True, comments=2, updated=stamp(-900)), merged]
        out = io.StringIO()
        with tempfile.TemporaryDirectory(prefix="epicycle-") as scratch:
            env = scratch_repo(scratch, "git@github.com:owner/repo.git", EPICYCLE_GITHUB_API=self.api,
                               GH_TOKEN="token")
            with mock.patch.dict(os.environ, env, clear=True):
                status = watch.main(["3", "4"], scratch, since=watch.stamp(stamp(-600)), out=out, err=self.err,
                                    schedule=lambda idle: 0, sleep=self.sleeper([], []))
        self.assertEqual(status, 0, self.err.getvalue())
        self.assertEqual(out.getvalue(), "pr #4 merged comments=0 labels=: item 4\n")

    def test_epc_watch_refuses_a_since_that_is_no_iso_8601_time(self):
        with tempfile.TemporaryDirectory(prefix="epicycle-") as scratch:
            env = scratch_repo(scratch, "git@github.com:owner/repo.git")
            run = subprocess.run([sys.executable, ROOT / "bin" / "epc", "watch", "--pr", "3", "--since", "noon"],
                                 cwd=scratch, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode, 2)
        self.assertIn("'noon' is no ISO 8601 time", run.stderr)

    def test_the_watcher_sends_the_stored_etag_and_keeps_polling_on_a_304(self):
        self.server.entries = [entry(3, pr=True)]
        changed, _ = self.run_watch([3], [lambda: None] * 3 + [self.set(entry(3, pr=True, comments=1, updated=LATER))])
        self.assertEqual(changed, ["pr #3 draft comments=1 labels=: item 3"])
        tags = [headers.get("If-None-Match") for headers in self.polls()]
        self.assertEqual(len(tags), 5)
        self.assertIsNone(tags[0])
        self.assertIsNotNone(tags[1])
        self.assertEqual(len(set(tags[1:])), 1)

    def test_the_watcher_reports_a_label_change_to_an_item_stamped_after_its_windows_start_whose_updated_at_is_unchanged(self):
        self.server.entries = [entry(3, pr=True, updated=SINCE)]
        changed, _ = self.run_watch([3], [self.set(entry(3, pr=True, labels=("action-needed",), updated=SINCE))])
        self.assertEqual(changed, ["pr #3 draft comments=0 labels=action-needed: item 3"])

    def test_the_watcher_keeps_polling_through_a_network_error_and_reports_a_change_made_during_it(self):
        self.server.entries = [entry(5, labels=("action-needed",))]

        def outage():
            self.server.faults = [None, None]
            self.server.entries = [entry(5, state="closed", labels=("action-needed",), updated=LATER)]

        changed, sleeps = self.run_watch([], [outage])
        self.assertEqual(changed, ["issue #5 closed comments=0 labels=action-needed: item 5"])
        self.assertEqual(len(sleeps), 3)
        self.assertEqual(self.err.getvalue().count("epc watch: retrying after"), 1)

    def test_the_watcher_reports_a_merge_made_while_the_network_was_down_at_its_start(self):
        self.server.entries = [entry(3, pr=True, state="closed", merged=True, updated=LATER)]
        self.server.faults = [None, None]
        changed, sleeps = self.run_watch([3], [])
        self.assertEqual(changed, ["pr #3 merged comments=0 labels=: item 3"])
        self.assertEqual(len(sleeps), 2)

    def test_the_watcher_reports_a_merge_made_while_the_network_was_down_at_the_prs_start_read(self):
        self.server.entries = [entry(3, pr=True, state="closed", merged=True, updated=LATER)]
        self.server.faults = [False, None, None]
        changed, sleeps = self.run_watch([3], [])
        self.assertEqual(changed, ["pr #3 merged comments=0 labels=: item 3"])
        self.assertEqual(len(sleeps), 2)

    def test_a_retried_read_of_one_item_leaves_another_unchanged_item_unreported(self):
        self.server.entries = [entry(3, pr=True, updated=SINCE), entry(4, pr=True, updated=SINCE)]
        self.server.faults = [False, False, (429, {})]
        changed, sleeps = self.run_watch([3, 4], [])
        self.assertEqual(changed, ["pr #4 draft comments=0 labels=: item 4"])
        self.assertEqual([path for path, _ in self.server.requests[2:4]], ["/repos/owner/repo/issues/4"] * 2)

    def test_the_watcher_lengthens_its_interval_while_nothing_changes_to_its_ceiling_and_has_no_time_limit(self):
        self.server.entries = [entry(3, pr=True)]
        clock = [0.0]
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds
            if clock[0] > 24 * 3600:
                self.server.entries = [entry(3, pr=True, state="closed", updated=LATER)]

        with mock.patch.dict(os.environ, EPICYCLE_GITHUB_API=self.api):
            changed = watch.watch(self.host, "owner/repo", {}, {3}, SINCE, sleep=sleep, clock=lambda: clock[0],
                                  err=self.err)
        self.assertEqual([str(item) for item in changed], ["pr #3 closed comments=0 labels=: item 3"])
        self.assertEqual(sleeps[0], 30)
        self.assertEqual(sleeps, sorted(sleeps))
        self.assertEqual(max(sleeps), 300)
        ceiling = next(i for i, seconds in enumerate(sleeps) if seconds == 300)
        self.assertGreaterEqual(sum(sleeps[:ceiling]), 3600)
        self.assertLess(sum(sleeps[:ceiling - 1]), 3600)

    def test_the_watcher_ignores_items_outside_the_features_prs_and_labelled_issues(self):
        self.server.entries = [entry(3, pr=True), entry(4, pr=True, labels=("action-needed",)), entry(6)]
        outside = [entry(3, pr=True), entry(4, pr=True, labels=("action-needed",), comments=2, updated=LATER),
                   entry(6, comments=1, updated=LATER), entry(8, pr=True, updated=LATER)]
        changed, sleeps = self.run_watch([3], [
            self.set(*outside), self.set(*outside, entry(9, labels=("action-needed",), updated=LATER))])
        self.assertEqual(changed, ["issue #9 open comments=0 labels=action-needed: item 9"])
        self.assertEqual(len(sleeps), 2)

    def test_the_watcher_reports_the_label_dropped_from_an_issue_labelled_before_its_start(self):
        self.server.entries = [entry(5, labels=("action-needed",))]
        changed, _ = self.run_watch([], [self.set(entry(5, updated=LATER))])
        self.assertEqual(changed, ["issue #5 open comments=0 labels=: item 5"])

    def test_the_watcher_reports_the_label_dropped_during_an_outage_of_its_start(self):
        self.server.entries = [entry(5, labels=("action-needed",))]
        self.server.faults = [None]
        changed, _ = self.run_watch([], [self.set(entry(5, updated=LATER))])
        self.assertEqual(changed, ["issue #5 open comments=0 labels=: item 5"])

    def test_the_watcher_narrows_its_scope_to_the_labelled_issues_once_a_poll_succeeds_after_a_retried_start_read(self):
        self.server.entries = [entry(5, labels=("action-needed",)), entry(6)]
        self.server.faults = [None]
        other = entry(6, comments=1, updated=LATER)
        changed, sleeps = self.run_watch([], [lambda: None, self.set(entry(5, labels=("action-needed",)), other),
                                              self.set(entry(5, labels=("action-needed",), comments=1,
                                                             updated=LATER), other)])
        self.assertEqual(changed, ["issue #5 open comments=1 labels=action-needed: item 5"])
        self.assertEqual(len(sleeps), 3)

    def test_the_watcher_retries_a_rate_limited_403_and_ends_on_any_other(self):
        self.server.entries = [entry(3, pr=True)]
        self.server.faults = [(403, {"X-RateLimit-Remaining": "0"}), (403, {"Retry-After": "1"})]
        changed, sleeps = self.run_watch([3], [lambda: None] * 2 + [self.set(entry(3, pr=True, comments=1,
                                                                                      updated=LATER))])
        self.assertEqual(changed, ["pr #3 draft comments=1 labels=: item 3"])
        self.assertEqual(len(sleeps), 3)
        self.server.faults = [(403, {})]
        with self.assertRaisesRegex(watch.Refused, "^403 "):
            self.run_watch([3], [])

    def test_epc_watch_wakes_on_a_pr_of_another_repo_of_the_workspace(self):
        self.server.entries = [entry(3, pr=True), dict(entry(5, pr=True, updated=LATER), repo="lib")]
        with tempfile.TemporaryDirectory(prefix="epicycle-") as scratch:
            ws = Path(scratch)
            (ws / "epicycle.json").write_text(json.dumps({"repos": {
                "repo": {"remotes": {"origin": "https://github.com/owner/repo.git"}},
                "lib": {"remotes": {"origin": "https://github.com/owner/lib.git"}}}}))
            checkout = ws / "main" / "repo"
            env = scratch_repo(checkout, "https://github.com/owner/repo.git", GH_TOKEN="token",
                               EPICYCLE_GITHUB_API=self.api)
            run = subprocess.run([sys.executable, ROOT / "bin" / "epc", "watch", "--pr", "3", "lib#5", "--since", SINCE],
                                 cwd=checkout, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.splitlines(), ["owner/lib pr #5 draft comments=0 labels=: item 5"])
        self.assertTrue(any(path.startswith("/repos/owner/repo/issues?") and "since=" in path
                            for path, _ in self.server.requests))

    def test_a_refused_token_ends_epc_watch_with_status_1(self):
        self.server.faults = [(401, {})]
        with tempfile.TemporaryDirectory(prefix="epicycle-") as scratch:
            run = self.epc_watch(scratch, "https://github.com/owner/repo.git", 3, GH_TOKEN="token",
                                 EPICYCLE_GITHUB_API=self.api)
        self.assertEqual(run.returncode, 1)
        self.assertIn("epc watch: 401", run.stderr)

    def test_epc_watch_names_the_baseline_on_a_host_it_has_no_watcher_for(self):
        with tempfile.TemporaryDirectory(prefix="epicycle-") as scratch:
            run = self.epc_watch(scratch, "https://gitlab.com/owner/repo.git", 3)
        self.assertEqual(run.returncode, 1)
        self.assertIn("no watcher for; read the PRs and issues at the session's start", run.stderr)


class DeliverWatchTest(unittest.TestCase):
    def test_the_skill_starts_the_watcher_only_when_every_open_task_waits_on_the_user(self):
        text = " ".join(DELIVER.read_text(encoding="utf-8").split())
        self.assertIn("Watch only when every open task waits on the user (a labelled draft or a ready PR)", text)
        self.assertIn("run `epc watch --pr <n> … --since <the last noted time>`", text)
        self.assertIn("as a background command", text)
        self.assertIn("re-arm it while the user is still awaited. Stop it once agents work.", text)
        self.assertIn("Codex, GitLab and Forgejo keep the reads of Resuming.", text)

    def test_the_skill_reads_the_board_and_passes_since_at_each_arm(self):
        text = " ".join(DELIVER.read_text(encoding="utf-8").split())
        note = text.index("Before each arm: note the time (`date -u +%Y-%m-%dT%H:%M:%SZ`)")
        read = text.index("then read the board (Resuming's reads); if it shows anything new, act and start over.")
        arm = text.index("After a read showing nothing new, run `epc watch --pr <n> … --since <the last noted time>`")
        self.assertLess(note, read)
        self.assertLess(read, arm)
        self.assertIn("exits 1 (a refused token, an unknown repo, an unsupported host)", text)


if __name__ == "__main__":
    unittest.main()
