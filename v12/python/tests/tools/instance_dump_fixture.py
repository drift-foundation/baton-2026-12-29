"""A REAL installed instance's export, shared by the dump check and converter tests (Job 0DY S4a).

The instance is S2's owner-start fixture (`test_instance_export.OwnerStartExport`: real owners, the fake provider and
engine boundaries; a held attempt, workspaces, a review line, a discussion thread), with its credential slot swept
and, SIMULATED as an installed instance has them, every record written by its owner's own code: the bootstrap identity
and record (`bootstrap.persist_identity`, `bootstrap.record_of`), its install inputs stamped with the members the
deployment it configured holds, its review line named at its installed place (the fixture's trees are moved under
`state/` by `installed_layout`, so the line's recorded `storage/...` is rewritten to `state/workspaces/...`, and
the deployment's nominated source, checkout and task to theirs), its held attempt carried by a replacement
(`runtime_upgrade.carry`: the carried-attempts journal), an image-switches marker, mail set up
(`mail.config_document`) with an AWAY notice (0F8), a temp-space setting (`temp_space.write_setting`), an image hold
(`installed_worker.keep_holds`), and pool settings naming the worker image record (`worker_image_install._held`,
`save`) its workers were added from. No Docker, engine, provider or network.
"""
import contextlib
import io
import json
import os
import sqlite3
from pathlib import Path
from unittest import mock

from tests.tools import test_instance_export
from baton_v12 import instance_paths, mail
from baton_v12.worker_manager import temp_space
from tools import (bootstrap, installed_worker, instance, instance_export, job_status, mail_command, pool_apply,
                   release_label, runtime_upgrade, worker_image_install, worker_image_upgrade)

# The converter steps a 12.14.13 dump goes through to this build, in order: every release appends its one step
# (`tools/convert_steps`; 0K3-identity-1417 is an identity step), so tests that convert a 12.14.13 dump name the chain here once.
CHAIN_FROM_12_14_13 = ["0GB-control-21", "0K3-identity-1417"]


def importing_runtime(distro):
    """The built command's `identity` answer, substituted: this build's spelling, naming the directory it runs from
    (so a runtime copied elsewhere answers differently from the one the old instance recorded)."""
    from tools import cli_renames
    said = {"cli_spelling": cli_renames.SPELLING, "fixture": "the importing runtime", "at": os.path.abspath(distro)}
    return mock.patch.object(bootstrap, "_identity_of", lambda command, runtime=None, distro=None: said)


def imported(dump, distro, *more):
    """(code, out, err) of the installed `instance import --input DUMP --distro DISTRO` (`importing_runtime`)."""
    with importing_runtime(distro):
        return test_instance_export._cli("instance", "import", "--input", dump, "--distro", distro, *more)


def moved(case, selector, dump):
    """THE MOVE (INSTALL.md, "Move to a later release"; within one release no convert step): export the stopped
    instance at SELECTOR into the new directory DUMP, move it aside (`instance_import.ASIDE`, removed at CASE's
    cleanup), and import DUMP at its own destination with the runtime it had. Answers the import's output."""
    instance_export.export(selector, dump, stream=io.StringIO())
    return import_in_place(case, instance.read(selector)["destination"], dump)


def import_in_place(case, destination, dump):
    """THE second half of a move: the old instance at DESTINATION moved aside (`instance_import.ASIDE`), DUMP imported
    at that same destination with the runtime the old instance had (`imported`), the import asserted to succeed; the
    aside copy and whatever the import left at DESTINATION are removed at CASE's cleanup. The import's output."""
    from tools import instance_import
    aside = destination + instance_import.ASIDE
    os.rename(destination, aside)
    case.addCleanup(instance_import._remove, aside)
    case.addCleanup(lambda: os.path.lexists(destination) and instance_import._remove(destination))
    code, out, err = imported(dump, instance.layout(aside)["distro"])
    case.assertEqual(code, 0, out + err)
    return out


def installed_export(root):
    """Export the fixture instance into `root`/dump (`root` an existing directory the caller owns); its path. The
    instance is removed before this returns, so the dump is checked as on a receiving host that lacks every
    original path (DESIGN DEP-3a: an import works on ANY host)."""
    case = test_instance_export.OwnerStartExport("test_a_credential_slot_is_never_carried_and_refuses_nothing")
    case.setUp()
    try:
        installed(case, root)
        dump = os.path.join(root, "dump")
        instance_export.export(case.selector, dump, stream=io.StringIO())
        return dump
    finally:
        case.doCleanups()


