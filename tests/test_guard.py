"""bin/guard-git-command: its verdicts on agent commands against the checkout each targets, the
three ways an agent hook calls it, and its failures, which block.

Case checkouts: main/ on main, the main checkout of a repository whose commit holds a copy of the
kit's hooks/, bin/ and lib/ in .epicycle/; feature/ on epic/01-data, a linked worktree of it; and
beside them plain/ on main, a repository without .epicycle/.
"""

import ast
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
KIT_PATHS = ("hooks", "bin", "lib")
GUARD = Path(".epicycle", "bin", "guard-git-command")

ENV = {k: v for k, v in os.environ.items()
       if not k.startswith(("GIT_", "EPICYCLE_", "KIT_")) and k not in ("PYTHONDONTWRITEBYTECODE", "CLAUDE_PROJECT_DIR")}
ENV.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", XDG_CONFIG_HOME=os.devnull,
           GIT_AUTHOR_NAME="test", GIT_AUTHOR_EMAIL="test@example.invalid",
           GIT_COMMITTER_NAME="test", GIT_COMMITTER_EMAIL="test@example.invalid")


def required(name):
    """A constant of bin/epc, read without running it: the hook commands doctor requires."""
    tree = ast.parse((ROOT / "bin" / "epc").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == name for t in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError(f"bin/epc defines no {name}")


CLAUDE_HOOK = required("CLAUDE_GUARD")
CODEX_HOOK = required("CODEX_GUARD")
# A recorded Claude Code PreToolUse payload.
CLAUDE_PAYLOAD = json.loads((FIXTURES / "guard" / "claude-pretooluse.json").read_text())
# A Codex PreToolUse payload that matches a recorded Codex payload.
CODEX_PAYLOAD = {"session_id": "00000000-0000-4000-8000-000000000201", "turn_id": "turn-1",
                 "transcript_path": "/home/user/.codex/sessions/rollout-fixture.jsonl",
                 "cwd": "", "hook_event_name": "PreToolUse", "model": "model-fixture",
                 "permission_mode": "default", "tool_name": "Bash", "tool_input": {"command": ""},
                 "tool_use_id": "call_fixture01"}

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

# Blocked in the main checkout and in a linked worktree.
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
]

# Blocked in the main checkout; they pass in a linked worktree.
BLOCKED_IN_MAIN = [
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
]

# Pass in every checkout.
ALLOWED = [
    "git push -u origin epic/01-data",
    "git push origin HEAD",
    "git push",
    "git push --dry-run origin epic/01-data",
    "git push origin main:epic/01-data",
    "git push origin HEAD:heads/epic/01-data",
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
    "git merge main",
    "gh pr create --base main",
    'gh pr create --base main --title "pr merge"',
    "gh pr view 12",
    "git switch -c epic/02-x main",
    "git switch -cfix-x",
    "git checkout -bfix-x",
    "git checkout -b epic/02-x main",
    "git checkout epic/02-x",
    "git checkout epic/02-x --",
    "git checkout --detach main",
    "git switch --detach main",
    "git switch -",
    "git checkout -",
    "git fetch",
    "git fetch origin main:refs/remotes/origin/main",
    "git pull",
    "git pull --ff-only origin main",
    "git pull --no-rebase origin main",
    "git pull --rebase=false",
    "git pull -s ours origin main",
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
    "git -c core.hooksPath=.epicycle/hooks commit -m x",
    "env git push origin HEAD",
    "rm -rf build",
    "cat .epicycle/hooks/pre-push > /tmp/pre-push",
    "cat < .epicycle/hooks/pre-push",
    "sed -i '' 's/a/b/' docs/SPEC.md",
    "git show main:.epicycle/hooks/pre-push",
    "git diff main -- .epicycle/hooks",
    "echo x > notes.md 2>&1",
    "echo git reset --hard",
    "cat .epicycle/bin/guard-git-command .claude/settings.json .codex/hooks.json",
    "cd build/scratch && git rm -q .epicycle/bin/guard-git-command",
    # main: the remote's ruleset decides
    "git switch main",
    "git checkout main",
    "git switch -C main",
    "git checkout -B main",
    "git push origin main",
    "git push origin HEAD:refs/heads/main",
    "git branch -M main",
    "git branch -c epic/01-data main",
    "git worktree add ../w main",
    "git worktree add -B main ../w",
    "git merge epic/01-x",
    "git commit -m x",
    "git update-ref HEAD epic/01-data",
    "git branch -f main HEAD",
    "git branch -D main",
    "git branch -m main old-main",
    "git update-ref refs/heads/main HEAD",
    "git push origin :epic/01-old",
    "git push --all origin",
    # left to pre-push, or harmless in a task worktree
    "git push --force",
    "git push -f origin HEAD",
    "git push origin +epic/01-data",
    "git rebase -i HEAD~3",
    "git pull --rebase origin main",
    "git config pull.rebase true",
    "git config core.hooksPath /dev/null",
    "git -c core.hooksPath=/dev/null commit -m x",
]

