"""The kit's hooks: their entries in a clone's git config, and the rules of the push."""

from __future__ import annotations

import itertools
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

from . import config
from . import environment
from . import layout
from . import privacy
from . import style
from .git import Failure
from .git import default_branch
from .git import git
from .git import one_line
from .git import read_git
from .git import run_git

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

INSTALL = "pipx install epicycle"
EVENTS = ("pre-commit", "pre-push")
ZERO = re.compile(r"0+")
# In git's environment: the rules judge by what a partial clone has, which would fetch the rest.
NO_FETCH = {"GIT_NO_LAZY_FETCH": "1"}
OVERRIDE = "only the user may push anyway, with `--no-verify`"
SEND_FIX = (
    "only the user sends a feature upstream; to ask for that, run `epc feature ready <branch>`"
)


def succeeds(*args: str) -> bool:
    quiet, env = subprocess.DEVNULL, {**environment.copy(), **NO_FETCH}
    return subprocess.run(["git", *args], stdout=quiet, stderr=quiet, env=env).returncode == 0


def push_refusals(
    remote: str,
    refs: str,
    default: Callable[[], str | None],
    upstream: Callable[[], bool] | None = None,
) -> list[str]:
    """A reason per refused line of pre-push's stdin.
    Every ref under refs/heads/task/ is refused: task branches stay local.
    default returns the remote's default branch; called only for a push naming a branch.
    A default that raises Failure refuses the push.
    One that returns None, as for an empty remote, leaves no branch protected.
    upstream: given for an agent's push alone, which also keeps off the refs of a send
    and off each tag. It returns whether the push goes to the upstream;
    a Failure of it refuses the push."""
    lines = [line for line in refs.splitlines() if line.split()]
    sent: tuple[str, ...] = ()
    remote = layout.bare_url(remote)
    if upstream is not None and lines:
        from .workspace import SENT  # slow to load, and it imports this module

        sent = ("refs/heads/send/", SENT)
        try:
            to_project = upstream()
        except Failure as error:
            return [
                f"refusing a push to {remote}: cannot read the remote {config.UPSTREAM}: {error}; "
                "ask the user to push it"
            ]
        if to_project:
            return [
                f"refusing a push to {remote}: it is the upstream project; only the user pushes "
                "there; to ask for a feature to be sent, run `epc feature ready <branch>`"
            ]
    branches = any(
        len(line.split()) == 4 and line.split()[2].startswith("refs/heads/") for line in lines
    )

    def next_step(to_agent: str) -> str:
        return OVERRIDE if upstream is None else to_agent

    out = []
    protected = None
    if branches:
        try:
            protected = default()
        except Failure as error:
            out.append(
                f"refusing a push to {remote}: cannot read its default branch: {error}; "
                + next_step("ask the user to push it")
            )
    for line in lines:
        fields = line.split()
        if len(fields) != 4:
            out.append(f"cannot read pre-push input: {line}")
            continue
        local_ref, local_sha, remote_ref, remote_sha = fields
        if ZERO.fullmatch(local_sha):
            out.append(
                f"refusing to delete {remote_ref} on {remote}; "
                + next_step("ask the user to delete it")
            )
        elif protected is not None and remote_ref == f"refs/heads/{protected}":
            out.append(
                f"refusing an update of {protected} on {remote}: it is the remote's default branch; "
                + next_step("push the feature's branch; `epc next` names its next step")
            )
        elif remote_ref.startswith("refs/heads/task/"):
            out.append(
                f"refusing {remote_ref} on {remote}: task branches stay local; to put the "
                "task on its feature, run `epc task finish <task> -m <message>`"
            )
        elif remote_ref.startswith(sent):
            out.append(f"refusing {remote_ref} on {remote}: {SEND_FIX}")
        elif upstream is not None and remote_ref.startswith("refs/tags/"):
            tag = remote_ref.removeprefix("refs/tags/")
            out.append(
                f"refusing {remote_ref} on {remote}: ask the user to push the tag `{tag}`, or, "
                "to push the branch without it, run `git push --no-follow-tags <remote> <branch>`"
            )
        elif ZERO.fullmatch(remote_sha) or succeeds(
            "merge-base", "--is-ancestor", remote_sha, local_sha
        ):
            continue
        else:
            # Without the ref, a fetch brings no moved tag, and of a URL its HEAD alone.
            fetch = shlex.join(["git", "fetch", remote, remote_ref])
            out.append(
                f"refusing a non-fast-forward update of {remote_ref} on {remote}"
                + (
                    "; " + next_step("ask the user to push it")
                    if succeeds("cat-file", "-e", remote_sha)
                    else f": the remote has commits this clone lacks; run `{fetch}`"
                )
            )
    return out


