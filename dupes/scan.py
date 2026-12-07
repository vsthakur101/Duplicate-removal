"""Directory discovery and streaming, exact file matching."""

import fnmatch
import hashlib
import os
import stat
import sys
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import zip_longest
from pathlib import Path

CHUNK = 1024 * 1024
IMAGES = set("avif bmp gif heic heif jpeg jpg png tif tiff webp".split())
VIDEOS = set("avi m4v mkv mov mp4 mpeg mpg webm wmv".split())
DOCUMENTS = set("csv doc docx epub html md numbers odf odp ods odt pages pdf ppt pptx rtf txt xls xlsx".split())
TYPES = {"image": IMAGES, "video": VIDEOS, "document": DOCUMENTS}
PACKAGES = {".app", ".bundle", ".framework", ".photoslibrary", ".photolibrary",
            ".musiclibrary", ".imovielibrary", ".logicx", ".pages", ".numbers",
            ".key", ".rtfd", ".pkg", ".plugin", ".kext", ".xcodeproj", ".sparsebundle"}
SYNC_NAMES = {"icloud drive", "mobile documents", "cloudstorage", "dropbox",
              "google drive", "onedrive"}
TRASH_NAMES = {".trash", ".trashes"}
DATALESS = getattr(stat, "SF_DATALESS", 0x40000000)


@dataclass(frozen=True)
class File:
    path: str
    root: str
    device: int
    inode: int
    size: int
    modified: int
    changed: int
    links: int

    @classmethod
    def read(cls, path, root, info):
        return cls(str(path), str(root), info.st_dev, info.st_ino, info.st_size,
                   info.st_mtime_ns, info.st_ctime_ns, info.st_nlink)

    def check(self, info):
        if (not stat.S_ISREG(info.st_mode)
                or getattr(info, "st_flags", 0) & DATALESS
                or File.read(self.path, self.root, info) != self):
            raise OSError(f"File changed since discovery: {self.path!r}")


def same_or_below(path, root):
    """Check containment by identity, including alternate spelling on a case-insensitive volume."""
    path, root = Path(path), Path(root)
    if path == root or root in path.parents:
        return True
    try:
        reference = root.stat()
    except FileNotFoundError:
        return False
    for ancestor in (path, *path.parents):
        try:
            if os.path.samestat(reference, ancestor.stat()):
                return True
        except (FileNotFoundError, NotADirectoryError):
            continue
    return False


def known_sync(path):
    return any(part.casefold() in SYNC_NAMES or part.casefold().startswith("onedrive-")
               for part in Path(path).parts)


def native_flags(path):
    if sys.platform != "darwin":
        return False, False
    try:
        from Foundation import NSURL, NSURLIsPackageKey, NSURLIsUbiquitousItemKey
    except ImportError:
        return False, False
    keys = [NSURLIsPackageKey, NSURLIsUbiquitousItemKey]
    values, error = NSURL.fileURLWithPath_(str(path)).resourceValuesForKeys_error_(keys, None)
    if values is None:
        raise OSError(str(error))
    return bool(values.get(NSURLIsPackageKey)), bool(values.get(NSURLIsUbiquitousItemKey))


def discover(args, warnings, skipped):
    seen = set()
    extensions = set(args.ext or [])
    for kind in args.type or []:
        extensions.update(TYPES[kind])
    for directory in args.directories:
        root = Path(directory).expanduser().resolve(strict=True)
        info = root.stat()
        if not root.is_dir():
            raise ValueError(f"Expected a directory: {str(root)!r}")
        if root == Path(root.anchor) or any(part.casefold() in TRASH_NAMES for part in root.parts):
            raise ValueError(f"Choose a specific folder outside Trash: {str(root)!r}")
        if any(Path(part).suffix.lower() in PACKAGES for part in root.parts) or native_flags(root)[0]:
            raise ValueError(f"Choose a folder outside an application or library package: {str(root)!r}")
        stack = [root]
        while stack:
            folder = stack.pop()
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        path = Path(entry.path)
                        relative = path.relative_to(root).as_posix()
                        if (entry.name.casefold() in TRASH_NAMES
                                or (not args.include_hidden and entry.name.startswith("."))
                                or any(fnmatch.fnmatchcase(relative, p)
                                       or fnmatch.fnmatchcase(relative + "/", p)
                                       for p in args.exclude)):
                            skipped["excluded"] += 1
                            continue
                        try:
                            info_entry = entry.stat(follow_symlinks=False)
                            mode = info_entry.st_mode
                            if info_entry.st_dev != info.st_dev:
                                skipped["other volume"] += 1
                            elif getattr(info_entry, "st_flags", 0) & DATALESS:
                                skipped["online only"] += 1
                            elif stat.S_ISDIR(mode):
                                if (path.suffix.lower() in PACKAGES
                                        or (args.recursive and native_flags(path)[0])):
                                    skipped["package"] += 1
                                elif args.recursive:
                                    stack.append(path)
                            elif not stat.S_ISREG(mode):
                                skipped["special or symlink"] += 1
                            elif (info_entry.st_size < args.min_size or
                                  (extensions and path.suffix.lower().lstrip(".") not in extensions)):
                                skipped["filtered"] += 1
                            elif entry.path not in seen:
                                seen.add(entry.path)
                                yield File.read(path, root, info_entry)
                        except OSError as error:
                            warnings.append(f"{entry.path!r}: {error}")
            except OSError as error:
                warnings.append(f"{str(folder)!r}: {error}")


