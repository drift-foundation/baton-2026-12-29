"""`instance import --input DUMP`: the clean importer (Job 0DY S4b; DESIGN DEP-3a *Import is clean*).

The imported instance is exactly what the dump describes, as if export and import had simply run. There is NO
rebinding, remapping, fix-up or repair step: every stored identity is logical (rule B), so every part is written as
dumped -- documents byte for byte, trees from their archives (`Dump.restore_tree`), stores from `schema.sql` and their
rows (`Dump.restore_store`). Modes do not travel in the format, so every restored document and store is private to
the owner (0600; a tree's members keep their archived modes). In this order:

1. THE dump check (`tools.dump_check.check`, exactly as `instance check-dump` validates, against this release's
   acceptance table): any violation refuses.
2. The destination given, else the dump's own (Q5 (c), rule B: every place an instance this release created stores
   inside itself is named relative to it, so it imports anywhere, and so does one the converter made from an earlier
   release's dump, whose records are read through its side mapping, Job 0HC; one naming its own destination absolutely
   elsewhere, `absolute_places`, imports there only), which must be free; and its team name must
   be free to name it (`_team_name_free`).
3. The installer's own steps (`bootstrap.admit`: custody and the runtime's admission; `bootstrap.install_runtime`;
   `bootstrap.deployed_justfile`), then every part. A part from beside `D` is written at its recorded place when
   nothing is there; one inside the runtime is the runtime's own. The selector is never carried (R8): the importer's
   is the installer's for its own runtime (`instance.selector_of`, through `instance.emit`), from the dump's logical
   identity (`instance.IDENTITY_PART`), STAGED outside `D` and not published yet.
4. THE ROUND TRIP, the final check and nothing looser: the new destination is exported (`instance_export.export`,
   reading the staged selector) and its artifacts (the manifest's `versions`, `parts` and `digest`) must equal the
   input's byte for byte; any difference refuses, naming each part and member. A part the import left to the new
   runtime (`runtime_own`, the one rule the writing above skips by) is compared only for a dump of the same runtime
   (Job 0JL): for one of an instance installed with another runtime (the dump's `identity` `runtime` digest), the
   dump holds the old runtime's record and the export the new one's, or none.
5. Only then: the attempts that hold only records (`runtime_upgrade.records_only_attempts`, read from the stores
   alone) are journalled for the new runtime's first start (`runtime_upgrade.IMPORT_JOURNAL`, which describes this
   installation and is never exported; `settle_carried`, the deploy's one pass, settles them), the instance's import
   id is written (`workspaces.IMPORT_ID`, DB-9 item 2: a random id, never exported, under which every same-host hint
   the dump carried is measured afresh), the selector is published (`instance.create`), and the team name moves here
   (`instance_name.name_instance`, the one move).

A refusal before the publication publishes nothing: what this import created (the destination, a beside place, the
staged selector and the round trip's export) is removed, and anything that could not be removed is named with its
removal command. Every refusal carries the team's two exits (`instance_convert.team_exits`) after its own. Import
never refuses because of Baton state; credentials never travel (Q1); nothing is started.
"""
import functools
import hashlib
import io
import itertools
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

from baton_v12 import command_line, durable, exits, instance_paths
from baton_v12.worker_manager import workspaces
from tools import command_errors, instance, instance_dump

BY = "instance import"
ASIDE = ".before-import"
# Modes do not travel in the dump format: what the importer restores is the owner's alone.
PRIVATE = 0o600


class ImportRefusal(command_errors.CommandRefusal):
    """A refused import; its commands are carried as `exits`."""


def again_argv(source, distro=None, destination=None):
    """This import again, with the runtime and destination it was given."""
    return command_errors.installed_argv(["instance", "import", "--input", source,
                                          *(("--destination", os.path.abspath(destination)) if destination else ()),
                                          *(("--distro", os.path.abspath(distro)) if distro else ())])


def _refusal(said, found=(), left=()):
    """A refusal: SAID, then this refusal's own exits FOUND and the team's two (DEP-3a R5). LEFT: what this import made
    and could not remove, each named with its removal."""
    from tools import instance_convert
    tail = (" Nothing was published, but " + ", ".join(left) + " could not be removed; remove it with the commands "
            "below." if left else " Nothing was published: no instance and no temporary file is left.")
    removals = [exits.exit("Remove " + place, ["rm", "-rf", "--", place], "remove what this refused import left")
                for place in left]
    return instance_convert.with_team_exits(exits.attach(ImportRefusal(said + tail), list(found) + removals))


