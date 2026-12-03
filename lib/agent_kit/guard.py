"""The agent guard's rules: blocks shell commands that rewrite history, discard work, touch the
protected branch or skip the hooks (bin/guard-git-command).

Parses ordinary shell: operators, quotes, comments, redirections, heredocs (bodies are data; an
unquoted delimiter's body runs its substitutions), command and arithmetic substitution, wrapper
words, `sh -c`, `eval` and `find -exec`, each nested command in its wrapper's directory. Long
options match git's abbreviations.

Scope: an agent's git mistakes. A command written to get around the guard is out of scope;
branch protection on the remote is the backstop. Edits to the guard, the hooks and the agent
settings ask the user (the ask entries of .claude/settings.json).

A payload goes to the guard of the checkout holding its cwd, which decides: an agent can work
in another checkout or worktree than the one whose copy its hook calls. The called copy decides
when cwd is outside a repository or in a checkout without the guard. Any failure blocks.
"""

import fnmatch
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

from . import config

PROTECTED = config.PROTECTED_BRANCH
PROTECTED_REF = f"refs/heads/{PROTECTED}"
# Lifts the refusals of the git hooks; set by the user alone.
OVERRIDE = config.OVERRIDE
OPERATOR_CHARS = ";<>|&"
REDIRECT = re.compile(r"&?[<>]+[&|-]?")
HEREDOC = re.compile(r"(?<!<)<<-?$")
# Options of cd and pushd ahead of the directory.
CD_OPTIONS = re.compile(r"-[LPe@n]+")
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.DOTALL)
CONFIG_ENVIRONMENT = re.compile(r"GIT_CONFIG[A-Za-z0-9_]*=(.*)", re.DOTALL)
ANSI_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b",
                "f": "\f", "v": "\v"}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
# Builtins that set the variables their arguments name.
DECLARATIONS = {"export", "declare", "typeset", "readonly", "local", "let", "read", "printf",
                "mapfile", "readarray"}
FIND_ACTIONS = {"-exec", "-execdir", "-ok", "-okdir"}


class Wrapper(NamedTuple):
    """A word that runs the words after it."""

    # Options that take a separate value.
    values: frozenset = frozenset()
    # Options whose value is the command's working directory.
    chdir: frozenset = frozenset()
    # Options whose value is more words of the command.
    split: frozenset = frozenset()
    # Words between the options and the command.
    operands: int = 0


TIMEOUT = Wrapper(frozenset({"-s", "--signal", "-k", "--kill-after"}), operands=1)
WRAPPERS = {
    "env": Wrapper(frozenset({"-u", "--unset", "-P", "-C", "--chdir", "-S", "--split-string"}),
                   frozenset({"-C", "--chdir"}), frozenset({"-S", "--split-string"})),
    "exec": Wrapper(frozenset({"-a"})),
    "sudo": Wrapper(frozenset({"-u", "--user", "-g", "--group", "-C", "--close-from", "-D", "--chdir",
                               "-h", "--host", "-p", "--prompt", "-r", "--role", "-t", "--type",
                               "-T", "--command-timeout", "-U", "--other-user", "-R", "--chroot"}),
                    frozenset({"-D", "--chdir"})),
    "timeout": TIMEOUT,
    "gtimeout": TIMEOUT,
    "nice": Wrapper(frozenset({"-n", "--adjustment"})),
    "stdbuf": Wrapper(frozenset({"-i", "--input", "-o", "--output", "-e", "--error"})),
    "xargs": Wrapper(frozenset({"-a", "--arg-file", "-d", "--delimiter", "-E", "--eof", "-I", "-J",
                                "-L", "--max-lines", "-n", "--max-args", "-P", "--max-procs",
                                "-R", "-S", "-s", "--max-chars"})),
    **{word: Wrapper() for word in ("command", "builtin", "nohup", "time", "then", "do", "else",
                                    "elif", "if", "while", "until", "!", "{")},
}
# git options before the subcommand that take a separate value.
GIT_VALUE_OPTIONS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env",
                     "--super-prefix", "--attr-source"}
