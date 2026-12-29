"""Job 0DY S4a: `instance check-dump DIR [--seal] [--json]` (`tools/dump_check.py`; DESIGN DEP-3a, owner R10 as amended
2026-12-27), on a REAL export (`instance_dump_fixture.installed_export`).

The dump is a modular container: the check reads the container (manifest, digests, versions) and hands each part to
its own owner (a store's DDL and schema_version, a document's tag and its owner's validator, a tree's archive checks),
then the round trip. The fixture instance is exported once; each case edits a copy minimally, and a case that edits a
file reseals it with the dump library's own digest writer (`instance_dump.seal`: what a release that wrote such a dump
would have sealed), so the violation it plants is the only one. No Docker, engine, provider or network.
"""
import io
import json
import os
import re
import shutil
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.tools import instance_dump_fixture, test_instance_export
from baton_v12 import exits
from tools import dump_check, instance_convert, instance_dump, instance_export, stage_execution, worker_image_install

DUMP = None
_cli = test_instance_export._cli


def setUpModule():
    """Export the fixture instance once, into a module temporary root."""
    global DUMP, _ROOT
    _ROOT = tempfile.TemporaryDirectory(prefix="v12-check-dump-")
    DUMP = instance_dump_fixture.installed_export(_ROOT.name)


def tearDownModule():
    _ROOT.cleanup()


def held_version(dump, part):
    return instance_dump.Dump.read(dump).parts[part]["version"]


class Fixture(unittest.TestCase):

    def setUp(self):
        held = tempfile.TemporaryDirectory(prefix="v12-check-dump-case-")
        self.addCleanup(held.cleanup)
        self.root = held.name
        self.table = instance_convert.acceptance_table()

    def copy(self, name="dump"):
        target = os.path.join(self.root, name)
        shutil.copytree(DUMP, target)
        return target

    def check(self, path):
        return dump_check.check(path, table=self.table)[0]

    @staticmethod
    def found(violations):
        return [(one["part"], one["record"], one["field"], one["violation"]) for one in violations]

    def place(self, dump, part):
        return os.path.join(dump, instance_dump.entry_of(instance_dump.Dump.read(dump).part(part)))

    def rows(self, dump, part, table):
        return [json.loads(line) for line in Path(self.place(dump, part), table + ".jsonl").read_text().splitlines()]

    def write_rows(self, dump, part, table, rows):
        Path(self.place(dump, part), table + ".jsonl").write_bytes(b"".join(instance_dump._line(row) for row in rows))

    def edit_row(self, dump, part, table, change, at=0):
        rows = self.rows(dump, part, table)
        change(rows[at]["values"])
        self.write_rows(dump, part, table, rows)

    def write_schema(self, dump, part, entries):
        """`schema.sql` in the writer's format (`instance_dump._store_files`), entries in restoration order."""
        entries = sorted(entries, key=lambda one: (instance_dump.SCHEMA_ORDER.index(one[0]), one[1]))
        Path(self.place(dump, part), instance_dump.SCHEMA_FILE).write_text(
            "".join("-- " + kind + " " + json.dumps(name) + "\n" + sql + ";\n\n" for kind, name, sql in entries))

    def resealed(self, dump):
        instance_dump.seal(dump)
        return dump

    def assertOnly(self, dump, expected):
        """`expected` is the dump's one violation, and the command prints it on one line and exits 1."""
        self.assertEqual(self.found(self.check(dump)), [expected])
        code, out, err = _cli("instance", "check-dump", dump)
        self.assertEqual((code, err), (1, ""))
        lines = [one for one in out.splitlines() if not one.startswith("part ") or ": " + expected[3] in one]
        self.assertEqual(lines[-1], dump + ": 1 violation(s)")
        self.assertEqual(len(lines), 2, out)
        return lines[0]