@contextmanager
def opened(file):
    # Open components relative to directory descriptors so symlink substitution
    # cannot redirect the read. Nonblocking avoids a hang on a substituted FIFO.
    path = Path(file.path)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Expected a normalized absolute path")
    flags = os.O_RDONLY | os.O_NOFOLLOW
    parent = os.open(path.anchor, flags | os.O_DIRECTORY)
    try:
        for component in path.parts[1:-1]:
            child = os.open(component, flags | os.O_DIRECTORY, dir_fd=parent)
            os.close(parent)
            parent = child
        fd = os.open(path.name, flags | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            file.check(os.fstat(stream.fileno()))
            yield stream
            file.check(os.fstat(stream.fileno()))
            file.check(os.lstat(file.path))
    finally:
        os.close(parent)


def digest(file):
    with opened(file) as stream:
        result = hashlib.sha256()
        for chunk in iter(lambda: stream.read(CHUNK), b""):
            result.update(chunk)
        return result.digest()


def identical(first, second):
    with opened(first) as a, opened(second) as b:
        while True:
            chunk = a.read(CHUNK)
            if chunk != b.read(CHUNK):
                return False
            if not chunk:
                if sys.platform != "darwin":
                    return True
                from .mac import fork_chunks

                return all(x == y for x, y in zip_longest(
                    fork_chunks(a.fileno()), fork_chunks(b.fileno())
                ))


def removable_count(group):
    standalone = sum(f.links == 1 for f in group)
    return standalone - int(standalone == len(group))


def exact(files, warnings, fingerprint=digest, progress=None):
    sizes = defaultdict(list)
    links = defaultdict(list)
    identities = set()
    for file in sorted(files, key=lambda f: f.path):
        identity = file.device, file.inode
        if file.links > 1:
            links[identity].append(file.path)
        if identity not in identities:
            identities.add(identity)
            sizes[file.size].append(file)
    groups = []
    hashed = 0
    total = sum(len(candidates) for candidates in sizes.values() if len(candidates) > 1)
    if progress and total:
        progress("Fingerprinted candidates", 0, total)
    for candidates in sizes.values():
        if len(candidates) < 2:
            continue
        hashes = defaultdict(list)
        for file in candidates:
            try:
                hashes[fingerprint(file)].append(file)
            except OSError as error:
                warnings.append(f"{file.path!r}: {error}")
            finally:
                hashed += 1
                if progress:
                    progress("Fingerprinted candidates", hashed, total)
        for matches in hashes.values():
            verified = []
            for file in matches:
                for group in verified:
                    try:
                        if identical(group[0], file):
                            group.append(file)
                            break
                    except OSError as error:
                        warnings.append(f"{file.path!r}: {error}")
                        break
                else:
                    verified.append([file])
            for group in verified:
                if len(group) < 2:
                    continue
                try:
                    # Exclude groups that became stale while other members were read.
                    for member in group:
                        member.check(os.lstat(member.path))
                        if not Path(member.path).resolve(strict=True) == Path(member.path):
                            raise OSError(f"Path changed: {member.path!r}")
                except OSError as error:
                    warnings.append(str(error))
                    continue
                groups.append(group)
    groups.sort(key=lambda g: (-removable_count(g) * g[0].size, g[0].path))
    return groups, list(links.values())