COMMIT_VALUE_OPTIONS = ("--message", "--file", "--author", "--date", "--template",
                        "--reuse-message", "--reedit-message", "--fixup", "--squash", "--trailer",
                        "--cleanup", "--pathspec-from-file")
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
PUSH_VALUE_OPTIONS = ("--repo", "--receive-pack", "--exec", "--push-option")
# git fetch options whose value is the next word unless joined with `=`.
FETCH_VALUE_OPTIONS = ("--depth", "--deepen", "--shallow-since", "--shallow-exclude", "--jobs",
                       "--upload-pack", "--negotiation-tip", "--refmap", "--server-option",
                       "--filter")
# Short fetch options whose value is the rest of the cluster, else the next word.
FETCH_VALUE_FLAGS = "jo"
# Short pull options whose value is the rest of the cluster, else the next word.
PULL_VALUE_FLAGS = "sXjS"
BRANCH_MODES = {"m": "--move", "M": "--move", "c": "--copy", "C": "--copy", "d": "--delete",
                "D": "--delete", "f": "--force"}
BRANCH_VALUE_OPTIONS = ("--set-upstream-to", "--contains", "--no-contains", "--merged",
                        "--no-merged", "--points-at", "--sort", "--format")
# Config keys (lowercase patterns) the guard and hooks rely on; reading them stays allowed.
PROTECTED_CONFIG = {
    "core.hookspath": "skips the git hooks",
    "pull.rebase": "makes git pull rebase",
    "branch.*.rebase": "makes git pull rebase",
    "clean.requireforce": "lets git clean delete files",
    "alias.*": "hides commands from the guard",
    "include.*": "loads config the guard cannot see",
    "includeif.*": "loads config the guard cannot see",
}
PROTECTED_SECTIONS = {pattern.partition(".")[0] for pattern in PROTECTED_CONFIG}
# Text in a GIT_CONFIG_* value that names a protected key.
PROTECTED_CONFIG_TEXT = ("hookspath", "rebase", "requireforce", "alias.", "include")
CONFIG_READS = ("--get", "--get-all", "--get-regexp", "--get-urlmatch", "--get-color",
                "--get-colorbool", "--list")
CONFIG_WRITES = ("--unset", "--unset-all", "--add", "--replace-all", "--edit", "--rename-section",
                 "--remove-section")
CONFIG_VALUE_OPTIONS = ("--file", "--blob", "--type", "--default", "--comment", "--value")
CONFIG_SUBCOMMANDS = {"get": False, "list": False, "set": True, "unset": True, "edit": True,
                      "rename-section": True, "remove-section": True}
OVERRIDE_REASON = f"{OVERRIDE} is the user's override of the git hooks"
HOOKS_PATH = "overriding core.hooksPath skips the git hooks"


def scan(text, i, substitutions, nested):
    """Splits shell text from `i` into (text, is_operator) tokens; heredoc bodies drop out.

    Quoted text stays inside its word. Appends the source of each command substitution to
    `substitutions`. Inside `$(`, stops after its closing parenthesis.
    Returns the tokens, the index after the scanned text, and whether a `)` closed it.
    """
    tokens, heredocs = [], []
    state = {"word": "", "in_word": False, "quoted": False, "delimiter": False}

    def add(value, quoted=False):
        state["word"] += value
        state["in_word"] = True
        state["quoted"] = state["quoted"] or quoted

    def finish():
        if state["in_word"]:
            tokens.append((state["word"], False))
            if state["delimiter"]:
                heredocs.append((state["word"], state["quoted"]))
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
        elif text.startswith("$'", i):
            i, value = ansi_c(text, i + 2)
            add(value, quoted=True)
        elif char == '"' or text.startswith('$"', i):
            i, value = expand(text, i + (1 if char == '"' else 2), substitutions, '"')
            add(value, quoted=True)
        elif char in "$`" and (end := substitution(text, i, substitutions)) is not None:
            add(text[i:end])
            i = end
        elif char == "#" and not state["in_word"]:
            end = text.find("\n", i)
            i = len(text) if end < 0 else end
        elif char == "\n":
            finish()
            tokens.append(("\n", True))
            i = heredoc_bodies(text, i + 1, heredocs, substitutions)
            heredocs.clear()
        elif char in " \t\r":
            finish()
            i += 1
        elif char == "(":
            finish()
            end = arithmetic(text, i + 2, substitutions) if text.startswith("((", i) else None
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
                return tokens, i + 1, True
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
    return tokens, i, False


