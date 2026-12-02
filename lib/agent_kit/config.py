"""The checkout and its `agent-kit.json`, as the hooks and the commit checker read them.

Fields (the `bin/agent-kit` header documents them): gate {command, directory, skip},
scopes {list, command}, lfs. `agent-kit check` validates the whole file; this module reads
the fields it serves and refuses a wrong type.
"""

import json
import os
import subprocess
from pathlib import Path

CONFIG = "agent-kit.json"
# Also spelled out in hooks/reference-transaction, which is bash.
PROTECTED_BRANCH = "main"
# The user's own work on the protected branch: KIT_ALLOW_MAIN=1.
OVERRIDE = "KIT_ALLOW_MAIN"

# The repository a hook runs for, as git exports it to hooks; a project command run from a
# hook finds its repository from its working directory instead.
HOOK_GIT_VARIABLES = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX",
                      "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")


class ConfigError(Exception):
    """The checkout or its config cannot serve the request; the message says why."""


def overridden():
    return os.environ.get(OVERRIDE) == "1"


def project_env():
    """The environment for a project command run from a hook."""
    return {k: v for k, v in os.environ.items() if k not in HOOK_GIT_VARIABLES}


def checkout_root():
    run = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if run.returncode != 0 or not run.stdout.strip():
        raise ConfigError("not inside a git checkout")
    return Path(run.stdout.strip())


class Config:
    def __init__(self, data):
        gate = section(data, "gate")
        scopes = section(data, "scopes")
        self.gate_command = text(gate, "command", "gate.command", required=True)
        self.gate_directory = text(gate, "directory", "gate.directory") or "."
        self.gate_skip = texts(gate, "skip", "gate.skip")
        self.scope_list = texts(scopes, "list", "scopes.list", required=True)
        self.scope_command = text(scopes, "command", "scopes.command")
        lfs = data.get("lfs", False)
        if not isinstance(lfs, bool):
            raise ConfigError(f"{CONFIG}: lfs must be true or false")
        self.lfs = lfs


def section(data, key):
    value = data.get(key)
    if not isinstance(value, dict):
        raise ConfigError(f"{CONFIG}: {key} must be an object")
    return value


def text(data, key, label, required=False):
    value = data.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{CONFIG}: {label} must be a non-empty string")
    return value


def texts(data, key, label, required=False):
    value = data.get(key)
    if value is None and not required:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ConfigError(f"{CONFIG}: {label} must be a list of non-empty strings")
    return value


def load(root):
    path = Path(root) / CONFIG
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"{CONFIG} is missing at {root}")
    except ValueError as error:
        raise ConfigError(f"{CONFIG} is not valid JSON: {error}")
    if not isinstance(data, dict):
        raise ConfigError(f"{CONFIG} must be a JSON object")
    return Config(data)