class AFreshExport(Fixture):

    def test_a_fresh_export_validates_and_says_what_checked_each_part(self):
        dump = self.copy()
        self.assertEqual(self.check(dump), [])
        code, out, err = _cli("instance", "check-dump", dump)
        self.assertEqual((code, err), (0, ""), out)
        lines = out.splitlines()
        self.assertEqual(lines[-1], dump + ": valid for this release")
        held = instance_dump.Dump.read(dump)
        self.assertEqual(len(lines), len(held.parts) + 1)
        # A store part, a tagged document its owner validates, and an untagged part, each with its recorded version.
        self.assertIn("part db/jobs.sqlite3 at " + held.versions["db/jobs.sqlite3"] + ": the store check (restored, its "
                      "schema_version, its owner's DDL, its foreign keys, the round trip)", lines)
        self.assertIn("part bootstrap.json at " + held.versions["bootstrap.json"] + ": its owner's validator "
                      "tools.bootstrap:_malformed_record", lines)
        self.assertIn("part repo at " + held.versions["repo"] + ": round trip only (no version recorded)", lines)
        code, out, _ = _cli("instance", "check-dump", dump, "--json")
        said = json.loads(out)
        self.assertEqual((code, said["valid"], said["violations"], said["sealed"]), (0, True, [], None))
        self.assertIn({"part": "repo", "version": held.versions["repo"], "checked_by": "round trip only (no version "
                       "recorded)"}, said["parts"])
        self.assertEqual(len(said["parts"]), len(held.parts))
        self.assertEqual(held.versions["beside/pool-images/" + worker_image_install.RECORD], worker_image_install.SCHEMA)
        # Every existing owner validator ran on its document.
        for part, validator in (("deployment.json", "tools.stage_execution:held_configuration"),
                                ("config/mail.json", "tools.mail_command:configured"),
                                ("beside/mail-away.json", "tools.mail_command:read_away"),
                                ("beside/mail-registry.json", "tools.mail_command:registry_file"),
                                ("config/worker-temp-space.json", "baton_v12.worker_manager.temp_space:configured"),
                                ("config/pool.json", "tools.pool_apply:settings_of"),
                                ("config/image-holds.json", "tools.installed_worker:holds_of")):
            self.assertIn("part " + part + " at " + held.versions[part] + ": its owner's validator " + validator, lines)

    def test_the_line_reports_the_manifests_versions_value_and_only_the_checks_that_ran(self):
        """The version is the manifest's `versions` value (here the one a lying map records: a digest finding), and a
        store whose restoration refuses claims neither its DDL nor the round trip."""
        dump = self.copy()
        manifest = json.loads(Path(dump, instance_dump.MANIFEST).read_text())
        manifest["versions"]["config/mail.json"] = "baton.mail-config/7"
        Path(dump, instance_dump.MANIFEST).write_text(json.dumps(manifest))
        self.edit_row(dump, "db/jobs.sqlite3", "stage_allocations", lambda values: values.update(episode=["text", []]))
        found, _, checked = dump_check.check(dump, table=self.table)
        self.assertIn((None, "MANIFEST.json", "versions", dump_check.DIGEST), self.found(found))
        self.assertIn(("config/mail.json", "baton.mail-config/7", "its owner's validator tools.mail_command:configured"),
                      checked)
        self.assertIn(("db/jobs.sqlite3", held_version(dump, "db/jobs.sqlite3"),
                       "the store check (restoration, which refused)"), checked)

    def test_it_validates_on_a_host_that_lacks_every_original_path(self):
        """DESIGN DEP-3a: an import works on ANY host, so the check asks the receiving host nothing. The fixture
        instance is gone (`installed_export`): the deployment's nominated source, checkout, task, stores and the
        install's state root are absent here, and the owners' content parts still accept the dump."""
        dump = self.copy()
        deployment = json.loads(Path(dump, "parts", "deployment.json").read_text())
        inputs = json.loads(Path(dump, "parts", "install-inputs.json").read_text())
        absent = [deployment["state_root"], deployment["authority_store"], inputs["state_root"]] + [
            one["deployment"][key] for one in deployment["workers"]
            for key in ("nominated_source", "task_document", "workspace_storage")]
        self.assertEqual([one for one in absent if os.path.lexists(one)], [])
        self.assertEqual(self.check(dump), [])

    def test_a_dump_that_is_not_one_refuses_and_writes_nothing(self):
        code, out, err = _cli("instance", "check-dump", os.path.join(self.root, "absent"))
        self.assertEqual((code, out), (2, ""))
        self.assertTrue(err.startswith("refused: "), err)
        self.assertFalse(os.path.exists(os.path.join(self.root, "absent")))


