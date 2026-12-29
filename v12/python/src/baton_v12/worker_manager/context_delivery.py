"""Descriptor-pinned private context storage; never a generic extra mount.

Only the context owner publishes generations. A runtime receives a new working
copy, not a writable generation. This first slice supports the manager UID only;
other runtime ownership needs a qualified normalization profile before launch.
"""

import contextlib
import os
import stat
from dataclasses import dataclass

from ..contracts import canonical_text, digest, digest_of_bytes
from . import intake, workspaces
from . import provider_context as context
from .store import manager_signature, replayed_as_signed

STORAGE_KIND = "provider-context.storage"
STORAGE_ID = "provider-context-storage"
# Rule B (DB-9 item 2, Job 0EI slice 4): a custody object's device and inode are a SAME-HOST HINT, kept beside the
# records that name it (one record per object and import id), never inside their signatures or digests.
HINT_KIND = "provider-context.hint"
# DB-9 item 7: an earlier build's signed record's LOGICAL reference, recorded once beside it (`_beside`).
LOGICAL_KIND = "provider-context.logical"
CREDENTIAL_PATH = ".claude/.credentials.json"
CREDENTIAL_TARGET = "/run/baton/credentials/claude"
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


def _pin(fd):
    info = os.fstat(fd)
    return [info.st_dev, info.st_ino]