def substitution(text, i, substitutions):
    """Consumes the `$((`, `$(` or backtick substitution at `i`; returns the index after it, or None."""
    if text.startswith("$((", i):
        end = arithmetic(text, i + 3, substitutions)
        if end is not None:
            return end
    if text.startswith("$(", i):
        _, end, closed = scan(text, i + 2, [], True)
        substitutions.append(text[i + 2:end - 1] if closed else text[i + 2:end])
        return end
    if text.startswith("`", i):
        inner, i = "", i + 1
        while i < len(text) and text[i] != "`":
            if text[i] == "\\" and text[i + 1:i + 2] in ("`", "\\", "$"):
                i += 1
            inner, i = inner + text[i], i + 1
        substitutions.append(inner)
        return i + 1
    return None


def arithmetic(text, i, substitutions):
    """The index after the `((…))` whose body starts at `i`; None unless it closes with `))`."""
    depth = 2
    while i < len(text):
        end = substitution(text, i, substitutions) if text[i] in "$`" else None
        if end is not None:
            i = end
            continue
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if depth == 0:
                return i + 1 if text[i - 1] == ")" else None
        i += 1
    return None


def expand(text, i, substitutions, closer):
    """Reads double-quoted text from `i` up to `closer` (None: the end), noting substitutions.

    Returns the index after the closer and the text.
    """
    value = ""
    while i < len(text) and text[i] != closer:
        if text[i] == "\\" and text[i + 1:i + 2] in ('"', "\\", "$", "`", "\n"):
            value += "" if text[i + 1] == "\n" else text[i + 1]
            i += 2
        elif text[i] in "$`" and (end := substitution(text, i, substitutions)) is not None:
            value, i = value + text[i:end], end
        else:
            value, i = value + text[i], i + 1
    return i + 1, value


def ansi_c(text, i):
    """Reads `$'…'` text from `i`; returns the index after the closing quote and the decoded text."""
    value = ""
    while i < len(text) and text[i] != "'":
        if text[i] == "\\" and i + 1 < len(text):
            escape = re.match(r"x[0-9A-Fa-f]{1,2}|[0-7]{1,3}", text[i + 1:])
            if escape:
                digits = escape.group()
                value += chr(int(digits[1:], 16) if digits[0] == "x" else int(digits, 8))
                i += 1 + len(digits)
            else:
                value += ANSI_ESCAPES.get(text[i + 1], text[i + 1])
                i += 2
        else:
            value, i = value + text[i], i + 1
    return i + 1, value


def heredoc_bodies(text, i, heredocs, substitutions):
    """Skips the bodies of `heredocs` from `i`; an unquoted delimiter's body runs its substitutions."""
    for delimiter, quoted in heredocs:
        lines = []
        while i < len(text):
            end = text.find("\n", i)
            end = len(text) if end < 0 else end
            line, i = text[i:end], end + 1
            if line.strip() == delimiter:
                break
            lines.append(line)
        if not quoted:
            expand("\n".join(lines), 0, substitutions, None)
    return min(i, len(text))


