"""bin/guard-git-command: its verdicts on agent commands, the three ways an agent hook calls it,
its hand-off to the guard of the checkout an agent works in, and its failures, which block.

Case checkouts: feature/ on epic/01-data, main/ on main, wt/ on main, side/ on epic/03-side,
each holding a copy of the kit's hooks/, bin/ and lib/ in .agent-kit/. A session checkout
beside them holds another copy: the checkout a Claude Code session started in.
"""

import ast
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
KIT_PATHS = ("hooks", "bin", "lib")
GUARD = Path(".agent-kit", "bin", "guard-git-command")
OVERRIDE = "KIT_ALLOW_MAIN"
BRANCHES = {"feature": "epic/01-data", "main": "main", "wt": "main", "side": "epic/03-side"}

ENV = {k: v for k, v in os.environ.items()
       if not k.startswith(("GIT_", "AGENT_KIT_", "KIT_")) and k not in ("PYTHONDONTWRITEBYTECODE", "CLAUDE_PROJECT_DIR")}
ENV.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", XDG_CONFIG_HOME=os.devnull,
           GIT_AUTHOR_NAME="test", GIT_AUTHOR_EMAIL="test@example.invalid",
           GIT_COMMITTER_NAME="test", GIT_COMMITTER_EMAIL="test@example.invalid")


