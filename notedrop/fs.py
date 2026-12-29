"""Small POSIX file operations shared by the mailbox and local receipts."""

import contextlib
import errno
import fcntl
import json
import os
import secrets
import stat
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path


class Error(Exception):
    """An actionable operational or protocol error."""


def component(name: str) -> str:
    if not name or name in {".", ".."} or "/" in name or "\x00" in name:
        raise Error(f"Invalid path component: {name!r}")
    return name


def _stat_id(path: Path) -> tuple[int, int] | None:
    try:
        info = os.stat(path)
    except OSError:
        return None
    return (info.st_dev, info.st_ino)


def _existing_ancestor_ids(path: Path) -> set[tuple[int, int]]:
    ids: set[tuple[int, int]] = set()
    for cand in (path, *path.parents):
        sid = _stat_id(cand)
        if sid is not None:
            ids.add(sid)
    return ids


def _deepest_existing(path: Path) -> tuple[Path, tuple[str, ...]]:
    missing: list[str] = []
    cur = path
    while True:
        if _stat_id(cur) is not None:
            return cur, tuple(reversed(missing))
        parent = cur.parent
        if parent == cur:
            return cur, tuple(reversed(missing))
        missing.append(cur.name)
        cur = parent


def _is_case_insensitive_dir(path: Path) -> bool:
    base_id = _stat_id(path)
    if base_id is None:
        return False
    for cand in (path, *path.parents):
        cand_id = _stat_id(cand)
        if cand_id is None or cand_id[0] != base_id[0]:
            break
        swapped = cand.name.swapcase()
        if swapped != cand.name:
            return _stat_id(cand.parent / swapped) == cand_id
    return False


