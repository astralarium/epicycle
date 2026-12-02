"""The agent guard's rules: blocks an agent's git mistakes: rewriting history, discarding work,
changing main and skipping the hooks (bin/guard-git-command).

Reads ordinary shell: operators, quotes, comments, redirections and heredocs. Heredoc bodies and
command substitutions are data. `cd`, `pushd`, `popd`, subshells and `git -C` set the checkout a
git command acts on; a git command acting on a checkout without .agent-kit/ runs unguarded. A
whole command `bash -lc '<script>'`, the shape Codex sends, reads as its script.

Scope: an agent's mistakes. A command written to get around the guard is out of scope; branch
protection on the remote and PR review are the backstop. Edits to the guard, the hooks and the
agent settings ask the user (the ask entries of .claude/settings.json).

A payload goes to the guard of the checkout holding its cwd, which decides: an agent can work in
another checkout or worktree than the one whose copy its hook calls. The called copy decides when
cwd is outside a repository or in a checkout without the guard. Any failure blocks.
"""

import fnmatch
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from . import config

PROTECTED = config.PROTECTED_BRANCH
PROTECTED_REF = f"refs/heads/{PROTECTED}"
# Lifts the refusals of the git hooks; set by the user alone.
OVERRIDE = config.OVERRIDE
OVERRIDE_REASON = f"{OVERRIDE} is the user's override of the git hooks"
KIT = ".agent-kit"
# The core.hooksPath the setup command sets.
HOOKS_PATH = ".agent-kit/hooks"
HOOKS_PATH_REASON = f"setting core.hooksPath to anything but {HOOKS_PATH} skips the git hooks"
# git's false values for a boolean setting.
FALSE = {"false", "no", "off", "0"}
OPERATOR_CHARS = ";<>|&"
REDIRECT = re.compile(r"&?[<>]+[&|-]?")
HEREDOC = re.compile(r"(?<!<)<<-?$")
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.DOTALL)
# Options of cd, pushd and popd ahead of the directory.
CD_OPTIONS = re.compile(r"-[LPe@n]+")
# Shells of a whole command `<shell> -lc <script>`.
SHELLS = {"bash", "sh", "zsh"}
# Words ahead of the command they run.
KEYWORDS = {"if", "then", "do", "else", "elif", "while", "until", "!", "{", "time", "nohup"}
# Options of timeout that take a separate value; a duration follows the options.
TIMEOUT_VALUE_OPTIONS = {"-s", "--signal", "-k", "--kill-after"}
# Builtins that set the variables their arguments name.
DECLARATIONS = {"export", "declare", "typeset", "readonly", "local"}
# git options before the subcommand that take a separate value.
GIT_VALUE_OPTIONS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env",
                     "--super-prefix", "--attr-source"}
COMMIT_VALUE_OPTIONS = {"--message", "--file", "--author", "--date", "--template", "--reuse-message",
                        "--reedit-message", "--fixup", "--squash", "--trailer", "--cleanup",
                        "--pathspec-from-file"}
# Short commit options whose value is the rest of the cluster, else the next word.
COMMIT_VALUE_FLAGS = "mFCct"
# Short commit options whose optional value is the rest of the cluster.
COMMIT_ATTACHED_FLAGS = "Su"
PUSH_BLOCKED = {
    "--force": "force-pushes",
    "--force-with-lease": "force-pushes",
    "--force-if-includes": "force-pushes",
    "--delete": "deletes remote branches",
    "--prune": "deletes remote branches",
    "--mirror": "pushes every ref, main included",
    "--all": "pushes every branch, main included",
    "--branches": "pushes every branch, main included",
    "--no-verify": "skips the hooks",
}
PUSH_VALUE_OPTIONS = {"--repo", "--receive-pack", "--exec", "--push-option"}
# Short pull options whose value is the rest of the cluster, else the next word.
PULL_VALUE_FLAGS = "sXjS"
BRANCH_MODES = {"m": "--move", "M": "--move", "c": "--copy", "C": "--copy", "d": "--delete",
                "D": "--delete", "f": "--force"}
BRANCH_VALUE_OPTIONS = {"--set-upstream-to", "--contains", "--no-contains", "--merged",
                        "--no-merged", "--points-at", "--sort", "--format"}