def required(name):
    """A constant of bin/agent-kit, read without running it: the hook commands check requires."""
    tree = ast.parse((ROOT / "bin" / "agent-kit").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == name for t in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError(f"bin/agent-kit defines no {name}")


CLAUDE_HOOK = required("CLAUDE_GUARD")
CODEX_HOOK = required("CODEX_GUARD")
# A recorded Claude Code PreToolUse payload.
CLAUDE_PAYLOAD = json.loads((FIXTURES / "guard" / "claude-pretooluse.json").read_text())
# Built from Codex's published hook docs and its hook input schema; no recorded Codex payload yet.
CODEX_PAYLOAD = {"session_id": "00000000-0000-4000-8000-000000000201", "turn_id": "turn-1",
                 "transcript_path": None, "cwd": "", "hook_event_name": "PreToolUse", "model": "gpt-5-codex",
                 "permission_mode": "default", "tool_name": "Bash", "tool_input": {"command": ""},
                 "tool_use_id": "call_fixture01"}

HEREDOC_COMMIT = """git commit -q -F - <<'EOF'
fix(app): keep the guard quiet

git push --force
git rebase main
EOF"""
SUBSTITUTED_COMMIT = """git commit -m "$(cat <<'EOF'
fix(app): keep the guard quiet

git push --force origin main
EOF
)\""""

# (repository the command runs in, command)
BLOCKED = [
    ("feature", "git switch main && git merge epic/01-x"),
    ("feature", "git checkout main; git push origin HEAD"),
    ("feature", 'git commit -m "a; b" --no-verify'),
    ("feature", 'git commit -m "a | b" -n'),
    ("feature", 'git commit -m "a && b" -n'),
    ("feature", "git commit --no-veri -m x"),
    ("feature", "git commit -nm x"),
    ("feature", "git commit -anm x"),
    ("feature", "git push --all origin"),
    ("feature", "git push --branches origin"),
    ("feature", "git push --mirro"),
    ("feature", "git push origin :feature"),
    ("feature", "git push --delete origin feature"),
    ("feature", "git push -d origin feature"),
    ("feature", "git push --prune origin"),
    ("feature", "git push --no-verify origin epic/01-data"),
    ("feature", "git push --force"),
    ("feature", "git push --force-with-lease origin epic/01-data"),
    ("feature", "git push --for origin epic/01-data"),
    ("feature", "git push -uf origin epic/01-data"),
    ("feature", "git push origin +epic/01-data"),
    ("feature", "git push origin main"),
    ("feature", "git push origin x:main"),
    ("feature", "git push origin HEAD:refs/heads/main"),
    ("feature", "git push origin refs/heads/main"),
    ("feature", "git push origin 'refs/heads/*:refs/heads/*'"),
    ("feature", "(git push -f)"),
    ("feature", "{ git push -f; }"),
    ("feature", "echo $(git push -f)"),
    ("feature", "env git push -f"),
    ("feature", "env -i PATH=/usr/bin git push -f"),
    ("feature", "nohup git push -f &"),
    ("feature", "command git rebase main"),
    ("feature", "if true; then git rebase main; fi"),
    ("feature", "for b in a; do git rebase main; done"),
    ("feature", "! git rebase main"),
    ("feature", 'bash -c "git push -f"'),
    ("feature", "sh -ec 'git commit -n -m x'"),
    ("feature", "eval git push -f"),
    ("feature", "git status\ngit push -f"),
    ("feature", "git push origin epic/01-data \\\n  --force"),
    ("feature", "git log | head; git push -f"),
    ("feature", "/usr/bin/git push -f"),
    ("feature", "git config core.hooksPath /dev/null && git commit -m x"),
    ("feature", "git -c core.hooksPath=/dev/null commit -m x"),
    ("feature", "git --config-env=core.hooksPath=HOOKS commit -m x"),
    ("feature", "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null "
                "git commit -m x"),
    ("feature", "export GIT_CONFIG_PARAMETERS=\"'core.hooksPath'='/dev/null'\""),
    ("feature", "git reset --hard"),
    ("feature", "git reset --har HEAD~1"),
    ("feature", "time git reset --hard"),
    ("feature", "git rebase -i HEAD~3"),
    ("feature", "gh pr merge 12 --squash"),
    ("feature", "gh -R owner/repo pr merge"),
    ("feature", "git switch main"),
    ("feature", "git checkout main"),
    ("feature", "git switch -C main"),
    ("feature", "git -C ../wt push"),
    ("feature", "git -C ../wt push origin HEAD"),
    ("feature", "cd ../wt && git push"),
    ("feature", "git -C ../wt merge epic/01-data"),
    ("main", "git push origin HEAD"),
    ("main", "git push"),
    ("main", "git push origin"),
    ("main", "git merge epic/01-x"),
    ("main", "git switch -c epic/02-x && git switch - && git push"),
    # git pull that rebases
    ("feature", "git pull --rebase origin main"),
    ("feature", "git pull --reb"),
    ("feature", "git pull --rebase=merges"),
    ("feature", "git pull -r"),
    ("feature", "git pull -qr origin main"),
    ("feature", "git -c pull.rebase=true pull"),
    ("feature", "git -c Pull.Rebase=true pull"),
    ("feature", "git config pull.rebase true"),
    ("feature", "git config branch.epic/01-data.rebase true"),
    # branch renames, resets and deletions of main
    ("feature", "git branch -M main && git push -u origin HEAD"),
    ("feature", "git branch -m epic/01-data main"),
    ("feature", "git branch --move main old-main"),
    ("feature", "git branch -f main HEAD"),
    ("feature", "git branch -D main"),
    ("feature", "git branch -d main"),
    ("feature", "git branch -C epic/01-data main"),
    ("main", "git branch -m epic/02-x"),
    ("feature", "git update-ref refs/heads/main HEAD"),
    ("feature", "git update-ref -d refs/heads/main"),
    ("feature", "git update-ref -m reason refs/heads/main HEAD"),
    ("feature", "git update-ref --stdin"),
    ("feature", "git update-ref refs/remotes/origin/main HEAD"),
    ("feature", "git fetch . HEAD:refs/remotes/origin/main"),
    ("feature", "git fetch -q . +HEAD:remotes/origin/main"),
    ("feature", "git fetch --depth 1 . HEAD:refs/remotes/origin/main"),
    ("feature", "git fetch --recurse-submodules . HEAD:refs/remotes/origin/main"),
    ("feature", "> out git push -f"),
    ("feature", "git push 2>&1 -f"),
    ("feature", "cat > x <<EOF\n$(git push -f)\nEOF"),
    ("main", "git update-ref HEAD epic/01-data"),
    ("feature", "git symbolic-ref HEAD refs/heads/main"),
    ("feature", "git worktree add ../w main"),
    ("feature", "git worktree add -B main ../w"),
    ("feature", "git worktree add ../main"),
    # destinations git resolves to main
    ("feature", "git push origin HEAD:heads/main"),
    ("feature", "git push origin heads/main"),
    # wrappers and substitutions
    ("feature", "timeout 60 git push -f"),
    ("feature", "timeout -k 5 -s KILL 60 git push -f"),
    ("feature", "gtimeout 5m git rebase main"),
    ("feature", "echo x | xargs git push -f"),
    ("feature", "echo x | xargs -n 1 -I {} git push -f"),
    ("feature", "xargs -0 -P4 git rebase main"),
    ("feature", "sudo git push -f"),
    ("feature", "sudo -u root -E git push -f"),
    ("feature", "nice -n 10 git push -f"),
    ("feature", "nice -5 git push -f"),
    ("feature", "stdbuf -oL -e 0 git push -f"),
    ("feature", "find . -name x -exec git push -f \\;"),
    ("feature", "echo `git push -f`"),
    ("feature", 'echo "$(git push -f)"'),
    ("feature", 'echo "`git push -f`"'),
    ("feature", 'git commit -m "$(git push -f)"'),
    ("feature", "x=$(git rebase main)"),
    ("feature", "echo $(echo $(git push -f))"),
    ("feature", "echo $(( $(git push -f) + 1 ))"),
    ("feature", "$'git' push -f"),
    ("feature", "$'\\x67it' push -f"),
    ("feature", "cat <<EOF\n$(git push -f)\nEOF"),
    # here-strings and arithmetic start no heredoc
    ("feature", 'cat <<< "x"\ngit push -f'),
    ("feature", "echo $((1<<n))\ngit push -f"),
    ("feature", "((x = 1 << n))\ngit push -f"),
    # work-discarding commands
    ("feature", "git clean -f"),
    ("feature", "git clean -fdx"),
    ("feature", "git clean -dxf"),
    ("feature", "git clean --force -d"),
    ("feature", "git -c clean.requireForce=false clean -d"),
    ("feature", "git stash drop"),
    ("feature", "git stash clear"),
    ("feature", "git checkout -f"),
    ("feature", "git switch --discard-changes epic/02-x"),
    # the hooks' override
    ("feature", f"{OVERRIDE}=1 git push origin main"),
    ("feature", f"{OVERRIDE}=1; export {OVERRIDE}"),
    ("feature", f"export {OVERRIDE}=1"),
    ("feature", f"export {OVERRIDE}"),
    ("feature", f"declare -x {OVERRIDE}=1"),
    ("feature", f"env {OVERRIDE}=1 git push"),
    ("feature", f"env -S '{OVERRIDE}=1 git push'"),
    ("feature", f"sudo {OVERRIDE}=1 git commit -m x"),
    ("feature", f"bash -c 'export {OVERRIDE}=1'"),
    ("feature", f"read {OVERRIDE} <<< 1"),
    # config that hides commands or loads unseen config
    ("feature", "git -c alias.p='push -f' p"),
    ("feature", "git config alias.p 'push -f'"),
    ("feature", "git -c include.path=/tmp/config commit -m x"),
    ("feature", "git config --unset core.hooksPath"),
    ("feature", "git config set core.hooksPath /dev/null"),
    ("feature", "git config --remove-section core"),
    ("feature", "git config --edit"),
    # nested commands run in their wrapper's directory
    ("feature", "env -C ../wt git push"),
    ("feature", "env --chdir=../wt bash -c 'git push'"),
    ("feature", "sudo -D ../wt sh -c 'git push'"),
    ("feature", "env -C ../wt find . -maxdepth 0 -exec git push \\;"),
    ("feature", "cd -P ../wt && git push"),
    ("feature", "pushd ../wt && git push"),
    ("feature", "cd -L -- ../wt; git push"),
]

ALLOWED = [
    ("feature", "git push -u origin epic/01-data"),
    ("feature", "git push origin HEAD"),
    ("feature", "git push"),
    ("feature", "git push origin main:epic/01-data"),
    ("feature", 'git commit -am "x"'),
    ("feature", 'git commit -m "fix -n"'),
    ("feature", 'git commit -m "-n"'),
    ("feature", 'git commit -m "a; git push -f"'),
    ("feature", 'git commit --message "--no-verify"'),
    ("feature", "git commit -F msg.txt"),
    ("feature", HEREDOC_COMMIT),
    ("feature", SUBSTITUTED_COMMIT),
    ("feature", "git revert abc"),
    ("feature", "git log --oneline | head"),
    ("feature", "git log --oneline 2>/dev/null | head -5"),
    ("feature", "git status # git push -f"),
    ("feature", "git reset HEAD~1"),
    ("feature", "git merge main"),
    ("feature", "gh pr create --base main"),
    ("feature", 'gh pr create --base main --title "pr merge"'),
    ("feature", "git switch -c epic/02-x main"),
    ("feature", "git checkout -b epic/02-x main"),
    ("feature", "git checkout main -- docs/SPEC.md"),
    ("feature", "git checkout main docs/SPEC.md"),
    ("feature", "git fetch"),
    ("feature", "git fetch origin"),
    ("feature", "git fetch origin main:refs/remotes/origin/main"),
    ("feature", "git fetch --depth 1 origin main:refs/remotes/origin/main"),
    ("feature", "git fetch -j 4 origin main:refs/remotes/origin/main"),
    ("feature", "git fetch -qj 4 origin main:refs/remotes/origin/main"),
    ("feature", "pushd ../side && git push"),
    ("feature", "git config user.name"),
    ("feature", 'bash -c "git status"'),
    ("feature", "env git push origin HEAD"),
    ("feature", "git -C ../side push"),
    ("main", "git -C ../side push origin HEAD"),
    ("main", "git switch -c epic/02-x main && git push -u origin HEAD"),
    ("main", "git fetch && git log --oneline -3"),
    ("feature", "git pull"),
    ("feature", "git pull --ff-only origin main"),
    ("feature", "git pull --no-rebase origin main"),
    ("feature", "git pull --rebase=false"),
    ("feature", "git pull -s ours origin main"),
    ("feature", "git config core.hooksPath"),
    ("feature", "git config --get core.hooksPath"),
    ("feature", "git config get core.hooksPath"),
    ("feature", "git config --get-regexp hookspath"),
    ("feature", "git config --list --show-origin"),
    ("feature", "git config pull.rebase"),
    ("feature", "git config user.email dev@example.com"),
    ("feature", "git branch"),
    ("feature", "git branch -m epic/02-x"),
    ("feature", "git branch -m epic/02-x && git push origin HEAD"),
    ("feature", "git branch epic/02-x main"),
    ("feature", "git branch -c main epic/02-x"),
    ("feature", "git branch -d epic/01-old"),
    ("feature", "git branch -f epic/02-x main"),
    ("feature", "git branch --contains main"),
    ("feature", "git branch -u origin/main"),
    ("feature", "git update-ref refs/heads/epic/02-x HEAD"),
    ("feature", "git symbolic-ref HEAD refs/heads/epic/02-x && git push origin HEAD"),
    ("feature", "git worktree add ../w epic/02-x"),
    ("feature", "git worktree add -b epic/02-x ../w main"),
    ("feature", "git worktree add --detach ../w main"),
    ("feature", "git worktree add ../main epic/02-x"),
    ("feature", "git worktree list"),
    ("feature", "git push origin HEAD:heads/epic/01-data"),
    ("feature", "timeout 60 git push origin HEAD"),
    ("feature", "git ls-files | xargs -n1 echo"),
    ("feature", "nice git status"),
    ("feature", "stdbuf -oL git log"),
    ("feature", "find . -name '*.md' -exec grep -l main {} +"),
    ("feature", "echo `git rev-parse HEAD`"),
    ("feature", 'git commit -m "$(git log -1 --format=%s)"'),
    ("feature", "git commit -m 'see `git push -f` and $(git push -f)'"),
    ("feature", 'git commit -m "see \\`git push -f\\`"'),
    ("feature", "echo $((1<<4)) && git status"),
    ("feature", "cat <<< 'git push -f'"),
    ("feature", "git commit -F - <<EOF\nfix(app): keep the guard quiet\n\ngit push --force\nEOF"),
    ("feature", "git clean -n"),
    ("feature", "git clean -nd"),
    ("feature", "git clean -n -e build"),
    ("feature", "git stash"),
    ("feature", "git stash pop"),
    ("feature", "git stash list"),
    ("feature", "git restore docs/SPEC.md"),
    ("feature", "git restore --staged ."),
    ("feature", "git checkout -- docs/SPEC.md"),
    ("feature", "rm -rf build"),
    ("feature", "rm docs/githooks.md"),
    ("feature", "chmod +x scripts/check.py"),
    ("feature", "chmod 644 ."),
    ("feature", "mv notes.md docs/"),
    ("feature", "cat .agent-kit/hooks/pre-push"),
    ("feature", "cat .agent-kit/hooks/pre-push > /tmp/pre-push"),
    ("feature", "cat < .agent-kit/hooks/pre-push"),
    ("feature", "sed -n p .agent-kit/hooks/pre-push"),
    ("feature", "sed 's/1/0/' .agent-kit/hooks/pre-push"),
    ("feature", "sed -i '' 's/a/b/' docs/SPEC.md"),
    ("feature", "perl -ne 'print' .agent-kit/hooks/pre-push"),
    ("feature", "diff .agent-kit/hooks/pre-push /tmp/pre-push"),
    ("feature", "git show main:.agent-kit/hooks/pre-push"),
    ("feature", "git show main:.agent-kit/hooks/pre-push > /tmp/pre-push"),
    ("feature", "git diff main -- .agent-kit/hooks"),
    ("feature", "cp .agent-kit/hooks/pre-push /tmp/pre-push"),
    ("feature", "ln -s ../.agent-kit/hooks/pre-push /tmp/pre-push"),
    ("feature", "dd if=.agent-kit/hooks/pre-push of=/tmp/pre-push"),
    ("feature", "echo x | tee notes.md"),
    ("feature", "echo x > notes.md 2>&1"),
    ("feature", "git status >/dev/null 2>&1"),
    ("feature", "git restore --source=main docs/SPEC.md"),
    ("feature", "git restore .agent-kit/hooks/pre-push"),
    ("feature", "git checkout -- .agent-kit/hooks/pre-push"),
    ("feature", f"echo ${OVERRIDE}"),
    ("feature", f"grep -n {OVERRIDE} DEVELOPMENT.md"),
    ("feature", f"unset {OVERRIDE}"),
    ("feature", "cat .agent-kit/bin/guard-git-command .claude/settings.json .codex/hooks.json"),
    ("feature", "cp .codex/hooks.json /tmp/hooks.json"),
    ("feature", "git diff -- .codex/hooks.json .agent-kit/bin/guard-git-command"),
    ("feature", "echo > .agent-kit/bin/guard-git-command.md"),
    ("feature", "env -C ../side git push"),
    ("feature", "cd -P ../side && git push"),
    ("feature", "sh -c 'cd ../wt'; git push"),
    # file commands, the guard's own files included
    ("feature", "cp .agent-kit/bin/guard-git-command build/scratch/.agent-kit/bin/guard-git-command"),
    ("feature", "chmod +x build/scratch/.agent-kit/bin/guard-git-command"),
    ("feature", "cp .codex/hooks.json /tmp/x"),
    ("feature", "cp -R .agent-kit/hooks build/scratch/"),
    ("feature", "rm -rf build/scratch/hooks"),
    ("feature", "sed -i '' 's/a/b/' build/scratch/.claude/settings.json"),
    ("feature", "echo '{}' > build/scratch/.codex/hooks.json"),
    ("feature", "cd build/scratch && git rm -q .agent-kit/bin/guard-git-command"),
    ("feature", "git checkout main -- scripts"),
]

# (sentence, hook input): the guard blocks what it cannot read.
FAILS_CLOSED = [
    ("the guard blocks a payload that is not JSON", "not json"),
    ("the guard blocks a payload that is not an object", "[]"),
    ("the guard blocks a command that is not a string", json.dumps({"tool_input": {"command": 5}})),
    ("the guard blocks a command that is a list", json.dumps({"tool_input": {"command": ["git", "push", "-f"]}})),
    ("the guard blocks a payload without a command", json.dumps({"cwd": "/", "tool_input": {"cmd": "git push -f"}})),
    ("the guard blocks a payload without tool_input", json.dumps({"cwd": "/", "command": "git push -f"})),
    ("the guard blocks a null tool_input", json.dumps({"cwd": "/", "tool_input": None})),
    ("the guard blocks a tool_input that is a string", json.dumps({"cwd": "/", "tool_input": "git push -f"})),
    ("the guard blocks a cwd that is not a string", json.dumps({"cwd": 5, "tool_input": {"command": "git status"}})),
    ("the guard blocks an empty cwd", json.dumps({"cwd": "", "tool_input": {"command": "git status"}})),
]
EXPECTED = [(2, repo, command) for repo, command in BLOCKED] + [(0, repo, command) for repo, command in ALLOWED]


def run(*args, cwd, env=None, check=True, **kwargs):
    result = subprocess.run([str(a) for a in args], cwd=cwd, env=env or ENV, capture_output=True, text=True, **kwargs)
    if check and result.returncode != 0:
        raise AssertionError(f"{' '.join(map(str, args))} exited {result.returncode}:\n{result.stdout}{result.stderr}")
    return result


def git(*args, cwd):
    return run("git", *args, cwd=cwd).stdout.strip()


def take_kit(checkout):
    for path in KIT_PATHS:
        shutil.copytree(ROOT / path, checkout / ".agent-kit" / path, ignore=shutil.ignore_patterns("__pycache__"))


def payload(shape, command, cwd):
    data = json.loads(json.dumps(shape))
    data["cwd"] = str(cwd)
    data["tool_input"]["command"] = command
    return json.dumps(data)


def claude(session, command, cwd, env=None):
    """The settings' hook command, run as Claude Code runs it: in the session checkout, with
    CLAUDE_PROJECT_DIR at it, on a payload whose cwd is where the agent works."""
    return run("sh", "-c", CLAUDE_HOOK, cwd=session, input=payload(CLAUDE_PAYLOAD, command, cwd),
               env=dict(env or ENV, CLAUDE_PROJECT_DIR=str(session)), check=False)


def codex(command, cwd, env=None):
    """The Codex hook command, run as Codex runs it: in the session's cwd."""
    return run("sh", "-c", CODEX_HOOK, cwd=cwd, input=payload(CODEX_PAYLOAD, command, cwd), env=env, check=False)


def cwd_form(guard, command, cwd, env=None):
    """The form for another agent's pre-command hook."""
    return run(guard, "--cwd", cwd, "--", command, cwd=ROOT, env=env, check=False)


def wrong_verdicts(cases, verdict):
    """A line per case whose exit differs from the expected 2 (blocked) or 0 (allowed)."""
    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(lambda case: verdict(case[2], case[1]), cases))
    out = []
    for (want, repo, command), result in zip(cases, results):
        if result.returncode != want:
            out.append(f"({repo}) expected {'blocked' if want == 2 else 'allowed'}, exit {result.returncode}: "
                       f"{command!r}\n     {result.stderr.strip()}")
    return out


