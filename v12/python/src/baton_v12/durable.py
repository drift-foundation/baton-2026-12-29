"""THE durable file replacement (07O D1, Job 08E; owner rule 2026-12-19: no
duplicated code).

Every writer that publishes a file by "stage beside it, then rename" asks this
module, because the copies it replaces differed in what they made durable: a
fixed temporary name two writers shared, a write that ignored a short count, a
file synced but not its directory, a document written in place.

`replace` is the one complete form, promoted from `accepted_base._durable_write`:
exclusive no-follow staging beside the final name, EVERY byte written (a short
`os.write` is retried, and no progress refuses), the file synced, renamed over
the final name, and the DIRECTORY synced so the rename itself survives. Anything
that fails before the rename removes the staging name.

`create` is the same staged write published ONCE: linked to its final name,
so an existing entry is never replaced (`FileExistsError`).

`move` is the rename step alone, for a file some other writer already completed
and synced (a validated stream, a retired layout); it syncs both directories.
Directory moves (setting a tree aside, publishing a staged tree) are not file
replacements and stay where they are, listed in the scan's REMAINING map.

`sync_directory` syncs a directory named by path or held as a descriptor, and
`make_directory` makes a directory whose entry is durable before anything is
put inside it.

Every act takes an optional held directory DESCRIPTOR: names are then resolved
relative to it (openat-style, never through a path another process could swap),
and that descriptor is the one synced.

This module imports only the standard library, so any layer may use it.
"""

import errno
import itertools
import os

_SERIAL = itertools.count()


class NoProgress(OSError):
    """A write that accepted no bytes: refused rather than spun on (EIO)."""


def sync_directory(place, *, directory=None):
    """Make a directory's entries durable. `place` is a held descriptor (synced
    as is) or a path, relative to the held descriptor `directory` when given
    (opened read-only, synced, closed; `"."` syncs `directory` itself even when
    it is an `O_PATH` descriptor, which cannot be synced directly)."""
    if isinstance(place, int):
        os.fsync(place)
        return
    handle = os.open(place, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, **_at(directory))
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def make_directory(place, mode, *, directory=None):
    """Make the directory `place` if it is absent and then make its ENTRY
    durable by syncing its parent; returns whether it was made. An existing
    entry is left exactly as it is (its type and owner are the caller's to
    prove). With `directory`, `place` is one name relative to it."""
    try:
        os.mkdir(place, mode, **_at(directory))
    except FileExistsError:
        return False
    if directory is None:
        sync_directory(os.path.dirname(os.path.abspath(os.fspath(place))))
    else:
        sync_directory(".", directory=directory)
    return True


def write_whole(handle, payload):
    """Write every byte of `payload` to `handle`. `os.write` may write fewer
    bytes than asked and does not call that an error, so each step is counted
    and a step that makes no progress refuses (`NoProgress`, an OSError)."""
    view = memoryview(payload)
    written = 0
    while written < len(view):
        step = os.write(handle, view[written:])
        if type(step) is not int or step <= 0:
            raise NoProgress(errno.EIO, f"made no progress after {written} of {len(view)} bytes")
        written += step
    return written


def _parent(place, directory):
    return directory if directory is not None else (os.path.dirname(os.fspath(place)) or ".")


STAGING_SUFFIX = ".staging"


def _staged_name(target):
    head, name = os.path.split(target)
    return os.path.join(head, f".{name}.{os.getpid()}.{next(_SERIAL)}.{os.urandom(4).hex()}{STAGING_SUFFIX}")


def is_staging(name):
    """Whether directory entry `name` is a staging file this module makes (a
    leftover only a process death strands): never a published document."""
    return name.startswith(".") and name.endswith(STAGING_SUFFIX)


def _open_staged(staged, mode, directory):
    """Create `staged` exclusively and no-follow: a link or any entry there is
    refused, so a writer only ever writes (and later removes) its own file."""
    return os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode,
                   **_at(directory))