def segments(tokens):
    """Splits tokens into the words of each simple command; redirection targets drop out."""
    words, redirect = [], False
    for token, is_operator in tokens:
        if is_operator and REDIRECT.fullmatch(token):
            redirect = True
        elif is_operator:
            if words:
                yield words
            words, redirect = [], False
        elif redirect:
            redirect = False
        else:
            words.append(token)
    if words:
        yield words


def words_of(text):
    return [token for token, _ in scan(text, 0, [], False)[0]]


def is_option(word, option):
    """Whether `word` spells the long `option`, as an unambiguous abbreviation included."""
    name = word.partition("=")[0]
    return name == option or (len(name) >= 5 and option.startswith(name))


def find_option(word, options):
    """The first of `options` that `word` spells, or None."""
    return next((option for option in options if is_option(word, option)), None)


def git_output(directory, *args):
    result = subprocess.run(["git", "-C", directory, *args], capture_output=True, text=True,
                            env=config.project_env())
    return result.stdout.strip() if result.returncode == 0 else None


def protected_config(key):
    """Why setting config `key` is blocked, or None."""
    key = key.lower()
    return next((f"setting {key} {reason}" for pattern, reason in PROTECTED_CONFIG.items()
                 if fnmatch.fnmatchcase(key, pattern)), None)


class Line:
    """State a command line carries from one command to the next."""

    def __init__(self, cwd):
        self.cwd = cwd
        # (directory, git options) -> branch checked out there, after switches in the line.
        self.branches = {}
        self.previous = {}

    def at(self, cwd):
        """The line of a nested command running in `cwd`: its own directory, shared branch state."""
        nested = Line(cwd)
        nested.branches, nested.previous = self.branches, self.previous
        return nested


class Repo:
    """The repository one git invocation addresses."""

    def __init__(self, line, directory, options):
        self.line, self.directory, self.options = line, directory, options
        self.key = (os.path.realpath(directory), tuple(options))

    def git(self, *args):
        return git_output(self.directory, *self.options, *args)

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
            if is_option(word, "--no-verify"):
                return "git commit --no-verify skips the hooks"
            if "=" not in word and find_option(word, COMMIT_VALUE_OPTIONS):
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
            blocked = find_option(word, PUSH_BLOCKED)
            if blocked:
                return f"git push {blocked} {PUSH_BLOCKED[blocked]}"
            remote_option = remote_option or is_option(word, "--repo")
            if "=" not in word and find_option(word, PUSH_VALUE_OPTIONS):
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
            if is_option(word, "--rebase") and word.partition("=")[2].lower() != "false":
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
            option = find_option(word, create_options)
            if option:
                created = word.partition("=")[2] or next(words, None)
            elif find_option(word, ("--force", "--discard-changes")):
                return discards
            detached = detached or is_option(word, "--detach")
            paths = paths or is_option(word, "--pathspec-from-file")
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
            mode = find_option(word, set(BRANCH_MODES.values()))
            if mode:
                modes.add(mode)
            elif "=" not in word and find_option(word, BRANCH_VALUE_OPTIONS):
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
            detached = detached or is_option(word, "--detach")
            if "=" not in word and is_option(word, "--reason"):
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


def ref_arguments(rest, value_flags):
    """The positional words of a plumbing command whose `value_flags` take the next word."""
    positional, words = [], iter(rest)
    for word in words:
        if word in value_flags:
            next(words, None)
        elif not word.startswith("-"):
            positional.append(word)
    return positional


def check_update_ref(rest, repo):
    if "--stdin" in rest:
        return "git update-ref --stdin moves refs the guard cannot see"
    ref = (ref_arguments(rest, ("-m",)) or [""])[0]
    if ref == "HEAD" and "--no-deref" not in rest:
        ref = f"refs/heads/{repo.branch()}"
    if ref == PROTECTED_REF:
        return f"moving {PROTECTED} is the user's call"
    if ref.startswith("refs/remotes/"):
        return "remote-tracking refs come from git fetch; the main hook trusts them"
    return None