class TheContainer(Fixture):
    """The manifest, every digest and each part's version, named by part, record and field."""

    def test_a_digest_mismatch(self):
        dump = self.copy()
        with open(os.path.join(dump, "parts", "config", "task.json"), "ab") as out:
            out.write(b" ")
        line = self.assertOnly(dump, ("config/task.json", "parts/config/task.json", "bytes, sha256", dump_check.DIGEST))
        self.assertNotIn("--seal", line)                    # no repair is suggested

    def test_a_byte_count_names_bytes_and_not_sha256(self):
        dump = self.copy()
        manifest = json.loads(Path(dump, instance_dump.MANIFEST).read_text())
        for part in manifest["parts"]:
            if part["name"] == "config/task.json":
                part["bytes"] += 1
        Path(dump, instance_dump.MANIFEST).write_text(json.dumps(manifest))
        self.assertIn(("config/task.json", "parts/config/task.json", "bytes", dump_check.DIGEST), self.found(self.check(dump)))
        self.assertNotIn("sha256", {one["field"] for one in self.check(dump) if one["part"] == "config/task.json"})

    def test_a_store_version_lie(self):
        """The manifest says the Jobs store is at its version; the store's own `meta` stamp says another."""
        dump = self.copy()
        rows = self.rows(dump, "db/jobs.sqlite3", "meta")
        at = next(at for at, row in enumerate(rows) if row["values"]["key"] == ["text", instance_dump.META_SCHEMA_VERSION])
        rows[at]["values"]["value"] = ["text", "999"]
        self.write_rows(dump, "db/jobs.sqlite3", "meta", rows)
        line = self.assertOnly(self.resealed(dump), ("db/jobs.sqlite3", "meta.jsonl line %d rowid %d" % (
            at + 1, rows[at]["rowid"]), "value", dump_check.UNKNOWN_VERSION))
        self.assertIn("the store is stamped baton.v12.python.job-manager/999; the manifest says "
                      "baton.v12.python.job-manager/20", line)

    def test_an_unknown_part_and_an_unknown_version(self):
        dump = self.copy()
        manifest = json.loads(Path(dump, instance_dump.MANIFEST).read_text())
        for part in manifest["parts"]:
            if part["name"] == "config/pool.json":
                part["name"], part["source"] = "config/sample.json", "config/sample.json"
        os.rename(os.path.join(dump, "parts", "config", "pool.json"), os.path.join(dump, "parts", "config", "sample.json"))
        Path(dump, instance_dump.MANIFEST).write_text(json.dumps(manifest))
        line = self.assertOnly(self.resealed(dump), ("config/sample.json", "MANIFEST.json", "parts", dump_check.UNKNOWN_PART))
        self.assertIn("no row of the table names", line)
        dump = self.copy("version")
        manifest = json.loads(Path(dump, instance_dump.MANIFEST).read_text())
        for part in manifest["parts"]:
            if part["name"] == "state/workspaces":
                part["version"] = "baton.workspace-authority/9"
        Path(dump, instance_dump.MANIFEST).write_text(json.dumps(manifest))
        self.assertOnly(self.resealed(dump), ("state/workspaces", "MANIFEST.json", "version", dump_check.UNKNOWN_VERSION))

    def test_damage_a_seal_cannot_answer_is_not_sealed(self):
        """An unlisted file beside a changed one, or a linked archive: named as damage, --seal refuses, nothing written."""
        for case in ("unlisted", "linked"):
            dump = self.copy(case)
            if case == "unlisted":
                Path(dump, "parts", "stray.txt").write_text("not a part")
            else:
                archive = os.path.join(dump, "parts", "repo.tar")
                os.rename(archive, os.path.join(self.root, "repo.tar"))
                os.symlink(os.path.join(self.root, "repo.tar"), archive)
            self.assertIn(dump_check.DAMAGED, {one["violation"] for one in self.check(dump)})
            manifest = Path(dump, instance_dump.MANIFEST).read_bytes()
            code, out, _ = _cli("instance", "check-dump", dump, "--seal", "--json")
            said = json.loads(out)
            self.assertEqual((code, said["valid"], said["sealed"]), (1, False, None))
            self.assertEqual(Path(dump, instance_dump.MANIFEST).read_bytes(), manifest)


