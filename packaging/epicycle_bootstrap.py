"""The installed `epc` command: runs the `bin/epc` of the kit version a command takes.

Usage: epc [--kit <version>] <command> [<arguments>]

Version choice and fetching: `lib/epicycle/launcher.py`, shipped as `epicycle.launcher`.

Environment: EPICYCLE_REMOTE (git URL of the kit),
EPICYCLE_ARCHIVE (archive URL with {commit}), EPICYCLE_CACHE (cache directory).
"""

import sys

from epicycle.launcher import main

if __name__ == "__main__":
    sys.exit(main())
