"""`instance check-dump DIR [--seal] [--json]`: THE dump check (Job 0DY S4a; DESIGN DEP-3a, owner R10 as amended
2026-12-27).

The dump is a MODULAR container, so the check keeps no schema of its own beside its owners'. It checks the container
itself -- the manifest, every digest (`instance_dump.Dump.integrity`), each part's version against this release's
acceptance table (`instance_convert.misfits`) and its kind against the exporter's (`instance_export.part_kind`) --
and hands each part to its OWN owner:

- a store to its owner's DDL and `schema_version`: the part is restored by S1 (`Dump.restore_store`, which refuses a
  row SQLite or the format does not take, naming it), its `meta` stamp must be the manifest's version, its objects
  and their whole definitions those its owner's `SCHEMA` creates, compared as the stores' own conversions compare
  them (`JobStore._schema_shape`), and every foreign key its DDL declares must resolve;
- a JSON document to its schema tag (`instance_convert.stamp_contradiction`) and, where its owner has one, the
  validator that reads it at startup (`READERS`), whose refusal is reported against the part;
- a tree to S1's archive checks (`Dump.tree_members`).

Then THE ROUND TRIP re-exports what was read and compares bytes (`Dump.store_differences`, `Dump.tree_differs`), so
anything no owner looks at still cannot change unseen. A part no owner validates is covered by the round trip only.
Each part's line says the checks that RAN on it; a part whose files are damaged goes to no owner.

Each violation is named by part, record (file, line and rowid) and field, with one fixed word (`WORDS`); a malformed
value gives a violation, never an exception; no repair is suggested. `--seal` writes the dump's digests when every
check but the digests passes (`instance_dump.seal`). `instance convert` and the importer run this same `check`.
"""
import importlib
import json
import os
import sqlite3
import sys
import tarfile

from baton_v12 import instance_paths
from tools import command_errors, instance_dump

DIGEST = "digest mismatch"
DAMAGED = "damaged"
UNKNOWN_PART = "unknown part"
MISSING_PART = "missing required part"
UNKNOWN_VERSION = "unknown schema version"
WRONG_KIND = "wrong kind"
WRONG_TYPE = "wrong type"
UNKNOWN_FIELD = "unknown field"
MISSING = "missing required field"
UNKNOWN_KIND = "unknown record kind"
REFUSED = "refused by its owner"
ROUND_TRIP = "round-trip difference"
WORDS = (DIGEST, DAMAGED, UNKNOWN_PART, MISSING_PART, UNKNOWN_VERSION, WRONG_KIND, WRONG_TYPE, UNKNOWN_FIELD, MISSING,
         UNKNOWN_KIND, REFUSED, ROUND_TRIP)

# THE OWNERS' VALIDATORS: per acceptance-table pattern, the code that reads that document at startup, called on the
# dumped file as its owner calls it -- "path" (the file), "document" (its JSON), "reason" (its JSON and the file;
# answers why it is malformed, or None), "overlay" (`model_catalog.load`) or "root" (the instance destination, here
# the dump's `parts/`, which mirrors the instance's names; any further arguments follow it); a trailing dict is
# keyword arguments. THE CONTENT PART ONLY (DESIGN DEP-3a: a dump is imported on ANY host): an owner whose validator
# also asks this host (its paths, uid, home, stores) is called with `host=False`, so a valid dump passes on a host
# that lacks every original path. A document whose owner has none is covered by its schema tag and the round trip.
READERS = {
    "authority-identity.json": ("tools.bootstrap", "_identity_held", "path"),
    "bootstrap.json": ("tools.bootstrap", "_malformed_record", "reason"),
    "install-inputs.json": ("tools.bootstrap", "held", "document", {"host": False}),
    "instance-identity.json": ("tools.instance", "malformed_identity", "reason"),
    "deployment.json": ("tools.stage_execution", "held_configuration", "document", {"host": False}),
    "config/pool.json": ("tools.pool_apply", "settings_of", "root"),
    "config/task.json": ("tools.dogfood_operator", "frozen_task", "path"),
    "config/task-*.json": ("tools.dogfood_operator", "frozen_task", "path"),
    "config/credential-sources.json": ("tools.user_credentials", "held_registry", "document"),
    "config/mail.json": ("tools.mail_command", "configured", "root"),
    "beside/mail-away.json": ("tools.mail_command", "read_away", "path"),
    "beside/mail-registry.json": ("tools.mail_command", "registry_file", "path"),
    "config/model-catalog.json": ("baton_v12.job_manager.model_catalog", "load", "overlay"),
    "config/worker-temp-space.json": ("baton_v12.worker_manager.temp_space", "configured", "root"),
    "config/image-holds.json": ("tools.installed_worker", "holds_of", "root", ()),
    "upgrade-worker-images.json": ("tools.adapter_policy_upgrade", "selection", "path", {"host": False}),
    "beside/worker-images.json": ("tools.worker_image_install", "read", "path"),
    "beside/pool-images/worker-images.json": ("tools.worker_image_install", "read", "path"),
}
_DENIED = (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH)      # a dumped schema.sql attaches nothing