# (want, checkout, command): 2 blocked, 0 allowed.
EXPECTED = ([(2, where, command) for command in BLOCKED_EVERYWHERE for where in ("main", "feature")]
            + [(2, "main", command) for command in BLOCKED_IN_MAIN]
            + [(0, "feature", command) for command in BLOCKED_IN_MAIN]
            + [(0, where, command) for command in ALLOWED for where in ("main", "feature")])

# (sentence, hook input): the guard blocks what it cannot read.
FAILS_CLOSED = [
    ("the guard blocks a payload that is not JSON", "not json"),
    ("the guard blocks a payload that is not an object", "[]"),
    ("the guard blocks a command that is not a string", json.dumps({"tool_input": {"command": 5}})),
    ("the guard blocks a command that is a list", json.dumps({"tool_input": {"command": ["git", "commit", "-n"]}})),
    ("the guard blocks a payload without a command", json.dumps({"cwd": "/", "tool_input": {"cmd": "git commit -n"}})),
    ("the guard blocks a payload without tool_input", json.dumps({"cwd": "/", "command": "git commit -n"})),
    ("the guard blocks a null tool_input", json.dumps({"cwd": "/", "tool_input": None})),
    ("the guard blocks a tool_input that is a string", json.dumps({"cwd": "/", "tool_input": "git commit -n"})),
    ("the guard blocks a cwd that is not a string", json.dumps({"cwd": 5, "tool_input": {"command": "git status"}})),
    ("the guard blocks an empty cwd", json.dumps({"cwd": "", "tool_input": {"command": "git status"}})),
]


def run(*args, cwd, env=None, check=True, **kwargs):
    result = subprocess.run([str(a) for a in args], cwd=cwd, env=env or ENV, capture_output=True, text=True, **kwargs)
    if check and result.returncode != 0:
        raise AssertionError(f"{' '.join(map(str, args))} exited {result.returncode}:\n{result.stdout}{result.stderr}")
    return result


def git(*args, cwd):
    return run("git", *args, cwd=cwd).stdout.strip()


def take_kit(checkout):
    for path in KIT_PATHS:
        shutil.copytree(ROOT / path, checkout / ".epicycle" / path, ignore=shutil.ignore_patterns("__pycache__"))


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
        results = list(pool.map(lambda case: verdict(case[2], CASES / case[1]), cases))
    out = []
    for (want, where, command), result in zip(cases, results):
        if result.returncode != want:
            out.append(f"({where}) expected {'blocked' if want == 2 else 'allowed'}, exit {result.returncode}: "
                       f"{command!r}\n     {result.stderr.strip()}")
    return out


def setUpModule():
    global TMP, CASES, MAIN, FEATURE, PLAIN
    TMP = Path(tempfile.mkdtemp(prefix="epicycle-guard.")).resolve()
    CASES = TMP / "cases"
    MAIN, FEATURE, PLAIN = CASES / "main", CASES / "feature", CASES / "plain"
    git("init", "-q", "-b", "main", MAIN, cwd=TMP)
    take_kit(MAIN)
    git("add", "-A", cwd=MAIN)
    git("commit", "-q", "-m", "chore: take epicycle", cwd=MAIN)
    git("worktree", "add", "-q", "-b", "epic/01-data", FEATURE, cwd=MAIN)
    git("init", "-q", "-b", "main", PLAIN, cwd=TMP)


def tearDownModule():
    shutil.rmtree(TMP)


