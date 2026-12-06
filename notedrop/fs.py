"""Small POSIX file operations shared by the mailbox and local receipts."""

import errno
import json
import os
import secrets
import stat
from contextlib import contextmanager
from pathlib import Path


class Error(Exception):
    """An actionable operational or protocol error."""


def component(name: str) -> str:
    if not name or name in {".", ".."} or "/" in name or "\x00" in name:
        raise Error(f"Invalid path component: {name!r}")
    return name


@contextmanager
def directory(root: Path, *parts: str, create: bool = False):
    """Walk beneath an explicitly configured root without following symlinks."""
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for part in parts:
            component(part)
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _read_checked(handle: int, label: str, limit: int) -> bytes:
    with os.fdopen(handle, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise Error(f"Not a regular file: {label}")
        if info.st_size > limit:
            raise Error(f"File exceeds {limit} bytes: {label}")
        content = stream.read(limit + 1)
    if len(content) > limit:
        raise Error(f"File exceeds {limit} bytes: {label}")
    return content


def read_regular_file(path: Path, limit: int) -> bytes:
    """Read up to `limit` bytes from a regular file without blocking on a FIFO."""
    try:
        handle = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        raise Error(f"Not a readable regular file: {path}") from None
    except OSError as exc:
        if exc.errno == errno.ENXIO:
            raise Error(f"Not a regular file: {path}") from None
        raise Error(f"Could not read {path}: {exc}") from exc
    return _read_checked(handle, str(path), limit)


def read_bytes(fd: int, name: str, limit: int) -> bytes:
    handle = os.open(component(name), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    return _read_checked(handle, repr(name), limit)


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise Error(f"Duplicate JSON key: {key!r}")
        result[key] = value
    return result


def _invalid_constant(value):
    raise Error(f"Invalid JSON constant: {value}")


def read_json(fd: int, name: str, limit: int = 512 * 1024):
    try:
        return json.loads(
            read_bytes(fd, name, limit).decode("utf-8"),
            object_pairs_hook=_unique_keys,
            parse_constant=_invalid_constant,
        )
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise Error(f"Invalid UTF-8 JSON in {name!r}: {exc}") from exc


def json_bytes(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n").encode(
        "utf-8"
    )


def dir_fingerprint(fd: int, suffix: str = ".json") -> frozenset[tuple[str, int, int, int]]:
    """Return a cheap, non-following snapshot of regular/visible entries in fd."""
    entries = []
    for name in os.listdir(fd):
        if name.startswith(".") or (suffix and not name.endswith(suffix)):
            continue
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        entries.append((name, info.st_ino, info.st_size, info.st_mtime_ns))
    return frozenset(entries)


def write_output_file(path: Path, data: bytes, *, force: bool = False) -> None:
    """Write bytes to path without following symlinks; refuse overwrite unless force=True."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    if not force:
        flags |= os.O_EXCL
    try:
        handle = os.open(path, flags, 0o600)
    except FileExistsError:
        raise Error(f"Output file already exists (pass --force to overwrite): {path}") from None
    except OSError as exc:
        if exc.errno == errno.ENXIO:
            raise Error(f"Output destination is not a regular file: {path}") from None
        raise
    with os.fdopen(handle, "wb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise Error(f"Output destination is not a regular file: {path}")
        if force:
            os.ftruncate(stream.fileno(), 0)
        stream.write(data)
        stream.flush()


def publish(fd: int, name: str, content: bytes) -> None:
    """Flush a private file, then atomically add its final name without replacing."""
    component(name)
    temp = f".{secrets.token_hex(16)}.tmp"
    handle = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    published = False
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temp, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        published = True
        os.fsync(fd)
    except FileExistsError:
        raise
    except OSError as exc:
        if published:
            raise Error(
                f"Published {name!r}, but durability confirmation failed; "
                f"inspect it before retrying: {exc}"
            ) from exc
        raise Error(
            f"Could not safely publish {name!r}; this filesystem must "
            f"support hard links and fsync: {exc}"
        ) from exc
    finally:
        try:
            os.unlink(temp, dir_fd=fd)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise Error(
                f"Temporary file cleanup failed for {name!r}; "
                f"published={published}. Inspect before retrying: {exc}"
            ) from exc