def _aside(destination, again):
    """The exit that moves the instance at DESTINATION aside (only once it is stopped and exported), then imports.
    Its target is a name not yet taken (`ASIDE`, else `ASIDE-2`, ...): `mv` into an earlier move's aside directory
    would nest the instance inside it (review r2, EDGE: going back after a move)."""
    names = (destination + ASIDE + ("-%d" % n if n > 1 else "") for n in itertools.count(1))
    aside = ["mv", "--", destination, next(one for one in names if not os.path.lexists(one))]
    return [exits.exit("3. Move aside", aside, "move the instance there aside (it is stopped and exported; it is never "
                       "served again)"),
            exits.exit("4. Again", again, "then run this import again", command_line.fill_of(again))]


# -- what this import creates, and nothing else, is removed on a refusal -------------------------------------------


def _remove(place):
    """Remove PLACE, which this import created: a restored tree may hold directories its owner made read-only
    (attempt custody), so each is made writable before its entries go."""
    if os.path.isdir(place) and not os.path.islink(place):
        for directory, subdirectories, _files in os.walk(place):
            os.chmod(directory, 0o700)
            for one in subdirectories:
                if not os.path.islink(os.path.join(directory, one)):
                    os.chmod(os.path.join(directory, one), 0o700)
        shutil.rmtree(place)
    elif os.path.lexists(place):
        os.unlink(place)


def _unwound(made):
    """Remove everything in MADE, innermost first; answers what could not be removed (still there)."""
    left = []
    for place in reversed(made):
        try:
            _remove(place)
        except OSError:
            pass
        if os.path.lexists(place) and not any(place.startswith(one.rstrip("/") + "/") for one in left):
            left.append(place)
    return left


def _write(place, made, fill):
    """Create PLACE new (its parent made first, `bootstrap.owner_directory` recording each directory it creates in
    MADE), recording it in MADE before it exists, and FILL it (FILL(place))."""
    from tools import bootstrap
    bootstrap.owner_directory(os.path.dirname(place), made=made)
    if os.path.lexists(place):
        raise FileExistsError(place)
    made.append(place)
    fill(place)


def _document(data):
    """A private document holding DATA (`durable.create`: never over an existing name)."""
    return lambda place: durable.create(place, data, mode=PRIVATE)


def _store(dump, name):
    def fill(place):
        durable.create(place, b"", mode=PRIVATE)
        connection = sqlite3.connect(place, isolation_level=None)
        try:
            dump.restore_store(name, connection)
        finally:
            connection.close()
    return fill


def _tree(dump, name):
    return lambda place: dump.restore_tree(name, place)


# -- the round trip ----------------------------------------------------------------------------------------------


def differences(before, after):
    """[(part, [members])] of every artifact the manifest AFTER (the round trip's export) does not hold exactly as
    BEFORE (the input's) does -- its `versions` value and its part record (kind, version, source, digests, files) --
    in part order; a part on one side only is named with the side that lacks it."""
    first = {one["name"]: one for one in before["parts"]}
    second = {one["name"]: one for one in after["parts"]}
    found = []
    for name in sorted(set(first) | set(second)):
        if name not in second:
            found.append((name, ["absent from the export of the imported instance"]))
        elif name not in first:
            found.append((name, ["absent from the dump"]))
        else:
            members = sorted(key for key in set(first[name]) | set(second[name]) if first[name].get(key) != second[name].get(key))
            if before["versions"].get(name) != after["versions"].get(name) and "version" not in members:
                members.insert(0, "version")
            if members:
                found.append((name, members))
    return found


def host_own(dump):
    """0F8: the part names the round trip of DUMP does not carry: only for a dump converted from an earlier release
    (`converted`), whose exporter may not have carried the team's mail-root documents (`mail_command.carried`), those
    it lacks, which are this host's own. A dump of this release is compared whole (review r2)."""
    from tools import instance_export, mail_command
    if not dump.converted:
        return set()
    return {instance_export.BESIDE + name for name in mail_command.CARRIED} - set(dump.parts)


