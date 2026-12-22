"""The installed `epc` command: runs the `bin/epc` of the kit version a command takes.

Usage: epc [--kit <version>] <command> [<arguments>]

Version choice and fetching: `lib/epicycle/launcher.py`, shipped as `epicycle.launcher`.

Environment: `epc -h` lists each variable.
"""

from __future__ import annotations

import sys

from epicycle.launcher import main

if __name__ == "__main__":
    sys.exit(main())