class EachOwner(Fixture):
    """Each part is checked by its own owner; a refusal is reported against the part and record, never raised."""

    def test_an_owner_validator_refusal(self):
        dump = self.copy()
        inputs = json.loads(Path(dump, "parts", "install-inputs.json").read_text())
        Path(dump, "parts", "install-inputs.json").write_text(json.dumps(dict(inputs, colour="blue")))
        line = self.assertOnly(self.resealed(dump), ("install-inputs.json", "parts/install-inputs.json", None,
                                                     dump_check.REFUSED))
        self.assertIn("tools.bootstrap:held", line)
        self.assertIn("colour", line)

    def test_a_project_source_keeps_its_content_checks_on_any_host(self):
        """Review r6 #1: the content part skips only the host's lookup of a Job's project source, never its spelling:
        an absolute canonical path this host lacks is accepted, and so is a relative one (Rule B, Job 0EI slice 6: a
        place relative to the instance directory, joined with the dump's destination); 15, null and a path with `..`
        and a relative place leaving the instance (`../project`) are refused by the deployment's owner."""
        def with_source(name, value):
            dump = self.copy(name)
            place = Path(dump, "parts", "deployment.json")
            # The fixture's one-Job deployment as the multi-Job form its owner reads (`MULTI_CONFIG_SCHEMA`), whose
            # bindings may name a frozen project source; the manifest names the part at that version.
            held = json.loads(place.read_text())
            binding = {name: held[name] for name in stage_execution._JOB_MEMBERS}
            binding.update(job_id="job-a", source_worker_id=held["workers"][0]["worker_id"], project_source={
                "project_uuid": "0f6d2c1e-5b7a-4c3d-9e8f-1a2b3c4d5e6f", "source": value,
                "revision": binding["line_declared_base"]})
            place.write_text(json.dumps(dict(held, schema=stage_execution.MULTI_CONFIG_SCHEMA, job_bindings=[binding])))
            manifest = json.loads(Path(dump, instance_dump.MANIFEST).read_text())
            for part in manifest["parts"]:
                if part["name"] == "deployment.json":
                    part["version"] = stage_execution.MULTI_CONFIG_SCHEMA
            Path(dump, instance_dump.MANIFEST).write_text(json.dumps(manifest))
            return self.resealed(dump)
        absent = os.path.join(self.root, "no-such-project")
        self.assertEqual(self.check(with_source("absent", absent)), [])
        self.assertEqual(self.check(with_source("relative", "relative")), [])
        for at, value in enumerate((15, None, "/dir/../project", "../project")):
            line = self.assertOnly(with_source("bad-" + str(at), value), ("deployment.json", "parts/deployment.json", None,
                                                                         dump_check.REFUSED))
            self.assertIn("tools.stage_execution:held_configuration", line)

    def test_each_wired_owner_refuses_what_it_refuses_at_startup(self):
        """The deployment's pool generation as a word, mail without its mailbox, an AWAY `until` and a last-read time
        that are not absolute UTC (0F8), a temp-space size as text: each
        refused by the owner that reads it at startup, against its part."""
        for at, (part, change, validator) in enumerate((
                ("deployment.json", lambda held: held.update(pool_generation="one"), "tools.stage_execution:held_configuration"),
                ("config/mail.json", lambda held: held.pop("mailbox"), "tools.mail_command:configured"),
                # 0F8: an AWAY notice with a relative time, one set at no real moment, a last read that is a duration.
                ("beside/mail-away.json", lambda held: held.update(until="in 2 days"), "tools.mail_command:read_away"),
                ("beside/mail-away.json", lambda held: held.update(set_at="2026-02-30T00:00:00.000Z"),
                 "tools.mail_command:read_away"),
                ("beside/mail-registry.json", lambda held: held.update(last_read="5m"), "tools.mail_command:registry_file"),
                ("config/worker-temp-space.json", lambda held: held.update(bytes="8 GiB"),
                 "baton_v12.worker_manager.temp_space:configured"))):
            dump = self.copy(part.replace("/", "-") + "-" + str(at))
            place = Path(dump, "parts", part)
            held = json.loads(place.read_text())
            change(held)
            place.write_text(json.dumps(held))
            line = self.assertOnly(self.resealed(dump), (part, "parts/" + part, None, dump_check.REFUSED))
            self.assertIn(validator, line)
        # A linked document goes to no owner: its reader would follow the link.
        dump = self.copy("linked-task")
        task = os.path.join(dump, "parts", "config", "task.json")
        os.rename(task, os.path.join(self.root, "task.json"))
        os.symlink(os.path.join(self.root, "task.json"), task)
        found, _, checked = dump_check.check(dump, table=self.table)
        self.assertIn(("config/task.json", "parts/config/task.json", "type", dump_check.DAMAGED), self.found(found))
        self.assertNotIn(dump_check.REFUSED, {one["violation"] for one in found})
        self.assertIn(("config/task.json", held_version(dump, "config/task.json"),
                       "not checked by its owner: its files are damaged"), checked)

    def test_a_definition_its_owner_does_not_create_names_the_columns(self):
        """A foreign key removed, a uniqueness dropped: compared by the stores' own `JobStore._schema_shape`."""
        cases = (("db/jobs.sqlite3", "table", "stage_allocations", lambda sql: re.sub(r",\s*FOREIGN KEY[^)]*\)[^,)]*REFERENCES[^)]*\)", "", sql, count=1)),
                 ("db/control.sqlite3", "index", "review_line_run", lambda sql: sql.replace("UNIQUE ", "", 1)))
        for part, kind, name, change in cases:
            dump = self.copy(name)
            entries = instance_dump.Dump.read(dump).entries(part)
            changed = [(one, entry, change(sql) if entry == name else sql) for one, entry, sql in entries]
            self.assertNotEqual(changed, entries)
            self.write_schema(dump, part, changed)
            found = self.found(self.check(self.resealed(dump)))
            self.assertEqual([one[:2] + one[3:] for one in found], [(part, "schema.sql " + kind + " " + name,
                                                                     dump_check.WRONG_TYPE)], found)
            self.assertIsNotNone(found[0][2])

    def test_a_store_column_its_owner_does_not_create(self):
        dump = self.copy()
        entries = instance_dump.Dump.read(dump).entries("db/integration.sqlite3")
        table = next(name for kind, name, _ in entries if kind == "table" and name != "meta"
                     and not self.rows(dump, "db/integration.sqlite3", name))
        self.write_schema(dump, "db/integration.sqlite3", [(kind, name, sql.replace("(", "(colour TEXT, ", 1)
                                                            if name == table else sql) for kind, name, sql in entries])
        self.assertOnly(self.resealed(dump), ("db/integration.sqlite3", "schema.sql table " + table, "colour",
                                              dump_check.UNKNOWN_FIELD))

    def test_a_malformed_value_names_its_record_and_field(self):
        for field, value in (("episode", ["text", []]), ("episode", []), ("episode", ["integer", 2 ** 63]),
                             ("episode", ["real", "0x1p99999"])):
            dump = self.copy("value-" + str(len(value)) + str(value[-1:]).replace("/", ""))
            self.edit_row(dump, "db/jobs.sqlite3", "stage_allocations", lambda values: values.update({field: value}))
            found = self.found(self.check(self.resealed(dump)))
            self.assertEqual(len(found), 1, found)
            self.assertEqual(found[0][0::3], ("db/jobs.sqlite3", dump_check.WRONG_TYPE))
            self.assertTrue(found[0][1].startswith("stage_allocations.jsonl line 1 rowid "), found)
            self.assertEqual(found[0][2], field)
            code, out, _ = _cli("instance", "check-dump", dump, "--json")
            self.assertEqual((code, json.loads(out)["valid"]), (1, False))

    def test_a_value_its_owners_constraint_refuses_names_its_field(self):
        """Review r5 #2: a review line's state outside its CHECK, a negative revision -- the field SQLite refused."""
        for field, value in (("state", ["text", "colourful"]), ("revision", ["integer", -1])):
            dump = self.copy("check-" + field)
            self.edit_row(dump, "db/control.sqlite3", "review_lines", lambda values: values.update({field: value}))
            found = self.found(self.check(self.resealed(dump)))
            self.assertEqual(len(found), 1, found)
            self.assertEqual((found[0][0], found[0][2], found[0][3]), ("db/control.sqlite3", field, dump_check.WRONG_TYPE))
            self.assertTrue(found[0][1].startswith("review_lines.jsonl line 1 rowid "), found)

    def test_a_foreign_key_its_ddl_declares_must_resolve(self):
        dump = self.copy()
        rows = self.rows(dump, "db/jobs.sqlite3", "pool_workers")
        self.write_rows(dump, "db/jobs.sqlite3", "pool_workers",
                        [one for one in rows if one["values"]["worker_id"] != ["text", "implementation-worker"]])
        found = self.found(self.check(self.resealed(dump)))
        self.assertIn(("db/jobs.sqlite3", "stage_allocations.jsonl line 1 rowid 1",
                       "generation, worker_id, participant, canonical_principal", dump_check.MISSING), found)
        self.assertEqual({one[3] for one in found}, {dump_check.MISSING})

    def test_sqlite_sequence_by_the_restorers_one_rule(self):
        """`instance_dump.sequence_faults`: a counter only for an AUTOINCREMENT table, as {name, seq} of a text and an
        integer; the Jobs store's `meta` has none. Named by its line and field."""
        for part, row, field in (("db/jobs.sqlite3", {"name": "meta", "seq": 7}, "name"),
                                 ("db/authority.sqlite3", {"name": "work_label_event", "seq": "7"}, "seq")):
            dump = self.copy(part.replace("/", "-"))
            Path(self.place(dump, part), instance_dump.SEQUENCE_FILE).write_bytes(instance_dump._line(row))
            self.assertOnly(self.resealed(dump), (part, "sqlite_sequence.jsonl line 1", field, dump_check.WRONG_TYPE))
        dump = self.copy("counted")
        Path(self.place(dump, "db/authority.sqlite3"), instance_dump.SEQUENCE_FILE).write_bytes(
            instance_dump._line({"name": "work_label_event", "seq": 7}))
        self.assertEqual(self.check(self.resealed(dump)), [])