def setUpModule():
    global TMP, SESSION, CASES, LINKED
    TMP = Path(tempfile.mkdtemp(prefix="agent-kit-guard.")).resolve()
    SESSION = TMP / "session"
    git("init", "-q", "-b", "park", SESSION, cwd=TMP)
    take_kit(SESSION)
    CASES = TMP / "cases"
    CASES.mkdir()
    for name, branch in BRANCHES.items():
        git("init", "-q", "-b", branch, CASES / name, cwd=CASES)
        take_kit(CASES / name)
    # The same checkouts as linked worktrees of one repository whose commit holds the kit.
    LINKED = TMP / "linked"
    primary = LINKED / "primary"
    git("init", "-q", "-b", "park", primary, cwd=TMP)
    take_kit(primary)
    git("add", "-A", cwd=primary)
    git("commit", "-q", "-m", "chore: take the agent kit", cwd=primary)
    for name, branch in BRANCHES.items():
        exists = git("branch", "--list", branch, cwd=primary)
        git("worktree", "add", "-q", "-f", *([] if exists else ["-b", branch]), f"../{name}",
            *([branch] if exists else []), cwd=primary)


def tearDownModule():
    shutil.rmtree(TMP)


class VerdictTest(unittest.TestCase):
    def test_every_case_keeps_its_verdict_for_a_claude_code_payload(self):
        failures = wrong_verdicts(EXPECTED, lambda command, repo: claude(SESSION, command, CASES / repo))
        self.assertEqual(failures, [], "\n".join(failures))

    def test_every_case_keeps_its_verdict_for_a_codex_payload(self):
        failures = wrong_verdicts(EXPECTED, lambda command, repo: codex(command, CASES / repo))
        self.assertEqual(failures, [], "\n".join(failures))

    def test_every_case_keeps_its_verdict_in_the_cwd_form(self):
        guard = SESSION / GUARD
        failures = wrong_verdicts(EXPECTED, lambda command, repo: cwd_form(guard, command, CASES / repo))
        self.assertEqual(failures, [], "\n".join(failures))

    def test_every_case_keeps_its_verdict_when_run_from_a_linked_worktree(self):
        primary = LINKED / "primary"
        failures = wrong_verdicts(EXPECTED, lambda command, repo: claude(primary, command, LINKED / repo))
        failures += wrong_verdicts(EXPECTED, lambda command, repo: codex(command, LINKED / repo))
        self.assertEqual(failures, [], "\n".join(failures))

    def test_the_guard_refuses_the_override_variable_in_an_agents_command_and_ignores_it_in_its_own_environment(self):
        for command in (f"{OVERRIDE}=1 git push origin main", f"export {OVERRIDE}=1", f"env {OVERRIDE}=1 git commit -m x"):
            with self.subTest(command=command):
                result = claude(SESSION, command, CASES / "feature")
                self.assertEqual(result.returncode, 2)
                self.assertIn(f"{OVERRIDE} is the user's override of the git hooks", result.stderr)
        result = claude(SESSION, "git push origin main", CASES / "feature", env=dict(ENV, **{OVERRIDE: "1"}))
        self.assertEqual(result.returncode, 2, result.stderr)

    def test_a_block_names_the_reason_and_the_deciding_guard_on_stderr(self):
        result = codex("git rebase main", CASES / "feature")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stderr.strip(), f"Blocked by {CASES / 'feature' / GUARD}: git rebase rewrites "
                                                "history; use git revert (AGENTS.md, Git).")


class FailureTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=TMP))

    def test_the_guard_blocks_input_it_cannot_read(self):
        for sentence, text in FAILS_CLOSED:
            with self.subTest(sentence):
                result = run(SESSION / GUARD, cwd=SESSION, input=text, check=False)
                self.assertEqual(result.returncode, 2)
                self.assertIn("fails closed", result.stderr)
        for args in (["--cwd", str(SESSION)], ["--cwd", str(SESSION), "--", "git status", "extra"], ["--cmd", "x"]):
            with self.subTest(args=args):
                result = run(SESSION / GUARD, *args, cwd=SESSION, check=False)
                self.assertEqual(result.returncode, 2)
                self.assertIn("usage: guard-git-command", result.stderr)

    def test_the_guard_blocks_a_command_when_its_own_run_fails(self):
        broken = self.dir / "broken"
        git("init", "-q", "-b", "park", broken, cwd=self.dir)
        take_kit(broken)
        rules = broken / ".agent-kit" / "lib" / "agent_kit" / "guard.py"
        rules.write_text(rules.read_text() + "\n\ndef check(command, line):\n    raise RuntimeError('rules broke')\n")
        result = codex("git status", broken)
        self.assertEqual(result.returncode, 2)
        self.assertIn("the guard failed and fails closed (RuntimeError: rules broke)", result.stderr)
        rules.write_text("raise ImportError('lib broke')\n")
        result = codex("git status", broken)
        self.assertEqual(result.returncode, 2)
        self.assertIn("the guard failed and fails closed (ImportError: lib broke)", result.stderr)

    def test_the_guard_blocks_when_the_guard_it_hands_a_payload_to_exits_with_anything_but_0(self):
        target = self.dir / "target"
        git("init", "-q", "-b", "park", target, cwd=self.dir)
        guard = target / GUARD
        guard.parent.mkdir(parents=True)
        for body, want in (("exit 0", 0), ("exit 1", 2), ("echo refused >&2; exit 2", 2), ("exit 3", 2),
                           ("exit 127", 2), ("kill -9 $$", 2)):
            with self.subTest(body=body):
                guard.write_text(f"#!/bin/sh\ncat >/dev/null\n{body}\n")
                guard.chmod(0o755)
                result = claude(SESSION, "git status", target)
                self.assertEqual(result.returncode, want, result.stderr)
                if body == "exit 3":
                    self.assertIn(f"the guard {guard} exited 3", result.stderr)