def place_of(destination, name, part):
    """Where the import at DESTINATION writes the dump part NAME (its record PART): one beside `D` where it was beside
    it (its source), any other at its name under `D`."""
    from tools import instance_export
    if name.startswith(instance_export.BESIDE):
        return os.path.abspath(instance_paths.joined(destination, part["source"]))
    return os.path.abspath(os.path.join(destination, name))


def runtime_own(destination, runtime, name, part):
    """THE ONE RULE of what the import at DESTINATION leaves to its new runtime at RUNTIME (Job 0JL): a part whose
    place lies inside the runtime (its worker-images record, `instance_export._beside`) is the runtime's own record.
    The import never writes it, and its round trip compares it only for a dump of the same runtime (`_round_trip`)."""
    return instance_paths.inside(runtime, place_of(destination, name, part))


def _round_trip(dump, selector, staged, scratch, left, normalized=None):
    """Export the imported instance (its selector SELECTOR, unpublished: read from STAGED) into SCRATCH and compare
    its artifacts with the dump's; a difference refuses. LEFT(name, part): whether the import left that part to the
    new runtime (`runtime_own`); for a dump of an instance installed with another runtime than the one imported to
    (the manifests' `identity` `runtime` digests, `instance_export.identity_of`; a dump naming none is not known to be
    of this one), such a part is the old runtime's record in the dump and the new one's in the export (or absent from
    either), so neither is compared; a dump of the same runtime compares whole. NORMALIZED ({part name: bytes}, Job
    0K3): a part the import wrote as this release writes it (a 12.14.15/16 registry entry without its `last_read`) is
    expected as written. Answers the names not compared."""
    from tools import dump_check, instance_export
    try:
        manifest = instance_export.export(selector, os.path.join(scratch, "dump"), stream=io.StringIO(), staged=staged,
                                          omit=host_own(dump))
    except instance_export.ExportRefusal as refusal:
        raise ImportRefusal("the imported instance could not be exported for the round trip (" + str(refusal) + ").")
    same = dump.identity.get("runtime") is not None and dump.identity.get("runtime") == manifest["identity"]["runtime"]
    expected = {**dump.manifest, "parts": [_as_written(one, (normalized or {}).get(one["name"])) for one in dump.manifest["parts"]]}
    before, after = ({**held, "parts": [one for one in held["parts"] if same or not left(one["name"], one)]}
                     for held in (expected, manifest))
    found = differences(before, after)
    if found or instance_dump.parts_digest(after["parts"]) != instance_dump.parts_digest(before["parts"]):
        raise ImportRefusal("the round trip differs: the imported instance does not export as the dump (" + "; ".join(
            "part " + name + ": " + dump_check.ROUND_TRIP + " (" + ", ".join(members) + ")" for name, members in found)
            + "). The importer changes nothing, so this is a defect of this release.")
    return sorted({one["name"] for held in (dump.manifest, manifest) for one in held["parts"]}
                  - {one["name"] for one in before["parts"]})


def _as_written(part, data):
    """PART's record as the import wrote it: with DATA's size and sha256 when it wrote other bytes (`_round_trip`)."""
    if data is None:
        return part
    return dict(part, bytes=len(data), sha256=hashlib.sha256(data).hexdigest())


# -- the import ----------------------------------------------------------------------------------------------------