def _fill(handle, payload, exact_mode):
    """Write ALL of `payload`, set `exact_mode`, sync, close."""
    try:
        if callable(payload):
            with os.fdopen(handle, "wb", closefd=False) as stream:
                payload(stream)
        else:
            write_whole(handle, payload)
        if exact_mode is not None:
            os.fchmod(handle, exact_mode)
        os.fsync(handle)
    finally:
        os.close(handle)


def _unlink(staged, directory):
    try:
        os.unlink(staged, **_at(directory))
    except FileNotFoundError:
        pass


def _at(directory, *names):
    """The `dir_fd` keywords for a held directory, and none for a path, so a
    plain-path act is the plain call."""
    return {} if directory is None else {name: directory for name in names or ("dir_fd",)}


def replace(place, payload, *, mode, directory=None, exact_mode=None):
    """Make `place` hold exactly `payload`, durably and atomically; returns `place`.

    `place` is a path, or with `directory` (a held directory descriptor) a NAME
    relative to it. `payload` is bytes, or a callable that writes into the binary
    stream it is given (an archive, a bounded copy, a validating sink).

    `mode` is the creation mode, filtered by the process umask as `os.open`'s is.
    `exact_mode`, when given, is set on the written descriptor after the last
    byte and before the sync, so the file becomes readable exactly when it is
    complete and the umask cannot change it.

    The staging name is UNIQUE (pid, sequence, random) and created exclusively
    and no-follow: a link there is refused, never written through, and two
    writers never share one file -- so neither can publish the other's partial
    bytes. A failure before the rename removes it; only a process death strands
    one, and `is_staging` names such leftovers."""
    target = os.fspath(place)
    staged = _staged_name(target)
    handle = _open_staged(staged, mode, directory)
    try:
        _fill(handle, payload, exact_mode)
        os.replace(staged, target, **_at(directory, "src_dir_fd", "dst_dir_fd"))
    except BaseException:
        _unlink(staged, directory)
        raise
    sync_directory(_parent(target, directory))
    return place


def create(place, payload, *, mode, directory=None, exact_mode=None):
    """Publish `payload` at `place` ONCE, durably: staged and synced exactly as
    `replace` does, then LINKED to the final name, which never replaces an
    existing entry -- `FileExistsError` then, with nothing changed. The staging
    name is always removed. Returns `place`."""
    target = os.fspath(place)
    staged = _staged_name(target)
    handle = _open_staged(staged, mode, directory)
    try:
        _fill(handle, payload, exact_mode)
        os.link(staged, target, **_at(directory, "src_dir_fd", "dst_dir_fd"), follow_symlinks=False)
    except BaseException:
        _unlink(staged, directory)
        raise
    # PUBLISHED: the final name now exists, so the directory is synced whatever
    # removing the second (staging) name does; a failed removal leaves only a
    # leftover `is_staging` names, never an unsynced publication.
    try:
        _unlink(staged, directory)
    except OSError:
        pass
    sync_directory(_parent(target, directory))
    return place


def move(source, target, *, source_directory=None, target_directory=None):
    """Rename an already complete and synced FILE `source` over `target`, then
    sync the target directory and, when it differs, the source directory.
    Names are relative to the held descriptors when given."""
    os.replace(source, target, **_at(source_directory, "src_dir_fd"), **_at(target_directory, "dst_dir_fd"))
    after = _parent(target, target_directory)
    sync_directory(after)
    before = _parent(source, source_directory)
    if before != after:
        sync_directory(before)
    return target