class HandOffTest(unittest.TestCase):
    """One repository at two kit commits: the primary checkout at kit A, the worktree other/ at kit
    B, whose guard also refuses `echo kit-b-only`."""

    @classmethod
    def setUpClass(cls):
        cls.dir = Path(tempfile.mkdtemp(dir=TMP))
        cls.a, cls.b = cls.dir / "primary", cls.dir / "other"
        git("init", "-q", "-b", "park", cls.a, cwd=cls.dir)
        take_kit(cls.a)
        git("add", "-A", cwd=cls.a)
        git("commit", "-q", "-m", "chore: take kit A", cwd=cls.a)
        git("worktree", "add", "-q", "-b", "kit-b", "../other", cwd=cls.a)
        rules = cls.b / ".agent-kit" / "lib" / "agent_kit" / "guard.py"
        rules.write_text(rules.read_text() + "\n\n_check = check\n\n\ndef check(command, line):\n"
                         "    return 'kit B refuses it' if 'kit-b-only' in command else _check(command, line)\n")
        (cls.b / "sub").mkdir()
        git("add", "-A", cwd=cls.b)
        git("commit", "-q", "-m", "chore: take kit B", cwd=cls.b)
        cls.outside = cls.dir / "outside"
        cls.outside.mkdir()
        cls.prekit = cls.dir / "prekit"
        git("init", "-q", "-b", "park", cls.prekit, cwd=cls.dir)

    def assert_decided_by(self, result, checkout, blocked=True):
        self.assertEqual(result.returncode, 2 if blocked else 0, result.stderr)
        if blocked:
            self.assertIn(f"Blocked by {checkout / GUARD}: kit B refuses it", result.stderr)

    def test_a_payload_whose_cwd_is_in_another_checkout_goes_to_that_checkouts_guard_which_decides(self):
        self.assert_decided_by(claude(self.a, "echo kit-b-only", self.b / "sub"), self.b)
        self.assert_decided_by(cwd_form(self.a / GUARD, "echo kit-b-only", self.b), self.b)
        self.assert_decided_by(claude(self.b, "echo kit-b-only", self.a), self.a, blocked=False)
        self.assert_decided_by(cwd_form(self.b / GUARD, "echo kit-b-only", self.a), self.a, blocked=False)
        self.assert_decided_by(codex("echo kit-b-only", self.b / "sub"), self.b)

    def test_the_called_guard_decides_for_a_cwd_outside_a_repository_or_in_a_checkout_without_the_guard(self):
        for cwd in (self.outside, self.prekit):
            with self.subTest(cwd=cwd.name):
                self.assert_decided_by(claude(self.b, "echo kit-b-only", cwd), self.b)
                self.assert_decided_by(cwd_form(self.b / GUARD, "echo kit-b-only", cwd), self.b)
                self.assert_decided_by(claude(self.a, "echo kit-b-only", cwd), self.a, blocked=False)

    def test_the_codex_hook_command_finds_no_guard_in_a_checkout_without_one(self):
        self.assertEqual(codex("git push -f", self.prekit).returncode, 127)


if __name__ == "__main__":
    unittest.main()
