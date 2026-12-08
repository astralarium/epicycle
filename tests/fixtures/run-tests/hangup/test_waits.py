"""A test that logs its process id to RUN_TESTS_LOG, then waits a minute."""

import os
import time
import unittest


class Waits(unittest.TestCase):
    def test_waits(self):
        with open(os.environ["RUN_TESTS_LOG"], "a") as log:
            log.write(f"{os.getpid()} {self.id()}\n")
        time.sleep(60)
