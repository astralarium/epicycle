"""The form of each line `epc` reads back from a host body."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
from epicycle import fields  # noqa: E402

COMMIT = "0123456789ab"


def read(line: str) -> tuple[str, str, str, int]:
    found = fields.task_line(line)
    assert found is not None
    return found.name, found.title, found.status, found.rank


class TaskLineTest(unittest.TestCase):
    def test_a_line_of_each_status_reads_back_with_its_box_or_strike(self) -> None:
        for status, rank, mark, end in (
            (fields.PLANNED_STATUS, fields.PLANNED, "- [ ] ", ""),
            (fields.STARTED_STATUS, fields.STARTED, "- [ ] ", ""),
            (fields.blocked_status("#30"), fields.STARTED, "- [ ] ", ""),
            (fields.blocked_status("owner/lib#4"), fields.STARTED, "- [ ] ", ""),
            (COMMIT, fields.DONE, "- [x] ", ""),
            (fields.cancelled_status("covered: by #12.1"), fields.CANCELLED, "- ~~", "~~"),
        ):
            for title in (
                "fix: the x",
                "Report: Planned",
                "Report: Blocked by #5",
                "a: Planned b",
                "",
            ):
                with self.subTest(status=status, title=title):
                    line = fields.TaskLine("#12.2", title, status).text()
                    named = f"`#12.2` {title}" if title else "`#12.2`"
                    self.assertEqual(line, f"{mark}{named}{end}: {status}")
                    self.assertEqual(read(line), ("#12.2", title, status, rank))

    def test_the_box_is_free_and_any_other_status_or_form_is_no_task_line(self) -> None:
        self.assertEqual(read("- [X] `#12.2` X: Planned")[2], fields.PLANNED_STATUS)
        self.assertEqual(read(f"- [X] `#12.2` X: In progress: {COMMIT}")[2], COMMIT)
        for line in (
            "- [ ] `#12.2` X",
            f"- [ ] `#12.2` X: {COMMIT}",
            f"- [ ] `#12.2` X: In progress: rebased onto: {COMMIT}",
            f"- [ ] `#12.2` X: In progress: {COMMIT}",
            f"- [ ] `#12.2` X: Blocked by #5: fixed in: {COMMIT}",
            "- [x] `#12.2` X: checked",
            f"- [x] `#12.2` X: {COMMIT} reverted",
            "- [ ] `#12.2` X: In progress, on hold",
            "- [ ] `#12.2` X: Blocked by the weather",
            "- [ ] `#12.2` X: Cancelled: covered",
            "- ~~`#12.2` X~~: Cancelled",
            "- ~~`#12.2` X~~: Planned",
        ):
            with self.subTest(line=line):
                self.assertIsNone(fields.task_line(line))


class HeadingTest(unittest.TestCase):
    def test_a_task_heading_reads_back_its_tasks_name(self) -> None:
        opening = fields.collapsed(fields.section_name("#12.2", "X"), [])[0]
        for line, name in (
            ("## `#12.2` X", "#12.2"),
            (opening, "#12.2"),
            ("## Review", None),
            ("## #12.2 X", None),
            ("<details><summary><b>Decisions</b></summary>", None),
            ("<details><summary><b>Kit</b></summary>", None),
            ("<details><summary><code>#12.2</code> X</summary>", None),
        ):
            with self.subTest(line=line):
                self.assertEqual(fields.heading_task(line), name)


class CollapsedTest(unittest.TestCase):
    def test_a_collapsed_section_escapes_its_name_marks_its_code_and_reads_it_back(self) -> None:
        for name, shown in (
            ("Decisions", "Decisions"),
            (
                "`#12.2` `epc run <n>` takes A&B",
                "<code>#12.2</code> <code>epc run &lt;n&gt;</code> takes A&amp;B",
            ),
            ("`#12.2` a <code> tag", "<code>#12.2</code> a &lt;code&gt; tag"),
        ):
            with self.subTest(name=name):
                opening = f"<details><summary><b>{shown}</b></summary>"
                self.assertEqual(
                    fields.collapsed(name, ["Held."]), [opening, "", "Held.", "", "</details>"]
                )
                self.assertEqual(fields.collapsed_name(opening), name)


class WaitsForTest(unittest.TestCase):
    def test_an_entry_names_a_task_or_a_whole_issue(self) -> None:
        for entry, read in (
            ("#12.1", (None, "12", ".1")),
            ("#12", (None, "12", None)),
            ("owner/lib#14", ("owner/lib", "14", None)),
            ("repo#12", None),
            ("#12.", None),
            ("#0", None),
            ("12", None),
        ):
            with self.subTest(entry=entry):
                found = fields.WAIT.fullmatch(entry)
                self.assertEqual(found and found.group("own", "number", "k"), read)

    def test_a_waits_for_reads_the_same_in_each_form_a_person_writes(self) -> None:
        for line in (
            "- **Waits for**: #12.1, owner/lib#14.1",
            "- **Waits for:** #12.1, owner/lib#14.1",
            "- Waits for: #12.1, owner/lib#14.1",
            "- __waits for__ : #12.1, owner/lib#14.1",
            "* **WAITS FOR**: #12.1, owner/lib#14.1",
            "+ Waits For:#12.1,owner/lib#14.1",
            "1. **Waits for**: #12.1, owner/lib#14.1",
            "Waits for: #12.1, owner/lib#14.1",
            "**Waits for**: #12.1, owner/lib#14.1",
            "- [ ] **Waits for**: #12.1, owner/lib#14.1",
            "[x] Waits for: #12.1, owner/lib#14.1",
            "  - **Waits for**: #12.1, owner/lib#14.1",
            "- **Waits for** #12.1, owner/lib#14.1",
            "__Waits for__ #12.1, owner/lib#14.1",
        ):
            with self.subTest(line=line):
                self.assertEqual(fields.waits_for([line]), ["#12.1", "owner/lib#14.1"])

    def test_a_sentence_naming_waits_for_is_text(self) -> None:
        lines = [
            "Waits for the host to answer.",
            "  waits for #12.1 to finish,",
            "- The task Waits for: #12.1",
            "- **Goal**: a Waits for of `none` is refused.",
        ]
        self.assertEqual(fields.waits_for(lines), [])

    def test_an_indented_waits_for_ends_at_the_next_line_as_far_in(self) -> None:
        lines = ["  - Waits for: #12.1,", "    #12.2", "  - Other item"]
        self.assertEqual(fields.waits_for(lines), ["#12.1", "#12.2"])

    def test_each_entry_of_every_waits_for_is_read_an_empty_one_too(self) -> None:
        lines = ["- Waits for:", "- **Waits for**: none,", "  `#12.1`", "", "  text"]
        self.assertEqual(fields.waits_for(lines), ["", "none", "`#12.1`"])


class HeaderLineTest(unittest.TestCase):
    def test_each_header_line_reads_back_what_wrote_it(self) -> None:
        for line, found, value in (
            (fields.owner_line("agents[bot]"), fields.owner_in, "agents[bot]"),
            (fields.base_line("feat/x"), fields.base_in, "feat/x"),
            (fields.base_line(17), fields.base_in, "#17"),
            (fields.closes_line(17), fields.closes_in, "#17"),
        ):
            with self.subTest(line=line):
                self.assertEqual(found(line), value)

    def test_a_base_value_bare_or_outside_its_form_reads_as_written(self) -> None:
        for value in ("main", "#17", "main, after #12", "`main` (merge order)", ""):
            with self.subTest(value=value):
                self.assertEqual(fields.base_in(f"- Base: {value}"), value)

    def test_an_owner_of_a_login_and_a_session_reads_whole(self) -> None:
        self.assertEqual(fields.owner_in("- Owner: `agents[bot]/7`"), "agents[bot]/7")

    def test_an_indented_line_is_no_header_line(self) -> None:
        for line, found in (
            ("  - Owner: `x`", fields.owner_in),
            ("  - Base: main", fields.base_in),
        ):
            with self.subTest(line=line):
                self.assertIsNone(found(line))


if __name__ == "__main__":
    unittest.main()
