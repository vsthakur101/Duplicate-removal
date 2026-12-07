import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dupes import cli, space


class SpaceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="dupes-space-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def put(self, relative, content):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def scanner(self, depth=1, top=20):
        return space.DiskScan(depth, top, "logical_bytes", lambda *_: None)

    def test_tree_rollup_ranking_and_depth(self):
        a = self.put("large/nested/a", b"12345678")
        b = self.put("large/.hidden", b"123")
        c = self.put("small/c", b"12")
        root_file = self.put("top", b"1")
        report = self.scanner(top=1).scan(self.root)
        self.assertEqual(report["total"]["logical_bytes"], 14)
        self.assertEqual(report["total"]["files"], 4)
        self.assertEqual(report["total"]["allocated_bytes"], sum(
            path.stat().st_blocks * 512 for path in (a, b, c, root_file)))
        self.assertEqual([(Path(row["path"]).name, row["logical_bytes"])
                          for row in report["directories"]], [("large", 11)])
        deeper = self.scanner(depth=None).scan(self.root)
        self.assertEqual(deeper["total"], report["total"])
        self.assertEqual([Path(row["path"]).name for row in deeper["directories"]],
                         ["large", "nested", "small"])

    def test_links_are_not_followed_or_double_counted(self):
        first = self.put("a/original", b"bytes")
        (self.root / "b").mkdir()
        os.link(first, self.root / "b" / "hard")
        (self.root / "alias").symlink_to(self.root / "a", target_is_directory=True)
        report = self.scanner().scan(self.root)
        self.assertEqual(report["total"]["logical_bytes"], 5)
        self.assertEqual(report["total"]["files"], 1)
        self.assertEqual(report["skipped"], {"hard link already counted": 1,
                                              "symlink or special file": 1})

    def test_permission_error_marks_ancestor_total_partial(self):
        self.put("mixed/private/file", b"hidden")
        self.put("mixed/visible", b"shown")
        original = os.open

        def open_except_private(path, *args, **kwargs):
            if path == "private":
                raise PermissionError("fixture access denied")
            return original(path, *args, **kwargs)

        with patch("dupes.space.os.open", side_effect=open_except_private):
            report = self.scanner().scan(self.root)
        self.assertTrue(report["total"]["partial"])
        self.assertTrue(report["directories"][0]["partial"])
        self.assertEqual(report["unreadable_entries"], 1)
        self.assertEqual(report["total"]["logical_bytes"], 5)

    def test_repeated_subtree_is_not_charged_to_second_root(self):
        self.put("data/Users/local", b"123")
        self.put("system/Resource", b"45678")
        scan = self.scanner()
        data = scan.scan(self.root / "data", "Data")
        system = scan.scan(self.root, "System")
        self.assertEqual(data["total"]["logical_bytes"], 3)
        self.assertEqual(system["total"]["logical_bytes"], 5)
        self.assertEqual(system["skipped"]["directory already counted"], 1)

    @unittest.skipUnless(sys.platform == "darwin", "macOS startup roots")
    def test_whole_mac_visits_data_before_system(self):
        with patch("dupes.space.DATA_ROOT", self.root):
            data, system = space.scan_roots(None, True)
        self.assertEqual(data[:2], (self.root, "Data"))
        self.assertEqual(system[:2], (Path("/"), "System"))
        self.assertIn("/System/Volumes", system[2])

    def test_json_report_uses_selected_metric(self):
        self.put("folder/file", b"data")
        args = cli.parser().parse_args(["space", str(self.root), "--logical", "--json"])
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(cli.run(args), 0)
        data = json.loads(stdout.getvalue())
        self.assertEqual(data["metric"], "logical_bytes")
        self.assertTrue(data["complete"])
        self.assertEqual(data["volumes"][0]["total"]["logical_bytes"], 4)
