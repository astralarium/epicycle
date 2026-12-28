"""Names the kit's next release, builds its wheels and tries one.

Usage: PYTHONPATH=lib python3 .github/release.py [--major] [--build <number>]
       PYTHONPATH=lib python3 .github/release.py --try <wheel>
  (no option)       reads the commits since the last release tag, in a checkout holding the history
                    and every release tag, and prints the next vMAJOR.MINOR.PATCH as `tag=<tag>`
                    and the last one as `last=<tag>`
  --major           the same, the next major whatever the commits (v1.0.0 from 0.x)
  --build <number>  the same, then builds HEAD as the next release in dist/
                    and as its <version>rc<number> in trial/
  --try <wheel>     installs the wheel in a new environment, checks what epc --version prints,
                    makes a workspace with it, offline, and commits there against a failing check

Environment: for --build the build tools that DEVELOPMENT.md, Tests, names.
In a GitHub Actions run --build also writes what the user reads before the approval
to the run's page.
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

from epicycle import commit_message
from epicycle import environment

TAG = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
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


def bump(subject: str) -> int:
    if commit_message.marks_breaking(subject):
        return MAJOR
    header = commit_message.HEADER.fullmatch(subject)
    return MINOR if header and header["type"] == "feat" else PATCH


def next_version(last: tuple[int, ...], part: int) -> tuple[int, ...]:
    """A major bump raises the minor while the major is 0."""
    if part == MAJOR and last[MAJOR] == 0:
        part = MINOR
    return last[:part] + (last[part] + 1,) + (0,) * (PATCH - part)


def release_tags() -> list[tuple[tuple[int, ...], str, str]]:
    """(version, tag, commit) of each release tag, highest first."""
    releases = []
    # The second hash is the commit of an annotated tag, and empty for a plain one.
    refs = git(
        "for-each-ref", "--format=%(refname:strip=2) %(objectname) %(*objectname)", "refs/tags"
    )
    for line in refs.splitlines():
        name, sha, peeled = line.split(" ")
        if match := TAG.fullmatch(name):
            releases.append((tuple(map(int, match.groups())), name, peeled or sha))
    return sorted(releases, reverse=True)


def head() -> str:
    return git("rev-parse", "--verify", "HEAD^{commit}").strip()


def release(major: bool) -> tuple[str, str]:
    """(the tag of the release that HEAD makes, the last release's tag)."""
    target = head()
    tags = release_tags()
    if not tags:
        raise Refusal("this checkout holds no release tag; run `git fetch --tags origin`")
    version, last, released = tags[0]
    if released == target:
        raise Refusal(
            f"HEAD is still {last} ({target[:12]}); nothing to release: "
            "if PyPI lacks it, re-run the failed jobs of the run that tagged it"
        )
    ancestor = ["git", "merge-base", "--is-ancestor", released, target]
    if subprocess.run(ancestor, capture_output=True).returncode != 0:
        raise Refusal(
            f"HEAD ({target[:12]}) lacks {last} ({released[:12]}); "
            "release a main that holds the previous release"
        )
    if major:
        version = (version[MAJOR] + 1, 0, 0)
    else:
        subjects = git("log", "--format=%s", f"{released}..{target}").rstrip("\n").split("\n")
        version = next_version(version, min(map(bump, subjects)))
    return "v" + ".".join(map(str, version)), last


def summary(tag: str, trial_tag: str, last: str, commit: str, repo: str, run: str) -> str:
    """The Markdown the user reads on the run's page before approving tag."""
    return f"""## {tag}

Changes since {last}: https://github.com/{repo}/compare/{last}...{commit}

Try `{trial_tag}` as `DEVELOPMENT.md`, Try the wheel, says:

```sh
gh run download {run} --repo {repo} --name trial
```
"""


def build(tag: str, last: str, number: int) -> None:
    """Builds HEAD twice: as the release tag in dist/, and as its trial in trial/.
    Each build runs in a clone of its own, which holds the committed files alone."""
    env = environment.copy()
    page = env.get("GITHUB_STEP_SUMMARY")
    if page:
        repo, run = env["GITHUB_REPOSITORY"], env["GITHUB_RUN_ID"]
        with open(page, "a", encoding="utf-8") as file:
            file.write(summary(tag, f"{tag}rc{number}", last, head(), repo, run))
    for version, folder in ((tag, "dist"), (f"{tag}rc{number}", "trial")):
        with tempfile.TemporaryDirectory() as clone:
            git("clone", "-q", ".", clone)
            output(
                *(sys.executable, "-m", "build", "--wheel", "--no-isolation"),
                *("--outdir", folder, clone),
                env={**env, "SETUPTOOLS_SCM_PRETEND_VERSION": version[1:]},
            )


def trial(wheel: Path) -> None:
    """Refuses a wheel that fails to install or to make a workspace,
    whose epc prints another version, or whose kit lets a commit past a failing check.commit."""
    version = wheel.name.split("-")[1]
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder).resolve()
        # Nothing of the caller's environment but PATH: its PYTHONPATH would run this checkout.
        env = {
            "PATH": os.pathsep.join((str(root / "venv" / "bin"), environment.PATH.read())),
            "HOME": folder,
            **{
                f"GIT_{role}_{field}": value
                for role in ("AUTHOR", "COMMITTER")
                for field, value in (("NAME", "trial"), ("EMAIL", "trial@example.invalid"))
            },
        }
        app = root / "app"
        app.mkdir()
        check = {"commit": "touch checked; false", "feature": "true"}
        (app / "epicycle.json").write_text(
            json.dumps({"minimum_version": f"v{version}", "check": check})
        )
        pip = ("python", "-m", "pip", "install", "-q", "--disable-pip-version-check", "--no-index")
        for command in ((sys.executable, "-m", "venv", "venv"), (*pip, str(wheel.resolve()))):
            output(*command, cwd=root, env=env)
        printed = output("epc", "--version", cwd=root, env=env)
        if printed != f"epc {version}\n":
            raise Refusal(f"{wheel.name}: epc --version prints {printed.strip()!r}")
        for command in (
            ("git", "init", "-q", "-b", "main", "app"),
            ("git", "-C", "app", "add", "epicycle.json"),
            ("git", "-C", "app", "commit", "-q", "-m", "feat: start"),
            ("epc", "init", "workspace"),
        ):
            output(*command, cwd=root, env=env)
        for command in (("repo", "add", str(app)), ("feature", "start", "feat/trial")):
            output("epc", *command, cwd=root / "workspace", env=env)
        feature = root / "workspace" / "feat/trial" / "app"
        output("epc", "install", cwd=feature, env=env)
        commit = ["git", "commit", "-q", "--allow-empty", "-m", "feat: unchecked"]
        run = subprocess.run(commit, cwd=feature, env=env, capture_output=True, text=True)
        if run.returncode == 0 or not (feature / "checked").exists():
            raise Refusal(
                f"{wheel.name}: check.commit did not stop a commit: exit {run.returncode}: "
                f"{run.stderr.strip()}"
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Names the kit's next release and builds it.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--try", dest="wheel", type=Path, metavar="<wheel>", help="install a wheel and run it"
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
        help="make it the next major whatever the commits (v1.0.0 from 0.x)",
    )
    args = parser.parse_args(argv)
    if args.major and args.wheel:
        parser.error("--major takes no --try")
    try:
        if args.wheel:
            trial(args.wheel)
        else:
            tag, last = release(args.major)
            if args.build is not None:
                build(tag, last, args.build)
            print(f"tag={tag}\nlast={last}")
    except Refusal as error:
        print(f"release: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
