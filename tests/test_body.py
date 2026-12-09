"""A body's sections and marked part (lib/epicycle/body.py)."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
from epicycle import body  # noqa: E402

MARK = "<!-- m -->"


class BodyTest(unittest.TestCase):
    def test_put_marked_replaces_the_text_between_the_markers_alone(self):
        text = f"Top.\n{MARK}\nold\n{MARK}\nBottom."
        self.assertEqual(body.put_marked(text, MARK, "new\nlines"), f"Top.\n{MARK}\nnew\nlines\n{MARK}\nBottom.")

    def test_marked_reads_the_text_between_the_markers_and_none_without_them(self):
        self.assertEqual(body.marked(f"a\n{MARK}\nx\ny\n{MARK}\nb", MARK), "x\ny")
        self.assertIsNone(body.marked("a\nb", MARK))

    def test_a_body_without_markers_gains_the_marked_text_after_its_opening_text(self):
        self.assertEqual(body.put_marked("- Epic: #1\n\n## Tasks\n\n- one", MARK, "x"),
                         f"- Epic: #1\n\n{MARK}\nx\n{MARK}\n\n## Tasks\n\n- one")

    def test_a_body_without_markers_gains_the_marked_text_after_its_first_heading_section(self):
        self.assertEqual(body.put_marked("\n## A\n\na\n\n## B\nb", MARK, "x"),
                         f"## A\n\na\n\n{MARK}\nx\n{MARK}\n\n## B\nb")

    def test_a_heading_inside_a_fenced_block_opens_no_section(self):
        text = "## A\n```\n## not\n```\n## B"
        self.assertEqual(body.put_marked(text, MARK, "x"), f"## A\n```\n## not\n```\n\n{MARK}\nx\n{MARK}\n\n## B")

    def test_a_marker_inside_a_fenced_block_is_text(self):
        text = f"```\n{MARK}\n```\n{MARK}\nold\n{MARK}"
        self.assertEqual(body.marked(text, MARK), "old")
        self.assertEqual(body.put_marked(text, MARK, "new"), f"```\n{MARK}\n```\n{MARK}\nnew\n{MARK}")

    def test_an_empty_body_gains_the_marked_text_alone(self):
        self.assertEqual(body.put_marked("", MARK, "x"), f"{MARK}\nx\n{MARK}")

    def test_a_body_keeps_its_crlf_line_ends(self):
        self.assertEqual(body.put_marked("## A\r\na", MARK, "x"), f"## A\r\na\r\n\r\n{MARK}\r\nx\r\n{MARK}")

    def test_a_body_holding_one_marker_is_refused(self):
        with self.assertRaisesRegex(ValueError, "holds 1"):
            body.put_marked(f"a\n{MARK}\nb", MARK, "x")


if __name__ == "__main__":
    unittest.main()
