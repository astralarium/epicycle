"""One passing test and one failing test."""

import unittest


class Failing(unittest.TestCase):
    def test_passes(self):
        pass

    def test_fails(self):
        self.fail("the failing fixture's message")