def import_dump(source, *, stream, destination=None, distro=None):
    """Import the dump at SOURCE at DESTINATION, or at its own destination when none is given; answers the published
    selector document. Nothing is started."""
    from tools import bootstrap, dump_check, instance_convert, instance_export, instance_name, mail_command, runtime_upgrade
    source = os.path.abspath(source)
    again = again_argv(source, distro, destination)
    found, dump, _ = dump_check.check(source, table=instance_convert.acceptance_table())
    if found:
        raise _refusal("the dump at " + source + " does not pass `instance check-dump` (" + str(len(found))
                       + " violation(s)): " + "; ".join(map(dump_check.said, found)) + ".")
    origin = dump.identity.get("destination")
    if type(origin) is not str or not os.path.isabs(origin) or os.path.normpath(origin) != origin:
        raise _refusal("the dump names no instance destination it was exported from (" + repr(origin) + ").")
    logical = json.loads(dump.read_document(instance.IDENTITY_PART).decode("utf-8"))
    # Q5 (c), rule B (DB-9, Job 0EI slice 6): any destination; the dump's own when none is given.
    own = os.path.abspath(destination) if destination is not None else origin
    if own != origin:
        named = absolute_places(dump, origin)
        if named:
            at_origin = again_argv(source, distro)
            raise _refusal("the dump names places under its destination " + origin + " absolutely in parts no converter "
                           "step made relative (" + ", ".join(named[:5]) + (", ..." if len(named) > 5 else "")
                           + "), so it imports at " + origin + " only, never at " + own + ".",
                           _aside(origin, at_origin) if os.path.lexists(origin) else [exits.exit(
                               "4. Again", at_origin, "import it at its original destination",
                               command_line.fill_of(at_origin))])
    if os.path.lexists(own):
        raise _refusal("the destination " + own + " is occupied; an import never writes into an existing one.",
                       _aside(own, again))
    try:
        team = _team_name_free(dict(logical, destination=own), stream, origin)
        places, runtime, identity = bootstrap.admit(own, bootstrap.default_distro(distro))
    except (ImportRefusal, bootstrap.BootstrapRefusal) as refusal:
        raise _refusal(str(refusal), exits.exits_of(refusal)) from refusal
    document = instance.selector_of(logical, own, runtime=runtime, identity=identity)
    print("importing  " + str(len(dump.parts)) + " parts of " + source + " into " + own, file=stream)
    made, written_entry = [], False
    try:
        bootstrap.owner_directory(own, made=made)
        bootstrap.install_runtime(bootstrap.default_distro(distro), places["distro"], runtime["digest"], made={})
        if instance.has_justfile(instance.channel(document)):
            _write(places["justfile"], made, _document(bootstrap.deployed_justfile(places, identity).encode("utf-8")))
        left = functools.partial(runtime_own, own, places["distro"])
        normalized = {}
        for name, part in sorted(dump.parts.items()):
            beside = name.startswith(instance_export.BESIDE)
            # A part beside `D` is written where it was beside it; its source inside `D` names a runtime record.
            place = place_of(own, name, part)
            if name == instance.IDENTITY_PART or left(name, part):
                continue                      # the selector's members; a record inside the runtime is the runtime's own
            registry = name == instance_export.BESIDE + mail_command.CARRIED_REGISTRY
            if registry:
                # Job 0K3 (owner 2026-12-29): the entry as this release writes and exports it, a 12.14.15/16
                # `last_read` dropped (a last read is never carried); the round trip expects it so, written here or
                # this host's own (`_round_trip` NORMALIZED).
                data = mail_command.registry_bytes(dump.read_document(name), name)
                if data != dump.read_document(name):
                    normalized[name] = data
            if beside and os.path.lexists(place):
                continue                      # this host's own; the round trip compares it
            # 0F8: a registry entry this import writes (none was on this host) is the dump's own (`_mail_registration`).
            written_entry = written_entry or registry
            kind = part["kind"]
            if registry:
                _write(place, made, _document(data))
                continue
            _write(place, made, _document(dump.read_document(name)) if kind == instance_dump.DOCUMENT
                   else _tree(dump, name) if kind == instance_dump.TREE else _store(dump, name))
        scratch = tempfile.mkdtemp(prefix="." + os.path.basename(own) + ".import-", dir=os.path.dirname(own))
        made.append(scratch)
        staged = os.path.join(scratch, instance.FILENAME)
        instance.create(staged, document)
        uncompared = _round_trip(dump, places["instance"], staged, scratch, left, normalized)
        print("compared   the round trip exported it again: every artifact equal to the dump's" + (
            " but " + ", ".join(uncompared) + ", left to the new runtime (a record inside the runtime; " + (
                "the dump is of an instance installed with another runtime" if dump.identity.get("runtime") is not None
                else "the dump does not name the runtime its instance was installed with") + ")"
            if uncompared else ""), file=stream)
        # THE DEPLOY RULE: what holds only records is settled by this runtime's first start (`settle_carried`).
        moved = runtime_upgrade.records_only_attempts(document)
        runtime_upgrade.journal(os.path.join(own, runtime_upgrade.IMPORT_JOURNAL), moved, by=BY)
        _write(os.path.join(own, workspaces.IMPORT_ID), made, _document(workspaces.new_import_id()))
        _remove(scratch)                  # inside the handler: a removal that fails refuses, naming what is left
        instance.create(places["instance"], document)
    except BaseException as failure:
        left = _unwound(made)
        if isinstance(failure, Exception):
            said = str(failure) if isinstance(failure, ImportRefusal) else (
                "the import failed (" + type(failure).__name__ + ": " + str(failure) + ").")
            raise _refusal(said, left=left) from failure
        raise
    for one in moved:
        print("carried    attempt " + one["attempt_id"] + " of Run " + str(one["job_id"]) + ", phase " + str(one["phase"])
              + ": " + runtime_upgrade.CARRIED, file=stream)
    if team:
        _team(own, team, stream)
        _mail_registration(document, dump.identity, stream, carried=written_entry)
    print("imported   " + places["instance"] + " (the stack is not started; no credential was carried)", file=stream)
    # Job 0FE: an upgrade intent carried unfinished blocks the start until its retry finishes it, so that comes first.
    from tools import fresh_attempt_ports
    for kind in fresh_attempt_ports.pending_kinds(own):
        for line in exits.lines(fresh_attempt_ports.pending_refusal(own, kind)):
            print("next       " + line, file=stream)
    print("next       " + instance.lifecycle(places, "start", instance.channel(document), document.get("identity")),
          file=stream)
    return document


