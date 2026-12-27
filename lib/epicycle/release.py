"""Cuts the kit's releases: tags HEAD as the next one, builds its wheels and tries one.

Usage: PYTHONPATH=<kit>/lib python3 -m epicycle.release [--major] [--built <tag> | --build <number>]
       PYTHONPATH=<kit>/lib python3 -m epicycle.release --try <wheel>
  (no option)       tags HEAD as the next vMAJOR.MINOR.PATCH, in a checkout holding the history
                    and every release tag, and prints `tag=<tag>`
                    and `message=<digest>`, the SHA-256 of the tag's message
  --major           the same, the next major whatever the commits (v1.0.0 from 0.x)
  --built <tag> <digest>
                    the same, and refuses where the next release is not <tag>
                    or its message has another digest
  --build <number>  the same, then builds the release's wheel in dist/
                    and the same kit as <version>rc<number> in trial/
  --try <wheel>     installs the wheel in a new environment, makes a workspace with it, offline,
                    and commits there against a failing check

Environment: git, for a tag with a tagger identity;
GH_TOKEN, else gh's login, to read the merged PRs of origin's repo;
for --build the build tools that DEVELOPMENT.md, Tests, names.
In a GitHub Actions run --build also writes the release's notes to the run's page.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from . import commit_message
from . import environment
from . import launcher
from . import provider

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterator

    # a commit -> the PR merged as it, or None
    Merged = Callable[[str], provider.Details | None]

TAG = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
FIRST_VERSION = (0, 1, 0)
FIRST = "First release"
NO_BREAKING = "No breaking changes."
NONE = re.compile(r"none\b", re.IGNORECASE)
MAJOR, MINOR, PATCH = range(3)  # the index of the version part a bump raises


class Refusal(Exception):
    """The release stops here; the message says why."""


def output(
    *command: str,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    stdin: str | None = None,
) -> str:
    run = subprocess.run(command, cwd=cwd, env=env, input=stdin, capture_output=True, text=True)
    if run.returncode != 0:
        raise Refusal(f"{' '.join(command)}: {run.stderr.strip() or run.stdout.strip()}")
    return run.stdout


def git(*args: str, stdin: str | None = None) -> str:
    return output("git", *args, stdin=stdin)


def digest(text: str) -> str:
    """The SHA-256 of a tag's message, the same for text and for what git reads back:
    git drops the blank lines a message opens with."""
    return hashlib.sha256(text.strip("\n").encode()).hexdigest()


def pull_reader() -> Merged:
    """Finds the PR of origin's repo that merged as a commit, one request for each commit."""
    host, repo = provider.provider(provider.origin_url(Path.cwd()))
    if host is None or repo is None:
        raise Refusal(
            "origin names no GitHub repo to read the PRs of; run `git remote set-url origin <url>`"
        )
    try:
        session = provider.user_session(host)
    except provider.HostError as error:
        raise Refusal(f"the PRs of {repo} went unread: {error}") from None

    def find(commit: str) -> provider.Details | None:
        try:
            return session.merged_as(repo, commit)
        except provider.HostError as error:
            if error.status == 401:
                fix = ""  # the error names it
            elif error.status == 422:
                fix = "; push the commit, then start another run"
            elif host.refused(error):
                fix = f"; give the token read access to the PRs of {repo}, then start another run"
            else:
                fix = "; re-run the failed job"
            raise Refusal(
                f"the PR of {repo} merged as {commit[:12]} went unread: {error}{fix}"
            ) from None

    return find


def changes(revisions: str) -> Iterator[tuple[int, list[str]]]:
    """(bump, notes) of each change in revisions, oldest first;
    the host is asked for a change's PR only once the caller takes the change.
    A first-parent commit is read as the PR merged as it;
    any other commit, and one without a PR, as its own message, a merge commit left out.
    A footer opening with `none` is no note.
    A breaking change whose footer is missing, or malformed in a commit's own message,
    gives its header as the note."""
    merged = pull_reader()
    first_parents = set(git("rev-list", "--first-parent", revisions).split())
    log = git("log", "--reverse", "--format=%H%x00%P%x00%B%x00", revisions).split("\0")
    for sha, parents, message in zip(log[::3], log[1::3], log[2::3]):
        commit = sha.strip()
        pull = merged(commit) if commit in first_parents else None
        if not pull and " " in parents:
            continue
        lines = pull.message if pull else commit_message.message_lines(message)
        header = lines[0] if lines else ""
        breaking, footers = commit_message.breaking(lines)
        parsed = commit_message.HEADER.fullmatch(header)
        if breaking:
            malformed = not pull and commit_message.breaking_change(lines)[1]
            noted = [header] if malformed or not footers else footers
            yield MAJOR, [note for note in noted if not NONE.match(note)]
        else:
            yield MINOR if parsed and parsed["type"] == "feat" else PATCH, []