def tree_mark(root, *, content=(), skip=()):
    """0G2: `file_mark` of every file under directory `root`, as `[relative path, mark]` pairs in path order (equal to
    itself after a JSON round trip); None when there is no directory. Symbolic links are marked as files, never
    followed, so a file added, removed, replaced or written anywhere under `root` moves it.

    0GW: WALKED THROUGH DESCRIPTORS, NEVER BY PATH below `root`: each directory is opened `O_NOFOLLOW` relative to
    its parent's descriptor and listed through it, so a directory replaced by a link mid-walk (a running worker
    owns some of these trees) is marked, never entered. A file whose name is in `content` is marked by its bytes
    (`["content", digest]`, read `O_NOFOLLOW`, at most `CONTENT_BYTES`), so a rewrite of the same document does not
    move the mark; a name in `skip` is not marked at all (what no reader of the tree shows)."""
    import stat
    try:
        held = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return None
    found = []

    def walk(directory, prefix):
        try:
            with os.scandir(directory) as listing:
                entries = sorted(listing, key=lambda one: one.name)
        except OSError:
            return
        below = []
        for entry in entries:
            if entry.name in skip:
                continue
            try:
                one = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            place = prefix + entry.name
            if stat.S_ISDIR(one.st_mode):
                below.append((entry.name, place))
            elif entry.name in content and stat.S_ISREG(one.st_mode):
                found.append([place, _content_mark(directory, entry.name, one)])
            else:
                found.append([place, _marked(one)])
        for name, place in below:
            try:
                opened = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            except OSError:
                try:
                    found.append([place, _marked(os.stat(name, dir_fd=directory, follow_symlinks=False))])
                except OSError:
                    pass
                continue
            try:
                walk(opened, place + os.sep)
            finally:
                os.close(opened)
    try:
        walk(held, "")
    finally:
        os.close(held)
    return found


# 0GW: the most of one file `tree_mark` reads to mark it by content (an exchange document is far smaller).
CONTENT_BYTES = 1 << 20


class NotRegularFile(ValueError):
    """`read_regular_at`: the name is not an ordinary file (a FIFO, a device, a directory), proved on the descriptor."""


def read_regular_at(directory, name, limit):
    """THE ONE BOUNDED NO-FOLLOW READ of an ordinary file another process may control: `name` in the open
    `directory` descriptor, opened NO-FOLLOW (a link is refused, never resolved) and NON-BLOCKING (a FIFO swapped in
    cannot stop the reader inside `open`), REGULAR proved on the DESCRIPTOR (`NotRegularFile`), at most `limit` + 1
    bytes (the caller compares with `limit`). `FileNotFoundError` and any other `OSError` of the open pass through."""
    import stat
    handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        if not stat.S_ISREG(os.fstat(handle).st_mode):
            raise NotRegularFile(name)
        return os.read(handle, limit + 1)
    finally:
        os.close(handle)


def _content_mark(directory, name, held):
    """`["content", digest]` of the file `name` in the open `directory` (`read_regular_at`); its `_marked` stat when
    it cannot be read or is larger than `CONTENT_BYTES` (then any rewrite moves it, as before)."""
    from .contracts import digest_of_bytes
    if held.st_size > CONTENT_BYTES:
        return _marked(held)
    try:
        payload = read_regular_at(directory, name, CONTENT_BYTES)
    except (OSError, NotRegularFile):
        return _marked(held)
    return _marked(held) if len(payload) > CONTENT_BYTES else ["content", digest_of_bytes(payload)]


def _marked(held, *, access=False):
    """One `stat` result as the mark `file_mark` and `tree_mark` compare. 0J1 r3: with `access`, also its mode and
    owner, for a reader that refuses on them (`provider_home.status_identity`); a chmod or chown moves `ctime` too,
    but a mark naming them says so."""
    found = [held.st_dev, held.st_ino, held.st_size, held.st_mtime_ns, held.st_ctime_ns]
    return found + [held.st_mode, held.st_uid] if access else found


def file_mark(place):
    """0C6: THE cheap change mark of the file at `place` -- its identity, size and change times, as a list (equal to
    itself after a JSON round trip); None when there is no file. Every `replace` moves it (a new inode), and so does
    every write in place (SQLite's database and its `-wal`), so equal marks are the same bytes as far as the file
    system can tell without reading them."""
    try:
        held = os.stat(place)
    except OSError:
        return None
    return _marked(held)
