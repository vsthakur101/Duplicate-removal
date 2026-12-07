"""Command workflows for comparison, batch reviews, folders, and storage."""

import json
import os
import sys
from collections import Counter
from pathlib import Path

from . import actions, compare, folders, queue
from .scan import TYPES, removable_count


def output(data):
    print(json.dumps(data, indent=2))


def review_plan(selected, save_to=None, *, dry_run=False):
    if not selected:
        print("No files selected for cleanup.")
        return 0
    actions.show(selected)
    if save_to:
        actions.save_plan(Path(save_to).expanduser(), selected)
        print(f"Saved cleanup plan to {save_to!r}.")
        return 0
    if dry_run:
        return 0
    if not actions.confirm("Move all listed copies to Trash?"):
        return 0
    moved, failed = actions.execute(selected)
    print(f"{moved} moved · {failed} errors")
    return int(bool(failed))


def compare_run(args, fingerprint, progress):
    report, selected = compare.compare(args, fingerprint, progress)
    if args.json:
        output(report)
    else:
        labels = {"matched": "Verified in reference", "unique": "Unique to source",
                  "unverified": "Could not verify"}
        for file in report["files"]:
            detail = f" ↔ {file['reference']!r}" if "reference" in file else ""
            if file.get("independent_copy") is False:
                detail += " (same underlying file)"
            elif file.get("cleanup_eligible") is False:
                detail += " (protected from cleanup)"
            print(f"{labels[file['status']]}: {file['path']!r}{detail}")
        print(" · ".join(f"{report['counts'].get(key, 0)} {label.lower()}"
                          for key, label in labels.items()))
        for warning in report["warnings"]:
            print(f"Warning: {warning}", file=sys.stderr)
        for reason, count in report["reference_skipped"].items():
            print(f"Reference skipped {count} ({reason})", file=sys.stderr)
    if args.review or args.save_plan:
        result = review_plan(selected, args.save_plan)
        if result:
            return result
    return int(bool(report["warnings"] or report["counts"].get("unverified")))


def preferred_dirs(values):
    preferred = [Path(path).expanduser().resolve(strict=True) for path in values]
    if any(not path.is_dir() for path in preferred):
        raise ValueError("Each --prefer-dir must be a directory")
    return preferred


def batch_run(args, groups):
    preferred = preferred_dirs(args.prefer_dir)
    review = queue.Queue(groups, preferred, args.keep, batch=True)
    if args.dry_run:
        return review_plan(review.plan(), dry_run=True)
    if not queue.edit(review, lambda: None):
        return 0
    return review_plan(review.plan(), args.save_plan)


def queue_run(args, get_groups):
    actions.require_terminal()
    path = (Path(args.session).expanduser() if args.session else actions.STATE / "review-queue.json")
    if not args.session:
        path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("Choose a regular session file")
    with queue.session(path):
        if args.directories:
            if path.exists():
                raise ValueError("This session exists. Omit folders to resume or choose another --session")
            groups, partial = get_groups()
            if not groups:
                print("No exact duplicate groups found.")
                return int(partial)
            review = queue.Queue(groups, preferred_dirs(args.prefer_dir), args.keep)
        else:
            if args.prefer_dir or args.keep != "path":
                raise ValueError("Keeper settings are set when creating a queue")
            review = queue.Queue.load(path)
            partial = False

        def persist():
            review.save(path)

        persist()
        print(f"Review session: {str(path)!r}")
        if not queue.edit(review, persist):
            return int(partial)
        return review_plan(review.plan(), args.save_plan) or int(partial)


def folder_path(root, value):
    candidate = Path(value).expanduser()
    path = (root / candidate).absolute()
    if path.resolve(strict=True) != path or root not in path.parents:
        raise ValueError("Choose a real subfolder inside the scan root")
    return path


