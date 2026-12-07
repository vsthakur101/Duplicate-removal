import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from dupes import actions, cli
from dupes.scan import File, discover, exact, removable_count


class DuplicateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "files"
        self.root.mkdir()

    def file(self, name, content=b"duplicate"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return File.read(path, self.root, path.stat())

    def scan(self, *options):
        args = cli.parser().parse_args(["scan", str(self.root), *options])
        skipped, warnings = Counter(), []
        files = list(discover(args, warnings, skipped))
        groups, links = exact(files, warnings)
        self.assertEqual(warnings, [])
        return groups, links, skipped

    def test_exact_bytes_and_safe_traversal(self):
        a = self.file("source.pdf")
        b = self.file("nested/copy\n.mov")
        self.file("different.jpg", b"not equal")
        hidden = self.file(".hidden")
        self.file("Test.photoslibrary/internal.jpg")
        linked = self.file("linked.jpg", b"linked-only")
        os.link(linked.path, self.root / "also-linked.jpg")
        (self.root / "alias").symlink_to(a.path)
        groups, links, skipped = self.scan()
        self.assertEqual({f.path for f in groups[0]}, {a.path, b.path})
        self.assertEqual(len(groups), 1)
        self.assertEqual(len(links[0]), 2)
        self.assertEqual(skipped["special or symlink"], 1)
        self.assertEqual(skipped["package"], 1)
        groups, _, _ = self.scan("--include-hidden")
        self.assertIn(hidden.path, [f.path for f in groups[0]])
        self.assertFalse(self.scan("--no-recursive")[0])
        self.assertFalse(self.scan("--exclude", "nested/**")[0])

    def test_hard_link_can_be_a_protected_keeper(self):
        linked = self.file("linked")
        copy = self.file("copy")
        os.link(linked.path, self.root / "alias")
        groups, links, _ = self.scan()
        self.assertEqual(len(groups[0]), 2)
        self.assertEqual(removable_count(groups[0]), 1)
        self.assertIn(copy.path, [f.path for f in groups[0]])
        self.assertEqual(len(links[0]), 2)

    @unittest.skipUnless(sys.platform == "darwin", "macOS resource forks")
    def test_resource_fork_distinguishes_copies(self):
        a = self.file("a")
        self.file("b")
        subprocess.run(["xattr", "-w", "com.apple.ResourceFork", "fork-data", a.path], check=True)
        self.assertFalse(self.scan()[0])

    def test_plan_requires_fresh_content_and_surviving_keeper(self):
        a, b = self.file("a"), self.file("b")
        path = self.base / "plan"
        actions.save_plan(path, [(a, [b])])
        selections = actions.load_plan(path)
        Path(a.path).write_bytes(b"new data")
        with patch.object(actions, "STATE", self.base), patch.object(
                actions, "HISTORY", self.base / "history"), patch.object(
                actions, "trash_backend") as backend, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(actions.execute(selections), (0, 1))
            backend.return_value.assert_not_called()
        self.assertTrue(Path(b.path).exists())

    def test_conflicting_plan_is_rejected(self):
        a, b = self.file("a"), self.file("b")
        path = self.base / "plan"
        actions.save_plan(path, [(a, [b]), (b, [a])])
        with self.assertRaises(ValueError):
            actions.load_plan(path)

    def test_execute_logs_success_and_preserves_keeper(self):
        a, b = self.file("a"), self.file("b")
        destination = self.base / "trashed"
        history = self.base / "history"

        def trash(path):
            os.rename(path, destination)
            return str(destination)

        with patch.object(actions, "STATE", self.base), patch.object(
                actions, "HISTORY", history), patch.object(
                actions, "trash_backend", return_value=trash), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(actions.execute([(a, [b])]), (1, 0))
        events = [json.loads(line) for line in history.read_text().splitlines()]
        self.assertEqual([item["event"] for item in events], ["intent", "trashed"])
        self.assertEqual(events[1]["destination"], str(destination))
        self.assertTrue(Path(a.path).exists())
        self.assertFalse(Path(b.path).exists())


if __name__ == "__main__":
    unittest.main()
