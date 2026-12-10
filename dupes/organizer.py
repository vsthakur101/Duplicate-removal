"""Move videos into size buckets without overwriting existing files."""

import errno
import os
import sys
from contextlib import contextmanager
from itertools import zip_longest
from pathlib import Path

from . import actions
from .mac import copy_file_descriptors, fork_chunks, restore_path
from .scan import CHUNK, VIDEOS, opened, same_or_below

OUTPUT = "Videos by size"
FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@contextmanager
def folder_at(parent_fd, name, device):
    try:
        os.mkdir(name, dir_fd=parent_fd)
    except FileExistsError:
        pass
    fd = os.open(name, FLAGS, dir_fd=parent_fd)
    try:
        if os.fstat(fd).st_dev != device:
            raise OSError(f"Destination folder is on another volume: {name!r}")
        yield fd
    finally:
        os.close(fd)


def copy_then_remove(file, destination_fd, name):
    """Fallback for filesystems without the exclusive macOS rename operation."""
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with opened(file) as source:
        fd = os.open(name, flags, 0o600, dir_fd=destination_fd)
        with os.fdopen(fd, "r+b", buffering=0) as target:
            original_target = os.fstat(fd)
            try:
                copy_file_descriptors(source.fileno(), fd)
                os.fsync(fd)
                source.seek(0)
                target.seek(0)
                while True:
                    chunk = source.read(CHUNK)
                    if chunk != target.read(CHUNK):
                        raise OSError("Copied bytes could not be verified")
                    if not chunk:
                        break
                if not all(a == b for a, b in zip_longest(
                        fork_chunks(source.fileno()), fork_chunks(fd))):
                    raise OSError("Copied macOS resource fork could not be verified")
                actions.safe_path(file)
                current_target = os.stat(name, dir_fd=destination_fd, follow_symlinks=False)
                if not os.path.samestat(os.fstat(fd), current_target):
                    raise OSError("Destination changed during copy")
            except BaseException:
                try:
                    current = os.stat(name, dir_fd=destination_fd, follow_symlinks=False)
                    if os.path.samestat(original_target, current):
                        os.unlink(name, dir_fd=destination_fd)
                except OSError:
                    pass
                raise

    # Keep the verified copy if source removal fails or is interrupted.
    actions.safe_path(file)
    try:
        os.unlink(file.path)
    except OSError as error:
        raise OSError(f"Verified copy {name!r} kept, but source could not be removed: {error}") from error


def move_exclusively(file, destination_fd, name):
    try:
        restore_path(Path(file.path), destination_fd, name)
    except OSError as error:
        if error.errno not in {errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV}:
            raise
        copy_then_remove(file, destination_fd, name)


def move(file, destination_fd, *, rename_collisions=True):
    source = Path(file.path)
    name = source.name
    number = 1
    while True:
        actions.safe_path(file)
        try:
            move_exclusively(file, destination_fd, name)
            return
        except FileExistsError:
            if not rename_collisions:
                raise
            number += 1
            suffix = f" ({number}){source.suffix}"
            limit = os.fpathconf(destination_fd, "PC_NAME_MAX") - len(os.fsencode(suffix))
            stem = source.stem
            while len(os.fsencode(stem)) > limit and stem:
                stem = stem[:-1]
            if not stem:
                raise OSError(f"Cannot generate a distinct filename for {source.name!r}")
            name = stem + suffix


def organize(root, files, width):
    from .sizes import bucket_files, label

    if sys.platform != "darwin":
        raise ValueError("Video organization requires macOS")
    output = root / OUTPUT
    if output.is_symlink() or (output.exists() and not output.is_dir()):
        raise ValueError(f"Expected a real destination folder at {str(output)!r}")
    output_exists = output.exists()
    eligible = []
    for file in files:
        if Path(file.path).suffix.lower().lstrip(".") not in VIDEOS:
            continue
        if output_exists and same_or_below(file.path, output):
            continue
        try:
            actions.safe_path(file)
        except OSError as error:
            print(f"Skipping {file.path!r}: {error}", file=sys.stderr)
            continue
        eligible.append(file)
    if not eligible:
        print("No videos to organize.")
        return 0

    buckets = bucket_files(eligible, width)
    print(f"Organize {len(eligible):,} videos under {str(output)!r}")
    for start, group in buckets.items():
        print(f"  {label(start, width)} · {len(group):,} videos")
    root_info = root.stat()
    if not actions.confirm("Create the folders and move these videos?"):
        return 0

    moved = failed = 0
    root_fd = os.open(root, FLAGS)
    try:
        if not os.path.samestat(root_info, os.fstat(root_fd)):
            raise OSError("Scan folder changed after preview")
        device = root_info.st_dev
        with folder_at(root_fd, OUTPUT, device) as output_fd:
            for start, group in buckets.items():
                name = label(start, width)
                try:
                    with folder_at(output_fd, name, device) as bucket_fd:
                        for file in group:
                            try:
                                move(file, bucket_fd)
                            except OSError as error:
                                failed += 1
                                print(f"Could not move {file.path!r}: {error}", file=sys.stderr)
                            else:
                                moved += 1
                except OSError as error:
                    failed += len(group)
                    print(f"Could not open category {name!r}: {error}", file=sys.stderr)
    finally:
        os.close(root_fd)
    print(f"{moved:,} videos organized · {failed:,} skipped or failed")
    return int(bool(failed))
