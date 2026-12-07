import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dupes import actions, cli, compare, folders, queue
from dupes.fingerprints import Progress, cache
from dupes.scan import File, digest, exact


class AdvancedTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.root / "source"
        self.backup = self.root / "backup"
        self.source.mkdir()
        self.backup.mkdir()

    def file(self, path, content=b"same content"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return File.read(path, path.parent, path.stat())

    def test_compare_uses_content_and_never_targets_reference(self):
        first = self.file(self.source / "a.txt")
        second = self.file(self.backup / "renamed.txt")
        self.file(self.source / "unique.txt", b"unique")
        args = cli.parser().parse_args(["compare", str(self.source), "--against", str(self.backup)])
        report, plan = compare.compare(args, digest, Progress(False))
        self.assertEqual(report["counts"], {"matched": 1, "unique": 1})
        self.assertEqual([(keep.path, [f.path for f in targets]) for keep, targets in plan],
                         [(second.path, [first.path])])
        args.against = str(self.source)
        with self.assertRaises(ValueError):
            compare.compare(args, digest, Progress(False))

    def test_compare_cannot_write_a_plan_in_the_reference(self):
        args = cli.parser().parse_args(["compare", str(self.source), "--against", str(self.backup),
                                        "--save-plan", str(self.backup / "plan"), "--no-cache"])
        with self.assertRaisesRegex(ValueError, "read-only reference"):
            cli.run(args)
        self.assertFalse(list(self.backup.iterdir()))

    def test_folder_cleanup_rejects_two_names_for_same_directory(self):
        self.file(self.source / "a")
        alias = self.root / "alias"
        alias.symlink_to(self.source)
        self.assertTrue(folders.overlap(self.source, alias))
        alternative_spelling = self.root / "SOURCE"
        if alternative_spelling.exists():
            self.assertTrue(folders.overlap(self.source, alternative_spelling))

    def test_duplicate_records_cannot_trash_the_underlying_keeper(self):
        keeper = self.file(self.source / "a")
        same_file = File.read(keeper.path, self.root, Path(keeper.path).stat())
        self.assertFalse(exact([keeper, same_file], [])[0])
        with self.assertRaisesRegex(OSError, "same underlying file"):
            actions.verify_files(keeper, same_file)

    def test_reference_gaps_are_unverified(self):
        self.file(self.source / "a.txt")
        (self.backup / "link").symlink_to(self.source / "a.txt")
        args = cli.parser().parse_args(["compare", str(self.source), "--against", str(self.backup)])
        report, plan = compare.compare(args, digest, Progress(False))
        self.assertEqual(report["counts"], {"unverified": 1})
        self.assertEqual(plan, [])

    def test_cache_reuses_unchanged_fingerprint_and_invalidates_on_write(self):
        path = self.source / "file"
        file = self.file(path)
        state = self.root / "cache"
        with cache(state, True) as fingerprint:
            expected = fingerprint(file)
        with patch("dupes.fingerprints.digest", wraps=digest) as reader, cache(state, True) as fingerprint:
            self.assertEqual(fingerprint(file), expected)
            reader.assert_not_called()
            changed = self.file(path, b"diff content")
            self.assertNotEqual(fingerprint(changed), expected)
            reader.assert_called_once()

    def test_queue_restores_cursor_and_protects_reference(self):
        first = self.file(self.source / "file copy.txt")
        second = self.file(self.backup / "file.txt")
        third = self.file(self.source / "next.txt", b"next")
        fourth = self.file(self.backup / "next.txt", b"next")
        review = queue.Queue([[first, second], [third, fourth]], [self.backup], "clean-name", batch=True)
        path = self.root / "queue.json"
        review.cursor = 1
        review.choices[1] = None
        review.save(path)
        restored = queue.Queue.load(path)
        self.assertEqual(restored.cursor, 1)
        self.assertEqual(restored.plan(), [(second, [first])])
        self.assertEqual(queue.allowed(restored, 0), [1])

    def test_folder_matching_covers_hidden_files_empty_dirs_and_live_changes(self):
        for folder in (self.source, self.backup):
            self.file(folder / "nested" / ".hidden")
            (folder / "empty").mkdir()
        inventory, warnings = folders.catalog(self.root, digest, Progress(False))
        self.assertFalse(warnings)
        left, right = inventory[str(self.source)], inventory[str(self.backup)]
        self.assertFalse(any(folders.differences(left, right).values()))
        self.assertIn({left.path, right.path}, [{f.path for f in g} for g in folders.groups(inventory, warnings)])
        folders.verify(left, right)
        (self.backup / "empty" / "new").mkdir()
        with self.assertRaises(OSError):
            folders.verify(left, right)

    def test_storage_reports_logical_bytes_and_volume_baseline_separately(self):
        self.file(self.source / "a.jpg")
        self.file(self.source / "b.jpg")
        baseline = self.root / "storage.json"

        def report(*options):
            out = io.StringIO()
            args = cli.parser().parse_args(["storage", str(self.source), "--no-cache", "--json", *options])
            with contextlib.redirect_stdout(out):
                self.assertEqual(cli.run(args), 0)
            return json.loads(out.getvalue())

        initial = report("--baseline", str(baseline))
        later = report("--since", str(baseline))
        self.assertEqual(initial["duplicate_logical_bytes"], len(b"same content"))
        self.assertEqual(initial["by_type"], {"image": len(b"same content")})
        self.assertIn("available_bytes_change", next(iter(later["volumes"].values())))

    def test_folder_move_logs_directory_and_leaves_keeper(self):
        self.file(self.source / "a")
        self.file(self.backup / "a")
        inventory, _ = folders.catalog(self.root, digest, Progress(False))
        destination = self.root / "trashed"
        history = self.root / "history.jsonl"

        def trash(path):
            os.rename(path, destination)
            return str(destination)

        with patch.object(actions, "STATE", self.root), patch.object(actions, "HISTORY", history):
            with patch.object(actions, "trash_backend", return_value=trash), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(actions.execute([(inventory[str(self.backup)], [inventory[str(self.source)]])],
                                                 verify=folders.verify, directories=True), (1, 0))
        event = json.loads(history.read_text().splitlines()[-1])
        self.assertTrue(event["directory"])
        self.assertTrue(self.backup.is_dir())
        self.assertTrue(destination.is_dir())


if __name__ == "__main__":
    unittest.main()