def check_fetch(rest):
    """Refuses refspecs that write remote-tracking refs from anywhere but their remote."""
    positional, words = [], iter(rest)
    for word in words:
        if not word.startswith("-"):
            positional.append(word)
        elif word.startswith("--"):
            if "=" not in word and find_option(word, FETCH_VALUE_OPTIONS):
                next(words, None)
        else:
            flags = word[1:]
            index = next((i for i, flag in enumerate(flags) if flag in FETCH_VALUE_FLAGS), None)
            if index == len(flags) - 1:
                next(words, None)
    if len(positional) < 2:
        return None
    remote, refspecs = positional[0], positional[1:]
    for spec in refspecs:
        destination = spec.lstrip("+").partition(":")[2]
        if destination.startswith(("refs/remotes/", "remotes/")):
            tracked = destination.removeprefix("refs/").removeprefix("remotes/").split("/")[0]
            if tracked != remote:
                return "remote-tracking refs come from their own remote; the main hook trusts them"
    return None


def check_symbolic_ref(rest, repo):
    positional = ref_arguments(rest, ("-m",))
    if len(positional) < 2 or positional[0] != "HEAD":
        return None
    if positional[1] == PROTECTED_REF:
        return f"checking out {PROTECTED} is the user's call; work on a feature branch"
    if positional[1].startswith("refs/heads/"):
        repo.switch(positional[1].removeprefix("refs/heads/"))
    return None


def check_clean(rest):
    for word in rest:
        if word == "--":
            break
        if word.startswith("--") and is_option(word, "--force"):
            return "git clean --force deletes untracked files"
        if word.startswith("-") and not word.startswith("--"):
            for flag in word[1:]:
                if flag == "f":
                    return "git clean -f deletes untracked files"
                if flag == "e":
                    break
    return None


def check_config(rest):
    mode, positional, words = None, [], iter(rest)
    for word in words:
        if word.startswith("--"):
            write = find_option(word, CONFIG_WRITES)
            if write:
                mode = write
            elif find_option(word, CONFIG_READS):
                mode = mode or "read"
            elif "=" not in word and find_option(word, CONFIG_VALUE_OPTIONS):
                next(words, None)
        elif word.startswith("-") and len(word) > 1:
            if "e" in word:
                mode = "--edit"
            elif "l" in word:
                mode = mode or "read"
            if word.endswith("f"):
                next(words, None)
        else:
            positional.append(word)
    if positional and positional[0] in CONFIG_SUBCOMMANDS:
        subcommand = positional.pop(0)
        mode = f"--{subcommand}" if CONFIG_SUBCOMMANDS[subcommand] else "read"
    if mode == "read" or (mode is None and len(positional) < 2):
        return None
    if mode == "--edit":
        return "git config --edit can change what the guard and hooks rely on"
    if not positional:
        return None
    if mode in ("--rename-section", "--remove-section"):
        section = positional[0].lower().partition(".")[0]
        return f"git config {mode} {section} drops what the guard and hooks rely on" \
            if section in PROTECTED_SECTIONS else None
    return protected_config(positional[0])


def check_git(args, cwd, line):
    directory, options = cwd, []
    while args and args[0].startswith("-"):
        option, args = args[0], args[1:]
        name, has_value, value = option.partition("=")
        if not has_value and name in GIT_VALUE_OPTIONS and args:
            value, args = args[0], args[1:]
        if name in ("-c", "--config-env"):
            reason = protected_config(value.partition("=")[0])
            if reason:
                return reason
        if name == "-C":
            directory = os.path.join(directory, os.path.expanduser(value))
        if name in ("--git-dir", "--work-tree"):
            options.append(f"{name}={value}")
    if not args:
        return None
    sub, rest = args[0], args[1:]
    repo = Repo(line, directory, options)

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
    if sub == "fetch":
        return check_fetch(rest)
    if sub == "symbolic-ref":
        return check_symbolic_ref(rest, repo)
    if sub == "config":
        return check_config(rest)
    if sub == "clean":
        return check_clean(rest)
    if sub == "stash" and next((word for word in rest if not word.startswith("-")), None) in ("drop", "clear"):
        return "git stash drop and clear discard work"
    if sub == "reset" and any(word.startswith("--") and is_option(word, "--hard") for word in rest):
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


