"""A body's sections, marked part and Decisions (lib/epicycle/body.py)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
from epicycle import body  # noqa: E402

MARK = "<!-- m -->"


class BodyTest(unittest.TestCase):
    def test_a_replaced_passage_keeps_every_other_line_and_the_bodys_line_endings(self) -> None:
        for newline in ("\n", "\r\n"):
            with self.subTest(newline=newline):
                text = newline.join(["Top. ", "a", "b", "", "End.", ""])
                self.assertEqual(
                    body.replaced(text, "a\nb", "c\nd"),
                    newline.join(["Top. ", "c", "d", "", "End.", ""]),
                )

    def test_a_passage_the_body_lacks_or_holds_twice_raises(self) -> None:
        for text, old, new in (
            ("a\nb", "c", "d"),
            ("a\nb", "c", ""),
            ("x\nx", "x", "y"),
            ("- a\n- a\n- a", "- a\n- a", "- a"),
            ("- a\n- c", "- a\n- b", "- a"),
            ("Status: blocked\nNotes: done", "Status: open", "done"),
        ):
            with self.subTest(text=text, old=old):
                with self.assertRaises(ValueError):
                    body.replaced(text, old, new)

    def test_an_insertion_whose_new_passage_the_body_holds_raises(self) -> None:
        for new in ("- a\n- b", "- b\n- a"):
            with self.subTest(new=new):
                once = body.replaced("- a\nEnd.", "- a", new)
                self.assertEqual(once, f"{new}\nEnd.")
                with self.assertRaisesRegex(ValueError, "--new"):
                    body.replaced(once, "- a", new)
        with self.assertRaisesRegex(ValueError, "--new"):
            body.replaced("- #3\n- #12", "- #3", "- #3\n- #1")

    def test_an_empty_old_passage_gives_a_body_without_text_the_new_one(self) -> None:
        for text in ("", "\n\n"):
            with self.subTest(text=text):
                self.assertEqual(body.replaced(text, "", "New."), "New.")
        self.assertEqual(body.replaced("\r\n", "", "a\nb"), "a\r\nb")
        with self.assertRaisesRegex(ValueError, "--old"):
            body.replaced("Text.", "", "New.")

    def test_a_shortened_passage_is_replaced(self) -> None:
        self.assertEqual(body.replaced("One. Two.\nEnd.", "One. Two.", "One."), "One.\nEnd.")

    def test_whole_lines_dropped_leave_no_stray_blank_line(self) -> None:
        for text, old, left in (
            ("- a\n- b\n- c", "- b", "- a\n- c"),
            ("- a\n- b\n- c", "- b\n", "- a\n- c"),
            ("- a\n- b\n\nNext.", "- b", "- a\n\nNext."),
            ("Top.\n\n## A\n\na\n\n## B", "## A\n\na", "Top.\n\n## B"),
            ("Top.\n\n## A\n\na\n\n## B", "## A\n\na\n", "Top.\n\n## B"),
            ("## A\n\na\n\n## B", "## A\n\na", "## B"),
            ("Top.\n\n## A\n", "## A", "Top.\n"),
            ("Top.\n\n## A", "## A", "Top."),
            ("One two three.", " two", "One three."),
        ):
            with self.subTest(text=text, old=old):
                self.assertEqual(body.replaced(text, old, ""), left)

    def test_only_a_missing_section_has_no_answer_on_pending_items(self) -> None:
        section = "## Needs attention\n\n"
        for text, wanted in (
            ("Text.", None),
            (section, False),
            (f"{section}Nothing open.", False),
            (f"{section}- [x] A", False),
            (f"{section}- [x] A\n- [ ] B", True),
        ):
            with self.subTest(text=text):
                self.assertIs(body.pending(text), wanted)

    def test_put_marked_replaces_the_text_between_the_markers_alone(self) -> None:
        text = f"Top.\n{MARK}\nold\n{MARK}\nBottom."
        self.assertEqual(
            body.put_marked(text, MARK, "new\nlines"), f"Top.\n{MARK}\nnew\nlines\n{MARK}\nBottom."
        )

    def test_marked_reads_the_text_between_the_markers_and_none_without_them(self) -> None:
        self.assertEqual(body.marked(f"a\n{MARK}\nx\ny\n{MARK}\nb", MARK), "x\ny")
        self.assertIsNone(body.marked("a\nb", MARK))

    def test_a_body_without_markers_gains_the_marked_text_after_its_opening_text(self) -> None:
        self.assertEqual(
            body.put_marked("- Epic: #1\n\n## Tasks\n\n- one", MARK, "x"),
            f"- Epic: #1\n\n{MARK}\nx\n{MARK}\n\n## Tasks\n\n- one",
        )

    def test_a_body_without_markers_gains_the_marked_text_after_its_first_heading_section(
        self,
    ) -> None:
        self.assertEqual(
            body.put_marked("\n## A\n\na\n\n## B\nb", MARK, "x"),
            f"## A\n\na\n\n{MARK}\nx\n{MARK}\n\n## B\nb",
        )

    def test_a_heading_inside_a_fenced_block_opens_no_section(self) -> None:
        text = "## A\n```\n## not\n```\n## B"
        self.assertEqual(
            body.put_marked(text, MARK, "x"), f"## A\n```\n## not\n```\n\n{MARK}\nx\n{MARK}\n\n## B"
        )

    def test_the_fenced_blocks_of_a_section_are_read_in_order_and_none_without_a_fence(
        self,
    ) -> None:
        two = "## Up\n\n```\nfeat: a\n\n## b\n```\n\n  ~~~md\n  ## c\n    ```\n  ~~~\n\n"
        for name, text, held in (
            ("two blocks", f"{two}## Next\n\n```\nd\n```\n", ["feat: a\n\n## b", "## c\n  ```"]),
            ("no fence", "## Up\n\nfeat: a\n\n## Next\n\n```\nd\n```\n", []),
            ("a block left open", "## Up\n\n```\nfeat: a\n\n## Next\n", []),
            ("no section", "```\nd\n```\n", []),
        ):
            with self.subTest(name):
                self.assertEqual(body.fenced(text, "Up"), held)

    def test_a_dropped_item_goes_with_its_sub_bullets_and_the_rest_stays(self) -> None:
        head, tail = "Top.\n\n## Needs attention\n\n", "\n\n## Next\n\n  - c\n"
        item, other = "- [ ] **Send.** Read.\n  - a\n  - b", "- [ ] **Ask.** Which?\n  - c"
        for name, held, left in (
            ("the first", f"{item}\n{other}", other),
            ("the last", f"{other}\n{item}", other),
            ("a checked one", f"{other}\n{item.replace('[ ]', '[x]')}", other),
            ("the only one", item, body.EMPTY_AGAIN),
            ("none of the name", other, other),
        ):
            with self.subTest(name):
                self.assertEqual(
                    body.drop_need(f"{head}{held}{tail}", "Send"), f"{head}{left}{tail}"
                )

    def test_a_marker_inside_a_fenced_block_is_text(self) -> None:
        text = f"```\n{MARK}\n```\n{MARK}\nold\n{MARK}"
        self.assertEqual(body.marked(text, MARK), "old")
        self.assertEqual(
            body.put_marked(text, MARK, "new"), f"```\n{MARK}\n```\n{MARK}\nnew\n{MARK}"
        )

    def test_an_item_on_a_body_opening_with_a_marked_part_stays_once_the_part_is_replaced(
        self,
    ) -> None:
        for gap in ("", "\n"):
            with self.subTest(gap=gap):
                held = body.put_need(f"{MARK}\n{gap}## A\n\na\n{MARK}\n\n## B\n", "N", "text")
                self.assertEqual(
                    body.put_marked(held, MARK, "## A\n\nnew"),
                    "## Needs attention\n\n- [ ] **N.** text\n\n"
                    f"{MARK}\n## A\n\nnew\n{MARK}\n\n## B\n",
                )

    def test_an_empty_body_gains_the_marked_text_alone(self) -> None:
        self.assertEqual(body.put_marked("", MARK, "x"), f"{MARK}\nx\n{MARK}")

    def test_a_body_keeps_its_crlf_line_ends(self) -> None:
        self.assertEqual(
            body.put_marked("## A\r\na", MARK, "x"), f"## A\r\na\r\n\r\n{MARK}\r\nx\r\n{MARK}"
        )

    def test_a_body_holding_one_marker_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "holds 1"):
            body.put_marked(f"a\n{MARK}\nb", MARK, "x")


DECISIONS = "## Decisions\n\n"


class DecisionTest(unittest.TestCase):
    def test_a_decisions_later_lines_are_indented_two_spaces_and_its_table_follows_a_blank_line(
        self,
    ) -> None:
        self.assertEqual(
            body.decision_lines("Budgets", "Each task:\n- a list\n| Task | Header |\n|---|---|\n"),
            ["- **Budgets.** Each task:", "  - a list", "", "  | Task | Header |", "  |---|---|"],
        )

    def test_a_table_row_inside_a_fenced_block_takes_no_blank_line(self) -> None:
        self.assertEqual(
            body.decision_lines("a", "A\n```\nfoo\n| x |\n```"),
            ["- **a.** A", "  ```", "  foo", "  | x |", "  ```"],
        )

    def test_a_decisions_indented_lines_keep_their_indent_relative_to_each_other(self) -> None:
        self.assertEqual(
            body.decision_lines("a", "A\n  - b\n    - c"), ["- **a.** A", "  - b", "    - c"]
        )

    def test_a_new_decision_replaces_the_empty_section_line(self) -> None:
        self.assertEqual(
            body.put_decision(f"{DECISIONS}Nothing yet.\n\n## Notes\n\nx", "a", "A"),
            f"{DECISIONS}- **a.** A\n\n## Notes\n\nx",
        )

    def test_a_decision_after_a_table_follows_a_blank_line(self) -> None:
        text = f"{DECISIONS}- **a.** A\n\n  | x |\n  |---|\n"
        self.assertEqual(
            body.put_decision(text, "b", "B"),
            f"{DECISIONS}- **a.** A\n\n  | x |\n  |---|\n\n- **b.** B\n",
        )

    def test_a_bullet_inside_a_fenced_block_is_no_decision(self) -> None:
        text = f"{DECISIONS}- **a.** A\n  ```\n- **b.** fenced\n  ```\n"
        self.assertEqual(
            body.put_decision(text, "b", "B"),
            f"{DECISIONS}- **a.** A\n  ```\n- **b.** fenced\n  ```\n- **b.** B\n",
        )

    def test_a_decision_without_a_bold_name_stays_and_a_new_one_follows_it(self) -> None:
        self.assertEqual(
            body.put_decision(f"{DECISIONS}- Plain rule.\n", "a", "A"),
            f"{DECISIONS}- Plain rule.\n- **a.** A\n",
        )

    def test_unindented_text_right_after_a_decision_is_refused_naming_the_line(self) -> None:
        with self.assertRaisesRegex(
            ValueError,
            "the Decisions hold the line 'lazy text' right after a Decision; "
            "indent the line two spaces under that Decision",
        ):
            body.put_decision(f"{DECISIONS}- **a.** A\nlazy text\n- **b.** B\n", "a", "X")

    def test_prose_after_a_blank_line_stays_and_a_new_decision_goes_ahead_of_it(self) -> None:
        self.assertEqual(
            body.put_decision(f"{DECISIONS}- **a.** A\n\nProse.\n", "b", "B"),
            f"{DECISIONS}- **a.** A\n- **b.** B\n\nProse.\n",
        )

    def test_a_numbered_decision_is_refused_naming_the_line(self) -> None:
        with self.assertRaisesRegex(
            ValueError,
            "the Decisions hold the numbered line '1. \\*\\*a.\\*\\* A'; make it a - bullet",
        ):
            body.put_decision(f"{DECISIONS}1. **a.** A\n", "a", "X")

    def test_a_new_decision_goes_after_the_last_one_of_grouped_decisions_and_the_rest_stays(
        self,
    ) -> None:
        kit = "<details><summary><b>Kit</b></summary>\n\n- **a.** A\n</details>\n"
        hosting = "<details><summary><b>Hosting</b></summary>\n\n- **b.** B\n"
        self.assertEqual(
            body.put_decision(f"{DECISIONS}{kit}{hosting}</details>\n", "c", "C"),
            f"{DECISIONS}{kit}{hosting}- **c.** C\n\n</details>\n",
        )

    def test_a_decision_replacing_one_with_a_table_by_text_drops_the_blank_line_before_the_next_decision(
        self,
    ) -> None:
        self.assertEqual(
            body.put_decision(
                f"{DECISIONS}- **a.** A\n\n  | x |\n  |---|\n\n- **b.** B\n", "a", "New"
            ),
            f"{DECISIONS}- **a.** New\n- **b.** B\n",
        )

    def test_an_empty_decision_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "the Decision's text is empty"):
            body.put_decision(DECISIONS, "a", "\n \n")

    def test_a_decision_that_leaves_a_block_open_is_refused(self) -> None:
        for held in ("A\n\n```sh\nx\n", "A\n\n<details>\nx\n", "A\n\n```\nx\n  ```\n"):
            with self.subTest(held=held), self.assertRaisesRegex(ValueError, "the Decision a"):
                body.put_decision(DECISIONS, "a", held)

    def test_a_decision_can_open_with_a_fence_or_a_code_span(self) -> None:
        text = body.put_decision(DECISIONS, "a", "```sh\nx\n```")
        self.assertEqual(text, f"{DECISIONS}- **a.**\n  ```sh\n  x\n  ```\n")
        self.assertEqual(
            body.put_decision(text, "a", "```x``` is a span."),
            f"{DECISIONS}- **a.** ```x``` is a span.\n",
        )

    def test_a_body_keeps_its_crlf_line_ends(self) -> None:
        self.assertEqual(
            body.put_decision("## Decisions\r\n\r\n- **a.** A\r\n", "a", "B"),
            "## Decisions\r\n\r\n- **a.** B\r\n",
        )


if __name__ == "__main__":
    unittest.main()
