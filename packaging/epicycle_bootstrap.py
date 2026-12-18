"""The installed `epc` command: runs the `bin/epc` of the kit version a command takes.

Usage: epc [--kit <version>] <command> [<arguments>]

Which version runs, and where it is fetched to: lib/epicycle/launcher.py,
which the package ships as `epicycle.launcher`.

Environment: `epc -h` lists each variable.
"""

import sys

from epicycle.launcher import main

if __name__ == "__main__":
    sys.exit(main())