def tag_message(notes: list[str]) -> str:
    return "\n".join(f"- {note}" for note in dict.fromkeys(notes)) or NO_BREAKING


def written_notes(commit: str, tag: str) -> str | None:
    """The text of releases/<tag>.md in commit, the notes written for tag; None without the file."""
    path = f"releases/{tag}.md"
    if not git("ls-tree", "--full-tree", commit, "--", path):
        return None
    text = git("show", f"{commit}:{path}")
    if not text.strip():
        raise Refusal(f"{path} is empty; write the release's notes in it, or delete it")
    return text


def next_version(previous: tuple[int, ...], bump: int) -> tuple[int, ...]:
    """A major bump raises the minor while the major is 0."""
    if bump == MAJOR and previous[MAJOR] == 0:
        bump = MINOR
    return previous[:bump] + (previous[bump] + 1,) + (0,) * (PATCH - bump)


def tag_name(version: tuple[int, ...]) -> str:
    return "v" + ".".join(map(str, version))


def release_tags() -> list[tuple[tuple[int, ...], str, str]]:
    """(version, tag, commit) of each release tag, highest first;
    refuses a lightweight tag, which has no message for the notes."""
    releases = []
    refs = git(
        "for-each-ref", "--format=%(refname:strip=2) %(objectname) %(*objectname)", "refs/tags"
    )
    for line in refs.splitlines():
        name, sha, peeled = (line.split(" ") + [""])[:3]
        match = TAG.fullmatch(name)
        if match:
            if not peeled:
                raise Refusal(f"{name} ({sha[:12]}) is no annotated tag; replace it with one")
            releases.append((tuple(int(part) for part in match.groups()), name, peeled))
    return sorted(releases, reverse=True)


def head() -> str:
    return git("rev-parse", "--verify", "HEAD^{commit}").strip()


def release(major: bool, built: tuple[str, str] | None = None) -> tuple[str, str]:
    """Annotates the tag with HEAD's written notes, else the footers since the previous tag.
    Returns (the tag, its message's digest), and refuses a pair other than built.
    Where HEAD has the tag built already, a run that stopped after its push goes on."""
    target = head()
    tags = release_tags()
    version, previous = (tags[0][0], tags[0][2]) if tags else ((), None)
    if previous == target:
        if built and tag_name(version) == built[0]:
            check_message(built, notes()[0]["notes"])
            return built
        raise Refusal(f"HEAD is still {tag_name(version)} ({target[:12]}); nothing to release")
    if (
        previous
        and subprocess.run(
            ["git", "merge-base", "--is-ancestor", previous, target], capture_output=True
        ).returncode
        != 0
    ):
        raise Refusal(
            f"HEAD ({target[:12]}) lacks {tag_name(version)} ({previous[:12]}); "
            "release a main that holds the previous release"
        )
    unread = changes(f"{previous}..{target}") if previous else iter(())
    found: list[str] = []
    if major:
        version = ((version[MAJOR] if previous else 0) + 1, 0, 0)
    elif previous:
        bump = PATCH
        # A breaking change settles the version.
        while bump != MAJOR and (change := next(unread, None)):
            bump = min(bump, change[0])
            found += change[1]
        version = next_version(version, bump)
    else:
        version = FIRST_VERSION
    tag = tag_name(version)
    if built and built[0] != tag:
        raise Refusal(
            f"the next release is {tag}, and the build made {built[0]!r}; start another run"
        )
    text = written_notes(target, tag)
    if text is None:
        found += [note for _, noted in unread for note in noted]
        text = tag_message(found) if previous else FIRST
    if built:
        check_message(built, text)
    text = text.rstrip("\n") + "\n"
    git("tag", "--annotate", "--cleanup=verbatim", "--file", "-", tag, target, stdin=text)
    return tag, digest(text)


def check_message(built: tuple[str, str], text: str) -> None:
    if digest(text) != built[1]:
        raise Refusal(
            f"the message of {built[0]} differs from the one the build showed; start another run"
        )


def notes() -> list[dict[str, str]]:
    """releases.json: {"version", "notes"} of each release tag, newest first."""
    return [
        {
            "version": name,
            "notes": git("for-each-ref", "--format=%(contents)", f"refs/tags/{name}").rstrip("\n"),
        }
        for _, name, _ in release_tags()
    ]


def summary(tag: str, trial_tag: str, text: str, repo: str, run: str) -> str:
    """The Markdown the user reads on the run's page before approving tag, whose message is text."""
    fence = "`" * max([3, *(len(ticks) + 1 for ticks in re.findall("`+", text))])
    return f"""## {tag}

Try `{trial_tag}` as `DEVELOPMENT.md`, Try the wheel, says:

```sh
gh run download {run} --repo {repo} --name trial
```

The message of the tag:

{fence}text
{text}
{fence}
"""