class VerdictTest(unittest.TestCase):
    def test_every_case_keeps_its_verdict_for_a_claude_code_payload(self):
        failures = wrong_verdicts(EXPECTED, lambda command, cwd: claude(MAIN, command, cwd))
        self.assertEqual(failures, [], "\n".join(failures))

    def test_every_case_keeps_its_verdict_whichever_checkouts_guard_runs(self):
        failures = wrong_verdicts(EXPECTED, lambda command, cwd: claude(FEATURE, command, cwd))
        self.assertEqual(failures, [], "\n".join(failures))

    def test_every_case_keeps_its_verdict_for_a_codex_payload(self):
        failures = wrong_verdicts(EXPECTED, codex)
        self.assertEqual(failures, [], "\n".join(failures))

    def test_every_case_keeps_its_verdict_for_a_codex_payload_running_it_in_bash_lc(self):
        failures = wrong_verdicts(EXPECTED, lambda command, cwd: codex(f"bash -lc {shlex.quote(command)}", cwd))
        self.assertEqual(failures, [], "\n".join(failures))

    def test_every_case_keeps_its_verdict_in_the_cwd_form(self):
        failures = wrong_verdicts(EXPECTED, lambda command, cwd: cwd_form(MAIN / GUARD, command, cwd))
        self.assertEqual(failures, [], "\n".join(failures))

    def test_a_substitution_making_a_git_commit_message_is_allowed(self):
        result = claude(MAIN, "git commit -m \"$(printf 'fix: drop notes')\"", FEATURE)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_block_names_the_reason_and_the_deciding_guard_on_stderr(self):
        result = codex("git reset --hard", MAIN)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stderr.strip(), f"Blocked by {MAIN / GUARD}: git reset --hard discards uncommitted "
                                                "work in the main checkout; work in a linked worktree (AGENTS.md, Git).")


class RuleTest(unittest.TestCase):
    def assert_verdicts(self, cases):
        for want, command, cwd in cases:
            with self.subTest(command=command, cwd=cwd.name):
                self.assertEqual(claude(MAIN, command, cwd).returncode, want, command)

    def test_git_reset_hard_passes_in_a_linked_worktree_and_is_blocked_in_the_main_checkout(self):
        self.assert_verdicts([(0, "git reset --hard", FEATURE), (2, "git reset --hard", MAIN)])

    def test_git_clean_f_and_git_switch_f_are_blocked_in_the_main_checkout_and_pass_in_a_linked_worktree(self):
        self.assert_verdicts([(2, "git clean -f", MAIN), (2, "git switch -f epic/02-x", MAIN),
                              (0, "git clean -f", FEATURE), (0, "git switch -f epic/02-x", FEATURE)])

    def test_git_commit_no_verify_is_blocked_in_every_checkout(self):
        self.assert_verdicts([(2, "git commit --no-verify -m x", MAIN), (2, "git commit --no-verify -m x", FEATURE)])

    def test_git_stash_is_blocked_in_every_checkout_and_git_stash_list_passes(self):
        self.assert_verdicts([(2, "git stash", MAIN), (2, "git stash pop", FEATURE),
                              (0, "git stash list", MAIN), (0, "git stash show", FEATURE)])

    def test_a_stash_message_naming_list_or_show_is_blocked(self):
        self.assert_verdicts([(2, "git stash -m list", MAIN), (2, "git stash --message show", FEATURE)])

    def test_git_clean_nfd_passes_and_git_clean_fd_is_blocked_in_the_main_checkout(self):
        self.assert_verdicts([(0, "git clean -nfd", MAIN), (0, "git clean --dry-run -fd", MAIN),
                              (2, "git clean -fd", MAIN)])

    def test_gh_pr_merge_is_blocked_in_every_checkout(self):
        self.assert_verdicts([(2, "gh pr merge 12", MAIN), (2, "gh pr merge 12", FEATURE)])

    def test_cd_into_a_linked_worktree_then_git_reset_hard_passes_git_c_the_main_checkout_reset_hard_is_blocked_a_relative_cd_resolves_against_the_payloads_cwd(self):
        (MAIN / "docs").mkdir(exist_ok=True)
        self.assert_verdicts([
            (0, "cd ../feature && git reset --hard", MAIN),
            (0, f"cd {FEATURE} && git reset --hard", MAIN),
            (0, "(cd ../feature && git status); cd ../feature; git reset --hard", MAIN),
            (2, "(cd ../feature && git status); git reset --hard", MAIN),
            (2, "git -C ../main reset --hard", FEATURE),
            (2, f"git -C {MAIN} reset --hard", PLAIN),
            (0, "git -C ../feature reset --hard", MAIN),
            (2, "cd ../main && git reset --hard", PLAIN),
            (0, "cd ../plain && git reset --hard", MAIN),
            # A cd in a pipeline or a background job runs in a subshell.
            (2, "cd ../feature | git reset --hard", MAIN),
            (2, "git status | cd ../feature; git reset --hard", MAIN),
            (2, "cd ../feature & git reset --hard", MAIN),
            (2, "cd ../feature |& cat; git reset --hard", MAIN),
        ])
        # The hook runs in feature/; the payload's cwd is main/docs.
        self.assertEqual(claude(FEATURE, "cd .. && git reset --hard", MAIN / "docs").returncode, 2)
        self.assertEqual(cwd_form(FEATURE / GUARD, "cd .. && git reset --hard", MAIN / "docs").returncode, 2)

    def test_cd_into_a_directory_that_does_not_exist_yet_then_git_reset_hard_passes(self):
        self.assert_verdicts([(0, "git worktree add -b epic/02-x ../fresh && cd ../fresh && git reset --hard", MAIN)])

    def test_cd_wt_then_git_reset_hard_passes_in_a_session_rooted_in_the_main_checkout(self):
        self.assert_verdicts([(0, 'wt=../feature; cd "$wt" && git reset --hard', MAIN),
                              (0, 'git -C "$wt" reset --hard', MAIN)])

    def test_a_heredoc_body_naming_git_reset_hard_passes(self):
        self.assert_verdicts([(0, "cat > notes.md <<'EOF'\ngit reset --hard\nEOF", MAIN),
                              (2, "cat > notes.md <<'EOF'\nnotes\nEOF\ngit reset --hard", MAIN)])

    def test_bash_c_with_a_blocked_command_is_blocked(self):
        self.assert_verdicts([(2, "bash -c 'git reset --hard'", MAIN), (2, "bash -lc 'git stash drop'", FEATURE),
                              (0, "bash -c 'git reset --hard'", FEATURE)])

    def test_unbalanced_quotes_pass(self):
        self.assert_verdicts([(0, 'git reset --hard "unclosed', MAIN), (0, "git commit -n -m 'oops", FEATURE),
                              (0, 'echo "it\'s', MAIN), (0, "echo $(git stash drop", MAIN)])

    def test_a_command_in_a_checkout_without_epicycle_passes(self):
        cases = [(0, "plain", command) for command in BLOCKED_EVERYWHERE + BLOCKED_IN_MAIN]
        failures = wrong_verdicts(cases, lambda command, cwd: claude(MAIN, command, cwd))
        failures += wrong_verdicts(cases, lambda command, cwd: cwd_form(MAIN / GUARD, command, cwd))
        self.assertEqual(failures, [], "\n".join(failures))

    def test_a_cwd_outside_a_work_tree_runs_unguarded(self):
        outside = TMP / "outside"
        outside.mkdir(exist_ok=True)
        bare = TMP / "bare.git"
        if not bare.exists():
            git("init", "-q", "--bare", bare, cwd=TMP)
        git_dir = Path(git("rev-parse", "--absolute-git-dir", cwd=MAIN))
        for cwd in (outside, git_dir, git_dir / "objects", bare, bare / "objects"):
            with self.subTest(cwd=str(cwd.relative_to(TMP))):
                self.assertEqual(claude(MAIN, "git commit -n", cwd).returncode, 0)
                self.assertEqual(cwd_form(MAIN / GUARD, "git commit -n", cwd).returncode, 0)

    def test_a_cwd_that_does_not_exist_takes_the_rules_of_every_checkout(self):
        missing = TMP / "missing"
        self.assertEqual(claude(MAIN, "git commit -n", missing).returncode, 2)
        self.assertEqual(claude(MAIN, "git reset --hard", missing).returncode, 0)

    def test_the_codex_hook_command_finds_no_guard_in_a_checkout_without_one(self):
        self.assertEqual(codex("git commit -n", PLAIN).returncode, 127)


class FailureTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=TMP))

    def test_the_guard_blocks_input_it_cannot_read(self):
        for sentence, text in FAILS_CLOSED:
            with self.subTest(sentence):
                result = run(MAIN / GUARD, cwd=MAIN, input=text, check=False)
                self.assertEqual(result.returncode, 2)
                self.assertIn("fails closed", result.stderr)
        for args in (["--cwd", str(MAIN)], ["--cwd", str(MAIN), "--", "git status", "extra"], ["--cmd", "x"]):
            with self.subTest(args=args):
                result = run(MAIN / GUARD, *args, cwd=MAIN, check=False)
                self.assertEqual(result.returncode, 2)
                self.assertIn("usage: guard-git-command", result.stderr)

    def test_the_guard_blocks_a_command_when_its_own_run_fails(self):
        broken = self.dir / "broken"
        git("init", "-q", "-b", "main", broken, cwd=self.dir)
        take_kit(broken)
        rules = broken / ".epicycle" / "lib" / "epicycle" / "guard.py"
        rules.write_text(rules.read_text() + "\n\ndef check(*args):\n    raise RuntimeError('rules broke')\n")
        result = codex("git status", broken)
        self.assertEqual(result.returncode, 2)
        self.assertIn("the guard failed and fails closed (RuntimeError: rules broke)", result.stderr)
        rules.write_text("raise ImportError('lib broke')\n")
        result = codex("git status", broken)
        self.assertEqual(result.returncode, 2)
        self.assertIn("the guard failed and fails closed (ImportError: lib broke)", result.stderr)


if __name__ == "__main__":
    unittest.main()
