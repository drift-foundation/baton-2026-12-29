"""Instance-relative places (rule B, DESIGN DB-9; Job 0EI slice 6).

What Baton stores names a place inside the instance directory `D` RELATIVE to `D`, and every reader joins it with
the `D` that serves it: a moved or imported instance finds every place under its own `D`, with no rebinding step.
A place outside `D` (an owner's project repository, a broker root, a container-internal path such as
`/run/baton/provider-home`) is configuration the owner or the image gave, and stays exactly as given (DB-9 item 5).

`relative` / `joined` are the two halves for one place; `stored` / `loaded` apply them to an instance document
(`deployment.json`, `install-inputs.json`, `bootstrap.json`) by its classified members, `MEMBERS`: a member named
there holds a place, wherever it sits in the document; `source` only under `SOURCE_PARENTS` and `storage` only
under `STORAGE_PARENTS` (both names mean other things elsewhere). Nothing else in a document is touched.
"""
import contextlib
import json
import os
import sqlite3
from urllib.parse import quote

from .contracts.canonical import exact_json

# Every member of an instance document that names a place (the Job 0EI slice 6 classification).
MEMBERS = frozenset({
    "authority_store", "job_store", "control_store", "integration_store", "state_root",
    "integration_target", "integration_workspace",
    "workspace_storage", "nominated_source", "launch_home", "credential_home", "credential_sources",
    "provider_home_root", "task_document",
})
# `source` names a place only as a Job binding's project source or work selection.
SOURCE_PARENTS = frozenset({"project_source", "work_selection"})
# `storage` names a place only as a worker's provider-context storage.
STORAGE_PARENTS = frozenset({"provider_context"})


def inside(root, place):
    """Whether PLACE (absolute) is ROOT or lies under it, by path arithmetic alone."""
    root = os.path.normpath(root)
    place = os.path.normpath(place)
    return place == root or place.startswith(root.rstrip(os.sep) + os.sep)


def relative(root, place):
    """How a record names PLACE: relative to the instance directory ROOT when it lies inside it (`.` for ROOT itself),
    else as given. A value that is not an absolute path is returned unchanged; a place an earlier build named under
    the destination it wrote the instance's records at is inside it (`current`)."""
    if type(place) is not str or not os.path.isabs(place):
        return place
    place = current(root, place)
    if not inside(root, place):
        return place
    return os.path.relpath(os.path.normpath(place), os.path.normpath(root))


def joined(root, named):
    """The place a record's NAMED is at under the serving instance directory ROOT: a relative name joined with ROOT,
    an absolute one outside the instance as recorded, one an earlier build wrote under its destination there under
    ROOT (`current`). A relative name with a `..` component is no place inside the instance (`relative` never
    writes one) and is returned unchanged, so its owner refuses it as it refuses any relative path."""
    if type(named) is str and os.path.isabs(named):
        return current(root, named)
    if type(named) is not str or not named or os.pardir in named.split(os.sep):
        return named
    return os.path.normpath(os.path.join(root, named))


def store_instance(database):
    """The instance directory a store at DATABASE belongs to: `D` for a store at `D/db/<name>` (`tools.instance.layout`),
    else None (a store outside an instance layout, or one with no path)."""
    if type(database) is not str or not os.path.isabs(database):
        return None
    parent = os.path.dirname(os.path.normpath(database))
    return os.path.dirname(parent) if os.path.basename(parent) == "db" else None


def instance_of(store):
    """The instance directory a STORE object belongs to (`store_instance` of its `database`, an Authority store's
    `path`), or None; its side-mapping marker is read on the store's own connection then (`_remember`)."""
    database = getattr(store, "database", None) or getattr(store, "path", None)
    root = store_instance(str(database) if database else None)
    if root is not None:
        _remember(store, root)        # its marker, from its own connection (`earlier_destination`)
    return root


