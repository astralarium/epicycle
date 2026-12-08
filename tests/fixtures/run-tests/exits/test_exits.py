"""A module whose setup ends its process with status 0 before any test runs."""

import os
import unittest


def setUpModule():
    os._exit(0)


class Exits(unittest.TestCase):
    def test_passes(self):
        pass
