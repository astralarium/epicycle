"""Three tests, two of them skipped: one by decorator, one from its body."""

import unittest


class TwoSkips(unittest.TestCase):
    def test_passes(self):
        pass

    @unittest.skip("the fixture's skip")
    def test_skipped_by_decorator(self):
        pass

    def test_skipped_from_its_body(self):
        self.skipTest("the fixture's skip")
