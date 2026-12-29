"""THE INSTANCE DUMP FORMAT (Job 0DY S1; DESIGN DEP-3a; `v12/docs/INSTANCE-DUMP.md`).

The one place an instance dump is written and parsed. The exporter, the converter and the importer
(`instance export`, `instance convert`, `instance import`; Job 0DY S2-S4) build on it and never read a
dump's files themselves. This module knows the dump's FORMAT (`baton.v12.instance-dump/1`) and nothing
about any store's schema: a store part is every `sqlite_master` entry and every row with its rowid and
typed values, whatever the store is, so the exporter stays version-agnostic.

A dump is a NEW directory (mode 0700, files 0600) outside the instance: `MANIFEST.json` and one entry
per part under `parts/`:

- store part `NAME` (a SQLite database): the directory `parts/NAME/` holding `schema.sql`,
  `sqlite_sequence.jsonl` and one `<table>.jsonl` per table;
- document part `NAME` (JSON, JSON lines, text): the file `parts/NAME`, the source's bytes unchanged;
- tree part `NAME` (a directory tree): the deterministic archive `parts/NAME.tar`.

Integrity is the raw sha256 of every file, checked on every open; the manifest's `digest` covers its
`parts`. Refusals are `DumpRefusal`s naming the part; the command that reads or writes the dump attaches
its own exits (rerun the export, convert, ...), since only it knows them. `instance check-dump` (Job 0DY S4a,
`tools.dump_check`) reads a dump without comparing its digests (`Dump.read`), names every mismatch
(`Dump.integrity`), and with `--seal` rewrites them (`seal`) through the same digest functions the writer uses.
"""

import base64
import contextlib
import hashlib
import io
import itertools
import json
import os
import re
import shutil
import sqlite3
import stat
import tarfile

from baton_v12 import durable
from baton_v12.authority.schema import META_SCHEMA_VERSION, META_STORE_KIND
from baton_v12.contracts import canonical
from tools import build_stamp, command_errors, job_finish, source_identity

FORMAT = "baton.v12.instance-dump/1"
MANIFEST = "MANIFEST.json"
PARTS = "parts"
# DEP-3a owner R8 (Job 0DY S5 r2; Job 0GB r3): THE schema version of a part with no in-band stamp (a tree without a
# marker, an unstamped document, a store without a `meta` stamp). Never a release version, so the same content exports
# the same under every release and a dump of unchanged content is accepted by every release whose schemas match (R9);
# a part's owner that changes its format gives it its own stamp.
UNSTAMPED = "baton.v12.unstamped/1"
STORE, DOCUMENT, TREE = "store", "document", "tree"
KINDS = (STORE, DOCUMENT, TREE)
MANIFEST_MEMBERS = frozenset({"schema", "versions", "parts", "digest", "identity", "converted", "exporter"})
PART_MEMBERS = {DOCUMENT: frozenset({"name", "kind", "source", "version", "bytes", "sha256"})}
PART_MEMBERS[TREE] = PART_MEMBERS[DOCUMENT]
PART_MEMBERS[STORE] = PART_MEMBERS[DOCUMENT] | {"rows", "files"}
SCHEMA_FILE = "schema.sql"
SEQUENCE_FILE = "sqlite_sequence.jsonl"
SEQUENCE = "sqlite_sequence"
META_TABLE = "meta"
# The restoration order of `schema.sql`: tables, then indexes, then triggers, then views, each kind by name.
SCHEMA_ORDER = ("table", "index", "trigger", "view")
# Typed row values: SQLite's five storage classes, each with its exact JSON spelling.
INTEGER, REAL, TEXT, BLOB, NULL = "integer", "real", "text", "blob", "null"
TYPES = (INTEGER, REAL, TEXT, BLOB, NULL)
# The exact nanosecond modification time of a tree member (the ustar field holds whole seconds only).
MTIME_NS = "BATON.mtime_ns"
_PART_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+@=-]*(/[A-Za-z0-9_][A-Za-z0-9_.+@=-]*)*")
_TABLE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_STAT = re.compile(r"sqlite_stat[1-4]")
_ROWID_NAMES = ("rowid", "_rowid_", "oid")
# `-- <type> <name as a JSON string>`: any identifier, spaces and quotes included, reads back exactly.
_HEADER = re.compile(r"-- (table|index|trigger|view) (\".*\")")
_BATCH = 500
# `DumpWriter.finish`'s default exporter: this build's own stamp (a converter passes its input's, null included).
BUILD = object()


class DumpRefusal(command_errors.CommandRefusal):
    """A dump that cannot be written or read as this format. `part` names the part (None: the whole dump); a
    refusal about one record names it (`record`: its file, line and rowid) and, where one field is at fault, that
    `field`, so the dump check reports it where it is (`tools.dump_check`)."""

    def __init__(self, message, part=None, record=None, field=None):
        super().__init__(message)
        self.part, self.record, self.field = part, record, field


def _refuse(message, part=None, record=None, field=None):
    raise DumpRefusal(("part " + part + ": " if part else "") + message, part, record, field)


def _digest(value):
    """The hex sha256 of `value`'s canonical JSON (`contracts.canonical`): a store part's digest of its `files`."""
    return canonical.digest(value).removeprefix("sha256:")


def parts_digest(parts):
    """The manifest's `digest`: the sha256 (hex) of the canonical JSON of the `parts` array (DEP-3a). The array is
    joined here from each part's canonical text, exactly as `contracts.canonical` writes an array, so the canonical
    form's member bound limits one part, never how many parts a dump holds."""
    return hashlib.sha256(("[" + ",".join(canonical.canonical_text(part) for part in parts) + "]").encode("utf-8")).hexdigest()


def check_part_name(name):
    """A part name: a normalized relative path (`db/authority.sqlite3`, `config/pool.json`), never `..` or absolute."""
    if type(name) is not str or not _PART_NAME.fullmatch(name) or any(one in (".", "..") for one in name.split("/")):
        _refuse("the part name " + repr(name) + " is not a normalized relative path")
    return name


def entry_of(part):
    """The part's place in the dump, relative to it: one rule for every reader and the writer."""
    suffix = {STORE: "", DOCUMENT: "", TREE: ".tar"}[part["kind"]]
    return PARTS + "/" + part["name"] + suffix


def files_of(part):
    """[(dump-relative file, {bytes, sha256})] of every file the manifest names for `part`: one rule for the reader's
    verification and for copying a part."""
    if part["kind"] == STORE:
        return [(entry_of(part) + "/" + file, one) for file, one in sorted(part["files"].items())]
    return [(entry_of(part), part)]


def _copied(path):
    """The fill copying the file at `path` (no link followed) byte for byte."""
    def fill(out):
        with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as held:
            shutil.copyfileobj(held, out)
    return fill