def shell_script(args):
    """The command string of `sh -c <string>`, or None."""
    words, runs_string = iter(args), False
    for word in words:
        if word in ("-o", "+o", "-O", "+O"):
            next(words, None)
        elif re.fullmatch(r"[-+][A-Za-z]+", word):
            runs_string = runs_string or (word[0] == "-" and "c" in word)
        elif not word.startswith("--"):
            return word if runs_string else None
    return None


def unwrap(words, cwd):
    """Drops assignments and wrapper words ahead of the command they run.

    Returns the command's words, its working directory and the variables assigned on the way.
    """
    assigned = []
    while words:
        if ASSIGNMENT.fullmatch(words[0]):
            assigned.append(words[0].partition("=")[0])
            words = words[1:]
            continue
        wrapper = WRAPPERS.get(words[0])
        if wrapper is None:
            break
        words = words[1:]
        while words and words[0].startswith("-") and words[0] != "--":
            option, words = words[0], words[1:]
            name, has_value, value = option.partition("=")
            if not has_value and name in wrapper.values and words:
                value, words = words[0], words[1:]
            if name in wrapper.chdir:
                cwd = os.path.join(cwd, os.path.expanduser(value))
            if name in wrapper.split:
                words = words_of(value) + words
        if words and words[0] == "--":
            words = words[1:]
        words = words[wrapper.operands:]
    return words, cwd, assigned


def check_find(args, line):
    for index, word in enumerate(args):
        if word in FIND_ACTIONS:
            command = args[index + 1:]
            end = next((i for i, w in enumerate(command) if w in (";", "+")), len(command))
            reason = check_words(command[:end], line)
            if reason:
                return reason
    return None


def check_words(words, line):
    for word in words:
        match = CONFIG_ENVIRONMENT.fullmatch(word)
        if match and any(text in match.group(1).lower() for text in PROTECTED_CONFIG_TEXT):
            return HOOKS_PATH if "hookspath" in match.group(1).lower() else \
                "GIT_CONFIG_* overrides change what the guard and hooks rely on"
    words, cwd, assigned = unwrap(words, line.cwd)
    if OVERRIDE in assigned:
        return OVERRIDE_REASON
    if not words:
        return None
    name, args = os.path.basename(words[0]), words[1:]
    if name in DECLARATIONS and any(word.partition("=")[0] == OVERRIDE for word in args):
        return OVERRIDE_REASON
    if name in ("cd", "pushd"):
        operands = list(args)
        while operands and CD_OPTIONS.fullmatch(operands[0]):
            operands.pop(0)
        operands = operands[1:] if operands[:1] == ["--"] else operands
        if operands and operands[0] != "-" and not operands[0].startswith("+"):
            line.cwd = os.path.join(cwd, os.path.expanduser(operands[0]))
    if name == "git":
        return check_git(args, cwd, line)
    if name == "gh":
        return check_gh(args)
    if name == "find":
        return check_find(args, line.at(cwd))
    if name in SHELLS:
        script = shell_script(args)
        return check(script, line.at(cwd)) if script is not None else None
    if name == "eval":
        return check(" ".join(args), line if cwd == line.cwd else line.at(cwd))
    return None


def check(command, line):
    """The reason to block `command`, or None."""
    substitutions = []
    tokens, _, _ = scan(command, 0, substitutions, False)
    for inner in substitutions:
        reason = check(inner, line)
        if reason:
            return reason
    for words in segments(tokens):
        reason = check_words(words, line)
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
