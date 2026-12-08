"""Two tests, one of them skipped."""

import unittest


class OneSkip(unittest.TestCase):
    def test_passes(self):
        pass

    @unittest.skip("the fixture's skip")
    def test_skipped(self):
        pass