def _overlapping(parts):
    """The (part, part) pairs among `parts` whose names, or whose dump entries, are equal or lie one inside the
    other (`repo` and `repo/data`; a tree `repo` and a document `repo.tar`): every pair, never only adjacent names."""
    places = {}
    for part in parts:
        for space, place in (("name", part["name"]), ("entry", entry_of(part))):
            places.setdefault((space, place), []).append(part)
    found = []
    for part in parts:
        for space, place in (("name", part["name"]), ("entry", entry_of(part))):
            components = place.split("/")
            for at in range(1, len(components) + 1):
                found += [(other["name"], part["name"]) for other in places.get((space, "/".join(components[:at])), ())
                          if other is not part]
    return found


# -- versions -------------------------------------------------------------------------------------------------


def store_version(connection):
    """A store's own `meta` stamp, `<store_kind>/<schema_version>`, or None when it has none. Read generically:
    every Baton store keeps `meta(key, value)` with these two keys; no schema constant is consulted."""
    try:
        rows = dict(connection.execute("SELECT key, value FROM " + META_TABLE + " WHERE key IN (?, ?)",
                                       (META_STORE_KIND, META_SCHEMA_VERSION)).fetchall())
    except sqlite3.DatabaseError:
        return None
    kind, version = rows.get(META_STORE_KIND), rows.get(META_SCHEMA_VERSION)
    return kind + "/" + version if type(kind) is str and type(version) is str and kind and version else None


def document_version(data, name):
    """A document's in-band version: a JSON object's `schema` member, or the `schema` every line of a JSON-lines
    journal agrees on; None when it has none (text, or no stamp) and when its lines disagree: a journal that spans
    versions keeps each line's own (DEP-3a first rule, Job 0FE: never a refusal), so the part is at `UNSTAMPED`."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    try:
        whole = json.loads(text)
    except ValueError:
        whole = None
    else:
        return whole.get("schema") if type(whole) is dict and type(whole.get("schema")) is str else None
    lines = [line for line in text.split("\n") if line.strip()]
    stamps = set()
    for line in lines:
        try:
            one = json.loads(line)
        except ValueError:
            return None
        stamps.add(one.get("schema") if type(one) is dict and type(one.get("schema")) is str else None)
    return stamps.pop() if len(stamps) == 1 else None


# -- typed row encoding -----------------------------------------------------------------------------------------


def _text(value):
    """A name or SQL read while the connection returns text as bytes."""
    return value.decode("utf-8") if type(value) is bytes else value


def _quoted(name):
    return '"' + name.replace('"', '""') + '"'


def encode_value(kind, value):
    """One SQLite value as `[type, value]`: integers and text as JSON, reals by `float.hex` (exact, infinities
    and signed zero included), blobs in base64, null as null."""
    if kind == INTEGER:
        return [INTEGER, value]
    if kind == REAL:
        return [REAL, float(value).hex()]
    if kind == TEXT:
        return [TEXT, value.decode("utf-8")]
    if kind == BLOB:
        return [BLOB, base64.b64encode(value).decode("ascii")]
    return [NULL, None]


def decode_value(encoded, where):
    """The SQLite value of one `[type, value]`, exactly; anything else refuses."""
    if type(encoded) is not list or len(encoded) != 2 or encoded[0] not in TYPES:
        raise ValueError(where + " is not a typed value [" + ", ".join(TYPES) + ", value]")
    kind, value = encoded
    if kind == INTEGER and type(value) is int:
        return value
    if kind == REAL and type(value) is str:
        return float.fromhex(value)
    if kind == TEXT and type(value) is str:
        return value
    if kind == BLOB and type(value) is str:
        return base64.b64decode(value, validate=True)
    if kind == NULL and value is None:
        return None
    raise ValueError(where + " does not hold a " + kind + " value")


_AUTOINCREMENT = re.compile(r"\bAUTOINCREMENT\b", re.IGNORECASE)


def sequence_faults(lines, entries):
    """(line number, field or None, what is wrong) of every `sqlite_sequence.jsonl` row a restore refuses: each is
    {name, seq} of a text and an integer naming an AUTOINCREMENT table of `entries` (`schema.sql`), the only tables
    SQLite counts. THE one rule: `restore_store` applies it, so the dump check (`tools.dump_check`), which restores
    each store, applies it too."""
    counted = {entry for kind, entry, sql in entries if kind == "table" and _AUTOINCREMENT.search(sql)}
    for at, row in lines:
        if type(row) is not dict or set(row) != {"name", "seq"}:
            yield at, None, "is not {name, seq}"
        elif type(row["name"]) is not str or type(row["seq"]) is not int:
            yield at, "name" if type(row["name"]) is not str else "seq", "is not {name, seq} of a text and an integer"
        elif row["name"] not in counted:
            yield at, "name", "names " + repr(row["name"]) + ", which is no AUTOINCREMENT table of schema.sql"


def _line(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")


def _schema_entries(connection, name):
    """The store's restorable `sqlite_master` entries [(type, name, sql)] in restoration order. SQLite's own objects
    are no entries: autoindexes (no SQL), `sqlite_sequence` (restored by its rows) and `sqlite_stat*` (derived);
    any other `sqlite_` object, a virtual or WITHOUT ROWID table, or an entry without SQL refuses, naming it."""
    entries = []
    for kind, entry, sql in connection.execute("SELECT type, name, sql FROM sqlite_master"):
        kind, entry, sql = _text(kind), _text(entry), _text(sql)
        lowered = entry.lower()
        if lowered.startswith("sqlite_"):
            if (kind == "index" and lowered.startswith("sqlite_autoindex_") and sql is None) \
                    or (kind == "table" and (lowered == SEQUENCE or _STAT.fullmatch(lowered))):
                continue
            _refuse("the store holds the SQLite object " + kind + " " + repr(entry) + ", which this format does not "
                    "carry; nothing was dumped", name)
        if kind not in SCHEMA_ORDER or sql is None:
            _refuse("the schema entry " + kind + " " + repr(entry) + " has no SQL to replay; nothing was dumped", name)
        entries.append((kind, entry, sql))
    # PRAGMA table_list: (schema, name, type, ncol, wr, strict).
    shapes = {_text(one[1]): (_text(one[2]), one[4]) for one in connection.execute("PRAGMA table_list") if _text(one[0]) == "main"}
    for kind, entry, sql in entries:
        if kind == "table":
            if not _TABLE_NAME.fullmatch(entry):
                _refuse("the table name " + repr(entry) + " is not a plain identifier; nothing was dumped", name)
            shape = shapes.get(entry)
            if shape is None or shape[0] != "table" or shape[1]:
                _refuse("the table " + entry + " is a virtual or WITHOUT ROWID table, which has no rowid to carry; "
                        "nothing was dumped", name)
    return sorted(entries, key=lambda one: (SCHEMA_ORDER.index(one[0]), one[1]))


def _columns(connection, table, name):
    """(rowid spelling, stored column names in order) of `table`; generated columns are derived and not carried."""
    columns, every = [], set()
    for row in connection.execute("PRAGMA table_xinfo(" + _quoted(table) + ")"):
        column, hidden = _text(row[1]), row[6]
        every.add(column.lower())
        if hidden == 0:
            columns.append(column)
        elif hidden not in (2, 3):
            _refuse("the table " + table + " has a hidden column " + repr(column) + "; nothing was dumped", name)
    # A generated column named rowid shadows the rowid as much as a stored one does.
    rowid = next((one for one in _ROWID_NAMES if one not in every), None)
    if rowid is None:
        _refuse("the table " + table + " names columns rowid, _rowid_ and oid, so its rowid cannot be read", name)
    return rowid, columns


def _store_files(connection, name):
    """[(file, fill)] of a store part and its row counts: `schema.sql`, then the tables' rows, then
    `sqlite_sequence`. Values are read by `typeof`, so text and blob never meet as one Python type."""
    for pragma in ("user_version", "application_id"):
        if connection.execute("PRAGMA " + pragma).fetchone()[0] != 0:
            _refuse("the store sets PRAGMA " + pragma + ", which this format does not carry; nothing was dumped", name)
    entries = _schema_entries(connection, name)
    schema = "".join("-- " + kind + " " + json.dumps(entry) + "\n" + sql + ";\n\n" for kind, entry, sql in entries).encode("utf-8")
    files, rows = [(SCHEMA_FILE, schema)], {}
    for table in [entry for kind, entry, _ in entries if kind == "table"]:
        rowid, columns = _columns(connection, table, name)
        select = "SELECT " + _quoted(rowid) + "".join(", typeof(" + _quoted(c) + "), " + _quoted(c) for c in columns) \
                 + " FROM " + _quoted(table) + " ORDER BY " + _quoted(rowid)
        count = connection.execute("SELECT count(*) FROM " + _quoted(table)).fetchone()[0]
        rows[table] = count

        def fill(out, select=select, columns=columns, table=table):
            for row in connection.execute(select):
                try:
                    values = {column: encode_value(_text(row[1 + 2 * at]), row[2 + 2 * at]) for at, column in enumerate(columns)}
                except UnicodeDecodeError:
                    _refuse("the table " + table + " row " + str(row[0]) + " holds text that is not UTF-8; nothing was "
                            "dumped", name)
                out.write(_line({"rowid": row[0], "values": values}))
        files.append((table + ".jsonl", fill))
    sequence = b""
    if any(_text(entry).lower() == SEQUENCE for (entry,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")):
        for table, seq in connection.execute("SELECT name, seq FROM " + SEQUENCE + " ORDER BY name"):
            sequence += _line({"name": _text(table), "seq": seq})
    files.append((SEQUENCE_FILE, sequence))
    return files, rows


# -- deterministic tree archive ---------------------------------------------------------------------------------


def _walk(root, name, exclude=frozenset(), emptied=frozenset()):
    """(path, archive name) of every member of the tree at `root`, root first ("."), names sorted within each
    directory and every directory before its entries; an explicit stack, so depth is no recursion limit. A member
    whose archive name is in `exclude` is left out with everything below it (Job 0DY S2: a credential leaf); one in
    `emptied` is kept without anything below it (Job 0FE: a credential slot directory, carried empty)."""
    pending = [(root, ".")]
    while pending:
        path, arcname = pending.pop()
        if arcname in exclude:
            continue
        yield path, arcname
        if arcname not in emptied and stat.S_ISDIR(os.lstat(path).st_mode):
            try:
                children = sorted(os.listdir(path), reverse=True)
            except OSError as failure:
                _refuse("the directory " + path + " cannot be read (" + (failure.strerror or str(failure)) + ")", name)
            pending.extend((os.path.join(path, one), one if arcname == "." else arcname + "/" + one) for one in children)


_HEADER_FIELDS = ("mtime", "uname", "gname")     # beside the exact time, which `exported_header` reads


def exported_header(member, nanoseconds):
    """`member`'s header as the exporter writes it: its exact modification time `nanoseconds` in a pax header and
    the whole seconds of it, no owner names. The one normalization, the export's and the round trip's."""
    member.mtime, member.uname, member.gname = max(nanoseconds // 10 ** 9, 0), "", ""
    member.pax_headers = {MTIME_NS: str(nanoseconds)}
    return member


def line_difference(file, before, ours, theirs):
    """(rowid or None, field) of the first line where a store file differs from its re-export: `ours` the dumped
    line (None past its end), `theirs` the re-exported one, `before` the dumped lines up to it. A row line names
    its rowid and the columns whose value or place differs; `schema.sql` names the entry the line is in; a line
    whose columns agree names the line's members ("rowid, values")."""
    if file == SCHEMA_FILE:
        headers = [_HEADER.fullmatch(one.decode("utf-8", "replace")) for one in before]
        entry = next((" ".join(found.groups()) for found in reversed(headers) if found), None)
        return None, entry or "the file"
    mine, again = (_json_or_none(one) for one in (ours, theirs))
    if mine is None or again is None:
        return None, "the line"
    rowid = mine.get("rowid", again.get("rowid"))
    rowid = rowid if type(rowid) is int else None
    held, wanted = mine.get("values", mine), again.get("values", again)
    if type(held) is not dict or type(wanted) is not dict:
        return rowid, "values"
    places = {one: at for at, one in enumerate(wanted)}
    fields = [one for at, one in enumerate(held) if one not in wanted or wanted[one] != held[one] or places[one] != at]
    fields += [one for one in wanted if one not in held]
    return rowid, ", ".join(fields) or ", ".join(mine)


