"""`epc guard` verdicts on agent commands, by the checkout each targets."""

from __future__ import annotations

import atexit
import contextlib
import io
import json
import os
import resource
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from test_epicycle import git_reporting
from test_layout import off_layout_worktrees

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
GITCONFIG = FIXTURES / "gitconfig"
sys.path.insert(0, str(ROOT / "lib"))
from epicycle import guard  # noqa: E402
from epicycle import harness  # noqa: E402

# The cache folder ENV names, empty at first: git and epc take their turns there.
CACHE = tempfile.mkdtemp(prefix="epicycle-cache.")
atexit.register(shutil.rmtree, CACHE, True)
ENV = {
    k: v
    for k, v in os.environ.items()
    if not k.startswith(("GIT_", "EPICYCLE_", "KIT_"))
    and k not in ("PYTHONDONTWRITEBYTECODE", "CLAUDE_PROJECT_DIR")
}
ENV.update(
    GIT_CONFIG_GLOBAL=str(GITCONFIG),
    GIT_CONFIG_NOSYSTEM="1",
    XDG_CONFIG_HOME=os.devnull,
    GIT_AUTHOR_NAME="test",
    GIT_AUTHOR_EMAIL="test@example.invalid",
    GIT_COMMITTER_NAME="test",
    GIT_COMMITTER_EMAIL="test@example.invalid",
    XDG_CACHE_HOME=CACHE,
)


# The guard command the agent settings call.
HOOK = harness.GUARD
# A recorded Claude Code PreToolUse payload.
CLAUDE_PAYLOAD = json.loads((FIXTURES / "guard" / "claude-pretooluse.json").read_text())
# A Codex PreToolUse payload matching a recorded one.
CODEX_PAYLOAD = {
    "session_id": "00000000-0000-4000-8000-000000000201",
    "turn_id": "turn-1",
    "transcript_path": "/home/user/.codex/sessions/rollout-fixture.jsonl",
    "cwd": "",
    "hook_event_name": "PreToolUse",
    "model": "model-fixture",
    "permission_mode": "default",
    "tool_name": "Bash",
    "tool_input": {"command": ""},
    "tool_use_id": "call_fixture01",
}

HEREDOC_COMMIT = """git commit -q -F - <<'EOF'
fix(app): keep the guard quiet

git commit --no-verify
git stash drop
EOF"""
SUBSTITUTED_COMMIT = """git commit -m "$(cat <<'EOF'
fix(app): keep the guard quiet

git stash clear
EOF
)\""""

# Blocked in every checkout.
BLOCKED_EVERYWHERE = [
    'git commit -m "a; b" --no-verify',
    'git commit -m "a | b" -n',
    'git commit -m "a && b" -n',
    "git commit -nm x",
    "git commit -anm x",
    "git push --no-verify origin epic/01-data",
    "git stash drop",
    "git stash clear",
    "git stash drop stash@{1}",
    "git stash drop 'stash@{9999}'",
    "git stash",
    "git stash pop",
    "git stash apply stash@{1}",
    'git stash push -m "wip"',
    "git stash -m wip",
    "git stash save wip",
    "git stash branch fix/x",
    "git stash create",
    "git stash -- list",
    "git stash -k -- show",
    "git stash -p list",
    "git stash -q list",
    "gh pr merge 12 --squash",
    "gh -R owner/repo pr merge",
    "gh pr view 12 --comments",
    "gh pr view -c 12",
    "gh issue view 7 --comments",
    "gh -R owner/repo issue view 7 -c",
    "gh pr checkout 12",
    "gh pr checkout -b fix/x 12",
    "gh co 12",
    "gh pr -R o/r view 12 -c",
    "gh issue -R o/r view 7 --comments",
    "gh pr -R o/r checkout 12",
    "gh pr ready 12",
    "gh pr ready 12 --undo",
    "gh pr create -t x -b y",
    "gh pr create --base main",
    'gh pr create --base main --title "pr merge"',
    "gh pr create -b --draft",
    "gh pr view 12 --comments --json comments",
    "gh pr view 12 --json title,comments",
    "gh pr view 12 --json=reviews",
    "gh issue view 3 --json latestReviews",
    # shell reading
    "(git commit -n)",
    "{ git commit -n; }",
    "env git commit -n",
    "env -i PATH=/usr/bin git commit -n",
    "time git stash drop",
    "timeout 60 git push --no-verify",
    "timeout -k 5 -s KILL 60 git commit -n",
    "gtimeout 5m git stash clear",
    "nohup git push --no-verify &",
    "command git stash drop",
    "if true; then git stash drop; fi",
    "for b in a; do git stash drop; done",
    "! git stash drop",
    "git status\ngit commit -n",
    "git status&&git commit -n",
    "git status;git stash drop",
    "git push origin epic/01-data \\\n  --no-verify",
    "git log | head; git commit -n",
    "/usr/bin/git commit -n",
    "> out git commit -n",
    "git commit 2>&1 -n",
    'cat <<< "x"\ngit commit -n',
    "echo $((1<<n))\ngit commit -n",
    "((x = 1 << n))\ngit commit -n",
    "cat <<'EOF'\nnotes\nEOF\ngit commit -n",
    "x=`git stash drop`",
    "x=$(git stash drop)",
    'local out="$(git stash drop)"',
    "out+=$(git commit -n)",
    "x+=1 git commit -n",
    'echo "$(git stash clear)"',
    "bash -c 'git stash drop'",
    'sh -c "git commit --no-verify"',
    "bash -ec 'git status; git stash drop'",
    "bash -o pipefail -c 'git stash drop'",
    "bash -O extglob -c 'git stash drop'",
    # a worktree branch named after its path
    "git worktree add ../w",
    "git worktree add --lock ../fix-x",
    "git worktree add --orphan ../w",
]

# Blocked in the primary checkout and a feature worktree; they pass in a task worktree.
BLOCKED_FAST_FORWARD = [
    "git reset --hard",
    "git reset --hard origin/main",
    "git reset -q --hard HEAD~1",
    "git clean -f",
    "git clean -fdx",
    "git clean -dxf",
    "git clean --force -d",
    "git checkout -f",
    "git checkout --force epic/02-x",
    "git switch -f epic/02-x",
    "git switch --discard-changes epic/02-x",
    "time git reset --hard",
    "git status && git reset --hard",
    "bash -c 'git reset --hard'",
    "(git clean -fd)",
    "git commit",
    "git revert HEAD",
    "git cherry-pick abc",
    "git rebase main",
    "git am patches.mbox",
    "git switch epic/02-x",
    "git switch -c epic/02-x",
    "git merge epic/02-x",
    "git merge --no-ff epic/02-x",
    "git pull origin main",
    "git switch -C main",
    'git commit -am "x"',
    'git commit -m "fix -n"',
    'git commit -m "-n"',
    'git commit -m "a; git commit -n"',
    'git commit --message "--no-verify"',
    "git commit -F msg.txt",
    HEREDOC_COMMIT,
    SUBSTITUTED_COMMIT,
    "git commit -F - <<EOF\nfix(app): keep the guard quiet\n\ngit stash drop\nEOF",
    'git commit -m "$(git log -1 --format=%s)"',
    "git commit -m 'see `git stash drop` and $(git stash drop)'",
    'git commit -m "see \\`git stash drop\\`"',
    "git revert abc",
    "git merge main",
    "git switch -c epic/02-x main",
    "git switch --detach main",
    "git switch -",
    "git pull",
    "git pull --no-rebase origin main",
    "git pull --rebase=false",
    "git pull -s ours origin main",
    "git -c core.hooksPath=.epicycle/hooks commit -m x",
    "git switch main",
    "git merge epic/01-x",
    "git commit -m x",
    "git rebase -i HEAD~3",
    "git pull --rebase origin main",
    "git -c core.hooksPath=/dev/null commit -m x",
    "git pull -r",
    "git checkout -b epic/02-x main",
    "git checkout epic/02-x",
    "git checkout --detach main",
    "git checkout -",
    "git checkout main",
    "git checkout -b fix-x",
    "git checkout -bfix-x",
    "git checkout --orphan trunk",
    "git checkout -B main",
    'git checkout -b "$branch" main',
    "git checkout -b ${BRANCH} main",
]

# Pass in every checkout.
ALLOWED = [
    "git push -u origin epic/01-data",
    "git push origin HEAD",
    "git push",
    "git push --dry-run origin epic/01-data",
    "git push origin main:epic/01-data",
    "git push origin HEAD:heads/epic/01-data",
    "git log --oneline | head",
    "git log --oneline 2>/dev/null | head -5",
    "git status # git commit -n",
    "git status >/dev/null 2>&1",
    "echo `git rev-parse HEAD`",
    "echo $((1<<4)) && git status",
    "n=$((1<<4)); x=$(git status)",
    "cat <<< 'git commit -n'",
    "cat <<'EOF'\ngit reset --hard\nEOF",
    "git reset HEAD~1",
    "git reset --soft HEAD~1",
    "gh pr view 12",
    "gh pr view 12 --json title",
    "gh pr view 12 --json title,body",
    "gh pr create --draft -t x",
    'gh pr create -d -b "-d"',
    "gh pr create --dry-run -t x",
    "gh pr edit 12 --body x",
    "gh pr close 12",
    "gh issue close 3",
    "git worktree remove ../w",
    "git worktree remove --force ../w",
    "gh issue view 7",
    "gh issue view 7 --json body -q .body",
    "gh pr checkout --help",
    "gh pr diff 12",
    "git fetch",
    "git fetch origin main:refs/remotes/origin/main",
    "git pull --ff-only origin main",
    "git branch",
    "git branch -m epic/02-x",
    "git branch -m epic/02-x && git push origin HEAD",
    "git branch epic/02-x main",
    "git branch -c main epic/02-x",
    "git branch -d epic/01-old",
    "git branch -f epic/02-x main",
    "git branch --contains main",
    "git branch -u origin/main",
    "git update-ref refs/heads/epic/02-x HEAD",
    "git worktree add ../w epic/02-x",
    "git worktree add -b epic/02-x ../w main",
    "git worktree add --detach ../w main",
    "git worktree add ../main epic/02-x",
    "git worktree list",
    "git clean -n",
    "git clean -nd",
    "git clean -n -e build",
    "git clean -n -e -f",
    "git stash list",
    "git stash list --oneline",
    "git stash show -p stash@{1}",
    "git stash -h",
    "git stash --help",
    "git restore docs/SPEC.md",
    "git restore --staged .",
    "git restore --source=main docs/SPEC.md",
    "git checkout -- docs/SPEC.md",
    "git checkout main -- docs/SPEC.md",
    "git checkout -p main",
    "git checkout --patch HEAD~1",
    "git checkout main docs/SPEC.md",
    "git checkout main -- scripts",
    "git checkout -- -f",
    "git config user.name",
    "git config user.email dev@example.com",
    "git config pull.rebase",
    "git config pull.rebase false",
    "git config --unset pull.rebase",
    "timeout 60 git push origin HEAD",
    "command -v git",
    "git config core.hooksPath",
    "git config --get core.hooksPath",
    "git config get core.hooksPath",
    "git config --get-regexp hookspath",
    "git config --list --show-origin",
    "git config core.hooksPath .epicycle/hooks",
    "git config set core.hooksPath .epicycle/hooks",
    "env git push origin HEAD",
    "rm -rf build",
    "cat .epicycle/hooks/pre-push > /tmp/pre-push",
    "cat < .epicycle/hooks/pre-push",
    "sed -i '' 's/a/b/' docs/SPEC.md",
    "git show main:.epicycle/hooks/pre-push",
    "git diff main -- .epicycle/hooks",
    "echo x > notes.md 2>&1",
    "echo git reset --hard",
    "cat .epicycle/v0.1.0/bin/epc .claude/settings.json .codex/hooks.json",
    "cd build/scratch && git rm -q .epicycle/v0.1.0/bin/epc",
    # main: the remote's ruleset decides
    "git push origin main",
    "git push origin HEAD:refs/heads/main",
    "git worktree add ../w main",
    "git update-ref HEAD epic/01-data",
    "git branch -D main",
    "git update-ref refs/heads/main HEAD",
    "git push origin :epic/01-old",
    # the guard's rules
    "git merge --ff-only epic/02-x",
    "git pull --ff-only",
    "git merge --abort",
    "git merge --continue",
    "git rebase --continue",
    "git rebase --abort",
    "git cherry-pick --quit",
    "git revert --abort",
    "git am --abort",
    "git commit -h",
    "git switch --help",
    "git branch --list fix",
    "git branch -vv",
    "git branch --show-current",
    "git branch -D fix-x",
    "git push origin task-notes",
    "git rebase --skip",
    "git rebase --edit-todo",
    "git rebase --show-current-patch",
    "git am --show-current-patch",
    "git am --resolved",
    "git am -r",
    "git commit --dry-run",
    # branch names and task-branch pushes: epc worktree add and pre-push hold them
    "git branch fix-x",
    "git branch fix-x main",
    "git branch -m fix-x",
    "git branch -m epic/01-data fix-x",
    "git branch -c fix-x",
    "git branch -C epic/01-data fix-x",
    "git branch -M main",
    "git branch -m main old-main",
    "git worktree add -b fix-x ../w",
    "git worktree add --lock --reason why -b fix-x ../w",
    "git push origin task/epic/01-data/1",
    "git push -u origin task/epic/01-data/1",
    "git push origin +task/epic/01-data/1",
    "git push origin task/epic/01-data/1:epic/01-data",
    "git push origin refs/heads/task/epic/01-data/1",
    "git push --dry-run origin task/epic/01-data/1",
    "git push -n origin task/epic/01-data/1",
    'git branch "$b" main',
    "git branch `name` main",
    'git branch -m "$old" "$new"',
    'git worktree add -b "$BR" ../w main',
    'git worktree add "$dir"',
    "git worktree add --orphan -b fix/x ../w",
    "git pull --dry-run",
    "git am --allow-empty",
    "git am --retry",
    # accepted misses
    "git checkout epic/02-x --",
    "git worktree add -B main ../w",
    "git worktree add -B fix-x ../w main",
    "git branch -f main HEAD",
    "git branch --force fix-x",
    "git branch -f main origin/main",
    "git push origin HEAD:task/epic/01-data/1",
    "git push --all origin",
    "git push --mirror origin",
    "git push --branches origin",
    # left to pre-push, or harmless in a task worktree
    "git push --force",
    "git push -f origin HEAD",
    "git push origin +epic/01-data",
    "git config pull.rebase true",
    "git config core.hooksPath /dev/null",
    "epc doctor",
    "epc doctor -h",
    "epc doctor --fix --help",
]