def remote_urls(root: str | Path, *options: str) -> dict[str, tuple[list[str], list[str]]]:
    """(fetch URLs, push URLs) of each remote that has a URL, as `git remote -v` prints them:
    rewritten by insteadOf and pushInsteadOf, here without the user part.
    Of the fetch URLs git prints the first alone. options: git's, such as -c."""
    out: dict[str, tuple[list[str], list[str]]] = {}
    for line in git(*options, "remote", "-v", cwd=root).splitlines():
        name, _, rest = line.partition("\t")
        url, _, kind = rest.rpartition(" (")
        if url:
            out.setdefault(name, ([], []))[kind.startswith("push")].append(layout.bare_url(url))
    return out


def fetch_urls(root: str | Path) -> dict[str, str]:
    """remote -> its first fetch URL, as remote_urls gives it, of each remote that has one."""
    return {name: fetched[0] for name, (fetched, _) in remote_urls(root).items() if fetched}


def to_upstream(root: str | Path, url: str) -> bool:
    """Whether url, where git pushes, is among the fetch and push URLs of the remote upstream,
    or is the upstream that the workspace lists for the repo."""
    from .workspace import same_origin  # slow to load, and it imports this module

    # As a remote of this one call, the listed URL is rewritten as git rewrites that of a push.
    listed, own = listed_upstream(root), "epc-listed-upstream"
    options = ["-c", f"remote.{own}.url={listed}"] if listed else []
    remotes = remote_urls(root, *options)
    held = [*remotes.get(config.UPSTREAM, ([], [])), *remotes.get(own, ([], []))]
    # The further fetch URLs. git refuses this for a remote that the global config alone names.
    more = read_git("remote", "get-url", "--all", config.UPSTREAM, cwd=root) or ""
    url = layout.bare_url(url)
    return any(
        same_origin(url, layout.bare_url(other), root)
        for other in dict.fromkeys([*itertools.chain(*held), *more.splitlines()])
    )


def listed_upstream(root: str | Path) -> str | None:
    """The upstream that the workspace's epicycle.json lists for the repo of root, if any."""
    gitdir, folder = layout.gitdir_of(Path(root)), privacy.holding(root)
    if gitdir is None or folder is None:
        return None
    ws = layout.read_workspace(folder)
    repo = layout.repo_of(ws, gitdir)
    entry = ws.repos[repo] if repo else {}
    remotes = entry.get("remotes", {}) if isinstance(entry, dict) else None
    url = remotes.get(config.UPSTREAM, "") if isinstance(remotes, dict) else None
    if not isinstance(url, str):
        raise Failure(f"{folder / layout.CONFIG} does not list the remotes of {repo} as URLs")
    return url or None


def object_types(root: str | Path, names: list[str]) -> dict[str, str]:
    """The type of each object of names, a hash or `<hash>^{}`, that the clone holds."""
    run = subprocess.run(
        ["git", "--no-replace-objects", "cat-file", "--batch-check=%(objecttype)"],
        cwd=root,
        env={**config.project_env(), **NO_FETCH},
        input="".join(f"{name}\n" for name in names),
        capture_output=True,
        text=True,
    )
    if run.returncode != 0:
        raise OSError(style.escaped(one_line(run.stderr)))
    # A line for each name; that of an object the clone lacks ends in "missing".
    kinds = run.stdout.splitlines()
    return {name: kind for name, kind in zip(names, kinds, strict=True) if " " not in kind}


def ref_texts(root: str | Path, refs: str) -> Iterator[tuple[str, str]]:
    """(place, text) of each line of refs, pre-push's stdin: a new ref's name,
    and each tag object it sends, a tag of a tag included."""
    lines = list(filter(None, map(str.split, refs.splitlines())))
    types = object_types(root, [sha for _, sha, _, _ in lines])
    for _, sha, ref, held in lines:
        text = re.sub(r"^refs/(heads|tags)/", "", ref) if ZERO.fullmatch(held) else ""
        yield ref, text
        if types.get(sha) != "tag":
            continue
        # git fails on an object of another type, which ends a chain of tags.
        while tag := subprocess.run(
            ["git", "--no-replace-objects", "cat-file", "tag", sha],
            cwd=root,
            env=config.project_env(),
            capture_output=True,
        ).stdout:
            for reading in privacy.readings(tag):
                yield from privacy.tag_texts(ref, reading)
            sha = tag.partition(b"\n")[0].decode().removeprefix("object ")


