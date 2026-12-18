from __future__ import annotations

import unittest

from onlinelatex_sync.history import (
    HistoryBinaryError,
    HistoryUpdate,
    get_diff_texts,
    get_version_text,
    latest_version,
    reconstruct,
)


class FakeHttp:
    def __init__(self, components):
        self.components = components

    def get_file_diff(self, path, from_version, to_version):
        return self.components


class ReconstructTests(unittest.TestCase):
    def test_snapshot(self) -> None:
        components = [{"u": "line1\nline2\n"}]
        self.assertEqual(reconstruct(components, "to"), "line1\nline2\n")
        self.assertEqual(reconstruct(components, "from"), "line1\nline2\n")

    def test_insert_delete(self) -> None:
        components = [
            {"u": "abc"},
            {"d": "OLD"},
            {"i": "NEW"},
            {"u": "xyz"},
        ]
        self.assertEqual(reconstruct(components, "from"), "abcOLDxyz")
        self.assertEqual(reconstruct(components, "to"), "abcNEWxyz")

    def test_chinese(self) -> None:
        components = [{"u": "中文"}, {"i": "你好"}]
        self.assertEqual(reconstruct(components, "to"), "中文你好")
        self.assertEqual(reconstruct(components, "from"), "中文")

    def test_binary(self) -> None:
        with self.assertRaises(HistoryBinaryError):
            reconstruct({"binary": True}, "to")

    def test_bad_side(self) -> None:
        with self.assertRaises(ValueError):
            reconstruct([{"u": "x"}], "middle")


class HistoryUpdateTests(unittest.TestCase):
    def test_add_remove_rename(self) -> None:
        add = HistoryUpdate.from_dict({
            "fromV": 1, "toV": 2,
            "meta": {"users": [{"first_name": "A", "last_name": "B"}], "end_ts": 1},
            "project_ops": [{"add": {"pathname": "a.tex"}, "atV": 1}],
        })
        self.assertTrue(add.touches("a.tex"))
        self.assertIn("added", add.summary("a.tex"))
        self.assertEqual(add.version_label, "v2")
        self.assertEqual(add.user_names, "A B")

        rename = HistoryUpdate.from_dict({
            "fromV": 2, "toV": 3,
            "project_ops": [{"rename": {"pathname": "a.tex", "newPathname": "b.tex"}, "atV": 2}],
        })
        self.assertTrue(rename.touches("a.tex"))
        self.assertTrue(rename.touches("b.tex"))
        self.assertIn("renamed", rename.summary("b.tex"))

        edit = HistoryUpdate.from_dict({
            "fromV": 3, "toV": 5,
            "pathnames": ["main.tex"],
        })
        self.assertTrue(edit.touches("main.tex"))
        self.assertFalse(edit.touches("other.tex"))
        self.assertEqual(edit.version_label, "v3-v5")

    def test_latest_version(self) -> None:
        updates = [
            HistoryUpdate.from_dict({"fromV": 1, "toV": 2}),
            HistoryUpdate.from_dict({"fromV": 7, "toV": 9}),
        ]
        self.assertEqual(latest_version(updates), 9)


class SnapshotHelperTests(unittest.TestCase):
    def test_version_text(self) -> None:
        http = FakeHttp([{"u": "hello\n"}])
        self.assertEqual(get_version_text(http, "main.tex", 4), "hello\n")

    def test_diff_texts(self) -> None:
        http = FakeHttp([{"u": "a"}, {"d": "b"}, {"i": "c"}])
        frm, to, components = get_diff_texts(http, "main.tex", 1, 2)
        self.assertEqual(frm, "ab")
        self.assertEqual(to, "ac")
        self.assertEqual(components, [{"u": "a"}, {"d": "b"}, {"i": "c"}])


if __name__ == "__main__":
    unittest.main()