CONFIG_READS = {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list"}
CONFIG_UNSETS = {"--unset", "--unset-all"}
CONFIG_VALUE_OPTIONS = {"--file", "--blob", "--type", "--default", "--comment", "--value"}
CONFIG_SUBCOMMANDS = {"get": "read", "list": "read", "set": "set", "unset": "unset"}


def scan(text, i=0, nested=False):
    """Splits shell text from `i` into (text, is_operator) tokens; heredoc bodies drop out.

    Quoted text and substitutions stay inside their word. Inside `$(`, stops after its closing
    parenthesis. Returns the tokens and the index after the scanned text.
    """
    tokens, delimiters = [], []
    state = {"word": "", "in_word": False, "quoted": False, "delimiter": False}

    def add(value, quoted=False):
        state["word"] += value
        state["in_word"] = True
        state["quoted"] = state["quoted"] or quoted

    def finish():
        if state["in_word"]:
            tokens.append((state["word"], False))
            if state["delimiter"]:
                delimiters.append(state["word"])
                state["delimiter"] = False
        state.update(word="", in_word=False, quoted=False)

    depth = 0
    while i < len(text):
        char = text[i]
        if char == "\\":
            if text[i + 1:i + 2] != "\n":
                add(text[i + 1:i + 2], quoted=True)
            i += 2
        elif char == "'":
            end = text.find("'", i + 1)
            end = len(text) if end < 0 else end
            add(text[i + 1:end], quoted=True)
            i = end + 1
        elif char == '"' or text.startswith(("$'", '$"'), i):
            closer = text[i + 1] if char == "$" else char
            i, value = quoted(text, i + (2 if char == "$" else 1), closer)
            add(value, quoted=True)
        elif char in "$`" and (end := substitution(text, i)) is not None:
            add(text[i:end])
            i = end
        elif char == "#" and not state["in_word"]:
            end = text.find("\n", i)
            i = len(text) if end < 0 else end
        elif char == "\n":
            finish()
            tokens.append(("\n", True))
            i = heredoc_end(text, i + 1, delimiters)
            delimiters.clear()
        elif char in " \t\r":
            finish()
            i += 1
        elif char == "(":
            finish()
            end = arithmetic(text, i + 2) if text.startswith("((", i) else None
            if end is None:
                depth += 1
                tokens.append(("(", True))
                i += 1
            else:
                tokens.append(("((", True))
                i = end
        elif char == ")":
            finish()
            if nested and depth == 0:
                return tokens, i + 1
            depth -= 1
            tokens.append((")", True))
            i += 1
        elif char in OPERATOR_CHARS:
            descriptor = state["in_word"] and not state["quoted"] and state["word"].isdigit()
            start = i
            while i < len(text) and text[i] in OPERATOR_CHARS:
                i += 1
            if text[start:i].endswith("<<") and text[i:i + 1] == "-":
                i += 1
            operator = text[start:i]
            if descriptor and REDIRECT.fullmatch(operator):
                state.update(word="", in_word=False, quoted=False)
            finish()
            tokens.append((operator, True))
            state["delimiter"] = bool(HEREDOC.search(operator))
        else:
            add(char)
            i += 1
    finish()
    return tokens, i


def quoted(text, i, closer):
    """Reads `"…"` (closer `"`) or `$'…'` (closer `'`) text from `i`.

    Returns the index after the closer and the text, substitutions as written.
    """
    escapes = '"\\$`\n' if closer == '"' else None
    value = ""
    while i < len(text) and text[i] != closer:
        if text[i] == "\\" and i + 1 < len(text) and (escapes is None or text[i + 1] in escapes):
            value += "" if text[i + 1] == "\n" else text[i + 1]
            i += 2
        elif closer == '"' and text[i] in "$`" and (end := substitution(text, i)) is not None:
            value, i = value + text[i:end], end
        else:
            value, i = value + text[i], i + 1
    return i + 1, value


def substitution(text, i):
    """The index after the `$((`, `$(` or backtick substitution at `i`, or None."""
    if text.startswith("$((", i):
        end = arithmetic(text, i + 3)
        if end is not None:
            return end
    if text.startswith("$(", i):
        return scan(text, i + 2, nested=True)[1]
    if text.startswith("`", i):
        i += 1
        while i < len(text) and text[i] != "`":
            i += 2 if text[i] == "\\" else 1
        return i + 1
    return None


def arithmetic(text, i):
    """The index after the `((…))` whose body starts at `i`; None unless it closes with `))`."""
    depth = 2
    while i < len(text):
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if depth == 0:
                return i + 1 if text[i - 1] == ")" else None
        i += 1
    return None


def heredoc_end(text, i, delimiters):
    """The index after the bodies, starting at `i`, of the heredocs ending at `delimiters`."""
    for delimiter in delimiters:
        while i < len(text):
            end = text.find("\n", i)
            end = len(text) if end < 0 else end
            line, i = text[i:end], end + 1
            if line.strip() == delimiter:
                break
    return min(i, len(text))


def segments(tokens):
    """Splits tokens into the words of each simple command, with each subshell's `(` and `)`
    between them; redirection targets drop out."""
    words, redirect = [], False
    for token, is_operator in tokens:
        if is_operator and REDIRECT.fullmatch(token):
            redirect = True
        elif is_operator:
            if words:
                yield words
            if token in ("(", ")"):
                yield token
            words, redirect = [], False
        elif redirect:
            redirect = False
        else:
            words.append(token)
    if words:
        yield words


def codex_script(tokens):
    """The script of a whole command `<shell> -lc <script>` or `<shell> -c <script>`, or None."""
    if any(is_operator and token != "\n" for token, is_operator in tokens):
        return None
    words = [token for token, is_operator in tokens if not is_operator]
    if len(words) == 3 and os.path.basename(words[0]) in SHELLS and words[1] in ("-c", "-lc"):
        return words[2]
    return None


def option_name(word):
    return word.partition("=")[0]


def git_output(directory, *args):
    result = subprocess.run(["git", "-C", directory, *args], capture_output=True, text=True,
                            env=config.project_env())
    return result.stdout.strip() if result.returncode == 0 else None


class Line:
    """State a command line carries from one command to the next."""

    def __init__(self, cwd):
        self.cwd = cwd
        # The directory `cd -` returns to; None until a cd in the line.
        self.oldpwd = None
        # The pushd stack, top last.
        self.dirs = []
        # (cwd, oldpwd, dirs) at each open subshell, which its `)` restores.
        self.subshells = []
        # directory -> branch checked out there, after switches in the line.
        self.branches = {}
        self.previous = {}
        # directory -> whether the guard's rules apply to git commands acting there.
        self.guarded = {}

    def enter(self):
        self.subshells.append((self.cwd, self.oldpwd, list(self.dirs)))

    def leave(self):
        if self.subshells:
            self.cwd, self.oldpwd, self.dirs = self.subshells.pop()

    def change_directory(self, name, args):
        """Follows `cd`, `pushd` or `popd` with `args`; leaves cwd alone where it cannot tell."""
        operands = list(args)
        while operands and CD_OPTIONS.fullmatch(operands[0]):
            operands.pop(0)
        operands = operands[1:] if operands[:1] == ["--"] else operands
        target = operands[0] if operands else None
        if target is not None and target.startswith(("+", "-")) and target != "-":
            return
        if name == "popd":
            if target is None and self.dirs:
                self.move(self.dirs.pop())
            return
        if target == "-":
            if self.oldpwd is not None:
                self.move(self.oldpwd)
            return
        if target is None:
            if name == "cd":
                self.move(os.path.expanduser("~"))
            return
        if name == "pushd":
            self.dirs.append(self.cwd)
        self.move(os.path.join(self.cwd, os.path.expanduser(target)))

    def move(self, directory):
        self.oldpwd, self.cwd = self.cwd, directory


class Repo:
    """The checkout one git invocation acts on."""

    def __init__(self, line, directory):
        self.line, self.directory = line, directory
        self.key = os.path.realpath(directory)

    def git(self, *args):
        return git_output(self.directory, *args)

    def guarded(self):
        """False in a checkout without .agent-kit/; true elsewhere, outside a repository included."""
        if self.key not in self.line.guarded:
            top = self.git("rev-parse", "--show-toplevel")
            self.line.guarded[self.key] = not top or os.path.exists(os.path.join(top, KIT))
        return self.line.guarded[self.key]

    def branch(self):
        """The checked-out branch; empty when detached or outside a repository."""
        if self.key not in self.line.branches:
            self.line.branches[self.key] = self.git("branch", "--show-current") or ""
        return self.line.branches[self.key]

    def previous_branch(self):
        """The branch `git switch -` returns to."""
        if self.key in self.line.previous:
            return self.line.previous[self.key]
        return self.git("rev-parse", "--abbrev-ref", "@{-1}") or ""

    def is_local_branch(self, name):
        return self.git("show-ref", "--verify", "--quiet", f"refs/heads/{name}") is not None

    def switch(self, name):
        previous = self.branch()
        self.line.branches[self.key] = name
        self.line.previous[self.key] = previous

    def rename(self, name):
        self.line.branches[self.key] = name


def check_commit(rest):
    words = iter(rest)
    for word in words:
        if word == "--":
            break
        if word.startswith("--"):
            if word == "--no-verify":
                return "git commit --no-verify skips the hooks"
            if "=" not in word and word in COMMIT_VALUE_OPTIONS:
                next(words, None)
        elif word.startswith("-") and len(word) > 1:
            for index, flag in enumerate(word[1:], 1):
                if flag == "n":
                    return "git commit -n skips the hooks"
                if flag in COMMIT_VALUE_FLAGS:
                    if index == len(word) - 1:
                        next(words, None)
                    break
                if flag in COMMIT_ATTACHED_FLAGS:
                    break
    return None


def remote_ref(name):
    """The full ref git resolves a push destination to."""
    if name.startswith("refs/"):
        return name
    return f"refs/{name}" if name.startswith("heads/") else f"refs/heads/{name}"


def check_push(rest, repo):
    positional, words, remote_option = [], iter(rest), False
    for word in words:
        if word == "--":
            positional.extend(words)
        elif word.startswith("--"):
            name = option_name(word)
            if name in PUSH_BLOCKED:
                return f"git push {name} {PUSH_BLOCKED[name]}"
            remote_option = remote_option or name == "--repo"
            if "=" not in word and name in PUSH_VALUE_OPTIONS:
                next(words, None)
        elif word.startswith("-") and len(word) > 1:
            for index, flag in enumerate(word[1:], 1):
                if flag == "f":
                    return "git push -f force-pushes"
                if flag == "d":
                    return "git push -d deletes remote branches"
                if flag == "o":
                    if index == len(word) - 1:
                        next(words, None)
                    break
        else:
            positional.append(word)
    refspecs = (positional if remote_option else positional[1:]) or ["HEAD"]
    for refspec in refspecs:
        if refspec.startswith("+"):
            return "a +refspec force-pushes"
        source, colon, target = refspec.partition(":")
        if colon and not source:
            return "a :refspec deletes the remote branch"
        target = target if colon else source
        if target in ("HEAD", "@"):
            target = repo.branch()
        if target and fnmatch.fnmatchcase(PROTECTED_REF, remote_ref(target)):
            return f"pushing to {PROTECTED} is the user's call"
    return None


def check_pull(rest):
    for word in rest:
        if word == "--":
            break
        if word.startswith("--"):
            if option_name(word) == "--rebase" and word.partition("=")[2].lower() != "false":
                return "git pull --rebase rewrites history; use git pull or git merge"
        elif word.startswith("-") and len(word) > 1:
            for flag in word[1:]:
                if flag == "r":
                    return "git pull -r rewrites history; use git pull or git merge"
                if flag in PULL_VALUE_FLAGS:
                    break
    return None


def check_switch(command, rest, repo, create_flags, create_options, takes_paths):
    """git switch or checkout: blocks landing on main and records the branch it lands on."""
    created, detached, paths, positional, words = None, False, False, [], iter(rest)
    discards = f"git {command} --force discards work; commit or stash it first"
    for word in words:
        if word == "--":
            remaining = list(words)
            paths = takes_paths and bool(remaining)
            positional.extend([] if takes_paths else remaining)
        elif word.startswith("--"):
            name = option_name(word)
            if name in create_options:
                created = word.partition("=")[2] or next(words, None)
            elif name in ("--force", "--discard-changes"):
                return discards
            detached = detached or name == "--detach"
            paths = paths or name == "--pathspec-from-file"
        elif word.startswith("-") and len(word) > 1:
            letters = word[1:]
            detached = detached or (not takes_paths and "d" in letters)
            for index, flag in enumerate(letters):
                if flag == "f":
                    return discards
                if flag in create_flags:
                    created = letters[index + 1:] or next(words, None)
                    break
        else:
            positional.append(word)
    if created is not None:
        if created == PROTECTED:
            return f"recreating {PROTECTED} is the user's call"
        repo.switch(created)
        return None
    if paths or not positional or (takes_paths and len(positional) > 1):
        return None
    target = repo.previous_branch() if positional[0] == "-" else positional[0]
    if detached:
        repo.switch("")
    elif target == PROTECTED:
        return f"checking out {PROTECTED} is the user's call; work on a feature branch"
    elif not takes_paths or repo.is_local_branch(target):
        repo.switch(target)
    return None


def check_branch(rest, repo):
    """git branch: blocks moving, copying onto, deleting or resetting main; records renames."""
    modes, positional, words = set(), [], iter(rest)
    for word in words:
        if word == "--":
            positional.extend(words)
        elif word.startswith("--"):
            name = option_name(word)
            if name in BRANCH_MODES.values():
                modes.add(name)
            elif "=" not in word and name in BRANCH_VALUE_OPTIONS:
                next(words, None)
        elif word.startswith("-") and len(word) > 1:
            for index, flag in enumerate(word[1:], 1):
                if flag == "u":
                    if index == len(word) - 1:
                        next(words, None)
                    break
                if flag in BRANCH_MODES:
                    modes.add(BRANCH_MODES[flag])
        else:
            positional.append(word)
    touched = []
    if "--move" in modes or "--copy" in modes:
        source, target = ([repo.branch()] + positional)[-2:] if positional else ("", "")
        touched = [target, source] if "--move" in modes else [target]
        if "--move" in modes and source == repo.branch() and target != PROTECTED:
            repo.rename(target)
    elif "--delete" in modes:
        touched = positional
    elif "--force" in modes:
        touched = positional[:1]
    if PROTECTED in touched:
        return f"changing the {PROTECTED} branch is the user's call"
    return None


def check_worktree(rest):
    if rest[:1] != ["add"]:
        return None
    created, detached, positional, words = None, False, [], iter(rest[1:])
    for word in words:
        if word == "--":
            positional.extend(words)
        elif word.startswith("--"):
            detached = detached or word == "--detach"
            if word == "--reason":
                next(words, None)
        elif word.startswith("-") and len(word) > 1:
            for index, flag in enumerate(word[1:], 1):
                if flag in "bB":
                    created = word[index + 1:] or next(words, None)
                    break
                detached = detached or flag == "d"
        else:
            positional.append(word)
    if created is not None:
        branch = created
    elif detached or not positional:
        branch = None
    else:
        branch = positional[1] if len(positional) > 1 else os.path.basename(os.path.normpath(positional[0]))
    if branch == PROTECTED:
        return f"checking out {PROTECTED} in a worktree is the user's call"
    return None


def check_update_ref(rest, repo):
    positional, words = [], iter(rest)
    for word in words:
        if word == "-m":
            next(words, None)
        elif not word.startswith("-"):
            positional.append(word)
    ref = (positional or [""])[0]
    if ref == "HEAD" and "--no-deref" not in rest:
        ref = f"refs/heads/{repo.branch()}"
    if ref == PROTECTED_REF:
        return f"moving {PROTECTED} is the user's call"
    return None


def check_clean(rest):
    for word in rest:
        if word == "--":
            break
        if word == "--force":
            return "git clean --force deletes untracked files"
        if word.startswith("-") and not word.startswith("--"):
            for flag in word[1:]:
                if flag == "f":
                    return "git clean -f deletes untracked files"
                if flag == "e":
                    break
    return None


def setting_reason(key, value):
    """Why setting config `key` to `value` (None: git's true) is blocked, or None."""
    key = key.lower()
    if key == "core.hookspath":
        return None if value is not None and os.path.normpath(value) == HOOKS_PATH else HOOKS_PATH_REASON
    if key == "pull.rebase" or fnmatch.fnmatchcase(key, "branch.*.rebase"):
        if value is None or value.lower() not in FALSE:
            return f"setting {key} makes git pull rebase, which rewrites history"
    return None


def check_config(rest):
    """git config: blocks setting core.hooksPath to anything but HOOKS_PATH or unsetting it, and
    setting git pull to rebase."""
    mode, positional, words = None, [], iter(rest)
    for word in words:
        name = option_name(word)
        if name in CONFIG_UNSETS:
            mode = "unset"
        elif name in CONFIG_READS or word == "-l":
            mode = mode or "read"
        elif word == "-f" or ("=" not in word and name in CONFIG_VALUE_OPTIONS):
            next(words, None)
        elif not word.startswith("-"):
            positional.append(word)
    if positional and positional[0] in CONFIG_SUBCOMMANDS:
        mode = CONFIG_SUBCOMMANDS[positional.pop(0)]
    if mode == "read" or len(positional) < (1 if mode == "unset" else 2):
        return None
    if mode == "unset":
        hooks = positional[0].lower() == "core.hookspath"
        return "unsetting core.hooksPath skips the git hooks" if hooks else None
    return setting_reason(positional[0], positional[1])


def check_git(args, line):
    directory, settings = line.cwd, []
    while args and args[0].startswith("-"):
        option, args = args[0], args[1:]
        name, has_value, value = option.partition("=")
        if not has_value and name in GIT_VALUE_OPTIONS and args:
            value, args = args[0], args[1:]
        if name == "-C":
            directory = os.path.join(directory, os.path.expanduser(value))
        if name == "-c":
            settings.append(value)
    repo = Repo(line, directory)
    if not repo.guarded():
        return None
    for setting in settings:
        key, has_value, value = setting.partition("=")
        reason = setting_reason(key, value if has_value else None)
        if reason:
            return reason
    if not args:
        return None
    sub, rest = args[0], args[1:]

    if sub == "commit":
        return check_commit(rest)
    if sub == "push":
        return check_push(rest, repo)
    if sub == "pull":
        return check_pull(rest)
    if sub == "switch":
        return check_switch(sub, rest, repo, "cC", ("--create", "--force-create", "--orphan"), False)
    if sub == "checkout":
        return check_switch(sub, rest, repo, "bB", ("--orphan",), True)
    if sub == "branch":
        return check_branch(rest, repo)
    if sub == "worktree":
        return check_worktree(rest)
    if sub == "update-ref":
        return check_update_ref(rest, repo)
    if sub == "config":
        return check_config(rest)
    if sub == "clean":
        return check_clean(rest)
    if sub == "stash" and next((word for word in rest if not word.startswith("-")), None) in ("drop", "clear"):
        return "git stash drop and clear discard work"
    if sub == "reset" and "--hard" in rest:
        return "git reset --hard discards work; use git revert"
    if sub == "rebase":
        return "git rebase rewrites history; use git revert"
    if sub == "merge" and repo.branch() == PROTECTED:
        return f"merging into {PROTECTED} is the user's call"
    return None


def check_gh(args):
    positional = [word for word in args if not word.startswith("-")]
    if "pr" in positional and positional[positional.index("pr") + 1:][:1] == ["merge"]:
        return "merging pull requests is the user's call"
    return None


def command_words(words):
    """The words of the command a simple command runs, and the variables assigned ahead of it."""
    assigned = []
    while words:
        word = words[0]
        if ASSIGNMENT.fullmatch(word):
            assigned.append(word.partition("=")[0])
        elif os.path.basename(word) == "env":
            words = words[1:]
            while words and words[0].startswith("-"):
                option, words = words[0], words[1:]
                if option == "--":
                    break
                if option in ("-u", "--unset") and words:
                    words = words[1:]
            continue
        elif os.path.basename(word) in ("timeout", "gtimeout"):
            words = words[1:]
            while words and words[0].startswith("-"):
                option, words = words[0], words[1:]
                if option == "--":
                    break
                if option in TIMEOUT_VALUE_OPTIONS and words:
                    words = words[1:]
        elif word == "command":
            if words[1:2] and words[1] in ("-v", "-V"):
                return [], assigned
            if words[1:2] == ["-p"]:
                words = words[1:]
        elif word not in KEYWORDS:
            break
        words = words[1:]
    return words, assigned


def check_words(words, line):
    words, assigned = command_words(words)
    if OVERRIDE in assigned:
        return OVERRIDE_REASON
    if not words:
        return None
    name, args = os.path.basename(words[0]), words[1:]
    if name in DECLARATIONS and any(option_name(word) == OVERRIDE for word in args):
        return OVERRIDE_REASON
    if name in ("cd", "pushd", "popd"):
        line.change_directory(name, args)
    if name == "git":
        return check_git(args, line)
    if name == "gh":
        return check_gh(args)
    return None


def check(command, line):
    """The reason to block `command`, or None."""
    tokens = scan(command)[0]
    script = codex_script(tokens)
    if script is not None:
        tokens = scan(script)[0]
    for segment in segments(tokens):
        if segment == "(":
            line.enter()
        elif segment == ")":
            line.leave()
        else:
            reason = check_words(segment, line)
            if reason:
                return reason
    return None


# --- the hook ---------------------------------------------------------------------------------

GUARD = Path(".agent-kit", "bin", "guard-git-command")
# Set on a hand-off: the receiving copy decides.
HANDED_OFF = "AGENT_KIT_GUARD_HANDED_OFF"
USAGE = "usage: guard-git-command < <PreToolUse payload> | guard-git-command --cwd <dir> -- <command>"


class Refusal(Exception):
    """The guard cannot read its input; it blocks."""


def read_payload(args, stdin):
    """(payload bytes, cwd, command) from a PreToolUse payload on stdin or `--cwd <dir> -- <command>`."""
    if args:
        if len(args) != 4 or args[0] != "--cwd" or args[2] != "--":
            raise Refusal(USAGE)
        cwd = os.path.abspath(args[1])
        payload = {"cwd": cwd, "tool_input": {"command": args[3]}}
        return json.dumps(payload).encode(), cwd, args[3]
    raw = stdin.read()
    try:
        payload = json.loads(raw)
    except ValueError as error:
        raise Refusal(f"the payload is not JSON ({error})")
    if not isinstance(payload, dict):
        raise Refusal("the payload is not a JSON object")
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        raise Refusal("tool_input is not a JSON object")
    command = tool_input.get("command")
    if not isinstance(command, str):
        raise Refusal("tool_input.command is not a string")
    cwd = payload.get("cwd", os.getcwd())
    if not isinstance(cwd, str) or not cwd:
        raise Refusal("cwd is not a directory name")
    return raw, cwd, command


def owning_guard(cwd):
    """The guard copy of the checkout holding cwd, or None outside a repository or without one."""
    top = git_output(cwd, "rev-parse", "--show-toplevel")
    if not top:
        return None
    guard = Path(top) / GUARD
    return guard if guard.is_file() and os.access(guard, os.X_OK) else None


def hand_off(guard, raw):
    """Runs `guard` on the payload; 0 allows, anything else blocks (exit 2)."""
    env = dict(config.project_env(), **{HANDED_OFF: "1"})
    try:
        status = subprocess.run([str(guard)], input=raw, env=env).returncode
    except OSError as error:
        print(f"Blocked: the guard {guard} cannot run ({error}).", file=sys.stderr)
        return 2
    if status not in (0, 2):
        print(f"Blocked: the guard {guard} exited {status}.", file=sys.stderr)
    return 0 if status == 0 else 2


def main(here, args, stdin):
    """The hook's exit status: 0 allows the command, 2 blocks it with the reason on stderr."""
    here = Path(here).resolve()
    try:
        raw, cwd, command = read_payload(args, stdin)
        if os.environ.get(HANDED_OFF) != "1":
            guard = owning_guard(cwd)
            if guard is not None and guard.resolve() != here:
                return hand_off(guard, raw)
        reason = check(command, Line(cwd))
    except Refusal as error:
        reason = f"the guard cannot read its input and fails closed ({error})"
    except Exception as error:
        reason = f"the guard failed and fails closed ({type(error).__name__}: {error})"
    if reason:
        print(f"Blocked by {here}: {reason} (AGENTS.md, Git).", file=sys.stderr)
        return 2
    return 0
