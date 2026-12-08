"""Appends a line to the log RUN_TESTS_LOG names: the process id and a label."""

import os


def record(label):
    with open(os.environ["RUN_TESTS_LOG"], "a") as log:
        log.write(f"{os.getpid()} {label}\n")
