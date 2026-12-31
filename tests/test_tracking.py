"""The feature issue's task lines, base and PRs, as feature start and task commands keep them."""

from __future__ import annotations

import atexit
import contextlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from typing import cast
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
GITCONFIG = ROOT / "tests" / "fixtures" / "gitconfig"
BIN = ROOT / "tests" / "bin"
sys.path.insert(0, str(HERE))
from hoststub import NAME  # noqa: E402
from hoststub import HostStub  # noqa: E402
from hoststub import Json  # noqa: E402
from hoststub import Reply  # noqa: E402
from hoststub import orchestrator  # noqa: E402
from test_epicycle import epc_branch  # noqa: E402

sys.path.insert(0, str(ROOT / "lib"))
from epicycle import config  # noqa: E402
from epicycle import fields  # noqa: E402
from epicycle import layout  # noqa: E402
from epicycle import lock  # noqa: E402
from epicycle import membership  # noqa: E402
from epicycle import plan  # noqa: E402
from epicycle import privacy  # noqa: E402
from epicycle import provider  # noqa: E402
from epicycle import tracking  # noqa: E402
from epicycle import worktree  # noqa: E402
from epicycle.body import lines_of  # noqa: E402
from epicycle.git import Failure  # noqa: E402

REPO, LIB = "owner/repo", "owner/lib"
ISSUE = f"/repos/{REPO}/issues/18"
CLOSE_18 = f"`gh api -X PATCH repos/{REPO}/issues/18 -f state=closed`"
# Another workspace of the agents' app.
OTHER = "agents[bot]/22222222"
OPENS = "`epc feature start feat/x --title <title>`"
# The cache folder ENV names, empty at first: git and epc take their turns there.
CACHE = tempfile.mkdtemp(prefix="epicycle-cache.")
atexit.register(shutil.rmtree, CACHE, True)
ENV = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "EPICYCLE_", "GH_"))}
ENV.update(
    GIT_CONFIG_GLOBAL=str(GITCONFIG),
    GIT_CONFIG_NOSYSTEM="1",
    GIT_AUTHOR_NAME="t",
    GIT_AUTHOR_EMAIL="t@example.invalid",
    GIT_COMMITTER_NAME="t",
    GIT_COMMITTER_EMAIL="t@example.invalid",
    XDG_CACHE_HOME=CACHE,
    PATH=os.pathsep.join((str(BIN), os.environ.get("PATH", os.defpath))),
)
COMMIT = re.compile(r"[0-9a-f]{12}")


def git(*args: str | Path, cwd: str | Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=ENV
    ).stdout.strip()


def epc_env(env: Mapping[str, str]) -> dict[str, str]:
    path = env.get("PATH", os.defpath).split(os.pathsep)
    return dict(env, PATH=os.pathsep.join([str(BIN), *(path[1:] if path[0] == str(BIN) else path)]))


def overtaken(
    args: Sequence[str],
    env: Mapping[str, str],
    cwd: Path,
    kind: str,
    name: str,
    act: Callable[[], object],
    epc: Path = ROOT / "bin" / "epc",
) -> subprocess.CompletedProcess[str]:
    """`epc <args>`, started while this process holds name of kind.
    act runs once the command says that it waits for name, ahead of the release."""
    env = epc_env(env)
    with mock.patch.dict(os.environ, env, clear=True), lock.alone(kind, name):
        process = subprocess.Popen(
            [sys.executable, "-B", str(epc), *args],
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert process.stderr is not None
        said = process.stderr.readline()
        act()
    out, err = process.communicate(timeout=120)
    assert name in said and "waiting" in said, (said, out, err)
    return subprocess.CompletedProcess(args, process.returncode, out, err)


def overwritten(host: HostStub, repo: str, number: int) -> None:
    """Puts another writer's change under the next body edit, and a newer edit over it."""
    path = f"/repos/{repo}/issues/{number}"

    def change(editor: str, text: str) -> None:
        held = host.answers[path]["body"]
        host.edit(repo, number, editor=editor, body=f"{held}\n{text}")

    def followed(data: Json) -> Reply:
        host.patch(path, data)
        if "body" in data:
            del host.server.patches[path]
            change("third[bot]", "- newer")
        return 200, host.answers[path]

    host.server.patches[path] = followed
    host.between(path, lambda: change("other[bot]", "- peer"))


def task(k: int) -> layout.Task:
    return layout.Task(f"repo#1.{k}")


class UnreadableTest(unittest.TestCase):
    def test_each_thing_shown_of_a_task_that_epc_cannot_read_is_named(self) -> None:
        read = "- [ ] `#12.1` A: Planned"
        other = "- [ ] `#12.2` B: Planned"
        for line in (
            "- [ ] #12.3 X: Planned",
            "* [ ] `#12.3` X: Planned",
            "  - [ ] `#12.3` X: Planned",
            "  * ~~`#12.3` X~~: Cancelled: y",
            "1. [ ] `#12.3` X: Planned",
            "+ [ ] `#12.3` X: Planned",
            "- [] `#12.3` X: Planned",
            "- [ ]  `#12.3` X: Planned",
            "- [ ] `#12.3` X: In progress (on hold)",
            "```",
        ):
            with self.subTest(line=line):
                text = f"## Tasks\n\n{read}\n{line}\n"
                if line == "```":
                    text += "```\n"
                [named, *_] = tracking.unreadable(lines_of(text)[0], 12)
                self.assertIn(line, named)
        for name, text, said in (
            ("a lower heading", f"### Tasks\n\n{read}", [read, "## Tasks"]),
            ("a longer title", f"## Tasks (this week)\n\n{read}", [read, "## Tasks"]),
            ("a second list", f"## Tasks\n{read}\n## Tasks\n{other}", [other]),
            ("a split list", f"## Tasks\n{read}\n## Follow-ups\n{other}", [other]),
            ("a line above", f"{other}\n## Tasks\n{read}", [other]),
            ("an indented line outside", f"## Tasks\n{read}\n## Notes\n  {other}", [other]),
            ("a fence above", f"```sh\n\n## Tasks\n\n{read}", ["## Tasks", "```sh"]),
            ("an id twice", f"## Tasks\n{read}\n{read}", [read]),
            ("an uncoded section", f"## Tasks\n{read}\n\n## #12.3 X", ["#12.3"]),
            (
                "a section without its line",
                f"## Tasks\n\n{read}\n\n## `#12.1` A\n\n## `#12.3` X",
                ["#12.3"],
            ),
        ):
            with self.subTest(name):
                named_things = tracking.unreadable(lines_of(text)[0], 12)
                self.assertEqual(len(named_things), len(said), named_things)
                for named, value in zip(named_things, said):
                    self.assertIn(value, named)

    def test_a_note_an_empty_section_line_and_a_mention_that_opens_no_task_line_are_free(
        self,
    ) -> None:
        for text in (
            "## Tasks\n\nNothing open.\n\n## Notes\n\n- #12.3 waits\n- [ ] ask about #12.3",
            "## Tasks\n\n## Notes\n\n- [x] #99.1 lands first",
            "- [ ] `#12.1` A: Planned\n\n## Tasks\n\n- [ ] `#12.1` A: Planned",
            "## Tasks\n\n- [ ] `#12.1` A: Planned\n  - a note on #12.3\n  - [ ] a step\n"
            "  ```\n  - [ ] #12.4\n  ```",
        ):
            with self.subTest(text=text):
                self.assertEqual(tracking.unreadable(lines_of(text)[0], 12), [])


class TaskLineTest(unittest.TestCase):
    def test_a_tasks_name_ends_at_a_colon(self) -> None:
        self.assertEqual(
            tracking.put("## Tasks\n\n- [ ] `#1.3`: Planned", task(3), "In progress"),
            "## Tasks\n\n- [ ] `#1.3`: In progress",
        )

    def test_a_new_line_follows_the_last_task_line(self) -> None:
        self.assertEqual(
            tracking.put(
                "## Tasks\n\n- [ ] `#1.1` First: Planned\n\nNotes.\n\n## Decisions",
                task(2),
                "0123456789ab",
                "Second",
            ),
            "## Tasks\n\n- [ ] `#1.1` First: Planned\n- [x] `#1.2` Second: 0123456789ab\n\nNotes.\n\n## Decisions",
        )

    def test_a_new_line_follows_the_nested_lines_of_the_last_task_line(self) -> None:
        self.assertEqual(
            tracking.put(
                "## Tasks\n\n- [ ] `#1.1` A: Planned\n  - a note on 1\n\nNotes.",
                task(2),
                "In progress",
                "B",
            ),
            "## Tasks\n\n- [ ] `#1.1` A: Planned\n  - a note on 1\n- [ ] `#1.2` B: In progress\n\nNotes.",
        )

    def test_a_blocked_line_reads_in_progress_and_a_struck_line_stays_as_it_is(self) -> None:
        text = "## Tasks\n\n- [ ] `#1.1` A: Blocked by #30\n- ~~`#1.2` B~~: Cancelled: covered"
        self.assertEqual(tracking.put(text, task(1), "In progress"), text)
        self.assertEqual(tracking.put(text, task(2), "In progress", "B"), text)
        index, line = tracking.task_lines(list(text.split("\n")), "repo")[task(2)]
        self.assertEqual((index, line.title, line.rank), (3, "B", fields.CANCELLED))

    def test_a_commit_replaces_a_struck_line_keeping_its_title(self) -> None:
        self.assertEqual(
            tracking.put(
                "## Tasks\n\n- ~~`#1.2` B~~: Cancelled: covered", task(2), "0123456789ab", "feat: b"
            ),
            "## Tasks\n\n- [x] `#1.2` B: 0123456789ab",
        )

    def test_a_new_line_follows_the_last_task_line_ahead_of_the_next_section(self) -> None:
        self.assertEqual(
            tracking.put(
                "## Tasks\n\n- [ ] `#1.1` First: Planned\n\n## Decisions\n\nSome.",
                task(2),
                "0123456789ab",
                "Second",
            ),
            "## Tasks\n\n- [ ] `#1.1` First: Planned\n- [x] `#1.2` Second: 0123456789ab\n\n## Decisions\n\nSome.",
        )

    def test_a_new_line_replaces_the_line_of_a_tasks_section_that_reads_nothing_open(self) -> None:
        self.assertEqual(
            tracking.put(
                "## Tasks\n\nNothing open.\n\n## Decisions\n\nSome.",
                task(1),
                "0123456789ab",
                "First",
            ),
            "## Tasks\n\n- [x] `#1.1` First: 0123456789ab\n\n## Decisions\n\nSome.",
        )

    def test_a_new_line_keeps_an_empty_section_line_inside_a_fenced_block_of_tasks(self) -> None:
        self.assertEqual(
            tracking.put("## Tasks\n\n```\nNothing open.\n```", task(1), "0123456789ab", "First"),
            "## Tasks\n\n```\nNothing open.\n```\n- [x] `#1.1` First: 0123456789ab",
        )

    def test_a_body_without_the_tasks_section_gains_it_at_its_end(self) -> None:
        self.assertEqual(
            tracking.put("## Aim\n\nAn aim.\n", task(2), "In progress", "Second"),
            "## Aim\n\nAn aim.\n\n## Tasks\n\n- [ ] `#1.2` Second: In progress",
        )


class FinishCommandTest(unittest.TestCase):
    def test_finish_command_quotes_each_value_shaped_like_a_placeholder_and_writes_the_placeholders_bare(
        self,
    ) -> None:
        self.assertEqual(
            tracking.finish_command("repo#1.1", "<b>", "<message>"),
            "epc task finish repo#1.1 '<b>' -m '<message>'",
        )
        self.assertEqual(
            tracking.finish_command("repo#1.1", "<b>", tracking.MESSAGE),
            "epc task finish repo#1.1 '<b>' -m <message>",
        )


class HostCase(unittest.TestCase):
    def setUp(self) -> None:
        self.host = HostStub().__enter__()
        self.addCleanup(self.host.__exit__)
        self.ws = Path(tempfile.mkdtemp(prefix="epicycle-")).resolve()
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.ws)])
        for repo in (REPO, LIB):
            self.host.repo(repo)
            self.host.permission(repo, "alice", "write")

    def workspace(self, *names: str) -> None:
        (self.ws / "epicycle.json").write_text(
            json.dumps(
                {
                    "repos": {
                        name: {
                            "remotes": {"origin": f"https://github.com/owner/{name}.git"},
                            "check": "true",
                        }
                        for name in names
                    },
                    "user": "alice",
                }
            )
        )
        for name in names:
            remote, source = (
                self.ws / ".remotes" / f"{name}.git",
                self.ws / ".remotes" / f"{name}-source",
            )
            git("init", "-q", "--bare", "-b", "main", str(remote), cwd=self.ws)
            git("init", "-q", "-b", "main", str(source), cwd=self.ws)
            git("commit", "-q", "--allow-empty", "-m", "chore: start", cwd=source)
            git("push", "-q", str(remote), "main", cwd=source)
            git("clone", "-q", str(remote), str(self.ws / "main" / name), cwd=self.ws)

    def epc(
        self, *args: str, ok: bool | None = True, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        run = subprocess.run(
            [sys.executable, "-B", str(ROOT / "bin" / "epc"), *args],
            cwd=self.ws,
            env=epc_env({**ENV, **self.host.env(), **(env or {})}),
            capture_output=True,
            text=True,
            timeout=120,
        )
        if ok:
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        return run

    def feature_issue(
        self,
        body: str = "## Tasks\n\n- [ ] `#18.1` First: Planned",
        number: int = 18,
        branch: str = "feat/x",
        repo: str = REPO,
        author: str = "alice",
    ) -> None:
        self.host.issue(repo, number, author, title=f"`{branch}`: a feature", body=body)

    def start_unissued(self, branch: str, *args: str) -> None:
        """Starts branch, then drops from the host each feature issue the start opened:
        a branch without one."""
        held = {repo: set(issues) for repo, issues in self.host.issues.items()}
        writes = len(self.host.writes)
        self.epc("feature", "start", branch, "--title", "a feature", *args)
        for repo, issues in self.host.issues.items():
            for number in set(issues) - held.get(repo, set()):
                del issues[number], self.host.answers[f"/repos/{repo}/issues/{number}"]
        del self.host.writes[writes:]

    def branch_at(self, branch: str, sha: str) -> None:
        """The host still holds branch, at sha."""
        path = f"/repos/{REPO}/branches/{branch.replace('/', '%2F')}"
        self.host.answers[path] = {"commit": {"sha": sha}}

    def ended(self, number: int, time: str) -> None:
        self.host.pulls[REPO][number]["closed_at"] = time

    def body(self, path: str = ISSUE) -> str:
        return self.host.answers[path]["body"]

    def commit(self, checkout: Path, message: str, name: str = "work.txt") -> str:
        (checkout / name).write_text(f"{message}\n")
        git("add", "-A", cwd=checkout)
        git("commit", "-q", "-m", message, cwd=checkout)
        return git("rev-parse", "HEAD", cwd=checkout)

    def task(
        self,
        k: int | str = "1",
        repo: str = "repo",
        branch: str = "feat/x",
        *args: str,
        number: int = 18,
    ) -> Path:
        task = f"{repo}#{number}.{k}"
        if not (self.ws / branch / repo).exists():
            self.epc("feature", "start", branch, "--repo", repo)
        self.epc("task", "start", task, branch, *args)
        checkout = self.ws / ".tasks" / branch / task.replace("#", "-") / repo
        self.commit(checkout, f"wip {task}", name=f"{task}.txt")
        return checkout

    def second_workspace(self) -> Path:
        """Makes self.ws a workspace holding the origin of repo in the folder kit;
        returns the first workspace."""
        first, self.ws = self.ws, Path(tempfile.mkdtemp(prefix="epicycle-")).resolve()
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.ws)])
        kit = {"remotes": {"origin": f"https://github.com/{REPO}.git"}, "check": "true"}
        (self.ws / "epicycle.json").write_text(json.dumps({"repos": {"kit": kit}}))
        remote = first / ".remotes" / "repo.git"
        git("clone", "-q", str(remote), str(self.ws / "main" / "kit"), cwd=self.ws)
        return first

    def task_commit(self, repo: str = "repo") -> str:
        return git("rev-parse", "refs/heads/feat/x", cwd=self.ws / "main" / repo)[:12]

    def unchecked(
        self,
        task: str,
        commit: str,
        branch: str = "feat/x",
        issue: str = f"{REPO}#18",
        missing: str = "",
    ) -> str:
        missing = f", and {branch} of {missing} has no PR" if missing else ""
        return (
            f"{issue}: task {task} is on {branch} as {commit} but its line does not name a commit{missing}; run "
            f"`epc task finish {task} {branch}`\n"
        )

    def based(self, base_line: str, base_task: str = "#18.9") -> str:
        self.workspace("repo")
        self.feature_issue(number=17)
        self.feature_issue(
            body=f"- {base_line}\n\n## Tasks\n\n- [ ] `#18.2` Second: Planned", branch="feat/y"
        )
        self.epc("feature", "start", "feat/x")
        work = f"feat: base work\n\nTask: {base_task}"
        self.commit(self.ws / "feat/x" / "repo", work, name="base.txt")
        git("push", "-q", "-u", "origin", "feat/x", cwd=self.ws / "feat/x" / "repo")
        self.epc("feature", "start", "feat/y", "--base", "feat/x")
        return self.commit(self.ws / "feat/y" / "repo", "feat: second\n\nTask: #18.2")[:12]

    def drop_feature(self, branch: str) -> None:
        primary = self.ws / "main" / "repo"
        git("worktree", "remove", str(self.ws / branch / "repo"), cwd=primary)
        git("branch", "-q", "-D", branch, cwd=primary)

    def stacked_pulls(self, base_state: str = "merged") -> None:
        """PR 42 into feat/x, whose PR 40 goes into feat/w, which PR 41 merged."""
        self.host.issue(REPO, 16, "alice", title="`feat/w`: a base", state="closed")
        self.feature_issue(number=17)
        self.host.pull(REPO, 41, "alice", head="feat/w", merged=True)
        merged = base_state == "merged"
        self.host.pull(REPO, 40, "alice", base="feat/w", head="feat/x", merged=merged)
        self.host.pull(REPO, 42, "alice", base="feat/x", head="feat/y")

    def chain_hosted(
        self,
        w_state: str = "closed",
        w_pull: Mapping[str, Any] | tuple[()] = (),
        draft_w: bool = False,
        v_author: str = "alice",
        v_pull: Mapping[str, Any] | tuple[()] = (),
    ) -> None:
        """Issue 18 on the base feat/w, whose PR merged into feat/v, whose PR merged into main."""
        self.host.issue(REPO, 16, "alice", title="`feat/v`: an old fix", state="closed")
        self.host.issue(
            REPO, 17, "alice", title="`feat/w`: a base", body="- Base: #16", state=w_state
        )
        v_fields: dict[str, Any] = {"body": "- Closes #16", **dict(v_pull)}
        self.host.pull(
            REPO,
            20,
            v_author,
            head="feat/v",
            merged=True,
            **v_fields,
        )
        w_fields: dict[str, Any] = {"base": "feat/v", "body": "- Closes #17", **dict(w_pull)}
        self.host.pull(
            REPO,
            21,
            "alice",
            head="feat/w",
            merged=True,
            **w_fields,
        )
        if draft_w:
            self.host.pull(REPO, 22, "alice", head="feat/w", body="- Closes #17", draft=True)
        self.feature_issue(body="- Base: #17\n\n## Tasks\n\n- [ ] `#18.1` First: Planned")

    @contextlib.contextmanager
    def issues(self, env: Mapping[str, str] | None = None) -> Generator[tracking.Issues]:
        """The repo's issues read in this process, as `epc` run in the workspace reads them."""
        cwd = os.getcwd()
        with mock.patch.dict(os.environ, {**ENV, **self.host.env(), **(env or {})}, clear=True):
            os.chdir(self.ws)
            try:
                host, _ = provider.provider(f"https://github.com/{REPO}.git")
                assert host is not None
                yield tracking.Issues(provider.session_of(host), [REPO])
            finally:
                os.chdir(cwd)

    def printed(self, check: Callable[[tracking.Issues], list[str]]) -> str:
        with self.issues() as issues, contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(check(issues), [])
        return out.getvalue()