def build(tag: str, number: int) -> None:
    """Builds HEAD, which has tag, twice: as the release in dist/, and as its trial in trial/.
    Each build runs in a clone of its own, since a releases.json makes a checkout a release."""
    releases = notes()
    # The build tools get no token.
    env = environment.copy(provider.TOKEN_VARIABLES)
    page = env.get("GITHUB_STEP_SUMMARY")
    if page:
        repo, run = env["GITHUB_REPOSITORY"], env["GITHUB_RUN_ID"]
        with open(page, "a", encoding="utf-8") as file:
            file.write(summary(tag, f"{tag}rc{number}", releases[0]["notes"], repo, run))
    for version, folder in ((tag, "dist"), (f"{tag}rc{number}", "trial")):
        releases[0]["version"] = version
        with tempfile.TemporaryDirectory() as clone:
            git("clone", "-q", ".", clone)
            (Path(clone) / launcher.RELEASES).write_text(json.dumps(releases, indent=2) + "\n")
            output(
                *(sys.executable, "-m", "build", "--wheel", "--no-isolation"),
                *("--outdir", folder, clone),
                env={**env, "SETUPTOOLS_SCM_PRETEND_VERSION": version[1:]},
            )


def trial(wheel: Path) -> None:
    """Refuses a wheel that fails to install or to make a workspace that pins its version,
    or whose kit lets a commit past a failing check.commit."""
    version = f"v{wheel.name.split('-')[1]}"
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder).resolve()
        # Nothing of the caller's environment but PATH: its PYTHONPATH would run this checkout.
        env = {
            "PATH": os.pathsep.join((str(root / "venv" / "bin"), environment.PATH.read())),
            "HOME": folder,
            environment.INDEX.name: (root / "no-index").as_uri(),
            **{
                f"GIT_{role}_{field}": value
                for role in ("AUTHOR", "COMMITTER")
                for field, value in (("NAME", "trial"), ("EMAIL", "trial@example.invalid"))
            },
        }
        app = root / "app"
        app.mkdir()
        check = {"commit": "touch checked; false", "feature": "true"}
        (app / "epicycle.json").write_text(json.dumps({"minimum_version": version, "check": check}))
        pip = ("python", "-m", "pip", "install", "-q", "--disable-pip-version-check", "--no-index")
        for command in (
            (sys.executable, "-m", "venv", "venv"),
            (*pip, str(wheel.resolve())),
            ("git", "init", "-q", "-b", "main", "app"),
            ("git", "-C", "app", "add", "epicycle.json"),
            ("git", "-C", "app", "commit", "-q", "-m", "feat: start"),
            ("epc", "init", "workspace"),
        ):
            output(*command, cwd=root, env=env)
        pinned = launcher.read_pin(root / "workspace")
        if pinned != version:
            raise Refusal(f"{wheel.name} makes a workspace that pins {pinned}, not {version}")
        for command in (("repo", "add", str(app)), ("feature", "start", "feat/trial")):
            output("epc", *command, cwd=root / "workspace", env=env)
        feature = root / "workspace" / "feat/trial" / "app"
        commit = ["git", "commit", "-q", "--allow-empty", "-m", "feat: unchecked"]
        run = subprocess.run(commit, cwd=feature, env=env, capture_output=True, text=True)
        if run.returncode == 0 or not (feature / "checked").exists():
            raise Refusal(
                f"{wheel.name}: check.commit did not stop a commit: exit {run.returncode}: "
                f"{run.stderr.strip()}"
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m epicycle.release", description="Tags HEAD as the kit's next release."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--try", dest="wheel", type=Path, metavar="<wheel>", help="install a wheel and run it"
    )
    mode.add_argument(
        "--built",
        nargs=2,
        metavar=("<tag>", "<digest>"),
        help="refuse where the next release is not <tag> or its message has another SHA-256",
    )
    mode.add_argument(
        "--build",
        type=int,
        metavar="<number>",
        help="build the release in dist/ and its trial, rc<number>, in trial/",
    )
    parser.add_argument(
        "--major",
        action="store_true",
        help="tag the next major whatever the commits (v1.0.0 from 0.x)",
    )
    args = parser.parse_args(argv)
    if args.major and args.wheel:
        parser.error("--major takes no --try")
    try:
        if args.wheel:
            trial(args.wheel)
        else:
            tag, message = release(args.major, args.built and tuple(args.built))
            if args.build is not None:
                build(tag, args.build)
            print(f"tag={tag}\nmessage={message}")
    except Refusal as error:
        print(f"release: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