def _json_or_none(line):
    try:
        found = json.loads(line) if line is not None else None
    except ValueError:
        return None
    return found if type(found) is dict else None


def _archive(root, name, exclude=frozenset(), emptied=frozenset()):
    """The fill of a deterministic PAX archive of `root`: names sorted, mode, size, numeric owners and the exact
    nanosecond modification time kept, no owner names, hard links as links; any other file type refuses. Members
    named in `exclude` (and what lies below them) are not archived; those named in `emptied` are, without anything
    below them."""
    def fill(out):
        with tarfile.open(fileobj=out, mode="w", format=tarfile.PAX_FORMAT) as archive:
            for path, arcname in _walk(root, name, exclude, emptied):
                member = archive.gettarinfo(path, arcname)
                if member is None or not (member.isreg() or member.isdir() or member.issym() or member.islnk()):
                    _refuse("the tree holds " + path + ", which is neither a file, a directory nor a link; nothing "
                            "was dumped", name)
                exported_header(member, os.lstat(path).st_mtime_ns)
                if member.isreg():
                    with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as source:
                        archive.addfile(member, source)
                else:
                    archive.addfile(member)
    return fill


# -- writing ------------------------------------------------------------------------------------------------------


class DumpWriter:
    """A NEW dump directory being written. `create` claims it under `job_finish.open_new_output`'s custody (a new
    name in a writable directory outside `outside`); parts are added, then `finish` writes the manifest LAST, so a
    dump without `MANIFEST.json` is unfinished. Leaving the `with` block by an exception, or `discard`, removes
    the directory: nothing is kept."""

    def __init__(self, parent, name, held):
        self.path = os.path.join(held, name)
        os.mkdir(name, 0o700, dir_fd=parent)
        self._root = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        os.fchmod(self._root, 0o700)
        self._parts = []

    @classmethod
    def create(cls, path, *, outside, again, flag="--output"):
        """The writer of a new dump at `path`; `again` is the caller's command to rerun with FILE filled in."""
        parent, held = job_finish.open_new_output(path, flag, outside, again, "the dump")
        try:
            return cls(parent, os.path.basename(path), held)
        finally:
            os.close(parent)

    def __enter__(self):
        return self

    def __exit__(self, kind, value, trace):
        if kind is not None:
            self.discard()
        elif self._root is not None:
            os.close(self._root)
            self._root = None

    def discard(self):
        """Remove the unfinished (or finished) dump this writer made."""
        if self._root is not None:
            os.close(self._root)
            self._root = None
        shutil.rmtree(self.path, ignore_errors=True)

    def _directory(self, relative):
        """An fd of the dump's directory `relative` (made 0700 when new); the caller closes it."""
        fd = os.dup(self._root)
        for one in [part for part in relative.split("/") if part]:
            try:
                os.mkdir(one, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
            child = os.open(one, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd

    def _file(self, relative, fill):
        """Create the dump file `relative` new (`job_finish._write_new`: O_EXCL, no link followed, 0600), fill it
        (bytes, or a function given the open file) and return (byte count, sha256) read back from the file."""
        directory, name = os.path.split(relative)
        fd = self._directory(directory)
        try:
            job_finish._write_new(fd, name, fill if type(fill) is bytes else b"")
            if type(fill) is not bytes:
                with open(os.open(name, os.O_WRONLY | os.O_NOFOLLOW, dir_fd=fd), "wb") as out:
                    fill(out)
            return _measured(name, fd)
        finally:
            os.close(fd)

    def _admit(self, name, kind, source, version):
        """The new part's fixed members, refused before anything is written for it."""
        check_part_name(name)
        if _overlapping(self._parts + [{"name": name, "kind": kind}]):
            _refuse("the dump already holds a part at or around this name", name)
        if type(version) is not str or not version:
            _refuse("no version: nothing is dumped without one (a part with no in-band stamp is at " + UNSTAMPED + ")", name)
        if type(source) is not str or not source:
            _refuse("no source place", name)
        return {"name": name, "kind": kind, "source": source, "version": version}

    def add_store(self, name, connection, *, source, fallback=None):
        """Dump the open SQLite `connection` as the store part `name`. Its version is the store's `meta` stamp
        (`store_version`), else `fallback`. The connection is only read; while it is, text comes back as bytes, so
        text that is not UTF-8 refuses instead of failing in the driver."""
        part = self._admit(name, STORE, source, store_version(connection) or fallback)
        factory, connection.text_factory = connection.text_factory, bytes
        try:
            files, rows = _store_files(connection, name)
            written = {}
            for file, fill in files:
                size, sha = self._file(entry_of(part) + "/" + file, fill)
                written[file] = {"bytes": size, "sha256": sha}
        finally:
            connection.text_factory = factory
        _store_digests(part, rows, written)
        self._parts.append(part)
        return part

    def add_document(self, name, path, *, source, version):
        """Copy the file at `path` (no link followed) unchanged as the document part `name`."""
        return self.add_bytes(name, _copied(path), source=source, version=version)

    def add_bytes(self, name, data, *, source, version):
        """Write DATA (bytes, or a function given the open file) as the document part `name`: a file copied
        (`add_document`), or a part its owner derives (Job 0DY S4b: `instance.logical_identity`)."""
        part = self._admit(name, DOCUMENT, source, version)
        part["bytes"], part["sha256"] = self._file(entry_of(part), data)
        self._parts.append(part)
        return part

    def add_tree(self, name, root, *, source, version, exclude=frozenset(), emptied=frozenset()):
        """Archive the directory tree at `root` (itself no link) deterministically as the tree part `name`, leaving
        out each member whose archive name (relative to `root`, `/`-separated) is in `exclude` (Job 0DY S2: what the
        exporter never carries, such as a provider home's credential leaf), and everything below each directory in
        `emptied` (Job 0FE: an attempt's credential slot, whose directory its prepared roots name)."""
        part = self._admit(name, TREE, source, version)
        if not stat.S_ISDIR(os.lstat(root).st_mode):
            _refuse(str(root) + " is not a directory", name)
        part["bytes"], part["sha256"] = self._file(entry_of(part), _archive(root, name, frozenset(exclude),
                                                                            frozenset(emptied)))
        self._parts.append(part)
        return part

    def copy_part(self, dump, name, *, source=None):
        """Copy the part `name` of the opened `dump` unchanged (its record and every file byte for byte): what a
        converter step leaves alone; SOURCE, when given, is the place it names instead of the one recorded. Each file
        copied is checked against the source manifest's sha256 again, so a dump changed after it was opened refuses,
        naming the part."""
        held = dump.part(name)
        part = self._admit(name, held["kind"], held["source"] if source is None else source, held["version"])
        for relative, one in files_of(held):
            if self._file(relative, _copied(os.path.join(dump.path, relative))) != (one["bytes"], one["sha256"]):
                _refuse("its file " + relative + " changed since the dump was opened; nothing was kept", name)
        part.update({key: held[key] for key in held if key not in part})
        self._parts.append(part)
        return part

    def finish(self, *, identity, converted=(), exporter=BUILD):
        """Write `MANIFEST.json` last and return the manifest. `exporter` defaults (`BUILD`) to this build's VERSION
        (`build_stamp.stamped`: a frozen build's embedded stamp, else the VERSION file; never consulted for
        compatibility); a converter passes its input's stamp through, null included."""
        if type(identity) is not dict or any(type(key) is not str for key in identity):
            _refuse("the identity is not an object of named fields")
        manifest = _manifest(self._parts, identity, converted,
                             (build_stamp.stamped(observe=False) or {}).get("version") if exporter is BUILD else exporter)
        self._file(MANIFEST, _manifest_bytes(manifest))
        return manifest


# -- the integrity digests: ONE writer, for a new dump and for `seal` ---------------------------------------------


def _measured(name, directory_fd=None):
    """(byte count, sha256) of the dump file `name` (relative to `directory_fd`, or a path), no link followed."""
    reading = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd)
    try:
        return os.fstat(reading).st_size, source_identity.digest_file(reading)
    finally:
        os.close(reading)


def _store_digests(part, rows, files):
    """Set a store part's integrity members from its row counts and its files' {bytes, sha256}."""
    part.update(rows=rows, files=files, bytes=sum(one["bytes"] for one in files.values()), sha256=_digest(files))


def _manifest(parts, identity, converted, exporter):
    """The manifest of `parts`: name order, `versions` and `digest` derived from them; checked whole."""
    parts = sorted(parts, key=lambda one: one["name"])
    manifest = {"schema": FORMAT, "versions": {one["name"]: one["version"] for one in parts}, "parts": parts,
                "digest": parts_digest(parts), "identity": identity, "converted": list(converted), "exporter": exporter}
    _check_manifest(manifest)
    return manifest


def _manifest_bytes(manifest):
    return (json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def sealed_files(path, part):
    """{dump-relative file: table or None} of every file `seal` would name for the part record `part` of the dump at
    `path`: a store part's `schema.sql`, `sqlite_sequence.jsonl` and one `<table>.jsonl` per table its `schema.sql` now
    creates; else the part's one entry. ONE rule for `seal` and for which mismatches a seal can answer
    (`Dump.integrity`). A `schema.sql` that cannot be read refuses."""
    entry = entry_of(part)
    if part["kind"] != STORE:
        return {entry: None}
    tables = [one for kind, one, _ in _parse_schema(os.path.join(path, entry, SCHEMA_FILE), part["name"]) if kind == "table"]
    return {entry + "/" + file: table for file, table in [(SCHEMA_FILE, None), (SEQUENCE_FILE, None)]
            + [(table + ".jsonl", table) for table in tables]}


def seal(path):
    """Write the integrity digests of the dump at `path` as its files now are (DEP-3a R10: `instance check-dump DIR
    --seal`, after its every other check passed): each file's byte count and sha256 (`sealed_files`), each store part's
    tables and row counts as its `schema.sql` and table files now hold them, and the manifest's `versions` and
    `digest`, through the writer's own functions. Every other manifest member is kept. The manifest is replaced
    atomically; nothing else is written. Answers the new manifest."""
    dump = Dump.read(path)
    parts = []
    for held in dump.manifest["parts"]:
        part = {key: value for key, value in held.items() if key not in ("bytes", "sha256", "rows", "files")}
        named = sealed_files(path, held)
        if held["kind"] == STORE:
            files, rows = {}, {}
            for relative, table in named.items():
                size, sha = _measured(os.path.join(path, relative))
                files[os.path.basename(relative)] = {"bytes": size, "sha256": sha}
                if table is not None:
                    rows[table] = sum(1 for _ in _iter_lines(os.path.join(path, relative), held["name"], table + ".jsonl"))
            _store_digests(part, rows, files)
        else:
            part["bytes"], part["sha256"] = _measured(os.path.join(path, *named))
        parts.append(part)
    held = dump.manifest
    manifest = _manifest(parts, held["identity"], held["converted"], held["exporter"])
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        durable.replace(MANIFEST, _manifest_bytes(manifest), mode=0o600, directory=fd, exact_mode=0o600)
    finally:
        os.close(fd)
    return manifest


# -- reading ------------------------------------------------------------------------------------------------------


def _no_duplicates(pairs):
    return canonical.unique_members(pairs, ValueError)


def _check_members(value, members, what, part=None):
    if type(value) is not dict:
        _refuse(what + " is not an object", part)
    unknown, missing = sorted(set(value) - members), sorted(members - set(value))
    if unknown:
        _refuse(what + " has the unknown member(s) " + ", ".join(unknown) + "; this format accepts only "
                + ", ".join(sorted(members)), part)
    if missing:
        _refuse(what + " lacks the member(s) " + ", ".join(missing), part)


def _check_manifest(manifest):
    """Every rule of the manifest (not the files): its structure, then its digests over its parts."""
    _check_structure(manifest)
    for part, _field, said in manifest_mismatches(manifest):
        _refuse(said, part)


def manifest_mismatches(manifest):
    """[(part name or None, manifest member, said)] of the manifest's integrity members that do not cover what they
    digest: a store part's `bytes` and `sha256` over its files, `versions` over the parts, `digest` over `parts`."""
    found = []
    for part in manifest["parts"]:
        if part["kind"] == STORE:
            if part["bytes"] != sum(one["bytes"] for one in part["files"].values()):
                found.append((part["name"], "bytes", "the part's bytes does not cover its files"))
            if part["sha256"] != _digest(part["files"]):
                found.append((part["name"], "sha256", "the part's sha256 does not cover its files"))
    if manifest["versions"] != {part["name"]: part["version"] for part in manifest["parts"]}:
        found.append((None, "versions", "the manifest's versions map is not each part's version"))
    if manifest["digest"] != parts_digest(manifest["parts"]):
        found.append((None, "digest", "the manifest's digest does not match its parts: the manifest was changed"))
    return found


def _check_structure(manifest):
    """Every structural rule of the manifest: closed members, part shapes and order; not its digests."""
    _check_members(manifest, MANIFEST_MEMBERS, "the manifest")
    if manifest["schema"] != FORMAT:
        _refuse("the manifest's schema is " + repr(manifest["schema"]) + ", not " + FORMAT)
    if type(manifest["parts"]) is not list:
        _refuse("the manifest's parts is not a list")
    for part in manifest["parts"]:
        kind = part.get("kind") if type(part) is dict else None
        if kind not in KINDS:
            _refuse("a part's kind is " + repr(kind) + ", not one of " + ", ".join(KINDS))
        name = check_part_name(part.get("name"))
        _check_members(part, PART_MEMBERS[kind], "the part", name)
        if any(type(part[key]) is not str or not part[key] for key in ("source", "version", "sha256")) \
                or type(part["bytes"]) is not int or part["bytes"] < 0:
            _refuse("the part's source, version, bytes or sha256 is malformed", name)
        if kind == STORE:
            if type(part["rows"]) is not dict or any(not _TABLE_NAME.fullmatch(t) or type(n) is not int or n < 0
                                                     for t, n in part["rows"].items()):
                _refuse("the part's rows is not a map of table names to counts", name)
            expected = {SCHEMA_FILE, SEQUENCE_FILE} | {table + ".jsonl" for table in part["rows"]}
            if type(part["files"]) is not dict or set(part["files"]) != expected:
                _refuse("the part's files are not exactly " + ", ".join(sorted(expected)), name)
            for file, held in part["files"].items():
                _check_members(held, frozenset({"bytes", "sha256"}), "the file " + file, name)
                if type(held["bytes"]) is not int or type(held["sha256"]) is not str:
                    _refuse("the file " + file + "'s bytes or sha256 is malformed", name)
    names = [part["name"] for part in manifest["parts"]]
    if names != sorted(names) or _overlapping(manifest["parts"]):
        _refuse("the manifest's parts are not in name order, or two overlap: " + ", ".join(names))
    if type(manifest["versions"]) is not dict or type(manifest["digest"]) is not str:
        _refuse("the manifest's versions or digest is malformed")
    if type(manifest["identity"]) is not dict or type(manifest["converted"]) is not list \
            or any(type(one) is not str for one in manifest["converted"]) \
            or not (manifest["exporter"] is None or type(manifest["exporter"]) is str):
        _refuse("the manifest's identity, converted or exporter is malformed")


class Dump:
    """A dump directory, opened and verified whole: the manifest by its closed format, every file by its byte
    count and sha256 (a changed byte refuses, naming its part), and no file the manifest does not name."""

    def __init__(self, path, manifest):
        self.path, self.manifest = path, manifest
        self.parts = {part["name"]: part for part in manifest["parts"]}

    @property
    def versions(self):
        return dict(self.manifest["versions"])

    @property
    def identity(self):
        return dict(self.manifest["identity"])

    @property
    def converted(self):
        return list(self.manifest["converted"])

    @classmethod
    def open(cls, path):
        """The dump at `path`, its manifest and every file verified; the first mismatch refuses, naming its part."""
        dump = cls.read(path)
        for part, _file, _field, said, _sealable in dump.integrity():
            _refuse(said, part)
        return dump

    @classmethod
    def read(cls, path):
        """The dump at `path` with its manifest's STRUCTURE checked and no digest compared (`instance check-dump`,
        which names every mismatch (`integrity`), and `seal`, which rewrites them)."""
        if not os.path.isdir(path) or os.path.islink(path):
            _refuse(str(path) + " is not a dump directory")
        try:
            with open(os.open(os.path.join(path, MANIFEST), os.O_RDONLY | os.O_NOFOLLOW), "rb") as held:
                manifest = json.loads(held.read().decode("utf-8"), object_pairs_hook=_no_duplicates)
        except FileNotFoundError:
            _refuse(str(path) + " has no " + MANIFEST + ": it is not a dump, or its writing never finished")
        except (OSError, ValueError) as failure:
            _refuse(str(path) + "'s " + MANIFEST + " cannot be read as JSON (" + str(failure) + ")")
        _check_structure(manifest)
        return cls(path, manifest)

    def _expected(self):
        """{dump-relative file: (part name, bytes, sha256)} of every file the manifest names."""
        return {relative: (part["name"], one["bytes"], one["sha256"])
                for part in self.manifest["parts"] for relative, one in files_of(part)}

    def integrity(self):
        """[(part name or None, dump-relative file or None, field, said, sealable)] of EVERY integrity mismatch, in
        order (`field` the manifest member that disagrees, or the file's `type`):
        the manifest's own digests (`manifest_mismatches`), a file the manifest does not name, and each named file
        that is missing or whose byte count or sha256 differs. `sealable` is whether `seal` answers it: a digest, or a
        row count, over the files `sealed_files` names. A file no seal would name, one it would name that is absent,
        anything but a regular file, or a store part whose `schema.sql` cannot be read is not sealable."""
        found = [(part, None, field, said, True) for part, field, said in manifest_mismatches(self.manifest)]
        sealing, unreadable = {}, set()
        for part in self.manifest["parts"]:
            try:
                sealing.update({relative: part["name"] for relative in sealed_files(self.path, part)})
            except (DumpRefusal, OSError):
                unreadable.add(part["name"])
        expected, present = self._expected(), set()
        for directory, subdirectories, names in os.walk(self.path):
            subdirectories.sort()
            for one in sorted(subdirectories) + sorted(names):
                place = os.path.join(directory, one)
                relative = os.path.relpath(place, self.path)
                mode = os.lstat(place).st_mode
                if stat.S_ISDIR(mode) and one in subdirectories:
                    continue
                if not stat.S_ISREG(mode):
                    found.append((sealing.get(relative), relative, "type", "the dump holds " + relative + ", which is not a "
                                  "regular file", False))
                elif relative not in expected and relative != MANIFEST:
                    found.append((sealing.get(relative), relative, "files", "the dump holds " + relative + ", which its manifest "
                                  "does not name", relative in sealing))
                present.add(relative)
        for relative, part in sorted(sealing.items()):
            if relative not in present:
                found.append((part, relative, "files", "its file " + relative + " is missing from the dump", False))
        for relative, (part, size, sha) in sorted(expected.items()):
            if relative not in present:
                if relative in sealing:
                    continue
                found.append((part, relative, "files", "its file " + relative + " is missing from the dump",
                              part not in unreadable))
                continue
            place = os.path.join(self.path, relative)
            if part not in unreadable and relative not in sealing:
                found.append((part, relative, "files", "its file " + relative + " is one the part's schema.sql does not name",
                              False))
            elif stat.S_ISREG(os.lstat(place).st_mode) and _measured(place) != (size, sha):
                fields = [field for field, held, said in zip(("bytes", "sha256"), _measured(place), (size, sha)) if held != said]
                found.append((part, relative, ", ".join(fields), "its file " + relative + " does not match the manifest's "
                              + " and ".join(fields) + ": the dump was changed or is damaged", part not in unreadable))
        for part in self.manifest["parts"]:
            if part["kind"] == STORE and part["name"] not in unreadable:
                for relative, table in sealed_files(self.path, part).items():
                    if table is not None and relative in present and stat.S_ISREG(
                            os.lstat(os.path.join(self.path, relative)).st_mode) and part["rows"].get(table) != sum(
                            1 for _ in _lines(os.path.join(self.path, relative))):
                        found.append((part["name"], relative, "rows", "the manifest's row count of " + table + " is not its "
                                      "file's line count", True))
        return found

    def entries(self, name):
        """[(type, name, sql)] of the store part `name`'s `schema.sql`, in restoration order (`_parse_schema`)."""
        return _parse_schema(os.path.join(self._place(name, STORE), SCHEMA_FILE), name)

    def table_lines(self, name, table):
        """(line number, row, or a `ValueError` when the line is no JSON) of the store part `name`'s
        `<table>.jsonl`, as written; empty when the file is absent."""
        path = os.path.join(self._place(name, STORE), table + ".jsonl")
        return _lines(path) if os.path.isfile(path) and not os.path.islink(path) else iter(())

    def tree_members(self, name):
        """{member name: its tar type (`tarfile.DIRTYPE`, ...)} of the tree part `name`'s archive ("." is its root),
        checked as `restore_tree` checks them."""
        with self._archive(name) as archive:
            members = archive.getmembers()
        _check_members_of_tree(members, name)
        return {member.name: member.type for member in members}

    def part(self, name):
        if name not in self.parts:
            _refuse("the dump has no such part", name)
        return self.parts[name]

    def _place(self, name, kind):
        part = self.part(name)
        if part["kind"] != kind:
            _refuse("it is a " + part["kind"] + " part, not a " + kind + " part", name)
        return os.path.join(self.path, entry_of(part))

    @contextlib.contextmanager
    def _archive(self, name):
        """The tree part `name`'s archive, opened without following a link (a link is refused)."""
        place = self._place(name, TREE)
        try:
            descriptor = os.open(place, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError as failure:
            _refuse("its archive cannot be opened as a regular file (" + (failure.strerror or str(failure)) + ")", name)
        with open(descriptor, "rb") as held, \
                tarfile.open(fileobj=held, mode="r:") as archive:
            yield archive

    def read_document(self, name):
        """The document part's bytes, as dumped."""
        with open(os.open(self._place(name, DOCUMENT), os.O_RDONLY | os.O_NOFOLLOW), "rb") as held:
            return held.read()

    def meta_value(self, name, key):
        """The value of the store part NAME's `meta` row KEY, or None: read from its rows file, nothing restored (a
        checked dump's rows are well formed)."""
        path = os.path.join(self._place(name, STORE), META_TABLE + ".jsonl")
        for _, row in (_lines(path) if os.path.exists(path) else ()):
            if decode_value(row["values"]["key"], "meta key") == key:
                return decode_value(row["values"]["value"], "meta value")
        return None

    def restore_store(self, name, connection, *, counted=True):
        """Recreate the store part `name` in the EMPTY database `connection`, in one transaction: the tables of
        `schema.sql`, every table's rows with their rowids (`meta` last), `sqlite_sequence` (after the rows, so each counter is
        the source's and never one a replayed insert advanced), then the rest of `schema.sql` (indexes, triggers,
        views), so no trigger exists while any row is replayed. Foreign keys are not enforced meanwhile. `counted`
        False (the dump check, which names a manifest's stale row counts as digests to seal) restores the rows its
        files hold, whatever the manifest counts."""
        place, part = self._place(name, STORE), self.part(name)
        if connection.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]:
            _refuse("the database to restore into is not empty", name)
        entries = _parse_schema(os.path.join(place, SCHEMA_FILE), name)
        tables = [entry for kind, entry, _ in entries if kind == "table"]
        if counted and sorted(tables) != sorted(part["rows"]):
            _refuse("schema.sql's tables are not the part's tables", name)
        keys = connection.execute("PRAGMA foreign_keys").fetchone()[0]
        connection.commit()
        connection.execute("PRAGMA foreign_keys = OFF")
        try:
            connection.execute("BEGIN IMMEDIATE")
            try:
                for kind, entry, sql in entries:
                    if kind == "table":
                        connection.execute(sql)
                for table in sorted(tables, key=lambda one: one == META_TABLE):
                    self._restore_rows(connection, place, table, part["rows"].get(table) if counted else None, name)
                self._restore_rest(connection, place, entries, name)
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
        finally:
            connection.execute("PRAGMA foreign_keys = " + ("ON" if keys else "OFF"))

    def _restore_rest(self, connection, place, entries, name):
        sequence = _read_lines(os.path.join(place, SEQUENCE_FILE), name, SEQUENCE_FILE)
        exists = connection.execute("SELECT count(*) FROM sqlite_master WHERE type = 'table' AND name = ?",
                                    (SEQUENCE,)).fetchone()[0]
        for at, field, said in sequence_faults(enumerate(sequence, 1), entries):
            _refuse(SEQUENCE_FILE + " line " + str(at) + " " + said, name, SEQUENCE_FILE + " line " + str(at), field)
        if exists:
            connection.execute("DELETE FROM " + SEQUENCE)
        for at, row in enumerate(sequence, 1):
            try:
                connection.execute("INSERT INTO " + SEQUENCE + " (name, seq) VALUES (?, ?)", (row["name"], row["seq"]))
            except OverflowError:
                where = SEQUENCE_FILE + " line " + str(at)
                _refuse(where + "'s seq does not fit SQLite's 64-bit integer", name, where, "seq")
        for kind, entry, sql in entries:
            if kind != "table":
                connection.execute(sql)

    def _restore_rows(self, connection, place, table, count, name):
        rowid, columns = _columns(connection, table, name)
        insert = "INSERT INTO " + _quoted(table) + " (" + ", ".join(_quoted(one) for one in [rowid] + columns) \
                 + ") VALUES (" + ", ".join("?" * (1 + len(columns))) + ")"
        batch, records, seen, last = [], [], 0, None

        def flush():
            # A row SQLite refuses (a constraint, a STRICT type, an integer beyond 64 bits) is named with its field:
            # the rows of the batch before it went in.
            before = connection.total_changes
            try:
                connection.executemany(insert, batch)
            except (sqlite3.Error, OverflowError) as failure:
                at = connection.total_changes - before
                _refuse(records[at] + ": " + str(failure), name, records[at],
                        _refused_field(failure, dict(zip([rowid] + columns, batch[at]))))
        path = os.path.join(place, table + ".jsonl")
        for at, row in (_lines(path) if os.path.exists(path) or count is not None else ()):
            seen += 1
            where = table + ".jsonl line " + str(at)
            if isinstance(row, ValueError):
                _refuse(where + " is not JSON (" + str(row) + ")", name, where)
            if type(row) is not dict or set(row) != {"rowid", "values"} or type(row["rowid"]) is not int \
                    or type(row["values"]) is not dict:
                fields = sorted(set(row) ^ {"rowid", "values"}) if type(row) is dict else []
                if type(row) is dict and not fields:
                    fields = [one for one, kind in (("rowid", int), ("values", dict)) if type(row[one]) is not kind]
                _refuse(where + " is not {rowid, values}", name, where, ", ".join(fields) or None)
            where += " rowid " + str(row["rowid"])
            for one in sorted(set(row["values"]) - set(columns)):
                _refuse(where + " names " + one + ", which is no column of the table", name, where, one)
            for one in [one for one in columns if one not in row["values"]]:
                _refuse(where + " lacks the column " + one, name, where, one)
            if last is not None and row["rowid"] <= last:
                _refuse(where + " is not in rowid order", name, where, "rowid")
            last = row["rowid"]
            values = [row["rowid"]]
            for one in columns:
                try:
                    values.append(decode_value(row["values"][one], where + " column " + one))
                except (ValueError, OverflowError) as failure:
                    _refuse(str(failure), name, where, one)
            batch.append(values)
            records.append(where)
            if len(batch) >= _BATCH:
                flush()
                batch, records = [], []
        if batch:
            flush()
        if count is not None and seen != count:
            _refuse(table + ".jsonl holds " + str(seen) + " rows, the manifest " + str(count), name)

    def store_differences(self, name, connection):
        """[(file, first differing line, its rowid or None, its differing field(s))] between the store part `name`'s
        files and what `add_store` writes of `connection`, the part restored (`restore_store`): THE ROUND TRIP, which
        names anything no owner reads (`line_difference`)."""
        place = self._place(name, STORE)
        factory, connection.text_factory = connection.text_factory, bytes
        try:
            files, _ = _store_files(connection, name)
            found = []
            for file, fill in files:
                again = io.BytesIO()
                fill(again) if callable(fill) else again.write(fill)
                path = os.path.join(place, file)
                with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") if os.path.isfile(path) else io.BytesIO() as held:
                    ours, theirs = held.read().split(b"\n"), again.getvalue().split(b"\n")
                if ours != theirs:
                    at, (mine, again) = next((at, pair) for at, pair in enumerate(itertools.zip_longest(ours, theirs), 1)
                                             if pair[0] != pair[1])
                    found.append((file, at) + line_difference(file, ours[:at], mine, again))
            return found
        finally:
            connection.text_factory = factory

    def tree_differs(self, name):
        """[(member or None, header field)] where the tree part `name`'s archive is not what the exporter writes of
        the members it holds (THE ROUND TRIP of a tree): each member's header as `_archive` normalizes it
        (`exported_header`), then the whole archive re-written and compared by digest (member None: "bytes")."""
        class Digest:
            def __init__(self):
                self.sha, self.size = hashlib.sha256(), 0

            def write(self, data):
                self.sha.update(data)
                self.size += len(data)
                return len(data)

            def tell(self):
                return self.size
        again, found = Digest(), []
        with self._archive(name) as archive:
            members = archive.getmembers()
            _check_members_of_tree(members, name)
            with tarfile.open(fileobj=again, mode="w", format=tarfile.PAX_FORMAT) as writing:
                for member in members:
                    held = {field: getattr(member, field) for field in _HEADER_FIELDS}
                    exported_header(member, int(member.pax_headers[MTIME_NS]))
                    found += [(member.name, field) for field in _HEADER_FIELDS if getattr(member, field) != held[field]]
                    writing.addfile(member, archive.extractfile(member) if member.isreg() else None)
        if not found and (again.size, again.sha.hexdigest()) != _measured(os.path.join(self.path, entry_of(self.part(name)))):
            found.append((None, "bytes"))
        return found

    def restore_tree(self, name, destination):
        """Recreate the tree part `name` at the NEW directory `destination` (its parent exists): every member with
        its mode and exact modification time, and its numeric group (owners too when run as root): a member's group,
        such as the instance's dedicated workspace group, is one the exporting user belongs to, so the importing user
        sets it too (Job 0FE). Members are checked first: names normalized and in the archive's order, no member below
        a link, a hard link only to an earlier file."""
        with self._archive(name) as archive:
            members = archive.getmembers()
            _check_members_of_tree(members, name)
            os.mkdir(destination, 0o700)
            archive.extractall(destination, members=members, numeric_owner=True, filter="fully_trusted")
        if os.geteuid() != 0:
            _restore_groups(destination, members, name)
        for member in reversed(members):
            nanoseconds = int(member.pax_headers[MTIME_NS])
            os.utime(os.path.join(destination, member.name), ns=(nanoseconds, nanoseconds), follow_symlinks=False)


def _restore_groups(destination, members, name):
    """Give each restored member of a tree its archived numeric group, as an unprivileged user may (a group it belongs
    to; tarfile sets owners only as root), and its archived mode again (a group change by an unprivileged user clears
    set-id bits). A group this user does not belong to refuses, naming it and the member."""
    for member in members:
        if member.islnk():
            continue  # the same inode as the earlier file it names
        path = os.path.join(destination, member.name)
        if os.lstat(path).st_gid == member.gid:
            continue
        try:
            os.chown(path, -1, member.gid, follow_symlinks=False)
        except PermissionError:
            _refuse("the archive member " + member.name + " belongs to group " + str(member.gid) + ", which this user ("
                    + str(os.geteuid()) + ") is not a member of; run the import as the user that runs the instance, a "
                    "member of that group (`id -G` lists a user's groups)", name)
        if not member.issym():
            os.chmod(path, member.mode)


def _check_members_of_tree(members, name):
    directories, files, previous = set(), set(), None
    for at, member in enumerate(members):
        parts = member.name.split("/")
        key = () if member.name == "." else tuple(parts)
        if (at == 0) != (member.name == ".") or (at == 0 and not member.isdir()) \
                or (member.name != "." and any(one in ("", ".", "..") for one in parts)):
            _refuse("the archive member " + repr(member.name) + " is not a normalized name under the tree's root", name)
        if previous is not None and key <= previous:
            _refuse("the archive member " + member.name + " is out of order", name)
        if key and key[:-1] not in directories:
            _refuse("the archive member " + member.name + " is not inside a directory of the tree", name)
        if not (member.isreg() or member.isdir() or member.issym() or member.islnk()) \
                or not re.fullmatch(r"-?[0-9]+", member.pax_headers.get(MTIME_NS, "")):
            _refuse("the archive member " + member.name + " is not a file, directory or link of this format", name)
        if member.islnk() and member.linkname not in files:
            _refuse("the hard link " + member.name + " names no earlier file", name)
        (directories if member.isdir() else files if member.isreg() else set()).add(key if member.isdir() else member.name)
        previous = key


def _lines(path):
    """(line number, value) of each JSON line at `path`; the value is a `ValueError` when the line is no JSON."""
    with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as held:
        for at, line in enumerate(held, 1):
            try:
                yield at, json.loads(line.decode("utf-8"), object_pairs_hook=_no_duplicates)
            except ValueError as failure:
                yield at, failure


def _iter_lines(path, part, file):
    for at, value in _lines(path):
        if isinstance(value, ValueError):
            _refuse(file + " line " + str(at) + " is not JSON (" + str(value) + ")", part)
        yield value


def _read_lines(path, part, file):
    return list(_iter_lines(path, part, file))


_FAILED = re.compile(r"constraint failed: (.+)$|value in \S+ column (\S+)$", re.DOTALL)     # a CHECK spans lines
_LITERAL = re.compile(r"'(?:[^']|'')*'")


def _refused_field(failure, values):
    """The column(s) of the row `values` ({column: value}) that SQLite refused it at, or None: an integer beyond 64
    bits, a constraint's columns (a UNIQUE or NOT NULL list, or the columns a CHECK expression names), a STRICT
    column's type."""
    if isinstance(failure, OverflowError):
        return ", ".join(one for one, value in values.items() if type(value) is int and not -2 ** 63 <= value < 2 ** 63) or None
    found = _FAILED.search(str(failure))
    if found is None:
        return None
    named = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", _LITERAL.sub("", found.group(1) or found.group(2))))
    return ", ".join(one for one in values if one in named) or None


def _parse_schema(path, name):
    """[(type, name, sql)] of `schema.sql`: each entry a `-- <type> <name>` line, then its statement."""
    with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as held:
        text = held.read().decode("utf-8")
    entries, current, statement = [], None, ""
    # Records end at LF only: `str.splitlines` would also break at U+0085, U+2028 and U+2029, which SQL may hold.
    for line in re.split(r"(?<=\n)", text):
        if current is None:
            if not line.strip():
                continue
            found = _HEADER.fullmatch(line.rstrip("\n"))
            if found is None:
                _refuse("schema.sql has a line outside any entry: " + line.strip()[:80], name)
            try:
                entry = json.loads(found.group(2))
            except ValueError:
                entry = None
            if type(entry) is not str:
                _refuse("schema.sql's entry name " + found.group(2)[:80] + " is not one JSON string", name)
            current, statement = (found.group(1), entry), ""
            continue
        statement += line
        if sqlite3.complete_statement(statement):
            sql = statement.rstrip()
            entries.append((current[0], current[1], sql[:-1] if sql.endswith(";") else sql))
            current = None
    if current is not None:
        _refuse("schema.sql's entry " + current[0] + " " + current[1] + " is unfinished", name)
    if entries != sorted(entries, key=lambda one: (SCHEMA_ORDER.index(one[0]), one[1])):
        _refuse("schema.sql's entries are not in restoration order", name)
    return entries
