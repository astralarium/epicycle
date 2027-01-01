"""The `gh` shim: runs `gh` with the token of the agents' login for the command."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from epicycle import agent
from epicycle import config
from epicycle import environment
from epicycle import guard
from epicycle import layout
from epicycle import privacy
from epicycle import provider

GH_LOCAL = {"version", "help", "completion", "config", "alias"}
# A token that the host refuses: the gh shim gives it to a local command and, where the agents'
# token fails, to gh auth git-credential.
NO_TOKEN = "epicycle-no-token"
# The gh groups whose writes hold text for people, and their options for it or for its file.
TEXT_GROUPS = ("issue", "pr", "release", "discussion")
TEXT = ("-b", "--body", "-t", "--title", "--subject", "-n", "--notes", "-c", "--comment")
TEXT_FILES = ("-F", "--body-file", "--notes-file")
AUTH_STATUS = guard.Options(short="h", long=frozenset({"--hostname"}))
API_PATH = re.compile(r"(?:https://[^/]+/)?/?repos/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)(?:[/?#].*)?")
# The path of a gh api request on the checkout's repo, whose placeholders gh fills.
OWN_PATH = re.compile(r"(?:https://[^/]+/)?/?repos/\{owner\}/\{repo\}(?:[/?#].*)?")
REPO_URL = re.compile(r"https?://(?:www\.)?github\.com/([^/?#]+/[^/?#]+)", re.IGNORECASE)
# The gh commands that make a repo, and those whose one argument is the repo to write to.
NEW_REPO = {"repo create", "repo new", "repo fork"}
REPO_ARGUMENT = {"repo edit", "repo sync", "repo delete", "repo archive", "repo unarchive"}


def command_repo(args: list[str]) -> str | None:
    """The owner/repo a gh command names; None where it names none.
    In order: the path of `gh api`, a URL as the subcommand's argument, -R, GH_REPO.
    Raises Unlisted for a value of the last two that names no repo of the host."""
    ahead, words = guard.read_options(args, guard.GH_OPTIONS, first=True)
    group, rest = words[:1], words[1:]
    if group == ["api"]:
        found = API_PATH.fullmatch("".join(guard.read_options(rest, guard.GH_API_OPTIONS)[1][:1]))
        if found:
            return f"{found.group(1)}/{found.group(2)}"
    else:
        action = guard.read_options(rest, guard.GH_OPTIONS, first=True)[1]
        command = " ".join(("gh", *group, *action[:1]))
        options = guard.SUBCOMMAND_OPTIONS.get(command, guard.GH_TEXT)
        found, arguments = guard.read_options(rest, options)
        ahead += found
        named = "".join(arguments[1:2])
        if named.startswith(("https://", "http://")):
            repo = provider.provider("/".join(named.split("/")[2:5]))[1]
            if repo:
                return repo
    given = [value for option, value in ahead if option in ("-R", "--repo")]
    text = "".join(given[-1:]).removeprefix("=") or environment.GH_REPO.read()
    return named_repo(text) if text else None


def named_repo(text: str) -> str:
    """The owner/repo that text, a value of -R or GH_REPO, names; raises Unlisted for none."""
    repo = provider.provider(text)[1] or provider.provider(f"github.com/{text}")[1]
    if repo is None:
        raise agent.Unlisted(
            f"{text} does not name a repo on GitHub; name the repo as <owner>/<repo>"
        )
    return repo


def account_check(args: list[str], cwd: str | Path, root: str | Path) -> None:
    """Raises Unlisted for `gh <args>`, run in cwd, that the agents' account may not run:
    one that is no known read and acts on no repo, or on one the workspace root does not list."""
    if guard.gh_read(args):
        return
    for repo in written_repos(args, cwd):
        agent.owned(repo, root)


def written_repos(args: list[str], cwd: str | Path) -> list[str]:
    """The owner/repo of each repo that `gh <args>`, run in cwd, may write to:
    each it names, and the checkout's where neither command_repo nor its argument names one.
    Raises Unlisted for a command that acts on none."""
    group, action, _ = guard.gh_words(args)
    command = f"{group} {action}" if group != "api" else group
    options = guard.SUBCOMMAND_OPTIONS.get(f"gh {command}", guard.GH_TEXT)
    options = options._replace(long=options.long | {"--branch-repo"})
    found, arguments = guard.read_options(args, options)
    names = {name for name, _ in found}
    if group == "api":
        on_repo = any(form.fullmatch("".join(arguments[1:2])) for form in (API_PATH, OWN_PATH))
    else:
        on_repo = group in guard.GH_REPO_GROUPS and command not in NEW_REPO
    if not on_repo or group in ("secret", "variable") and names & {"-o", "--org", "-u", "--user"}:
        raise agent.Unlisted(
            f"`gh {command.strip()}` is not a known read and does not act on a repo; "
            "the agents' account can write only to the repos that the workspace lists"
        )
    repos = []
    if command in REPO_ARGUMENT:
        if arguments[2:]:
            return [named_repo(arguments[2])]
    elif group != "api":
        words = arguments + [value for name, value in found if name not in TEXT]
        urls = map(REPO_URL.match, words)
        repos += [url.group(1).removesuffix(".git") for url in urls if url]
    if command == "issue transfer":
        repos += map(named_repo, arguments[3:4])
    repos += [named_repo(value) for name, value in found if name == "--branch-repo" and value]
    source = command_repo(args) or agent.checkout_repo(cwd)
    if source:
        repos.append(source)
    if not repos:
        raise agent.Unlisted(
            f"cannot tell which repo `gh {command}` is for; pass -R <owner>/<repo>"
        )
    return repos


def shim_token(args: list[str], cwd: str | Path, root: str | Path) -> environment.Secret:
    """The token the gh shim of the workspace root gives `gh <args>` run in cwd:
    of the repo the command names, else of the checkout's origin, else of the first listed repo.
    A read of a repo the workspace does not list or the installation leaves out
    takes the first token that the checkout's origin, then each listed repo, gives.
    With the agents' account: its token, for a command that passes account_check."""
    held, data = agent.workspace_config(root)
    app = agent.find_identity(held, data)
    agent.check_key(app)
    if isinstance(app, agent.Account):
        if auth_group(args):
            agent.owned(command_repo(args) or agent.default_repo(cwd, data), root)
        else:
            account_check(args, cwd, root)
        return agent.account_user(app.login).token
    named = ""
    try:
        named = command_repo(args) or agent.default_repo(cwd, data)
        return agent.listed_token(app, named, root).token
    except agent.NotInstalled as error:
        if guard.gh_write(args):
            raise
        refusals: dict[str, agent.Failure] = {named.lower(): error}
        for repo in filter(None, (agent.checkout_repo(cwd), *agent.listed_repos(root))):
            if repo.lower() in refusals:
                continue
            try:
                return agent.listed_token(app, repo, root).token
            except agent.Failure as refusal:
                refusals[repo.lower()] = refusal
        # Listing the repo is no fix for a read, so the reason of a listed one comes first.
        listed = (held for held in refusals.values() if not isinstance(held, agent.Unlisted))
        raise next(listed, error) from None