def _open_absolute(path):
    if type(path) is not str or not path.startswith("/") or path != os.path.normpath(path):
        context._refuse("storage path is not canonical and absolute")
    fd = os.open("/", os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    pins = [_pin(fd)]
    try:
        for part in path.split("/")[1:]:
            if not part:
                continue
            child = os.open(part, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = child
            pins.append(_pin(fd))
        reader = os.open(".", _DIR_FLAGS, dir_fd=fd)
        os.close(fd)
        fd = reader
        return fd, pins
    except OSError:
        os.close(fd)
        context._refuse("directory ancestry is inaccessible or replaced")


def _hinted(control, subject, measured, legacy, refusal, *, record=True):
    """DB-9 item 2's import-id rule for the custody object SUBJECT, measured now as MEASURED.

    The hint recorded under THIS instance's import id (`workspaces.import_id`) is current: a mismatch is a
    replacement on this instance and refuses with REFUSAL, even for identical bytes. LEGACY is the pins an earlier
    build signed into its own record (DB-9 item 7: read, never rewritten); they are current only on an instance
    never imported, and are then recorded once as that instance's hint. Anything else arrived by an import: the
    caller has checked the object's content, so it is measured afresh. RECORD (an acting path; a view records
    nothing) records the hint. The record is signed by its LOGICAL operands, subject and import id; the measured
    pins are its result, outside every signature (DB-9 item 2)."""
    current = workspaces.import_id(control)
    signed = {"subject": subject, "import_id": current}
    operation = context._id("context-hint", [subject, current])
    signature = manager_signature(HINT_KIND, signed)
    found, held = control.replay(operation, signature, kind=HINT_KIND)
    if found:
        held = context._document(held, ("subject", "import_id", "pins"))
        if held["subject"] != subject or held["import_id"] != current:
            context._refuse("custody hint journal disagrees")
        if held["pins"] != measured:
            context._refuse(refusal)
        return
    if current is None and legacy is not None and legacy != measured:
        context._refuse(refusal)
    if record:
        value = dict(signed, pins=measured)
        control.transact(operation, HINT_KIND, signature, lambda connection: value)


def _beside(control, original, legacy, derive, *, record=True):
    """DB-9 item 7: the LOGICAL reference of the record ORIGINAL (an operation id) an earlier build signed with
    physical facts. LEGACY says whether it is such a record; one this build wrote is already logical and is returned
    by DERIVE as it is. An earlier build's is derived by DERIVE once and recorded beside it, in a record naming the
    original by its id, and read from there ever after (a view, RECORD False, derives without recording)."""
    if not legacy:
        return derive()
    operation = context._id("context-logical", original)
    held = replayed_as_signed(control, operation, LOGICAL_KIND, what="a context record's logical reference")
    if held is not None:
        held = context._document(held, ("original", "logical"))
        if held["original"] != original:
            context._refuse("logical reference journal disagrees")
        return held["logical"]
    value = {"original": original, "logical": derive()}
    if record:
        control.transact(operation, LOGICAL_KIND, manager_signature(LOGICAL_KIND, value), lambda connection: value)
    return value["logical"]


def _logical_storage(control, held, *, record=True):
    """The storage record's LOGICAL facts (`_beside`): its places named `D`-relative (`workspaces._instance_named`) and
    its runtime UID. An earlier build's record carries `pins` and absolute places."""
    return _beside(control, STORAGE_ID, "pins" in held, lambda: {
        "path": workspaces._instance_named(control, held["path"]),
        "excluded": [{"path": workspaces._instance_named(control, one["path"])} for one in held["excluded"]],
        "runtime_uid": held["runtime_uid"]}, record=record)


def _private(fd, *, writable=False):
    info = os.fstat(fd)
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077 or not info.st_mode & stat.S_IRUSR or (writable and not info.st_mode & stat.S_IWUSR):
        context._refuse("protected custody owner or mode changed")


@dataclass(frozen=True)
class ContextStorage:
    """A private locator, always re-adopted against its committed owner record."""
    path: str
    pins: tuple


@dataclass(frozen=True)
class ContextDelivery:
    context_id: str
    use_id: str
    attempt_id: str
    home: str
    invocation: str
    digest: str


def configure_context_storage(control, path, *, excluded_roots, runtime_uid):
    if type(runtime_uid) is not int or runtime_uid != os.getuid():
        context._refuse("runtime custody normalization profile is unavailable")
    if type(excluded_roots) is not list or not excluded_roots:
        context._refuse("storage exclusion roots must be explicit")
    fd, pins = _open_absolute(path)
    try:
        _private(fd, writable=True)
        excluded = []
        fixed_roots = list(excluded_roots) + [workspaces.configured_workspace_storage(control).place]
        for root in dict.fromkeys(fixed_roots):
            other, other_pins = _open_absolute(root)
            os.close(other)
            # Measured on the spot and compared with what this process measured moments before (DB-9 item 4).
            if pins[:len(other_pins)] == other_pins or other_pins[:len(pins)] == pins:
                context._refuse("context storage overlaps an excluded root")
            excluded.append({"path": workspaces._instance_named(control, root)})
        # Rule B (DB-9, Job 0EI slice 4): the record names its places `D`-relative and holds no device or inode; the
        # pins are the storage's same-host hint. An earlier build's record is kept verbatim: configuring the same
        # logical storage again is the same act (DB-9 item 7).
        held = {"path": workspaces._instance_named(control, path), "excluded": excluded, "runtime_uid": runtime_uid}
        recorded = _storage_record(control)
        if recorded is None or _logical_storage(control, recorded) != held:
            control.transact(STORAGE_ID, STORAGE_KIND, manager_signature(STORAGE_KIND, held), lambda connection: held)
        _hinted(control, "storage", pins, None if recorded is None else recorded.get("pins"), "protected storage object changed")
    finally:
        os.close(fd)
    return ContextStorage(path, tuple(tuple(one) for one in pins))


def _storage_record(control):
    """The committed storage record as signed (an earlier build's carries `pins`), or None when none is."""
    held = replayed_as_signed(control, STORAGE_ID, STORAGE_KIND, what="the context storage record")
    return None if held is None else context._document(held, ("path", "excluded", "runtime_uid"), ("pins",))


def configured_context_storage(control):
    return _configured_context_storage(control, record=True)


def _configured_context_storage(control, *, record):
    """`configured_context_storage`; RECORD False for a view, which records no hint (`_hinted`)."""
    held = _storage_record(control)
    if held is None:
        context._refuse("protected context storage is not configured")
    path = workspaces._instance_place(control, _logical_storage(control, held, record=record)["path"])
    fd, pins = _open_absolute(path)
    try:
        _private(fd, writable=True)
        if held["runtime_uid"] != os.getuid():
            context._refuse("protected storage object changed")
        _hinted(control, "storage", pins, held.get("pins"), "protected storage object changed", record=record)
    finally:
        os.close(fd)
    return ContextStorage(path, tuple(tuple(one) for one in pins))


@contextlib.contextmanager
def _storage(control, storage, *, record=True):
    fixed = _configured_context_storage(control, record=record)
    if type(storage) is not ContextStorage or storage != fixed:
        context._refuse("storage capability disagrees with its owner")
    fd, pins = _open_absolute(fixed.path)
    try:
        if tuple(tuple(one) for one in pins) != fixed.pins:
            context._refuse("storage changed during adoption")
        _private(fd, writable=True)
        yield fd
    finally:
        os.close(fd)


def _directory(parent, name, *, create=False):
    if type(name) is not str or name in ("", ".", "..") or "/" in name:
        context._refuse("invalid custody component")
    try:
        if create:
            try:
                os.mkdir(name, 0o700, dir_fd=parent)
                os.fsync(parent)
            except FileExistsError:
                pass
        fd = os.open(name, _DIR_FLAGS, dir_fd=parent)
    except OSError:
        context._refuse("custody directory is inaccessible or replaced")
    try:
        _private(fd)
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextlib.contextmanager
def _directories(parent, names, *, create=False):
    handles = []
    try:
        current = parent
        for name in names:
            current = _directory(current, name, create=create)
            handles.append(current)
        yield current
    finally:
        for handle in reversed(handles):
            os.close(handle)


def _read(parent, name, limit, *, immutable=False):
    try:
        fd = os.open(name, _FILE_FLAGS, dir_fd=parent)
    except OSError:
        context._refuse("custody file is inaccessible or replaced")
    try:
        info = os.fstat(fd)
        if immutable and stat.S_IMODE(info.st_mode) != 0o400:
            context._refuse("published metadata file is not immutable")
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077 or not info.st_mode & stat.S_IRUSR or info.st_size > limit:
            context._refuse("custody file type, ownership or size is invalid")
        chunks = []
        remaining = limit + 1
        while remaining:
            part = os.read(fd, min(65536, remaining))
            if not part:
                break
            chunks.append(part); remaining -= len(part)
        body = b"".join(chunks)
        after = os.fstat(fd)
        if len(body) > limit or len(body) != info.st_size or (info.st_mtime_ns, info.st_ctime_ns, info.st_size) != (after.st_mtime_ns, after.st_ctime_ns, after.st_size):
            context._refuse("custody file changed while measured")
        return body
    finally:
        os.close(fd)


def _write(parent, name, body, *, immutable=False, recover=False):
    try:
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=parent)
    except FileExistsError:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        existing = _read(parent, name, len(body))
        if not recover:
            if existing != body:
                context._refuse("existing custody file differs")
            return
        # Only journal-pinned, uncommitted staging may complete a write. A
        # complete immutable file is adopted; a mutable exact prefix is resumed
        # without truncation. Foreign bytes and immutable partial files refuse.
        mode = stat.S_IMODE(info.st_mode)
        if existing == body and mode == 0o400:
            fd = os.open(name, _FILE_FLAGS, dir_fd=parent)
            try:
                if _pin(fd) != [info.st_dev, info.st_ino]:
                    context._refuse("staged file changed before synchronization")
                os.fsync(fd)
            finally:
                os.close(fd)
            os.fsync(parent)
            return
        if mode != 0o600 or not body.startswith(existing):
            context._refuse("existing custody file differs")
        fd = os.open(name, os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
        after = os.fstat(fd)
        if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            os.close(fd)
            context._refuse("staged file changed before recovery")
        os.lseek(fd, len(existing), os.SEEK_SET)
        body = body[len(existing):]
    try:
        view = memoryview(body)
        while view:
            amount = os.write(fd, view)
            if amount <= 0:
                context._refuse("custody write made no progress")
            view = view[amount:]
        if immutable:
            os.fchmod(fd, 0o400)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.fsync(parent)


def _state(home, profile, *, snapshot=False, immutable=False):
    """Inspect types before opening any content; unknown files are never read."""
    allowed = set(profile["state_paths"])
    entries = []
    count = 0
    total = 0
    def walk(parent, prefix, depth):
        nonlocal count, total
        if immutable and stat.S_IMODE(os.fstat(parent).st_mode) != 0o500:
            context._refuse("published state directory is writable")
        if depth > 16:
            context._refuse("context directory depth exceeds its bound")
        # Limit enumeration itself; never list an unbounded worker tree.
        with os.scandir(parent) as listing:
            names = []
            for entry in listing:
                count += 1
                if count > profile["max_entries"]:
                    context._refuse("context entry ceiling exceeded")
                names.append(entry.name)
        for name in sorted(names):
            path = prefix + name
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if path == CREDENTIAL_PATH:
                if snapshot:
                    context._refuse("credential slot entered a generation")
                if not stat.S_ISLNK(info.st_mode) or os.readlink(name, dir_fd=parent) != CREDENTIAL_TARGET:
                    context._refuse("volatile credential slot was substituted")
                continue
            if stat.S_ISDIR(info.st_mode):
                if snapshot and not any(one.startswith(path + "/") for one in allowed):
                    context._refuse("generation contains an unlisted directory")
                child = _directory(parent, name)
                try:
                    if _pin(child) != [info.st_dev, info.st_ino]:
                        context._refuse("context directory replaced during traversal")
                    walk(child, path + "/", depth + 1)
                finally:
                    os.close(child)
            elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                context._refuse("context contains a link or special file")
            elif path in allowed:
                if immutable and stat.S_IMODE(info.st_mode) != 0o400:
                    context._refuse("published state file is writable")
                body = _read(parent, name, profile["max_bytes"] - total)
                total += len(body)
                entries.append((path, body))
            elif snapshot:
                context._refuse("generation contains an unlisted file")
    walk(home, "", 0)
    if set(path for path, body in entries) != allowed:
        context._refuse("required provider state is missing")
    return entries


def _manifest(entries):
    files = [{"path": path, "bytes": len(body), "digest": digest_of_bytes(body)} for path, body in entries]
    return {"entries": files, "bytes": sum(one["bytes"] for one in files), "count": len(files)}


def _copy(parent, entries, *, immutable=False, recover=False):
    for path, body in entries:
        parts = path.split("/")
        with _directories(parent, parts[:-1], create=True) as target:
            _write(target, parts[-1], body, immutable=immutable, recover=recover)
    os.fsync(parent)


def _delivery(control, storage, admitted, pins=None):
    # PINS: only an earlier build's delivery digested them (DB-9 item 7: its digest is reproduced, never rewritten).
    value = {"context_id": admitted["context_id"], "use_id": admitted["use_id"], "attempt_id": admitted["payload"]["attempt_id"], "admission_digest": digest(admitted)}
    if pins is not None:
        value["pins"] = pins
    root = os.path.join(storage.path, admitted["context_id"], "uses", admitted["use_id"])
    return ContextDelivery(value["context_id"], value["use_id"], value["attempt_id"], os.path.join(root, "home"), os.path.join(root, "invocation"), digest(value))


def _state_profile(control, admitted):
    profile = context.context_profile_of(control, admitted["payload"]["profile_digest"])
    if profile["schema"] == context.PROFILE_SCHEMA:
        return profile
    conversation = admitted["payload"]["conversation_id"]
    # The only expansion comes from the committed owner identity, never state.
    if str(context.uuid.UUID(conversation)) != conversation:
        context._refuse("state conversation is not a canonical UUID")
    paths = [path.replace("{conversation_id}", conversation) for path in profile["state_paths"]]
    if len(set(paths)) != len(paths):
        context._refuse("resolved state paths collide")
    return dict(profile, state_paths=paths)


def materialize_context_use(control, storage, *, attempt_id):
    chain, admitted = context._use(control, attempt_id)
    if control.operation_record(context._id("context-discard", admitted["use_id"]) + "-intent") is not None:
        context._refuse("context use is being discarded")
    prior = next((one for one in chain if one["use_id"] == admitted["use_id"] and one["action"] == "deliver"), None)
    if prior is not None:
        return adopt_context_use(control, storage, attempt_id=attempt_id)
    if chain[-1] != admitted:
        context._refuse("context use cannot be materialized")
    profile = _state_profile(control, admitted)
    storage_pins = [list(one) for one in configured_context_storage(control).pins]
    # Both ancestries measured on the spot and compared with each other (rule B, DB-9 item 4).
    line = context._writer_line(control, admitted["payload"]["writer_id"])
    for other in context._line_ancestry(line):
        if storage_pins[:len(other)] == other or other[:len(storage_pins)] == storage_pins:
            context._refuse("context storage overlaps its admitted source or line")
    with _storage(control, storage) as root:
        with _directories(root, [admitted["context_id"]], create=True) as owner:
            entries = []
            if admitted["payload"]["generation"]:
                previous = next(one for one in reversed(chain) if one["action"] == "finalize")
                entries = _generation(control, admitted["context_id"], owner, str(admitted["payload"]["generation"]), profile, previous["payload"], use_id=previous["use_id"])
            with _directories(owner, ["uses", admitted["use_id"]], create=True) as use:
                _write(use, "identity", canonical_text({"admission_digest": digest(admitted)}).encode())
                with _directories(use, ["home"], create=True) as home:
                    _copy(home, entries)
                    # Rule B (DB-9 item 2): the use roots' hint, recorded beside the delivery, never in it.
                    _hinted(control, "use:" + admitted["use_id"], _use_pins(owner, use, home), None, "original use roots were replaced")
                # The invocation witness is per-use. It is never copied from state.
                delivery = _delivery(control, storage, admitted)
    context._transition(control, action="deliver", context_id=admitted["context_id"], use_id=admitted["use_id"], expected_revision=admitted["revision"], payload={"delivery_digest": delivery.digest})
    return delivery


def _use_pins(owner, use, home):
    return {"use": _pin(use), "home": _pin(home), "owner": _pin(owner)}


@contextlib.contextmanager
def _delivered_use(control, storage, admitted, delivered, refusal, *, record=True):
    """The delivered use's roots, opened and proved its own: their CONTENT (the identity naming this admission) first,
    then their same-host hint by DB-9 item 2 (an earlier build's delivery signed its pins: `delivered`'s `pins`).
    Yields (owner, use, home)."""
    if delivered is None:
        context._refuse("context use has no committed delivery")
    with _storage(control, storage, record=record) as root:
        with _directories(root, [admitted["context_id"]]) as owner:
            with _directories(owner, ["uses", admitted["use_id"]]) as use:
                with _directories(use, ["home"]) as home:
                    if _read(use, "identity", 1024) != canonical_text({"admission_digest": digest(admitted)}).encode():
                        context._refuse(refusal)
                    _hinted(control, "use:" + admitted["use_id"], _use_pins(owner, use, home), delivered["payload"].get("pins"), refusal, record=record)
                    yield owner, use, home


def adopt_context_use(control, storage, *, attempt_id):
    chain, admitted = context._use(control, attempt_id)
    delivered = next((one for one in chain if one["use_id"] == admitted["use_id"] and one["action"] == "deliver"), None)
    with _delivered_use(control, storage, admitted, delivered, "original use roots were replaced"):
        pass
    delivery = _delivery(control, storage, admitted, delivered["payload"].get("pins"))
    if delivery.digest != delivered["payload"]["delivery_digest"]:
        context._refuse("delivery digest disagrees")
    return delivery


def deliver_feedback(control, storage, *, attempt_id, payload):
    """W177936: the restore invocation's review feedback, as ONE use file.

    Written into the delivered use root the worker already mounts at
    `/run/baton/context`, beside `identity` and `home` -- so no launch field
    and no new mount exists for it. `_write`'s own collision rule IS the
    never-overwrite policy: an existing file with different bytes refuses
    rather than being repaired, and the binding that called this has already
    proved the bytes against the COMMITTED prompt digest. The worker's twin
    composition and the bound prompt/argv digests make the whole path
    tamper-evident end to end; this file is transport, not authority.
    """
    if type(payload) is not bytes or not payload \
            or len(payload) > context.MAX_FEEDBACK_BYTES:
        context._refuse("delivered feedback is bounded non-empty bytes")
    chain, admitted = context._use(control, attempt_id)
    if admitted["payload"]["mode"] != "restore":
        context._refuse("feedback is delivered to a restore use only")
    delivered = next((one for one in chain if one["use_id"] == admitted["use_id"] and one["action"] == "deliver"), None)
    with _delivered_use(control, storage, admitted, delivered, "original use roots were replaced") as (owner, use, home):
        _write(use, "feedback", payload)


def _generation(control, context_id, owner, number, profile, expected, *, use_id, finish_publication=False, legacy=None, record=True):
    """Validate a published generation. Its objects' same-host hint is the one its staging recorded (DB-9 item 2;
    LEGACY: an earlier build's `generation_pins`, signed into its finalization or staging record)."""
    with _directories(owner, ["generations", number]) as generation:
        if set(os.listdir(generation)) != {"identity", "manifest", "state"}:
            context._refuse("generation contains an unlisted entry")
        identity = canonical_text({"use_id": use_id, "exclusion_digest": expected["exclusion_digest"]}).encode()
        if _read(generation, "identity", 1024, immutable=True) != identity:
            context._refuse("generation identity disagrees with its original use and exclusion")
        body = _read(generation, "manifest", 1024 * 1024, immutable=True)
        with _directories(generation, ["state"]) as state:
            pins = _generation_pins(owner, generation, state)
            entries = _state(state, profile, snapshot=True, immutable=True)
        manifest = _manifest(entries)
        if body != canonical_text(manifest).encode() or digest(manifest) != expected["manifest_digest"]:
            context._refuse("committed generation is damaged")
        if not finish_publication and stat.S_IMODE(os.fstat(generation).st_mode) != 0o500:
            context._refuse("published generation directory is writable")
        # The hint only after the content and the published mode are proved, so a damaged or writable generation
        # never establishes one (DB-9 item 2).
        _hinted(control, _generation_subject(context_id, number), pins, expected.get("generation_pins", legacy), "committed generation objects were replaced", record=record)
        if finish_publication:
            os.fchmod(generation, 0o500)
            os.fsync(generation)
        return entries


def _generation_pins(owner, generation, state):
    return {"owner": _pin(owner), "generation": _pin(generation), "state": _pin(state)}


def _generation_subject(context_id, number):
    return "generation:" + context_id + ":" + str(number)


def validate_generation(control, storage, context_id, expected):
    _validate_generation(control, storage, context_id, expected, record=True)


def _validate_generation(control, storage, context_id, expected, *, record):
    """`validate_generation`; RECORD False for a view, which records no hint (`_hinted`)."""
    chain = context._history(control, context_id)
    finalized = next((one for one in chain if one["action"] == "finalize" and one["payload"] == expected), None)
    if finalized is None:
        context._refuse("generation has no matching committed finalization")
    admitted = next(one for one in chain if one["action"] == "admit" and one["use_id"] == finalized["use_id"])
    profile = _state_profile(control, admitted)
    with _storage(control, storage, record=record) as root:
        with _directories(root, [context_id]) as owner:
            _generation(control, context_id, owner, str(expected["generation"]), profile, expected, use_id=admitted["use_id"], record=record)


def seal_generation(control, storage, *, attempt_id, exclusion):
    """Only positive owner cleanup allows reading the formerly mutable state."""
    chain, admitted = context._use(control, attempt_id)
    profile = _state_profile(control, admitted)
    actual = intake.cleanup_of(control, attempt_id=attempt_id, retention_policy_digest=profile["retention_policy_digest"])
    if actual is None or actual != exclusion or actual["state"] != "absent" or actual["cleanup"] not in ("complete", "retained"):
        context._refuse("generation has no owner-proved runtime exclusion")
    delivery = adopt_context_use(control, storage, attempt_id=attempt_id)
    number = admitted["payload"]["generation"] + 1
    operation = context._operation("finalize", admitted["context_id"], admitted["use_id"], admitted["revision"] + 1)
    with _storage(control, storage) as root:
        with _directories(root, [admitted["context_id"]]) as owner:
            delivered = next(one for one in chain if one["action"] == "deliver" and one["use_id"] == admitted["use_id"])
            with _delivered_use(control, storage, admitted, delivered, "use root changed before state measurement") as (unused, use, home):
                entries = _state(home, profile)
            manifest = _manifest(entries)
            expected = {"generation": number, "manifest_digest": digest(manifest), "exclusion_digest": digest(actual)}
            identity = {"use_id": admitted["use_id"], "exclusion_digest": digest(actual)}
            staging_kind = "provider-context.staging"
            staging_id = operation + "-staging"
            # Rule B (DB-9, Job 0EI slice 4): the staging names the use, the generation and the content it stages; the
            # objects' device and inode are their same-host hint (`_hinted`), never an operand. An earlier build's
            # record also signed `source_pins` and `generation_pins` (kept verbatim, read as legacy hints).
            operands = dict(identity, generation=number, manifest_digest=digest(manifest), delivery_digest=delivery.digest)
            held = replayed_as_signed(control, staging_id, staging_kind, what="the context staging record")
            if held is not None:
                held = context._document(held, tuple(operands), ("source_pins", "generation_pins"))
                if any(held[key] != value for key, value in operands.items()):
                    context._refuse("staging owner facts changed")
            legacy = None if held is None else held.get("generation_pins")
            with _directories(owner, ["generations"], create=True) as generations:
                if str(number) in os.listdir(generations):
                    if held is None:
                        context._refuse("published generation has no original staging record")
                    _generation(control, admitted["context_id"], owner, str(number), profile, expected, use_id=admitted["use_id"], finish_publication=True, legacy=legacy)
                    return expected
                # Commit the staging objects' hint and the immutable source/exclusion facts
                # before the first file write. Only that operation can resume
                # mutable prefix files. An unowned nonempty directory refuses.
                with _directories(owner, ["staging"], create=True) as staging:
                    with _directories(staging, [operation], create=True) as staged:
                        if held is None and set(os.listdir(staged)) - {"state"}:
                            context._refuse("unowned staging is not empty")
                        with _directories(staged, ["state"], create=True) as state:
                            if held is None and os.listdir(state):
                                context._refuse("unowned staging state is not empty")
                            # The staged directory IS the generation once renamed, so its hint is the generation's.
                            _hinted(control, _generation_subject(admitted["context_id"], number), _generation_pins(owner, staged, state), legacy, "original staging objects were replaced")
                            if held is None:
                                control.transact(staging_id, staging_kind, manager_signature(staging_kind, operands), lambda connection: operands)
                            _write(staged, "identity", canonical_text(identity).encode(), immutable=True, recover=True)
                            _copy(state, entries, immutable=True, recover=True)
                            if _manifest(_state(state, profile, snapshot=True)) != manifest:
                                context._refuse("staged generation disagrees")
                        _write(staged, "manifest", canonical_text(manifest).encode(), immutable=True, recover=True)
                        if set(os.listdir(staged)) != {"identity", "state", "manifest"}:
                            context._refuse("staging contains an unlisted entry")
                        _freeze_directories(staged, freeze_root=False)
                        os.fsync(staged)
                    os.rename(operation, str(number), src_dir_fd=staging, dst_dir_fd=generations)
                    with _directories(generations, [str(number)]) as published:
                        os.fchmod(published, 0o500)
                        os.fsync(published)
                    os.fsync(staging); os.fsync(generations)
    return expected



def _freeze_directories(parent, *, freeze_root=True):
    # This walks only owner-created bounded staging, after the bounded state
    # measurement. Files already have their immutable custody modes.
    with os.scandir(parent) as listing:
        for entry in listing:
            if entry.is_dir(follow_symlinks=False):
                child = _directory(parent, entry.name)
                try:
                    _freeze_directories(child)
                finally:
                    os.close(child)
    if freeze_root:
        os.fchmod(parent, 0o500)
    os.fsync(parent)


def discard_context_use(control, storage, *, attempt_id):
    """Dispose only a finalized old use after independently proving exclusion.

    Published generations remain retained. Unknown and admitted roots are never
    deleted. The invocation witness is private evidence and survives disposal.
    """
    chain, admitted = context._use(control, attempt_id)
    finalized = next((row for row in chain if row["use_id"] == admitted["use_id"] and row["action"] == "finalize"), None)
    if finalized is None:
        context._refuse("only an excluded finalized use may be discarded")
    profile = context.context_profile_of(control, admitted["payload"]["profile_digest"])
    cleanup = intake.cleanup_of(control, attempt_id=attempt_id, retention_policy_digest=profile["retention_policy_digest"])
    if cleanup is None or cleanup["state"] != "absent" or digest(cleanup) != finalized["payload"]["exclusion_digest"]:
        context._refuse("use disposal has no matching exclusion")
    validate_generation(control, storage, admitted["context_id"], finalized["payload"])
    delivered = next(row for row in chain if row["use_id"] == admitted["use_id"] and row["action"] == "deliver")
    operands = {"use_id": admitted["use_id"], "delivery_digest": delivered["payload"]["delivery_digest"], "exclusion_digest": digest(cleanup), "generation_digest": finalized["payload"]["manifest_digest"]}
    kind = "provider-context.discard-use"
    operation = context._id("context-discard", admitted["use_id"])
    signature = manager_signature(kind, operands)
    control.transact(operation + "-intent", kind + ".intent", manager_signature(kind + ".intent", operands), lambda connection: operands)
    if control.operation_record(operation) is None:
        # Proved once OUTSIDE the transaction, which records any hint the import-id rule asks for; inside it the
        # same proof records nothing.
        with _delivered_use(control, storage, admitted, delivered, "discarded use root was replaced"):
            pass
    def discard(connection):
        with _delivered_use(control, storage, admitted, delivered, "discarded use root was replaced", record=False) as (owner, use, home):
            _clear_owned(home, profile["max_entries"], "")
        return dict(operands, discarded=True)
    return control.transact(operation, kind, signature, discard)


def _clear_owned(parent, remaining, prefix):
    _private(parent, writable=True)
    with os.scandir(parent) as listing:
        names = []
        for entry in listing:
            if len(names) >= remaining:
                context._refuse("disposal entry bound exceeded")
            names.append(entry.name)
    remaining -= len(names)
    for name in names:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            child = _directory(parent, name)
            try:
                if _pin(child) != [info.st_dev, info.st_ino]:
                    context._refuse("disposal directory was replaced")
                remaining = _clear_owned(child, remaining, prefix + name + "/")
                if os.stat(name, dir_fd=parent, follow_symlinks=False).st_ino != info.st_ino:
                    context._refuse("disposal directory changed before removal")
                os.rmdir(name, dir_fd=parent)
            finally:
                os.close(child)
        elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            os.unlink(name, dir_fd=parent)
        elif prefix + name == CREDENTIAL_PATH and stat.S_ISLNK(info.st_mode) and os.readlink(name, dir_fd=parent) == CREDENTIAL_TARGET:
            os.unlink(name, dir_fd=parent)
        else:
            context._refuse("disposal encountered a foreign object")
    os.fsync(parent)
    return remaining


@dataclass(frozen=True)
class ContextMount:
    """Owner-bound exact-use capability, never a caller-nominated mount path."""
    control: object
    storage: ContextStorage
    delivery: ContextDelivery

    def boundary(self):
        actual = adopt_context_use(self.control, self.storage, attempt_id=self.delivery.attempt_id)
        if actual != self.delivery:
            context._refuse("context mount original delivery changed")
        return (os.path.dirname(actual.home), "/run/baton/context", True)


def context_mount_of(control, storage, *, attempt_id):
    return ContextMount(control, storage, adopt_context_use(control, storage, attempt_id=attempt_id))


def read_context_receipt(control, *, attempt_id, artifact_id):
    """Read the original accepted custody file; never fetch a supplied URL.

    W384870 (B2): `workspace_storage` was a parameter this function never read;
    the operand catalog records why that name must not return as a held
    capability, so it was removed rather than declared.
    """
    from . import output, manifests
    frozen = output.frozen_output_of(control, attempt_id)
    collected = intake.intake_receipt_of(control, attempt_id)
    if frozen is None or collected is None or collected["custody"] != "accepted" or any(frozen[key] != collected[key] for key in ("result_id", "manifest_digest")):
        context._refuse("receipt custody is not accepted")
    held = manifests.load_manifest(control, frozen["manifest_digest"], "resultManifest")
    candidates = [one for one in held["outputs"] if one["name"] == "provider-context-receipt" and one["status"] == "present" and one["artifact"] and one["artifact"]["artifact_id"] == artifact_id]
    if len(candidates) != 1:
        context._refuse("retained receipt artifact is not original")
    candidate = candidates[0]
    entries = candidate["content_manifest"]["entries"]
    if len(entries) != 1 or entries[0]["path"] != "receipt.json" or entries[0]["bytes"] > 16384:
        context._refuse("retained receipt is not one bounded file")
    artifacts = [one for one in collected["artifacts"] if one["artifact_id"] == artifact_id]
    chain, admitted = context._use(control, attempt_id)
    line = context._writer_line(control, admitted["payload"]["writer_id"])
    # Rule B (DB-9, Job 0EI slices 4 and 5): the line is named by its id, never by a recorded device or inode; the
    # receipt's own bytes are proved below by their sealed digest.
    root_path = os.path.join(os.path.dirname(line["line_path"]), "custody", attempt_id, "provider-context-receipt")
    if len(artifacts) != 1 or artifacts[0]["custody_locator"] != "file://" + root_path:
        context._refuse("retained receipt locator disagrees with owned custody")
    fd, pins = _open_absolute(root_path)
    try:
        if os.listdir(fd) != ["receipt.json"]:
            context._refuse("retained receipt directory has unexpected entries")
        receipt = os.open("receipt.json", _FILE_FLAGS, dir_fd=fd)
        try:
            before = os.fstat(receipt)
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_uid != os.getuid() or before.st_size > 16384 or before.st_mode & 0o222:
                context._refuse("retained receipt type, owner, mode or size disagrees")
            body = bytearray()
            while len(body) <= 16384:
                part = os.read(receipt, 16385-len(body))
                if not part:
                    break
                body.extend(part)
            after = os.fstat(receipt)
            if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                context._refuse("retained receipt changed while read")
            body = bytes(body)
        finally:
            os.close(receipt)
    except OSError:
        context._refuse("retained receipt cannot be read through its owned boundary")
    finally:
        os.close(fd)
    if len(body) != entries[0]["bytes"] or digest_of_bytes(body) != entries[0]["content_digest"]:
        context._refuse("retained receipt sealed bytes disagree")
    return body