class TheRoundTrip(Fixture):

    def test_a_difference_no_owner_reads_is_named_by_the_round_trip(self):
        """A row the store takes unchanged but spelled otherwise than the exporter writes it (its keys reordered)."""
        dump = self.copy()
        path = Path(self.place(dump, "db/jobs.sqlite3"), "stage_allocations.jsonl")
        lines = path.read_bytes().split(b"\n")
        row = json.loads(lines[0])
        lines[0] = json.dumps({"values": row["values"], "rowid": row["rowid"]}, separators=(",", ":")).encode()
        path.write_bytes(b"\n".join(lines))
        self.assertOnly(self.resealed(dump), ("db/jobs.sqlite3", "stage_allocations.jsonl line 1 rowid " + str(row["rowid"]),
                                              "values, rowid", dump_check.ROUND_TRIP))

    def test_a_tree_archive_not_as_the_exporter_writes_it(self):
        dump = self.copy()
        archive = os.path.join(dump, "parts", "repo.tar")
        with open(archive, "ab") as out:
            out.write(b"\0" * 10240)                   # a further zero record: the same members, other bytes
        self.assertOnly(self.resealed(dump), ("repo", "parts/repo.tar", "bytes", dump_check.ROUND_TRIP))

    def test_a_tree_header_the_exporter_normalizes(self):
        """An owner name, or a whole-second time beside a different exact one: named by member and header field."""
        for field, change in (("uname", lambda member: setattr(member, "uname", "someone")),
                              ("mtime", lambda member: setattr(member, "mtime", member.mtime + 5))):
            dump = self.copy(field)
            archive = os.path.join(dump, "parts", "repo.tar")
            with tarfile.open(archive) as held:
                members = [(member, held.extractfile(member).read() if member.isreg() else None)
                           for member in held.getmembers()]
            change(members[0][0])
            with tarfile.open(archive, "w", format=tarfile.PAX_FORMAT) as out:
                for member, data in members:
                    out.addfile(member, io.BytesIO(data) if data is not None else None)
            self.assertOnly(self.resealed(dump), ("repo", "parts/repo.tar member " + members[0][0].name, field,
                                                  dump_check.ROUND_TRIP))


