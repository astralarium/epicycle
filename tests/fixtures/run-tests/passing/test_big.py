"""Ten tests in a plain class and ten in a class with a class setup; each logs its process."""

import unittest

from record import record


def setUpModule():
    record("setup test_big")


class Plain(unittest.TestCase):
    def check(self):
        record(self.id())


class WithClassSetup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        record("setup WithClassSetup")

    def check(self):
        record(self.id())


def add_tests(case):
    for n in range(10):
        setattr(case, f"test_{n:02}", case.check)


add_tests(Plain)
add_tests(WithClassSetup)
