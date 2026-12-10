"""macOS filesystem operations."""

import ctypes
import errno
import os
import sys

from .scan import CHUNK

LIB = ctypes.CDLL(None, use_errno=True)


def fork_chunks(fd):
    """Read the macOS resource fork in bounded chunks."""
    get = LIB.fgetxattr
    get.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p,
                    ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
    get.restype = ctypes.c_ssize_t
    name = b"com.apple.ResourceFork"
    size = get(fd, name, None, 0, 0, 0)
    if size < 0 and ctypes.get_errno() != errno.ENOATTR:
        raise OSError(ctypes.get_errno(), "Cannot inspect macOS resource fork")
    yield size
    for offset in range(0, max(0, size), CHUNK):
        count = min(CHUNK, size - offset)
        buf = ctypes.create_string_buffer(count)
        if get(fd, name, buf, count, offset, 0) != count:
            raise OSError("Cannot read macOS resource fork")
        yield buf.raw


def attribute_names(fd):
    """Return the names of extended attributes."""
    list_attrs = LIB.flistxattr
    list_attrs.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
    list_attrs.restype = ctypes.c_ssize_t
    length = list_attrs(fd, None, 0, 0)
    if length < 0:
        raise OSError(ctypes.get_errno(), "Cannot list extended attributes")
    buf = ctypes.create_string_buffer(length)
    if list_attrs(fd, buf, length, 0) != length:
        raise OSError("Extended attributes changed while reading")
    return tuple(sorted(buf.raw.rstrip(b"\0").split(b"\0"))) if length else ()


def trash_backend():
    if sys.platform != "darwin":
        raise ValueError("Interactive Trash and restore require macOS")
    try:
        from Foundation import NSFileManager, NSURL
    except ImportError as error:
        raise ValueError("Install macOS support with pip install '.[mac]'") from error

    def trash(path):
        url = NSURL.fileURLWithPath_(path)
        ok, destination, error = NSFileManager.defaultManager().trashItemAtURL_resultingItemURL_error_(
            url, None, None
        )
        if not ok:
            raise OSError(str(error))
        return str(destination.path()) if destination is not None else None

    return trash


def restore_path(source, parent_fd, destination_name):
    """Move atomically without overwriting a path created by another process."""
    rename = LIB.renameatx_np
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                       ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    at_current_directory = -2  # Darwin AT_FDCWD; source is an absolute path.
    rename_exclusive = 0x00000004
    if rename(at_current_directory, os.fsencode(source), parent_fd,
              os.fsencode(destination_name), rename_exclusive):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), destination_name)


def copy_file_descriptors(source_fd, destination_fd):
    """Copy file data and macOS metadata into an exclusively created destination."""
    copyfile = LIB.fcopyfile
    copyfile.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    copyfile.restype = ctypes.c_int
    copyfile_all = 0x0000000F
    if copyfile(source_fd, destination_fd, None, copyfile_all):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