# DB-9 item 7 (owner 2026-12-27; Jobs 0EI slice 6a, 0HC): a record an earlier build wrote -- signed, digested,
# receipted or replayable -- is NEVER rewritten, by the converter or at read. It named a place inside the instance
# absolutely and the instance itself by its destination: the destination it wrote the records at, which the converter
# records once beside them (`EARLIER_KEY` in each store's `meta`: THE SIDE MAPPING, read by `earlier_destination`
# alone). Wherever the instance now serves, such a record is read through that mapping: a place under the earlier
# destination is the same place under the serving directory (`current`, which `relative` and `joined` apply), the
# earlier destination names the instance whose Authority UUID this build writes (`earlier`, `is_instance`), and a
# journalled signature is compared with this build's once both are read so (`same_record`). Free text is never read
# for paths.
EARLIER_KEY = "rule-b.earlier-destination"
# The stores of an instance directory `D` that carry the marker (`tools.instance.layout`: `D/db/<name>`).
MARKED_STORES = ("jobs.sqlite3", "authority.sqlite3", "control.sqlite3")
# root -> (the store files' marks when read from them, or None when a store object of that instance answered it
# from its own connection; the earlier destination or None).
_EARLIER = {}


def _remember(store, root):
    """The marker the STORE object of the instance at ROOT holds, read on its OWN connection (a read of its own
    database, so safe inside its transactions, DB-1/DB-4) and kept for ROOT: every later `earlier_destination(ROOT)`
    answers it with no file system call. A store object with no database connection leaves nothing kept; a failed read
    of its own connection is raised, never answered from the files (review r2: no fallback under its lock)."""
    from .records import Records
    connection = getattr(store, "_connection", None) or getattr(store, "_db", None)
    if not isinstance(connection, (sqlite3.Connection, Records)):
        return
    _EARLIER[os.path.normpath(root)] = (None, _held(connection))


def _held(connection):
    """THE marker read (`EARLIER_KEY` in `meta`) on CONNECTION (rows by name): the earlier destination, or None (no
    marker, or a store with no `meta` table yet); any other failure is raised."""
    from .records import Records, read_rows
    try:
        row = read_rows(connection, "meta", columns=("value",), equal=(("key", EARLIER_KEY),)).fetchone()
    except sqlite3.OperationalError as error:
        if not str(error).startswith("no such table"):
            raise
        return None
    except KeyError:
        if not isinstance(connection, Records):
            raise
        return None
    held = row["value"] if row is not None else None
    return os.path.normpath(held) if type(held) is str and os.path.isabs(held) else None