def local(args: list[str]) -> bool:
    """Whether `gh <args>` acts on no repo: a group of GH_LOCAL, or a request for help.
    A help option right after another option is that option's value."""
    words = guard.read_options(args, guard.GH_OPTIONS, first=True)[1]
    helps = guard.gh_help(args)
    head = args[: args.index("--")] if "--" in args else args
    helped = any(
        word in helps and not (i and head[i - 1].startswith("-")) for i, word in enumerate(head)
    )
    return not words or words[0] in GH_LOCAL or helped


def strings(data: object) -> list[str]:
    """Each string in the JSON data, besides the names of its fields."""
    if isinstance(data, str):
        return [data]
    held = data.values() if isinstance(data, dict) else data if isinstance(data, list) else ()
    return [text for value in held for text in strings(value)]


def api_text(args: list[str]) -> tuple[list[tuple[str, str]], bool]:
    """((field or --input, text) of each string that `gh api <args>` sends to the host
    in its fields, its --input and their files; whether it is a GraphQL query, which only reads)."""
    found, path = guard.read_options(args, guard.GH_API_OPTIONS)
    out, queries = [], []
    for option, value in found:
        value = value.removeprefix("=")
        if option == "--input":
            with contextlib.suppress(ValueError, RecursionError):
                data = json.loads(privacy.file_text(value))
                out.append((option, "\n".join(strings(data))))
                queries += strings(data.get("query")) if isinstance(data, dict) else []
        elif option in guard.FIELDS:
            name, _, text = value.partition("=")
            if option in ("-F", "--field") and text.startswith("@"):
                text = privacy.file_text(text[1:])
            out.append((name, text))
            queries += [text] if name == "query" else []
    reads = path[:1] == ["graphql"] and any(queries) and not guard.mutations(queries)
    return out, reads


def unknown_form(args: list[str]) -> str | None:
    """guard.gh_unknown, but None for a GraphQL query in a file, which the guard does not read."""
    form = guard.gh_unknown(args)
    return None if form == "api graphql" and api_text(guard.gh_words(args)[2])[1] else form


def gh_text(args: list[str]) -> list[tuple[str, str]]:
    """(option or field, text) of what `gh <args>` writes to the host, as far as its options,
    its fields and their files hold it."""
    group, action, rest = guard.gh_words(args)
    if group == "api":
        sent, reads = api_text(rest)
        return [] if reads or guard.gh_read(args) else sent
    if group not in TEXT_GROUPS or action == "develop" or not guard.gh_write(args):
        return []
    command = f"gh {group} {'create' if action == 'new' else action}"
    out = []
    for option, value in guard.read_options(
        rest, guard.SUBCOMMAND_OPTIONS.get(command, guard.GH_TEXT)
    )[0]:
        # -c of gh discussion names a category.
        if option in TEXT and (group, option) != ("discussion", "-c"):
            out.append((option, value))
        elif option in TEXT_FILES:
            out.append((option, privacy.file_text(value.removeprefix("="))))
    return out