def canonical_path(path: Path | str) -> Path:
    """Resolve symlinks and canonicalize on-disk casing/normalization when supported."""
    try:
        resolved = Path(path).expanduser().resolve()
    except RuntimeError as exc:  # An unknown ~user, or a symlink loop before Python 3.13.
        raise Error(f"Could not resolve {path}: {exc}") from exc
    missing: list[str] = []
    cur = resolved
    while True:
        try:
            os.lstat(cur)
            break
        except OSError:
            parent = cur.parent
            if parent == cur:
                return resolved
            missing.append(cur.name)
            cur = parent
    canon = cur
    getpath = getattr(fcntl, "F_GETPATH", None)
    if getpath is not None:
        try:
            fd = os.open(cur, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            pass
        else:
            try:
                raw = fcntl.fcntl(fd, getpath, b"\x00" * 1024).split(b"\x00", 1)[0]
                if raw:
                    canon = Path(os.fsdecode(raw))
            except (OSError, ValueError):
                pass
            finally:
                os.close(fd)
    for part in reversed(missing):
        if getpath is not None:
            part = unicodedata.normalize("NFC", part)
        canon = canon / part
    return canon


def paths_overlap(path_a: Path | str, path_b: Path | str) -> bool:
    """Return True if path_a and path_b are equal or either contains the other."""
    a = canonical_path(path_a)
    b = canonical_path(path_b)
    if a.is_relative_to(b) or b.is_relative_to(a):
        return True
    id_a = _stat_id(a)
    if id_a is not None and id_a in _existing_ancestor_ids(b):
        return True
    id_b = _stat_id(b)
    if id_b is not None and id_b in _existing_ancestor_ids(a):
        return True
    anc_a, tail_a = _deepest_existing(a)
    anc_b, tail_b = _deepest_existing(b)
    anc_a_id = _stat_id(anc_a)
    if anc_a_id is not None and anc_a_id == _stat_id(anc_b) and _is_case_insensitive_dir(anc_a):
        fa = tuple(unicodedata.normalize("NFC", part).casefold() for part in tail_a)
        fb = tuple(unicodedata.normalize("NFC", part).casefold() for part in tail_b)
        if fa[: len(fb)] == fb or fb[: len(fa)] == fa:
            return True
    return False


def _mkdir_parents_0700(root: Path) -> None:
    """Create missing ancestor directories of root with explicit 0o700 mode and dir fsync."""
    missing: list[Path] = []
    cur = root
    while True:
        try:
            os.lstat(cur)
            break
        except FileNotFoundError:
            missing.append(cur)
            parent = cur.parent
            if parent == cur:
                break
            cur = parent
    if not missing:
        return
    parent_fd = os.open(cur, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for target in reversed(missing):
            name = component(target.name)
            created = False
            with contextlib.suppress(FileExistsError):
                os.mkdir(name, mode=0o700, dir_fd=parent_fd)
                created = True
            if created:
                os.fsync(parent_fd)
            child = os.open(
                name,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=parent_fd,
            )
            # Repoint before closing, as in directory() below.
            parent_fd, previous = child, parent_fd
            os.close(previous)
    finally:
        os.close(parent_fd)


@contextmanager
def directory(root: Path, *parts: str, create: bool = False):
    """Walk beneath an explicitly configured root without following symlinks."""
    if create:
        _mkdir_parents_0700(root)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for part in parts:
            component(part)
            if create:
                created = False
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                    created = True
                if created:
                    os.fsync(fd)
            child = os.open(part, flags, dir_fd=fd)
            # Repoint fd before closing its old value. A signal handler that raises between
            # the two must not leave fd naming a closed descriptor: the finally block would
            # fail with EBADF and hide the interrupt.
            fd, previous = child, fd
            os.close(previous)
        yield fd
    finally:
        os.close(fd)


def _try_flock(fd: int, operation: int) -> bool:
    try:
        fcntl.flock(fd, operation | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def try_claim(fd: int, *, probe: bool = False, deadline: float | None = None) -> bool | None:
    """Hold a local lock until the directory descriptor closes. Never unlink its inode.

    Only a claim is exclusive. A probe shares the lock for a moment, which also blocks
    a claim, so only a failed shared attempt proves that someone else holds the claim.
    Return None if the wait deadline expires while a probe holds the lock.
    """
    if probe:
        return _try_flock(fd, fcntl.LOCK_SH)
    while not _try_flock(fd, fcntl.LOCK_EX):
        if not _try_flock(fd, fcntl.LOCK_SH):
            return False
        fcntl.flock(fd, fcntl.LOCK_UN)
        delay = 0.01
        if deadline is not None:
            delay = min(delay, deadline - time.monotonic())
            if delay <= 0:
                return None
        time.sleep(delay)
    return True


def touch_exclusive(fd: int, name: str) -> None:
    """Exclusively create an empty 0o600 regular file without following symlinks."""
    component(name)
    handle = os.open(
        name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
        dir_fd=fd,
    )
    os.close(handle)


def _read_checked(handle: int, label: str, limit: int) -> bytes:
    """Read and close `handle`. Check it first: fdopen fails on a directory and leaves it open."""
    try:
        info = os.fstat(handle)
        if not stat.S_ISREG(info.st_mode):
            raise Error(f"Not a regular file: {label}")
        if info.st_size > limit:
            raise Error(f"File exceeds {limit} bytes: {label}")
        with os.fdopen(handle, "rb", closefd=False) as stream:
            content = stream.read(limit + 1)
    finally:
        os.close(handle)
    if len(content) > limit:
        raise Error(f"File exceeds {limit} bytes: {label}")
    return content


def read_regular_file(path: Path, limit: int) -> bytes:
    """Read up to `limit` bytes from a regular file without blocking or following symlinks."""
    try:
        handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise Error(f"Not a readable regular file: {path}") from None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise Error(f"Refusing to follow symlink (not a regular file): {path}") from None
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


def dir_fingerprint(
    fd: int, suffix: str = ".json"
) -> frozenset[tuple[str, int, int, int, int, int]]:
    """Return a cheap, non-following snapshot of regular/visible entries in fd."""
    entries = []
    for name in os.listdir(fd):
        if name.startswith(".") or (suffix and not name.endswith(suffix)):
            continue
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        entries.append(
            (name, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        )
    return frozenset(entries)


def _check_output_parent(parent_fd: int, protected_roots: tuple[Path, ...]) -> None:
    """Check the actual directory used for staging, including paths through aliases."""
    protected = set()
    for root in protected_roots:
        try:
            info = os.stat(root)
        except FileNotFoundError:
            continue
        protected.add((info.st_dev, info.st_ino))

    rel = "."
    prev_info = None
    while True:
        info = os.fstat(parent_fd) if rel == "." else os.stat(rel, dir_fd=parent_fd)
        if prev_info is not None and os.path.samestat(prev_info, info):
            break
        if (info.st_dev, info.st_ino) in protected:
            raise Error("Output must be outside the NoteDrop mailbox and state directories")
        # A destination can also belong to a session under a different home.
        meta_path = "session.json" if rel == "." else f"{rel}/session.json"
        msg_path = "messages" if rel == "." else f"{rel}/messages"
        with contextlib.suppress(FileNotFoundError):
            metadata = os.stat(meta_path, dir_fd=parent_fd, follow_symlinks=False)
            messages = os.stat(msg_path, dir_fd=parent_fd, follow_symlinks=False)
            if stat.S_ISREG(metadata.st_mode) and stat.S_ISDIR(messages.st_mode):
                raise Error("Output must be outside NoteDrop session directories")
        prev_info = info
        rel = ".." if rel == "." else f"{rel}/.."


def write_output_file(
    path: Path, data: bytes, *, force: bool = False, protected_roots: tuple[Path, ...] = ()
) -> None:
    """Atomically write bytes to path without following symlinks; refuse overwrite unless force."""
    target = Path(path)
    leaf = target.name
    if not leaf or leaf in {".", ".."} or "/" in leaf or "\x00" in leaf:
        raise Error(f"Output destination is not a regular file: {target}")
    try:
        parent_fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as exc:
        if exc.errno == errno.ENXIO:
            raise Error(f"Output destination is not a regular file: {target}") from None
        raise
    try:
        if protected_roots:
            _check_output_parent(parent_fd, protected_roots)
        try:
            info = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(info.st_mode):
                raise Error(f"Output destination is not a regular file: {target}")
            if not force:
                raise Error(f"Output file already exists (pass --force to overwrite): {target}")

        temp = f".{secrets.token_hex(16)}.tmp"
        raw_fd = None
        temp_created = False
        primary_error: BaseException | None = None
        try:
            raw_fd = os.open(
                temp,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=parent_fd,
            )
            temp_created = True
            stream = os.fdopen(raw_fd, "wb")
            raw_fd = None
            with stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())

            if force:
                try:
                    info = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    if not stat.S_ISREG(info.st_mode):
                        raise Error(f"Output destination is not a regular file: {target}")
                os.replace(temp, leaf, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                temp_created = False
                os.fsync(parent_fd)
            else:
                try:
                    os.link(
                        temp,
                        leaf,
                        src_dir_fd=parent_fd,
                        dst_dir_fd=parent_fd,
                        follow_symlinks=False,
                    )
                except FileExistsError:
                    try:
                        info = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        raise Error(
                            f"Output file already exists (pass --force to overwrite): {target}"
                        ) from None
                    if not stat.S_ISREG(info.st_mode):
                        raise Error(f"Output destination is not a regular file: {target}") from None
                    raise Error(
                        f"Output file already exists (pass --force to overwrite): {target}"
                    ) from None
                os.fsync(parent_fd)
        except BaseException as exc:
            primary_error = exc
            raise
        finally:
            if raw_fd is not None:
                with contextlib.suppress(OSError):
                    os.close(raw_fd)
            if temp_created:
                try:
                    os.unlink(temp, dir_fd=parent_fd)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    if primary_error is None:
                        raise Error(f"Temporary file cleanup failed for {target}: {exc}") from exc
    finally:
        os.close(parent_fd)


_WRITE_DENIED_ERRNOS = frozenset(
    code for name in ("EACCES", "EPERM") if (code := getattr(errno, name, None)) is not None
)
_UNSUPPORTED_PUBLISH_ERRNOS = frozenset(
    code
    for name in ("ENOTSUP", "EOPNOTSUPP", "EXDEV", "EINVAL", "ENOSYS")
    if (code := getattr(errno, name, None)) is not None
)


def _fd_path(fd: int) -> Path | None:
    """Return a best-effort path for an open directory descriptor, for diagnostics only."""
    getpath = getattr(fcntl, "F_GETPATH", None)
    if getpath is not None:
        with contextlib.suppress(OSError, ValueError):
            raw = fcntl.fcntl(fd, getpath, b"\x00" * 1024).split(b"\x00", 1)[0]
            if raw:
                return Path(os.fsdecode(raw))
    with contextlib.suppress(OSError):
        resolved = os.readlink(f"/proc/self/fd/{fd}")
        if resolved.startswith("/"):
            return Path(resolved)
    return None


def _publish_target(fd: int, name: str) -> str:
    """Return full target path when resolvable from fd, else leaf name."""
    dir_path = _fd_path(fd)
    return str(dir_path / name) if dir_path is not None else name


def publish(fd: int, name: str, content: bytes) -> None:
    """Flush a private file, then atomically add its final name without replacing."""
    component(name)
    temp = f".{secrets.token_hex(16)}.tmp"
    raw_fd = None
    cleanup_temp = True
    published = False
    link_attempted = False
    primary_error: BaseException | None = None
    try:
        raw_fd = os.open(
            temp,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=fd,
        )
        stream = os.fdopen(raw_fd, "wb")
        raw_fd = None
        with stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        link_attempted = True
        os.link(temp, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        published = True
        os.fsync(fd)
    except FileExistsError as exc:
        if link_attempted:
            primary_error = exc
            raise
        cleanup_temp = False  # O_EXCL collision belongs to another publisher.
        target = _publish_target(fd, name)
        err = Error(f"Could not safely publish {target!r}; temporary file creation failed: {exc}")
        primary_error = err
        raise err from exc
    except OSError as exc:
        target = _publish_target(fd, name)
        if published:
            err = Error(
                f"Published {target!r}, but durability confirmation failed; "
                f"inspect it before retrying: {exc}"
            )
        elif exc.errno in _WRITE_DENIED_ERRNOS:
            if link_attempted and exc.errno == errno.EPERM:
                err = Error(
                    f"Could not safely publish {target!r}; write permission denied or hard "
                    "links are not permitted on this filesystem (check filesystem permissions "
                    f"or sandbox writable roots): {exc}"
                )
            else:
                err = Error(
                    f"Could not safely publish {target!r}; write permission denied "
                    f"(check filesystem permissions or sandbox writable roots): {exc}"
                )
        elif exc.errno in _UNSUPPORTED_PUBLISH_ERRNOS:
            err = Error(
                f"Could not safely publish {target!r}; this filesystem must "
                f"support hard links and fsync: {exc}"
            )
        elif exc.errno == errno.EROFS:
            err = Error(f"Could not safely publish {target!r}; filesystem is read-only: {exc}")
        else:
            err = Error(f"Could not safely publish {target!r}: {exc}")
        primary_error = err
        raise err from exc
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        if raw_fd is not None:
            with contextlib.suppress(OSError):
                os.close(raw_fd)
        if cleanup_temp:
            try:
                os.unlink(temp, dir_fd=fd)
            except FileNotFoundError:
                pass
            except OSError as exc:
                if primary_error is None:
                    target = _publish_target(fd, name)
                    raise Error(
                        f"Temporary file cleanup failed for {target!r}; "
                        f"published={published}, link_attempted={link_attempted}. "
                        f"Inspect before retrying: {exc}"
                    ) from exc
