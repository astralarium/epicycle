"""Two tests; one checks its process blocks neither SIGINT nor SIGTERM, one leaves a file in the
temporary directory."""

import signal
import tempfile
import unittest

from record import record


class Small(unittest.TestCase):
    def test_logs(self):
        record(self.id())
        blocked = signal.pthread_sigmask(signal.SIG_BLOCK, [])
        self.assertNotIn(signal.SIGINT, blocked)
        self.assertNotIn(signal.SIGTERM, blocked)

    def test_leaves_a_file(self):
        record(self.id())
        tempfile.mkstemp()