def installed(case, root, *, carried=True):
    """Give the set-up `OwnerStartExport` CASE's instance the records an installed one holds (the module docstring),
    its outside places under `root`. CARRIED: its records-only attempt carried by an earlier replacement (the
    journal); without, the move's own importer carries it. An installed-layout case (Job 0FE) names those places
    already, so the place rewrites below change nothing of it."""
    destination = Path(case.destination)
    test_instance_export.swept(case.destination)
    deployment = json.loads((destination / "deployment.json").read_text())
    # Its nominated source, checkout and task at the places `installed_layout` moved them to, as the review line's.
    moved = {str(destination / name): str(destination / place) for name, place in (
        ("source", "repo/source"), ("checkout", "repo/checkout"), ("task.json", "config/task.json"))}
    deployment = json.loads(json.dumps(deployment), object_hook=lambda held: {
        key: moved.get(value, value) if type(value) is str else value for key, value in held.items()})
    # Written as this release's writers write it (rule B, Job 0EI slice 6a: places inside `D` relative to it).
    (destination / "deployment.json").write_text(json.dumps(instance_paths.at(
        str(destination / "deployment.json"), deployment), indent=2) + "\n")
    # Its held attempt holds only records, so a replacement carries it: the journal line is the owner's own
    # (`runtime_upgrade.carry`, through the one records-only classifier), as a deploy that succeeded writes it.
    held = instance.read(case.selector)
    if carried:
        assert runtime_upgrade.carry(held, job_status.read(instance.settings(held)), by="upgrade-runtime",
                                     reader=runtime_upgrade.carried_reader(held)), "its held attempt holds only records"
    bootstrap.persist_identity({"identity": str(destination / "authority-identity.json")}, deployment["authority_uuid"])
    (destination / "bootstrap.json").write_text(json.dumps(bootstrap.record_of(deployment)) + "\n")
    (destination / worker_image_upgrade.SWITCHES).mkdir(parents=True)
    (destination / worker_image_upgrade.SWITCHES / worker_image_upgrade.SWITCHES_MARKER).write_text(
        json.dumps({"schema": worker_image_upgrade.SWITCHES_SCHEMA}))
    added = Path(root, "added-images")
    added.mkdir()
    record = added / worker_image_install.RECORD
    worker_image_install.save(record, worker_image_install._held(record, "0" * 64, {}, {}))
    (destination / "config" / pool_apply.SETTINGS).write_text(json.dumps({"schema": pool_apply.SETTINGS_SCHEMA,
                                                                            "images": str(added)}))
    # Mail set up, a temp-space setting and an upgrade's image hold, each by its owner's writer.
    mail.write_document(mail.config_path(destination), mail.config_document(
        team="fixture-team", registry=str(Path(root, "registry")), mailbox=str(Path(root, "mailbox")),
        project="0f6d2c1e-5b7a-4c3d-9e8f-1a2b3c4d5e6f", team_name=mail_command._team_name))
    # 0F8: in the shared mail root, the team's AWAY notice and its registry entry, each as its
    # writer writes it (`mail_command.carried` carries both beside the instance); the entry names another instance,
    # so neither this one nor an import of it elsewhere owns the team's mail and both read the same.
    mail.make_mailbox(str(Path(root, "mailbox")))
    mail.write_document(mail.away_path(str(Path(root, "mailbox"))), mail.away_document(
        message="moving to a new box\nask team other meanwhile", set_at="2026-12-27T10:00:00.000Z",
        set_by="fixture-team", until="2026-12-29T08:00:00.000Z", team_name=mail_command._team_name))
    mail.make_private(str(Path(root, "registry")))
    mail.write_document(str(Path(root, "registry", "fixture-team.json")), mail.registry_entry(
        team="fixture-team", mailbox=str(Path(root, "mailbox")), instance="/elsewhere/fixture-team/instance.json",
        seen_at="2026-12-27T09:59:00.000Z", team_name=mail_command._team_name))
    temp_space.write_setting(str(destination), 8 * 2 ** 30)
    installed_worker.keep_holds(destination, [{"worker": "implementation-worker", "image": "sha256:" + "1" * 64,
                                               "reference": "fixture/worker:1"}])
    inputs = json.loads((destination / "install-inputs.json").read_text())
    inputs.update({name: deployment[name] for name in bootstrap.REQUIRED if name in deployment}, schema=bootstrap.SCHEMA)
    (destination / "install-inputs.json").write_text(json.dumps(instance_paths.at(
        str(destination / "install-inputs.json"), inputs)) + "\n")
    with contextlib.closing(sqlite3.connect(destination / "db" / "control.sqlite3")) as db:
        db.execute("UPDATE review_lines SET line_path = 'state/workspaces/' || substr(line_path, 9) "
                   "WHERE line_path LIKE 'storage/%'")
        db.commit()