def folder_run(args, fingerprint, progress):
    root = Path(args.directory).expanduser().resolve(strict=True)
    if not root.is_dir() or root == Path(root.anchor):
        raise ValueError("Choose a specific folder to scan")
    if args.diff or args.clean:
        left, right = [folder_path(root, value) for value in (args.diff or args.clean)]
        if folders.overlap(left, right):
            raise ValueError("Choose two disjoint subfolders")
        snapshots = []
        for path in (left, right):
            inventory, warnings = folders.catalog(path, fingerprint, progress)
            if warnings or str(path) not in inventory:
                raise ValueError(f"Cannot fully verify {str(path)!r}. " + " · ".join(warnings[:5]))
            snapshots.append(inventory[str(path)])
        diff = folders.differences(*snapshots)
        if args.json:
            output({"left": str(left), "right": str(right), **diff})
        else:
            print(f"Left  {str(left)!r}\nRight {str(right)!r}")
            for key, paths in diff.items():
                for path in paths:
                    print(f"{key.replace('_', ' ').title()}: {path!r}")
            if not any(diff.values()):
                print(f"Exact folder match · {len(snapshots[0].files)} files · {snapshots[0].size:,} bytes")
        if not args.clean:
            return 0
        if any(diff.values()):
            raise ValueError("The folders differ. Cleanup requires an exact structure and content match")
        if not snapshots[0].files:
            raise ValueError("Folder cleanup requires at least one file")
        print(f"Keep  {str(left)!r}\nTrash {str(right)!r} and everything inside it")
        if not actions.confirm("Move the entire duplicate folder to Trash?"):
            return 0
        moved, failed = actions.execute([(snapshots[0], [snapshots[1]])],
                                        verify=folders.verify, directories=True)
        print(f"{moved} folder{'s' if moved != 1 else ''} moved · {failed} errors")
        return int(bool(failed))

    inventory, warnings = folders.catalog(root, fingerprint, progress)
    inventory.pop(str(root), None)
    groups = folders.groups(inventory, warnings)
    if args.json:
        output({"groups": [{"paths": [folder.path for folder in group], "logical_bytes": group[0].size}
                           for group in groups], "warnings": warnings})
    else:
        for group in groups:
            print(f"\n{len(group)} matching folders · {group[0].size:,} logical bytes each")
            for folder in group:
                print(f"  {folder.path!r}")
        print(f"{len(groups)} exact folder groups")
        for warning in warnings:
            print(f"Unverified: {warning}", file=sys.stderr)
    return int(bool(warnings))


def storage_run(args, groups, warnings, skipped):
    by_folder, by_type = Counter(), Counter()
    for group in groups:
        keeper = queue.suggestion(group, "path", [])
        for index, file in enumerate(group):
            if index == keeper or queue.protected(file, []):
                continue
            by_folder[str(Path(file.path).parent)] += file.size
            ext = Path(file.path).suffix.lower().lstrip(".")
            kind = next((k for k, extensions in TYPES.items() if ext in extensions), "other")
            by_type[kind] += file.size
    volumes = {}
    for directory in args.directories:
        path = Path(directory).expanduser().resolve(strict=True)
        device = str(path.stat().st_dev)
        if device in volumes:
            continue
        fs = os.statvfs(path)
        volumes[device] = {"path": str(path), "available_bytes": fs.f_bavail * fs.f_frsize}
    if args.since:
        previous = json.loads(Path(args.since).expanduser().read_text(encoding="utf-8"))
        if not isinstance(previous, dict) or previous.get("version") != 1 or not isinstance(previous.get("volumes"), dict):
            raise ValueError("Invalid storage baseline")
        for device, current in volumes.items():
            before = previous["volumes"].get(device)
            if isinstance(before, dict) and before.get("path") == current["path"] and isinstance(before.get("available_bytes"), int):
                current["available_bytes_change"] = current["available_bytes"] - before["available_bytes"]
    if args.baseline:
        fd = os.open(Path(args.baseline).expanduser(), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"version": 1, "volumes": volumes}, stream)
    totals = {"duplicate_logical_bytes": sum(removable_count(g) * g[0].size for g in groups),
              "cleanup_candidate_logical_bytes": sum(by_folder.values()),
              "by_folder": dict(by_folder.most_common()), "by_type": dict(by_type.most_common()),
              "volumes": volumes, "warnings": warnings, "skipped": dict(skipped)}
    if args.json:
        output(totals)
    else:
        print(f"{totals['duplicate_logical_bytes']:,} verified duplicate logical bytes")
        print(f"{totals['cleanup_candidate_logical_bytes']:,} logical bytes in suggested cleanup candidates")
        for title, items in (("By folder", by_folder), ("By type", by_type)):
            print(f"\n{title}")
            for key, value in items.most_common():
                print(f"  {value:>15,} bytes  {key!r}")
        for volume in volumes.values():
            print(f"\n{volume['available_bytes']:,} available bytes on the volume holding {volume['path']!r}")
            if "available_bytes_change" in volume:
                print(f"{volume['available_bytes_change']:+,} bytes available since baseline (all volume activity)")
        print("Trash retains the data. Volume availability can also change for unrelated reasons.")
    return int(bool(warnings))
