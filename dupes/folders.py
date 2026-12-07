"""Content and structure matching for whole folders."""

import os
import stat
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from . import actions
from .scan import DATALESS, PACKAGES, TRASH_NAMES, File, digest, identical, known_sync, native_flags, same_or_below


@dataclass
class Folder:
    path: str
    stamp: list
    files: dict
    directories: dict

    @property
    def size(self):
        return sum(f.size for f, _ in self.files.values())

    def key(self):
        return (frozenset(self.directories),
                frozenset((path, fingerprint) for path, (_, fingerprint) in self.files.items()))


def overlap(a, b):
    return same_or_below(a, b) or same_or_below(b, a)


def catalog(root, fingerprint, progress):
    folders, warnings = {}, []
    device = root.stat().st_dev
    checked = 0
    if any(protected(path) for path in (root, *root.parents)
                               if path != Path(root.anchor)):
        return {}, [f"{str(root)!r}: protected folder or ancestor"]

    def visit(path):
        nonlocal checked
        checked += 1
        progress("Examined folders", checked)
        try:
            info = path.lstat()
            if (path.resolve(strict=True) != path or info.st_dev != device
                    or getattr(info, "st_flags", 0) & DATALESS or protected(path)):
                raise OSError("Protected, online-only, or mounted directory")
            stamp = actions.directory_signature(info)
            files, directories, complete = {}, {}, True
            with os.scandir(path) as scan:
                entries = sorted(scan, key=lambda entry: entry.name)
            for entry in entries:
                try:
                    child_stat = entry.stat(follow_symlinks=False)
                    child_path = Path(entry.path)
                    if stat.S_ISDIR(child_stat.st_mode):
                        subtree = visit(child_path)
                        if subtree is None:
                            complete = False
                            continue
                        directories[entry.name] = subtree.stamp
                        directories.update((f"{entry.name}/{d}", stamp)
                                           for d, stamp in subtree.directories.items())
                        files.update((f"{entry.name}/{name}", value)
                                     for name, value in subtree.files.items())
                    else:
                        if (not stat.S_ISREG(child_stat.st_mode) or child_stat.st_nlink != 1
                                or child_stat.st_dev != device or known_sync(child_path)
                                or getattr(child_stat, "st_flags", 0) & DATALESS
                                or child_path.name.casefold() in TRASH_NAMES
                                or native_flags(child_path)[1]):
                            raise OSError("Special, hard-linked, synced, or unavailable entry")
                        file = File.read(child_path, path, child_stat)
                        files[entry.name] = (file, fingerprint(file))
                except OSError as error:
                    warnings.append(f"{entry.path!r}: {error}")
                    complete = False
            if stamp != actions.directory_signature(path.lstat()):
                raise OSError("Directory changed during scan")
            if complete:
                folder = Folder(str(path), stamp, files, directories)
                folders[str(path)] = folder
                return folder
        except OSError as error:
            warnings.append(f"{str(path)!r}: {error}")
        return None

    visit(root)
    return folders, warnings


def protected(path):
    return (path.name.casefold() in TRASH_NAMES or path.suffix.lower() in PACKAGES
            or known_sync(path) or any(native_flags(path)))


def differences(left, right):
    a, b = left.files, right.files
    changed = []
    for name in sorted(a.keys() & b.keys()):
        if a[name][1] != b[name][1] or not identical(a[name][0], b[name][0]):
            changed.append(name)
    only_left = sorted([*a.keys() - b.keys(),
                        *(name + "/" for name in left.directories.keys() - right.directories.keys())])
    only_right = sorted([*b.keys() - a.keys(),
                         *(name + "/" for name in right.directories.keys() - left.directories.keys())])
    return {"only_left": only_left, "only_right": only_right, "changed": changed}


def groups(folders, warnings):
    buckets = defaultdict(list)
    for folder in folders.values():
        if folder.files:
            buckets[folder.key()].append(folder)
    result = []
    for bucket in buckets.values():
        matches = []
        for folder in sorted(bucket, key=lambda f: f.path):
            try:
                for group in matches:
                    if not any(differences(group[0], folder).values()):
                        group.append(folder)
                        break
                else:
                    matches.append([folder])
            except OSError as error:
                warnings.append(str(error))
        result.extend(group for group in matches if len(group) > 1)
    return sorted(result, key=lambda group: (-group[0].size, group[0].path))


def verify(keeper, candidate):
    if keeper.stamp[:2] == candidate.stamp[:2] or overlap(keeper.path, candidate.path):
        raise OSError("Keeper and duplicate folder overlap")
    current = []
    for folder in (keeper, candidate):
        path = Path(folder.path)
        inventory, warnings = catalog(path, digest, lambda *_: None)
        refreshed = inventory.get(folder.path)
        if (warnings or refreshed is None or refreshed.stamp != folder.stamp
                or refreshed.files != folder.files or refreshed.directories != folder.directories):
            raise OSError(f"Folder changed since review: {folder.path!r}")
        current.append(refreshed)
    if any(differences(*current).values()):
        raise OSError("Folders no longer match")
    for folder in current:
        if folder.stamp != actions.directory_signature(os.lstat(folder.path)):
            raise OSError(f"Folder changed: {folder.path!r}")
        for relative, stamp in folder.directories.items():
            if stamp != actions.directory_signature(os.lstat(Path(folder.path) / relative)):
                raise OSError(f"Subfolder changed: {relative!r}")
        for file, _ in folder.files.values():
            file.check(os.lstat(file.path))