class Seal(Fixture):

    def test_a_transform_the_owners_refuse_is_not_sealed_and_one_they_accept_is_sealed_and_import_ready(self):
        """A newer release's dump (SIMULATED: each store's `meta.value` renamed `val`, sealed by that release) is
        refused by the stores' owners and --seal writes nothing. The team's transform back (and a document edit its
        owner accepts) leaves only digests: --seal writes them, the dump validates, opens and converts."""
        dump = self.copy()
        stores = [name for name, part in instance_dump.Dump.read(dump).parts.items() if part["kind"] == instance_dump.STORE]
        self.assertEqual(len(stores), 4)

        def rename(old, new):
            held = instance_dump.Dump.read(dump)
            for part in stores:
                self.write_schema(dump, part, [(kind, name, re.sub(r"\b" + old + r"\b", new, sql) if name == "meta" else sql)
                                               for kind, name, sql in held.entries(part)])
                rows = self.rows(dump, part, "meta")
                for row in rows:
                    row["values"][new] = row["values"].pop(old)
                self.write_rows(dump, part, "meta", rows)
        rename("value", "val")
        self.resealed(dump)
        found = self.check(dump)
        self.assertEqual({one["part"] for one in found}, set(stores))
        self.assertIn(("db/jobs.sqlite3", "schema.sql table meta", "val", dump_check.UNKNOWN_FIELD), self.found(found))
        self.assertIn(("db/jobs.sqlite3", "schema.sql table meta", "value", dump_check.MISSING), self.found(found))
        manifest = Path(dump, instance_dump.MANIFEST).read_bytes()
        code, out, _ = _cli("instance", "check-dump", dump, "--seal")
        self.assertEqual(code, 1)
        self.assertIn("not sealed: " + str(len(found)) + " violation(s) other than a digest", out)
        self.assertEqual(Path(dump, instance_dump.MANIFEST).read_bytes(), manifest)
        # The team's transform into this release's schema, and a task its owner still reads.
        rename("val", "value")
        task = json.loads(Path(dump, "parts", "config", "task.json").read_text())
        Path(dump, "parts", "config", "task.json").write_text(json.dumps(dict(task, instructions="Transformed on purpose.")))
        self.assertEqual({one["violation"] for one in self.check(dump)}, {dump_check.DIGEST})
        code, out, _ = _cli("instance", "check-dump", dump, "--seal", "--json")
        said = json.loads(out)
        self.assertEqual((code, said["valid"], said["violations"]), (0, True, []))
        self.assertEqual(said["sealed"], json.loads(Path(dump, instance_dump.MANIFEST).read_text())["digest"])
        instance_dump.Dump.open(dump)
        # It is this release's dump: only the identity steps after 12.14.16's convert it, unchanged (Job 0GB; step
        # 0K3-identity-1417), and the same dump as 12.14.13 wrote it goes through the whole chain.
        _, applied = instance_convert.convert(dump, os.path.join(self.root, "unchanged"))
        self.assertEqual(applied, instance_dump_fixture.CHAIN_FROM_12_14_13[1:])
        released = instance_dump_fixture.as_schema_20(dump, os.path.join(self.root, "released"))
        _, applied = instance_convert.convert(released, os.path.join(self.root, "converted"))
        self.assertEqual(applied, instance_dump_fixture.CHAIN_FROM_12_14_13)
        self.assertEqual(self.check(os.path.join(self.root, "converted")), [])
        self.assertEqual([one for one in os.listdir(dump) if one.startswith(".")], [])


