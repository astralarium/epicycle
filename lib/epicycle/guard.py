"""The agent guard's rules: a table of the git mistakes of an agent that the git hooks cannot see
(`epc guard`, bin/guard-git-command).

Each simple command is judged against the checkout it targets: a literal `cd` or `git -C` before
it in the text, else the payload's cwd. Rules apply to a target inside a workspace (`epc guard`,
Workspaces) or in a checkout holding .epicycle/ (bin/guard-git-command), some everywhere there,
some in the main checkout alone. A target the guard cannot resolve (a variable, a directory not
yet created) takes the every-checkout rules. Text the shell refuses to run (an unclosed quote)
passes. Scope: an agent's mistakes. A command written to get around the guard is out of scope; the
remote's ruleset and PR review are the backstop.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

from . import config, layout

KIT = ".epicycle"
# Where a rule applies.
EVERY = "every checkout"
MAIN = "the main checkout"
# The kinds of checkout holding .epicycle/ a command targets.
MAIN_CHECKOUT = "main"
# A linked worktree, or a target the guard cannot resolve.
OTHER_CHECKOUT = "other"


class Rule(NamedTuple):
    """Blocks `command` in `where` carrying one of `words` (an option, else its first argument);
    with `allow`, every form of it but those words right after the subcommand."""
    command: str
    words: tuple
    where: str
    reason: str
    # Options that make the command harmless.
    unless: tuple = ()
    allow: tuple = ()


RULES = (
    Rule("git commit", ("-n", "--no-verify"), EVERY, "skips the hooks"),
    Rule("git push", ("--no-verify",), EVERY, "skips the hooks"),
    Rule("git stash", (), EVERY, "uses the one stash list every worktree shares; commit work in progress on "
         "your branch", unless=("-h", "--help"), allow=("list", "show")),
    Rule("gh pr", ("merge",), EVERY, "is the user's call"),
    Rule("git reset", ("--hard",), MAIN, "discards uncommitted work"),
    Rule("git checkout", ("-f", "--force"), MAIN, "discards uncommitted work"),
    Rule("git switch", ("-f", "--force", "--discard-changes"), MAIN, "discards uncommitted work"),
    Rule("git clean", ("-f", "--force"), MAIN, "deletes untracked files", unless=("-n", "--dry-run")),
)


class Options(NamedTuple):
    """The options of a command that take a value."""
    # Short flags whose value is the rest of the cluster, else the next word.
    short: str = ""
    # Short flags whose optional value is the rest of the cluster.
    attached: str = ""
    # Long options whose value is the next word unless attached with `=`.
    long: frozenset = frozenset()


GIT_OPTIONS = Options(short="Cc", long=frozenset({
    "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix", "--attr-source"}))
GH_OPTIONS = Options(short="R", long=frozenset({"--repo"}))
SUBCOMMAND_OPTIONS = {
    "git commit": Options(short="mFCct", attached="Su", long=frozenset({
        "--message", "--file", "--author", "--date", "--template", "--reuse-message", "--reedit-message",
        "--fixup", "--squash", "--trailer", "--cleanup", "--pathspec-from-file"})),
    "git push": Options(short="o", long=frozenset({"--repo", "--receive-pack", "--exec", "--push-option"})),
    "git switch": Options(short="cC", long=frozenset({"--create", "--force-create", "--orphan"})),
    "git checkout": Options(short="bB", long=frozenset({"--orphan"})),
    "git clean": Options(short="e", long=frozenset({"--exclude"})),
    "git stash": Options(short="m", long=frozenset({"--message", "--pathspec-from-file"})),
    "gh pr": GH_OPTIONS,
}

OPERATOR_CHARS = ";<>|&"
REDIRECT = re.compile(r"&?[<>]+[&|-]?")
HEREDOC = re.compile(r"(?<!<)<<-?$")
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=.*", re.DOTALL)
# A word's shape (a substitution as SUBSTITUTED) when the substitution reads as commands.
COMMAND_SHAPE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*\+?=)?\0")
SUBSTITUTED = "\0"
# Shells running a script `<shell> -c <script>`, and their options taking a separate value.
SHELLS = {"bash", "sh", "zsh"}
SHELL_VALUE_OPTIONS = {"-o", "+o", "-O", "+O"}
# Operators ahead of and after a command that run it in a subshell: a pipeline, a background job.
SUBSHELL_BEFORE = {"|", "|&"}
SUBSHELL_AFTER = {"|", "|&", "&"}
# Words ahead of the command they run.
KEYWORDS = {"if", "then", "do", "else", "elif", "while", "until", "!", "{", "time", "nohup"}
# Options of timeout that take a separate value; a duration follows the options.
TIMEOUT_VALUE_OPTIONS = {"-s", "--signal", "-k", "--kill-after"}


class Unparseable(Exception):
    """Text the shell refuses to run: an unclosed quote or substitution."""


def scan(text, i=0, nested=False, commands=None):
    """Splits shell text from `i` into (text, is_operator) tokens; heredoc bodies drop out.

    Quoted text and substitutions stay inside their word. Inside `$(`, stops after its closing
    parenthesis. Returns the tokens and the index after the scanned text. Appends to `commands`
    (token index, body) for each word that is a substitution reading as commands. Raises
    Unparseable on an unclosed quote or substitution.
    """
    tokens, delimiters = [], []
    state = {"word": "", "shape": "", "in_word": False, "quoted": False, "delimiter": False}

    def add(value, quoted=False, shape=None):
        state["word"] += value
        state["shape"] += value if shape is None else shape
        state["in_word"] = True
        state["quoted"] = state["quoted"] or quoted

    def finish():
        if state["in_word"]:
            word = state["word"]
            tokens.append((word, False))
            if state["delimiter"]:
                delimiters.append(word)
                state["delimiter"] = False
            shape = COMMAND_SHAPE.fullmatch(state["shape"])
            body = shape and substitution_body(word[len(shape.group(1) or ""):])
            if body is not None and commands is not None:
                commands.append((len(tokens) - 1, body))
        state.update(word="", shape="", in_word=False, quoted=False)

    depth = 0
    while i < len(text):
        char = text[i]
        if char == "\\":
            if text[i + 1:i + 2] != "\n":
                add(text[i + 1:i + 2], quoted=True)
            i += 2
        elif char == "'":
            end = text.find("'", i + 1)
            if end < 0:
                raise Unparseable("an unclosed '")
            add(text[i + 1:end], quoted=True)
            i = end + 1
        elif char == '"' or text.startswith(("$'", '$"'), i):
            closer = text[i + 1] if char == "$" else char
            i, value, shape = quoted(text, i + (2 if char == "$" else 1), closer)
            add(value, quoted=True, shape=shape)
        elif char in "$`" and (end := substitution(text, i)) is not None:
            add(text[i:end], shape=SUBSTITUTED)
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
                state.update(word="", shape="", in_word=False, quoted=False)
            finish()
            tokens.append((operator, True))
            state["delimiter"] = bool(HEREDOC.search(operator))
        else:
            add(char)
            i += 1
    if nested:
        raise Unparseable("an unclosed $(")
    finish()
    return tokens, i


def quoted(text, i, closer):
    """Reads `"…"` (closer `"`) or `$'…'` (closer `'`) text from `i`.

    Returns the index after the closer, the text with substitutions as written, and its shape:
    the text with each substitution as SUBSTITUTED.
    """
    escapes = '"\\$`\n' if closer == '"' else None
    value = shape = ""
    while i < len(text) and text[i] != closer:
        if text[i] == "\\" and i + 1 < len(text) and (escapes is None or text[i + 1] in escapes):
            char = "" if text[i + 1] == "\n" else text[i + 1]
            value, shape, i = value + char, shape + char, i + 2
        elif closer == '"' and text[i] in "$`" and (end := substitution(text, i)) is not None:
            value, shape, i = value + text[i:end], shape + SUBSTITUTED, end
        else:
            value, shape, i = value + text[i], shape + text[i], i + 1
    if i >= len(text):
        raise Unparseable(f"an unclosed {closer}")
    return i + 1, value, shape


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
        if i >= len(text):
            raise Unparseable("an unclosed `")
        return i + 1
    return None


def substitution_body(word):
    """The commands of the `$(…)` or backtick substitution `word`; None for arithmetic `$((…))`."""
    if word.startswith("$((") and arithmetic(word, 3) == len(word):
        return None
    if word.startswith("$("):
        return word[2:-1]
    return word[1:-1]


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


def simple_commands(tokens, commands):
    """Yields (words, substitution bodies, operator after) per simple command; redirection targets
    drop out, and the operator after the last command is ""."""
    bodies = {}
    for index, body in commands:
        bodies.setdefault(index, []).append(body)
    words, inner, redirect = [], [], False
    for index, (token, is_operator) in enumerate(tokens):
        inner += bodies.get(index, [])
        if is_operator and REDIRECT.fullmatch(token):
            redirect = True
        elif is_operator:
            yield words, inner, token
            words, inner, redirect = [], [], False
        elif redirect:
            redirect = False
        else:
            words.append(token)
    yield words, inner, ""


def command_words(words):
    """The words of the command a simple command runs."""
    while words:
        word = words[0]
        if ASSIGNMENT.fullmatch(word) or word in KEYWORDS:
            words = words[1:]
            continue
        if os.path.basename(word) == "env":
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
                return []
            if words[1:2] == ["-p"]:
                words = words[1:]
        else:
            break
        words = words[1:]
    return words


def read_options(args, options, first=False):
    """(options, arguments) of `args`: each option as (name, value), a short cluster one pair per
    flag. With `first`, the arguments start at the first one, the words after it unread."""
    found, arguments, i = [], [], 0
    while i < len(args):
        word, i = args[i], i + 1
        if word == "--":
            arguments += args[i:]
            break
        if word.startswith("--"):
            name, attached, value = word.partition("=")
            if not attached and name in options.long and i < len(args):
                value, i = args[i], i + 1
            found.append((name, value))
        elif word.startswith("-") and len(word) > 1:
            for index, flag in enumerate(word[1:], 2):
                takes_value = flag in options.short or flag in options.attached
                value = word[index:] if takes_value else ""
                if not value and flag in options.short and i < len(args):
                    value, i = args[i], i + 1
                found.append(("-" + flag, value))
                if takes_value:
                    break
        else:
            arguments.append(word)
            if first:
                arguments += args[i:]
                break
    return found, arguments


def resolve(directory, base):
    """`directory` taken from `base`; None for a variable, a substitution or an unknown base."""
    if "$" in directory or "`" in directory:
        return None
    directory = os.path.expanduser(directory)
    if not os.path.isabs(directory) and base is None:
        return None
    return os.path.normpath(os.path.join(base or "", directory))


def cd_target(args, here):
    """The directory `cd <args>` run in `here` moves to; None where it cannot be resolved."""
    args = [word for word in args if word not in ("-L", "-P", "-e", "-@", "--")]
    if not args:
        return os.path.expanduser("~")
    return None if args[0] == "-" else resolve(args[0], here)


def shell_script(args):
    """The script of `<shell> <args>` when its options hold -c, else None."""
    words = iter(args)
    for word in words:
        if word in SHELL_VALUE_OPTIONS:
            next(words, None)
        elif word.startswith("--"):
            continue
        elif word.startswith("-") and len(word) > 1:
            if "c" in word[1:]:
                return next(words, None)
        else:
            return None
    return None


def invocation(name, args, here):
    """(command, options, first argument, next word, target) of a git or gh command run in `here`,
    or None.

    The command is `<name> <subcommand>`; the next word is the one right after the subcommand; the
    target is the directory it acts on, None when unknown.
    """
    if name not in ("git", "gh"):
        return None
    found, arguments = read_options(args, GIT_OPTIONS if name == "git" else GH_OPTIONS, first=True)
    target = here
    for option, value in found:
        if name == "git" and option == "-C":
            target = resolve(value, target)
        elif name == "git" and option in ("--git-dir", "--work-tree"):
            target = None
    if not arguments:
        return None
    command = f"{name} {arguments[0]}"
    following = arguments[1] if len(arguments) > 1 else None
    found, arguments = read_options(arguments[1:], SUBCOMMAND_OPTIONS.get(command, Options()))
    return command, {option for option, _ in found}, arguments[0] if arguments else None, following, target


class Checkouts:
    """The kind of checkout per directory, among checkouts holding .epicycle/: MAIN_CHECKOUT,
    OTHER_CHECKOUT, or None for no rules."""

    def __init__(self):
        self.cache = {}

    def __call__(self, directory):
        if directory is None or not os.path.isdir(directory):
            return OTHER_CHECKOUT
        if directory not in self.cache:
            self.cache[directory] = self.read(directory)
        return self.cache[directory]

    @staticmethod
    def read(directory):
        result = subprocess.run(
            ["git", "-C", directory, "rev-parse", "--show-toplevel", "--absolute-git-dir", "--git-common-dir"],
            capture_output=True, text=True, env=dict(config.project_env(), LC_ALL="C"))
        if result.returncode != 0:
            if "not a git repository" in result.stderr or "must be run in a work tree" in result.stderr:
                return None
            raise RuntimeError(f"git cannot find the checkout holding {directory}: {result.stderr.strip()}")
        top, git_dir, common_dir = result.stdout.splitlines()[:3]
        if not (Path(top) / KIT).exists():
            return None
        main = Path(git_dir).resolve() == (Path(directory) / common_dir).resolve()
        return MAIN_CHECKOUT if main else OTHER_CHECKOUT


class WorkspaceCheckouts(Checkouts):
    """The kind of checkout per directory, by the workspace layout: MAIN_CHECKOUT for a primary
    checkout, OTHER_CHECKOUT for any other directory in a workspace, None outside one. A directory
    not yet created takes the place of its nearest existing ancestor."""

    def __call__(self, directory):
        if directory is None:
            return OTHER_CHECKOUT
        found = Path(os.path.abspath(directory))
        while not found.is_dir() and found != found.parent:
            found = found.parent
        if str(found) not in self.cache:
            self.cache[str(found)] = self.read(found)
        return self.cache[str(found)]

    @staticmethod
    def read(directory):
        place = layout.locate(directory)
        if place is None:
            return None
        return MAIN_CHECKOUT if place.kind == "primary" else OTHER_CHECKOUT


def judge(words, here, checkouts):
    """(the reason to block the simple command `words` run in `here`, or None; the directory the
    commands after it run in)."""
    words = command_words(words)
    if not words:
        return None, here
    name = os.path.basename(words[0])
    if name == "cd":
        return None, cd_target(words[1:], here)
    if name in SHELLS:
        script = shell_script(words[1:])
        return (None if script is None else check(script, here, checkouts)), here
    parsed = invocation(name, words[1:], here)
    if parsed is None:
        return None, here
    command, options, argument, following, target = parsed
    for rule in RULES:
        if rule.command != command or options.intersection(rule.unless):
            continue
        if rule.allow:
            if following in rule.allow:
                continue
            named = f"{command} {following}" if following and not following.startswith("-") else command
        else:
            word = next((word for word in rule.words
                         if (word in options if word.startswith("-") else word == argument)), None)
            if word is None:
                continue
            named = f"{command} {word}"
        kind = checkouts(target)
        if kind and (rule.where == EVERY or kind == MAIN_CHECKOUT):
            place = " in the main checkout; work in a linked worktree" if rule.where == MAIN else ""
            return f"{named} {rule.reason}{place}", here
    return None, here


def check(command, cwd, checkouts=None):
    """The reason to block `command` run in `cwd` (None when unknown), or None."""
    checkouts = checkouts or Checkouts()
    commands = []
    try:
        tokens = scan(command, commands=commands)[0]
    except Unparseable:
        return None
    here, scopes, before = cwd, [], ""
    for words, bodies, operator in simple_commands(tokens, commands):
        for body in bodies:
            reason = check(body, here, checkouts)
            if reason:
                return reason
        reason, after = judge(words, here, checkouts)
        if reason:
            return reason
        if before not in SUBSHELL_BEFORE and operator not in SUBSHELL_AFTER:
            here = after
        before = operator
        if operator == "(":
            scopes.append(here)
        elif operator == ")" and scopes:
            here = scopes.pop()
    return None


# --- the hook ---------------------------------------------------------------------------------

USAGE = "usage: {name} < <PreToolUse payload> | {name} --cwd <dir> -- <command>"


class Refusal(Exception):
    """The guard cannot read its input; it blocks."""


def read_payload(args, stdin, name="guard-git-command"):
    """(cwd, command) from a PreToolUse payload on stdin or `--cwd <dir> -- <command>`; name is
    the command the usage names."""
    if args:
        if len(args) != 4 or args[0] != "--cwd" or args[2] != "--":
            raise Refusal(USAGE.format(name=name))
        return args[1], args[3]
    try:
        payload = json.loads(stdin.read())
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
    return cwd, command


def main(here, args, stdin, checkouts=Checkouts, name=None):
    """The hook's exit status: 0 allows the command, 2 blocks it with the reason on stderr. here,
    the guard script's path, names the guard in the reason, else name, the command; checkouts,
    the class telling each target's kind."""
    here = name or Path(here).resolve()
    name = name or "guard-git-command"
    try:
        cwd, command = read_payload(args, stdin, name)
        reason = check(command, os.path.abspath(cwd), checkouts())
    except Refusal as error:
        reason = f"the guard cannot read its input and fails closed ({error})"
    except Exception as error:
        reason = f"the guard failed and fails closed ({type(error).__name__}: {error})"
    if reason:
        print(f"Blocked by {here}: {reason} (AGENTS.md, Git).", file=sys.stderr)
        return 2
    return 0