def _marker(place):
    """The marker the store file at PLACE records (`_held`, read only), or None (none, no store, unreadable)."""
    try:
        with contextlib.closing(sqlite3.connect("file:" + quote(place) + "?mode=ro", uri=True, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            return _held(db)
    except sqlite3.Error:
        return None


def earlier_destination(root):
    """THE SIDE MAPPING's one reader (Job 0HC): the destination at which an earlier build wrote the records the
    instance directory ROOT holds -- the converter's marker in its stores (`MARKED_STORES`) -- or None (an instance
    this build created, or ROOT None). As a store object of that instance answered it (`instance_of`, no file system
    call), else read from the store files (a command reading the instance's documents outside every store), again
    only when their change marks (`durable.file_mark`, of each file and its write-ahead log) moved."""
    from . import durable
    if type(root) is not str or not os.path.isabs(root):
        return None
    root = os.path.normpath(root)
    held = _EARLIER.get(root)
    if held is not None and held[0] is None:
        return held[1]
    places = [os.path.join(root, "db", name) for name in MARKED_STORES]
    state = [[durable.file_mark(place), durable.file_mark(place + "-wal")] for place in places]
    if held is not None and held[0] == state:
        return held[1]
    found = next((one for one in (_marker(place) for place, now in zip(places, state) if now[0] is not None)
                  if one is not None), None)
    _EARLIER[root] = (state, found)
    return found


@contextlib.contextmanager
def as_declared(root):
    """Within it, the destination ROOT a dump declares maps nothing (`earlier_destination` None): the converter and the
    dump check read a dump's documents against the destination it names, never against whatever installation now
    lies there (Job 0HC review r1)."""
    if type(root) is not str or not os.path.isabs(root):
        yield
        return
    root = os.path.normpath(root)
    held = _EARLIER.get(root)
    _EARLIER[root] = (None, None)
    try:
        yield
    finally:
        if held is None:
            _EARLIER.pop(root, None)
        else:
            _EARLIER[root] = held


def current(root, place):
    """THE mapping of an old root (Job 0HC): PLACE (absolute) as it is for the instance served at ROOT -- under ROOT
    when it lies under the destination an earlier build wrote the instance's records at (`earlier_destination`),
    else PLACE unchanged (inside ROOT already, outside the instance, or with no earlier destination)."""
    if type(place) is not str or not os.path.isabs(place) or type(root) is not str or inside(root, place):
        return place
    old = earlier_destination(root)
    if old is None or not inside(old, place):
        return place
    return os.path.normpath(os.path.join(root, os.path.relpath(os.path.normpath(place), old)))


# The members that name the instance itself: a record of an earlier build named it by its destination, this build by
# its Authority UUID (DB-9 item 6).
INSTANCE_MEMBERS = frozenset({"instance_id", "instance"})
# The members of a record (beyond the instance documents' `MEMBERS`) that name a place.
RECORD_PLACES = frozenset({"source", "place", "workspace_store", "logs_root", "home_root"})


def earlier(root, authority_uuid=None):
    """How a record an earlier build wrote is read by the instance served at ROOT (with Authority UUID AUTHORITY_UUID):
    `{"root": the destination that build named it by -- its `earlier_destination`, else ROOT itself --, "serving":
    ROOT, "authority_uuid": ...}`, or None with no instance directory (a store outside an instance layout, compared as recorded)."""
    if root is None:
        return None
    root = os.path.normpath(root)
    return {"root": earlier_destination(root) or root, "serving": root, "authority_uuid": authority_uuid}


def earlier_of(store, authority_uuid=None):
    """`earlier` for the STORE object: the instance directory it belongs to (`instance_of`)."""
    return earlier(instance_of(store), authority_uuid)


def resolve(named, recorded):
    """How this build names a place an earlier build recorded as NAMED: inside the destination RECORDED (`earlier`)
    names, relative to it; anything else (relative already, outside it, not a path) unchanged."""
    if recorded is None:
        return named
    # Relative to the serving directory, which maps the earlier destination (`current`): no other directory is read.
    return relative(recorded.get("serving", recorded["root"]), named)


def is_instance(value, authority_uuid, recorded):
    """Whether a record's VALUE names the instance whose Authority UUID is AUTHORITY_UUID: by it, or (a record an
    earlier build wrote) by the destination RECORDED (`earlier`) names."""
    return value == authority_uuid or (recorded is not None and type(value) is str
                                       and os.path.normpath(value) == recorded["root"])


def mapped(value, recorded, key=None):
    """VALUE (a parsed record) as this build names what it records, for a COMPARISON with what this build writes:
    a typed member naming the instance (`INSTANCE_MEMBERS`) by the instance directory as the Authority UUID, a typed
    place member (`MEMBERS`, `RECORD_PLACES`) through `resolve` (RECORDED: `earlier`). Free text is never read; VALUE
    is not changed."""
    if recorded is None:
        return value
    if type(value) is dict:
        return {name: mapped(one, recorded, name) for name, one in value.items()}
    if type(value) is list:
        return [mapped(one, recorded, key) for one in value]
    if (type(value) is str and key in INSTANCE_MEMBERS and recorded["authority_uuid"] is not None
            and is_instance(value, None, recorded)):
        return recorded["authority_uuid"]
    if type(value) is str and (key in MEMBERS or key in RECORD_PLACES):
        return resolve(value, recorded)
    return value


def same_record(stored_text, text, recorded):
    """Whether STORED_TEXT (a journalled signature an earlier build may have written) and TEXT (this build's) are the
    same act: equal, or equal as JSON once each is read as this build names what it records (`mapped`; RECORDED:
    `earlier`) -- both, since this build's operands may carry a member of an earlier build's record verbatim (a
    Work's capture an earlier build recorded, inside a nomination)."""
    if stored_text == text or recorded is None:
        return stored_text == text
    try:
        return exact_json(mapped(json.loads(stored_text), recorded)) == exact_json(mapped(json.loads(text), recorded))
    except (TypeError, ValueError):
        return False


def differs(held, operands, recorded):
    """Whether a member of OPERANDS (this build's) is not the same member of HELD (a receipt an earlier build may have
    written), once both are read as this build names what they record (`mapped`; RECORDED: `earlier`), as JSON."""
    held, operands = mapped(held, recorded), mapped(operands, recorded)
    return any(exact_json(held.get(name)) != exact_json(one) for name, one in operands.items())


def journalled_request(store, request):
    """REQUEST (a queued owner request: settlement, Start, withdrawal, takeover) as the STORE object already journals it
    under its `request_id`, when the two differ only by the `instance` selector they name; else REQUEST. Rule B (Job
    0EI slice 6): a store belongs to one instance, so a request it holds is that instance's whatever place it named --
    the same act repeated after the instance moved replays instead of colliding."""
    row = store.operation_record(request["request_id"])
    try:
        held = json.loads(row["result"]) if row is not None else None
    except (TypeError, ValueError):
        return request
    return held if type(held) is dict and dict(held, instance=request["instance"]) == request else request


def same_signature(store, stored_text, text, authority_uuid=None):
    """THE replay comparison of every store (Job 0EI slice 6a, review K): a journalled signature STORED_TEXT and this
    build's TEXT for the STORE object are the same act when equal, else when equal once the stored one is read as an
    earlier build's record (`same_record` with `earlier_of`, looked up only then)."""
    return stored_text == text or same_record(stored_text, text, earlier_of(store, authority_uuid))


def _walk(value, change, parent=None):
    if type(value) is dict:
        return {key: (change(one) if type(one) is str and (
            key in MEMBERS or (key == "source" and parent in SOURCE_PARENTS)
            or (key == "storage" and parent in STORAGE_PARENTS)) else _walk(one, change, key))
            for key, one in value.items()}
    if type(value) is list:
        return [_walk(one, change, parent) for one in value]
    return value


def stored(document, root):
    """DOCUMENT as it is written under the instance directory ROOT: every classified place inside ROOT relative."""
    return _walk(document, lambda one: relative(root, one))


def loaded(document, root):
    """DOCUMENT as it is used by the instance served at ROOT: every classified relative place joined with ROOT."""
    return _walk(document, lambda one: joined(root, one))


def same(root, one, other, member):
    """Whether ONE and OTHER, two values of the instance-document MEMBER (`project_source`, `work_selection`, ...), name
    the same thing once each classified place inside the instance directory ROOT is read relative to it (`stored`): an
    Authority record names an instance's own source logically, a loaded document or an earlier build's record
    absolutely (rule B, Job 0EI slice 6). With no instance directory (ROOT None: a store outside an instance layout)
    the two are compared as they are."""
    if root is None:
        return one == other
    return stored({member: one}, root) == stored({member: other}, root)


def written_member(root, member, value):
    """VALUE of the instance-document MEMBER (`project_source`, `work_selection`, ...) as a record this build writes keeps
    it: every classified place inside the instance directory ROOT relative to it (`stored`); as given with no ROOT."""
    return value if root is None else stored({member: value}, root)[member]


def loaded_member(root, member, value):
    """VALUE of MEMBER as a record keeps it, as the instance served at ROOT uses it (`loaded`; a place an earlier build
    recorded absolutely is used as recorded)."""
    return value if root is None else loaded({member: value}, root)[member]


def at(place, document):
    """DOCUMENT as it is written at PLACE, a document directly inside its instance directory (`stored`)."""
    return stored(document, os.path.dirname(os.path.abspath(place)))


def load(place):
    """The instance document at PLACE (directly inside its instance directory), parsed and `loaded` with that
    directory. Raises what reading and parsing raise (OSError, ValueError)."""
    with open(place, "rb") as held:
        document = json.loads(held.read())
    return loaded(document, os.path.dirname(os.path.abspath(place)))