def holders(root: str | Path, url: str) -> list[str]:
    """The remotes whose tracking refs show what the repo at url, where git pushes, holds:
    each whose fetch URL or first push URL is url. origin and upstream count together."""
    url = layout.bare_url(url)

    def same(origin: str) -> bool:
        from .workspace import same_origin  # slow to load, and it imports this module

        return same_origin(url, origin, root)

    out = [
        name
        for name, (fetched, pushed) in remote_urls(root).items()
        if fetched and (url in (fetched[0], *pushed[:1]) or same(fetched[0]))
    ]
    pair = ["origin", config.UPSTREAM]
    return list(dict.fromkeys(out + pair)) if set(out) & set(pair) else out


def fetch_hint(names: list[str], url: str) -> str:
    """How to show the scan the commits that the repo at url has. names: its holders."""
    way = (
        f"`git fetch {names[0]}`"
        if names
        else f"`git remote add <name> {shlex.quote(layout.bare_url(url))}`, then `git fetch <name>`"
    )
    return f"if the remote has these commits already, run {way}, then push again"


def pre_push(args: list[str], refs: str) -> int:
    """The rules of push_refusals hold for an agent's push,
    and for each push where the checkout has epicycle.json; the private terms always.
    Reads no field of that file, so a broken one leaves the push judged."""
    root = config.checkout_root()
    remote = args[0] if args else "the remote"
    url = args[1] if len(args) > 1 else None
    refusals = []
    agent = environment.agent_session()
    if agent or (root / layout.CONFIG).is_file():
        # git asks a person for the password here, as it does for the push.
        asks = {"GIT_TERMINAL_PROMPT": config.project_env().get("GIT_TERMINAL_PROMPT", "1")}
        refusals = push_refusals(
            remote,
            refs,
            lambda: default_branch(remote, url, cwd=root, required=True, env=asks),
            (lambda: to_upstream(root, url or remote)) if agent else None,
        )
    if not refusals:
        lines = list(filter(None, map(str.split, refs.splitlines())))
        tips = [sha for _, sha, _, _ in lines if not ZERO.fullmatch(sha)]
        names: list[str] | None = None  # until the scan asks
        reported: list[str] = []
        whole: list[tuple[str, str, str]] = []  # the tips that are no commit, once the scan asks

        def known() -> Iterator[str]:
            """What the remote holds, as revisions; the scan asks only where it has terms,
            so a pushed object it cannot read refuses the push here."""
            nonlocal names
            pushed = [(sha, ref) for _, sha, ref, _ in lines if not ZERO.fullmatch(sha)]
            kinds = object_types(root, [f"{sha}^{{}}" for sha, _ in pushed])
            for sha, ref in pushed:
                kind = kinds.get(f"{sha}^{{}}")
                if kind is None:
                    raise OSError(f"cannot read {ref}: the clone does not have its object")
                if kind != "commit":
                    whole.append((ref, kind, sha))
            names = holders(root, url or remote)
            types = object_types(root, [held for _, _, _, held in lines])
            reported.extend(name for name, kind in types.items() if kind in ("commit", "tag"))
            yield from (f"--remotes={name}" for name in names)
            yield from reported

        refusals = privacy.refusals(
            root,
            tips,
            "rewrite that commit without the term, since a later commit does not remove it; "
            "for a branch or tag, use another name or message; for a tagged file or folder, tag one without it",
            f"then push again; {OVERRIDE}",
            skipped=known(),
            named=ref_texts(root, refs),
            remotes=(),
            whole=whole,
        )
        if refusals and names is not None and not reported and len(tips) > len(whole):
            tracked = [f"refs/remotes/{name}" for name in names]
            if not tracked or not read_git("for-each-ref", "--count=1", *tracked, cwd=root):
                refusals.append(fetch_hint(names, url or remote))
    for reason in refusals:
        print(f"pre-push: {reason}", file=sys.stderr)
    return 1 if refusals else 0


