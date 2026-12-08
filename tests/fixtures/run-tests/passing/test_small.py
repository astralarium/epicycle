"""Two tests; one checks its process blocks no signal, one leaves a file in the temporary
directory."""

import signal
import tempfile
import unittest

from record import record


class Small(unittest.TestCase):
    def test_logs(self):
        record(self.id())
        self.assertEqual(signal.pthread_sigmask(signal.SIG_BLOCK, []), set())

    def test_leaves_a_file(self):
        record(self.id())
        tempfile.mkstemp()