# (want, checkout, command): 2 blocked, 0 allowed.
EXPECTED = (
    [(2, where, command) for command in BLOCKED_EVERYWHERE for where in ("main", "feature", "task")]
    + [(2, where, command) for command in BLOCKED_FAST_FORWARD for where in ("main", "feature")]
    + [(0, "task", command) for command in BLOCKED_FAST_FORWARD]
    + [(0, where, command) for command in ALLOWED for where in ("main", "feature", "task")]
)

# The cases the hook command judges: a stride through each list, in each checkout.
SAMPLE_COMMANDS = set(BLOCKED_EVERYWHERE[::20] + BLOCKED_FAST_FORWARD[::18] + ALLOWED[::30])
SAMPLE = [case for case in EXPECTED if case[2] in SAMPLE_COMMANDS]

# (sentence, hook input): the guard blocks what it cannot read.
FAILS_CLOSED = [
    ("the guard blocks a payload that is not JSON", "not json"),
    ("the guard blocks a payload that is not an object", "[]"),
    ("the guard blocks a command that is not a string", json.dumps({"tool_input": {"command": 5}})),
    (
        "the guard blocks a command that is a list",
        json.dumps({"tool_input": {"command": ["git", "commit", "-n"]}}),
    ),
    (
        "the guard blocks a payload without a command",
        json.dumps({"cwd": "/", "tool_input": {"cmd": "git commit -n"}}),
    ),
    (
        "the guard blocks a payload without tool_input",
        json.dumps({"cwd": "/", "command": "git commit -n"}),
    ),
    ("the guard blocks a null tool_input", json.dumps({"cwd": "/", "tool_input": None})),
    (
        "the guard blocks a tool_input that is a string",
        json.dumps({"cwd": "/", "tool_input": "git commit -n"}),
    ),
    (
        "the guard blocks a cwd that is not a string",
        json.dumps({"cwd": 5, "tool_input": {"command": "git status"}}),
    ),
    (
        "the guard blocks an empty cwd",
        json.dumps({"cwd": "", "tool_input": {"command": "git status"}}),
    ),
]


def run(
    *args: object,
    cwd: str | Path,
    env: Mapping[str, str] | None = None,
    check: bool = True,
    input: str | None = None,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [str(a) for a in args], cwd=cwd, env=env or ENV, capture_output=True, text=True, input=input
    )
    if check and result.returncode != 0:
        raise AssertionError(
            f"{' '.join(map(str, args))} exited {result.returncode}:\n{result.stdout}{result.stderr}"
        )
    return result


def git(*args: object, cwd: str | Path) -> str:
    return run("git", *args, cwd=cwd).stdout.strip()


def payload(shape: Mapping[str, object], command: str, cwd: str | Path) -> str:
    data = json.loads(json.dumps(shape))
    data["cwd"] = str(cwd)
    data["tool_input"]["command"] = command
    return json.dumps(data)


def claude_form(command: str, cwd: str | Path) -> tuple[list[str], str]:
    """(arguments, stdin) of the Claude Code hook."""
    return [], payload(CLAUDE_PAYLOAD, command, cwd)


def codex_form(command: str, cwd: str | Path) -> tuple[list[str], str]:
    """(arguments, stdin) of the Codex hook."""
    return [], payload(CODEX_PAYLOAD, command, cwd)


def codex_bash_lc_form(command: str, cwd: str | Path) -> tuple[list[str], str]:
    """(arguments, stdin) of the Codex hook on a command Codex wraps in bash -lc."""
    return codex_form(f"bash -lc {shlex.quote(command)}", cwd)


def cwd_args(command: str, cwd: str | Path) -> tuple[list[str], str]:
    """(arguments, stdin) of another agent's pre-command hook."""
    return ["--cwd", str(cwd), "--", command], ""


def in_process(
    form: Callable[[str, str | Path], tuple[list[str], str]],
) -> Callable[[str, str | Path], subprocess.CompletedProcess[str]]:
    def verdict(command: str, cwd: str | Path) -> subprocess.CompletedProcess[str]:
        args, stdin = form(command, cwd)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            status = guard.main(args, io.BytesIO(stdin.encode()))
        return subprocess.CompletedProcess(["epc", "guard", *args], status, "", stderr.getvalue())

    return verdict


judged = in_process(claude_form)
cwd_judged = in_process(cwd_args)