def _violation(part, record, field, word, detail=None):
    assert word in WORDS, word
    return {"part": part, "record": record, "field": field, "violation": word, "detail": detail}


def said(violation):
    """One violation in plain words: part, record, field, then the fixed word and what was found."""
    where = ", ".join(label + " " + str(violation[key]) for label, key in (("part", "part"), ("record", "record"),
                                                                            ("field", "field")) if violation[key] is not None)
    return (where or "the dump") + ": " + violation["violation"] + (" (" + violation["detail"] + ")" if violation["detail"] else "")


def owner_stores():
    """{store version: its owner's DDL} of this build's stores (`instance_convert.store_modules`)."""
    from tools import instance_convert
    return {instance_convert.store_version(module): module.SCHEMA for _, module in instance_convert.store_modules()}


def _shape(connection):
    """(`JobStore._schema_shape`, {object: {column: its facts}}) of a database: each object's whole normalized
    definition, as the stores' own conversions compare them, and -- only to name the field a difference is in --
    each table's columns with their declaration, the foreign keys and unique indexes they are in, and each index's."""
    from baton_v12.job_manager.store import JobStore
    factory, connection.row_factory = connection.row_factory, sqlite3.Row
    try:
        shape = JobStore._schema_shape(connection)
        columns = {}
        for name, (kind, definition) in shape.items():
            if kind == "index":
                unique = definition.upper().split()[:2] == ["CREATE", "UNIQUE"]
                columns[name] = {row["name"] or "(an expression)": {("indexed", unique)} for row in connection.execute(
                    "PRAGMA index_info(" + instance_dump._quoted(name) + ")")}
            elif kind == "table":
                quoted = instance_dump._quoted(name)
                facts = {row["name"]: {tuple(row)[2:]} for row in connection.execute("PRAGMA table_xinfo(" + quoted + ")")}
                for row in connection.execute("PRAGMA foreign_key_list(" + quoted + ")"):
                    facts.setdefault(row["from"], set()).add(("references",) + tuple(row)[2:])
                for index in connection.execute("PRAGMA index_list(" + quoted + ")"):
                    for row in connection.execute("PRAGMA index_info(" + instance_dump._quoted(index["name"]) + ")"):
                        facts.setdefault(row["name"] or "(an expression)", set()).add(("index", index["unique"], index["origin"], index["partial"]))
                columns[name] = facts
        return shape, columns
    finally:
        connection.row_factory = factory


def ddl_shape(ddl):
    """`_shape` of the database DDL creates: what a store of that DDL is compared by (here, and the converter's
    frozen DDL digests, `instance_convert.ddl_digest`)."""
    owner = sqlite3.connect(":memory:")
    try:
        owner.executescript(ddl)
        return _shape(owner)
    finally:
        owner.close()


def _ddl(name, connection, ddl, out):
    """The restored store against its owner's DDL (`_shape`): every object its owner creates, with its whole
    definition (columns, keys, constraints, predicates), and no other. A differing object names the columns the
    difference is in (or, when no column's facts differ, those its definition's differing words name)."""
    wanted, theirs = ddl_shape(ddl)
    held, mine = _shape(connection)
    for one in sorted(set(held) | set(wanted)):
        where = instance_dump.SCHEMA_FILE + " " + (held.get(one) or wanted[one])[0] + " " + one
        if one not in wanted:
            out.append(_violation(name, where, None, UNKNOWN_KIND, "its owner's schema creates no such " + held[one][0]))
        elif one not in held:
            out.append(_violation(name, where, None, MISSING, "its owner's schema creates it"))
        elif held[one] != wanted[one]:
            columns, owners = mine.get(one, {}), theirs.get(one, {})
            out += [_violation(name, where, column, UNKNOWN_FIELD) for column in columns if column not in owners]
            out += [_violation(name, where, column, MISSING) for column in owners if column not in columns]
            if set(columns) == set(owners):
                fields = [column for column in columns if columns[column] != owners[column]] or [
                    column for column in columns if column in set(held[one][1].split()) ^ set(wanted[one][1].split())]
                out.append(_violation(name, where, ", ".join(fields) or None, WRONG_TYPE, "its definition is "
                                      + held[one][1] + "; its owner's is " + wanted[one][1]))


