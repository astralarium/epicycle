"""The task line and the task heading, as read from a host body and written into one."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
from epicycle import fields  # noqa: E402

COMMIT = "0123456789ab"
BRANCH = "task/feat/x/repo-12.2"


def read(line: str) -> tuple[str, str, str, int]:
    found = fields.task_line(line)
    assert found is not None
    return found.task, found.title, found.status, found.rank


class TaskLineTest(unittest.TestCase):
    def test_a_line_of_each_status_reads_back_with_its_box_or_strike(self) -> None:
        for status, rank, mark in (
            (fields.PLANNED_STATUS, fields.PLANNED, "- [ ] repo#12.2 fix: the x:"),
            (fields.started_status(BRANCH), fields.STARTED, "- [ ] repo#12.2 fix: the x:"),
            (fields.review_status(2, BRANCH), fields.STARTED, "- [ ] repo#12.2 fix: the x:"),
            (fields.blocked_status("#30"), fields.STARTED, "- [ ] repo#12.2 fix: the x:"),
            (COMMIT, fields.DONE, "- [x] repo#12.2 fix: the x:"),
            (fields.cancelled_status("covered"), fields.CANCELLED, "- ~~repo#12.2 fix: the x~~:"),
        ):
            with self.subTest(status=status):
                line = fields.TaskLine("repo#12.2", "fix: the x", status).text()
                self.assertEqual(line, f"{mark} {status}")
                self.assertEqual(read(line), ("repo#12.2", "fix: the x", status, rank))

    def test_the_status_decides_the_reading_whatever_the_box_holds(self) -> None:
        started = fields.started_status(BRANCH)
        for line, status, rank in (
            (f"- [x] repo#12.2 X: {started}", started, fields.STARTED),
            ("- [x] repo#12.2 X: Planned", "Planned", fields.PLANNED),
            (f"- [ ] repo#12.2 X: {COMMIT}", COMMIT, fields.DONE),
            ("- [x] repo#12.2 X", "Planned", fields.PLANNED),
            ("- [x] repo#12.2 X: checked", "Planned", fields.PLANNED),
            (f"- [x] repo#12.2 X: {COMMIT} reverted", "Planned", fields.PLANNED),
            ("- [ ] repo#12.2 X: Cancelled: covered", "Planned", fields.PLANNED),
        ):
            with self.subTest(line=line):
                self.assertEqual(read(line)[2:], (status, rank))

    def test_a_note_after_a_started_statuss_opening_words_keeps_the_task_started(self) -> None:
        for status in (
            "In progress, on hold",
            f"{fields.review_status(1, BRANCH)}: waiting: CI",
            "Blocked by the user's word: see the PR",
            f"{fields.started_status(BRANCH)}: rebased onto: {COMMIT}",
            "Blocked by #30, was: Planned",
        ):
            with self.subTest(status=status):
                line = f"- [ ] repo#12.2 fix: the x: {status}"
                self.assertEqual(read(line)[1:], ("fix: the x", status, fields.STARTED))

    def test_a_struck_line_reads_cancelled_whatever_its_status(self) -> None:
        for end in ("", " Planned", f" {COMMIT}"):
            with self.subTest(end=end):
                self.assertEqual(read(f"- ~~repo#12.2 X~~:{end}")[3], fields.CANCELLED)


class HeadingTest(unittest.TestCase):
    def test_a_task_heading_reads_back_its_task(self) -> None:
        self.assertEqual(fields.heading_task(fields.heading("repo#12.2", "X")), "repo#12.2")
        self.assertIsNone(fields.heading_task("## Review"))


if __name__ == "__main__":
    unittest.main()
