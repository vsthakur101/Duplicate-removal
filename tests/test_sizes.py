import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dupes import actions, cli, sizes
from dupes.scan import File


class SizeCategoriesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "source"
        self.root.mkdir()

    def file(self, name, size):
        path = self.root / name
        with path.open("wb") as stream:
            stream.truncate(size)
        return File.read(path, self.root, path.stat())

    def test_decimal_boundaries_and_custom_width(self):
        values = [0, 99_999_999, 100_000_000, 400_000_000, 499_999_999, 500_000_000]
        files = [self.file(str(size), size) for size in values]
        groups = sizes.bucket_files(files, sizes.DEFAULT_WIDTH)
        self.assertEqual([len(groups[start]) for start in sorted(groups)], [2, 1, 2, 1])
        self.assertEqual([f.size for f in groups[400_000_000]], values[3:5])
        self.assertEqual(list(sizes.bucket_files(files, 250_000_000)), [0, 250_000_000, 500_000_000])
        self.assertEqual(sizes.label(400_000_000, sizes.DEFAULT_WIDTH), "400–500 MB")

    def test_report_is_read_only_and_uses_logical_sizes(self):
        self.file("a", 100_000_000)
        self.file("b", 150_000_000)
        out = io.StringIO()
        args = cli.parser().parse_args(["sizes", str(self.root), "--json"])
        with contextlib.redirect_stdout(out), patch.object(actions, "trash_backend") as trash:
            self.assertEqual(cli.run(args), 0)
            trash.assert_not_called()
        bucket = json.loads(out.getvalue())["categories"][0]
        self.assertEqual(bucket, {"lower_bytes": 100_000_000, "upper_exclusive_bytes": 200_000_000,
                                  "files": 2, "logical_bytes": 250_000_000})
        self.assertEqual(len(list(self.root.iterdir())), 2)

    def test_decline_and_noninteractive_review_do_not_move_files(self):
        file = self.file("a", 8)
        with patch("builtins.input", side_effect=["all", ""]), patch.object(actions, "execute") as execute:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(sizes.review([file], 0, 10), 0)
            execute.assert_not_called()
        args = cli.parser().parse_args(["sizes", str(self.root), "--trash", "0"])
        with patch.object(actions.sys, "stdin", io.StringIO()):
            with self.assertRaisesRegex(ValueError, "interactive terminal"):
                cli.run(args)

    def test_batch_skips_exception_and_file_changed_after_confirmation(self):
        files = [self.file(name, 5) for name in ("a", "b", "c", "d")]
        trash = self.base / "trash"
        trash.mkdir()
        history = self.base / "history"

        def backend(path):
            dest = trash / Path(path).name
            os.rename(path, dest)
            return str(dest)

        def answer(prompt):
            if prompt.startswith("Select all"):
                return "except 2"
            Path(files[2].path).write_bytes(b"changed after preview")
            return "y"

        with patch.object(actions, "STATE", self.base / "state"), patch.object(actions, "HISTORY", history):
            with patch.object(actions, "trash_backend", return_value=backend), patch("builtins.input", side_effect=answer):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(sizes.review(files, 0, 10), 1)
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["b", "c"])
        self.assertEqual(sorted(path.name for path in trash.iterdir()), ["a", "d"])
        events = [json.loads(line) for line in history.read_text().splitlines()]
        self.assertEqual(sum(event["event"] == "trashed" for event in events), 2)