def _line_of(connection, table, rowid):
    """`<table>.jsonl line N rowid R`: rows are dumped in rowid order, so its line is its rank."""
    at = connection.execute("SELECT count(*) FROM " + instance_dump._quoted(table) + " WHERE rowid <= ?", (rowid,)).fetchone()[0]
    return table + ".jsonl line " + str(at) + " rowid " + str(rowid)


def _store(dump, name, version, ddl, out, frozen=None):
    """One store part: restored by S1, its stamp, its owner's DDL, its foreign keys, then the round trip. Answers
    the checks that RAN, in order: one that refuses ends the part's check."""
    ran = []
    connection = sqlite3.connect(":memory:")
    connection.set_authorizer(lambda action, *_: sqlite3.SQLITE_DENY if action in _DENIED else sqlite3.SQLITE_OK)
    try:
        try:
            dump.restore_store(name, connection, counted=False)
        except instance_dump.DumpRefusal as refusal:
            out.append(_violation(name, refusal.record or instance_dump.SCHEMA_FILE, refusal.field, WRONG_TYPE, str(refusal)))
            return ["restoration, which refused"]
        except (sqlite3.Error, OSError, ValueError, OverflowError) as failure:
            out.append(_violation(name, instance_dump.SCHEMA_FILE, None, WRONG_TYPE, str(failure)))
            return ["restoration, which refused"]
        ran.append("restored")
        stamp = instance_dump.store_version(connection)
        if stamp != version:
            try:
                rowid = connection.execute("SELECT rowid FROM " + instance_dump.META_TABLE + " WHERE key = ?",
                                           (instance_dump.META_SCHEMA_VERSION,)).fetchone()
            except sqlite3.Error:
                rowid = None
            out.append(_violation(name, _line_of(connection, instance_dump.META_TABLE, rowid[0]) if rowid
                                  else instance_dump.META_TABLE + ".jsonl", "value", UNKNOWN_VERSION,
                                  "the store is stamped " + str(stamp) + "; the manifest says " + version))
        ran.append("its schema_version")
        if ddl is not None:
            _ddl(name, connection, ddl, out)
            ran.append("its owner's DDL")
        elif frozen is not None:
            # Job 0GB r2: an earlier release's store, held to the DDL digest that release served it with (a converter
            # step's `ACCEPTS_DDL`): an object it never created refuses rather than being dropped by the conversion.
            from baton_v12.job_manager.store import JobStore
            held = JobStore._shape_digest(_shape(connection)[0])
            if held != frozen:
                out.append(_violation(name, instance_dump.SCHEMA_FILE, None, WRONG_TYPE, "its definitions digest as "
                                      + held + "; the release it comes from served " + version + " as " + frozen))
            ran.append("its released DDL digest")
        for table, rowid, parent, key in connection.execute("PRAGMA foreign_key_check"):
            fields = [row[3] for row in connection.execute("PRAGMA foreign_key_list(" + instance_dump._quoted(table) + ")")
                      if row[0] == key]
            out.append(_violation(name, _line_of(connection, table, rowid), ", ".join(fields), MISSING,
                                  "it references " + parent + ", which no record holds"))
        ran.append("its foreign keys")
        for file, at, rowid, field in dump.store_differences(name, connection):
            out.append(_violation(name, file + " line " + str(at) + ("" if rowid is None else " rowid " + str(rowid)),
                                  field, ROUND_TRIP, "the line differs from what the exporter writes of the restored store"))
        ran.append("the round trip")
    except (instance_dump.DumpRefusal, sqlite3.Error, OSError) as failure:
        out.append(_violation(name, instance_dump.SCHEMA_FILE, None, DAMAGED, str(failure)))
    finally:
        connection.close()
    return ran


