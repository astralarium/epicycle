"""Cuts the kit's releases: tags HEAD as the next one, builds its wheels and tries one.

Usage: PYTHONPATH=<kit>/lib python3 -m epicycle.release [--major] [--built <tag> | --build <number>]
       PYTHONPATH=<kit>/lib python3 -m epicycle.release --try <wheel>
  (no option)       tags HEAD as the next vMAJOR.MINOR.PATCH and prints the tag's name,
                    in a checkout holding the history and every release tag
  --major           the same, the next major whatever the commits (v1.0.0 from 0.x)
  --built <tag>     the same, and refuses where the next release is not <tag>
  --build <number>  the same, then builds the release's wheel in dist/
                    and the same kit as <version>rc<number> in trial/
  --try <wheel>     installs the wheel in a new environment, makes a workspace with it, offline,
                    and commits there against a failing check

Environment: git, for a tag with a tagger identity;
for --build the build tools that DEVELOPMENT.md, Tests, names.
In a GitHub Actions run --build also writes the release's notes to the run's page.
"""

from __future__ import annotations

import argparse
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

TAG = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
FIRST_VERSION = (0, 1, 0)
FIRST = "First release"
NO_BREAKING = "No breaking changes."
HEADING = re.compile(r"#{1,6}(\s|$)")
NONE = re.compile(r"none\b", re.IGNORECASE)
MAJOR, MINOR, PATCH = range(3)  # the index of the version part a bump raises


class Refusal(Exception):
    """The release stops here; the message says why."""


def output(*command: str, cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
    run = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True)
    if run.returncode != 0:
        raise Refusal(f"{' '.join(command)}: {run.stderr.strip() or run.stdout.strip()}")
    return run.stdout


def git(*args: str) -> str:
    return output("git", *args)


def changes(revisions: str) -> tuple[str, int]:
    """(tag message, bump) of the non-merge commits in revisions.
    A footer ends at a heading too, and one opening with `none` is no note.
    A breaking commit whose footer is missing or malformed gives its header as the note."""
    seen, bump = [], PATCH
    log = git("log", "--no-merges", "--reverse", "--format=%H%x00%B%x00", revisions).split("\0")
    for message in log[1::2]:
        lines = commit_message.message_lines(message, committed=True)
        header = lines[0] if lines else ""
        footers, problems = commit_message.breaking_change(
            ["" if HEADING.match(line) else line for line in lines]
        )
        breaking = commit_message.marks_breaking(header) or any(
            map(commit_message.FOOTER.match, lines[1:])
        )
        parsed = commit_message.HEADER.fullmatch(header)
        if breaking:
            bump = MAJOR
            notes = [header]
            if footers and not problems:
                notes = [f for f in footers if not NONE.match(f)]
            seen += [note for note in notes if note not in seen]
        elif parsed and parsed["type"] == "feat":
            bump = min(bump, MINOR)
    return ("\n".join(f"- {f}" for f in seen) if seen else NO_BREAKING), bump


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


def release(major: bool, built: str | None = None) -> str:
    """Annotates the tag with HEAD's written notes, else the footers since the previous tag;
    refuses a tag other than built.
    Where HEAD has the tag built already, a run that stopped after its push goes on."""
    target = head()
    tags = release_tags()
    version, previous = (tags[0][0], tags[0][2]) if tags else ((), None)
    if previous == target:
        if tag_name(version) == built:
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
    if previous:
        text, bump = changes(f"{previous}..{target}")
        version = (version[MAJOR] + 1, 0, 0) if major else next_version(version, bump)
    else:
        text, version = FIRST, (1, 0, 0) if major else FIRST_VERSION
    tag = tag_name(version)
    if built not in (None, tag):
        raise Refusal(f"the next release is {tag}, and the build made {built!r}; start another run")
    text = written_notes(target, tag) or text
    git("tag", "--annotate", "--cleanup=verbatim", tag, "--message", text, target)
    return tag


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
    env = environment.copy()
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
        (app / "epicycle.json").write_text(json.dumps({"version": version, "check": check}))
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
        for command in (("repo", "add", str(app)), ("worktree", "add", "feat/trial")):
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
    mode.add_argument("--built", metavar="<tag>", help="refuse where the next release is not <tag>")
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
            tag = release(args.major, args.built)
            if args.build is not None:
                build(tag, args.build)
            print(tag)
    except Refusal as error:
        print(f"release: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
