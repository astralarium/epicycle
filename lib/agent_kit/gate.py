"""The pre-commit gate: `agent-kit.json` gate.command, run in gate.directory, unless every
staged path matches a gate.skip entry.

Skip entries are git pathspecs from the root: `*.md` matches Markdown in any directory,
`research/` everything under it. A rename counts both of its paths.
"""

import subprocess
import sys

from . import config


def gated_paths(root, skip):
    """The staged paths outside the skip entries."""
    run = subprocess.run(["git", "diff", "--cached", "--name-only", "--no-renames", "-z", "--", ".",
                          *(f":(exclude){entry}" for entry in skip)],
                         cwd=root, capture_output=True, text=True)
    if run.returncode != 0:
        raise config.ConfigError(f"cannot list the staged paths: {run.stderr.strip()}")
    return [p for p in run.stdout.split("\0") if p]


def run(hook="pre-commit"):
    try:
        root = config.checkout_root()
        cfg = config.load(root)
        if not gated_paths(root, cfg.gate_skip):
            return 0
    except config.ConfigError as error:
        print(f"{hook}: {error}", file=sys.stderr)
        return 1
    directory = root / cfg.gate_directory
    if not directory.is_dir():
        print(f"{hook}: gate.directory {cfg.gate_directory} is not a directory in {root}", file=sys.stderr)
        return 1
    status = subprocess.run(cfg.gate_command, shell=True, cwd=directory, env=config.project_env()).returncode
    if status != 0:
        print(f"{hook}: the gate `{cfg.gate_command}` failed in {cfg.gate_directory} (exit {status})",
              file=sys.stderr)
        return 1
    return 0