def _reader(dump, name, pattern, out, read_as=None):
    """The owner's validator on the dumped document (READ_AS(name, bytes) of it when given: the converter's input check,
    `instance_convert.as_converted`); any refusal is the part's violation, never an exception."""
    module, function, form, *more = READERS[pattern]
    keywords = more.pop() if more and type(more[-1]) is dict else {}
    place = os.path.join(dump.path, instance_dump.entry_of(dump.part(name)))
    try:
        read = getattr(importlib.import_module(module), function)
        if form == "path":
            read(place, **keywords)
        elif form == "overlay":
            read(overlay=place)
        elif form == "root":
            read(os.path.join(dump.path, instance_dump.PARTS), *more, **keywords)
        else:
            with open(os.open(place, os.O_RDONLY | os.O_NOFOLLOW), "rb") as held:
                data = held.read()
            document = json.loads(read_as(name, data) if read_as is not None else data)
            # Rule B (DB-9, Job 0EI slice 6): its places inside the instance are relative to it, so they are joined
            # with the destination the dump declares, as the importing instance joins them with its own.
            origin = dump.identity.get("destination")
            if type(origin) is str and os.path.isabs(origin):
                with instance_paths.as_declared(origin):     # never an installation now at ORIGIN (Job 0HC)
                    document = instance_paths.loaded(document, origin)
            reason = read(document, **keywords) if form == "document" else read(document, place, **keywords)
            if form == "reason" and reason:
                raise ValueError(reason)
    except Exception as refusal:                         # noqa: BLE001 -- the owner's refusal, whatever its class
        out.append(_violation(name, instance_dump.entry_of(dump.part(name)), None, REFUSED,
                              module + ":" + function + ": " + str(refusal)))


def check(path, *, table, stores=None, frozen=None, read_as=None):
    """THE dump check (DEP-3a, R10 as amended): (violations, the dump read without comparing its digests or None
    when its manifest is not of the dump format, [(part, its manifest `versions` value, the checks that ran)]) of
    the dump at `path` against the acceptance table `table` and the owners' store DDL `stores` ({store version:
    DDL}; this build's by default) or, for a store version with no owner DDL here, the DDL digest `frozen` ({store
    version: digest}, a converter step's `ACCEPTS_DDL`) pins. `read_as(dump)`, when given, answers how each JSON
    document is read by its owner's validator (`instance_convert.as_converted`: the converter's input check). Reads only."""
    from tools import instance_convert, instance_export
    stores = owner_stores() if stores is None else stores
    try:
        dump = instance_dump.Dump.read(path)
    except instance_dump.DumpRefusal as refusal:
        return [_violation(None, instance_dump.MANIFEST, None, DAMAGED, str(refusal))], None, []
    # The container: what a seal answers is a digest mismatch; any other fault of its files is damage, and a part
    # with damaged files goes to no owner (a reader would follow the link the damage is).
    integrity = dump.integrity()
    out = [_violation(part, file or instance_dump.MANIFEST, field, DIGEST if sealable else DAMAGED, detail)
           for part, file, field, detail, sealable in integrity]
    damaged = {part for part, _, _, _, sealable in integrity if not sealable}
    found = instance_convert.misfits(table, {name: part["version"] for name, part in dump.parts.items()})
    for name, version, wanted in found:
        word = MISSING_PART if version is None else UNKNOWN_PART if wanted is None else UNKNOWN_VERSION
        out.append(_violation(name, instance_dump.MANIFEST, "parts" if word != UNKNOWN_VERSION else "version", word,
                              instance_convert.said_misfits([(name, version, wanted)])))
    misfit, checked, recorded = {one[0] for one in found}, [], dump.manifest["versions"]
    for name, part in sorted(dump.parts.items()):
        version, kind = part["version"], part["kind"]
        pattern, _ = instance_convert.row_of(table, name)
        exported = instance_export.part_kind(name)
        untagged = version == instance_dump.UNSTAMPED
        by = []                                    # the checks that RAN on it, as they ran
        if name in misfit:
            by.append("not checked: this release accepts no such part at this version")
        elif exported is not None and exported != kind:
            out.append(_violation(name, instance_dump.MANIFEST, "kind", WRONG_KIND, "a " + kind + " part; this release "
                                  "exports it as a " + exported))
            by.append("not checked: the wrong kind")
        elif name in damaged:
            by.append("not checked by its owner: its files are damaged")
        elif kind == instance_dump.STORE:
            ddl = stores.get(version)
            by.append("the store check (" + ", ".join(_store(dump, name, version, ddl, out, (frozen or {}).get(version))) + ")")
        elif kind == instance_dump.DOCUMENT:
            try:
                contradiction = instance_convert.stamp_contradiction(name, dump.read_document(name), version)
            except (instance_dump.DumpRefusal, OSError) as failure:
                contradiction = None if isinstance(failure, OSError) else str(failure)   # a missing file: integrity
            if contradiction:
                out.append(_violation(name, instance_dump.MANIFEST, "version", UNKNOWN_VERSION, contradiction))
            if pattern in READERS:
                _reader(dump, name, pattern, out, read_as(dump) if read_as is not None else None)
                by.append("its owner's validator " + ":".join(READERS[pattern][:2]))
            else:
                by.append("round trip only (no version recorded; a document's round trip is its digest)" if untagged
                          else "its schema tag (its owner has no validator)")
        else:
            try:
                dump.tree_members(name)
                for member, field in dump.tree_differs(name):
                    out.append(_violation(name, instance_dump.entry_of(part) + ("" if member is None else " member " + member),
                                          field, ROUND_TRIP, "the archive differs from what the exporter writes of its members"))
                by.append("round trip only (no version recorded)" if untagged else "S1's archive checks and the round trip")
            except (instance_dump.DumpRefusal, tarfile.TarError, OSError, ValueError, KeyError) as failure:
                out.append(_violation(name, instance_dump.entry_of(part), None, DAMAGED, str(failure)))
                by.append("S1's archive checks, which refused")
        checked.append((name, recorded.get(name), by[0]))
    return out, dump, checked