# Job 0GB: the control store's `review_lines` as release 12.14.13 created it (schema 20), reduced to its shape: the
# fixture of the converter step 20 -> 21 (`tools/convert_steps/control_21.py`).
LINES_20 = """CREATE TABLE review_lines (
    line_id             TEXT PRIMARY KEY,
    authority_uuid      TEXT NOT NULL,
    work_id             TEXT NOT NULL,
    profile_name        TEXT NOT NULL,
    declared_base       TEXT NOT NULL,
    source_path         TEXT NOT NULL,
    source_device       INTEGER NOT NULL CHECK (source_device >= 0),
    source_inode        INTEGER NOT NULL CHECK (source_inode >= 0),
    line_path           TEXT NOT NULL UNIQUE,
    line_device         INTEGER CHECK (line_device >= 0),
    line_inode          INTEGER CHECK (line_inode >= 0),
    state               TEXT NOT NULL CHECK (state IN
        ('materializing', 'idle', 'writing', 'freezing', 'review-ready', 'reviewing',
         'correction-ready', 'accepted', 'rejected')),
    revision            INTEGER NOT NULL CHECK (revision >= 0),
    current_checkpoint_id TEXT,
    created_at          TEXT NOT NULL,
    run_id              TEXT,
    UNIQUE (authority_uuid, work_id, run_id),
    CHECK ((revision = 0 AND current_checkpoint_id IS NULL)
        OR (revision > 0 AND current_checkpoint_id IS NOT NULL)),
    CHECK ((state = 'materializing' AND line_device IS NULL AND line_inode IS NULL)
        OR (state != 'materializing' AND line_device IS NOT NULL
            AND line_inode IS NOT NULL))
) STRICT"""


def with_control_store(dump, output, change):
    """A NEW dump at `output` equal to the dump at `dump` except its control store, restored into a scratch database
    beside `output`, changed by CHANGE(connection) and dumped again by the one dump library. The path of `output`."""
    from tools import instance_dump
    held = instance_dump.Dump.open(dump)
    part = instance.layout("")["control_store"]
    scratch = output + ".control.sqlite3"
    try:
        with contextlib.closing(sqlite3.connect(scratch, isolation_level=None)) as connection:
            held.restore_store(part, connection)
            change(connection)
            with instance_dump.DumpWriter.create(output, outside=dump, again=["export", "--output", "FILE"]) as writer:
                for name, record in sorted(held.parts.items()):
                    if name == part:
                        writer.add_store(name, connection, source=record["source"])
                    else:
                        writer.copy_part(held, name)
                writer.finish(identity=held.identity, converted=held.converted, exporter=held.manifest["exporter"])
    finally:
        os.unlink(scratch)
    return output


def as_schema_20(dump, output):
    """`with_control_store`: the control store as release 12.14.13 wrote it: `review_lines` in its schema-20 form
    (`LINES_20`) holding every row and rowid, each device and inode that build recorded given a value (rule B's NULLs
    were never written by it), and the store stamped 20."""
    return with_control_store(dump, output, control_as_schema_20)


def control_as_schema_20(connection):
    """The control store on CONNECTION (a scratch copy) rewritten as release 12.14.13 wrote it (`as_schema_20`)."""
    from baton_v12.worker_manager import review_cycles
    from baton_v12.worker_manager.store import _set_schema_stamp
    connection.execute("PRAGMA foreign_keys=OFF")
    connection.execute("BEGIN IMMEDIATE")
    connection.execute("UPDATE review_lines SET source_device = 2049, source_inode = 4097 WHERE source_device IS NULL")
    connection.execute("UPDATE review_lines SET line_device = 2049, line_inode = 8193 "
                       "WHERE line_device IS NULL AND state != 'materializing'")
    review_cycles._rebuild_lines(connection, (LINES_20, review_cycles.LINE_RUN_INDEX))
    _set_schema_stamp(connection, 20)
    connection.execute("COMMIT")
    connection.execute("PRAGMA foreign_keys=ON")


# Job 0GB r3: three distinct runtimes -- the old instance's (release 12.14.13), the converter's (this source run, a dev
# build) and the importing one's (another release) -- so the round trip proves no release version reaches an artifact.
RELEASED, IMPORTING = "12.14.13", "12.14.14"


def released_export(selector, dump, released):
    """The dump release 12.14.13 wrote of the instance SELECTOR, at RELEASED (a new path): exported (at DUMP) while its
    runtime said it was release 12.14.13 (`distro/release.json`), its control store at schema 20 (`as_schema_20`).
    Afterwards the runtime says it is release 12.14.14: the importing runtime the tests install from it."""
    distro = instance.layout(instance.read(selector)["destination"])["distro"]
    assert release_label.read(distro) is None, "the fixture runtime is a dev build"
    release_label.write(distro, release_label.released(RELEASED, "0" * 40))
    try:
        instance_export.export(selector, dump, stream=io.StringIO())
    finally:
        release_label.write(distro, release_label.released(IMPORTING, "1" * 40))
    return as_schema_20(dump, released)