class TrackingTest(HostCase):
    def lib_issue(self) -> None:
        self.workspace("lib")
        self.feature_issue(body="## Tasks\n\n- [ ] `#1.1` First: Planned", number=1, repo=LIB)
        self.epc("feature", "start", "feat/x")

    def test_epc_task_start_lib_1_1_adds_the_task_worktree_in_the_task_folder_lib_1_1_on_its_task_branch_and_marks_the_line_lib_1_1_in_progress(
        self,
    ) -> None:
        self.lib_issue()
        self.epc("task", "start", "lib#1.1", "feat/x")
        checkout = self.ws / ".tasks" / "feat/x" / "lib-1.1" / "lib"
        self.assertEqual(git("branch", "--show-current", cwd=checkout), "task/feat/x/lib-1.1")
        self.assertEqual(
            self.body(f"/repos/{LIB}/issues/1"),
            "## Tasks\n\n- [ ] `#1.1` First: In progress",
        )

    def test_epc_task_finish_lib_1_1_adds_one_commit_with_the_trailer_task_lib_1_1_and_checks_its_line(
        self,
    ) -> None:
        self.lib_issue()
        self.epc("task", "start", "lib#1.1", "feat/x")
        self.commit(self.ws / ".tasks" / "feat/x" / "lib-1.1" / "lib", "wip")
        self.epc("task", "finish", "lib#1.1", "feat/x", "-m", "feat: add the first")
        feature = self.ws / "feat/x" / "lib"
        self.assertEqual(
            git("log", "--format=%B", "-1", cwd=feature), "feat: add the first\n\nTask: #1.1"
        )
        self.assertEqual(git("rev-list", "--count", "main..feat/x", cwd=feature), "1")
        self.assertEqual(
            self.body(f"/repos/{LIB}/issues/1"),
            f"## Tasks\n\n- [x] `#1.1` First: {self.task_commit('lib')}",
        )

    def test_epc_task_finish_refuses_a_task_whose_id_names_an_issue_its_repo_lacks_naming_epc_task_add(
        self,
    ) -> None:
        self.lib_issue()
        self.host.down()
        self.epc("task", "start", "lib#7.1", "feat/x")
        self.host.down(False)
        self.commit(self.ws / ".tasks" / "feat/x" / "lib-7.1" / "lib", "wip")
        head = git("rev-parse", "feat/x", cwd=self.ws / "main" / "lib")
        run = self.epc("task", "finish", "lib#7.1", "feat/x", "-m", "feat: add the stray", ok=False)
        self.assertEqual(
            (run.returncode, run.stderr),
            (
                1,
                "epc task finish: owner/lib has no issue 7, which the task id names; run "
                "`epc task add <issue> --title <title>`\n",
            ),
        )
        self.assertEqual(git("rev-parse", "feat/x", cwd=self.ws / "main" / "lib"), head)
        self.assertEqual(
            self.body(f"/repos/{LIB}/issues/1"), "## Tasks\n\n- [ ] `#1.1` First: Planned"
        )

    def test_epc_sync_writes_no_line_for_a_task_trailer_whose_id_names_another_issue_number(
        self,
    ) -> None:
        self.lib_issue()
        self.commit(self.ws / "feat/x" / "lib", "feat: add the stray\n\nTask: #7.1")
        run = self.epc("sync")
        self.assertIn(
            "owner/lib#1: no line for the task lib#7.1, which names issue #7\n", run.stdout
        )
        self.assertEqual(
            self.body(f"/repos/{LIB}/issues/1"), "## Tasks\n\n- [ ] `#1.1` First: Planned"
        )

    def test_epc_sync_writes_no_line_for_an_open_task_folder_whose_id_names_another_issue_number(
        self,
    ) -> None:
        self.lib_issue()
        self.host.down()
        self.epc("task", "start", "lib#7.1", "feat/x")
        self.host.down(False)
        run = self.epc("sync")
        self.assertIn(
            "owner/lib#1: no line for the task lib#7.1, which names issue #7; remove its task folder and add the task as lib#1.2\n",
            run.stdout,
        )
        self.assertEqual(
            self.body(f"/repos/{LIB}/issues/1"), "## Tasks\n\n- [ ] `#1.1` First: Planned"
        )

    def test_epc_sync_reads_the_task_folder_my_lib_1_1_as_the_task_my_lib_1_1(self) -> None:
        self.host.repo("owner/my-lib")
        self.host.permission("owner/my-lib", "alice", "write")
        self.workspace("my-lib")
        self.feature_issue(
            body="## Tasks\n\n- [ ] `#1.1` First: Planned", number=1, repo="owner/my-lib"
        )
        self.epc("feature", "start", "feat/x")
        self.host.down()
        self.epc("task", "start", "my-lib#1.1", "feat/x")
        self.host.down(False)
        self.assertTrue((self.ws / ".tasks" / "feat/x" / "my-lib-1.1" / "my-lib" / ".git").exists())
        run = self.epc("sync")
        self.assertIn(
            "owner/my-lib#1: task my-lib#1.1 has a task folder, but its line says Planned; run "
            "`epc task start my-lib#1.1`\n",
            run.stdout,
        )
        self.assertEqual(
            self.body("/repos/owner/my-lib/issues/1"), "## Tasks\n\n- [ ] `#1.1` First: Planned"
        )

    def test_epc_task_start_sets_the_tasks_line_on_the_feature_issue_to_in_progress_with_the_task_branch(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue()
        self.epc("feature", "start", "feat/x")
        run = self.epc("task", "start", "repo#18.1", "feat/x")
        self.assertEqual(self.body(), "## Tasks\n\n- [ ] `#18.1` First: In progress")
        self.assertIn("owner/repo#18 task repo#18.1: In progress", run.stdout)

    def test_epc_task_start_refuses_a_branch_other_than_the_one_its_issues_title_names(
        self,
    ) -> None:
        self.workspace("repo")
        self.host.issue(REPO, 18, "alice", title="`feat/other`: another")
        self.start_unissued("feat/x")
        run = self.epc("task", "start", "repo#18.1", "feat/x", ok=False)
        self.assertEqual(
            (run.returncode, run.stderr),
            (
                1,
                "epc task start: owner/repo#18, the issue of repo#18.1, names the branch feat/other in its "
                "title; pass feat/other or no branch\n",
            ),
        )
        self.assertFalse((self.ws / ".tasks").exists())

    def test_epc_task_start_refuses_a_task_with_no_line_naming_epc_task_add(self) -> None:
        self.workspace("repo")
        self.feature_issue()
        self.epc("feature", "start", "feat/x")
        run = self.epc("task", "start", "repo#18.2", "feat/x", ok=False)
        self.assertIn(
            "owner/repo#18 lists no task repo#18.2; its tasks: repo#18.1; run `epc task add 18 --title "
            "<title>`",
            run.stderr,
        )
        self.assertFalse((self.ws / ".tasks").exists())

    def test_epc_task_start_refuses_a_cancelled_task_naming_epc_task_add_and_adds_no_worktree(
        self,
    ) -> None:
        self.workspace("repo")
        lines = "## Tasks\n\n- [ ] `#18.1` First: Planned\n- ~~`#18.2` Second~~: Cancelled: covered"
        self.feature_issue(body=lines)
        self.epc("feature", "start", "feat/x")
        run = self.epc("task", "start", "repo#18.2", "feat/x", ok=False)
        self.assertEqual(
            (run.returncode, run.stderr),
            (
                1,
                "epc task start: repo#18.2 is Cancelled: covered; to do its work, run "
                "`epc task add 18 --title <title>`\n",
            ),
        )
        self.assertFalse((self.ws / ".tasks").exists())
        self.assertEqual(self.body(), lines)

    def test_epc_task_start_in_a_workspace_of_several_repos_names_a_cancelled_tasks_issue_by_owner_and_repo(
        self,
    ) -> None:
        self.workspace("repo", "lib")
        self.feature_issue(body="## Tasks\n\n- ~~`#18.1` First~~: Cancelled: dropped")
        self.epc("feature", "start", "feat/x", "--repo", "repo")
        run = self.epc("task", "start", "repo#18.1", "feat/x", ok=False)
        self.assertEqual(
            (run.returncode, run.stderr),
            (
                1,
                "epc task start: repo#18.1 is Cancelled: dropped; to do its "
                "work, run `epc task add owner/repo#18 --title <title>`\n",
            ),
        )
        self.assertFalse((self.ws / ".tasks").exists())

    def lib_beside(self) -> None:
        self.workspace("repo", "lib")
        self.feature_issue()
        self.feature_issue(body="## Tasks\n\n- [ ] `#4.1` First: Planned", number=4, repo=LIB)
        self.epc("feature", "start", "feat/x", "--repo", "repo,lib")

    def test_epc_task_start_marks_the_line_on_the_issue_of_the_tasks_repo_beside_an_issue_of_the_same_branch_in_another_repo(
        self,
    ) -> None:
        self.lib_beside()
        self.epc("task", "start", "lib#4.1", "feat/x")
        self.assertEqual(
            self.body(f"/repos/{LIB}/issues/4"),
            "## Tasks\n\n- [ ] `#4.1` First: In progress",
        )
        self.assertEqual(self.body(), "## Tasks\n\n- [ ] `#18.1` First: Planned")

    def test_epc_task_start_refuses_an_id_naming_an_issue_its_repo_lacks(self) -> None:
        self.lib_beside()
        run = self.epc("task", "start", "lib#18.1", "feat/x", ok=False)
        self.assertEqual(
            (run.returncode, run.stderr),
            (
                1,
                "epc task start: owner/lib has no issue 18, which the task id names; run "
                "`epc task add <issue> --title <title>`\n",
            ),
        )
        self.assertFalse((self.ws / ".tasks").exists())
        self.assertEqual(self.body(), "## Tasks\n\n- [ ] `#18.1` First: Planned")

    def test_two_issues_of_a_branch_in_one_repo_refuse_naming_both_issues_of_one_branch_in_two_repos_pass(
        self,
    ) -> None:
        self.lib_beside()
        self.epc("task", "start", "repo#18.1", "feat/x")
        self.feature_issue(number=17)
        run = self.epc("sync", ok=False)
        self.assertRegex(
            run.stderr,
            r"owner/repo#1[78] and owner/repo#1[78] .*`epc plan cancel <n> --reason <text>`",
        )

    def test_epc_task_start_ignores_an_issue_titled_for_the_branch_that_an_author_outside_the_core_trust_level_opened(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue(number=17, author="bob")
        self.feature_issue()
        self.epc("feature", "start", "feat/x")
        self.epc("task", "start", "repo#18.1", "feat/x")
        self.assertEqual(self.body(), "## Tasks\n\n- [ ] `#18.1` First: In progress")
        self.assertEqual(
            self.body(f"/repos/{REPO}/issues/17"), "## Tasks\n\n- [ ] `#18.1` First: Planned"
        )

    def test_epc_task_finish_and_epc_sync_print_the_refusal_of_two_issues_titled_for_one_branch(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue()
        self.task()
        self.feature_issue(number=17)
        line = r".*owner/repo#1[78] and owner/repo#1[78] .*`epc plan cancel <n> --reason <text>`.*"
        run = self.epc("task", "finish", "repo#18.1", "feat/x", "-m", "feat: add the first")
        self.assertRegex(run.stdout, rf"\n{line}`epc task finish repo#18\.1 feat/x`")
        self.assertNotIn("cannot read", run.stdout)
        run = self.epc("sync", ok=False)
        self.assertRegex(run.stderr, f"{line}`epc sync`")
        self.assertNotIn("cannot read", run.stderr)

    def test_epc_task_finish_commits_the_task_warns_and_exits_0_when_the_host_fails(self) -> None:
        self.workspace("repo")
        self.feature_issue()
        self.task()
        self.host.down()
        run = self.epc("task", "finish", "repo#18.1", "feat/x", "-m", "feat: add the first")
        self.assertIn("epc: cannot read the feature issue of feat/x: 503", run.stdout)
        self.assertIn("run `epc task finish repo#18.1 feat/x` again\n", run.stdout)
        self.assertEqual(
            git("log", "-1", "--format=%B", "refs/heads/feat/x", cwd=self.ws / "main" / "repo"),
            "feat: add the first\n\nTask: #18.1",
        )
        self.assertFalse((self.ws / ".tasks" / "feat/x" / "repo-18.1").exists())

    def test_epc_task_start_adds_the_worktree_and_warns_when_the_host_cannot_be_reached(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue()
        self.epc("feature", "start", "feat/x")
        run = self.epc(
            "task",
            "start",
            "repo#18.1",
            "feat/x",
            env={"EPICYCLE_GITHUB_API": "http://127.0.0.1:1"},
        )
        self.assertIn("epc: cannot read owner/repo#18:", run.stdout)
        self.assertIn(
            "; repo#18.1 goes on feat/x unchecked, its Waits for included; run `epc task start repo#18.1 feat/x` again\n"
            "",
            run.stdout,
        )
        self.assertTrue((self.ws / ".tasks" / "feat/x" / "repo-18.1" / "repo" / ".git").exists())

    def test_epc_sync_whose_host_answer_is_cut_off_mid_read_prints_one_line_and_no_traceback(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue()
        self.epc("feature", "start", "feat/x")
        self.host.cut()
        run = self.epc("sync", ok=False)
        self.assertNotIn("Traceback", run.stderr)
        self.assertRegex(
            run.stderr, r"\Aepc sync: [^\n]*: IncompleteRead\([^\n]*; run `epc sync` again\n\Z"
        )

    def test_epc_sync_reports_a_finished_task_with_an_unchecked_line_naming_epc_task_finish_writing_none(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue()
        self.task()
        self.host.down()
        self.epc("task", "finish", "repo#18.1", "feat/x", "-m", "feat: add the first")
        self.host.down(False)
        self.host.pull(REPO, 40, "alice", head="feat/x", body="- Closes #18", draft=True)
        self.host.writes.clear()
        run = self.epc("sync")
        self.assertIn(self.unchecked("repo#18.1", self.task_commit()), run.stdout)
        self.assertNotIn("has no PR", run.stdout)
        self.assertEqual(self.body(), "## Tasks\n\n- [ ] `#18.1` First: In progress")
        self.assertEqual(self.host.writes, [])
        with self.subTest("its box ticked by hand"):
            self.host.edit(REPO, 18, body=self.body().replace("- [ ]", "- [x]"))
            run = self.epc("sync")
            self.assertIn(self.unchecked("repo#18.1", self.task_commit()), run.stdout)

    def test_epc_task_start_in_an_agent_session_without_an_app_adds_the_task_worktree_names_epc_agent_setup_in_one_line_and_exits_1(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue()
        self.epc("feature", "start", "feat/x")
        stubs = self.ws / ".stubs"
        stubs.mkdir()
        self.host.cli(stubs)
        self.host.stored = "gho_stored"
        run = self.epc(
            "task",
            "start",
            "repo#18.1",
            "feat/x",
            ok=False,
            env={"EPICYCLE_AGENT": "1", "PATH": f"{stubs}{os.pathsep}{ENV['PATH']}"},
        )
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn("epc agent setup", run.stderr)
        self.assertNotIn("rerun", run.stdout)
        self.assertTrue((self.ws / ".tasks" / "feat/x" / "repo-18.1" / "repo").is_dir())
        self.assertEqual(self.body(), "## Tasks\n\n- [ ] `#18.1` First: Planned")

    def test_epc_sync_tracks_a_feature_issue_the_agents_bot_opened(self) -> None:
        self.host.app(installed=[REPO, LIB])
        self.workspace("repo")
        self.feature_issue(author="agents[bot]")
        self.task()
        self.host.down()
        self.epc("task", "finish", "repo#18.1", "feat/x", "-m", "feat: add the first")
        self.host.down(False)
        self.host.pull(REPO, 40, "alice", head="feat/x", body="- Closes #18", draft=True)
        del self.host.authorizations[:]
        run = self.epc("sync", env=self.host.app_env())
        self.assertIn(self.unchecked("repo#18.1", self.task_commit()), run.stdout)
        self.assertEqual(
            {
                auth
                for _, path, auth in self.host.authorizations
                if path.startswith(f"/repos/{REPO}/") and not path.endswith("/installation")
            },
            {"Bearer ghs_minted1"},
        )

    def test_epc_sync_names_a_pushed_finished_task_with_an_unchecked_line_and_no_pr_in_one_line_one_fix(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue()
        self.task()
        self.host.down()
        self.epc("task", "finish", "repo#18.1", "feat/x", "-m", "feat: add the first")
        self.host.down(False)
        self.host.writes.clear()
        run = self.epc("sync")
        self.assertIn(self.unchecked("repo#18.1", self.task_commit(), missing=REPO), run.stdout)
        self.assertEqual(run.stdout.count("repo#18.1"), 2)
        self.assertEqual(self.host.writes, [])

    def test_epc_sync_joins_the_missing_pr_to_the_newest_unchecked_task_a_finish_without_the_app_included(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue(
            body="## Tasks\n\n- [ ] `#18.1` First: Planned\n- [ ] `#18.2` Second: Planned"
        )
        self.task()
        self.host.down()
        self.epc("task", "finish", "repo#18.1", "feat/x", "-m", "feat: add the first")
        first = self.task_commit()
        self.host.down(False)
        self.task("2")
        self.epc(
            "task",
            "finish",
            "repo#18.2",
            "feat/x",
            "-m",
            "feat: add the second",
            ok=False,
            env={"EPICYCLE_AGENT": "1"},
        )
        self.host.writes.clear()
        run = self.epc("sync")
        self.assertIn(self.unchecked("repo#18.1", first), run.stdout)
        self.assertIn(self.unchecked("repo#18.2", self.task_commit(), missing=REPO), run.stdout)
        self.assertNotIn("has no PR; open it", run.stdout)
        self.assertEqual(self.host.writes, [])

    def test_epc_task_finish_of_a_finished_task_without_a_folder_checks_its_line_and_opens_its_pr(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue()
        self.task()
        self.host.down()
        self.epc("task", "finish", "repo#18.1", "feat/x", "-m", "feat: add the first")
        self.host.down(False)
        head = self.task_commit()
        run = self.epc("task", "finish", "repo#18.1")
        self.assertIn(f"epc: task repo#18.1 is on feat/x as {head} already\n", run.stdout)
        self.assertEqual(self.task_commit(), head)
        self.assertEqual(self.body(), f"## Tasks\n\n- [x] `#18.1` First: {head}")
        self.assertEqual(
            [entry["head"]["ref"] for entry in self.host.pulls[REPO].values()], ["feat/x"]
        )
        self.assertIn("opened: draft PR of feat/x into main", run.stdout)
        self.assertNotIn("git push", run.stdout)

    def test_epc_task_finish_of_a_finished_task_whose_issue_goes_unread_names_its_line_staying_unchecked(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue()
        self.task()
        self.host.down()
        self.epc("task", "finish", "repo#18.1", "feat/x", "-m", "feat: add the first")
        head = self.task_commit()
        run = self.epc("task", "finish", "repo#18.1", "feat/x", ok=None)
        self.assertIn(
            "; repo#18.1 on feat/x stays unchecked; run `epc task finish repo#18.1 feat/x` again\n",
            run.stdout,
        )
        self.assertNotIn("goes on unchecked", run.stdout)
        self.assertEqual(self.task_commit(), head)

    def test_epc_task_finish_refuses_an_unfinished_task_without_its_message(self) -> None:
        self.workspace("repo")
        self.feature_issue()
        self.task()
        run = self.epc("task", "finish", "repo#18.1", ok=False)
        self.assertEqual(
            run.stderr,
            "epc task finish: repo#18.1 is unfinished; run "
            "`epc task finish repo#18.1 feat/x -m <message>`\n",
        )

    def test_epc_sync_reports_a_finished_task_the_issue_has_no_line_for_and_writes_none(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue()
        self.epc("feature", "start", "feat/x")
        self.commit(self.ws / "feat/x" / "repo", "fix(app): mend the first\n\nTask: #18.2")
        run = self.epc("sync")
        self.assertIn(self.unchecked("repo#18.2", self.task_commit()), run.stdout)
        self.assertEqual(self.body(), "## Tasks\n\n- [ ] `#18.1` First: Planned")

    def test_epc_sync_leaves_a_feature_issue_a_team_author_opened_untracked(self) -> None:
        self.host.association(REPO, "tess", "COLLABORATOR")
        self.host.permission(REPO, "tess", "triage")
        self.workspace("repo")
        self.feature_issue(author="tess")
        self.start_unissued("feat/x")
        self.commit(self.ws / "feat/x" / "repo", "fix(app): mend the first\n\nTask: #18.2")
        self.host.writes.clear()
        run = self.epc("sync")
        self.assertNotIn(self.unchecked("repo#18.2", self.task_commit()), run.stdout)
        self.assertEqual(self.body(), "## Tasks\n\n- [ ] `#18.1` First: Planned")
        self.assertEqual(
            [path for path, _ in self.host.writes if path.startswith(f"/repos/{REPO}/issues/18")],
            [],
        )

    def test_epc_sync_names_an_open_task_folders_planned_line_with_epc_task_start_which_marks_it(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue()
        self.epc("feature", "start", "feat/x")
        self.host.down()
        self.epc("task", "start", "repo#18.1", "feat/x")
        self.host.down(False)
        run = self.epc("sync")
        self.assertIn(
            "owner/repo#18: task repo#18.1 has a task folder, but its line says Planned; run "
            "`epc task start repo#18.1`\n",
            run.stdout,
        )
        self.assertEqual(self.body(), "## Tasks\n\n- [ ] `#18.1` First: Planned")
        self.epc("task", "start", "repo#18.1")
        self.assertEqual(self.body(), "## Tasks\n\n- [ ] `#18.1` First: In progress")

    def test_epc_sync_names_each_task_in_progress_with_its_commits_and_changes(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue(
            body="## Tasks\n\n- [ ] `#18.1` First: Planned\n- [ ] `#18.2` Second: Planned\n"
            "- [ ] `#18.3` Third: Planned"
        )
        self.epc("feature", "start", "feat/x")
        for k in (1, 2, 3):
            self.epc("task", "start", f"repo#18.{k}", "feat/x")
        folder = self.ws / ".tasks" / "feat/x"
        (folder / "repo-18.2" / "repo" / "edit.txt").write_text("edit\n")
        self.commit(folder / "repo-18.3" / "repo", "wip")
        out = self.epc("sync").stdout.splitlines()
        self.assertEqual(
            [line for line in out if line.startswith("repo#")],
            [
                f"repo#{task} in progress: {state}; run `epc task view {view}`"
                for task, state, view in (
                    ("18.1", "0 commits ahead of feat/x, no uncommitted changes", "'repo#18.1'"),
                    ("18.2", "0 commits ahead of feat/x, uncommitted changes", "'repo#18.2'"),
                    ("18.3", "1 commit ahead of feat/x, no uncommitted changes", "'repo#18.3'"),
                )
            ],
        )

    def test_epc_pr_ready_that_cannot_fetch_origin_names_the_command_to_run_again(self) -> None:
        self.workspace("repo")
        self.feature_issue()
        self.host.pull(REPO, 40, "alice", head="feat/x", body="- Closes #18")
        (self.ws / ".remotes" / "repo.git").rename(self.ws / ".remotes" / "away.git")
        run = self.epc("pr", "ready", f"{REPO}#40", ok=False)
        self.assertEqual((run.returncode, run.stderr.count("\n")), (1, 1), run.stderr)
        self.assertIn(f"run `epc pr ready '{REPO}#40'` again once origin is reachable", run.stderr)

    def test_epc_sync_names_a_landed_task_whose_line_is_struck_and_leaves_the_line(self) -> None:
        self.workspace("repo")
        lines = "## Tasks\n\n- [ ] `#18.1` First: Planned\n- ~~`#18.2` Second~~: Cancelled: the first covers it"
        self.feature_issue(body=lines)
        self.epc("feature", "start", "feat/x")
        self.commit(self.ws / "feat/x" / "repo", "feat: second\n\nTask: #18.2")
        run = self.epc("sync")
        self.assertEqual(self.body(), lines)
        self.assertIn(self.unchecked("repo#18.2", self.task_commit()), run.stdout)

    def test_epc_sync_keeps_an_in_progress_line_that_has_no_task_folder_and_no_task_commit(
        self,
    ) -> None:
        self.workspace("repo")
        lines = "## Tasks\n\n- [ ] `#18.1` First: In progress\n- [ ] `#18.2` Second: Planned"
        self.feature_issue(body=lines)
        self.epc("feature", "start", "feat/x")
        self.epc("sync")
        self.assertEqual(self.body(), lines)
        self.assertEqual(self.host.writes, [])

    def test_epc_sync_reads_the_trailers_from_origins_base_where_the_workspace_holds_no_local_base_branch(
        self,
    ) -> None:
        commit = self.based("Base: `feat/x`")
        self.drop_feature("feat/x")
        run = self.epc("sync")
        self.assertEqual(run.stdout.count("its line does not name a commit"), 1, run.stdout)
        self.assertIn(self.unchecked("repo#18.2", commit, "feat/y"), run.stdout)

    def test_epc_sync_reads_a_features_task_lines_after_its_base_feature_merged_and_its_branch_is_gone(
        self,
    ) -> None:
        commit = self.based("Base: #17")
        git("push", "-q", "origin", "feat/x:main", ":feat/x", cwd=self.ws / "feat/x" / "repo")
        self.drop_feature("feat/x")
        self.host.answers[f"/repos/{REPO}/issues/17"]["state"] = "closed"
        self.host.pull(REPO, 40, "alice", head="feat/x", body="- Closes #17", merged=True)
        run = self.epc("sync")
        self.assertEqual(run.stdout.count("its line does not name a commit"), 1, run.stdout)
        self.assertIn(self.unchecked("repo#18.2", commit, "feat/y"), run.stdout)

    def test_a_base_line_naming_a_branch_takes_its_open_feature_issue_over_a_merged_pr_of_an_earlier_feature(
        self,
    ) -> None:
        commit = self.based("Base: `feat/x`")
        self.host.issue(REPO, 5, "alice", title="`feat/x`: an earlier feature", state="closed")
        self.host.pull(REPO, 10, "alice", head="feat/x", body="- Closes #5", merged=True)
        self.ended(10, "2025-12-31T00:00:00Z")
        self.branch_at("feat/x", git("rev-parse", "feat/x", cwd=self.ws / "main" / "repo"))
        run = self.epc("sync")
        self.assertEqual(run.stdout.count("its line does not name a commit"), 1, run.stdout)
        self.assertIn(self.unchecked("repo#18.2", commit, "feat/y"), run.stdout)

    def test_a_finish_whose_push_origin_refuses_keeps_worktree_and_line_naming_epc_task_finish_in_one_line(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue()
        checkout = self.task()
        head = git("rev-parse", "feat/x", cwd=self.ws / "main" / "repo")
        hook = self.ws / ".remotes" / "repo.git" / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\necho 'the remote refuses every push' >&2\nexit 1\n")
        hook.chmod(0o755)
        run = self.epc(
            "task", "finish", "repo#18.1", "feat/x", "-m", "feat: add the first", ok=False
        )
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertTrue(run.stderr.startswith("epc task finish: git -C "), run.stderr)
        self.assertIn("the remote refuses every push", run.stderr)
        self.assertEqual(git("branch", "--list", "feat/x", cwd=hook.parents[1]), "")
        self.assertTrue(
            run.stderr.endswith(
                "; feat/x and the task stay as they were: once origin takes the push, "
                "run `epc task finish repo#18.1 feat/x -m <message>` again\n"
            ),
            run.stderr,
        )
        self.assertEqual(self.body(), "## Tasks\n\n- [ ] `#18.1` First: In progress")
        self.assertEqual(git("rev-parse", "feat/x", cwd=self.ws / "main" / "repo"), head)
        self.assertEqual(git("branch", "--show-current", cwd=checkout), "task/feat/x/repo-18.1")

    def test_epc_task_finish_of_a_task_finished_without_the_app_pushes_checks_its_line_and_opens_its_pr(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue()
        self.task()
        self.epc(
            "task",
            "finish",
            "repo#18.1",
            "feat/x",
            "-m",
            "feat: add the first",
            ok=False,
            env={"EPICYCLE_AGENT": "1"},
        )
        head = self.task_commit()
        self.assertEqual(self.body(), "## Tasks\n\n- [ ] `#18.1` First: In progress")
        run = self.epc("task", "finish", "repo#18.1", "feat/x")
        self.assertRegex(run.stdout, r" push -q origin [0-9a-f]{40}:refs/heads/feat/x\n")
        self.assertEqual(
            git("rev-parse", "refs/heads/feat/x", cwd=self.ws / ".remotes" / "repo.git")[:12], head
        )
        self.assertEqual(self.task_commit(), head)
        self.assertEqual(self.body(), f"## Tasks\n\n- [x] `#18.1` First: {head}")
        self.assertEqual(
            [entry["head"]["ref"] for entry in self.host.pulls[REPO].values()], ["feat/x"]
        )

    def test_epc_task_finish_of_a_finished_task_whose_folder_remains_removes_it_and_commits_nothing_twice(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue()
        checkout = self.task()
        git("switch", "-q", "--detach", "feat/x", cwd=checkout)
        git("merge", "-q", "--squash", "task/feat/x/repo-18.1", cwd=checkout)
        git("commit", "-q", "-m", "feat: add the first\n\nTask: #18.1", cwd=checkout)
        git(
            "merge",
            "-q",
            "--ff-only",
            git("rev-parse", "HEAD", cwd=checkout),
            cwd=self.ws / "feat/x" / "repo",
        )
        head = self.task_commit()
        run = self.epc("task", "finish", "repo#18.1", "feat/x", "-m", "feat: add the first again")
        self.assertEqual(self.task_commit(), head)
        self.assertEqual(
            git("rev-list", "--count", "main..feat/x", cwd=self.ws / "main" / "repo"), "1"
        )
        self.assertFalse((self.ws / ".tasks" / "feat/x" / "repo-18.1").exists(), run.stdout)
        self.assertEqual(self.body(), f"## Tasks\n\n- [x] `#18.1` First: {head}")

    def test_a_base_line_naming_a_branch_gives_the_base_as_one_naming_an_issue_does(self) -> None:
        commit = self.based("Base: #17")
        run = self.epc("sync")
        self.assertEqual(run.stdout.count("its line does not name a commit"), 1, run.stdout)
        self.assertIn(self.unchecked("repo#18.2", commit, "feat/y"), run.stdout)
        self.host.answers[ISSUE]["body"] = (
            "- Base: `feat/x`\n\n## Tasks\n\n- [ ] `#18.2` Second: Planned"
        )
        run = self.epc("sync")
        self.assertEqual(run.stdout.count("its line does not name a commit"), 1, run.stdout)
        self.assertIn(self.unchecked("repo#18.2", commit, "feat/y"), run.stdout)

    def test_epc_sync_keeps_the_line_of_a_task_whose_trailer_came_in_with_a_merged_branch(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue(
            body="## Tasks\n\n- [ ] `#18.1` First: Planned\n- [ ] `#18.2` Second: Planned"
        )
        self.epc("feature", "start", "feat/x")
        primary, checkout = self.ws / "main" / "repo", self.ws / "feat/x" / "repo"
        git("branch", "feat/other", "main", cwd=primary)
        git("worktree", "add", "-q", str(self.ws / "other"), "feat/other", cwd=primary)
        self.commit(
            self.ws / "other", "feat: another feature's task\n\nTask: #18.2", name="other.txt"
        )
        self.commit(checkout, "feat: add the first\n\nTask: #18.1")
        git(
            "merge",
            "-q",
            "--no-ff",
            "-m",
            "Merge branch 'feat/other' into feat/x",
            "feat/other",
            cwd=checkout,
        )
        first = git("rev-parse", "HEAD^1", cwd=checkout)[:12]
        run = self.epc("sync")
        self.assertIn(self.unchecked("repo#18.1", first), run.stdout)
        self.assertNotIn("repo#18.2", run.stdout)

    def test_a_feature_issue_the_tokens_own_login_opened_counts_without_write_access(self) -> None:
        self.host.login = "carol"
        self.workspace("repo")
        self.feature_issue(author="carol")
        self.epc("feature", "start", "feat/x")
        self.epc("task", "start", "repo#18.1", "feat/x")
        self.assertEqual(self.body(), "## Tasks\n\n- [ ] `#18.1` First: In progress")


class FinishOrderTest(HostCase):
    """A finish of repo#18.1 beside another command on that task, each order forced by a gate."""

    FINISH = ("task", "finish", "repo#18.1", "feat/x", "-m", "feat: add the first")
    CANCEL = ("task", "cancel", "repo#18.1", "--reason", "dropped")

    def setUp(self) -> None:
        super().setUp()
        self.workspace("repo")
        self.feature_issue()
        self.primary = self.ws / "main" / "repo"
        self.reached, self.answer = self.ws / "reached", self.ws / "answer"
        os.mkfifo(self.reached)
        os.mkfifo(self.answer)

    def gate(self, **entry: object) -> None:
        """Sets fields of the repo's entry in the workspace's epicycle.json."""
        path = self.ws / "epicycle.json"
        data = json.loads(path.read_text())
        data["repos"]["repo"].update(entry)
        path.write_text(json.dumps(data))

    def stop(self) -> str:
        """A shell command that stops until passed gives its exit status."""
        reached, answer = shlex.quote(str(self.reached)), shlex.quote(str(self.answer))
        return f"echo >{reached}; exit $(cat {answer})"

    def started(self, *args: str) -> subprocess.Popen[str]:
        run = subprocess.Popen(
            [sys.executable, "-B", str(ROOT / "bin" / "epc"), *args],
            cwd=self.ws,
            env=epc_env({**ENV, **self.host.env()}),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(run.communicate)
        self.addCleanup(run.kill)
        return run

    def stopped(self, *args: str) -> subprocess.Popen[str]:
        """The command, once it stands at the gate."""
        run = self.started(*args)
        subprocess.run(["cat", str(self.reached)], capture_output=True, timeout=60, check=True)
        return run

    def passed(self, status: int = 0) -> None:
        self.answer.write_text(f"{status}\n")

    def result(self, run: subprocess.Popen[str]) -> tuple[int, str]:
        """(the exit status, stderr)."""
        _, stderr = run.communicate(timeout=120)
        return run.returncode, stderr

    def head(self, ref: str = "feat/x") -> str:
        return git("rev-parse", ref, cwd=self.primary)

    def test_a_task_blocked_or_cancelled_during_its_check_is_not_landed(self) -> None:
        checkout = self.task()
        self.gate(check=self.stop())
        head, work = self.head(), self.head("task/feat/x/repo-18.1")
        struck = "## Tasks\n\n- ~~`#18.1` First~~: Cancelled: dropped"
        cases: tuple[tuple[Callable[[], object], str], ...] = (
            (lambda: self.epc("task", "block", "repo#18.1", "900"), "epc task unblock repo#18.1"),
            (lambda: self.host.edit(REPO, 18, body=struck), "Cancelled: dropped"),
        )
        for change, said in cases:
            with self.subTest(said):
                finish = self.stopped(*self.FINISH)
                change()
                line = self.body()
                self.passed()
                status, stderr = self.result(finish)
                self.assertEqual((status, len(stderr.splitlines())), (1, 1), stderr)
                self.assertIn(said, stderr)
                self.assertEqual(self.body(), line)
                self.assertEqual(self.head(), head)
                remote = self.ws / ".remotes" / "repo.git"
                self.assertEqual(git("branch", "--list", "feat/x", cwd=remote), "")
                self.assertEqual(git("status", "--porcelain", "--branch", cwd=checkout)[:3], "## ")
                self.assertEqual(git("branch", "--show-current", cwd=checkout)[:5], "task/")
                self.assertEqual(self.head("task/feat/x/repo-18.1"), work)
            self.feature_issue(body="## Tasks\n\n- [ ] `#18.1` First: In progress")

    def test_a_finish_whose_pr_merges_during_its_check_names_the_merge_and_the_way_out(
        self,
    ) -> None:
        self.task()
        self.gate(check=self.stop())
        work, merged = self.head("task/feat/x/repo-18.1")[:12], self.head("main")
        for state in ("closed", "open"):
            with self.subTest(state=state):
                self.host.pull(REPO, 19, "alice", head="feat/x", draft=True)
                self.host.edit(REPO, 18, state="open")
                finish = self.stopped(*self.FINISH)
                self.host.pull(REPO, 19, "alice", head="feat/x", merged=True, sha=merged)
                self.host.edit(REPO, 18, state=state)
                self.passed()
                status, stderr = self.result(finish)
                self.assertEqual((status, len(stderr.splitlines())), (1, 1), stderr)
                self.assertIn(f"{REPO}#19", stderr)
                self.assertIn(work, stderr)
                self.assertEqual(
                    re.findall("`(.*?)`", stderr), ["epc task cancel repo#18.1 --reason <text>"]
                )
        remote = self.ws / ".remotes" / "repo.git"
        self.assertEqual(git("branch", "--list", "feat/x", cwd=remote), "")

    def test_a_cancel_waits_for_a_finish_and_removes_a_task_that_did_not_land(self) -> None:
        for status in (1, 0):
            with self.subTest("landed" if status == 0 else "a failed check"):
                checkout = self.task()
                self.gate(check=self.stop())
                finish = self.stopped(*self.FINISH)
                cancel = self.started(*self.CANCEL)
                assert cancel.stderr is not None
                self.assertIn("repo#18.1", cancel.stderr.readline())
                self.assertTrue(checkout.exists())
                self.passed(status)
                self.assertEqual(self.result(finish)[0], status)
                ended, stderr = self.result(cancel)
                self.assertFalse(checkout.exists())
                if status:
                    self.assertEqual((ended, stderr), (0, ""))
                    self.assertIn("Cancelled: dropped", self.body())
                    self.feature_issue()
                else:
                    self.assertEqual(ended, 1)
                    self.assertIn(f"git revert {self.task_commit()}", stderr)
                    self.assertIn(f"- [x] `#18.1` First: {self.task_commit()}", self.body())

    def test_a_second_finish_and_one_beside_a_cancel_refuse_naming_the_rerun(self) -> None:
        self.task()
        again = "run `epc task finish repo#18.1 feat/x -m <message>` again"
        self.gate(check=self.stop(), checkout={"teardown": self.stop()})
        for held, status in ((self.FINISH, 1), (self.CANCEL, 0)):
            with self.subTest(held[1]):
                holder = self.stopped(*held)
                run = self.epc(*self.FINISH, ok=False)
                self.assertEqual((run.returncode, len(run.stderr.splitlines())), (1, 1))
                self.assertIn(again, run.stderr)
                self.passed(status)
                self.assertEqual(self.result(holder)[0], status)
        self.assertIn("Cancelled: dropped", self.body())

    def test_a_finish_whose_line_the_host_refuses_fails_and_its_task_stays_finished(self) -> None:
        checkout = self.task()
        self.host.refuse(ISSUE, 500)
        run = self.epc(*self.FINISH, ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn("run `epc task finish repo#18.1 feat/x` again", run.stderr)
        self.assertFalse(checkout.exists())
        self.host.refuse(ISSUE, None)
        self.assertEqual(self.body(), "## Tasks\n\n- [ ] `#18.1` First: In progress")
        commit = self.task_commit()
        run = self.epc(*self.CANCEL, ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn(f"git revert {commit}", run.stderr)
        self.assertIn("run `epc task finish repo#18.1 feat/x`", run.stderr)
        self.assertEqual(self.body(), "## Tasks\n\n- [ ] `#18.1` First: In progress")
        for line in (
            "- [ ] `#18.1` First: Blocked by #900",
            "- ~~`#18.1` First~~: Cancelled: dropped",
        ):
            with self.subTest("the commit decides over a later line", line=line):
                self.host.edit(REPO, 18, body=f"## Tasks\n\n{line}")
                self.epc("task", "finish", "repo#18.1", "feat/x")
                self.assertEqual(self.body(), f"## Tasks\n\n- [x] `#18.1` First: {commit}")

    def test_a_cancel_after_a_killed_finish_waits_for_the_process_of_its_steps(self) -> None:
        self.task()
        self.gate(check=self.stop())
        finish = self.stopped(*self.FINISH)
        finish.kill()
        finish.wait()
        cancel = self.started(*self.CANCEL)
        assert cancel.stderr is not None
        self.assertIn("repo#18.1", cancel.stderr.readline())
        self.passed()
        status, stderr = self.result(cancel)
        self.assertEqual(status, 1)
        self.assertIn(f"git revert {self.task_commit()}", stderr)
        self.epc("task", "finish", "repo#18.1", "feat/x")
        self.assertEqual(self.body(), f"## Tasks\n\n- [x] `#18.1` First: {self.task_commit()}")

    def test_a_cancel_refuses_a_task_another_workspace_landed_and_an_unread_origin(self) -> None:
        self.task()
        git("push", "-q", "-u", "origin", "feat/x", cwd=self.ws / "feat/x" / "repo")
        first = self.second_workspace()
        second = self.ws
        self.epc("feature", "take", "feat/x")
        self.ws = first
        self.host.refuse(ISSUE, 500)
        self.epc(*self.FINISH, ok=False)
        self.host.refuse(ISSUE, None)
        commit, line = self.task_commit(), self.body()
        self.ws = second
        cancel = ("task", "cancel", "kit#18.1", "--reason", "dropped")
        run = self.epc(*cancel, ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn(f"git revert {commit}", run.stderr)
        (first / ".remotes" / "repo.git").rename(first / "gone")
        run = self.epc(*cancel, ok=False)
        self.assertEqual((run.returncode, len(run.stderr.splitlines())), (1, 1), run.stderr)
        self.assertIn("run `epc task cancel kit#18.1 --reason dropped` again", run.stderr)
        self.assertEqual(self.body(), line)

    def test_a_task_of_a_feature_with_a_ready_pr_does_not_start(self) -> None:
        self.epc("feature", "start", "feat/x")
        self.host.pull(REPO, 19, "alice", head="feat/x")
        self.host.writes.clear()
        run = self.epc("task", "start", "repo#18.1", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn("run `epc pr draft 19`, then `epc task start repo#18.1` again", run.stderr)
        run = self.epc("task", "start", "repo#18.1", "--take", ok=False)
        self.assertIn("then `epc task start repo#18.1 --take` again", run.stderr)
        self.assertEqual(self.host.writes, [])
        self.assertFalse((self.ws / ".tasks").exists())
        self.assertEqual(git("branch", "--list", "task/*", cwd=self.primary), "")


class EpicOfTest(unittest.TestCase):
    def test_an_issues_epic_is_its_parent_unless_that_is_a_feature_or_gone(self) -> None:
        def issue(number: int, title: str, parent: int | None = None) -> provider.Details:
            return provider.Details(
                *("owner/repo", number, "issue", "open", "alice", title, ""),
                *((), "", "", False),
                parent=("owner/repo", parent) if parent else None,
            )

        epic, feature = issue(33, "An epic"), issue(30, "`feat/w`: a feature")

        class Session:
            def item(self, repo: str, number: int) -> provider.Details | None:
                return {33: epic, 30: feature}.get(number)

        session = cast(provider.Session, Session())
        for parent, found in ((33, epic), (30, None), (31, None), (None, None)):
            with self.subTest(parent=parent):
                self.assertEqual(tracking.epic_of(session, issue(18, "title", parent)), found)

    def test_a_parent_refused_for_good_is_no_epic_and_another_failure_is_raised(self) -> None:
        child = provider.Details(
            *("owner/repo", 18, "issue", "open", "alice", "title", ""),
            *((), "", "", False),
            parent=("owner/plans", 33),
        )
        for status, passes in ((403, True), (401, False), (429, False), (500, False)):
            with self.subTest(status=status):
                error = provider.HostError("refused", status)
                session = cast(provider.Session, mock.Mock(item=mock.Mock(side_effect=error)))
                if passes:
                    self.assertIsNone(tracking.epic_of(session, child))
                else:
                    self.assertRaises(provider.HostError, tracking.epic_of, session, child)


class BaseLineTest(unittest.TestCase):
    def test_a_base_line_follows_the_list_opening_the_body(self) -> None:
        self.assertEqual(
            tracking.with_line("- Epic: #33\n\n## Tasks", fields.BASE, "- Base: #17"),
            "- Epic: #33\n- Base: #17\n\n## Tasks",
        )

    def test_a_base_line_opens_a_body_without_a_list(self) -> None:
        self.assertEqual(
            tracking.with_line("## Tasks\n", fields.BASE, "- Base: `feat/x`"),
            "- Base: `feat/x`\n\n## Tasks",
        )

    def test_a_body_holding_a_base_line_stays(self) -> None:
        self.assertEqual(
            tracking.with_line("- Base: #3\n\n## Tasks", fields.BASE, "- Base: #17"),
            "- Base: #3\n\n## Tasks",
        )

    def test_an_owner_or_base_line_under_a_heading_is_text(self) -> None:
        text = "## `#18.1` First\n\n- Owner: `x`\n- Base: feat/w"
        self.assertIsNone(tracking.owner_of(text))
        self.assertIsNone(plan.base_index(text))
        self.assertEqual(tracking.with_base(text, "- Base: `main`"), f"- Base: `main`\n\n{text}")


class FeaturePullTest(HostCase):
    def pulls(self, repo: str = REPO) -> dict[int, Json]:
        return dict(self.host.pulls.get(repo, {}))

    def made(self, repo: str = REPO) -> Json:
        posted = [path for path, _ in self.host.writes if path == f"/repos/{repo}/pulls"]
        self.assertEqual(len(posted), 1, self.host.writes)
        return max(self.host.pulls[repo].values(), key=lambda entry: entry["number"])

    def finish_task(
        self,
        k: str = "1",
        repo: str = "repo",
        ok: bool = True,
        number: int = 18,
    ) -> subprocess.CompletedProcess[str]:
        self.task(k, repo, number=number)
        return self.epc(
            "task",
            "finish",
            f"{repo}#{number}.{k}",
            "feat/x",
            "-m",
            f"feat: add task {k}",
            ok=ok,
        )

    def test_a_feature_whose_issues_title_holds_a_private_term_gets_its_pr(self) -> None:
        self.workspace("repo")
        (self.ws / privacy.LIST).parent.mkdir(exist_ok=True)
        (self.ws / privacy.LIST).write_text("feature\n")
        self.feature_issue()
        self.finish_task()
        self.assertIn("a feature", self.made()["title"])

    def test_epc_task_finish_opens_the_features_draft_pr_after_its_push_its_body_the_closes_line_alone(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue()
        run = self.finish_task()
        pull = self.made()
        self.assertEqual(pull["body"], "- Closes #18")
        self.assertTrue(pull["draft"])
        self.assertEqual(pull["head"]["ref"], "feat/x")
        self.assertIn("owner/repo#19 opened: draft PR of feat/x into main", run.stdout)
        self.assertLess(
            run.stdout.index(":refs/heads/feat/x\n"), run.stdout.index("owner/repo#19 opened")
        )
        self.assertIn(" push -q origin ", run.stdout)

    def test_the_prs_base_is_the_branch_of_the_issue_the_feature_issues_base_line_names_with_no_base_in_the_branchs_local_config(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue(number=17, branch="feat/w")
        self.feature_issue(body="- Base: #17\n\n## Tasks\n\n- [ ] `#18.1` First: Planned")
        self.epc("feature", "start", "feat/w")
        git("push", "-q", "-u", "origin", "feat/w", cwd=self.ws / "feat/w" / "repo")
        self.epc("feature", "start", "feat/x")
        git("config", "--unset", "branch.feat/x.epicycleBase", cwd=self.ws / "main" / "repo")
        self.finish_task()
        self.assertEqual(self.made()["base"]["ref"], "feat/w")

    def epic_of_12(self, epic_repo: str = REPO) -> None:
        self.host.issue(epic_repo, 33, "alice", title="An epic", body="## Aim\n\nAn aim.")
        self.host.sub_issues(epic_repo, 33, (REPO, 12))
        self.host.issue(
            REPO,
            12,
            "alice",
            title="`feat/x`: a feature",
            body="## Tasks\n\n- [ ] `#12.1` First: Planned",
        )

    def test_the_first_finish_opens_a_draft_titled_by_its_issue_naming_its_epic(
        self,
    ) -> None:
        self.workspace("repo")
        self.epic_of_12()
        self.finish_task(number=12)
        pull = self.made()
        self.assertTrue(pull["draft"])
        self.assertEqual(
            (pull["title"], pull["body"]),
            (
                "a feature",
                "- Closes #12\n- Epic: #33",
            ),
        )

    def test_epc_task_finish_opens_the_repos_draft_pr_its_closes_line_naming_the_repos_own_issue_and_its_epic_of_another_repo(
        self,
    ) -> None:
        self.workspace("repo", "lib")
        self.feature_issue()
        self.feature_issue(body="## Tasks\n\n- [ ] `#4.1` First: Planned", number=4, repo=LIB)
        self.host.issue(REPO, 33, "alice", title="An epic", body="## Aim\n\nAn aim.")
        self.host.sub_issues(REPO, 33, (LIB, 4))
        self.epc("feature", "start", "feat/x", "--repo", "repo,lib")
        self.task("1", "lib", number=4)
        self.epc("task", "finish", "lib#4.1", "feat/x", "-m", "feat: add the first")
        pull = self.made(LIB)
        self.assertEqual(pull["body"], f"- Closes #4\n- Epic: {REPO}#33")
        self.assertTrue(pull["draft"])
        self.assertEqual(self.pulls(), {})
        self.assertEqual(
            self.body(f"/repos/{LIB}/issues/4"),
            f"## Tasks\n\n- [x] `#4.1` First: {self.task_commit('lib')}",
        )

    def test_epc_task_finish_leaves_a_pr_that_belongs_to_the_feature_as_it_is_a_closed_one_included(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue()
        self.host.pull(REPO, 30, "alice", head="feat/x", body="- Closes #18", state="closed")
        self.finish_task()
        self.assertEqual(list(self.pulls()), [30])
        self.assertEqual(
            [path for path, _ in self.host.writes if "/pulls" in path or path.endswith("/30")], []
        )

    def test_epc_task_finish_leaves_a_pr_opened_by_hand_for_the_branch_as_it_is_and_makes_no_second(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue()
        self.host.pull(REPO, 30, "alice", head="feat/x", draft=True, body="By hand.")
        self.finish_task()
        self.epc("sync")
        self.assertEqual(list(self.pulls()), [30])
        self.assertEqual(self.host.pulls[REPO][30]["body"], "By hand.")
        self.assertEqual(
            [path for path, _ in self.host.writes if "/pulls" in path or path.endswith("/30")], []
        )

    def test_an_open_pr_of_the_branch_into_its_base_by_an_author_outside_the_core_trust_level_is_named_with_its_fix_and_no_pr_is_made(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue()
        self.host.pull(REPO, 30, "bob", head="feat/x")
        run = self.finish_task()
        self.assertIn(
            "owner/repo#30 pr open bob: opened by an author outside the core trust level; close it to let epc "
            "open the feature's PR",
            run.stdout,
        )
        self.assertNotIn("cannot open", run.stdout)
        self.assertEqual(
            [path for path, _ in self.host.writes if path == f"/repos/{REPO}/pulls"], []
        )

    def test_a_merged_pr_of_an_earlier_feature_on_the_same_branch_name_stops_no_new_pr(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue()
        self.host.issue(REPO, 5, "alice", title="`feat/x`: an earlier feature", state="closed")
        self.host.pull(REPO, 10, "alice", head="feat/x", body="- Closes #5", merged=True)
        self.ended(10, "2025-12-31T00:00:00Z")
        self.finish_task()
        self.assertEqual(self.made()["number"], 19)

    def test_the_pr_that_merged_a_feature_was_open_with_its_issue(
        self,
    ) -> None:
        self.workspace("repo")
        self.start_unissued("feat/x")
        ws = config.load_workspace(self.ws)
        sha = git("rev-parse", "main", cwd=self.ws / "main" / "repo")

        def refused(name: str) -> bool:
            with mock.patch.dict(os.environ, {**ENV, **self.host.env()}, clear=True):
                try:
                    worktree.task_issue(ws, layout.Task(name))
                except Failure as error:
                    self.assertIn(f"{REPO}#10", str(error))
                    return True
            return False

        self.feature_issue()
        for closed, merged in (("2026-01-02T00:00:00Z", True), ("2025-12-31T00:00:00Z", False)):
            with self.subTest(closed=closed):
                self.host.pull(REPO, 10, "alice", head="feat/x", merged=True, sha=sha)
                self.ended(10, closed)
                self.assertEqual(refused("repo#18.1"), merged)
        self.host.pull(REPO, 10, "alice", head="feat/x", merged=True)
        self.host.pull(REPO, 11, "alice", head="feat/x", draft=True)
        self.assertFalse(refused("repo#18.1"))

    def test_a_finish_whose_prs_go_unread_warns_once_and_pushes(self) -> None:
        self.workspace("repo")
        self.feature_issue()
        path = f"/repos/{REPO}/pulls?state=all&head=owner%3Afeat%2Fx&per_page=100"
        self.host.deny(path, 503, "unavailable")
        run = self.finish_task()
        self.assertEqual(run.stdout.count("going on without its state"), 1, run.stdout)
        remote = self.ws / ".remotes" / "repo.git"
        self.assertNotEqual(git("branch", "--list", "feat/x", cwd=remote), "")

    def test_a_finished_tasks_unpushed_commit_stays_off_origin_once_the_features_pr_merged(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue()
        self.epc("feature", "start", "feat/x")
        self.commit(self.ws / "feat/x" / "repo", "feat: first\n\nTask: #18.1")
        self.host.pull(REPO, 10, "alice", head="feat/x", body="- Closes #18", merged=True)
        run = self.epc("task", "finish", "repo#18.1", "feat/x", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("owner/repo#10", run.stderr)
        remote = self.ws / ".remotes" / "repo.git"
        self.assertEqual(git("branch", "--list", "feat/x", cwd=remote), "")

    def test_epc_feature_start_without_base_takes_the_base_of_the_feature_issues_base_line(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue(number=17, branch="feat/w")
        self.feature_issue(body="- Base: #17\n\n## Tasks\n\n- [ ] `#18.1` First: Planned")
        self.epc("feature", "start", "feat/w")
        tip = self.commit(self.ws / "feat/w" / "repo", "feat: base work")
        git("push", "-q", "-u", "origin", "feat/w", cwd=self.ws / "feat/w" / "repo")
        self.epc("feature", "start", "feat/x")
        primary = self.ws / "main" / "repo"
        self.assertEqual(git("config", "branch.feat/x.epicycleBase", cwd=primary), "feat/w")
        self.assertEqual(git("rev-parse", "refs/heads/feat/x", cwd=primary), tip)

    def test_epc_feature_start_reads_a_base_line_under_a_tasks_heading_as_text(self) -> None:
        self.workspace("repo")
        section = "## `#18.1` First\n\n- Base: `feat/w`"
        self.feature_issue(body=section)
        self.feature_issue(body=section, number=19, branch="feat/y")
        self.feature_issue(number=17, branch="feat/w")
        self.epc("feature", "start", "feat/w")
        self.commit(self.ws / "feat/w" / "repo", "feat: base work")
        git("push", "-q", "-u", "origin", "feat/w", cwd=self.ws / "feat/w" / "repo")
        primary = self.ws / "main" / "repo"
        self.epc("feature", "start", "feat/x")
        self.assertEqual(
            git("rev-parse", "refs/heads/feat/x", cwd=primary),
            git("rev-parse", "refs/heads/main", cwd=primary),
        )
        self.epc("feature", "start", "feat/y", "--base", "main")
        self.assertEqual(self.body(f"/repos/{REPO}/issues/19"), f"- Base: `main`\n\n{section}")

    def test_epc_feature_start_base_writes_the_base_line_into_an_issue_that_has_none(self) -> None:
        self.workspace("repo")
        self.feature_issue(number=17, branch="feat/w")
        self.feature_issue()
        self.epc("feature", "start", "feat/w")
        run = self.epc("feature", "start", "feat/x", "--base", "feat/w")
        self.assertEqual(self.body(), "- Base: #17\n\n## Tasks\n\n- [ ] `#18.1` First: Planned")
        self.assertIn("owner/repo#18 Base: #17", run.stdout)

    def test_epc_feature_start_base_refuses_a_base_that_differs_from_the_issues_line(self) -> None:
        self.workspace("repo")
        self.feature_issue(number=17, branch="feat/w")
        self.feature_issue(body="- Base: #17\n\n## Tasks\n\n- [ ] `#18.1` First: Planned")
        self.epc("feature", "start", "feat/w")
        run = self.epc("feature", "start", "feat/x", "--base", "main", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn("the base of owner/repo#18 is feat/w; pass --base feat/w", run.stderr)
        self.assertFalse((self.ws / "feat/x").exists())

    def test_epc_feature_start_keeps_a_held_base_where_the_feature_issue_holds_no_base_line(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue(number=17, branch="feat/w")
        self.feature_issue()
        self.epc("feature", "start", "feat/w")
        primary = self.ws / "main" / "repo"
        epc_branch(primary, "feat/x", "feat/w")
        git("config", "branch.feat/x.epicycleBase", "feat/w", cwd=primary)
        self.epc("feature", "start", "feat/x")
        self.assertEqual(git("config", "branch.feat/x.epicycleBase", cwd=primary), "feat/w")
        self.assertEqual(self.body(), "## Tasks\n\n- [ ] `#18.1` First: Planned")

    def test_epc_feature_start_refuses_two_open_issues_titled_for_the_branch_in_its_repo_and_makes_no_worktree(
        self,
    ) -> None:
        self.workspace("repo", "lib")
        self.feature_issue()
        self.feature_issue(number=17)
        self.feature_issue(repo=LIB, number=4)
        run = self.epc("feature", "start", "feat/x", "--repo", "repo", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertRegex(
            run.stderr,
            r"owner/repo#1[78] and owner/repo#1[78] .*`epc plan cancel <n> --reason <text>`",
        )
        self.assertNotIn("owner/lib#4", run.stderr)
        self.assertFalse((self.ws / "feat/x").exists())

    def test_epc_feature_start_of_one_branch_in_two_repos_starts_each_from_its_own_repos_base_line_or_default_branch(
        self,
    ) -> None:
        self.workspace("repo", "lib")
        self.feature_issue(number=17, branch="feat/w")
        self.feature_issue(body="- Base: #17\n\n## Tasks\n\n- [ ] `#18.1` First: Planned")
        self.feature_issue(body="## Tasks\n\n- [ ] `#4.1` First: Planned", number=4, repo=LIB)
        self.feature_issue(number=3, branch="feat/w", repo=LIB)
        self.epc("feature", "start", "feat/w", "--repo", "repo,lib")
        for name in ("repo", "lib"):
            self.commit(self.ws / "feat/w" / name, "feat: base work")
            git("push", "-q", "-u", "origin", "feat/w", cwd=self.ws / "feat/w" / name)
        self.epc("feature", "start", "feat/x", "--repo", "repo,lib")
        repo, lib = self.ws / "main" / "repo", self.ws / "main" / "lib"
        self.assertEqual(git("config", "branch.feat/x.epicycleBase", cwd=repo), "feat/w")
        self.assertEqual(
            git("rev-parse", "refs/heads/feat/x", cwd=repo),
            git("rev-parse", "refs/heads/feat/w", cwd=repo),
        )
        self.assertEqual(git("config", "branch.feat/x.epicycleBase", cwd=lib), "main")
        self.assertEqual(
            git("rev-parse", "refs/heads/feat/x", cwd=lib), git("rev-parse", "origin/main", cwd=lib)
        )

    def test_epc_feature_start_refuses_a_base_line_naming_no_feature_issue_and_makes_no_worktree(
        self,
    ) -> None:
        self.workspace("repo")
        self.host.issue(REPO, 17, "alice", title="A plain issue")
        self.feature_issue(body="- Base: #17\n\n## Tasks\n\n- [ ] `#18.1` First: Planned")
        run = self.epc("feature", "start", "feat/x", ok=False)
        self.assertIn(
            "the Base line of owner/repo#18 names owner/repo#17, which is not a feature issue",
            run.stderr,
        )
        self.assertFalse((self.ws / "feat/x").exists())

    def test_epc_feature_start_refuses_a_base_line_naming_an_issue_of_another_repo_and_makes_no_worktree(
        self,
    ) -> None:
        self.workspace("repo", "lib")
        self.feature_issue(repo=LIB, number=4, branch="feat/w")
        self.feature_issue(body="- Base: owner/lib#4\n\n## Tasks\n\n- [ ] `#18.1` First: Planned")
        run = self.epc("feature", "start", "feat/x", "--repo", "repo", ok=False)
        self.assertIn(
            "the Base line of owner/repo#18 names owner/lib#4, an issue of another repo; name a branch or an "
            "issue of owner/repo",
            run.stderr,
        )
        self.assertFalse((self.ws / "feat/x").exists())

    def test_a_held_base_with_no_base_line_gives_the_pr_that_base_and_epc_sync_reads_the_task_lines_over_that_range(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue(number=17, branch="feat/w")
        self.epc("feature", "start", "feat/w")
        self.commit(self.ws / "feat/w" / "repo", "feat: base work\n\nTask: #18.9", name="base.txt")
        git("push", "-q", "-u", "origin", "feat/w", cwd=self.ws / "feat/w" / "repo")
        self.start_unissued("feat/x", "--base", "feat/w")
        self.feature_issue()
        self.finish_task()
        self.assertEqual(self.made()["base"]["ref"], "feat/w")
        run = self.epc("sync")
        self.assertNotIn("repo#18.1", run.stdout)
        self.assertEqual(self.body(), f"## Tasks\n\n- [x] `#18.1` First: {self.task_commit()}")

    def test_a_held_base_whose_feature_merged_and_whose_branch_is_gone_gives_way_to_that_features_base(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue(number=17, branch="feat/w")
        self.epc("feature", "start", "feat/w")
        self.commit(self.ws / "feat/w" / "repo", "feat: base work\n\nTask: #18.9", name="base.txt")
        git("push", "-q", "-u", "origin", "feat/w", cwd=self.ws / "feat/w" / "repo")
        self.start_unissued("feat/x", "--base", "feat/w")
        self.feature_issue()
        commit = self.commit(self.ws / "feat/x" / "repo", "feat: first\n\nTask: #18.1")[:12]
        git("push", "-q", "origin", "feat/w:main", ":feat/w", cwd=self.ws / "feat/w" / "repo")
        self.drop_feature("feat/w")
        self.host.answers[f"/repos/{REPO}/issues/17"]["state"] = "closed"
        self.host.pull(REPO, 40, "alice", head="feat/w", body="- Closes #17", merged=True)
        run = self.epc("sync")
        self.assertIn(self.unchecked("repo#18.1", commit), run.stdout)

    def test_a_forks_pr_from_a_branch_of_the_same_name_stops_no_new_pr(self) -> None:
        self.workspace("repo")
        self.feature_issue()
        self.host.pull(REPO, 30, "bob", head="feat/x", head_repo="bob/repo")
        self.finish_task()
        self.assertEqual(self.made()["number"], 31)
        self.assertEqual(self.made()["head"]["repo"]["full_name"], REPO)

    def chained(
        self, base: str, w_state: str = "closed", w_pull: Mapping[str, Any] | tuple[()] = ()
    ) -> None:
        self.workspace("repo")
        if base != "main":
            git("push", "-q", "origin", f"main:{base}", cwd=self.ws / "main" / "repo")
        self.chain_hosted(w_state=w_state, w_pull=w_pull)
        self.epc("feature", "start", "feat/x", "--base", base)
        self.finish_task()

    def test_a_finish_opens_the_pr_on_the_base_its_merged_bases_settle_on(self) -> None:
        self.chained("main")
        self.assertEqual(self.made()["base"]["ref"], "main")

    def test_epc_task_finish_exits_0_when_the_prs_creation_fails_and_the_next_finish_opens_it(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue(
            body="## Tasks\n\n- [ ] `#18.1` First: Planned\n- [ ] `#18.2` Second: Planned"
        )
        self.host.refuse(f"/repos/{REPO}/pulls")
        run = self.finish_task("1")
        self.assertIn("epc: cannot open the PR of feat/x in owner/repo: 500", run.stdout)
        self.assertIn(f"- [x] `#18.1` First: {self.task_commit()}", self.body())
        self.assertEqual(self.pulls(), {})
        self.host.refuse(f"/repos/{REPO}/pulls", None)
        self.host.writes.clear()
        self.finish_task("2")
        self.made()

    def pushed_feature(self) -> str:
        """feat/x of issue 18, its task commit pushed and no PR."""
        self.workspace("repo")
        self.feature_issue()
        self.epc("feature", "start", "feat/x")
        head = self.commit(self.ws / "feat/x" / "repo", "feat: first\n\nTask: #18.1")
        git("push", "-q", "-u", "origin", "feat/x", cwd=self.ws / "feat/x" / "repo")
        return head

    def pushed_unissued(self) -> str:
        self.workspace("repo")
        self.start_unissued("feat/x")
        head = self.commit(self.ws / "feat/x" / "repo", "feat: first")
        git("push", "-q", "-u", "origin", "feat/x", cwd=self.ws / "feat/x" / "repo")
        return head

    def test_epc_sync_names_no_missing_pr_of_a_branch_with_a_settled_pr_or_nothing_ahead(
        self,
    ) -> None:
        head = self.pushed_feature()
        self.feature_issue(number=19, branch="feat/y")
        self.epc("feature", "start", "feat/y")
        git("push", "-q", "-u", "origin", "feat/y", cwd=self.ws / "feat/y" / "repo")
        for state, merged in (("closed", False), ("closed", True)):
            with self.subTest(merged=merged):
                self.host.pulls.pop(REPO, None)
                self.host.pull(
                    REPO, 30, "alice", head="feat/x", state=state, merged=merged, sha=head
                )
                run = self.epc("sync")
                self.assertNotIn("has no PR", run.stdout)
                self.assertEqual(list(self.pulls()), [30])
                self.assertEqual([path for path, _ in self.host.writes if "/pulls" in path], [])

    def test_epc_sync_names_the_missing_pr_of_a_feature_on_a_reused_branch_whose_earlier_pr_merged(
        self,
    ) -> None:
        self.pushed_feature()
        self.host.pull(REPO, 30, "alice", head="feat/x", merged=True)
        self.ended(30, "2025-12-31T00:00:00Z")
        run = self.epc("sync")
        self.assertEqual(list(self.pulls()), [30])
        self.assertIn("run `epc task finish repo#18.1 feat/x`", run.stdout)

    def test_epc_sync_reports_a_merged_features_issue_the_host_left_open_naming_the_command_that_closes_it(
        self,
    ) -> None:
        head = self.pushed_unissued()
        self.feature_issue(body="## Tasks\n\n- [ ] `#18.1` Second: Planned")
        self.finish_task("1")
        ((number, pull),) = self.pulls().items()
        self.host.pull(
            REPO, number, "alice", head="feat/x", sha=head, merged=True, body=pull["body"]
        )
        self.host.writes.clear()
        run = self.epc("sync")
        self.assertIn(CLOSE_18, run.stdout)
        self.assertEqual(self.host.answers[ISSUE]["state"], "open")
        self.assertEqual(self.host.writes, [])

    def test_epc_sync_names_the_missing_feature_issue_of_a_pushed_branch_without_one_holding_no_task_and_opens_no_pr(
        self,
    ) -> None:
        self.workspace("repo")
        self.start_unissued("feat/x")
        self.commit(self.ws / "feat/x" / "repo", "feat: work")
        git("push", "-q", "-u", "origin", "feat/x", cwd=self.ws / "feat/x" / "repo")
        run = self.epc("sync")
        self.assertIn(OPENS, run.stdout)
        self.assertEqual(self.pulls(), {})

    def test_epc_sync_names_no_missing_feature_issue_for_an_ended_repo_whose_branch_origin_alone_holds(
        self,
    ) -> None:
        self.workspace("repo", "lib")
        self.feature_issue(body="## Tasks\n\n- [ ] `#4.1` First: Planned", number=4, repo=LIB)
        self.start_unissued("feat/x", "--repo", "repo,lib")
        self.commit(self.ws / "feat/x" / "repo", "feat: work")
        git("push", "-q", "-u", "origin", "feat/x", cwd=self.ws / "feat/x" / "repo")
        primary = self.ws / "main" / "repo"
        git("worktree", "remove", "--force", str(self.ws / "feat/x" / "repo"), cwd=primary)
        git("branch", "-D", "feat/x", cwd=primary)
        run = self.epc("sync")
        self.assertNotIn("feature issue", run.stdout + run.stderr)
        self.assertEqual(self.pulls(), {})

    def test_a_closed_patchs_pr_gains_no_closes_line_and_the_next_finish_opens_the_features_pr(
        self,
    ) -> None:
        head = self.pushed_unissued()
        self.host.pull(REPO, 30, "alice", head="feat/x", state="closed", sha=head, body="A change.")
        self.ended(30, "2025-12-31T00:00:00Z")
        self.feature_issue(body="## Tasks\n\n- [ ] `#18.1` Second: Planned")
        self.epc("sync")
        self.assertEqual(self.host.pulls[REPO][30]["body"], "A change.")
        self.assertEqual(list(self.pulls()), [30])
        self.finish_task("1")
        self.assertEqual(
            self.made()["body"],
            "- Closes #18",
        )

    def test_epc_sync_names_a_features_missing_pr_in_a_repo_whose_base_reads_beside_one_whose_base_is_unreadable(
        self,
    ) -> None:
        self.workspace("repo", "lib")
        self.feature_issue()
        self.feature_issue(body="## Tasks\n\n- [ ] `#4.1` First: Planned", number=4, repo=LIB)
        self.epc("feature", "start", "feat/x", "--repo", "repo,lib")
        for name, task in (("repo", "#18.1"), ("lib", "#4.1")):
            self.commit(self.ws / "feat/x" / name, f"feat: work\n\nTask: {task}")
            git("push", "-q", "-u", "origin", "feat/x", cwd=self.ws / "feat/x" / name)
        git("config", "branch.feat/x.epicycleBase", "feat/gone", cwd=self.ws / "main" / "lib")
        run = self.epc("sync", ok=False)
        self.assertIn(
            " but its line does not name a commit, and feat/x of owner/repo has no PR; run "
            "`epc task finish repo#18.1 feat/x`\n",
            run.stdout,
        )
        self.assertEqual((self.pulls(), self.pulls(LIB)), ({}, {}))
        self.assertIn("owner/lib#4: cannot read its task lines", run.stderr)

    def test_epc_sync_names_the_closed_feature_issue_to_reopen_for_a_branch_holding_its_task(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue(
            body="## Tasks\n\n- [ ] `#18.1` First: Planned\n- [ ] `#18.2` Second: Planned"
        )
        self.finish_task("1")
        self.task("2")
        self.commit(self.ws / "feat/x" / "repo", "feat: other\n\nTask: #19.1", name="other.txt")
        self.host.answers[ISSUE]["state"] = "closed"
        run = self.epc("sync")
        lines = run.stdout.splitlines()
        self.assertIn("`gh api -X PATCH repos/owner/repo/issues/18 -f state=open`", run.stdout)
        self.assertIn(f"{REPO}#18, {REPO}#19, which are closed or name another branch", run.stdout)
        self.assertNotIn(OPENS, run.stdout)
        self.assertTrue(
            any(line.startswith(f"epc: kept {self.ws / 'feat/x'}: ") for line in lines), run.stdout
        )

    def test_epc_sync_reports_a_pushed_branch_without_a_pr_and_writes_only_the_base_of_a_stacked_pr(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue(
            body="## Tasks\n\n- [ ] `#18.1` First: Planned\n- [x] `#18.2` Second: 0123456789ab"
        )
        self.epc("feature", "start", "feat/x")
        self.commit(self.ws / "feat/x" / "repo", "feat: first\n\nTask: #18.2", name="1.txt")
        self.commit(self.ws / "feat/x" / "repo", "feat: work", name="2.txt")
        git("push", "-q", "-u", "origin", "feat/x", cwd=self.ws / "feat/x" / "repo")
        self.host.issue(
            REPO,
            16,
            "alice",
            title="`feat/w`: a feature",
        )
        self.host.pull(REPO, 41, "alice", head="feat/w", body="- Closes #16", merged=True)
        self.host.pull(
            REPO,
            42,
            "alice",
            base="feat/w",
            head="feat/v",
            body="- Closes #16",
        )
        self.host.writes.clear()
        run = self.epc("sync")
        self.assertIn(
            "feat/x of owner/repo has no PR; run `epc task finish repo#18.2 feat/x`\n", run.stdout
        )
        self.assertIn("epc: set the base of owner/repo#42 to main", run.stdout)
        self.assertEqual(self.host.writes, [("/repos/owner/repo/pulls/42", {"base": "main"})])
        self.assertEqual(list(self.pulls()), [41, 42])


class SettleTest(HostCase):
    def base(self, number: int) -> str:
        return self.host.pulls[REPO][number]["base"]["ref"]

    def closed(self, path: str = ISSUE) -> bool:
        return any(
            written == path and data.get("state") == "closed" for written, data in self.host.writes
        )

    def stacked(self) -> None:
        self.workspace("repo")
        self.stacked_pulls()

    def test_epc_sync_sets_the_base_of_a_pr_whose_base_pr_merged_in_the_run_that_removes_the_bases_feature_folder(
        self,
    ) -> None:
        self.based("Base: #17")
        self.host.pull(REPO, 40, "alice", head="feat/x", body="- Closes #17", merged=True)
        self.host.pull(REPO, 41, "alice", base="feat/x", head="feat/y", body="- Closes #18")
        git("push", "-q", "origin", "feat/x:main", ":feat/x", cwd=self.ws / "feat/x" / "repo")
        run = self.epc("sync")
        self.assertEqual(self.base(41), "main")
        self.assertIn("epc: set the base of owner/repo#41 to main", run.stdout)
        self.assertFalse((self.ws / "feat/x").exists(), run.stdout)

    def test_epc_sync_sets_the_base_of_a_pr_whose_base_pr_merged_its_closes_line_naming_the_bases_issue(
        self,
    ) -> None:
        self.based("Base: #17")
        self.host.pull(
            REPO,
            40,
            "alice",
            head="feat/x",
            body="- Closes #17\n- Epic: #33",
            merged=True,
        )
        self.host.pull(REPO, 41, "alice", base="feat/x", head="feat/y", body="- Closes #18")
        git("push", "-q", "origin", "feat/x:main", ":feat/x", cwd=self.ws / "feat/x" / "repo")
        run = self.epc("sync")
        self.assertEqual(self.base(41), "main")
        self.assertIn("epc: set the base of owner/repo#41 to main", run.stdout)

    def test_epc_sync_sets_the_base_of_a_pr_of_a_repo_without_a_primary_checkout_by_the_hosts_default_branch(
        self,
    ) -> None:
        self.host.repo(LIB, default="trunk")
        self.host.permission(LIB, "alice", "write")
        self.workspace("repo", "lib")
        subprocess.run(["rm", "-rf", str(self.ws / "main" / "lib" / ".git")], check=True)
        self.feature_issue(number=16, branch="feat/w", repo=LIB)
        self.host.pull(
            LIB, 5, "alice", base="trunk", head="feat/w", body="- Closes #16", merged=True
        )
        self.host.pull(LIB, 6, "alice", base="feat/w", head="feat/x", body="- Closes #18")
        run = self.epc("sync", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("is not a checkout of lib", run.stdout + run.stderr)
        self.assertIn("epc: set the base of owner/lib#6 to trunk", run.stdout)

    def test_epc_sync_sets_the_base_in_a_checkout_that_cannot_read_origins_default_branch(
        self,
    ) -> None:
        self.stacked()
        primary = self.ws / "main" / "repo"
        git("remote", "set-head", "origin", "-d", cwd=primary)
        git("remote", "set-url", "origin", str(self.ws / ".remotes" / "gone.git"), cwd=primary)
        run = self.epc("sync", ok=False)
        self.assertNotIn("cannot read the default branch", run.stderr)
        self.assertEqual(self.base(42), "main")

    def test_epc_sync_sets_the_base_in_a_cloud_session_without_graphql(self) -> None:
        self.stacked()
        self.epc("sync", env=self.host.cloud_env("cse_first"))
        self.assertEqual(self.base(42), "main")

    def test_epc_sync_names_the_reason_and_the_command_of_a_refused_base_write(self) -> None:
        self.stacked()
        self.host.refuse("/repos/owner/repo/pulls/42", 403)
        run = self.epc("sync")
        (line,) = [line for line in run.stdout.splitlines() if line.startswith("owner/repo#42: ")]
        self.assertIn("403 Forbidden", line)
        self.assertIn("`gh api -X PATCH repos/owner/repo/pulls/42 -f base=main`", line)
        self.assertEqual(self.base(42), "feat/x")

    def test_epc_sync_leaves_another_orchestrators_pr_without_a_folder_here_and_prints_no_line(
        self,
    ) -> None:
        self.stacked()
        self.feature_issue(body=f"- Owner: `{OTHER}`", branch="feat/y")
        with self.subTest("without the agents' login"):
            self.assertNotIn("owner/repo#42", self.epc("sync").stdout)
            self.assertEqual(self.base(42), "feat/x")
        self.host.app(installed=True)
        orchestrator(self.ws)
        with self.subTest("with it"):
            self.assertNotIn("owner/repo#42", self.epc("sync", env=self.host.app_env()).stdout)
            self.assertEqual(self.base(42), "feat/x")

    def test_epc_sync_leaves_the_base_of_a_pr_whose_base_has_local_commits_past_its_merged_pr(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue(number=17)
        self.epc("feature", "start", "feat/x")
        checkout = self.ws / "feat/x" / "repo"
        sha = self.commit(checkout, "feat: x")
        git("push", "-q", "origin", "feat/x", cwd=checkout)
        self.branch_at("feat/x", sha)
        self.host.pull(REPO, 40, "alice", head="feat/x", body="- Closes #17", merged=True, sha=sha)
        self.host.pull(REPO, 42, "alice", base="feat/x", head="feat/y")
        self.commit(checkout, "feat: more")
        self.epc("sync")
        self.assertEqual(self.base(42), "feat/x")
        git("reset", "-q", "--hard", sha, cwd=checkout)
        self.epc("sync")
        self.assertEqual(self.base(42), "main")

    def test_epc_sync_names_a_feature_issue_whose_pr_merged_and_closes_nothing(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue()
        self.epc("feature", "start", "feat/x")
        self.host.pull(REPO, 40, "alice", head="feat/x", merged=True)
        run = self.epc("sync")
        self.assertIn(CLOSE_18, run.stdout)
        self.assertFalse(self.closed())

    def test_epc_sync_names_a_features_issue_once_its_pr_merged_and_not_the_same_branchs_issue_in_another_repo_with_its_open_pr(
        self,
    ) -> None:
        self.workspace("repo", "lib")
        self.feature_issue()
        self.feature_issue(number=4, repo=LIB)
        self.epc("feature", "start", "feat/x", "--repo", "repo,lib")
        self.host.pull(REPO, 40, "alice", head="feat/x", body="- Closes #18", merged=True)
        self.host.pull(LIB, 3, "alice", head="feat/x", body="- Closes #4")
        run = self.epc("sync")
        self.assertIn(CLOSE_18, run.stdout)
        self.assertNotIn("owner/lib#4", run.stdout)

    def test_epc_sync_names_a_feature_whose_pr_closed_unmerged_its_worktree_and_the_fixes(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue()
        self.epc("feature", "start", "feat/x")
        self.commit(self.ws / "feat/x" / "repo", "feat: work\n\nTask: #18.1")
        git("push", "-q", "-u", "origin", "feat/x", cwd=self.ws / "feat/x" / "repo")
        self.host.pull(REPO, 40, "alice", head="feat/x", body="- Closes #18", state="closed")
        run = self.epc("sync")
        for said in (
            "owner/repo#40",
            "`gh api -X PATCH repos/owner/repo/pulls/40 -f state=open`",
            "`epc worktree remove feat/x`",
            "`epc plan move 18 --backlog`",
            "`epc plan cancel 18 --reason <text>`",
        ):
            self.assertIn(said, run.stdout)
        self.assertNotIn(CLOSE_18, run.stdout)
        self.assertNotIn("has no PR", run.stdout)
        self.assertTrue((self.ws / "feat/x" / "repo").exists())

    def test_epc_sync_names_nothing_for_a_feature_whose_pr_merged_or_one_with_an_open_pr(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue(body="## Tasks\n\n- [x] `#18.1` First: 0123456789ab")
        self.feature_issue(
            number=19, branch="feat/y", body="## Tasks\n\n- [x] `#19.1` First: 0123456789ab"
        )
        for branch, number, pull in (("feat/x", 18, 40), ("feat/y", 19, 41)):
            self.epc("feature", "start", branch)
            checkout = self.ws / branch / "repo"
            self.commit(checkout, f"feat: work\n\nTask: #{number}.1")
            git("push", "-q", "-u", "origin", branch, cwd=checkout)
            self.host.pull(
                REPO,
                pull,
                "alice",
                head=branch,
                body=f"- Closes #{number}",
                merged=branch == "feat/x",
            )
        git("push", "-q", "origin", "feat/x:main", cwd=self.ws / "feat/x" / "repo")
        self.host.answers[ISSUE]["state"] = "closed"
        run = self.epc("sync")
        self.assertFalse((self.ws / "feat/x").exists(), run.stdout)
        for named in (
            "#18",
            "#19",
            "#40",
            "#41",
            "has no PR",
            "closed unmerged",
            "is unchecked",
        ):
            with self.subTest(named=named):
                self.assertNotIn(named, run.stdout)
        self.assertEqual(self.host.writes, [])

    def test_epc_sync_names_an_issue_whose_folder_was_already_removed_once_its_needs_attention_item_is_checked(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue(body="## Needs attention\n\n- [ ] Approve the design")
        self.epc("feature", "start", "feat/x")
        self.commit(self.ws / "feat/x" / "repo", "feat: work")
        git("push", "-q", "-u", "origin", "feat/x", cwd=self.ws / "feat/x" / "repo")
        git("push", "-q", "origin", "feat/x:main", ":feat/x", cwd=self.ws / "feat/x" / "repo")
        self.host.pull(REPO, 40, "alice", head="feat/x", body="- Closes #18", merged=True)
        run = self.epc("sync")
        self.assertFalse((self.ws / "feat/x").exists(), run.stdout)
        self.assertNotIn(CLOSE_18, run.stdout)
        self.host.answers[ISSUE]["body"] = "## Needs attention\n\n- [x] Approve the design"
        run = self.epc("sync")
        self.assertIn(CLOSE_18, run.stdout)
        self.assertFalse(self.closed())

    def test_epc_sync_refuses_two_open_feature_issues_for_one_branch_in_one_repo_and_closes_neither(
        self,
    ) -> None:
        self.workspace("repo")
        self.feature_issue()
        self.feature_issue(number=19)
        self.host.pull(REPO, 3, "alice", head="feat/x", body="- Closes #18", merged=True)
        run = self.epc("sync", ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertEqual(run.stderr.count("`epc plan cancel <n> --reason <text>`"), 1, run.stderr)
        self.assertRegex(run.stderr, r"owner/repo#1[89] and owner/repo#1[89] ")
        self.assertFalse(self.closed())
        self.assertFalse(self.closed(f"/repos/{REPO}/issues/19"))


class MergedBaseTest(HostCase):
    ISSUE_18 = "- Base: #17\n\n## Tasks\n\n- [ ] `#18.2` Second: Planned"

    def held(self) -> str:
        return git("config", "branch.feat/y.epicycleBase", cwd=self.ws / "main" / "repo")

    def gone(
        self, merged: bool = True, unissued: bool = False, kept: bool = False, onto: str = "main"
    ) -> str:
        """Stacks feat/y on feat/x, whose PR 40 into onto squash-merged or closed,
        and drops the branch feat/x, on origin too unless kept;
        unissued: feat/x has no feature issue.
        Returns the commit of feat/y's task."""
        commit = self.based("Base: `feat/x`" if unissued else "Base: #17", base_task="#17.1")
        checkout = self.ws / "feat/x" / "repo"
        squash = None
        if merged:
            message = "feat: base work (#40)"
            squash = git(
                "commit-tree", "-p", "origin/main", "-m", message, "HEAD^{tree}", cwd=checkout
            )
            git("push", "-q", "origin", f"{squash}:refs/heads/{onto}", cwd=checkout)
        tip = git("rev-parse", "HEAD", cwd=checkout)
        if kept:
            self.branch_at("feat/x", tip)
        else:
            git("push", "-q", "origin", ":feat/x", cwd=checkout)
        self.drop_feature("feat/x")
        issue = self.host.answers[f"/repos/{REPO}/issues/17"]
        issue["state"] = "closed"
        issue["body"] = f"- Base: `{onto}`"
        if unissued:
            issue["title"] = "a note"
        self.host.pull(
            REPO,
            40,
            "alice",
            base=onto,
            merge_commit=squash,
            head="feat/x",
            body="" if unissued else "- Closes #17",
            sha=tip,
            merged=merged,
            state="closed",
        )
        return commit

    def follow(self, listed_as: str, reads: str, app: bool = False) -> str:
        """follow_base of feat/y, whose issue the list gave as listed_as and which now reads reads;
        returns what it printed."""
        path = f"/repos/{REPO}/issues/18"
        self.host.answers[path]["body"] = listed_as
        env = self.host.app_env() if app else None
        with self.issues(env) as issues, contextlib.redirect_stdout(io.StringIO()) as out:
            listed = issues.feature("feat/y", REPO)
            assert listed is not None
            self.host.answers[path]["body"] = reads
            failed: list[str] = []
            tracking.follow_base(
                issues, listed, config.load_workspace(self.ws), "repo", "feat/y", True, failed
            )
            self.assertEqual(failed, [])
        return out.getvalue()

    def test_a_listed_base_line_that_lags_behind_the_issues_moves_nothing(self) -> None:
        self.gone()
        self.feature_issue(number=19, branch="feat/z", body="")
        git("push", "-q", "origin", "main:feat/z", cwd=self.ws / "main" / "repo")
        now = self.ISSUE_18.replace("#17", "#19")
        self.assertEqual(self.follow(self.ISSUE_18, now), "")
        self.assertEqual((self.held(), self.body(f"/repos/{REPO}/issues/18")), ("feat/x", now))

    def test_a_take_the_list_lags_behind_moves_nothing(self) -> None:
        self.gone()
        self.host.app(installed=True)
        orchestrator(self.ws)
        owned = f"- Owner: `{OTHER}`\n{self.ISSUE_18}"
        self.assertEqual(self.follow(self.ISSUE_18, owned, app=True), "")
        self.assertEqual((self.held(), self.body(f"/repos/{REPO}/issues/18")), ("feat/x", owned))

    def test_epc_sync_moves_the_config_of_a_feature_without_a_base_line(self) -> None:
        self.gone()
        path, body = f"/repos/{REPO}/issues/18", self.ISSUE_18.partition("\n\n")[2]
        self.host.answers[path]["body"] = body
        run = self.epc("sync")
        self.assertIn(f"{REPO}#18: moved feat/y", run.stdout)
        self.assertEqual((self.held(), self.body(path)), ("main", body))

    def test_epc_sync_moves_a_config_naming_a_merged_base_to_the_base_line(self) -> None:
        self.gone()
        path, body = f"/repos/{REPO}/issues/18", self.ISSUE_18.replace("#17", "`main`")
        self.host.answers[path]["body"] = body
        run = self.epc("sync")
        self.assertIn("from its merged base feat/x to main", run.stdout)
        self.assertEqual((self.held(), self.body(path)), ("main", body))

    def test_epc_sync_moves_a_feature_off_a_merged_patch_gone_from_origin(self) -> None:
        commit = self.gone(unissued=True)
        run = self.epc("sync")
        self.assertIn(self.unchecked("repo#18.2", commit, "feat/y"), run.stdout)
        self.assertEqual(
            (self.held(), self.body(f"/repos/{REPO}/issues/18")),
            ("main", self.ISSUE_18.replace("#17", "`main`")),
        )

    def test_epc_sync_moves_a_feature_off_a_merged_patch_origin_holds_at_the_prs_head(
        self,
    ) -> None:
        self.gone(unissued=True, kept=True)
        self.epc("sync")
        self.assertEqual(
            (self.held(), self.body(f"/repos/{REPO}/issues/18")),
            ("main", self.ISSUE_18.replace("#17", "`main`")),
        )

    def test_epc_sync_leaves_a_feature_on_a_merged_patch_whose_branch_has_new_commits(
        self,
    ) -> None:
        self.gone(unissued=True, kept=True)
        checkout = self.ws / "feat/y" / "repo"
        new = git(
            "commit-tree", "-p", "origin/feat/x", "-m", "fix: more", "HEAD^{tree}", cwd=checkout
        )
        git("push", "-q", "origin", f"{new}:refs/heads/feat/x", cwd=checkout)
        self.branch_at("feat/x", new)
        self.epc("sync", ok=False)
        self.assertEqual(
            (self.held(), self.body(f"/repos/{REPO}/issues/18")),
            ("feat/x", self.ISSUE_18.replace("#17", "`feat/x`")),
        )

    def test_a_feature_stays_on_a_base_that_reuses_the_branch_name_of_a_merged_pr(self) -> None:
        self.workspace("repo")
        self.host.issue(REPO, 5, "alice", title="`feat/x`: an earlier feature", state="closed")
        self.host.pull(REPO, 10, "alice", head="feat/x", merged=True)
        self.ended(10, "2025-12-31T00:00:00Z")
        self.feature_issue(number=17)
        self.epc("feature", "start", "feat/x")
        self.commit(self.ws / "feat/x" / "repo", "feat: base work")
        self.feature_issue(body=self.ISSUE_18, branch="feat/y")
        self.epc("feature", "start", "feat/y")
        self.assertEqual(self.held(), "feat/x")
        self.epc("sync")
        path = f"/repos/{REPO}/issues/18"
        self.assertEqual((self.held(), self.body(path)), ("feat/x", self.ISSUE_18))
        # Without an open issue, the local commits past the merged PR's head show the reuse.
        self.host.answers[f"/repos/{REPO}/issues/17"]["title"] = "a note"
        body = self.ISSUE_18.replace("#17", "`feat/x`")
        self.host.answers[path]["body"] = body
        sha = git("rev-parse", "main", cwd=self.ws / "main" / "repo")
        self.host.pull(REPO, 10, "alice", head="feat/x", merged=True, sha=sha)
        self.epc("sync")
        self.assertEqual((self.held(), self.body(path)), ("feat/x", body))

    def test_epc_sync_leaves_a_feature_on_a_lasting_branch_that_merged(self) -> None:
        self.workspace("repo")
        primary = self.ws / "main" / "repo"
        git("push", "-q", "origin", "main:docs", cwd=primary)
        git("fetch", "-q", "origin", cwd=primary)
        body = self.ISSUE_18.replace("#17", "`docs`")
        self.feature_issue(body=body, branch="feat/y")
        self.epc("feature", "start", "feat/y")
        tip = git("rev-parse", "origin/docs", cwd=primary)
        self.host.pull(REPO, 40, "alice", head="docs", sha=tip, merged=True)
        self.branch_at("docs", tip)
        self.epc("sync")
        self.assertEqual((self.held(), self.body(f"/repos/{REPO}/issues/18")), ("docs", body))

    def test_epc_sync_names_no_task_of_a_squash_merged_base_at_the_move_or_at_a_rerun(self) -> None:
        commit = self.gone(onto="develop")
        for name in ("the move", "a rerun"):
            with self.subTest(name):
                run = self.epc("sync")
                self.assertIn(self.unchecked("repo#18.2", commit, "feat/y"), run.stdout)
                self.assertNotIn("#17", run.stdout)
                self.assertEqual(self.held(), "develop")

    def test_epc_sync_moves_the_config_of_a_branch_without_an_issue_off_its_merged_base(
        self,
    ) -> None:
        self.gone(onto="develop")
        self.host.answers[f"/repos/{REPO}/issues/18"]["title"] = "a note"
        git("commit", "-q", "--amend", "-m", "fix: second", cwd=self.ws / "feat/y" / "repo")
        moved = "moved feat/y from its merged base feat/x to develop"
        run = self.epc("sync")
        self.assertIn(moved, run.stdout)
        self.assertNotIn("#17", run.stdout)
        self.assertEqual(self.held(), "develop")
        self.assertEqual(self.host.writes, [])
        run = self.epc("sync")
        self.assertNotIn(moved, run.stdout)

    def test_epc_sync_moves_a_feature_off_its_merged_base_and_a_rerun_writes_the_line_a_failed_write_left(
        self,
    ) -> None:
        commit = self.gone(merged=True)
        path, moved = f"/repos/{REPO}/issues/18", "moved feat/y from its merged base feat/x to main"
        self.host.refuse(path)
        run = self.epc("sync", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn(f"{REPO}#18: cannot update its Base line", run.stderr)
        self.assertIn("run `epc sync` again", run.stderr)
        self.assertEqual((self.held(), self.body(path)), ("main", self.ISSUE_18))
        self.host.refuse(path, None)
        run = self.epc("sync")
        self.assertIn(f"{REPO}#18: {moved}", run.stdout)
        self.assertIn(self.unchecked("repo#18.2", commit, "feat/y"), run.stdout)
        self.assertEqual(self.body(path), self.ISSUE_18.replace("#17", "`main`"))
        run = self.epc("sync")
        self.assertNotIn(moved, run.stdout)

    def test_epc_sync_names_a_base_gone_without_a_merge_and_leaves_the_feature_on_it(self) -> None:
        self.gone(merged=False, unissued=True)
        run = self.epc("sync", ok=False)
        self.assertIn(f"{REPO}#18: cannot read its task lines: the base feat/x ", run.stderr)
        self.assertEqual(
            (self.held(), self.body(f"/repos/{REPO}/issues/18")),
            ("feat/x", self.ISSUE_18.replace("#17", "`feat/x`")),
        )

    def test_epc_sync_leaves_another_orchestrators_feature_on_its_merged_base(self) -> None:
        self.gone(merged=True)
        self.host.app(installed=True)
        orchestrator(self.ws)
        owned = f"- Owner: `{OTHER}`\n{self.ISSUE_18}"
        self.host.answers[f"/repos/{REPO}/issues/18"]["body"] = owned
        run = self.epc("sync", env=self.host.app_env())
        self.assertIn(OTHER, run.stdout)
        self.assertEqual((self.held(), self.body(f"/repos/{REPO}/issues/18")), ("feat/x", owned))


class BaseRuleTest(HostCase):
    def chain(self) -> list[str]:
        with self.issues() as issues:
            return list(tracking.base_chain(issues, issues.feature("feat/x", REPO), None, REPO))

    def test_base_chain_counts_no_merged_pr_of_a_fork_or_an_outsider(self) -> None:
        cases = ("alice", {"head_repo": "owner/repo-fork"}), ("mallory", {})
        for author, pull in cases:
            with self.subTest(author):
                self.chain_hosted(v_author=author, v_pull=pull)
                self.assertEqual(self.chain(), ["feat/w", "feat/v"])

    def test_base_chain_stops_at_a_base_holding_a_core_authors_open_pr_beside_its_merged_one(
        self,
    ) -> None:
        self.chain_hosted(w_state="open", draft_w=True)
        self.assertEqual(self.chain(), ["feat/w"])

    def test_check_bases_follows_two_merged_bases_to_a_branch_other_than_the_default(
        self,
    ) -> None:
        self.host.issue(REPO, 16, "alice", title="`feat/w`: a base", state="closed")
        self.feature_issue(number=17)
        self.host.pull(
            REPO, 41, "alice", base="develop", head="feat/w", body="- Closes #16", merged=True
        )
        self.host.pull(
            REPO, 40, "alice", base="feat/w", head="feat/x", body="- Closes #17", merged=True
        )
        self.host.pull(REPO, 42, "alice", base="feat/x", head="feat/y", body="- Closes #18")
        self.printed(tracking.check_bases)
        self.assertEqual(self.host.pulls[REPO][42]["base"]["ref"], "develop")

    def test_check_bases_leaves_a_pr_into_develop_after_develop_merged_into_main(self) -> None:
        self.host.pull(REPO, 40, "alice", head="develop", sha="a" * 40, merged=True)
        self.branch_at("develop", "a" * 40)
        self.host.pull(REPO, 42, "alice", base="develop", head="feat/y")
        self.assertNotIn("owner/repo#42", self.printed(tracking.check_bases))

    def test_check_bases_leaves_a_pr_whose_base_pr_is_open(self) -> None:
        self.stacked_pulls(base_state="open")
        self.assertNotIn("owner/repo#42", self.printed(tracking.check_bases))
        self.stacked_pulls()
        self.host.pull(REPO, 39, "alice", head="feat/x")  # older than the merged one
        self.assertNotIn("owner/repo#42", self.printed(tracking.check_bases))

    def test_check_bases_leaves_a_pr_whose_base_reuses_the_branch_of_an_earlier_merged_pr(
        self,
    ) -> None:
        self.host.issue(REPO, 5, "alice", title="`feat/x`: an earlier feature", state="closed")
        self.host.pull(REPO, 10, "alice", head="feat/x", body="- Closes #5", merged=True)
        self.branch_at("feat/x", "a" * 40)
        self.feature_issue(number=17)
        self.host.pull(REPO, 42, "alice", base="feat/x", head="feat/y", body="- Closes #18")
        self.assertNotIn("owner/repo#42", self.printed(tracking.check_bases))

    def test_check_bases_writes_no_base_of_a_forks_or_an_outsiders_pr_and_names_each_by_author(
        self,
    ) -> None:
        self.stacked_pulls()
        self.host.permission(REPO, "bob", "read")
        self.host.pull(REPO, 43, "bob", base="feat/x", head="feat/y", head_repo="bob/repo")
        self.host.permission(REPO, "mallory", "read")
        self.host.pull(REPO, 44, "mallory", base="feat/x", head="feat/z")
        out = self.printed(tracking.check_bases)
        for number, named in ((43, "pr (fork) open bob"), (44, "pr open mallory")):
            self.assertIn(f"owner/repo#{number} {named}: ", out)
            self.assertIn(f"`gh api -X PATCH repos/owner/repo/pulls/{number} -f base=main`", out)
        written = [path for path, _ in self.host.writes]
        self.assertEqual(written, ["/repos/owner/repo/pulls/42"])

    def test_check_bases_leaves_a_pr_whose_owner_it_cannot_read_and_returns_the_failure(
        self,
    ) -> None:
        self.stacked_pulls()
        self.feature_issue(branch="feat/y")
        self.host.deny(f"/repos/{REPO}/issues/18", 502)
        with self.issues() as issues:
            (failure,) = tracking.check_bases(issues)
        self.assertIn("owner/repo#42", failure)
        self.assertIn("run `epc sync` again", failure)
        self.assertEqual(self.host.writes, [])

    def test_epc_sync_names_a_pr_whose_authors_permission_it_cannot_read_and_sets_the_next_base(
        self,
    ) -> None:
        self.workspace("repo")
        self.stacked_pulls()
        self.host.pull(REPO, 43, "bob", base="feat/x", head="feat/z")
        self.host.permission(REPO, "alice", "write")
        self.host.deny(f"/repos/{REPO}/collaborators/bob/permission", 500)
        self.host.pull(REPO, 44, "alice", base="feat/x", head="feat/v")
        run = self.epc("sync", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertNotIn("Traceback", run.stderr)
        self.assertRegex(run.stderr, r"owner/repo#43: .*bob.*run `epc sync` again")
        written = {path for path, _ in self.host.writes}
        self.assertLessEqual({f"/repos/{REPO}/pulls/{n}" for n in (42, 44)}, written)

    def test_check_bases_leaves_the_base_of_a_pr_whose_head_is_the_branch_its_base_settles_on(
        self,
    ) -> None:
        self.stacked_pulls()
        self.host.pull(REPO, 43, "alice", base="feat/x", head="main")
        out = self.printed(tracking.check_bases)
        self.assertNotIn("owner/repo#43", out)
        self.assertEqual(self.host.pulls[REPO][42]["base"]["ref"], "main")

    def test_check_bases_goes_no_further_than_a_merged_base_whose_branch_has_an_open_pr(
        self,
    ) -> None:
        self.stacked_pulls()
        self.host.pull(REPO, 43, "alice", head="feat/w", body="- Closes #16")
        self.printed(tracking.check_bases)
        self.assertEqual(self.host.pulls[REPO][42]["base"]["ref"], "feat/w")

    def test_check_bases_goes_past_a_merged_head_holding_an_outsiders_open_pr(self) -> None:
        self.stacked_pulls()
        self.host.pull(REPO, 50, "mallory", head="feat/w")
        self.printed(tracking.check_bases)
        self.assertEqual(self.host.pulls[REPO][42]["base"]["ref"], "main")

    def test_check_open_keeps_a_new_issue_beside_an_earlier_features_merged_pr_of_its_branch(
        self,
    ) -> None:
        self.host.issue(REPO, 5, "alice", title="`feat/x`: an earlier feature", state="closed")
        self.host.pull(REPO, 10, "alice", head="feat/x", body="- Closes #5", merged=True)
        self.ended(10, "2025-12-31T00:00:00Z")
        self.feature_issue()
        self.assertNotIn(CLOSE_18, self.printed(tracking.check_open))

    def test_check_open_keeps_a_merged_feature_with_an_unchecked_item_under_needs_attention(
        self,
    ) -> None:
        self.feature_issue(body="## Needs attention\n\n- [x] Pick a name\n- [ ] Approve the design")
        self.host.pull(REPO, 40, "alice", head="feat/x", body="- Closes #18", merged=True)
        self.assertNotIn(CLOSE_18, self.printed(tracking.check_open))


class StatusTest(HostCase):
    def test_a_feature_issue_turns_in_progress_at_its_first_task(self) -> None:
        self.workspace("repo")
        self.feature_issue()
        self.host.set_status(REPO, 18)
        self.epc("feature", "start", "feat/x")
        self.assertEqual(self.host.status_name(REPO, 18), "Backlog")
        self.epc("task", "start", "repo#18.1", "feat/x")
        self.assertEqual(self.host.status_name(REPO, 18), "In progress")

    def test_a_feature_issue_in_review_stays_in_review_at_a_later_task(self) -> None:
        self.workspace("repo")
        self.feature_issue(
            body="## Tasks\n\n- [ ] `#18.1` First: Planned\n- [ ] `#18.2` Second: Planned"
        )
        self.host.set_status(REPO, 18, "In review")
        self.epc("feature", "start", "feat/x")
        self.epc("task", "start", "repo#18.2", "feat/x")
        self.assertEqual(self.host.status_name(REPO, 18), "In review")

    def test_a_refused_status_write_leaves_the_commands_output_and_result_unchanged(self) -> None:
        self.workspace("repo")
        self.feature_issue()
        self.feature_issue(
            body="## Tasks\n\n- [ ] `#19.1` First: Planned", number=19, branch="feat/y"
        )
        self.host.set_status(REPO, 18)
        self.host.set_status(REPO, 19, refused=True)
        runs = []
        for number, branch in ((18, "feat/x"), (19, "feat/y")):
            self.epc("feature", "start", branch)
            run = self.epc("task", "start", f"repo#{number}.1", branch)
            runs.append(
                (
                    run.returncode,
                    run.stdout.replace("feat/y", "feat/x").replace("19", "18"),
                    run.stderr,
                )
            )
        self.assertEqual(runs[1], runs[0])
        self.assertEqual(self.host.status_name(REPO, 18), "In progress")
        self.assertIn((f"/repos/{REPO}/issues/19", {"status": "In progress"}), self.host.writes)
        self.assertEqual(self.host.status_name(REPO, 19), "Backlog")


class BranchPullTest(HostCase):
    def details(self, number: int, kind: str, head: str = "", **given: Any) -> provider.Details:
        return provider.Details(
            repo=REPO,
            number=number,
            kind=kind,
            state="closed",
            author="alice",
            title="`feat/x`: a feature",
            body="",
            assignees=(),
            base="main" if kind == "pr" else "",
            head=head,
            fork=False,
            **given,
        )

    def test_a_pr_belongs_to_the_open_issue_of_its_branch(self) -> None:
        self.feature_issue()
        self.host.pull(REPO, 40, "alice", head="feat/x")
        self.host.pull(REPO, 41, "alice", head="feat/x", head_repo="alice/repo")
        self.host.pull(REPO, 42, "mallory", head="feat/x")
        self.host.pull(REPO, 43, "alice", head="feat/y")
        self.host.pull(REPO, 44, "alice", head="feat/y", merged=True)
        with self.issues() as issues:
            session = issues.session
            found = tracking.pull_feature(session, session.details(REPO, 40), issues)
            assert found is not None
            self.assertEqual(found.key, (REPO, 18))
            for number, fix in (
                (41, "a fork"),
                (42, "core"),
                (43, "epc feature take feat/y --title <title>"),
                (44, "merged.*`epc again`"),
            ):
                with self.subTest(number):
                    pull = session.details(REPO, number)
                    self.assertIsNone(tracking.pull_feature(session, pull, issues))
                    self.assertRegex(tracking.no_feature(issues, pull, "epc again"), fix)

    def test_each_of_two_issues_of_one_branch_has_the_pr_that_was_open_with_it(self) -> None:
        first = self.details(1, "issue", created="2026-01-01", closed="2026-01-03")
        second = self.details(3, "issue", created="2026-01-04", closed="2026-01-06")
        pulls = [
            self.details(2, "pr", "feat/x", created="2026-01-02", closed="2026-01-03"),
            self.details(4, "pr", "feat/x", created="2026-01-05", closed="2026-01-06"),
        ]
        with self.issues() as issues:
            for issue, owned in ((first, [2]), (second, [4])):
                self.assertEqual(
                    [p.number for p in pulls if membership.belongs(issues.session, p, issue)], owned
                )


class TitledStartTest(HostCase):
    TITLE = ("--title", "A parser")

    def setUp(self) -> None:
        super().setUp()
        self.workspace("repo")
        self.primary = self.ws / "main" / "repo"

    def start(
        self, *args: str, verb: str = "start", ok: bool = True, app: bool = False
    ) -> subprocess.CompletedProcess[str]:
        env = self.host.app_env() if app else None
        return self.epc("feature", verb, "feat/x", *args, ok=ok, env=env)

    def features(self) -> list[Json]:
        listed = self.host.issues.get(REPO, {}).values()
        return [entry for entry in listed if entry["title"] == "`feat/x`: A parser"]

    def made(self) -> Json:
        found = self.features()
        self.assertEqual(len(found), 1, self.host.writes)
        return found[0]

    def test_epc_feature_start_with_a_title_opens_the_issue_and_claims_it_and_its_task_starts(
        self,
    ) -> None:
        self.host.app(installed=True)
        orchestrator(self.ws)
        section = self.ws / "section.md"
        section.write_text("Reads the new form.\n")
        self.start(*self.TITLE, "--file", str(section), app=True)
        issue = self.made()
        number = issue["number"]
        for line in (
            "- Base: `main`",
            f"- Owner: `{NAME}`",
            f"- [ ] `#{number}.1` A parser: Planned",
            "Reads the new form.",
        ):
            self.assertIn(line, issue["body"].split("\n"))
        self.assertEqual(self.host.status_name(REPO, number), "Backlog")
        self.assertTrue((self.ws / "feat/x" / "repo" / ".git").exists())
        self.epc("task", "start", f"repo#{number}.1", env=self.host.app_env())
        self.assertIn(f"- [ ] `#{number}.1` A parser: In progress", issue["body"].split("\n"))

    def test_epc_feature_start_with_an_epic_places_the_issue_last(self) -> None:
        self.feature_issue(number=18, branch="feat/w")
        self.host.epic(REPO, 33, (REPO, 18))
        self.start(*self.TITLE, "--epic", "33")
        issue = self.made()
        self.assertEqual(self.host.subs[(REPO, 33)], [(REPO, 18), (REPO, issue["number"])])

    def test_a_rerun_with_an_epic_places_the_issue_a_start_without_one_opened(self) -> None:
        self.host.epic(REPO, 33)
        self.start(*self.TITLE)
        self.start(*self.TITLE, "--epic", "33")
        issue = self.made()
        self.assertEqual(self.host.subs[(REPO, 33)], [(REPO, issue["number"])])

    def test_epc_feature_start_with_an_epic_leaves_an_issue_of_another_place_to_epc_plan_move(
        self,
    ) -> None:
        self.host.epic(REPO, 33)
        self.host.issue(REPO, 41, "alice", title="`feat/x`: A parser")
        self.host.epic(REPO, 40, (REPO, 41))
        run = self.start(*self.TITLE, "--epic", "33", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn(f"`epc plan move {REPO}#41 --epic {REPO}#33`", run.stderr)
        self.assertEqual(self.host.writes, [])

    def test_epc_feature_start_and_take_refuse_a_branch_without_an_issue_naming_the_title_flag(
        self,
    ) -> None:
        for verb, branch in (("start", "feat/x"), ("take", "feat/z")):
            with self.subTest(verb):
                if verb == "take":
                    git("push", "-q", "origin", f"main:{branch}", cwd=self.primary)
                run = self.epc("feature", verb, branch, ok=False)
                self.assertEqual(run.returncode, 1, run.stdout)
                self.assertIn(f"`epc feature {verb} {branch} --title <title>`", run.stderr)
                self.assertFalse((self.ws / branch).exists())
                self.assertEqual(git("branch", "--list", branch, cwd=self.primary), "")
        self.start_unissued("feat/v")
        run = self.epc("feature", "start", "feat/v", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn("`epc feature start feat/v --title <title>`", run.stderr)
        unread = {"EPICYCLE_GITHUB_API": "http://127.0.0.1:1"}
        run = self.epc("feature", "start", "feat/w", env=unread, ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn("`epc feature start feat/w`", run.stderr)
        self.assertFalse((self.ws / "feat/w").exists())
        self.assertEqual(self.host.writes, [])

    def test_a_refused_epc_feature_start_posts_no_issue(self) -> None:
        git("branch", "feat/x", cwd=self.primary)
        run = self.start(*self.TITLE, ok=False)
        self.assertIn("name another branch", run.stderr)
        git("branch", "-D", "feat/x", cwd=self.primary)
        folder = self.ws / "feat/x" / "repo"
        folder.mkdir(parents=True)
        (folder / "note").write_text("kept\n")
        self.assertIn(str(folder), self.start(*self.TITLE, ok=False).stderr)
        shutil.rmtree(self.ws / "feat")
        self.host.answers[f"/repos/{REPO}"]["has_issues"] = False
        run = self.start(*self.TITLE, ok=False)
        self.assertIn(f"`gh repo edit {REPO} --enable-issues`", run.stderr)
        self.host.answers[f"/repos/{REPO}"]["has_issues"] = True
        run = self.start(*self.TITLE, "--epic", "99", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertEqual(self.host.writes, [])
        self.assertFalse((self.ws / "feat").exists())

    def test_epc_feature_start_and_take_refuse_a_title_they_open_no_issue_with(self) -> None:
        git("push", "-q", "origin", "main:foo", cwd=self.primary)
        self.feature_issue(branch="feat/y")
        unread = {"EPICYCLE_GITHUB_API": "http://127.0.0.1:1"}
        for args, env, said in (
            (("start", "feat/x", "--epic", "33"), {}, "--title <title>"),
            (("start", "feat/x", "--file", "section.md"), {}, "--title <title>"),
            (("start", "18", *self.TITLE), {}, "drop --title"),
            (("start", "feat/x", *self.TITLE), unread, "again"),
            (("take", "foo", *self.TITLE), {}, "foo"),
        ):
            with self.subTest(args, env=env):
                run = self.epc("feature", *args, ok=False, env=env)
                self.assertEqual(run.returncode, 1, run.stdout)
                self.assertIn(said, run.stderr)
        config = (self.ws / "epicycle.json").read_text()
        (self.ws / "epicycle.json").write_text(config.replace("github.com", "example.com"))
        self.assertIn("drop --title", self.start(*self.TITLE, ok=False).stderr)
        self.assertEqual(self.host.writes, [])
        self.assertEqual(
            [path.name for path in self.ws.iterdir() if path.name in ("feat", "foo")], []
        )

    def test_epc_feature_start_in_two_repos_opens_an_issue_in_each_or_in_none(self) -> None:
        config = json.loads((self.ws / "epicycle.json").read_text())
        self.workspace("lib")
        config["repos"] |= json.loads((self.ws / "epicycle.json").read_text())["repos"]
        (self.ws / "epicycle.json").write_text(json.dumps(config))
        self.host.answers[f"/repos/{LIB}"]["has_issues"] = False
        run = self.start(*self.TITLE, "--repo", "repo,lib", ok=False)
        self.assertIn(f"`gh repo edit {LIB} --enable-issues`", run.stderr)
        self.assertEqual(self.host.writes, [])
        self.host.answers[f"/repos/{LIB}"]["has_issues"] = True
        self.start(*self.TITLE, "--repo", "repo,lib")
        self.made()
        titles = [entry["title"] for entry in self.host.issues[LIB].values()]
        self.assertEqual(titles, ["`feat/x`: A parser"])

    def test_the_commands_a_start_names_for_an_issue_to_reopen_beside_a_repo_without_one_work(
        self,
    ) -> None:
        config = json.loads((self.ws / "epicycle.json").read_text())
        self.workspace("lib")
        config["repos"] |= json.loads((self.ws / "epicycle.json").read_text())["repos"]
        (self.ws / "epicycle.json").write_text(json.dumps(config))
        both = ("--repo", "repo,lib")
        for branch, number, verb, titled in (
            ("feat/v", 5, "start", self.TITLE),
            ("feat/w", 7, "start", ()),
            ("feat/z", 9, "take", self.TITLE),
        ):
            with self.subTest(verb, titled=titled):
                self.feature_issue(repo=LIB, number=number, branch=branch)
                self.epc("feature", "start", branch, "--repo", "lib")
                git("push", "-q", "-u", "origin", branch, cwd=self.ws / branch / "lib")
                self.host.pull(LIB, number + 1, "alice", head=branch)
                self.host.edit(LIB, number, state="closed")
                run = self.epc("feature", verb, branch, *both, *titled, ok=False)
                self.assertEqual(run.returncode, 1, run.stdout)
                reopen, *commands = re.findall(r"`([^`]+)`", run.stderr)
                self.assertEqual(
                    reopen, f"gh api -X PATCH repos/{LIB}/issues/{number} -f state=open"
                )
                self.host.edit(LIB, number, state="open")
                self.assertTrue(commands)
                for command in commands:
                    self.epc(*shlex.split(command.replace("<title>", "'A parser'"))[1:])
                titles = [entry["title"] for entry in self.host.issues[REPO].values()]
                self.assertEqual(titles.count(f"`{branch}`: A parser"), 1)
                for repo in ("repo", "lib"):
                    held = git("branch", "--show-current", cwd=self.ws / branch / repo)
                    self.assertEqual(held, branch)

    def test_of_two_starts_at_once_the_one_without_the_issue_names_its_rerun(self) -> None:
        args = ("feature", "start", "feat/x", *self.TITLE)

        def act() -> None:
            self.host.issue(REPO, 18, "alice", title="`feat/x`: A parser")

        run = overtaken(args, {**ENV, **self.host.env()}, self.ws, "repo", REPO, act)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn("`epc feature start feat/x --title 'A parser'` again", run.stderr)
        self.start(*self.TITLE)
        self.assertEqual(self.made()["number"], 18)

    def test_a_command_given_an_ended_pr_whose_issue_closed_names_itself_with_the_issue(
        self,
    ) -> None:
        self.host.issue(REPO, 12, "alice", title="`feat/x`: a feature", state="closed")
        self.host.pull(REPO, 13, "alice", head="feat/x", merged=True)
        for args, fix in (
            (("feature", "start", "13"), "`epc feature start <issue>`"),
            (("plan", "cancel", "13", "--reason", "x"), "`epc plan cancel <issue> --reason x`"),
        ):
            with self.subTest(args):
                run = self.epc(*args, ok=False)
                self.assertEqual(run.returncode, 1, run.stdout)
                self.assertRegex(run.stderr, f"#13 is merged.*{fix}")
        self.assertEqual(self.host.writes, [])

    def test_epc_feature_start_refuses_a_title_other_than_the_issues_naming_the_issue(self) -> None:
        self.feature_issue()
        run = self.start(*self.TITLE, ok=False)
        self.assertIn("run `epc feature start 18`", run.stderr)
        self.assertEqual(self.host.writes, [])

    def test_a_rerun_completes_a_start_that_stopped_after_its_post(self) -> None:
        self.host.epic(REPO, 33)
        epic = ("--epic", "33")
        for path in (f"/repos/{REPO}/issues/34", f"/repos/{REPO}/issues/33/sub_issues"):
            with self.subTest(path):
                self.host.refuse(path)
                self.start(*self.TITLE, *epic, ok=False)
                self.assertEqual(self.made()["number"], 34)
                self.assertFalse((self.ws / "feat/x").exists())
                self.host.refuse(path, None)
        self.start(*self.TITLE, *epic)
        self.assertIn("- [ ] `#34.1` A parser: Planned", self.made()["body"])
        self.assertEqual(self.host.subs[(REPO, 33)], [(REPO, 34)])
        self.assertTrue((self.ws / "feat/x" / "repo" / ".git").exists())

    def test_a_rerun_completes_a_start_that_stopped_after_its_claim(self) -> None:
        self.host.app(installed=True)
        orchestrator(self.ws)
        self.start(*self.TITLE, app=True)
        claimed, number = self.made()["body"], self.made()["number"]
        self.host.set_status(REPO, number, "In progress")
        self.drop_feature("feat/x")
        self.start(*self.TITLE, app=True)
        self.assertEqual(self.made()["body"], claimed)
        self.assertEqual(self.host.status_name(REPO, number), "In progress")
        self.assertTrue((self.ws / "feat/x" / "repo" / ".git").exists())

    def test_a_pr_that_never_had_an_issue_gets_it_from_the_command_epc_pr_ready_names(self) -> None:
        self.start_unissued("feat/x")
        checkout = self.ws / "feat/x" / "repo"
        head = self.commit(checkout, "feat: work")
        git("push", "-q", "-u", "origin", "feat/x", cwd=checkout)
        git("push", "-q", "origin", "feat/x:feat/y", cwd=checkout)
        for number, branch, verb in ((30, "feat/x", "start"), (31, "feat/y", "take")):
            with self.subTest(verb):
                self.host.pull(REPO, number, "alice", head=branch, sha=head)
                refused = self.epc("pr", "ready", str(number), ok=False).stderr
                fix = re.search(r"`epc (feature \S+ \S+ --title) <title>`", refused)
                assert fix is not None, refused
                self.assertEqual(fix[1], f"feature {verb} {branch} --title")
                self.epc(*fix[1].split(), "A parser")
                with self.issues() as issues:
                    pull = issues.session.details(REPO, number)
                    self.assertIsNotNone(tracking.pull_feature(issues.session, pull))
                self.assertTrue((self.ws / branch / "repo" / ".git").exists())

    def test_epc_feature_start_of_a_branch_whose_prs_issue_was_closed_names_the_reopen(
        self,
    ) -> None:
        self.host.issue(REPO, 18, "alice", title="`feat/x`: a feature", state="closed")
        git("push", "-q", "origin", "main:feat/x", cwd=self.primary)
        self.host.pull(REPO, 30, "alice", head="feat/x")
        for args in (("start",), ("start", *self.TITLE), ("take",)):
            with self.subTest(args):
                run = self.start(*args[1:], verb=args[0], ok=False)
                self.assertIn(f"`gh api -X PATCH repos/{REPO}/issues/18 -f state=open`", run.stderr)
                self.assertIn("`epc feature take feat/x`", run.stderr)
                self.assertNotIn("--title", run.stderr)
        self.assertEqual(self.host.writes, [])
        self.host.edit(REPO, 18, state="open")
        self.start(verb="take")
        self.host.edit(REPO, 18, state="closed")
        self.host.writes.clear()
        for verb in ("start", "take"):
            with self.subTest(verb, worktree=True):
                run = self.start(*self.TITLE, verb=verb, ok=False)
                self.assertIn(f"`gh api -X PATCH repos/{REPO}/issues/18 -f state=open`", run.stderr)
                self.assertIn(f"`epc feature {verb} feat/x`", run.stderr)
        self.assertEqual(self.host.writes, [])

    def test_a_host_failure_while_the_issue_opens_prints_one_line_with_the_rerun(self) -> None:
        self.host.epic(REPO, 33)
        for epic, denied, rerun in (
            ("99", None, "epc feature start feat/x --title 'A parser' --epic 99"),
            ("33", "issues/33", "epc feature start feat/x --title 'A parser' --epic 33"),
            ("33", "issues/33/sub_issues", "epc feature start feat/x --title 'A parser' --epic 33"),
        ):
            with self.subTest(epic=epic, denied=denied):
                if denied:
                    self.host.deny(f"/repos/{REPO}/{denied}", 500)
                run = self.start(*self.TITLE, "--epic", epic, ok=False)
                self.host.deny(f"/repos/{REPO}/{denied}", None)
                self.assertEqual((run.returncode, len(run.stderr.splitlines())), (1, 1), run.stderr)
                self.assertIn(f"`{rerun}`", run.stderr)

    def test_a_branch_only_origin_has_gets_its_issue_from_take(self) -> None:
        git("push", "-q", "origin", "main:feat/x", cwd=self.primary)
        self.start(*self.TITLE, verb="take")
        self.assertIn("- Base: `main`", self.made()["body"].split("\n"))
        self.assertTrue((self.ws / "feat/x" / "repo" / ".git").exists())


class OwnerLineTest(HostCase):
    OWNED = "- Owner: `other[bot]`\n\n## Tasks\n\n- [ ] `#18.1` First: Planned"
    RIVAL = OWNED.replace("other[bot]", OTHER)

    def setUp(self) -> None:
        super().setUp()
        self.workspace("repo")
        self.primary = self.ws / "main" / "repo"
        self.host.app(installed=True)
        orchestrator(self.ws)

    def add(
        self, *args: str, ok: bool = True, app: bool = True, verb: str = "start"
    ) -> subprocess.CompletedProcess[str]:
        return self.epc(
            "feature", verb, "feat/x", *args, ok=ok, env=self.host.app_env() if app else None
        )

    def test_a_plain_start_refuses_a_branch_whose_prs_closed_issue_names_another_owner(
        self,
    ) -> None:
        self.published()
        self.host.issue(
            REPO, 18, "alice", title="`feat/x`: a feature", body=self.RIVAL, state="closed"
        )
        self.host.pull(REPO, 30, "alice", head="feat/x", draft=True)
        env = self.host.app_env()
        held = self.epc("pr", "draft", "30", ok=False, env=env).stderr.partition(": ")[2]
        self.assertIn(OTHER, held)
        for args in ((), ("--title", "A parser")):
            with self.subTest(args):
                self.assertEqual(self.add(*args, ok=False).stderr.partition(": ")[2], held)
        self.assertEqual(self.issue_writes(), [])
        self.assertFalse((self.ws / "feat").exists())

    def test_of_a_prs_closed_issues_the_last_closed_holds_its_work_a_cancelled_one_only_alone(
        self,
    ) -> None:
        self.published()
        self.host.pull(REPO, 30, "alice", head="feat/x", draft=True)
        env = self.host.app_env()

        def close(number: int, day: int, reason: str = "completed", owner: str = NAME) -> None:
            body = self.OWNED.replace("other[bot]", owner)
            self.host.issue(REPO, number, "alice", title="`feat/x`: a feature", body=body)
            closed = {"closed_at": f"2026-02-0{day}T00:00:00Z", "state_reason": reason}
            self.host.edit(REPO, number, state="closed", **closed)

        def named(number: int) -> None:
            run = self.epc("pr", "ready", "30", ok=False, env=env)
            self.assertIn(
                f"`gh api -X PATCH repos/{REPO}/issues/{number} -f state=open`", run.stderr
            )

        close(20, 1, "not_planned")
        close(21, 2, "duplicate")
        named(21)
        for day, case in ((3, "cancelled first"), (1, "cancelled last")):
            with self.subTest(case):
                close(18, day, owner=OTHER)
                for args in (("pr", "draft", "30"), ("feature", "start", "feat/x")):
                    self.assertIn(OTHER, self.epc(*args, ok=False, env=env).stderr)
        self.assertEqual(self.issue_writes(), [])
        close(18, 2)
        close(17, 3)
        named(17)

    def test_an_issue_a_trailer_names_hides_no_other_owner_and_is_a_core_authors(self) -> None:
        title, mine = "`feat/x`: a feature", self.OWNED.replace("other[bot]", NAME)
        self.published("feat: published work\n\nTask: #20.1\nTask: #21.1")
        self.host.issue(REPO, 20, "alice", title=title, body=mine, state="closed")
        self.host.issue(REPO, 21, "mallory", title=title, body=mine, state="closed")
        self.host.issue(REPO, 18, "alice", title=title, body=self.RIVAL, state="closed")
        self.host.edit(REPO, 20, closed_at="2025-12-31T00:00:00Z")
        self.host.pull(REPO, 30, "alice", head="feat/x", draft=True)
        env = self.host.app_env()
        for args in (("pr", "draft", "30"), ("feature", "start", "feat/x")):
            with self.subTest(args):
                self.assertIn(OTHER, self.epc(*args, ok=False, env=env).stderr)
        self.host.edit(REPO, 18, body=mine)
        run = self.epc("pr", "ready", "30", ok=False, env=env)
        self.assertIn(f"`gh api -X PATCH repos/{REPO}/issues/20 -f state=open`", run.stderr)
        self.assertEqual(self.issue_writes(), [])

    def test_the_take_of_a_pr_whose_retitled_issue_another_orchestrator_owns_works_as_printed(
        self,
    ) -> None:
        self.feature_issue(body=self.OWNED.replace("other[bot]", NAME))
        self.add()
        env = self.host.app_env()
        self.epc("task", "start", "repo#18.1", env=env)
        git("push", "-q", "-u", "origin", "feat/x", cwd=self.ws / "feat/x" / "repo")
        self.host.pull(REPO, 30, "alice", head="feat/x")
        self.host.edit(REPO, 18, title="A parser", body=self.RIVAL)
        run = self.epc("pr", "draft", "30", ok=False, env=env)
        self.assertIn(OTHER, run.stderr)
        (take,) = re.findall(r"`epc ([^`]+)`", run.stderr)
        self.assertEqual(take, "feature take feat/x")
        run = self.epc(*take.split(), ok=False, env=env)
        self.assertIn(f"gh api -X PATCH repos/{REPO}/issues/18 -f title=", run.stderr)
        self.assertIn(f"`epc {take}`", run.stderr)
        self.host.edit(REPO, 18, title="`feat/x`: A parser")
        self.epc(*take.split(), env=env)
        self.assertIn(f"- Owner: `{NAME}`", self.body())

    def published(self, message: str = "feat: published work") -> None:
        self.commit(self.primary, message)
        git("push", "-q", "origin", "HEAD:refs/heads/feat/x", cwd=self.primary)
        git("reset", "-q", "--hard", "HEAD~1", cwd=self.primary)

    def issue_writes(self) -> list[str]:
        return [path for path, _ in self.host.writes if path.startswith(f"/repos/{REPO}/issues")]

    def test_epc_feature_start_writes_the_owner_line_naming_the_workspace_where_the_feature_issue_holds_none_after_its_base_and_repos_lines(
        self,
    ) -> None:
        self.feature_issue(
            body="- Base: `main`\n- Repos: repo\n\n## Tasks\n\n- [ ] `#18.1` First: Planned"
        )
        run = self.add()
        self.assertIn(f"{REPO}#18 Owner: {NAME}\n", run.stdout)
        self.assertEqual(
            self.body(),
            f"- Base: `main`\n- Repos: repo\n- Owner: `{NAME}`\n\n## Tasks\n\n"
            "- [ ] `#18.1` First: Planned",
        )
        self.feature_issue(number=19, branch="feat/y")
        self.epc("feature", "start", "feat/y", "--base", "main", env=self.host.app_env())
        self.assertEqual(
            self.body(f"/repos/{REPO}/issues/19"),
            f"- Base: `main`\n- Owner: `{NAME}`\n\n## Tasks\n\n- [ ] `#18.1` First: Planned",
        )

    def test_epc_feature_start_refuses_a_feature_whose_owner_line_names_another_bot_naming_take_and_adding_nothing(
        self,
    ) -> None:
        self.feature_issue(body=self.OWNED)
        run = self.add(ok=False)
        self.assertEqual(
            (run.returncode, run.stderr),
            (
                1,
                "epc feature start: feat/x is owned by other[bot]; "
                "leave the branch, or if the user asks, run `epc feature take feat/x`\n",
            ),
        )
        self.assertFalse((self.ws / "feat/x").exists())
        self.assertEqual(git("branch", "--list", "feat/x", cwd=self.primary), "")
        self.assertEqual(self.body(), self.OWNED)

    def test_a_refusal_in_a_workspace_of_several_repos_names_the_take_with_its_repo(self) -> None:
        config = json.loads((self.ws / "epicycle.json").read_text())
        config["repos"]["lib"] = {"remotes": {"origin": f"https://github.com/{LIB}.git"}}
        (self.ws / "epicycle.json").write_text(json.dumps(config))
        self.feature_issue(body=self.OWNED)
        for args in (
            ("feature", "start", "feat/x", "--repo", "repo"),
            ("task", "edit", "repo#18.1", "--title", "Renamed"),
        ):
            with self.subTest(args[0]):
                run = self.epc(*args, ok=False, env=self.host.app_env())
                self.assertIn("`epc feature take feat/x --repo repo`", run.stderr)

    def test_epc_feature_take_writes_the_owner_line_ahead_of_a_task_section_holding_its_own(
        self,
    ) -> None:
        body = "## Tasks\n\n- [ ] `#18.1` First: Planned\n\n## `#18.1` First\n\n- Owner: `x`"
        self.feature_issue(body=body)
        self.published()
        self.add(verb="take")
        self.assertEqual(self.body(), f"- Owner: `{NAME}`\n\n" + body)

    def test_epc_feature_start_refuses_an_owner_line_holding_the_login_alone_and_take_rewrites_it(
        self,
    ) -> None:
        self.feature_issue(body=self.OWNED.replace("other[bot]", "agents[bot]"))
        run = self.add(ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn("owned by agents[bot];", run.stderr)
        self.add(verb="take")
        self.assertEqual(self.body(), self.OWNED.replace("other[bot]", NAME))

    def test_epc_feature_start_refuses_a_base_value_outside_its_form_as_no_branch(self) -> None:
        self.feature_issue(body="- Base: main, after #12\n\n## Tasks")
        run = self.add(app=False, ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn("the base main, after #12 is not a branch", run.stderr)
        self.assertFalse((self.ws / "feat/x").exists())

    def test_epc_feature_take_rewrites_the_owner_line_to_the_workspace(self) -> None:
        self.feature_issue(body=self.OWNED)
        self.published()
        run = self.add(verb="take")
        self.assertIn(f"{REPO}#18 Owner: {NAME}\n", run.stdout)
        self.assertEqual(self.body(), self.OWNED.replace("other[bot]", NAME))
        self.assertEqual(
            git("rev-parse", "HEAD", cwd=self.ws / "feat/x" / "repo"),
            git("rev-parse", "origin/feat/x", cwd=self.primary),
        )

    def test_epc_feature_take_fails_where_the_owner_line_names_another_bot_after_its_write(
        self,
    ) -> None:
        self.feature_issue(body=self.OWNED)
        self.published()

        def raced(data: Json) -> Reply:
            self.host.patch(ISSUE, data)
            body = data["body"].replace(NAME, "third[bot]")
            self.host.edit(REPO, 18, editor="third[bot]", body=body)
            return 200, self.host.answers[ISSUE]

        self.host.server.patches[ISSUE] = raced
        run = self.add(ok=False, verb="take")
        self.assertEqual(
            (run.returncode, run.stderr),
            (
                1,
                "epc feature take: feat/x is owned by third[bot]; "
                "leave the branch, or if the user asks, run `epc feature take feat/x`\n",
            ),
        )

    def test_epc_feature_take_starts_a_branch_no_origin_holds_where_the_owner_line_names_another_bot_rewriting_the_line(
        self,
    ) -> None:
        self.feature_issue(body=self.OWNED)
        self.add(verb="take")
        feature = self.ws / "feat/x" / "repo"
        self.assertEqual(git("branch", "--show-current", cwd=feature), "feat/x")
        self.assertEqual(
            git("rev-parse", "HEAD", cwd=feature), git("rev-parse", "origin/main", cwd=self.primary)
        )
        self.assertEqual(self.body(), self.OWNED.replace("other[bot]", NAME))

    def test_epc_feature_start_writes_the_owner_line_of_a_feature_added_before_the_app(
        self,
    ) -> None:
        self.feature_issue()
        self.add(app=False)
        run = self.add()
        self.assertIn(f"is on feat/x already\n{REPO}#18 Owner: {NAME}\n", run.stdout)
        self.assertEqual(
            self.body(), f"- Owner: `{NAME}`\n\n## Tasks\n\n- [ ] `#18.1` First: Planned"
        )

    def test_epc_feature_start_refuses_another_bots_feature_whose_worktree_it_holds_already(
        self,
    ) -> None:
        self.feature_issue()
        self.add(app=False)
        self.feature_issue(body=self.OWNED)
        run = self.add(ok=False)
        self.assertEqual(
            (run.returncode, run.stderr),
            (
                1,
                "epc feature start: feat/x is owned by other[bot]; "
                "leave the branch, or if the user asks, run `epc feature take feat/x`\n",
            ),
        )

    def nothing_made(self) -> None:
        self.assertFalse((self.ws / "feat").exists())
        self.assertEqual(git("branch", "--list", "feat/x", cwd=self.primary), "")

    def test_a_claim_restores_one_written_before_its_own_and_refuses_making_nothing(self) -> None:
        for when, hook in (
            ("before the claim's read", self.host.after_read),
            ("between its read and its write", self.host.between),
        ):
            with self.subTest(when):
                self.feature_issue()
                self.host.edits.clear()
                hook(ISSUE, lambda: self.host.edit(REPO, 18, body=self.RIVAL))
                run = self.add(ok=False)
                self.assertEqual(run.returncode, 1)
                self.assertIn(f"owned by {OTHER};", run.stderr)
                self.assertIn("`epc feature take feat/x`", run.stderr)
                self.assertEqual(self.body(), self.RIVAL)
                self.nothing_made()

    def test_a_claim_that_overwrote_another_goes_by_the_line_it_reads_back(self) -> None:
        def raced(last: str) -> Callable[[Json], Reply]:
            def patch(data: Json) -> Reply:
                self.host.edit(REPO, 18, body=self.RIVAL)
                self.host.patch(ISSUE, data)
                self.host.edit(REPO, 18, body=last)
                return 200, self.host.answers[ISSUE]

            return patch

        for held in ("agents[bot]/33333333", NAME):
            with self.subTest(held=held):
                self.feature_issue()
                self.host.edits.clear()
                last = self.OWNED.replace("other[bot]", held) + "\n\nA note."
                self.host.server.patches[ISSUE] = raced(last)
                run = self.add(ok=False)
                self.assertEqual(run.returncode, 1)
                self.assertIn("overwrote another writer's", run.stderr)
                self.assertEqual(self.body(), last)
                if held == NAME:
                    self.assertTrue((self.ws / "feat/x/repo/.git").exists())
                else:
                    self.assertIn(held, run.stderr)
                    self.assertRegex(
                        run.stderr,
                        "`epc feature start feat/x` again.*if the user asks.*`epc feature take feat/x`",
                    )
                    self.nothing_made()

    def test_a_start_by_number_claims_and_takes_an_issue_the_list_of_open_issues_lacks(
        self,
    ) -> None:
        self.feature_issue()
        self.host.answers[f"/repos/{REPO}/issues"] = []
        self.epc("feature", "start", "18", env=self.host.app_env())
        self.assertIn(f"- Owner: `{NAME}`\n", self.body())
        self.drop_feature("feat/x")
        self.host.edit(REPO, 18, body=self.RIVAL)
        self.epc("feature", "take", "18", env=self.host.app_env())
        self.assertEqual(self.body(), self.OWNED.replace("other[bot]", NAME))

    def test_two_workspaces_adding_two_issues_of_one_branch_are_both_refused_writing_nothing(
        self,
    ) -> None:
        self.feature_issue(number=18)
        self.feature_issue(number=19)
        first = self.second_workspace()
        orchestrator(self.ws, "22222222")
        listed = self.host.answers[f"/repos/{REPO}/issues"]
        for ws, number, lacking in ((first, 18, None), (self.ws, 19, None), (self.ws, 19, 19)):
            with self.subTest(number=number, lacking=lacking):
                self.ws = ws
                self.host.answers[f"/repos/{REPO}/issues"] = lambda params, lacking=lacking: [
                    issue for issue in listed(params) if issue["number"] != lacking
                ]
                run = self.epc("feature", "start", str(number), ok=False, env=self.host.app_env())
                self.assertEqual(run.returncode, 1)
                self.assertIn(f"{REPO}#18", run.stderr)
                self.assertIn(f"{REPO}#19", run.stderr)
                self.assertFalse((ws / "feat").exists())
                self.assertEqual(self.issue_writes(), [])

    def test_a_plain_start_fast_forwards_the_workspaces_own_branch_and_refuses_a_diverged_one(
        self,
    ) -> None:
        self.published()
        self.feature_issue(body=self.OWNED.replace("other[bot]", NAME))
        tip = git("rev-parse", "origin/feat/x", cwd=self.primary)
        epc_branch(self.primary, "feat/x", "main")
        feature = self.ws / "feat/x/repo"
        self.add()
        self.assertEqual(git("rev-parse", "HEAD", cwd=feature), tip)
        git("reset", "-q", "--hard", "HEAD~1", cwd=feature)
        self.add()
        self.assertEqual(git("rev-parse", "HEAD", cwd=feature), tip)
        git("reset", "-q", "--hard", "HEAD~1", cwd=feature)
        local = self.commit(feature, "feat: local work")
        run = self.add(ok=False)
        self.assertEqual(run.returncode, 1)
        self.assertIn(local[:12], run.stderr)
        self.assertEqual(git("rev-parse", "HEAD", cwd=feature), local)

    def test_an_issue_unread_or_an_owner_line_unwritten_refuses_naming_the_rerun_and_making_nothing(
        self,
    ) -> None:
        self.published()
        issues = f"/repos/{REPO}/issues"
        for case, path, after, named in (
            ("the list unread", issues, 0, "feat/x"),
            ("the issue unread", ISSUE, 0, "feat/x"),
            ("the numbered issue unread", ISSUE, 0, "18"),
            ("the claim's read unread", ISSUE, 1, "feat/x"),
            ("the line unread after its write", ISSUE, 2, "feat/x"),
            ("the line unwritten", None, 0, "feat/x"),
        ):
            with self.subTest(case):
                self.feature_issue(body=self.OWNED)
                if path is None:
                    self.host.refuse(ISSUE)
                else:
                    self.host.deny(path, 503, "unavailable", after=after)
                command = ("feature", "take", named, "--base", "main", "--peers", "none")
                run = self.epc(*command, ok=False, env=self.host.app_env())
                self.assertEqual(run.returncode, 1)
                self.assertIn(f"`epc {' '.join(command)}` again", run.stderr)
                self.nothing_made()
                self.host.refuse(ISSUE, None)
                self.host.deny(path or ISSUE, None)

    def test_a_start_whose_worktree_failed_after_its_claim_finishes_when_run_again(self) -> None:
        for verb, body in (("start", "## Tasks"), ("take", self.OWNED)):
            with self.subTest(verb=verb):
                self.feature_issue(body=body)
                lock = self.primary / ".git/refs/heads/feat/x.lock"
                lock.parent.mkdir(exist_ok=True)
                lock.touch()
                self.assertEqual(self.add(ok=False, verb=verb).returncode, 1)
                self.assertIn(f"- Owner: `{NAME}`\n", self.body())
                self.assertFalse((self.ws / "feat/x/repo").exists())
                lock.unlink()
                self.add(verb=verb)
                self.assertTrue((self.ws / "feat/x/repo/.git").exists())
                self.drop_feature("feat/x")

    def test_a_plain_start_starts_at_origins_branch_only_where_the_line_names_the_workspace(
        self,
    ) -> None:
        self.published()
        for body in ("## Tasks", self.RIVAL):
            with self.subTest(body=body):
                self.feature_issue(body=body)
                run = self.add(ok=False)
                self.assertEqual(run.returncode, 1)
                self.assertIn("`epc feature take feat/x`", run.stderr)
                self.assertEqual(self.body(), body)
                self.nothing_made()
        self.feature_issue(body=self.OWNED.replace("other[bot]", NAME))
        self.add()
        self.assertEqual(
            git("rev-parse", "HEAD", cwd=self.ws / "feat/x/repo"),
            git("rev-parse", "origin/feat/x", cwd=self.primary),
        )

    def test_epc_feature_take_base_puts_the_base_line_ahead_of_the_owner_line(self) -> None:
        self.feature_issue(body=self.OWNED)
        self.published()
        run = self.add("--base", "main", verb="take")
        self.assertEqual(self.body(), "- Base: `main`\n" + self.OWNED.replace("other[bot]", NAME))
        self.assertIn(f"{REPO}#18 Owner: {NAME}\n", run.stdout)
        self.assertNotIn("unchecked", run.stdout)

    def test_epc_feature_take_fails_where_the_issue_holds_no_owner_line_after_its_write(
        self,
    ) -> None:
        self.feature_issue(body=self.OWNED)
        self.published()

        def dropped(data: Json) -> Reply:
            self.host.patch(ISSUE, data)
            body = "## Tasks\n\n- [ ] `#18.1` First: Planned"
            self.host.edit(REPO, 18, editor="third[bot]", body=body)
            return 200, self.host.answers[ISSUE]

        self.host.server.patches[ISSUE] = dropped
        run = self.add(ok=False, verb="take")
        self.assertEqual(
            (run.returncode, run.stderr),
            (
                1,
                f"epc feature take: {REPO}#18 has no Owner line after writing it; run "
                "`epc feature take feat/x` again\n",
            ),
        )

    def test_epc_feature_start_writes_no_owner_line_without_an_app(
        self,
    ) -> None:
        self.feature_issue()
        self.add(app=False)
        self.assertEqual(self.body(), "## Tasks\n\n- [ ] `#18.1` First: Planned")
        self.assertEqual(self.issue_writes(), [])


class BodyCheckTest(HostCase):
    def setUp(self) -> None:
        super().setUp()
        self.workspace("repo")

    def body_writes(self) -> list[str]:
        return [data["body"] for path, data in self.host.writes if path == ISSUE and "body" in data]

    def test_epc_task_finish_keeps_a_needs_attention_item_another_writer_adds_mid_write(
        self,
    ) -> None:
        self.feature_issue(
            body="## Needs attention\n\nNothing open.\n\n## Tasks\n\n- [ ] `#18.1` First: Planned"
        )
        self.task()
        self.host.between(
            ISSUE,
            lambda: self.host.edit(
                REPO,
                18,
                editor="other[bot]",
                body=self.body().replace(
                    "Nothing open.", "- [ ] **release.** Which version ships?"
                ),
            ),
        )
        self.epc("task", "finish", "repo#18.1", "feat/x", "-m", "feat: add the first")
        self.assertEqual(
            self.body(),
            "## Needs attention\n\n- [ ] **release.** Which version ships?\n\n## Tasks\n\n"
            f"- [x] `#18.1` First: {self.task_commit()}",
        )

    def test_a_finish_whose_task_line_overwrote_a_change_opens_its_pr_removes_its_folder_and_fails(
        self,
    ) -> None:
        self.feature_issue()
        checkout = self.task()
        overwritten(self.host, REPO, 18)
        run = self.epc("task", "finish", "repo#18.1", "feat/x", "-m", "feat: a", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn(f"{REPO}#18", run.stderr)
        self.assertNotIn("run `", run.stderr)
        self.assertEqual([p["head"]["ref"] for p in self.host.pulls[REPO].values()], ["feat/x"])
        self.assertFalse(checkout.exists())

    def test_epc_task_start_whose_items_lock_cannot_be_written_adds_the_worktree_and_names_the_rerun(
        self,
    ) -> None:
        self.feature_issue()
        self.epc("feature", "start", "feat/x")
        cache = self.ws / "cache"
        (cache / "lock").mkdir(parents=True)
        (cache / "lock" / "item").touch()  # a file, which no user can open files in
        run = self.epc("task", "start", "repo#18.1", env={"EPICYCLE_CACHE": str(cache)})
        self.assertIn(str(cache / "lock" / "item"), run.stdout)
        self.assertIn("run `epc task start repo#18.1` again", run.stdout)
        self.assertTrue((self.ws / ".tasks" / "feat/x" / "repo-18.1" / "repo" / ".git").exists())
        self.assertEqual(self.body(), "## Tasks\n\n- [ ] `#18.1` First: Planned")

    def test_epc_task_start_stops_after_three_writes_makes_its_worktree_and_fails_naming_the_item(
        self,
    ) -> None:
        self.feature_issue()
        self.epc("feature", "start", "feat/x")
        written = []

        def other_write() -> None:
            written.append(len(written))
            self.host.edit(
                REPO, 18, editor="other[bot]", body=f"{self.body()}\n- peer {len(written)}"
            )
            self.host.between(ISSUE, other_write)

        self.host.between(ISSUE, other_write)
        run = self.epc("task", "start", "repo#18.1", "feat/x", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertEqual(len(self.body_writes()), 3)
        self.assertIn(f"{REPO}#18", run.stderr)
        self.assertIn("- [ ] `#18.1` First: In progress", self.body())
        self.assertTrue((self.ws / ".tasks" / "feat/x" / "repo-18.1" / "repo" / ".git").exists())

    def test_a_body_edit_whose_transform_refuses_another_writers_body_writes_that_body_back(
        self,
    ) -> None:
        self.feature_issue()
        theirs = "## Tasks\n\n- [x] `#18.1` First: 0123456789ab"
        self.host.between(ISSUE, lambda: self.host.edit(REPO, 18, editor="other[bot]", body=theirs))
        run = self.epc("task", "edit", "repo#18.1", "--title", "Renamed", ok=False)
        self.assertEqual(run.returncode, 1, run.stdout)
        self.assertIn("repo#18.1 is finished", run.stderr)
        self.assertEqual(self.body_writes(), ["## Tasks\n\n- [ ] `#18.1` Renamed: Planned", theirs])
        self.assertEqual(self.body(), theirs)

    def test_epc_feature_start_with_or_without_base_of_a_feature_another_bot_takes_prints_the_refusal_alone(
        self,
    ) -> None:
        self.host.app(installed=True)
        orchestrator(self.ws)
        for number, branch, args in ((18, "feat/x", ()), (19, "feat/y", ("--base", "main"))):
            with self.subTest(args=args):
                path = f"/repos/{REPO}/issues/{number}"
                self.feature_issue(number=number, branch=branch)
                self.host.between(
                    path,
                    lambda number=number: self.host.edit(
                        REPO, number, editor="other[bot]", body=OwnerLineTest.OWNED
                    ),
                )
                run = self.epc("feature", "start", branch, *args, ok=False, env=self.host.app_env())
                self.assertEqual(
                    (run.returncode, run.stderr),
                    (
                        1,
                        f"epc feature start: {branch} is owned by other[bot]; leave the branch, "
                        f"or if the user asks, run `epc feature take "
                        f"{branch}`\n",
                    ),
                )
                self.assertNotIn(f"Owner: {NAME}", run.stdout)
                self.assertEqual(self.body(path), OwnerLineTest.OWNED)

    def test_a_body_edit_whose_write_back_of_another_bots_take_fails_warns_naming_the_item_and_refuses(
        self,
    ) -> None:
        self.host.app(installed=True)
        orchestrator(self.ws)
        self.feature_issue(body=OwnerLineTest.OWNED.replace("other[bot]", NAME))

        def take() -> None:
            self.host.edit(REPO, 18, editor="other[bot]", body=OwnerLineTest.OWNED)
            self.host.between(ISSUE, lambda: self.host.refuse(ISSUE, 422))

        self.host.between(ISSUE, take)
        run = self.epc(
            "task", "edit", "repo#18.1", "--title", "Renamed", ok=False, env=self.host.app_env()
        )
        self.assertEqual(run.returncode, 1)
        self.assertIn("feat/x is owned by other[bot]", run.stderr)
        self.assertIn(
            f"epc: {REPO}#18: this command's edit overwrote another writer's, and writing that one back failed: ",
            run.stderr,
        )
        self.assertIn(f"edit history of {REPO}#18\n", run.stderr)
        self.assertEqual(self.body_writes()[-1], OwnerLineTest.OWNED)
        self.assertEqual(
            self.body(), f"- Owner: `{NAME}`\n\n## Tasks\n\n- [ ] `#18.1` Renamed: Planned"
        )

    def test_epc_worktree_remove_fails_where_the_write_back_of_another_bots_take_fails(
        self,
    ) -> None:
        self.host.app(installed=True)
        orchestrator(self.ws)
        self.feature_issue(body=OwnerLineTest.OWNED.replace("other[bot]", NAME))
        self.epc("feature", "start", "feat/x", env=self.host.app_env())
        self.epc("task", "start", "repo#18.1", "feat/x", env=self.host.app_env())

        def take() -> None:
            self.host.edit(REPO, 18, editor="other[bot]", body=OwnerLineTest.OWNED)
            self.host.between(ISSUE, lambda: self.host.refuse(ISSUE, 502))

        self.host.between(ISSUE, take)
        run = self.epc("worktree", "remove", "repo#18.1", ok=False, env=self.host.app_env())
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn(f"edit history of {REPO}#18", run.stderr)
        self.assertFalse((self.ws / ".tasks").exists())

    def test_a_failed_body_write_that_leaves_another_writers_change_overwritten_fails_the_command(
        self,
    ) -> None:
        def answered(data: Json) -> Reply:
            self.host.patch(ISSUE, data)
            return 502, {"message": "Bad Gateway"}

        def peer() -> None:
            body = "## Tasks\n\n- [ ] `#18.1` First: Planned\n- [ ] `#18.2` Theirs: Planned"
            self.host.edit(REPO, 18, editor="other[bot]", body=body)

        def refused() -> None:
            peer()
            self.host.between(ISSUE, lambda: self.host.refuse(ISSUE, 422))

        for name, between, patches, lost in (
            ("took effect over a change", peer, answered, True),
            ("took effect alone", lambda: None, answered, False),
            ("its repair refused", refused, None, True),
            ("its history refused", peer, answered, True),
        ):
            with self.subTest(name):
                self.setUp()
                self.feature_issue()
                self.epc("feature", "start", "feat/x")
                self.host.between(ISSUE, between)
                if patches:
                    self.host.server.patches[ISSUE] = patches
                if name == "its history refused":
                    self.host.refuse("/graphql", 403)
                run = self.epc("task", "start", "repo#18.1", "feat/x", ok=False)
                self.assertEqual(run.returncode, int(lost), run.stdout + run.stderr)
                self.assertEqual(f"edit history of {REPO}#18" in run.stderr, lost, run.stderr)
                self.assertIn("`#18.1` First: In progress", self.body())

    def test_the_late_commit_of_a_finished_task_reaches_a_new_task_of_its_issue(self) -> None:
        self.feature_issue()
        config = json.loads((self.ws / "epicycle.json").read_text())
        late = "echo late >late.txt; git add late.txt; git commit -qm late"
        config["repos"]["repo"]["checkout"] = {"teardown": f"[ -e late.txt ] || ({late})"}
        (self.ws / "epicycle.json").write_text(json.dumps(config))
        checkout = self.task()
        finish = ("task", "finish", "repo#18.1", "feat/x")
        self.assertEqual(self.epc(*finish, "-m", "feat: first", ok=False).returncode, 1)
        stderr = self.epc(*finish, ok=False).stderr
        add, start, _, merge, last = (
            shlex.split(command.replace("<title>", "Late").replace("<k>", "2"))
            for command in re.findall("`([^`]+)`", stderr)
        )
        self.epc(*add[1:])
        self.assertIn("`#18.2` Late: Planned", self.body())
        self.epc(*start[1:])
        new = self.ws / ".tasks" / "feat/x" / "repo-18.2" / "repo"
        git(*merge[1:], cwd=new)
        self.assertEqual((new / "late.txt").read_text(), "late\n")
        config["repos"]["repo"].pop("checkout")
        (self.ws / "epicycle.json").write_text(json.dumps(config))
        self.epc(*last[1:])
        self.assertFalse(checkout.parent.exists())


class WorkFolderTest(HostCase):
    def folder(self, name: str) -> Path:
        path = self.ws / ".notes" / name
        path.mkdir(parents=True)
        (path / "report.md").write_text("report\n")
        return path

    def test_epc_sync_moves_the_folders_of_closed_issues_and_merged_prs_alone(self) -> None:
        self.host.repo("owner/repo-2")
        self.workspace("repo", "repo-2")
        for number in (1, 2, 8, 9):
            self.host.issue("owner/repo", number, "alice", state="closed")
        self.host.issue("owner/repo-2", 1, "alice", state="closed")
        self.host.pull("owner/repo", 3, "alice", merged=True)
        self.host.issue("owner/repo", 4, "alice")
        self.host.deny("/repos/owner/repo/issues/6", 500)
        outside = self.ws / "outside"
        outside.mkdir()
        (outside / "kept.md").write_text("kept\n")
        gone = [self.folder("repo-1"), self.folder("repo-3"), self.folder("repo-2-1")]
        (gone[0] / "link").symlink_to(outside)
        stays = [
            self.folder(name)
            for name in (
                "repo-4",
                "repo-5",
                "repo-6",
                "repo-02",
                "repo-2x",
                "other-2",
                "repo",
                "repo-2",
            )
        ]
        notes = self.ws / ".notes"
        (notes / "repo-8").write_text("a file\n")
        (notes / "repo-9").symlink_to(outside)
        stays += [notes / "repo-8", notes / "repo-9", outside / "kept.md"]

        run = self.epc("sync", ok=False)
        self.assertEqual([path for path in gone if path.exists()], [], run.stdout + run.stderr)
        self.assertEqual([path for path in stays if not path.exists()], [])
        for path, value in zip(gone, ("owner/repo#1", "owner/repo#3", "owner/repo-2#1")):
            line = next(line for line in run.stdout.splitlines() if str(path) in line)
            self.assertIn(value, line)
            moved = next(notes.glob(f".closed/*/{path.name}"))
            self.assertIn(str(moved), line)
            self.assertEqual((moved / "report.md").read_text(), "report\n")
        self.assertIn("owner/repo#6", run.stderr)
        self.assertNotIn("Traceback", run.stderr)

    def test_epc_sync_keeps_the_working_files_behind_a_notes_folder_that_is_a_link(self) -> None:
        self.workspace("repo")
        self.host.issue("owner/repo", 1, "alice", state="closed")
        elsewhere = self.ws / "elsewhere"
        (elsewhere / "repo-1").mkdir(parents=True)
        (self.ws / ".notes").symlink_to(elsewhere)
        self.epc("sync")
        self.assertTrue((elsewhere / "repo-1").is_dir())

    @unittest.skipIf(os.geteuid() == 0, "root reads a folder of mode 0")
    def test_epc_sync_names_a_notes_folder_it_cannot_read_and_goes_on(self) -> None:
        self.workspace("repo")
        self.host.issue("owner/repo", 1, "alice", state="closed")
        notes, locked = self.ws / ".notes", self.ws / "locked"
        (locked / "inside").mkdir(parents=True)
        notes.mkdir()
        (notes / "repo-1").symlink_to(locked / "inside")
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        with self.subTest("a link into a folder that takes no search stays"):
            run = self.epc("sync")
            self.assertTrue((notes / "repo-1").is_symlink(), run.stdout + run.stderr)
        for mode in (0, 0o600):
            with self.subTest(mode=oct(mode)):
                notes.chmod(mode)
                self.addCleanup(notes.chmod, 0o700)
                run = self.epc("sync", ok=False)
                self.assertNotIn("Traceback", run.stderr)
                self.assertIn(f"{notes}:", run.stderr)
                self.assertIn("run `epc sync` again", run.stderr)

    @unittest.skipIf(os.geteuid() == 0, "root moves a read-only folder")
    def test_epc_sync_names_a_folder_it_cannot_move_and_moves_the_rest(self) -> None:
        self.workspace("repo")
        for number in (1, 2):
            self.host.issue("owner/repo", number, "alice", state="closed")
        stuck, gone = self.folder("repo-1"), self.folder("repo-2")
        stuck.chmod(0o500)
        self.addCleanup(stuck.chmod, 0o700)
        run = self.epc("sync", ok=False)
        self.assertIn(str(stuck), run.stderr)
        self.assertIn("run `epc sync` again", run.stderr)
        self.assertFalse(gone.exists())


if __name__ == "__main__":
    unittest.main()