class ConvertValidatesThroughTheOneCheck(Fixture):

    def test_convert_takes_a_valid_export_and_refuses_an_invalid_one_through_the_same_check(self):
        source = instance_dump_fixture.as_schema_20(DUMP, os.path.join(self.root, "released"))
        with mock.patch.object(dump_check, "check", wraps=dump_check.check) as checked:
            _, applied = instance_convert.convert(source, os.path.join(self.root, "converted"))
        self.assertEqual(applied, instance_dump_fixture.CHAIN_FROM_12_14_13)
        self.assertEqual(checked.call_args.kwargs["table"], instance_convert.registered()[0].accepts)
        self.assertEqual(self.check(os.path.join(self.root, "converted")), [])
        bad = os.path.join(self.root, "bad")
        shutil.copytree(source, bad)
        inputs = json.loads(Path(bad, "parts", "install-inputs.json").read_text())
        Path(bad, "parts", "install-inputs.json").write_text(json.dumps(dict(inputs, colour="blue")))
        self.resealed(bad)
        with self.assertRaises(instance_convert.ConvertRefusal) as caught:
            instance_convert.convert(bad, os.path.join(self.root, "none"))
        self.assertIn("does not pass the dump check for step 0GB-control-21's input (1 violation(s)): "
                      + dump_check.said(dump_check.check(bad, table=instance_convert.registered()[0].accepts)[0][0])
                      + "; nothing was written", str(caught.exception))
        self.assertFalse(os.path.exists(os.path.join(self.root, "none")))
        # DEP-3a R5: the refusal carries the team's two exits.
        self.assertEqual([one["label"] for one in exits.exits_of(caught.exception)], ["1. Start", "2. Retry"])
        self.assertEqual(exits.exits_of(caught.exception), instance_convert.team_exits())


class TheExportersKinds(unittest.TestCase):

    def test_each_part_kind_is_the_exporters(self):
        self.assertEqual(instance_export.part_kind("db/jobs.sqlite3"), instance_dump.STORE)
        self.assertEqual(instance_export.part_kind("beside/creation-requests"), instance_dump.TREE)
        self.assertIsNone(instance_export.part_kind("state/manager.json"))
        self.assertIsNone(instance_export.part_kind("state/credentials"))
        # Job 0FE (DEP-3a first rule): an unfinished intent travels as a document, as a finished one kept as history
        # does; an interrupted publication's staging travels as a tree.
        self.assertEqual(instance_export.part_kind("runtime-upgrade.json"), instance_dump.DOCUMENT)
        self.assertEqual(instance_export.part_kind("upgrade.json"), instance_dump.DOCUMENT)
        self.assertEqual(instance_export.part_kind("publication-staging"), instance_dump.TREE)


if __name__ == "__main__":
    unittest.main()
