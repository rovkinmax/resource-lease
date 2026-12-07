"""Shared physical-port locks and crash interlocks."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import stat

from .model import LeaseError, QuarantineError
from .private_io import canonical


class Busy(LeaseError):
    """A live owner holds the physical resource."""


@contextmanager
def locked_file(path: Path):
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_nlink != 1):
            raise LeaseError("unsafe lock file")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise Busy("resource is held by another running service") from error
        yield descriptor
    finally:
        os.close(descriptor)


class Guard:
    """An OS lock plus a crash interlock, not a second lease scheduler."""

    def __init__(self, root: Path, keys: tuple[str, ...], pool_id: str, lease_id: str):
        self.root = root
        self.keys = tuple(sorted(keys))
        # Keep the marker wire format shared with older executables.
        marker = {"schema": 1, "pool": pool_id, "lease": lease_id}
        self.marker = (canonical(marker) + "\n").encode()
        self.contexts = []
        self.descriptors = []
        self.marked = False

    def __enter__(self):
        try:
            for key in self.keys:
                context = locked_file(self.root / (hashlib.sha256(key.encode()).hexdigest() + ".lock"))
                descriptor = context.__enter__()
                self.contexts.append(context)
                self.descriptors.append(descriptor)
            if any(os.fstat(fd).st_size for fd in self.descriptors):
                raise QuarantineError("physical resource has an unresolved crash marker; do not reset it")
            for descriptor in self.descriptors:
                os.write(descriptor, self.marker)
                os.fsync(descriptor)
            self.marked = True
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def clear(self):
        # Check every marker before clearing any: never remove another owner's record.
        for descriptor in self.descriptors:
            os.lseek(descriptor, 0, os.SEEK_SET)
            if os.read(descriptor, len(self.marker) + 1) != self.marker:
                raise QuarantineError("physical interlock changed during resource use")
        for descriptor in self.descriptors:
            os.ftruncate(descriptor, 0)
            os.fsync(descriptor)
        self.marked = False

    def __exit__(self, *_):
        for context in reversed(self.contexts):
            context.__exit__(None, None, None)
        self.contexts.clear()
        self.descriptors.clear()
