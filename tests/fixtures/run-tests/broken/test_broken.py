"""A module that fails to import."""

import unittest

import a_module_that_is_missing  # noqa: F401


class Broken(unittest.TestCase):
    def test_passes(self):
        pass