def section(event: str) -> str:
    return f"hook.epc-{event}"


def entry(event: str) -> list[tuple[str, str]]:
    """The (key, value) lines of event's section.
    The command comes first: git refuses a commit on an event without a command.
    It ends in the call of epc, since git appends the hook's arguments."""
    adopted = f"[ -f {layout.CONFIG} ] || exit 0; " if event == "pre-commit" else ""
    missing = (
        f"{event}: epc is not on git's PATH; "
        f"start this program from a terminal that finds `epc`, or run `{INSTALL}`"
    )
    found = f"command -v epc >/dev/null 2>&1 || {{ echo {shlex.quote(missing)} >&2; exit 1; }}; "
    return [
        (f"{section(event)}.command", f"{adopted}{found}epc hook {event}"),
        (f"{section(event)}.event", event),
    ]


class Setting(NamedTuple):
    # The config file that holds it; None for git's command line and GIT_CONFIG variables.
    file: Path | None
    key: str
    # None for a key without a value, which git reads as true.
    value: str | None


def own_config(root: str | Path) -> Path:
    return (Path(root) / git("rev-parse", "--git-common-dir", cwd=root) / "config").resolve()


def settings(root: str | Path) -> list[Setting]:
    """What git reads in root, of every scope, that acts on the kit's hooks."""
    names = "|".join(EVENTS)
    pattern = rf"^hook\.(epc-({names})\..*|({names})\.enabled)$"
    run = run_git(["config", "--show-origin", "-z", "--get-regexp", pattern], root)
    if run.returncode not in (0, 1):
        raise Failure(
            f"cannot read the git config of {root}: {style.escaped(one_line(run.stderr))}"
        )
    fields = run.stdout.split("\0")
    out = []
    for origin, line in zip(fields[::2], fields[1::2]):
        key, separator, value = line.partition("\n")
        kind, _, path = origin.partition(":")
        file = (Path(root) / path).resolve() if kind == "file" else None
        out.append(Setting(file, key, value if separator else None))
    return out


def held_entry(found: list[Setting], file: Path, event: str) -> list[tuple[str, str | None]]:
    """event's section in file, its keys in entry's order."""
    prefix = f"{section(event)}."
    held = [(s.key, s.value) for s in found if s.file == file and s.key.startswith(prefix)]
    return sorted(held, key=lambda line: line[0])


def write_entries(root: str | Path) -> None:
    """Puts the kit's hooks in the config of the clone at root, which its worktrees share.
    A section that differs is changed in place, so the clone has its hooks at every moment;
    an equal one stays as it is."""
    found, file = settings(root), own_config(root)
    for event in EVENTS:
        held = held_entry(found, file, event)
        if held == entry(event):
            continue
        for key, value in entry(event):
            git("config", "--local", "--replace-all", key, value, cwd=root)
        for key in {key for key, _ in held} - {key for key, _ in entry(event)}:
            git("config", "--local", "--unset-all", key, cwd=root)


def problems(root: str | Path) -> list[str]:
    """What keeps the kit's hooks from running as written in the clone whose primary is root.
    Any other setting of theirs outside the clone's own config counts,
    since git joins all scopes."""
    try:
        found, file = settings(root), own_config(root)
        joined = found[:]
        # git reads a worktree's own config only under this extension.
        extended = ("config", "--type=bool", "extensions.worktreeConfig")
        if read_git(*extended, cwd=root) == "true":
            for worktree in filter(Path.is_dir, layout.linked_worktrees(root)):
                joined += settings(worktree)
    except Failure as error:
        return [str(error)]
    out = []
    for event in EVENTS:
        held = held_entry(found, file, event)
        if held != entry(event):
            state = "differs from the kit's" if held else "is missing"
            out.append(f"the git config section {section(event)} {state}; run `epc sync`")
    kits = [line for event in EVENTS for line in entry(event)]
    for setting in joined:
        if setting.key.startswith("hook.epc-"):
            if setting.file == file or (setting.key, setting.value) in kits:
                continue
        elif setting.value is None or setting.value.lower() not in ("false", "no", "off", "0", ""):
            continue
        out.append(
            f"{setting.file} sets {setting.key}, which overrides the kit's hook; remove it there"
            if setting.file
            else f"a GIT_CONFIG variable sets {setting.key}, which overrides the kit's hook; unset it"
        )
    return list(dict.fromkeys(out))
