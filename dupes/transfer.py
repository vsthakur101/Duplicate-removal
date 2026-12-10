"""Verified moves to an existing destination directory."""

import os
import stat
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path

from . import actions, organizer
from .scan import File, native_flags, same_or_below


def inventory(source, source_info):
    if stat.S_ISREG(source_info.st_mode):
        files = [File.read(source, source.parent, source_info)]
        actions.safe_path(files[0])
        return files, {}
    if not stat.S_ISDIR(source_info.st_mode) or source == Path(source.anchor):
        raise ValueError("Choose a regular file or a specific folder")

    def unreadable(error):
        raise error

    files, directories = [], {}
    for current, subdirs, names in os.walk(source, onerror=unreadable, followlinks=False):
        folder = Path(current)
        for path in [folder, *(folder / name for name in subdirs)]:
            info = path.lstat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_dev != source_info.st_dev
                    or any(native_flags(path))):
                raise OSError(f"Unsupported directory in source: {str(path)!r}")
        directories[folder] = folder.lstat()
        for name in sorted(names):
            path = folder / name
            item = File.read(path, source, path.lstat())
            actions.safe_path(item)
            files.append(item)
    if not files:
        # Empty trees still need the normal directory protection checks.
        from .folders import protected

        if any(protected(path) for path in (source, *source.parents) if path != Path(source.anchor)):
            raise ValueError("Choose a folder outside protected locations")
    return files, directories


def move_tree(source, target_fd, files, directories, device):
    # Exclusive creation avoids merging with an unrelated or partial transfer.
    os.mkdir(source.name, dir_fd=target_fd)
    target = os.open(source.name, organizer.FLAGS, dir_fd=target_fd)
    try:
        if os.fstat(target).st_dev != device:
            raise OSError("Destination folder changed volume")
        for folder in directories:
            if folder == source:
                continue
            with destination_folder(target, folder.relative_to(source), device):
                pass
        for file in files:
            with destination_folder(target, Path(file.path).parent.relative_to(source), device) as fd:
                print(f"Transferring {file.path!r}", file=sys.stderr, flush=True)
                organizer.move(file, fd, rename_collisions=False)
    finally:
        os.close(target)
    for folder, snapshot in reversed(list(directories.items())):
        if not os.path.samestat(snapshot, folder.lstat()):
            raise OSError(f"Source directory changed during transfer: {str(folder)!r}")
        folder.rmdir()  # A new or skipped file prevents its directory being removed.


@contextmanager
def destination_folder(top_fd, relative, device):
    with ExitStack() as stack:
        fd = top_fd
        for name in relative.parts:
            fd = stack.enter_context(organizer.folder_at(fd, name, device))
        yield fd


def run(args):
    if sys.platform != "darwin":
        raise ValueError("Transfer requires macOS")
    if not args.dry_run:
        actions.require_terminal()
    requested = Path(args.source).expanduser()
    if requested.is_symlink():
        raise ValueError("Choose a source file or folder directly")
    source = requested.resolve(strict=True)
    source_info = source.lstat()
    destination = Path(args.destination).expanduser().resolve(strict=True)
    if not destination.is_dir():
        raise ValueError("Destination must be an existing directory")
    if same_or_below(destination, source) or destination.samefile(source.parent):
        raise ValueError("Choose a destination outside the source and its current parent")
    files, directories = inventory(source, source_info)
    destination_info = destination.stat()
    if directories and os.path.lexists(destination / source.name):
        raise ValueError("A destination with this folder name already exists. Choose a different destination")
    size = sum(file.size for file in files)
    print(f"Move {str(source)!r} to {str(destination)!r}")
    print(f"{len(files):,} files · {size:,} logical bytes")
    if args.dry_run or not actions.confirm("Transfer and remove verified originals?"):
        return 0
    fd = os.open(destination, organizer.FLAGS)
    try:
        if not os.path.samestat(destination_info, os.fstat(fd)):
            raise OSError("Destination changed since preview")
        if not os.path.samestat(source_info, source.lstat()):
            raise OSError("Source changed since preview")
        if directories:
            move_tree(source, fd, files, directories, destination_info.st_dev)
        else:
            print(f"Transferring {str(source)!r}", file=sys.stderr, flush=True)
            organizer.move(files[0], fd)
    finally:
        os.close(fd)
    print(f"Transferred {len(files):,} files.")
    return 0