def absolute_places(dump, origin):
    """Where the dump names a place under ORIGIN, its own destination, absolutely in a part the converter did not make
    relative: each part whose `source` does, and each instance document with a classified place
    (`instance_paths.MEMBERS`) that does. Empty for an instance this release created or converted: the records an
    earlier build wrote are read through the converter's side mapping (`instance_paths.EARLIER_KEY`, Job 0HC)
    wherever the instance is imported. Read against ORIGIN as the dump declares it, never against the installation now
    lying there (`instance_paths.as_declared`, review r2)."""
    found = sorted(name for name, part in dump.parts.items()
                   if os.path.isabs(part["source"]) and instance_paths.inside(origin, part["source"]))
    with instance_paths.as_declared(origin):
        for name in ("deployment.json", "install-inputs.json", "bootstrap.json"):
            if name in dump.parts:
                document = json.loads(dump.read_document(name).decode("utf-8"))
                if instance_paths.stored(document, origin) != document:
                    found.append(name)
    return found


def _team_name_free(selector, stream, origin):
    """BEFORE anything is written: the team name the instance recorded (`bootstrap --team`) can move to it. It is
    refused when it is no team name or names the team's earlier instance (`team_predecessor`), or the instance this
    dump was exported from at ORIGIN (rule B: an import into a sibling project directory), while that one still
    serves; the refusal carries that instance's own stop command. Returns the team name to move, or None: none was
    recorded, or the name names neither this instance nor its recorded predecessor (an instance a later one superseded
    never takes the name back; said on STREAM)."""
    from tools import instance_name, stack
    team = selector.get("team")
    if not team:
        return None
    folder, directory = instance_name.beside(selector["destination"])
    try:
        held = instance_name.team_name(folder, team, directory)
    except instance_name.Refusal as refusal:
        raise ImportRefusal("the team name of this instance cannot move here: " + refusal.why + "; nothing was written")
    if held in (None, directory):
        return team
    exported = instance_name.beside(origin)
    source = exported[1] if exported[0] == folder else None
    if held == source and held != selector.get("team_predecessor"):
        # Review J15B r2 EDGE: only the installation this dump was exported from gives the name up -- the same
        # Authority, not merely a directory of that name (another installation may have taken it since).
        there = instance.installed(os.path.join(folder, held, instance_name.HOME))
        if there is None or there.get("authority_uuid") != selector.get("authority_uuid"):
            source = None
    if held not in (selector.get("team_predecessor"), source):
        print(instance.team_notice(selector) + "; the team name was not moved", file=stream)
        return None
    places = instance.layout(os.path.join(folder, held, instance_name.HOME))
    live = stack.serving(Path(places["state"]))
    if not live:
        return team
    refusal = ImportRefusal("the team name " + os.path.join(folder, team) + " names " + os.path.join(folder, held)
                            + ", whose " + " and ".join(name + " is " + state for name, state in live) + "; the name "
                            "moves to this instance only once that one is stopped, so its Jobs no longer change. Stop "
                            "it, then rerun this command; nothing was written")
    old = instance.installed(places["destination"])
    if old is not None:
        exits.attach(refusal, [exits.exit("stop", instance.lifecycle_argv(places, "stop", instance.channel(old), old.get("identity")),
                                          "stop the team's earlier instance")])
    raise refusal