# -- `instance check-dump DIR [--seal] [--json]` ----------------------------------------------------------------------


def _parser(prog):
    parser = command_errors.ArgumentParser(prog=prog, description=(
        "Check an instance dump with THIS release: the container (manifest, every digest, each part's version), each "
        "part by its own owner (a store by its DDL and schema_version, a document by its schema tag and its owner's "
        "validator, a tree by its archive checks), then the round trip. One line per part says what checked it; each "
        "violation is printed by part, record and field; exit 1 when there is any. Read-only, except --seal."))
    parser.add_argument("dump", metavar="DIR", help="the dump directory (`instance export`, `instance convert`)")
    parser.add_argument("--seal", action="store_true", help="when every check but the digests passes, write the "
                        "dump's integrity digests (a dump you transformed on purpose becomes importable)")
    parser.add_argument("--json", action="store_true", help="print one JSON document instead of lines")
    return parser


def main(argv, *, prog=None, stream=None):
    """The installed entry: `instance check-dump DIR [--seal] [--json]`. Exit 0 when the dump validates, 1 when it
    does not (each violation printed); --seal writes nothing while any check but the digests fails."""
    from tools import cli_renames, instance_convert
    stream = stream or sys.stdout
    args = _parser(prog or cli_renames.spelled(["instance", "check-dump"])).parse_args(argv)
    path = os.path.abspath(args.dump)
    if not os.path.isdir(path) or os.path.islink(path):
        raise instance_dump.DumpRefusal(path + " is not a dump directory")
    table = instance_convert.acceptance_table()
    found, _, checked = check(path, table=table)
    sealed, blocking = None, [one for one in found if one["violation"] != DIGEST]
    if args.seal and found and not blocking:
        sealed = instance_dump.seal(path)["digest"]
        found, _, checked = check(path, table=table)
    if args.json:
        print(json.dumps({"dump": path, "valid": not found, "violations": found, "sealed": sealed,
                          "parts": [{"part": name, "version": version, "checked_by": by} for name, version, by in checked]},
                         sort_keys=True), file=stream)
        return 1 if found else 0
    for name, version, by in checked:
        print("part " + name + " at " + str(version) + ": " + by, file=stream)
    for one in found:
        print(said(one), file=stream)
    if sealed:
        print("sealed " + path + " (manifest digest " + sealed + ")", file=stream)
    elif args.seal and blocking:
        print("not sealed: " + str(len(blocking)) + " violation(s) other than a digest", file=stream)
    print(path + (": valid for this release" if not found else ": " + str(len(found)) + " violation(s)"), file=stream)
    return 1 if found else 0