def private_refusal(args: list[str], root: Path) -> str | None:
    """Why `gh <args>` may not run: a private term of the workspace root in the text it writes.
    An edit's too, though its item may hold the term already, which only the host knows."""
    sent = gh_text(args)
    if not any(text.strip() for _, text in sent):
        return None
    try:
        terms = privacy.listed(root)
    except layout.LayoutError as error:
        return f"not written: {error}"
    held = [(place, privacy.found(terms, text)) for place, text in sent]
    said = ", ".join(f"{place} has {privacy.named(found)}" for place, found in held if found)
    # The query field is empty where it names standard input.
    unread = f"; cannot read the query, so {guard.QUERY_FIX}" if ("query", "") in sent else ""
    return f"not written: {said}{unread}" if said else None


def auth_group(args: list[str]) -> bool:
    return guard.read_options(args, guard.GH_OPTIONS, first=True)[1][:1] == ["auth"]


def token_auth(args: list[str], account: bool) -> list[str]:
    """The form of `gh <args>`, a gh auth command, that reads GH_TOKEN's login alone.
    Raises Failure where gh has none, and for one that prints the token of an account,
    which has no end and opens each repo the account reaches."""
    form = args[:2]
    if form == ["auth", "git-credential"]:
        return args
    options = {name for name, _ in guard.read_options(args[2:], AUTH_STATUS)[0]}
    shows = form == ["auth", "status"] and not options.isdisjoint(("-t", "--show-token"))
    if account and (shows or form == ["auth", "token"]):
        raise agent.Failure(
            "gh does not print the token of the agents' account here; run `gh auth status`"
        )
    stored = any(word.startswith(("-u", "--user", "--secure-storage")) for word in args)
    if form == ["auth", "token"] and not stored:
        return args
    if form == ["auth", "status"]:
        # Last, so that it wins over an --active=false.
        end = args.index("--") if "--" in args else len(args)
        return [*args[:end], "--active", *args[end:]]
    other = "" if account else ", or `gh auth token` without --user and --secure-storage"
    raise agent.Failure(
        f"`gh auth` can read only the token of the agents' login here; run `gh auth status`{other}"
    )


def gh(args: list[str], shim: str | Path) -> int:
    """Runs the real gh with the agents' token.
    If there is no token, a command that needs the host stops here,
    so that gh does not fall back to the user's login.
    Returns only for `auth git-credential get`, 0 once gh has exited by itself,
    and where no gh ran."""
    folder = Path(shim).resolve().parent
    env = environment.copy()
    root, here = folder.parent.parent, local(args)
    if not here:
        try:
            os.getcwd()
        except FileNotFoundError:
            print("epc gh shim: the folder is gone", file=sys.stderr)
            return 1
    helper = args[:2] == ["auth", "git-credential"]
    if auth_group(args) and not here and not helper:
        try:
            if agent.has_identity(root):
                args = token_auth(args, agent.find_account(root) is not None)
        except (agent.Failure, layout.LayoutError) as error:
            print(f"epc gh shim: {error}", file=sys.stderr)
            return 1
    refused = None if here else private_refusal(args, root)
    if refused:
        print(f"epc gh shim: {refused}", file=sys.stderr)
        return 1
    try:
        if here:
            agent.find_identity(*agent.workspace_config(root))
            env["GH_TOKEN"] = NO_TOKEN
        else:
            env["GH_TOKEN"] = shim_token(args, os.getcwd(), root).reveal()
    except (config.ConfigError, layout.LayoutError, provider.HostError) as error:
        if isinstance(error, agent.NoApp):
            unknown = None if here else unknown_form(args)
            if not here and (unknown or guard.gh_write(args) is not None):
                said = guard.unknown_line(unknown) if unknown else error
                print(f"epc gh shim: {said}", file=sys.stderr)
                return 1
        else:
            print(f"epc gh shim: {error}", file=sys.stderr)
            if not here and not helper:
                return 1
            # git reads this answer: keep it
            env["GH_TOKEN"] = NO_TOKEN
    path = [
        entry
        for entry in environment.PATH.read().split(os.pathsep)
        # samefile, since resolving a relative entry fails in a folder that is gone.
        if entry and not (os.path.isdir(entry) and os.path.samefile(entry, folder))
    ]
    found = shutil.which("gh", path=os.pathsep.join(path))
    if found is None:
        print(
            f"epc gh shim: no gh on PATH besides the shim in {folder}; install gh", file=sys.stderr
        )
        return 127
    if args[:3] == ["auth", "git-credential", "get"]:
        # git reads this answer: keep it
        run = subprocess.run(["gh", *args], executable=found, env=env, check=False)
        return 0 if run.returncode >= 0 else 1
    os.execve(found, ["gh", *args], env)
