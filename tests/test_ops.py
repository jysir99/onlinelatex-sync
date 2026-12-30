from __future__ import annotations

import random
import unittest

from onlinelatex_sync.ops import (
    RangeError,
    append_text,
    apply_text_op,
    decode_overleaf_text,
    delete_lines,
    get_line,
    insert_lines,
    line_count,
    replace_lines,
    resolve_comment_anchor,
    replace_op,
    replace_text,
    split_lines,
    unified_diff,
)


class EncodingTests(unittest.TestCase):
    def test_ascii_is_unchanged(self) -> None:
        self.assertEqual(decode_overleaf_text("hello"), "hello")

    def test_latin1_byte_view_of_chinese(self) -> None:
        text = "中文测试：你好，世界！"
        mangled = text.encode("utf-8").decode("latin-1")
        self.assertEqual(decode_overleaf_text(mangled), text)

    def test_invalid_byte_view_is_returned_as_is(self) -> None:
        self.assertEqual(decode_overleaf_text("é"), "é")


class LineTests(unittest.TestCase):
    def test_split_preserves_trailing_empty_line(self) -> None:
        self.assertEqual(split_lines("a\nb\n"), ["a", "b", ""])
        self.assertEqual(line_count("a\nb\n"), 3)

    def test_get_line(self) -> None:
        self.assertEqual(get_line("a\nb\nc\n", 2), "b")
        with self.assertRaises(RangeError):
            get_line("a\n", 3)

    def test_replace_single_line(self) -> None:
        self.assertEqual(replace_lines("a\nb\nc\n", 2, 2, "B"), "a\nB\nc\n")

    def test_replace_range_with_multiple_lines(self) -> None:
        self.assertEqual(
            replace_lines("a\nb\nc\nd\n", 2, 3, "x\ny\nz"),
            "a\nx\ny\nz\nd\n",
        )

    def test_replace_range_with_empty_text_keeps_one_empty_line(self) -> None:
        self.assertEqual(replace_lines("a\nb\n", 1, 1, ""), "\nb\n")

    def test_insert_before(self) -> None:
        self.assertEqual(insert_lines("a\nb\n", 2, "x"), "a\nx\nb\n")

    def test_insert_at_end(self) -> None:
        self.assertEqual(insert_lines("a\nb\n", 3, "x"), "a\nb\nx\n")
        self.assertEqual(insert_lines("a\nb", 3, "x"), "a\nb\nx")
        self.assertEqual(append_text("a\nb\n", "x"), "a\nb\nx")
        self.assertEqual(append_text("a\nb", "x"), "a\nb\nx")

    def test_delete_lines(self) -> None:
        self.assertEqual(delete_lines("a\nb\nc\n", 2, 2), "a\nc\n")
        self.assertEqual(delete_lines("a\nb\nc", 1, 2), "c")

    def test_bad_range(self) -> None:
        with self.assertRaises(RangeError):
            replace_lines("a\n", 0, 1, "x")
        with self.assertRaises(RangeError):
            insert_lines("a\n", 4, "x")


class CommentAnchorTests(unittest.TestCase):
    def test_whole_line(self) -> None:
        anchor = resolve_comment_anchor("alpha\nbeta\ngamma\n", 2)
        self.assertEqual((anchor.line, anchor.offset, anchor.quote), (2, 6, "beta"))

    def test_quote_inside_line(self) -> None:
        anchor = resolve_comment_anchor("hello world", 1, quote="world")
        self.assertEqual(anchor.offset, 6)
        self.assertEqual(anchor.quote, "world")

    def test_quote_after_unicode_prefix(self) -> None:
        text = "第一行\n第二行 abc\n"
        anchor = resolve_comment_anchor(text, 2, quote="abc")
        self.assertEqual(anchor.offset, text.index("abc"))

    def test_occurrence_selects_match(self) -> None:
        anchor = resolve_comment_anchor("x x x", 1, quote="x", occurrence=2)
        self.assertEqual(anchor.offset, 2)
        with self.assertRaises(RangeError):
            resolve_comment_anchor("x x x", 1, quote="x")

    def test_missing_quote_and_empty_line(self) -> None:
        with self.assertRaises(RangeError):
            resolve_comment_anchor("abc", 1, quote="zzz")
        with self.assertRaises(RangeError):
            resolve_comment_anchor("abc\n\n", 2)
        with self.assertRaises(RangeError):
            resolve_comment_anchor("abc", 1, quote="")

    def test_bad_line_and_occurrence(self) -> None:
        with self.assertRaises(RangeError):
            resolve_comment_anchor("abc\n", 3)
        with self.assertRaises(RangeError):
            resolve_comment_anchor("abc", 1, quote="a", occurrence=0)
        with self.assertRaises(RangeError):
            resolve_comment_anchor("abc", 1, quote="a", occurrence=2)


class OpTests(unittest.TestCase):
    def test_noop(self) -> None:
        self.assertEqual(replace_op("abc", "abc"), [])

    def test_insert(self) -> None:
        op = replace_op("abc", "abXc")
        self.assertEqual(apply_text_op("abc", op), "abXc")

    def test_delete(self) -> None:
        op = replace_op("abcd", "ad")
        self.assertEqual(apply_text_op("abcd", op), "ad")

    def test_replace(self) -> None:
        op = replace_op("one two three", "one 2 three")
        self.assertEqual(apply_text_op("one two three", op), "one 2 three")

    def test_combined_delete_insert_component(self) -> None:
        self.assertEqual(apply_text_op("abc", [{"p": 1, "d": "b", "i": "X"}]), "aXc")

    def test_multiline(self) -> None:
        old = "a\nb\nc\nd\ne\n"
        new = "a\nB\nc\nD\nE\ne\n"
        op = replace_op(old, new)
        self.assertEqual(apply_text_op(old, op), new)

    def test_chinese(self) -> None:
        old = "第一行\n第二行\n"
        new = "第一行\n第二行修改\n"
        op = replace_op(old, new)
        self.assertEqual(apply_text_op(old, op), new)

    def test_random_roundtrip(self) -> None:
        rng = random.Random(1234)
        alphabet = "abc \n中é"
        for _ in range(200):
            old = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 40)))
            new = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 40)))
            op = replace_op(old, new)
            self.assertEqual(apply_text_op(old, op), new, (old, new, op))

    def test_large_fallback(self) -> None:
        old = "a" * 5000
        new = "b" * 5000
        op = replace_op(old, new, max_diff_chars=1000)
        self.assertEqual(apply_text_op(old, op), new)


class ReplaceTextTests(unittest.TestCase):
    def test_literal_one(self) -> None:
        text, n = replace_text("x x x", "x", "y", count=1)
        self.assertEqual((text, n), ("y x x", 1))

    def test_literal_all(self) -> None:
        text, n = replace_text("x x x", "x", "y", count=0)
        self.assertEqual((text, n), ("y y y", 3))

    def test_regex(self) -> None:
        text, n = replace_text("a1 a2", r"a(\d)", r"b\1", count=0, regex=True)
        self.assertEqual((text, n), ("b1 b2", 2))

    def test_not_found(self) -> None:
        text, n = replace_text("abc", "z", "y")
        self.assertEqual((text, n), ("abc", 0))


class DiffTests(unittest.TestCase):
    def test_unified_diff(self) -> None:
        diff = unified_diff("a\nb\n", "a\nc\n")
        self.assertIn("-b", diff)
        self.assertIn("+c", diff)


if __name__ == "__main__":
    unittest.main()
