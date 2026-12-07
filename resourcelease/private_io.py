"""Private lease files and atomic, no-replace receipt publication."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import tempfile

from .model import LeaseError


MAX_RECORD = 64 * 1024


def private_directory(path: Path) -> Path:
    path = path.expanduser().absolute()
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise LeaseError(f"state directory must be private and owned by you: {path}")
    return path.resolve()


def private_file(path: Path) -> None:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_nlink != 1 or info.st_mode & 0o077):
        raise LeaseError(f"expected a private regular file: {path}")


def canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def read_json(path: Path, *, private=False):
    if private:
        private_file(path)
    with path.open("rb") as stream:
        raw = stream.read(MAX_RECORD + 1)
    if len(raw) > MAX_RECORD:
        raise LeaseError("input exceeds 64 KiB")
    try:
        return json.loads(raw)
    except (ValueError, UnicodeError) as error:
        raise LeaseError(f"invalid JSON: {path}") from error


def write_private_receipt(path: Path, result: dict) -> None:
    parent = os.open(path.parent, os.O_RDONLY)
    try:
        descriptor, staged = tempfile.mkstemp(prefix=".resource-lease-receipt-", dir=path.parent)
        try:
            with os.fdopen(descriptor, "w") as stream:
                stream.write(canonical(result) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            # Publish complete bytes without replacing any existing destination.
            os.link(staged, path)
        finally:
            os.unlink(staged)
        os.fsync(parent)
    finally:
        os.close(parent)
