"""The `epc` command of an editable install made before the package held the kit.

The package leaves this file out; astralarium/epicycle#10 removes it.
"""

from __future__ import annotations

import sys

from epicycle.launcher import main

if __name__ == "__main__":
    sys.exit(main())