def _team(destination, team, stream):
    """The team name moves to the imported instance (`instance_name.name_instance`, the one move). The instance is
    published by then, so a failure says so, with the command that makes the name."""
    from tools import instance_convert, instance_name
    folder, directory = instance_name.beside(destination)
    try:
        before = instance_name.name_instance(destination, team)
    except (instance_name.Refusal, OSError) as failure:
        # The outcome as `instance_name.names_instance` reads it: the rename may have happened and only
        # its sync failed.
        moved = instance_name.names_instance(destination, team)
        fix = (exits.exit("Team name", ["sync", "--", folder], "make the moved team name durable") if moved else
               exits.exit("Team name", ["ln", "-sfn", "--", directory, os.path.join(folder, team)],
                          "make the team name name the imported instance"))
        raise instance_convert.with_team_exits(exits.attach(ImportRefusal(
            "the instance at " + destination + " is imported and published, and its team name " + os.path.join(folder, team)
            + (" now names it, but that change may not be durable: " if moved else " was not moved to it: ")
            + str(getattr(failure, "why", failure)) + "."), [fix])) from None
    print("team name  " + os.path.join(folder, team) + " names this instance (" + directory + ")"
          + ("" if before in (None, directory) else "; " + os.path.join(folder, before) + " is retired and kept as it was"),
          file=stream)


def _mail_registration(document, source, stream, carried=False):
    """The team's mail registry entry moves with the instance when `mail_command.handover` (THE ONE DECISION) lets it:
    only from this dump's exact, stopped source (SOURCE, the dump's identity). The instance is published by then; a
    refusal changes nothing and is said with its working exits. 0F8 CARRIED: the entry there is the dump's own, which
    this import wrote where this host had none, so no other owner holds it: it names this instance now, its last read
    kept (`_entry_written`)."""
    from baton_v12 import mail
    from tools import mail_command
    try:
        config = mail_command.configured(document["destination"])
        if config is None:
            return
        earlier = mail_command.registered(config, config["team"]) if carried else mail_command.handover(document, config, source)
        if earlier is None or earlier["instance"] == mail_command.owning_instance(document):
            return
        entry = mail_command._entry_written(document, config, earlier, mail_command._clock())
    except (mail.MailRefusal, OSError) as failure:
        print("mail       the team's registry entry was not moved: " + str(failure), file=stream)
        for line in exits.lines(failure):
            print("next       " + line, file=stream)
        return
    print("mail       the registry entry of team " + entry["team"] + " names this instance (" + entry["instance"] + ")",
          file=stream)


def _parser(prog):
    parser = command_errors.ArgumentParser(prog=prog, description=(
        "Recreate an instance exactly as a dump describes it (`instance export`, then `instance convert` when its "
        "versions are an earlier release's), at --destination or the dump's own destination, which must be free. The "
        "dump is checked "
        "as `instance check-dump` checks it, and the new instance is exported again and compared with it before "
        "anything is published; nothing is started and no credential was carried."))
    parser.add_argument("--input", required=True, metavar="DUMP", help="the dump to import (read only)")
    parser.add_argument("--destination", default=None, metavar="D", help="the instance directory to create (any free "
                        "directory); omitted, the one the dump was exported from")
    parser.add_argument("--distro", default=None, metavar="DIR", help="the built one-folder runtime to install; omitted "
                        "from an installed bundle, that bundle")
    return parser


def main(argv, *, prog=None, stream=None):
    """The installed entry: `instance import --input DUMP [--destination D] [--distro DIR]`."""
    from tools import cli_renames
    stream = stream or sys.stdout
    args = _parser(prog or cli_renames.spelled(["instance", "import"])).parse_args(argv)
    import_dump(args.input, stream=stream, destination=args.destination, distro=args.distro)
    return 0