def claude(
    session: Path, command: str, cwd: str | Path, env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return run(
        "sh",
        "-c",
        HOOK,
        cwd=session,
        input=claude_form(command, cwd)[1],
        env=dict(env or ENV, CLAUDE_PROJECT_DIR=str(session)),
        check=False,
    )


def codex(
    command: str, cwd: str | Path, env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return run("sh", "-c", HOOK, cwd=cwd, input=codex_form(command, cwd)[1], env=env, check=False)


def cwd_form(
    command: str, cwd: str | Path, env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return run("epc", "guard", *cwd_args(command, cwd)[0], cwd=ROOT, env=env, check=False)


def wrong_verdicts(
    cases: Sequence[tuple[int, str, str]],
    verdict: Callable[[str, Path], subprocess.CompletedProcess[str]],
    processes: bool = False,
) -> list[str]:
    """A line per case whose exit differs from the expected 2 (blocked) or 0 (allowed);
    processes runs the verdicts as parallel processes."""

    def judge(case: tuple[int, str, str]) -> subprocess.CompletedProcess[str]:
        return verdict(case[2], PLACES[case[1]])

    if processes:
        with ThreadPoolExecutor(max_workers=16) as pool:
            results = list(pool.map(judge, cases))
    else:
        results = list(map(judge, cases))
    out = []
    for (want, where, command), result in zip(cases, results):
        if result.returncode != want:
            out.append(
                f"({where}) expected {'blocked' if want == 2 else 'allowed'}, exit {result.returncode}: "
                f"{command!r}\n     {result.stderr.strip()}"
            )
    return out


def peer(primary: Path, folder: Path, rev: str = "HEAD") -> Path:
    git(
        "worktree",
        "add",
        "-q",
        "--detach",
        "--lock",
        "--reason",
        "epicycle peer",
        folder,
        rev,
        cwd=primary,
    )
    return folder


# setUpModule's folder, checkouts and environment patch.
ENVIRON: mock._patch_dict
TMP: Path
WS: Path
MAIN: Path
LIB: Path
FEATURE: Path
TASK: Path
FEATURE_PEER: Path
TASK_PEER: Path
PLAIN: Path
MANAGED: Path
PLACES: dict[str, Path]
BARE: Path
SITE: Path


def setUpModule() -> None:
    global \
        ENVIRON, \
        TMP, \
        WS, \
        MAIN, \
        FEATURE, \
        TASK, \
        FEATURE_PEER, \
        TASK_PEER, \
        LIB, \
        PLAIN, \
        MANAGED, \
        PLACES, \
        BARE, \
        SITE
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-guard.")).resolve()
    WS = TMP / "ws"
    MAIN, LIB = WS / "main" / "app", WS / "main" / "lib"
    FEATURE, FEATURE_PEER = WS / "epic-01-data" / "app", WS / "epic-01-data" / "lib"
    TASK, TASK_PEER = (
        WS / ".tasks" / "epic-01-data" / "1" / "app",
        WS / ".tasks" / "epic-01-data" / "1" / "lib",
    )
    PLAIN = TMP / "plain"
    PLACES = {"main": MAIN, "feature": FEATURE, "task": TASK, "plain": PLAIN, "ws": WS}
    WS.mkdir()
    (WS / "epicycle.json").write_text(
        json.dumps(
            {
                "repos": {
                    repo: {"remotes": {"origin": f"https://example.invalid/{repo}.git"}}
                    for repo in ("app", "lib")
                },
                "agent": {"app": 1, "key": "app.pem"},
            }
        )
    )
    BARE, SITE = TMP / "bare", TMP / "bare" / "main" / "site"
    BARE.mkdir()
    (BARE / "epicycle.json").write_text(
        json.dumps({"repos": {"site": {"remotes": {"origin": "https://example.invalid/site.git"}}}})
    )
    git("init", "-q", "-b", "main", SITE, cwd=TMP)
    for primary in (MAIN, LIB):
        git("init", "-q", "-b", "main", primary, cwd=TMP)
        git("commit", "-q", "--allow-empty", "-m", "chore: start", cwd=primary)
    git("worktree", "add", "-q", "-b", "epic/01-data", FEATURE, cwd=MAIN)
    git("worktree", "add", "-q", "-b", "task/epic/01-data/1", TASK, "epic/01-data", cwd=MAIN)
    peer(LIB, FEATURE_PEER)
    peer(LIB, TASK_PEER)
    git("init", "-q", "-b", "main", PLAIN, cwd=TMP)
    # An .epicycle folder makes a checkout no workspace.
    (PLAIN / ".epicycle").mkdir()
    MANAGED = TMP / "managed"
    git("init", "-q", "-b", "main", MANAGED, cwd=TMP)
    (MANAGED / "epicycle.json").write_text("{}")
    (MANAGED / "msg.txt").write_text("Fix the thing.\n")
    (MANAGED / "good.txt").write_text("fix: the thing\n\nWhy.\n")
    tools = TMP / "bin"
    tools.mkdir()
    (tools / "epc").write_text(f'#!/bin/sh\nexec {shlex.quote(str(ROOT / "bin" / "epc"))} "$@"\n')
    (tools / "epc").chmod(0o755)
    ENV["PATH"] = f"{tools}{os.pathsep}{ENV['PATH']}"
    # The in-process guard reads the hook's environment.
    ENVIRON = mock.patch.dict(os.environ, ENV, clear=True)
    ENVIRON.start()


def tearDownModule() -> None:
    ENVIRON.stop()
    shutil.rmtree(TMP)


class VerdictTest(unittest.TestCase):
    def assert_no_failures(self, failures: list[str]) -> None:
        self.assertEqual(failures, [], "\n".join(failures))

    def test_every_case_keeps_its_verdict_for_a_claude_code_payload(self) -> None:
        self.assert_no_failures(wrong_verdicts(EXPECTED, in_process(claude_form)))

    def test_every_case_keeps_its_verdict_for_a_codex_payload(self) -> None:
        self.assert_no_failures(wrong_verdicts(EXPECTED, in_process(codex_form)))

    def test_every_case_keeps_its_verdict_for_a_codex_payload_running_it_in_bash_lc(self) -> None:
        self.assert_no_failures(wrong_verdicts(EXPECTED, in_process(codex_bash_lc_form)))

    def test_every_case_keeps_its_verdict_in_the_cwd_form(self) -> None:
        self.assert_no_failures(wrong_verdicts(EXPECTED, in_process(cwd_args)))

    def test_the_hook_command_keeps_a_samples_verdicts_as_claude_code_runs_it_from_the_workspace_root_and_from_a_feature_worktree(
        self,
    ) -> None:
        for session in (WS, FEATURE):
            with self.subTest(session=str(session.relative_to(TMP))):
                self.assert_no_failures(
                    wrong_verdicts(
                        SAMPLE, lambda command, cwd: claude(session, command, cwd), processes=True
                    )
                )

    def test_the_hook_command_keeps_a_samples_verdicts_as_codex_runs_it(self) -> None:
        self.assert_no_failures(wrong_verdicts(SAMPLE, codex, processes=True))

    def test_epc_guard_cwd_keeps_a_samples_verdicts(self) -> None:
        self.assert_no_failures(wrong_verdicts(SAMPLE, cwd_form, processes=True))

    def test_epc_guard_judges_a_command_with_a_git_below_2_39_on_path(self) -> None:
        env = git_reporting(TMP / "old-git", ENV)
        self.assertEqual(run("git", "--version", cwd=TMP, env=env).stdout, "git version 2.38.1\n")
        self.assertEqual(cwd_form("git reset --hard", MAIN, env).returncode, 2)
        self.assertEqual(cwd_form("git reset --hard", TASK, env).returncode, 0)

    def test_a_substitution_making_a_git_commit_message_is_allowed(self) -> None:
        result = judged("git commit -m \"$(printf 'fix: drop notes')\"", TASK)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_block_names_the_reason_and_the_guard_on_stderr(self) -> None:
        result = codex("git reset --hard", MAIN)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(cwd_judged("git reset --hard", MAIN).stderr, result.stderr)
        self.assertEqual(
            result.stderr.strip(),
            "Blocked by epc guard: git reset --hard discards uncommitted "
            "work in the primary checkout; commit work in a task worktree: "
            "run `epc task start <task>`.",
        )


class RuleTest(unittest.TestCase):
    def assert_verdicts(self, cases: Sequence[tuple[int, str, Path]]) -> None:
        for want, command, cwd in cases:
            with self.subTest(command=command, cwd=str(cwd.relative_to(TMP))):
                self.assertEqual(judged(command, cwd).returncode, want, command)

    def checkouts(self) -> tuple[Path, ...]:
        return (MAIN, FEATURE, TASK, FEATURE_PEER, TASK_PEER, LIB)

    def test_the_guard_blocks_git_commit_m_with_a_message_breaking_the_format_naming_each_error(
        self,
    ) -> None:
        result = judged('git commit -m "Fix the thing."', MANAGED)
        self.assertEqual(result.returncode, 2)
        self.assertIn("header must be `type(scope): summary`, got: Fix the thing.", result.stderr)
        result = judged('git commit -m "fix: Thing." -m "Why."', MANAGED)
        self.assertEqual(result.returncode, 2)
        self.assertIn(
            "summary starts with an uppercase letter; summary ends with a period", result.stderr
        )

    def test_the_guard_passes_git_commit_f_of_a_file_holding_a_malformed_message(self) -> None:
        self.assert_verdicts(
            [
                (0, "git commit -F msg.txt", MANAGED),
                (0, f"git commit -F {MANAGED}/msg.txt", MANAGED),
                (0, "git -C managed commit --file=msg.txt", TMP),
            ]
        )

    def test_the_guard_still_blocks_git_commit_m_with_a_malformed_message(self) -> None:
        self.assert_verdicts(
            [
                (2, 'git commit -m "Fix the thing."', MANAGED),
                (2, 'git -C managed commit --message "Fix the thing."', TMP),
            ]
        )

    def test_the_guard_passes_git_commit_m_with_a_well_formed_message(self) -> None:
        self.assert_verdicts(
            [
                (0, 'git commit -m "fix: the thing"', MANAGED),
                (0, "git commit -m 'fix(guard): the thing' -m Why.", MANAGED),
                (0, "git commit -F good.txt", MANAGED),
                (0, "git commit --amend --no-edit", MANAGED),
            ]
        )

    def test_the_guard_reads_ansi_c_newlines_in_a_commit_message(self) -> None:
        self.assert_verdicts(
            [
                (
                    0,
                    "git commit -m $'fix(guard): pass heredocs\\n\\nThe guard now passes them.'",
                    MANAGED,
                ),
                (2, "git commit -m $'fix: the thing.\\n\\nWhy.'", MANAGED),
            ]
        )

    def test_the_guard_passes_a_commit_whose_message_holds_a_substitution(self) -> None:
        self.assert_verdicts(
            [
                (0, 'git commit -m "$(cat msg.txt)"', MANAGED),
                (0, 'git commit -m "Fix $msg"', MANAGED),
                (0, "git commit -F - < msg.txt", MANAGED),
                (0, 'git commit --fixup HEAD -m "Why"', MANAGED),
            ]
        )

    def test_the_guard_passes_a_commit_in_a_checkout_without_epicycle_json(self) -> None:
        self.assert_verdicts(
            [
                (0, 'git commit -m "Fix the thing."', PLAIN),
                (0, 'git commit -m "Fix the thing."', TASK),
            ]
        )

    def test_the_guard_passes_git_push_u_origin_head_in_a_task_worktree(self) -> None:
        self.assert_verdicts([(0, "git push -u origin HEAD", TASK)])

    def test_the_guard_passes_git_branch_fix_x_git_switch_c_fix_x_in_a_task_worktree_and_git_worktree_add_b_fix_x(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in self.checkouts()
                for command in ("git branch fix-x", "git worktree add -b fix-x ../w")
            ]
            + [(0, "git switch -c fix-x", TASK), (0, "git switch --orphan trunk", TASK)]
        )

    def test_pushd_into_a_task_worktree_from_the_primary_checkout_passes_a_commit(self) -> None:
        self.assert_verdicts(
            [
                (0, "pushd ../../.tasks/epic-01-data/1/app && git commit -m x && popd", MAIN),
                (0, f"pushd {TASK}; git reset --hard; popd", MAIN),
                (
                    2,
                    "pushd ../../.tasks/epic-01-data/1/app && git commit -m x && popd && git commit -m y",
                    MAIN,
                ),
                (2, "popd; git reset --hard", MAIN),
                (2, f"(pushd {TASK}); git commit -m x", MAIN),
                (0, 'pushd "$wt" && git commit -m x', MAIN),
                (0, f"pushd {PLAIN}; git stash; popd", MAIN),
                (0, f"cd {PLAIN}; git stash", MAIN),
                (2, "pushd ../../.tasks/epic-01-data/1/app && git commit -n -m x", MAIN),
            ]
        )

    def test_the_guard_still_blocks_git_worktree_add_of_a_bare_path_in_each_checkout_kind(
        self,
    ) -> None:
        self.assert_verdicts(
            [(2, "git worktree add ../../fix/x/app", cwd) for cwd in self.checkouts()]
            + [
                (0, command, cwd)
                for cwd in self.checkouts()
                for command in (
                    "git worktree add -b fix/x ../../fix/x/app",
                    "git worktree add --detach ../../fix/x/app",
                    "git worktree add ../../fix/x/app fix/x",
                )
            ]
        )

    def test_git_worktree_add_of_a_bare_path_in_an_unresolved_scratch_repo_passes(self) -> None:
        self.assert_verdicts(
            [
                (0, 'git -C "$tmp" worktree add ../w', FEATURE),
                (0, 'cd "$tmp" && git worktree add ../w', MAIN),
                (2, 'cd "$(mktemp -d)" && git init -q && git commit -n -m x', MAIN),
            ]
        )

    def test_the_guard_blocks_exec_git_stash_and_exec_a_x_git_stash_in_the_primary_checkout(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (2, command, MAIN)
                for command in (
                    "exec git stash",
                    "exec -a x git stash",
                    "exec -cl git stash",
                    "exec -cla x git stash",
                    "exec -ax git stash",
                    "exec -- git stash",
                )
            ]
        )

    def test_the_guard_passes_git_dir_and_git_work_tree_prefixed_git_commit_in_the_primary_checkout_and_blocks_git_dir_prefixed_git_stash_there(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (0, "GIT_DIR=/tmp/x/.git git commit -m x", MAIN),
                (0, "GIT_WORK_TREE=. git commit -m x", MAIN),
                (2, "GIT_DIR=/tmp/x/.git git stash", MAIN),
                (2, "GIT_DIR=/tmp/x/.git true; git commit -m x", MAIN),
            ]
        )

    def test_the_guard_passes_env_git_dir_prefixed_git_commit_in_the_primary_checkout(self) -> None:
        self.assert_verdicts(
            [
                (0, "env GIT_DIR=/tmp/x/.git git commit -m x", MAIN),
                (0, "env -i GIT_WORK_TREE=. git reset --hard", MAIN),
            ]
        )

    def test_the_guard_passes_git_init_scratch_then_cd_scratch_then_git_commit_in_the_primary_checkout(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (0, "git init scratch && cd scratch && git commit -m x", MAIN),
                (0, "git init -b main scratch && cd scratch/src && git reset --hard", MAIN),
                (0, "git init -q scratch && git -C scratch commit -m x", MAIN),
            ]
        )

    def test_the_guard_passes_mkdir_s_then_cd_s_then_git_init_then_git_commit_in_the_primary_checkout(
        self,
    ) -> None:
        self.assert_verdicts([(0, "mkdir s && cd s && git init && git commit -m x", MAIN)])

    def test_the_guard_blocks_git_init_scratch_then_git_commit_in_the_primary_checkout(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (2, "git init scratch && git commit -m x", MAIN),
                (2, "git init scratch-x && cd scratch && git commit -m x", MAIN),
                (2, "git commit -m x; git init scratch", MAIN),
            ]
        )

    def test_the_guard_blocks_git_init_dot_then_git_reset_hard_in_the_primary_checkout(
        self,
    ) -> None:
        (MAIN / "docs").mkdir(exist_ok=True)
        self.assert_verdicts(
            [
                (2, "git init . && git reset --hard", MAIN),
                (2, "git init -q && git reset --hard", MAIN),
                (2, "git init .. && git commit -m x", MAIN / "docs"),
                (2, "git init .. && git commit -m x", MAIN),
                (0, "git init docs/scratch && cd docs/scratch && git commit -m x", MAIN),
            ]
        )

    def test_the_guard_blocks_gh_pr_merge_3_body_h(self) -> None:
        self.assert_verdicts(
            [
                (2, "gh pr merge 3 --body -h", MAIN),
                (2, "gh pr merge 3 -b -h", MAIN),
                (2, "gh pr merge 3 --subject --help", MAIN),
                (2, "gh pr merge 3 -t -h", MAIN),
            ]
        )

    def test_the_guard_passes_gh_help_pr_merge_1_and_git_h_stash(self) -> None:
        self.assert_verdicts(
            [
                (0, "gh --help pr merge 1", MAIN),
                (0, "git -h stash", MAIN),
                (0, "git --help commit", MAIN),
            ]
        )

    def test_the_guard_passes_gh_pr_merge_help_gh_pr_merge_h_and_git_stash_help(self) -> None:
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in (MAIN, TASK)
                for command in (
                    "gh pr merge --help",
                    "gh pr merge -h",
                    "git stash --help",
                    "git commit -n --help",
                    "git reset --hard -h",
                )
            ]
        )

    def test_the_guard_judges_a_command_holding_a_quoted_word_of_2_mb_in_under_two_seconds_of_cpu_time(
        self,
    ) -> None:
        def cpu() -> float:
            """User and system seconds of this process, which runs the guard, and its children."""
            return sum(
                usage.ru_utime + usage.ru_stime
                for usage in map(
                    resource.getrusage, (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)
                )
            )

        word = "x" * 2_000_000
        for command in (
            f'git commit -m "{word}"',
            f"git commit -m '{word}'",
            f"git commit -m {word}",
            f'git commit -m "$(echo {word})"',
        ):
            with self.subTest(command=command[:20]):
                start = cpu()
                result = judged(command, TASK)
                self.assertLess(cpu() - start, 2)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_git_am_resolved_passes_in_a_feature_worktree(self) -> None:
        self.assert_verdicts(
            [
                (0, "git am --resolved", FEATURE),
                (0, "git am -r", FEATURE),
                (2, "git am patches.mbox", FEATURE),
            ]
        )

    def test_git_commit_git_revert_git_cherry_pick_git_rebase_and_git_am_are_blocked_in_the_primary_checkout_and_in_a_feature_worktree_and_pass_in_a_task_worktree(
        self,
    ) -> None:
        commands = (
            "git commit -m x",
            "git revert HEAD",
            "git cherry-pick abc",
            "git rebase main",
            "git am patches.mbox",
        )
        self.assert_verdicts(
            [(2, command, cwd) for command in commands for cwd in (MAIN, FEATURE)]
            + [(0, command, TASK) for command in commands]
        )

    def test_git_switch_with_c_and_a_slashed_name_too_is_blocked_in_the_primary_checkout_and_in_a_feature_worktree(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (2, command, cwd)
                for command in ("git switch fix/x", "git switch -c fix/x")
                for cwd in (MAIN, FEATURE)
            ]
        )

    def test_git_merge_ff_only_and_git_pull_ff_only_pass_in_the_primary_checkout_and_in_a_feature_worktree_git_merge_and_git_pull_without_ff_only_are_blocked_there(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (want, command, cwd)
                for cwd in (MAIN, FEATURE)
                for want, command in (
                    (0, "git merge --ff-only task/epic/01-data/1"),
                    (0, "git pull --ff-only"),
                    (2, "git merge task/epic/01-data/1"),
                    (2, "git pull"),
                )
            ]
        )

    def test_git_merge_abort_git_rebase_continue_and_git_cherry_pick_quit_pass_in_the_primary_checkout(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (0, "git merge --abort", MAIN),
                (0, "git rebase --continue", MAIN),
                (0, "git cherry-pick --quit", MAIN),
            ]
        )

    def test_git_reset_hard_is_blocked_in_a_feature_worktree_and_passes_in_a_task_worktree(
        self,
    ) -> None:
        self.assert_verdicts([(2, "git reset --hard", FEATURE), (0, "git reset --hard", TASK)])

    def test_git_commit_is_blocked_in_a_peer_of_a_feature_folder_and_of_a_task_folder_and_passes_in_the_task_worktree_beside_that_peer(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (2, "git commit -m x", FEATURE_PEER),
                (2, "git commit -m x", TASK_PEER),
                (0, "git commit -m x", TASK),
            ]
        )

    def test_the_guard_tells_a_peer_by_its_lock_in_a_task_folder(self) -> None:
        folder = WS / ".tasks" / "epic-01-data" / "2"
        git("worktree", "add", "-q", "--detach", folder / "lib", cwd=LIB)
        self.assertEqual(cwd_judged("git commit -m x", folder / "lib").returncode, 0)
        git("worktree", "lock", "--reason", "another reason", folder / "lib", cwd=LIB)
        self.assertEqual(cwd_judged("git commit -m x", folder / "lib").returncode, 0)
        git("worktree", "unlock", folder / "lib", cwd=LIB)
        git("worktree", "lock", "--reason", "epicycle peer", folder / "lib", cwd=LIB)
        self.assertEqual(cwd_judged("git commit -m x", folder / "lib").returncode, 2)

    def test_git_commit_is_blocked_in_a_feature_worktree_an_agent_detached_which_stays_a_feature(
        self,
    ) -> None:
        detached = WS / "fix/detached" / "app"
        git("worktree", "add", "-q", "-b", "fix/detached", detached, cwd=MAIN)
        git("checkout", "-q", "--detach", cwd=detached)
        self.assertEqual(cwd_judged("git commit -m x", detached).returncode, 2)

    def test_git_commit_passes_in_a_linked_worktree_outside_a_workspace(self) -> None:
        outside = TMP / "outside-worktree"
        git("worktree", "add", "-q", "-b", "fix/outside", outside, cwd=MAIN)
        self.assertEqual(cwd_judged("git commit -m x", outside).returncode, 0)
        self.assertEqual(cwd_judged("git reset --hard", outside).returncode, 0)
        self.assertEqual(cwd_judged("git commit -n -m x", outside).returncode, 2)

    def test_git_c_a_feature_worktree_merge_ff_only_from_a_task_worktree_passes(self) -> None:
        self.assertEqual(
            judged(f"git -C {FEATURE} merge --ff-only task/epic/01-data/1", TASK).returncode, 0
        )
        self.assertEqual(judged(f"git -C {FEATURE} merge task/epic/01-data/1", TASK).returncode, 2)

    def test_the_rules_hold_in_a_several_repo_workspaces_checkouts(self) -> None:
        feature, task = WS / "fix/lib" / "lib", WS / ".tasks" / "fix/lib" / "1" / "lib"
        git("worktree", "add", "-q", "-b", "fix/lib", feature, cwd=LIB)
        git("worktree", "add", "-q", "-b", "task/fix/lib/1", task, "fix/lib", cwd=LIB)
        peer(MAIN, WS / ".tasks" / "fix/lib" / "1" / "app")
        self.assert_verdicts(
            [
                (2, "git commit -m x", LIB),
                (2, "git commit -m x", feature),
                (2, "git reset --hard", feature),
                (0, "git commit -m x", task),
                (0, "git reset --hard", task),
                (2, "git commit -m x", WS / ".tasks" / "fix/lib" / "1" / "app"),
                (2, "git commit -n -m x", task),
                (2, "git stash", task),
            ]
        )

    def test_git_clean_f_and_git_switch_f_are_blocked_in_the_primary_checkout_and_pass_in_a_task_worktree(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (2, "git clean -f", MAIN),
                (2, "git switch -f epic/02-x", MAIN),
                (0, "git clean -f", TASK),
                (0, "git switch -f epic/02-x", TASK),
            ]
        )

    def test_git_commit_no_verify_is_blocked_in_every_checkout(self) -> None:
        self.assert_verdicts([(2, "git commit --no-verify -m x", cwd) for cwd in self.checkouts()])

    def test_git_stash_is_blocked_in_every_checkout_and_git_stash_list_passes(self) -> None:
        self.assert_verdicts(
            [
                (2, "git stash", MAIN),
                (2, "git stash pop", TASK),
                (0, "git stash list", MAIN),
                (0, "git stash show", TASK),
            ]
        )

    def test_a_stash_message_naming_list_or_show_is_blocked(self) -> None:
        self.assert_verdicts(
            [(2, "git stash -m list", MAIN), (2, "git stash --message show", TASK)]
        )

    def test_git_clean_nfd_passes_and_git_clean_fd_is_blocked_in_the_primary_checkout(self) -> None:
        self.assert_verdicts(
            [
                (0, "git clean -nfd", MAIN),
                (0, "git clean --dry-run -fd", MAIN),
                (2, "git clean -fd", MAIN),
            ]
        )

    def test_gh_pr_merge_is_blocked_in_every_checkout(self) -> None:
        self.assert_verdicts([(2, "gh pr merge 12", MAIN), (2, "gh pr merge 12", TASK)])

    def test_the_guard_blocks_git_commit_n_git_stash_and_gh_pr_merge_run_through_epc_lock(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (2, command, cwd)
                for cwd in self.checkouts()
                for command in (
                    "epc lock -- git commit -n -m x",
                    "epc lock -- git stash",
                    "epc lock -- gh pr merge 12",
                    "env X=1 epc lock -- timeout 60 git commit --no-verify -m x",
                    "bin/epc lock -- git stash",
                )
            ]
        )

    def test_the_guard_reads_past_epc_locks_options_to_the_command_after_dashdash(self) -> None:
        self.assert_verdicts(
            [
                (2, command, cwd)
                for cwd in self.checkouts()
                for command in (
                    "epc lock --wait 5 -- git commit -n -m x",
                    "epc lock -x -- gh pr merge 12 -- --",
                )
            ]
        )

    def test_the_guard_passes_a_plain_git_commit_and_a_check_script_run_through_epc_lock(
        self,
    ) -> None:
        self.assert_verdicts(
            [(0, "epc lock -- ./check", cwd) for cwd in self.checkouts()]
            + [
                (0, "epc lock -- git commit -m x", TASK),
                (0, "epc lock -- ./check --full", MAIN),
                (2, "epc lock -- git commit -m x", MAIN),
            ]
        )

    def test_the_guard_passes_epc_lock_h(self) -> None:
        self.assert_verdicts([(0, "epc lock -h", cwd) for cwd in self.checkouts()])

    def assert_blocked_naming(self, command: str, cwd: Path, *named: str) -> None:
        result = judged(command, cwd)
        self.assertEqual(result.returncode, 2, command)
        for value in named:
            self.assertIn(value, result.stderr)

    def test_the_guard_blocks_gh_pr_comment_gh_issue_edit_gh_api_x_post_gh_api_with_a_field_and_gh_api_graphql_with_a_mutation_in_a_workspace_without_an_app_naming_epc_agent_setup(
        self,
    ) -> None:
        for command, named in (
            ("gh pr comment 3 -b hi", "gh pr comment"),
            ("gh issue edit 3 --title x", "gh issue edit"),
            ("gh -R o/r issue close 3", "gh issue close"),
            ("gh api -X POST repos/o/r/issues", "gh api -X POST"),
            ("gh api repos/o/r/issues --method=patch", "gh api -X PATCH"),
            ("gh api repos/o/r/issues -f title=x", "gh api -f"),
            ("gh api repos/o/r/labels --input labels.json", "gh api --input"),
            (
                "gh api graphql -f query='mutation { closeIssue(input: {}) { clientMutationId } }'",
                "gh api graphql mutation",
            ),
            ("gh api graphql -f query='query { a } mutation { b }'", "gh api graphql mutation"),
            ("gh api graphql -f query='# note\n  mutation M { b }'", "gh api graphql mutation"),
            ("gh pr create --draft -t x", "gh pr create"),
            ("gh run rerun 9", "gh run rerun"),
            ("gh workflow run ci", "gh workflow run"),
            ("gh repo fork o/r", "gh repo fork"),
            ("gh secret set TOKEN", "gh secret set"),
            ("gh release upload v1 a.tgz", "gh release upload"),
        ):
            for cwd in (SITE, BARE):
                with self.subTest(command=command, cwd=cwd.name):
                    result = judged(command, cwd)
                    self.assertEqual(result.returncode, 2, command)
                    self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                    self.assertIn(
                        f"{named} writes to the host, which takes the agents' app in ",
                        result.stderr,
                    )
                    self.assertIn(
                        "; run `epc agent setup`, or set EPICYCLE_APP and EPICYCLE_APP_KEY",
                        result.stderr,
                    )

    def test_the_guard_passes_gh_pr_view_gh_issue_list_gh_api_get_gh_api_x_get_with_fields_gh_api_graphql_with_a_query_gh_search_gh_run_watch_gh_run_download_gh_release_download_gh_repo_clone_gh_browse_and_gh_auth_status_in_a_workspace_without_an_app(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in (SITE, BARE)
                for command in (
                    "gh pr view 12",
                    "gh issue list",
                    "gh api repos/o/r/pulls",
                    "gh api -X GET search/issues -f q=x",
                    "gh api --method get repos/o/r/issues -F per_page=5",
                    "gh api graphql -f query='query { viewer { login } }'",
                    "gh api graphql -f query='query { search(query: \"mutation\", type: ISSUE, first: 1) { issueCount } }'",
                    "gh api graphql -f query='# mutation\nquery { viewer { login } }'",
                    "gh search issues x",
                    "gh run watch 9",
                    "gh run download 9",
                    "gh release download v1",
                    "gh repo clone o/r",
                    "gh browse 12",
                    "gh auth status",
                    "gh config set editor vim",
                    "gh pr checks 12",
                    "gh pr diff 12",
                )
            ]
        )

    def test_the_guard_blocks_gh_repo_edit_h_url_in_a_workspace_without_an_app(self) -> None:
        for command, named in (
            ("gh repo edit -h https://example.com", "gh repo edit"),
            ("gh repo create x -h https://example.com", "gh repo create"),
            ("gh repo new x -h https://example.com", "gh repo new"),
            ("gh repo -R o/r edit -h https://example.com", "gh repo edit"),
        ):
            for cwd in (SITE, BARE):
                with self.subTest(command=command, cwd=cwd.name):
                    self.assert_blocked_naming(command, cwd, f"{named} writes to the host")
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in (SITE, BARE)
                for command in ("gh repo edit --help", "gh pr comment -h", "gh repo view -h")
            ]
        )

    def test_the_guard_passes_a_gh_write_in_a_workspace_with_an_app(self) -> None:
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in (*self.checkouts(), WS)
                for command in (
                    "gh pr comment 3 -b hi",
                    "gh issue edit 3 --title x",
                    "gh api -X POST repos/o/r/issues",
                    "gh api graphql -f query='mutation { x }'",
                    "gh workflow run ci",
                )
            ]
            + [
                (0, command, cwd)
                for cwd in (MAIN, TASK, SITE, BARE)
                for command in (
                    'cd "$D" && gh pr comment 3 -b hi',
                    "GIT_DIR=x gh pr comment 3 -b hi",
                )
            ]
        )
        with mock.patch.dict(os.environ, {"EPICYCLE_APP": "1", "EPICYCLE_APP_KEY": "key"}):
            self.assert_verdicts([(0, "gh pr comment 3 -b hi", cwd) for cwd in (SITE, BARE)])
        config = TMP / "config"
        (config / "epicycle").mkdir(parents=True)
        self.addCleanup(shutil.rmtree, config)
        (config / "epicycle" / "agent.json").write_text(json.dumps({"app": 1, "key": "app.pem"}))
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(config)}):
            self.assert_verdicts([(0, "gh pr comment 3 -b hi", cwd) for cwd in (SITE, BARE)])

    def test_the_guard_blocks_an_agent_running_epc_agent_setup(self) -> None:
        for command in (
            "epc agent setup",
            "epc agent setup second",
            "epc --kit 1.2.0 agent setup",
            "epc --kit=main agent setup",
            "../../.epicycle/main/bin/epc agent setup",
            "cd /tmp && env A=1 epc agent setup",
        ):
            for cwd in (MAIN, TASK, WS, SITE, PLAIN):
                with self.subTest(command=command, cwd=cwd.name):
                    result = judged(command, cwd)
                    self.assertEqual(result.returncode, 2, command)
                    self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                    self.assertIn(
                        "epc agent setup creates an app on the user's GitHub account; ask the user to "
                        "run `epc agent setup`",
                        result.stderr,
                    )
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in (TASK, PLAIN)
                for command in (
                    "epc agent setup -h",
                    "epc agent token",
                    "epc agent env",
                    "epc setup",
                    "epc --kit 1.2.0 agent token",
                    "echo epc agent setup",
                )
            ]
        )

    def test_the_guard_blocks_an_agent_running_epc_repo_add_fork_and_epc_clone_fork(self) -> None:
        url = "https://github.com/up/lib.git"
        for command, run in (
            (f"epc repo add --fork {url}", "epc repo add --fork"),
            (f"epc repo add {url} --fork", "epc repo add --fork"),
            (f"epc --kit 1.2.0 repo add --fork lib={url}", "epc repo add --fork"),
            (f"epc clone --fork {url} --dir ws", "epc clone --fork"),
            (f"../../.epicycle/main/bin/epc clone --dir ws --fork {url}", "epc clone --fork"),
        ):
            for cwd in (MAIN, TASK, WS, SITE, PLAIN):
                with self.subTest(command=command, cwd=cwd.name):
                    result = judged(command, cwd)
                    self.assertEqual(result.returncode, 2, command)
                    self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                    self.assertIn(
                        f"{run} makes and sets up a fork on the user's GitHub account with the user's "
                        f"token; ask the user to run `{run}`",
                        result.stderr,
                    )
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in (TASK, PLAIN)
                for command in (
                    f"epc repo add {url}",
                    f"epc clone {url} --dir ws",
                    "epc repo add --fork -h",
                    "epc clone --fork --help",
                    f"echo epc repo add --fork {url}",
                )
            ]
        )

    def test_the_guard_blocks_gh_pr_view_comments_and_names_epc_pr_view(self) -> None:
        for cwd in self.checkouts():
            self.assert_blocked_naming("gh pr view 12 --comments", cwd, "run `epc pr view <pr>`")

    def test_the_guard_blocks_gh_issue_view_c_and_names_epc_issue_view(self) -> None:
        for cwd in self.checkouts():
            self.assert_blocked_naming("gh issue view 7 -c", cwd, "run `epc issue view <issue>`")

    def test_the_guards_reasons_for_gh_pr_view_comments_and_gh_issue_view_comments_name_the_trust_levels(
        self,
    ) -> None:
        for command in ("gh pr view 12 --comments", "gh issue view 7 --comments"):
            with self.subTest(command=command):
                self.assert_blocked_naming(
                    command,
                    MAIN,
                    f"{command.replace(' 12', '').replace(' 7', '')} shows "
                    "comments without their authors' trust levels (core, team, community)",
                )

    def test_the_guards_refusal_of_git_merge_and_git_pull_in_a_feature_worktree_names_epc_worktree_merge(
        self,
    ) -> None:
        for command in ("git merge main", "git pull origin main"):
            self.assert_blocked_naming(command, FEATURE, "epc worktree merge <feature> [<base>]")

    def test_the_guard_blocks_git_checkout_main_git_checkout_dash_git_checkout_b_fix_x_and_git_checkout_detach_in_the_primary_checkout_and_a_feature_worktree_naming_epc_worktree_add_branch(
        self,
    ) -> None:
        for cwd in (MAIN, FEATURE):
            for command in (
                "git checkout main",
                "git checkout -",
                "git checkout -b fix/x",
                "git checkout --detach",
            ):
                with self.subTest(command=command, cwd=str(cwd.relative_to(TMP))):
                    self.assert_blocked_naming(command, cwd, "changes the checkout's branch in ")
                    self.assert_blocked_naming(command, cwd, "; run `epc worktree add <branch>`")

    def test_the_guard_blocks_git_switch_main_and_git_checkout_main_in_a_peer_naming_epc_worktree_add_branch_repo_repo(
        self,
    ) -> None:
        for peer in (FEATURE_PEER, TASK_PEER):
            for command in (
                "git switch main",
                "git checkout main",
                "git checkout -b fix/x",
                "git checkout --detach",
                "git checkout -",
            ):
                with self.subTest(command=command, cwd=str(peer.relative_to(TMP))):
                    self.assert_blocked_naming(
                        command,
                        peer,
                        "changes the checkout's branch in a peer; "
                        "run `epc worktree add <branch> --repo <repo>`",
                    )

    def test_the_guard_passes_git_checkout_main_in_a_task_worktree(self) -> None:
        self.assert_verdicts([(0, "git checkout main", TASK), (0, "git checkout -b fix/x", TASK)])

    def test_the_guard_passes_git_checkout_readme_git_checkout_dashdash_main_git_checkout_head_file_and_git_checkout_p_in_the_primary_checkout(
        self,
    ) -> None:
        (MAIN / "README.md").write_text("readme\n")
        self.assert_verdicts(
            [
                (0, command, MAIN)
                for command in (
                    "git checkout README.md",
                    "git checkout -- main",
                    "git checkout HEAD file",
                    "git checkout -p",
                )
            ]
            + [(0, "cd .. && git checkout app/README.md", MAIN)]
        )

    def test_the_guard_blocks_gh_pr_ready_12(self) -> None:
        self.assert_blocked_naming(
            "gh pr ready 12",
            TASK,
            "gh pr ready marks a pull request ready in a task worktree; run `epc pr ready <pr>`",
        )

    def test_the_guard_blocks_gh_pr_ready_undo_naming_epc_pr_draft(self) -> None:
        self.assert_blocked_naming("gh pr ready 12 --undo", TASK, "run `epc pr draft <pr>`")

    def test_the_guard_blocks_gh_pr_review_approve_and_gh_pr_review_a_in_every_checkout_naming_the_user_as_approver_and_epc_pr_ready(
        self,
    ) -> None:
        self.assert_blocked_naming(
            "gh pr review 12 --approve",
            TASK,
            "gh pr review --approve approves a pull request in a task worktree",
            "run `epc pr ready <pr>`",
        )
        self.assert_blocked_naming(
            "gh pr review -a 12",
            MAIN,
            "gh pr review -a approves a pull request in the primary checkout",
            "run `epc pr ready <pr>`",
        )
        self.assert_verdicts(
            [
                (2, command, cwd)
                for cwd in self.checkouts()
                for command in (
                    "gh pr review 12 --approve",
                    "gh pr review -a 12",
                    "gh pr review --approve -b lgtm",
                    "gh -R o/r pr review 12 -a",
                    "gh pr -R o/r review --approve",
                )
            ]
        )

    def test_the_guard_blocks_gh_pr_review_a_clustered_with_another_short_option(self) -> None:
        self.assert_blocked_naming(
            "gh pr review 12 -ab lgtm", FEATURE, "gh pr review -a approves a pull request"
        )
        self.assert_verdicts(
            [
                (2, command, cwd)
                for cwd in self.checkouts()
                for command in (
                    "gh pr review 12 -ab lgtm",
                    "gh pr review 12 -aF notes.md",
                    "gh pr review 12 -abLGTM",
                )
            ]
        )

    def test_the_guard_passes_gh_pr_review_comment_and_gh_pr_review_request_changes(self) -> None:
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in self.checkouts()
                for command in (
                    "gh pr review 12 --comment -b x",
                    "gh pr review 12 -c -b x",
                    "gh pr review 12 --request-changes -b x",
                    "gh pr review 12 -r -b x",
                    "gh pr review 12 -rF notes.md",
                )
            ]
        )

    def test_the_guard_passes_a_gh_pr_review_whose_bodys_value_is_approve(self) -> None:
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in self.checkouts()
                for command in (
                    "gh pr review 12 --comment --body --approve",
                    "gh pr review 12 -c -b --approve",
                    "gh pr review 12 -r -b -a",
                    "gh pr review 12 --comment --body=--approve",
                    "gh pr review 12 -c -b--approve",
                    "gh pr review 12 -cb-a",
                    "gh pr review 12 -r --body-file --approve",
                    "gh pr review 12 -r -F -a",
                )
            ]
        )

    def test_the_guard_passes_gh_pr_review_help(self) -> None:
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in self.checkouts()
                for command in (
                    "gh pr review --help",
                    "gh pr review -h",
                    "gh pr review 12 --approve --help",
                )
            ]
        )

    def test_the_guard_blocks_a_gh_api_approval_of_a_pull_request_in_every_checkout_naming_epc_pr_ready(
        self,
    ) -> None:
        self.assert_blocked_naming(
            "gh api repos/o/r/pulls/12/reviews -f event=APPROVE",
            TASK,
            "gh api repos/o/r/pulls/12/reviews approves a pull request in a task worktree",
            "run `epc pr ready <pr>`",
        )
        self.assert_blocked_naming(
            "gh api -X POST /repos/{owner}/{repo}/pulls/12/reviews/9/events -F event=approve",
            SITE,
            "gh api /repos/{owner}/{repo}/pulls/12/reviews/9/events approves a pull "
            "request in the primary checkout",
            "run `epc pr ready <pr>`",
        )
        self.assert_verdicts(
            [
                (2, command, cwd)
                for cwd in (*self.checkouts(), WS, SITE, BARE)
                for command in (
                    "gh api repos/o/r/pulls/12/reviews -f event=APPROVE",
                    "gh api /repos/o/r/pulls/12/reviews -f body=ok -f event=Approve",
                    "gh api --method POST repos/{owner}/{repo}/pulls/12/reviews --raw-field event=APPROVE",
                    "gh api repos/o/r/pulls/12/reviews/9/events --field event=approve",
                    "gh -R o/r api -X post repos/o/r/pulls/12/reviews -F event=APPROVE",
                    "gh api https://api.github.com/repos/o/r/pulls/12/reviews -f event=APPROVE",
                    'gh api "repos/$REPO/pulls/$PR/reviews" -f event=APPROVE',
                )
            ]
        )

    def test_the_guard_blocks_a_gh_api_merge_of_a_pull_request_in_every_checkout_naming_epc_pr_ready(
        self,
    ) -> None:
        self.assert_blocked_naming(
            "gh api -X PUT repos/o/r/pulls/12/merge",
            MAIN,
            "gh api repos/o/r/pulls/12/merge merges a pull request in the primary checkout",
            "run `epc pr ready <pr>`",
        )
        self.assert_blocked_naming(
            "gh api /repos/{owner}/{repo}/pulls/12/merge -f merge_method=squash",
            BARE,
            "gh api /repos/{owner}/{repo}/pulls/12/merge merges a pull request in ",
        )
        self.assert_verdicts(
            [
                (2, command, cwd)
                for cwd in (*self.checkouts(), WS, SITE, BARE)
                for command in (
                    "gh api -X PUT repos/o/r/pulls/12/merge",
                    "gh api --method=put /repos/o/r/pulls/12/merge",
                    "gh api repos/{owner}/{repo}/pulls/12/merge -f merge_method=squash",
                    "gh api repos/o/r/pulls/12/merge --input merge.json",
                    "gh api -X DELETE repos/o/r/pulls/12/merge",
                    'gh api "repos/$(gh repo view --json nameWithOwner -q .nameWithOwner)/pulls/12/merge" -X PUT',
                )
            ]
        )

    def test_the_guard_blocks_a_graphql_mutation_approving_or_merging_a_pull_request(self) -> None:
        for query, *named in (
            (
                'mutation { addPullRequestReview(input: {pullRequestId: "P", event: APPROVE}) { clientMutationId } }',
                "gh api graphql addPullRequestReview approves a pull request in a task worktree",
                "run `epc pr ready <pr>`",
            ),
            (
                'mutation M { submitPullRequestReview(input: {pullRequestReviewId: "R", event: APPROVE}) { '
                "clientMutationId } }",
                "gh api graphql submitPullRequestReview approves a pull request in ",
            ),
            (
                'mutation { mergePullRequest(input: {pullRequestId: "P"}) { clientMutationId } }',
                "gh api graphql mergePullRequest merges a pull request in a task worktree",
                "run `epc pr ready <pr>`",
            ),
            (
                'mutation { enablePullRequestAutoMerge(input: {pullRequestId: "P", mergeMethod: SQUASH}) { '
                "clientMutationId } }",
                "gh api graphql enablePullRequestAutoMerge merges a pull request in ",
            ),
        ):
            with self.subTest(query=query):
                self.assert_blocked_naming(
                    f"gh api graphql -f query={shlex.quote(query)}", TASK, *named
                )
        variable = (
            'mutation($event: PullRequestReviewEvent!) { addPullRequestReview(input: {pullRequestId: "P", '
            "event: $event}) { clientMutationId } }"
        )
        self.assert_verdicts(
            [
                (2, command, cwd)
                for cwd in (*self.checkouts(), WS, SITE)
                for command in (
                    "gh api graphql -f query='mutation { addPullRequestReview(input: {event: APPROVE}) { clientMutationId } }'",
                    "gh api graphql -F query='# merge\nmutation { mergePullRequest(input: {}) { clientMutationId } }'",
                    f"gh api graphql -f query='{variable}' -f event=APPROVE",
                    "gh api graphql -f query='mutation($input: AddPullRequestReviewInput!) { addPullRequestReview(input: "
                    "$input) { clientMutationId } }' -f 'input[pullRequestId]=P' -f 'input[event]=APPROVE'",
                )
            ]
        )

    def test_the_guard_passes_a_gh_api_review_with_another_event_and_a_gh_api_read_of_a_pull_request(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in self.checkouts()
                for command in (
                    "gh api repos/o/r/pulls/12/reviews -f event=COMMENT -f body=x",
                    "gh api repos/o/r/pulls/12/reviews -f event=REQUEST_CHANGES -f body=x",
                    "gh api repos/o/r/pulls/12/reviews -f body=approve",
                    "gh api repos/o/r/pulls/12/reviews/9/events -f event=COMMENT",
                    "gh api repos/o/r/pulls/12/reviews --input review.json",
                    "gh api repos/o/r/pulls/12/reviews",
                    "gh api repos/o/r/pulls/12/merge",
                    "gh api repos/o/r/pulls/12",
                    "gh api -X GET repos/o/r/pulls/12/reviews -f event=APPROVE",
                    "gh api --method get repos/o/r/pulls/12/merge",
                    "gh api -X POST repos/o/r/issues/12/comments -f body=APPROVE",
                    "gh api graphql -f query='mutation { addPullRequestReview(input: {event: COMMENT}) { clientMutationId } }'",
                    'gh api graphql -f query=\'query { repository(owner: "o", name: "r") { pullRequest(number: 12) { '
                    "merged reviews(states: APPROVED, first: 1) { totalCount } } } }'",
                    "gh api graphql --input approve.json",
                    "gh api repos/o/r/pulls/12/merge -X PUT --help",
                    "gh api repos/o/r/pulls/12/reviews -f event=COMMENT -f body=APPROVE",
                    # The body comes from --input; the fields beside it go to the query string.
                    "gh api repos/o/r/pulls/12/reviews --input review.json -f event=APPROVE",
                )
            ]
            + [
                (0, f"gh api graphql -f query={shlex.quote(query)}{variables}", cwd)
                for cwd in self.checkouts()
                for query, variables in (
                    (
                        'mutation { addPullRequestReview(input: {pullRequestId: "P", event: REQUEST_CHANGES, '
                        'body: "Cannot APPROVE: the check fails"}) { clientMutationId } }',
                        "",
                    ),
                    (
                        'mutation { addPullRequestReview(input: {pullRequestId: "P", event: COMMENT, body: "Verdict: APPROVE"}) '
                        "{ clientMutationId } }",
                        "",
                    ),
                    (
                        "mutation($id: ID!, $body: String!) { addPullRequestReview(input: {pullRequestId: $id, event: COMMENT, "
                        "body: $body}) { clientMutationId } }",
                        " -f id=P -f body=APPROVE",
                    ),
                    (
                        "mutation($event: PullRequestReviewEvent!, $body: String!) { addPullRequestReview(input: "
                        '{pullRequestId: "P", event: $event, body: $body}) { clientMutationId } }',
                        " -f event=COMMENT -f body=APPROVE",
                    ),
                    (
                        'mutation { addComment(input: {subjectId: "I", body: "Blocked: gh api graphql mergePullRequest is '
                        "the user's\"}) { clientMutationId } }",
                        "",
                    ),
                    (
                        'mutation { updatePullRequest(input: {pullRequestId: "P", body: "addPullRequestReview event: '
                        'APPROVE"}) { clientMutationId } }',
                        "",
                    ),
                    (
                        'mutation { addPullRequestReviewThread(input: {pullRequestReviewId: "R", path: "a", line: 1, '
                        'body: "APPROVE"}) { thread { id } } }',
                        "",
                    ),
                    (
                        'mutation { addPullRequestReviewComment(input: {pullRequestReviewId: "R", body: "event: APPROVE"}) '
                        "{ clientMutationId } }",
                        "",
                    ),
                    (
                        'mutation { disablePullRequestAutoMerge(input: {pullRequestId: "P"}) { clientMutationId } }',
                        "",
                    ),
                    (
                        'mutation { addPullRequestReviewThread(input: {pullRequestReviewId: "R", body: "x", event: APPROVE}) '
                        "{ thread { id } } }",
                        "",
                    ),
                    (
                        'mutation { mergePullRequestNote: addComment(input: {subjectId: "I", body: "x"}) { clientMutationId } }',
                        "",
                    ),
                    (
                        'mutation { addPullRequestReview(input: {pullRequestId: "P", event: APPROVED}) { clientMutationId } }',
                        "",
                    ),
                    (
                        '# mergePullRequest\nmutation { addComment(input: {subjectId: "I", body: """APPROVE\n'
                        'mergePullRequest"""}) { clientMutationId } }',
                        "",
                    ),
                )
            ]
        )

    def test_the_guard_blocks_gh_pr_create_t_x_b_y_and_passes_gh_pr_create_draft_t_x_and_gh_pr_create_d_b_d(
        self,
    ) -> None:
        self.assert_blocked_naming(
            "gh pr create -t x -b y", FEATURE, "add --draft; `epc pr ready <pr>` marks the PR ready"
        )
        self.assert_verdicts(
            [(2, 'gh pr create -t "-d" -b y', MAIN), (2, "gh pr create --body --draft", MAIN)]
            + [
                (0, command, cwd)
                for cwd in self.checkouts()
                for command in ("gh pr create --draft -t x", 'gh pr create -d -b "-d"')
            ]
        )

    def test_the_guard_blocks_gh_pr_view_12_json_title_comments_and_gh_issue_view_3_json_latest_reviews_and_passes_gh_pr_view_12_json_title_body(
        self,
    ) -> None:
        self.assert_blocked_naming(
            "gh pr view 12 --json title,comments",
            MAIN,
            "gh pr view --json comments shows comments without their authors' trust levels",
        )
        self.assert_blocked_naming(
            "gh issue view 3 --json latestReviews", TASK, "run `epc issue view <issue>`"
        )
        self.assert_verdicts(
            [(0, "gh pr view 12 --json title,body", cwd) for cwd in self.checkouts()]
        )

    def test_the_guard_blocks_git_worktree_remove_force_of_a_task_worktree_naming_epc_worktree_remove(
        self,
    ) -> None:
        self.assert_blocked_naming(
            f"git worktree remove --force {TASK}",
            MAIN,
            "git worktree remove --force of a task worktree discards the removed checkout's "
            "uncommitted work in the primary checkout; run `epc worktree remove <branch>` or "
            "`epc worktree remove <task>`",
        )

    def test_the_guard_blocks_git_worktree_remove_force_of_a_workspace_checkout_and_passes_one_outside_the_workspace_and_one_without_force(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (2, "git worktree remove -f ../../.tasks/epic-01-data/1/app", MAIN),
                (2, f"git worktree remove --force {FEATURE_PEER}", LIB),
                (0, f"git worktree remove --force {PLAIN}", MAIN),
                (0, f"git worktree remove --force {TMP / 'outside-folder'}", MAIN),
                (0, f"git worktree remove {TASK}", MAIN),
                (0, f"git worktree remove --force {TASK / 'src'}", MAIN),
                (0, 'git worktree remove --force "$wt"', MAIN),
            ]
        )

    def test_the_guard_blocks_git_commit_in_the_primary_checkout_naming_epc_task_start_task(
        self,
    ) -> None:
        self.assert_blocked_naming(
            "git commit -m x",
            MAIN,
            "git commit adds a commit in the primary checkout; run `epc task start <task>`",
        )

    def test_the_guard_blocks_git_stash_in_the_primary_checkout_naming_epc_task_start_task(
        self,
    ) -> None:
        self.assert_blocked_naming(
            "git stash",
            MAIN,
            "git stash uses the one stash list every worktree shares in the "
            "primary checkout; commit work in a task worktree: "
            "run `epc task start <task>`",
        )

    def test_the_guard_blocks_git_pull_in_the_primary_checkout_naming_git_pull_ff_only_and_in_a_feature_worktree_naming_epc_worktree_merge(
        self,
    ) -> None:
        self.assert_blocked_naming(
            "git pull", MAIN, "in the primary checkout; run `git pull --ff-only`"
        )
        self.assert_blocked_naming(
            "git pull",
            FEATURE,
            "in a feature worktree; run `epc worktree merge <feature> [<base>]`",
        )

    def test_the_guard_blocks_git_pull_in_a_peer_naming_epc_worktree_add_branch_repo_repo(
        self,
    ) -> None:
        for command in ("git pull", "git rebase main", "git merge main"):
            with self.subTest(command=command):
                self.assert_blocked_naming(
                    command,
                    FEATURE_PEER,
                    "in a peer; run `epc worktree add <branch> --repo <repo>`",
                )

    def test_the_guard_blocks_git_checkout_main_in_the_primary_checkout_naming_epc_worktree_add_branch_alone(
        self,
    ) -> None:
        self.assert_blocked_naming(
            "git checkout main", MAIN, "in the primary checkout; run `epc worktree add <branch>`"
        )

    def test_the_guard_blocks_git_stash_in_a_task_worktree_naming_a_commit_on_its_branch(
        self,
    ) -> None:
        self.assert_blocked_naming(
            "git stash", TASK, "in a task worktree; commit work in progress on its branch"
        )

    def test_the_guard_blocks_git_stash_git_reset_hard_git_checkout_f_and_git_switch_f_in_a_feature_worktree_leaving_the_work_to_the_user(
        self,
    ) -> None:
        for command in ("git stash", "git reset --hard", "git checkout -f", "git switch -f"):
            with self.subTest(command=command):
                self.assert_blocked_naming(command, FEATURE, "in a feature worktree")

    def test_the_guard_blocks_git_clean_f_in_a_peer_and_in_a_feature_worktree_leaving_the_files_to_the_user(
        self,
    ) -> None:
        for cwd, kind in (
            (FEATURE, "a feature worktree"),
            (FEATURE_PEER, "a peer"),
            (TASK_PEER, "a peer"),
        ):
            for command in ("git clean -f", "git clean -fdx"):
                with self.subTest(command=command, cwd=str(cwd.relative_to(TMP))):
                    self.assert_blocked_naming(
                        command, cwd, f"git clean -f deletes untracked files in {kind}"
                    )

    def test_the_guard_blocks_git_clean_f_in_the_primary_checkout_naming_git_clean_n(self) -> None:
        self.assert_blocked_naming(
            "git clean -f", MAIN, "in the primary checkout; run `git clean -n` to list the files"
        )

    def test_the_guard_blocks_git_stash_in_a_peer_leaving_the_peers_uncommitted_work_to_the_user(
        self,
    ) -> None:
        for peer in (FEATURE_PEER, TASK_PEER):
            with self.subTest(cwd=str(peer.relative_to(TMP))):
                self.assert_blocked_naming(
                    "git stash",
                    peer,
                    "git stash uses the one stash list every worktree shares in a peer",
                )

    def test_the_guard_blocks_git_reset_hard_git_checkout_f_and_git_switch_f_in_a_peer_leaving_the_peers_uncommitted_work_to_the_user(
        self,
    ) -> None:
        for peer in (FEATURE_PEER, TASK_PEER):
            for command in ("git reset --hard", "git checkout -f", "git switch -f"):
                with self.subTest(command=command, cwd=str(peer.relative_to(TMP))):
                    self.assert_blocked_naming(command, peer, "in a peer")

    def test_the_guard_blocks_git_merge_feat_x_in_the_primary_checkout_naming_epc_pr_ready_n(
        self,
    ) -> None:
        self.assert_blocked_naming(
            "git merge feat/x", MAIN, "in the primary checkout", "run `epc pr ready <pr>`"
        )

    def test_the_guard_blocks_git_pull_rebase_in_the_primary_checkout_as_rewriting_the_branch(
        self,
    ) -> None:
        for command in ("git pull --rebase", "git pull -r origin main", "git pull --rebase=merges"):
            self.assert_blocked_naming(command, MAIN, "rewrites the branch in the primary checkout")
        self.assert_blocked_naming("git pull --rebase=false", MAIN, "can make a merge commit")

    def test_each_block_is_one_line_naming_the_kind_of_checkout_it_found(self) -> None:
        cases = [
            ("git stash", MAIN, "the primary checkout"),
            ("git stash", FEATURE, "a feature worktree"),
            ("git stash", FEATURE_PEER, "a peer"),
            ("git stash", TASK, "a task worktree"),
            ("git stash", WS, "a folder outside the layout's checkouts"),
            ('git -C "$wt" stash', MAIN, "a checkout the guard cannot resolve"),
            ("git reset --hard", FEATURE_PEER, "a peer"),
            ("git switch main", FEATURE, "a feature worktree"),
        ]
        for command, cwd, kind in cases:
            with self.subTest(command=command, cwd=str(cwd.relative_to(TMP))):
                result = judged(command, cwd)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                self.assertIn(f" in {kind}; ", result.stderr)

    def test_the_guard_passes_gh_pr_edit_12_body_x_gh_pr_close_12_and_gh_issue_close_3(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in self.checkouts()
                for command in ("gh pr edit 12 --body x", "gh pr close 12", "gh issue close 3")
            ]
        )

    def test_the_guard_blocks_gh_issue_edit_with_a_body_naming_epc_issue_edit(self) -> None:
        for command in (
            "gh issue edit 3 -b x",
            "gh issue edit 3 --body x",
            "gh issue edit 3 --body=x",
            "gh issue edit 3 -F body.md",
            "gh issue edit 3 --body-file body.md",
            "gh issue edit 3 -R o/r -b x",
            "gh issue edit 3 --body x --repo o/r",
            "gh -R o/r issue edit 3 --body-file body.md",
            "gh issue -R o/r edit 3 -F -",
        ):
            for cwd in self.checkouts():
                with self.subTest(command=command, cwd=cwd.name):
                    self.assert_blocked_naming(command, cwd, "run `epc issue edit <issue> ")

    def test_the_guard_passes_gh_issue_edit_without_a_body(self) -> None:
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in self.checkouts()
                for command in (
                    "gh issue edit 3 --title x",
                    "gh issue edit 3 -R o/r --add-label x --milestone m",
                    "gh issue edit 3 --parent 1 --add-blocked-by 2",
                    "gh issue edit 3 --title --body",
                    "gh issue edit 3 -t -b",
                    "gh issue edit 3 --add-label --body-file",
                    "gh issue edit 3 -m -F",
                    "gh issue create --title x --body y",
                    "gh issue comment 3 --body x",
                    "gh issue edit --help",
                )
            ]
        )

    def assert_doctor_fix_blocked(self, commands: Iterable[str]) -> None:
        for command in commands:
            for cwd in (*self.checkouts(), WS, SITE, PLAIN):
                with self.subTest(command=command, cwd=cwd.name):
                    result = judged(command, cwd)
                    self.assertEqual(result.returncode, 2, command)
                    self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                    self.assertIn("ask the user to run `epc doctor --fix`", result.stderr)

    def test_the_guard_blocks_epc_doctor_fix_and_epc_doctor_fix_yes_in_every_checkout_leaving_the_repository_settings_to_the_user_to_run_in_a_terminal_outside_the_agent_session(
        self,
    ) -> None:
        self.assert_doctor_fix_blocked(
            ("epc doctor --fix", "epc doctor --fix --yes", "epc doctor --yes --fix")
        )

    def test_the_guard_blocks_epc_doctor_fix_behind_kit_by_a_path_to_bin_epc_and_after_cd_or_env(
        self,
    ) -> None:
        self.assert_doctor_fix_blocked(
            (
                "epc --kit 1.2.0 doctor --fix",
                "epc --kit=main doctor --fix --yes",
                "../../.epicycle/main/bin/epc doctor --fix",
                "cd /tmp && epc doctor --fix",
                "env A=1 epc doctor --fix --yes",
            )
        )

    def test_the_guard_passes_epc_doctor_epc_doctor_h_and_epc_doctor_fix_help(self) -> None:
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in (*self.checkouts(), WS, PLAIN)
                for command in (
                    "epc doctor",
                    "epc doctor -h",
                    "epc doctor --fix --help",
                    "epc --kit 1.2.0 doctor --fix -h",
                )
            ]
        )

    def test_the_guard_passes_a_command_holding_epc_doctor_fix_as_text(self) -> None:
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in (TASK, PLAIN)
                for command in (
                    "echo epc doctor --fix",
                    "grep -r 'epc doctor --fix' .",
                    "git commit -m 'docs: name epc doctor --fix'",
                )
            ]
        )

    def test_the_guard_passes_epc_setup_in_each_mode_a_heredoc_of_json_included(self) -> None:
        answers = '{"repos": {"app": {"adopt": {"check": "make test && git status"}}}}'
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in (*self.checkouts(), WS, PLAIN)
                for command in (
                    "epc setup",
                    "epc setup --plan <<'EOF'\n{}\nEOF",
                    f"epc setup --plan <<'EOF'\n{answers}\nEOF",
                    f"epc setup --apply <<'EOF'\n{answers}\nEOF",
                    f"echo '{answers}' | epc setup --apply",
                    "epc setup --end lib",
                )
            ]
        )

    def test_the_guard_passes_epc_plan_add(self) -> None:
        self.assert_verdicts(
            [
                (0, command, cwd)
                for cwd in (*self.checkouts(), WS, PLAIN)
                for command in (
                    "epc plan add 33 a.md b.md",
                    "epc plan add owner/repo#33 --before 12 a.md",
                    "epc plan add --backlog a.md",
                    "epc plan add 33 --pr 40",
                )
            ]
        )

    def test_the_guards_reasons_for_gh_pr_checkout_and_gh_co_name_reading_the_pr_and_taking_the_feature_over_at_the_users_word_with_epc_worktree_add_branch_take(
        self,
    ) -> None:
        for command in ("gh pr checkout 12", "gh co 12"):
            for cwd in self.checkouts():
                self.assert_blocked_naming(
                    command,
                    cwd,
                    "run `epc pr view <pr>` or `gh pr diff <pr>` to read the pull request; run "
                    "`epc worktree add <branch> --take` to take its feature over, only at the user's word",
                )

    def test_the_guard_allows_gh_pr_view_12_and_gh_pr_view_12_json_title(self) -> None:
        self.assert_verdicts(
            [
                (0, command, cwd)
                for command in ("gh pr view 12", "gh pr view 12 --json title")
                for cwd in self.checkouts()
            ]
        )

    def test_cd_into_a_task_worktree_then_git_reset_hard_passes_git_c_the_primary_checkout_reset_hard_is_blocked_a_relative_cd_resolves_against_the_payloads_cwd(
        self,
    ) -> None:
        (MAIN / "docs").mkdir(exist_ok=True)
        task = "../../.tasks/epic-01-data/1/app"
        self.assert_verdicts(
            [
                (0, f"cd {task} && git reset --hard", MAIN),
                (0, f"cd {TASK} && git reset --hard", MAIN),
                (0, f"(cd {task} && git status); cd {task}; git reset --hard", MAIN),
                (2, f"(cd {task} && git status); git reset --hard", MAIN),
                (2, "git -C ../../../../main/app reset --hard", TASK),
                (2, f"git -C {MAIN} reset --hard", PLAIN),
                (0, f"git -C {task} reset --hard", MAIN),
                (2, "git -C ../../epic-01-data/app reset --hard", MAIN),
                (2, f"cd {MAIN} && git reset --hard", PLAIN),
                (0, f"cd {PLAIN} && git reset --hard", MAIN),
                # A cd in a pipeline or a background job runs in a subshell.
                (2, f"cd {task} | git reset --hard", MAIN),
                (2, f"git status | cd {task}; git reset --hard", MAIN),
                (2, f"cd {task} & git reset --hard", MAIN),
                (2, f"cd {task} |& cat; git reset --hard", MAIN),
            ]
        )
        # The hook runs in the task worktree; the payload's cwd is main/app/docs.
        self.assertEqual(claude(TASK, "cd .. && git reset --hard", MAIN / "docs").returncode, 2)
        self.assertEqual(cwd_form("cd .. && git reset --hard", MAIN / "docs").returncode, 2)

    def test_cd_into_a_directory_that_does_not_exist_yet_then_git_reset_hard_passes(self) -> None:
        self.assert_verdicts(
            [(0, "git worktree add -b epic/02-x ../fresh && cd ../fresh && git reset --hard", MAIN)]
        )

    def test_cd_wt_then_git_reset_hard_passes_in_a_session_rooted_in_the_primary_checkout(
        self,
    ) -> None:
        self.assert_verdicts(
            [
                (0, 'wt=../../.tasks/epic-01-data/1/app; cd "$wt" && git reset --hard', MAIN),
                (0, 'git -C "$wt" reset --hard', MAIN),
            ]
        )

    def test_a_heredoc_body_naming_git_reset_hard_passes(self) -> None:
        self.assert_verdicts(
            [
                (0, "cat > notes.md <<'EOF'\ngit reset --hard\nEOF", MAIN),
                (2, "cat > notes.md <<'EOF'\nnotes\nEOF\ngit reset --hard", MAIN),
            ]
        )

    def test_bash_c_with_a_blocked_command_is_blocked(self) -> None:
        self.assert_verdicts(
            [
                (2, "bash -c 'git reset --hard'", MAIN),
                (2, "bash -lc 'git stash drop'", TASK),
                (0, "bash -c 'git reset --hard'", TASK),
            ]
        )

    def test_unbalanced_quotes_pass(self) -> None:
        self.assert_verdicts(
            [
                (0, 'git reset --hard "unclosed', MAIN),
                (0, "git commit -n -m 'oops", FEATURE),
                (0, "echo \"it's", MAIN),
                (0, "echo $(git stash drop", MAIN),
            ]
        )

    def test_a_command_in_a_checkout_outside_a_workspace_passes(self) -> None:
        commands = BLOCKED_EVERYWHERE + BLOCKED_FAST_FORWARD
        cases = [(0, "plain", command) for command in commands]
        cases += [(0, "ws", f"cd {PLAIN} && {command}") for command in commands]
        failures = [
            failure
            for form in (claude_form, codex_form, cwd_args)
            for failure in wrong_verdicts(cases, in_process(form))
        ]
        self.assertEqual(failures, [], "\n".join(failures))

    def test_a_cwd_outside_a_workspace_runs_unguarded(self) -> None:
        outside = TMP / "outside"
        outside.mkdir(exist_ok=True)
        bare = TMP / "bare.git"
        if not bare.exists():
            git("init", "-q", "--bare", bare, cwd=TMP)
        for cwd in (outside, bare, bare / "objects"):
            with self.subTest(cwd=str(cwd.relative_to(TMP))):
                self.assertEqual(judged("git commit -n", cwd).returncode, 0)
                self.assertEqual(cwd_judged("git commit -n", cwd).returncode, 0)

    def test_a_linked_worktree_off_the_layouts_places_takes_a_feature_worktrees_rules(self) -> None:
        folder = Path(tempfile.mkdtemp(dir=TMP))
        for shape, (ws, worktree) in off_layout_worktrees(folder).items():
            primary = ws / "main" / "app"
            with self.subTest(shape):
                self.assertEqual(cwd_judged("git reset --hard", worktree / "src").returncode, 2)
                self.assertEqual(cwd_judged("git commit -m x", worktree).returncode, 2)
                self.assertEqual(cwd_judged("git reset --hard", primary).returncode, 2)

    def test_a_clone_inside_a_workspace_takes_the_every_checkout_rules_alone(self) -> None:
        clone = WS / "tmp" / "foo"
        if not clone.exists():
            git("clone", "-q", MAIN, clone, cwd=TMP)
        self.assertEqual(cwd_judged("git reset --hard", clone).returncode, 0)
        self.assertEqual(cwd_judged("git commit -m x", clone).returncode, 0)
        self.assertEqual(cwd_judged("git commit -n", clone).returncode, 2)

    def test_the_guard_hook_blocks_with_exit_2_naming_the_install_where_epc_is_missing_from_path(
        self,
    ) -> None:
        empty = Path(tempfile.mkdtemp(dir=TMP))
        sh = shutil.which("sh")
        assert sh is not None
        (empty / "sh").symlink_to(sh)
        for result in (
            claude(MAIN, "git status", MAIN, env=dict(ENV, PATH=str(empty))),
            codex("git status", MAIN, env=dict(ENV, PATH=str(empty))),
        ):
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn(
                "epc guard: epc is missing from PATH; install it: pipx install epicycle",
                result.stderr,
            )

    def test_a_cwd_in_a_workspace_that_does_not_exist_takes_the_rules_of_every_checkout(
        self,
    ) -> None:
        missing = WS / "missing"
        self.assertEqual(judged("git commit -n", missing).returncode, 2)
        self.assertEqual(judged("git reset --hard", missing).returncode, 0)


class FailureTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(dir=TMP))

    def test_epc_guard_blocks_a_payload_it_cannot_read(self) -> None:
        usages = (
            ["--cwd", str(MAIN)],
            ["--cwd", str(MAIN), "--", "git status", "extra"],
            ["--cmd", "x"],
        )
        with ThreadPoolExecutor(max_workers=16) as pool:
            payloads = pool.map(
                lambda text: run("epc", "guard", cwd=MAIN, input=text, check=False),
                [text for _, text in FAILS_CLOSED],
            )
            usage_results = pool.map(
                lambda args: run("epc", "guard", *args, cwd=MAIN, check=False), usages
            )
            cases = [
                (sentence, result, "fails closed")
                for (sentence, _), result in zip(FAILS_CLOSED, payloads)
            ]
            cases += [
                (f"args={args}", result, "usage: epc guard")
                for args, result in zip(usages, usage_results)
            ]
        for sentence, result, wanted in cases:
            with self.subTest(sentence):
                self.assertEqual(result.returncode, 2)
                self.assertIn(wanted, result.stderr)

    def test_epc_guard_blocks_a_command_when_its_rules_raise(self) -> None:
        broken = self.dir / "kit"
        for path in ("bin", "lib"):
            shutil.copytree(
                ROOT / path, broken / path, ignore=shutil.ignore_patterns("__pycache__")
            )
        rules = broken / "lib" / "epicycle" / "guard.py"
        rules.write_text(
            rules.read_text() + "\n\ndef check(*args):\n    raise RuntimeError('rules broke')\n"
        )
        result = run(
            broken / "bin" / "epc",
            "guard",
            "--cwd",
            MAIN,
            "--",
            "git status",
            cwd=MAIN,
            check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn(
            "the guard failed and fails closed (RuntimeError: rules broke)", result.stderr
        )


if __name__ == "__main__":
    unittest.main()
