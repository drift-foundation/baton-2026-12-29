"""Job 0DY S3: the converter (`tools/instance_convert.py`, `tools/convert_steps/`; DESIGN DEP-3a *Converter*) and the
release tool's build check of its registry (`tools.release.check_conversion`, `_conversion`).

Real SQLite stores (synthetic ones, and the four Baton stores created by their own owners), real dump directories
written and read by the one dump library, under a temporary root. Chains of more than one step use test-only
registries of synthetic steps (labelled as such): this release registers its one step, the control store 20 -> 21 (Job
0GB). No Docker, engine, provider or network.
"""
import contextlib
import importlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from baton_v12.authority.store import Store
from baton_v12.integration.store import IntegrationStore
from baton_v12.job_manager import schema as job_schema
from baton_v12.job_manager.store import JobStore
from baton_v12.worker_manager.store import ControlStore
from tests.tools import instance_dump_fixture, release_fixture
from tools import (bootstrap, build_stamp, convert_steps, instance, instance_convert, instance_dump, release,
                   runtime_upgrade, source_identity, stack_command)
from tools.instance_convert import ConvertRefusal, Step
from tools.instance_dump import Dump, DumpRefusal, DumpWriter

UUID = "0" * 31 + "1"
NOW = "2026-12-27T00:00:00.000Z"
# A release version: fixture data (`release_fixture.EXAMPLES`), never this release's, and never a part's version.
# DEP-3a R8: no part is ever at a release label; an unstamped part is at `instance_dump.UNSTAMPED` (Job 0GB r3: one
# schema version), whichever release exported it.
VERSION = release_fixture.EXAMPLES[0]
LABEL = instance_dump.UNSTAMPED

# -- a SYNTHETIC test-only registry: three releases' tables of one store and one document -----------------------


def table(store, document):
    return {"db/x.sqlite3": {"versions": ["test.store/" + str(store)], "required": True},
            "config/a.json": {"versions": ["test.a/" + str(document)], "required": False}}


TA, TB, TC = table(1, 1), table(2, 2), table(3, 2)


def s1_store(connection, version):
    """1 -> 2: a new empty table, every row and rowid kept, the stamp moved."""
    assert version == "test.store/1", version
    connection.execute("CREATE TABLE refusals (id INTEGER PRIMARY KEY, reason TEXT NOT NULL)")
    connection.execute("UPDATE meta SET value = '2' WHERE key = 'schema_version'")


def s1_document(data, version):
    assert version == "test.a/1", version
    held = json.loads(data)
    held.update(schema="test.a/2", added_by="s1")
    return (json.dumps(held, sort_keys=True) + "\n").encode(), "test.a/2"


def s2_store(connection, version):
    """2 -> 3: needs s1's table, so it proves the order of the chain."""
    assert version == "test.store/2", version
    connection.execute("ALTER TABLE refusals ADD COLUMN note TEXT")
    connection.execute("UPDATE meta SET value = '3' WHERE key = 'schema_version'")


S1 = Step("s1", None, TA, TB, {"db/x.sqlite3": s1_store}, {"config/a.json": s1_document})
S2 = Step("s2", "s1", TB, TC, {"db/x.sqlite3": s2_store}, {})


class Fixture(unittest.TestCase):
    def setUp(self):
        held = tempfile.TemporaryDirectory(prefix="v12-instance-convert-")
        self.addCleanup(held.cleanup)
        self.root = held.name
        self.instance = self.place("instance")
        os.mkdir(self.instance)

    def place(self, name):
        return os.path.join(self.root, name)

    def connect(self, path):
        connection = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(connection.close)
        return connection

    def synthetic_store(self, name, version=1):
        path = self.place(name)
        connection = self.connect(path)
        connection.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        connection.executemany("INSERT INTO meta VALUES (?, ?)", [("store_kind", "test.store"), ("schema_version", str(version))])
        connection.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT)")
        connection.executemany("INSERT INTO items (id, label) VALUES (?, ?)", [(3, "three"), (7, "seven"), (9, None)])
        connection.execute("DELETE FROM items WHERE id = 7")
        if version >= 2:        # what s1 adds
            connection.execute("CREATE TABLE refusals (id INTEGER PRIMARY KEY, reason TEXT NOT NULL)")
        return path

    def document(self, name, value):
        path = self.place(name)
        with open(path, "w") as out:
            json.dump(value, out, sort_keys=True)
        return path

    def dump(self, name, stores=(), documents=(), trees=()):
        """A dump written by the one dump library: stores [(part, database)], documents [(part, file)], trees
        [(part, directory, version)]."""
        with DumpWriter.create(self.place(name), outside=self.instance, again=["export", "--output", "FILE"]) as writer:
            for part, path in stores:
                connection = sqlite3.connect("file:" + path + "?mode=ro", uri=True)
                try:
                    writer.add_store(part, connection, source=part)
                finally:
                    connection.close()
            for part, path in documents:
                with open(path, "rb") as held:
                    data = held.read()
                writer.add_document(part, path, source=part, version=instance_dump.document_version(data, part) or LABEL)
            for part, root, version in trees:
                writer.add_tree(part, root, source=part, version=version)
            writer.finish(identity={"exported_at": NOW, "destination": self.instance}, exporter="the exporter's stamp")
        return self.place(name)

    def synthetic_dump(self, name="input", store=1, document=1):
        return self.dump(name, [("db/x.sqlite3", self.synthetic_store(name + ".sqlite3", store))],
                         [("config/a.json", self.document(name + ".json", {"schema": "test.a/" + str(document), "keep": [1, 2]}))])

    def digest_tree(self, directory):
        """{relative path: (mode, sha256)} of every file under `directory` (`source_identity.digest_file`)."""
        return {os.path.relpath(os.path.join(here, one), directory): (os.stat(os.path.join(here, one)).st_mode,
                                                                      source_identity.digest_file(os.path.join(here, one)))
                for here, _, names in os.walk(directory) for one in names}

    def restored(self, dump, part):
        connection = self.connect(self.place("restored-" + str(len(os.listdir(self.root))) + ".sqlite3"))
        dump.restore_store(part, connection)
        return connection

    def refused(self, call, *needles):
        with self.assertRaises(ConvertRefusal) as caught:
            call()
        for needle in needles:
            self.assertIn(needle, str(caught.exception))
        return str(caught.exception)


class TheChain(Fixture):
    def test_a_two_step_synthetic_chain_composes_in_order_and_keeps_every_row_and_rowid(self):
        source = self.synthetic_dump()
        before = self.digest_tree(source)
        manifest, applied = instance_convert.convert(source, self.place("output"), steps=[S1, S2], table=TC)
        self.assertEqual(applied, ["s1", "s2"])
        converted = Dump.open(self.place("output"))          # every digest of the new dump verifies
        self.assertEqual(converted.manifest, manifest)
        self.assertEqual(converted.versions, {"db/x.sqlite3": "test.store/3", "config/a.json": "test.a/2"})
        self.assertEqual(converted.converted, ["s1", "s2"])
        self.assertEqual(converted.identity, Dump.open(source).identity)
        self.assertEqual(converted.manifest["exporter"], "the exporter's stamp")
        store = self.restored(converted, "db/x.sqlite3")
        self.assertEqual(store.execute("SELECT rowid, id, label FROM items ORDER BY rowid").fetchall(),
                         [(3, 3, "three"), (9, 9, None)])
        self.assertEqual([row[1] for row in store.execute("PRAGMA table_info(refusals)")], ["id", "reason", "note"])
        self.assertEqual(store.execute("SELECT count(*) FROM refusals").fetchone(), (0,))
        self.assertEqual(json.loads(converted.read_document("config/a.json")),
                         {"schema": "test.a/2", "keep": [1, 2], "added_by": "s1"})
        # The input is only read, and no scratch is left behind.
        self.assertEqual(self.digest_tree(source), before)
        self.assertEqual([one for one in os.listdir(self.root) if ".convert-" in one], [])

    def test_the_earliest_fitting_step_starts_the_chain(self):
        source = self.synthetic_dump(store=2, document=2)
        _, applied = instance_convert.convert(source, self.place("output"), steps=[S1, S2], table=TC)
        self.assertEqual(applied, ["s2"])
        converted, held = Dump.open(self.place("output")), Dump.open(source)
        self.assertEqual(converted.versions["db/x.sqlite3"], "test.store/3")
        # A part no applied step changes is copied byte for byte.
        self.assertEqual(converted.part("config/a.json"), held.part("config/a.json"))
        self.assertEqual(converted.read_document("config/a.json"), held.read_document("config/a.json"))

    def test_a_dump_at_this_builds_table_that_fits_no_step_input_is_a_gap(self):
        """A dump enters the chain only through a registered step's input (DEP-3a); this build's own table alone
        admits none."""
        source = self.synthetic_dump(store=3, document=2)
        self.refused(lambda: instance_convert.convert(source, self.place("output"), steps=[S1, S2], table=TC),
                     "fits no registered step's input table", "nothing was written")
        self.assertFalse(os.path.exists(self.place("output")))

    def test_a_step_whose_document_bytes_lack_the_stamp_it_says_refuses(self):
        def emptied(data, version):
            return b"{}", "test.a/2"
        source = self.synthetic_dump()
        self.refused(lambda: instance_convert.convert(source, self.place("output"),
                                                      steps=[S1._replace(documents={"config/a.json": emptied}), S2], table=TC),
                     "step s1 says the part config/a.json is at test.a/2, but its bytes are stamped None")
        self.assertFalse(os.path.exists(self.place("output")))

    def test_a_step_whose_document_bytes_carry_another_stamp_than_it_says_refuses(self):
        def unstamped(data, version):
            return data, "test.a/2"            # says /2, the bytes still say /1
        source = self.synthetic_dump()
        listing = sorted(os.listdir(self.root))
        self.refused(lambda: instance_convert.convert(source, self.place("output"),
                                                      steps=[S1._replace(documents={"config/a.json": unstamped}), S2], table=TC),
                     "step s1 says the part config/a.json is at test.a/2, but its bytes are stamped test.a/1",
                     "nothing was written")
        self.assertEqual(sorted(os.listdir(self.root)), listing)

    def test_a_null_exporter_stamp_stays_null(self):
        source = self.synthetic_dump()
        held = Dump.open(source)
        with DumpWriter.create(self.place("null"), outside=self.instance, again=["x", "FILE"]) as writer:
            for name in held.parts:
                writer.copy_part(held, name)
            writer.finish(identity=held.identity, exporter=None)
        manifest, _ = instance_convert.convert(self.place("null"), self.place("output"), steps=[S1, S2], table=TC)
        self.assertIsNone(manifest["exporter"])

    def test_an_intermediate_result_that_does_not_fit_the_next_steps_input_refuses_and_writes_nothing(self):
        def stray(data, version):
            return json.dumps(dict(json.loads(data), schema="test.a/9")).encode(), "test.a/9"
        bad = S1._replace(documents={"config/a.json": stray})
        source = self.synthetic_dump()
        listing = sorted(os.listdir(self.root))
        self.refused(lambda: instance_convert.convert(source, self.place("output"), steps=[bad, S2], table=TC),
                     "step s1's result does not fit step s2's input table", "config/a.json is at test.a/9",
                     "accepts test.a/2", "nothing was written")
        self.assertEqual(sorted(os.listdir(self.root)), listing)          # no output, no scratch left behind
        # And the last step's result is checked against this build's own table.
        claims = S2._replace(produces=table(3, 3))
        self.refused(lambda: instance_convert.convert(source, self.place("output"), steps=[S1, claims], table=table(3, 3)),
                     "step s2's result does not fit this build's acceptance table", "config/a.json is at test.a/2")
        self.assertEqual(sorted(os.listdir(self.root)), listing)

    def test_a_dump_at_an_unregistered_map_fails_naming_the_gap_and_writes_nothing(self):
        source = self.synthetic_dump(name="old", store=0)
        listing = sorted(os.listdir(self.root))
        said = self.refused(lambda: instance_convert.convert(source, self.place("output"), steps=[S1, S2], table=TC),
                            "fits no registered step's input table", "nearest, step s1's",
                            "db/x.sqlite3 is at test.store/0", "accepts test.store/1", "nothing was written")
        self.assertIn("the releases before the first step", said)
        self.assertEqual(sorted(os.listdir(self.root)), listing)
        # A part no row names, and an absent required part, are named too.
        stray = self.dump("stray", [("db/x.sqlite3", self.synthetic_store("stray.sqlite3"))],
                          [("config/b.json", self.document("b.json", {"schema": "test.b/1"}))])
        self.refused(lambda: instance_convert.convert(stray, self.place("output"), steps=[S1, S2], table=TC),
                     "config/b.json is at test.b/1, which no row of the table names")
        lacking = self.dump("lacking", [], [("config/a.json", self.document("lacking.json", {"schema": "test.a/1"}))])
        self.refused(lambda: instance_convert.convert(lacking, self.place("output"), steps=[S1, S2], table=TC),
                     "db/x.sqlite3 is absent, and it is required")

    def test_the_output_is_a_new_dump_outside_the_input(self):
        source = self.synthetic_dump()
        os.mkdir(self.place("taken"))
        for output, needle in ((self.place("taken"), "already exists"), (os.path.join(source, "inner"), "inside")):
            with self.assertRaises(command_errors_refusal()) as caught:
                instance_convert.convert(source, output, steps=[S1, S2], table=TC)
            self.assertIn(needle, str(caught.exception))

    def test_a_changed_byte_of_the_input_refuses_before_anything_is_written(self):
        """The input is validated by THE dump check (`dump_check.check`, as `instance check-dump`): a changed byte is a
        digest mismatch, named by part and field; a row its store does not take is named by record and field."""
        source = self.synthetic_dump()
        with open(os.path.join(source, "parts", "config", "a.json"), "ab") as out:
            out.write(b" ")
        self.refused(lambda: instance_convert.convert(source, self.place("output"), steps=[S1, S2], table=TC),
                     "does not pass the dump check for step s1's input (1 violation(s)): part config/a.json, record "
                     "parts/config/a.json, field bytes, sha256: digest mismatch", "nothing was written")
        self.assertFalse(os.path.exists(self.place("output")))
        items = os.path.join(self.synthetic_dump("extra"), "parts", "db", "x.sqlite3", "items.jsonl")
        with open(items, "ab") as out:
            out.write(b'{"rowid":12,"values":{"id":["integer",12],"label":["text","x"],"colour":["text","red"]}}\n')
        said = self.refused(lambda: instance_convert.convert(self.place("extra"), self.place("output"), steps=[S1, S2],
                                                             table=TC),
                            "part db/x.sqlite3, record items.jsonl line 3 rowid 12, field colour: wrong type")
        self.assertIn("digest mismatch", said)
        self.assertFalse(os.path.exists(self.place("output")))
        # Review r4 #10: an integer beyond SQLite's 64 bits is a violation of its record and field, not an exception.
        items = os.path.join(self.synthetic_dump("overflow"), "parts", "db", "x.sqlite3", "items.jsonl")
        with open(items, "ab") as out:
            out.write(b'{"rowid":12,"values":{"id":["integer",12],"label":["integer",9223372036854775808]}}\n')
        self.refused(lambda: instance_convert.convert(self.place("overflow"), self.place("output"), steps=[S1, S2],
                                                      table=TC),
                     "part db/x.sqlite3, record items.jsonl line 3 rowid 12, field label: wrong type")
        self.assertFalse(os.path.exists(self.place("output")))

    def test_copy_part_refuses_a_part_changed_after_its_dump_was_opened(self):
        source = Dump.open(self.synthetic_dump())
        with open(os.path.join(source.path, "parts", "config", "a.json"), "ab") as out:
            out.write(b" ")
        with self.assertRaises(DumpRefusal) as caught:
            with DumpWriter.create(self.place("copy"), outside=self.instance, again=["x", "FILE"]) as writer:
                writer.copy_part(source, "config/a.json")
        self.assertIn("changed since the dump was opened", str(caught.exception))
        self.assertFalse(os.path.exists(self.place("copy")))


def command_errors_refusal():
    from tools import command_errors
    return command_errors.CommandRefusal


def identities():
    """Synthetic: two identity steps, then a step to TB -- every table but the last equal."""
    return [Step("i0", None, TA, TA, {}, {}), Step("i1", "i0", TA, TA, {}, {}), Step("s", "i1", TA, TB, {}, {})]


class TheRegistry(Fixture):

    def test_a_missing_intermediate_identity_step_refuses_at_convert_naming_the_two_releases(self):
        i0, _, s = identities()
        instance_convert.check_registry(identities(), TB)
        self.assertEqual(i0.produces, s.accepts)          # the tables alone would match across the gap
        source = self.synthetic_dump()
        self.refused(lambda: instance_convert.convert(source, self.place("output"), steps=[i0, s], table=TB),
                     "no step between the release of step i0 and the release of step i1", "step s comes from")
        self.assertFalse(os.path.exists(self.place("output")))
        # The first step comes from no step, and each later one from the one before it.
        self.refused(lambda: instance_convert.check_registry([s], TB), "between the releases before the first step and "
                     "the release of step i1")
        self.refused(lambda: instance_convert.check_registry([i0, i0], TA), "twice")

    def test_a_broken_table_link_and_a_wrong_last_table_refuse(self):
        i0, i1, s = identities()
        self.refused(lambda: instance_convert.check_registry([i0, i1._replace(accepts=TB, produces=TB), s], TB),
                     "step i1's input table is not step i0's output table")
        self.refused(lambda: instance_convert.check_registry([i0, i1, s], TC), "ends at the release of step s",
                     "not this build's acceptance table")
        self.refused(lambda: instance_convert.check_registry([], TC), "has no step")

    def test_this_release_registers_its_one_step_to_this_builds_table(self):
        """12.14.16's step (Job 0GB) accepts this build's table with the control store at 20 and the receipts' earlier
        unstamped form, which it stamps (Job 0DY S5 review r2 #9); the next release's one step (0K3-identity-1417) is the identity on that table,
        which is this build's (no store or document version changed), and converts nothing."""
        steps = instance_convert.registered()
        table = instance_convert.acceptance_table()
        self.assertEqual([one.id for one in steps], [module.ID for module, _ in convert_steps.REGISTRY])
        self.assertEqual([one.id for one in steps], instance_dump_fixture.CHAIN_FROM_12_14_13)
        identity = steps[-1]
        self.assertEqual((identity.comes_from, identity.accepts, identity.produces, identity.stores, identity.documents),
                         ("0GB-control-21", table, table, {}, {}))
        control_step = next(one for one in steps if one.id == "0GB-control-21")
        control = instance.layout("")["control_store"]
        receipts = {"worker-image-*.json", "pool-policy-*.json"}
        # Job 0EI slice 6: the same step writes the instance's place documents relative to it (their versions kept).
        places = {"deployment.json", "install-inputs.json", "bootstrap.json"}
        # ... and adds its marker to each store's `meta` (DB-9 item 7); no record of any store is rewritten.
        layout = instance.layout("")
        stores = sorted(layout[key] for key in ("control_store", "job_store", "authority_store"))
        self.assertEqual((control_step.produces, sorted(control_step.stores), set(control_step.documents)), (table, stores, receipts | places))
        self.assertTrue(control_step.with_identity)
        # Job 0GB: the control store's version moves (20 -> 21); the receipts' unstamped form is stamped.
        self.assertEqual({name: row for name, row in control_step.accepts.items() if control_step.produces[name] != row},
                         {control: {"versions": ["baton.v12.python.worker-manager/20"], "required": True},
                          **{name: dict(table[name], versions=sorted(table[name]["versions"] + [LABEL])) for name in receipts}})
        instance_convert.check_registry(steps, table)       # one chain, its frozen digests held

    def test_a_store_ddl_changed_under_a_released_version_refuses(self):
        """Job 0GB, the scan: every store of this build still at a version a registered step's input accepts has
        exactly the DDL that release served it with (`ACCEPTS_DDL`); a changed DDL at the same version refuses the
        registry (and so the release build and every conversion), naming the store and the fix."""
        from types import SimpleNamespace
        from baton_v12.worker_manager import schema as control
        steps = instance_convert.registered()
        instance_convert.check_released_ddl(steps)
        frozen = {version for step in steps for version in step.accepts_ddl}
        held = {instance_convert.store_version(module) for _, module in instance_convert.store_modules()}
        # authority, jobs and integration unchanged since 12.14.13; the control store at 21 since 12.14.16 (frozen by
        # step 0K3-identity-1417).
        self.assertEqual(len(frozen & held), 4)
        # The 0G4 defect: this build's control DDL (rule B) at the released version 20.
        part = instance.layout("")["control_store"]
        unbumped = SimpleNamespace(__name__=control.__name__, STORE_KIND=control.STORE_KIND, SCHEMA_VERSION=20,
                                   SCHEMA=control.SCHEMA)
        self.refused(lambda: instance_convert.check_released_ddl(steps, {part: unbumped}),
                     "the store " + part + " is at baton.v12.python.worker-manager/20, whose DDL differs",
                     "raise baton_v12.worker_manager.schema.SCHEMA_VERSION", "v12/python/tools/convert_steps")
        self.refused(lambda: instance_convert.check_registry(
            [step._replace(accepts_ddl=dict(step.accepts_ddl, **{instance_convert.store_version(control): "0" * 64}))
             for step in steps], instance_convert.acceptance_table()), "whose DDL differs")
        # Near misses: a comment or spacing is no change; a bumped version is not a released one.
        from baton_v12.authority import schema as authority
        spaced = SimpleNamespace(__name__=authority.__name__, STORE_KIND=authority.STORE_KIND,
                                 SCHEMA_VERSION=authority.SCHEMA_VERSION, SCHEMA="-- a comment\n" + authority.SCHEMA.replace(" (", "  ("))
        instance_convert.check_released_ddl(steps, {"db/authority.sqlite3": spaced})
        instance_convert.check_released_ddl(steps, {part: control})
        changed = SimpleNamespace(**dict(vars(spaced), SCHEMA=authority.SCHEMA + "\nCREATE TABLE stray (x TEXT);"))
        # Review r1 EDGE: a step whose input accepts a store version without freezing its DDL refuses.
        unpinned = [step._replace(accepts_ddl={version: digest for version, digest in step.accepts_ddl.items()
                                               if version != "baton.v12.python.job-manager/20"}) for step in steps]
        self.refused(lambda: instance_convert.check_released_ddl(unpinned), "accepts the store db/jobs.sqlite3 at "
                     "baton.v12.python.job-manager/20, whose DDL it does not freeze")
        # Review r2 EDGE: a placeholder is no digest.
        for placeholder in (None, "", "sha256:" + "0" * 64):
            held = [step._replace(accepts_ddl=dict(step.accepts_ddl, **{"baton.v12.python.job-manager/20": placeholder}))
                    for step in steps]
            self.refused(lambda: instance_convert.check_released_ddl(held), "whose DDL it does not freeze")
        self.refused(lambda: instance_convert.check_released_ddl(steps, {"db/authority.sqlite3": changed}), "whose DDL differs")

    def test_the_registry_refuses_an_edited_earlier_step(self):
        module, digest = convert_steps.REGISTRY[0]
        edited = Path(self.place("edited"))
        edited.mkdir()
        (edited / "edited_step.py").write_bytes(Path(module.__file__).read_bytes() + b"# edited\n")
        sys.path.insert(0, str(edited))
        self.addCleanup(sys.path.remove, str(edited))
        self.addCleanup(sys.modules.pop, "edited_step", None)
        step = instance_convert.step_of(importlib.import_module("edited_step"), digest)
        self.refused(lambda: instance_convert.check_registry([step], step.produces), "is not the source the registry froze",
                     "never edited")
        # The unedited source passes under the same frozen digest; a frozen build relies on its build's check.
        instance_convert.check_frozen(instance_convert.step_of(module, digest))
        with mock.patch.object(stack_command, "frozen", return_value=True):
            instance_convert.check_frozen(step)

    def test_a_registry_record_names_each_step_and_this_builds_table(self):
        steps = identities()
        record = instance_convert.registry_record(steps, TB)
        self.assertEqual(record["steps"], [{"id": "i0", "comes_from": None, "sha256": None},
                                           {"id": "i1", "comes_from": "i0", "sha256": None},
                                           {"id": "s", "comes_from": "i1", "sha256": None}])
        self.assertEqual((record["last"], record["first_accepts"], record["table"]), ("s", TA, TB))


class AcceptanceTables(Fixture):
    def least(self, table, **chosen):
        """A versions map with every required part at its first accepted version, then `chosen`."""
        versions = {name: row["versions"][0] for name, row in table.items() if row["required"]}
        versions.update(chosen)
        return {name: version for name, version in versions.items() if version is not None}

    def test_this_builds_table_is_computed_per_part_not_one_map(self):
        table = instance_convert.acceptance_table()
        layout = instance.layout("")
        self.assertEqual(table["deployment.json"], {"versions": sorted([bootstrap.ONE_JOB_SCHEMA, bootstrap.MULTI_JOB_SCHEMA]),
                                                    "required": True})
        self.assertEqual(table[layout["job_store"]], {"versions": [job_schema.STORE_KIND + "/" + str(job_schema.SCHEMA_VERSION)],
                                                      "required": True})
        self.assertFalse(table["config/mail.json"]["required"])
        # A dump without mail fits; a deployment at either current variant fits; a third variant does not.
        for variant in (bootstrap.ONE_JOB_SCHEMA, bootstrap.MULTI_JOB_SCHEMA):
            self.assertTrue(instance_convert.fits(table, self.least(table, **{"deployment.json": variant})))
        self.assertNotIn("config/mail.json", self.least(table))
        third = bootstrap.MULTI_JOB_SCHEMA.rsplit("/", 1)[0] + "/3"
        self.assertEqual(instance_convert.misfits(table, self.least(table, **{"deployment.json": third})),
                         [("deployment.json", third, table["deployment.json"]["versions"])])
        # A required part that is absent does not fit.
        self.assertEqual(instance_convert.misfits(table, self.least(table, **{"instance-identity.json": None})),
                         [("instance-identity.json", None, table["instance-identity.json"]["versions"])])

    def test_pattern_rows_match_within_one_component_and_unstamped_parts_take_one_schema_version(self):
        table = instance_convert.acceptance_table()
        task = table["config/task.json"]["versions"][0]
        self.assertTrue(instance_convert.fits(table, self.least(table, **{"config/task-0a1b.json": task})))
        self.assertFalse(instance_convert.fits(table, self.least(table, **{"config/task-0a/b.json": task})))
        journal = "carried-attempts.jsonl"
        self.assertTrue(instance_convert.fits(table, self.least(table, **{journal: LABEL})))
        # Near misses (review r1 #9, DEP-3a R8; Job 0GB r3): every release label -- this build's, an earlier or later
        # release's, a staged or dev build's (what earlier dev exporters wrote) -- a bare version, another unstamped
        # version, an undeclared schema stamp and a stray space or case.
        own = build_stamp.stamped(observe=False)["version"]
        later = "12.%d.0" % (int(own.split(".")[1]) + 1)
        for near in ("release " + own, "release " + VERSION, "release " + later, "release dev build",
                     "release staged 20261227T000000Z-baton-0123abcd", "release label", VERSION,
                     "baton.v12.unstamped/2", "baton.v12.carried-attempts/1", LABEL + " ", LABEL.upper()):
            self.assertFalse(instance_convert.fits(table, self.least(table, **{journal: near})), near)

    def test_history_records_take_their_declared_versions_only(self):
        """Review r2 #8: history has runtime readers, so each record takes the versions its owner writes, or the
        `instance_dump.UNSTAMPED` where it is unstamped -- never any version, never a release label."""
        from tools import authority_conversion, instance_maintenance, job_store_conversion
        from baton_v12.job_manager import documents
        table = instance_convert.acceptance_table()
        declared = {"db/jobs.sqlite3.to-19.json": job_store_conversion.RECORD_SCHEMA,
                    "db/jobs.sqlite3.to-19.status.json": documents.STATUS_SCHEMA,
                    "db/authority.sqlite3.to-10.json": authority_conversion.RECORD_SCHEMA,
                    "db/jobs.sqlite3.schema-18": LABEL, "upgrade.json": instance_maintenance.UPGRADE_SCHEMA,
                    "upgrade-superseded-op1.json": instance_maintenance.UPGRADE_SCHEMA,
                    "upgrade-settled-status.json": documents.MANUAL_STATUS_SCHEMA,
                    "upgrade-worker-images.json": LABEL, "worker-image-0a1b.json": "baton.v12.worker-image-receipt/1",
                    "pool-policy-0a1b.json": "baton.v12.pool-policy-receipt/1"}
        for name, version in declared.items():
            self.assertTrue(instance_convert.fits(table, self.least(table, **{name: version})), name)
            for wrong in (version.rsplit("/", 1)[0] + "/999", "release " + VERSION):
                self.assertFalse(instance_convert.fits(table, self.least(table, **{name: wrong})), (name, wrong))
        # Review r2 #9 (DEP-3a R8): a receipt's earlier unstamped form is not current; the converter stamps it.
        for name in ("worker-image-0a1b.json", "pool-policy-0a1b.json"):
            self.assertFalse(instance_convert.fits(table, self.least(table, **{name: LABEL})), name)

    def test_the_table_names_the_exporters_parts(self):
        """Carried history and the directories the exporter carries whole are rows (review r1 #4, C-b)."""
        table = instance_convert.acceptance_table()
        for name in ("carried-attempts.jsonl", "db/jobs.sqlite3.to-19.json", "db/jobs.sqlite3.to-19.status.json",
                     "db/authority.sqlite3.schema-9", "state/launch", "workers", "repo", "config/templates",
                     "accepted-bases", "upgrade-settled-status.json", "beside/worker-images.json", "beside/creation-requests"):
            self.assertIsNotNone(instance_convert.row_of(table, name)[1], name)
        self.assertEqual(instance_convert.row_of(table, "state/launch/w1"), (None, None))

    def test_a_table_is_checked_before_use(self):
        self.refused(lambda: instance_convert.check_table({"config/*.json": {"versions": ["v/1"], "required": True}}, "t"),
                     "is a pattern, so it cannot be required")
        self.refused(lambda: instance_convert.check_table({"a": {"versions": ["v/2", "v/1"], "required": False}}, "t"),
                     "sorted versions")
        self.refused(lambda: instance_convert.check_table({"../a": {"versions": ["v/1"], "required": False}}, "t"),
                     "not a part name")
        self.refused(lambda: instance_convert.row_of({"a/*": {}, "*/b": {}}, "a/b"), "matches the rows */b, a/*")


    def test_a_history_journal_spanning_versions_is_accepted_at_the_unstamped_version(self):
        """Job 0FE (review r1 concern): an upgrade or conversion history journal whose lines span versions has no single
        stamp, so the export gives it `instance_dump.UNSTAMPED` (DEP-3a R8, never a release label), which its row
        accepts (as for a uniform one, its stamp); its stamp check passes too. A stamp no row names still misfits (near
        miss)."""
        from tools import job_store_conversion, runtime_upgrade
        table = instance_convert.acceptance_table()
        label = instance_dump.UNSTAMPED
        for name, stamp in ((runtime_upgrade.HISTORY, runtime_upgrade.SCHEMA),
                            (job_store_conversion.HISTORY, job_store_conversion.RECORD_SCHEMA)):
            mixed = ('{"schema": "' + stamp + '"}\n{"schema": "an.earlier/0"}\n').encode()
            self.assertIsNone(instance_dump.document_version(mixed, name))
            _pattern, row = instance_convert.row_of(table, name)
            self.assertTrue(instance_convert.accepts(row, label), name)
            self.assertTrue(instance_convert.accepts(row, stamp), name)
            self.assertFalse(instance_convert.accepts(row, "an.earlier/0"), name)
            self.assertIsNone(instance_convert.stamp_contradiction(name, mixed, label))


class TheStepOnBatonStores(Fixture):
    """The registered step over a dump of the four Baton stores, created by their owners (0 `review_lines` rows), and
    every required document at this build's versions, its control store as release 12.14.13 wrote it
    (`instance_dump_fixture.as_schema_20`; Job 0GB)."""

    @classmethod
    def setUpClass(cls):
        """A real installed instance's export: its documents an owner validates are taken from it as their owners
        wrote them (`instance_dump_fixture`), never made up here."""
        cls.exported = tempfile.TemporaryDirectory(prefix="v12-convert-export-")
        cls.real = instance_dump.Dump.read(instance_dump_fixture.installed_export(cls.exported.name))

    @classmethod
    def tearDownClass(cls):
        cls.exported.cleanup()

    def baton_dump(self, name="input", replacing=()):
        stores = []
        Store.create(self.place(name + "-authority.sqlite3"), authority_uuid=UUID).close()
        stores.append((os.path.relpath(instance.layout("")["authority_store"]), self.place(name + "-authority.sqlite3")))
        for key, opener, file, extra in (("job_store", JobStore, "jobs.sqlite3", {"authority_uuid": UUID}),
                                         ("control_store", ControlStore, "control.sqlite3", {}),
                                         ("integration_store", IntegrationStore, "integration.sqlite3", {})):
            opener.open(self.place(name + "-" + file), incarnation="fixture", clock=lambda: NOW, **extra).close()
            stores.append((os.path.relpath(instance.layout("")[key]), self.place(name + "-" + file)))
        table = instance_convert.acceptance_table()
        documents = [(part, os.path.join(self.real.path, instance_dump.entry_of(self.real.part(part))))
                     for part, row in sorted(table.items()) if row["required"] and not part.startswith("db/")]
        # Carried history as its owner journals it (`runtime_upgrade.carry`, in the real export).
        documents.append((runtime_upgrade.CARRIED_JOURNAL, os.path.join(self.real.path, instance_dump.entry_of(
            self.real.part(runtime_upgrade.CARRIED_JOURNAL)))))
        documents = [one for one in documents if one[0] not in dict(replacing)] + list(replacing)
        # Trees as the exporter versions them: a marker's stamp, else `instance_dump.UNSTAMPED`.
        repo = Path(self.place(name + "-repo-tree"))
        (repo / "data").mkdir(parents=True)
        (repo / "data" / "file").write_text("carried\n")
        dev = LABEL
        return self.dump(name, stores, documents, [("repo", str(repo), dev), ("state/launch", str(repo), dev)])

    def released_dump(self, name="input", replacing=()):
        """`baton_dump` as release 12.14.13 wrote it: its control store at schema 20."""
        return instance_dump_fixture.as_schema_20(self.baton_dump(name + "-21", replacing), self.place(name))

    def test_a_document_fits_by_its_actual_stamp_against_the_steps_declared_forms(self):
        """Review r3 #8, one rule for every stamped family: both /1 receipts convert as they are, and their earlier
        unstamped form is stamped by the registered step (review r2 #9, DEP-3a R8; `0GB-control-21` since the 14.15
        join), its record otherwise unchanged; an
        undeclared stamp, an unstamped document of a family with no earlier form, and a manifest version its bytes
        contradict refuse, naming the document and writing nothing."""
        receipts = {"worker-image-0a1b.json": "baton.v12.worker-image-receipt/1",
                    "pool-policy-0a1b.json": "baton.v12.pool-policy-receipt/1"}
        good = [(name, self.document("good-" + name, {"schema": schema, "selection": {}})) for name, schema in receipts.items()]
        _, applied = instance_convert.convert(self.released_dump("stamped", good), self.place("output"))
        self.assertEqual(applied, instance_dump_fixture.CHAIN_FROM_12_14_13)
        self.assertEqual({name: Dump.open(self.place("output")).versions[name] for name in receipts}, receipts)
        earlier = [(name, self.document("earlier-" + name, {"selection": {"worker": "w1"}, "before": []})) for name in receipts]
        unstamped = self.released_dump("unstamped", earlier)
        self.assertEqual({name: Dump.open(unstamped).versions[name] for name in receipts}, dict.fromkeys(receipts, LABEL))
        _, applied = instance_convert.convert(unstamped, self.place("stamped-output"))
        self.assertEqual(applied, instance_dump_fixture.CHAIN_FROM_12_14_13)
        output = Dump.open(self.place("stamped-output"))
        self.assertEqual({name: output.versions[name] for name in receipts}, receipts)
        for name, schema in receipts.items():
            self.assertEqual(json.loads(output.read_document(name)), {"schema": schema, "selection": {"worker": "w1"}, "before": []})
        # Review r3: only a JSON object with no schema member is stamped. Another schema value, a list, null and bytes
        # that are not JSON are each said `unstamped` by the dump, and each refuses naming the part, with the team's
        # exits, writing nothing -- never a rewrite, never a raw exception.
        from baton_v12 import exits
        raw = Path(self.place("not-json"))
        raw.write_bytes(b"{not json")
        for at, path in enumerate((self.document("numeric", {"schema": 999, "selection": {}}), self.document("list", []),
                                   self.document("null", None), str(raw))):
            dumped = self.released_dump("odd" + str(at), [("pool-policy-0a1b.json", path)])
            self.assertEqual(Dump.open(dumped).versions["pool-policy-0a1b.json"], LABEL)
            with self.assertRaises(ConvertRefusal) as caught:
                instance_convert.convert(dumped, self.place("odd-output"))
            self.assertIn("step 0GB-control-21 refuses the part pool-policy-0a1b.json: it is not a receipt written before "
                          "its stamp", str(caught.exception))
            self.assertIn("nothing was written", str(caught.exception))
            self.assertEqual(exits.exits_of(caught.exception)[-2:], instance_convert.team_exits())
            self.assertFalse(os.path.exists(self.place("odd-output")))
        cases = [([("worker-image-0a1b.json", self.document("w999", {"schema": "baton.v12.worker-image-receipt/999"}))],
                  "worker-image-0a1b.json is at baton.v12.worker-image-receipt/999"),
                 ([("pool-policy-0a1b.json", self.document("p999", {"schema": "baton.v12.pool-policy-receipt/999"}))],
                  "pool-policy-0a1b.json is at baton.v12.pool-policy-receipt/999"),
                 ([("upgrade.json", self.document("unstamped-upgrade", {"phase": "complete"}))],
                  "upgrade.json is at " + LABEL)]
        for at, (documents, needle) in enumerate(cases):
            self.refused(lambda: instance_convert.convert(self.released_dump("bad" + str(at), documents), self.place("none")),
                         needle, "nothing was written")
            self.assertFalse(os.path.exists(self.place("none")))
        # A manifest version the bytes contradict refuses (the dump check's "unknown schema version"): the document's
        # bytes are edited and the dump resealed with the library's own digest writer.
        lying = self.released_dump("lying", good)
        Path(lying, "parts", "pool-policy-0a1b.json").write_text(json.dumps({"schema": "baton.v12.pool-policy-receipt/999"}))
        instance_dump.seal(lying)
        self.refused(lambda: instance_convert.convert(lying, self.place("none")),
                     "part pool-policy-0a1b.json, record MANIFEST.json, field version: unknown schema version (the part "
                     "pool-policy-0a1b.json is at baton.v12.pool-policy-receipt/1, but its bytes are stamped "
                     "baton.v12.pool-policy-receipt/999)")
        self.assertFalse(os.path.exists(self.place("none")))

    def test_pending_intents_travel_unchanged_beside_receipts_the_step_stamps(self):
        """J15A review r2 item 8 / C-c: an unstamped pending image switch and policy transition (each carrying digests)
        are records with their own exact rows, so the receipt patterns `worker-image-*.json` / `pool-policy-*.json` never
        stamp them: they come out byte for byte at `instance_dump.UNSTAMPED` while the unstamped receipts beside them
        are stamped /1, and the converted dump fits this build's table. Near miss: a receipt whose name merely resembles
        an intent (`worker-image-upgrade-0a1b.json`) is still a receipt and is stamped."""
        from tools import dump_check
        intents = {"worker-image-upgrade.json": {"selection": {"worker": "impl-1", "from_image": "sha256:" + "1" * 64,
                                                               "image": "sha256:" + "3" * 64}},
                   "pool-policy-transition.json": {"selection": {"operation": "op-1", "expected_configuration": "e" * 64}}}
        receipts = {"worker-image-0a1b.json": "baton.v12.worker-image-receipt/1",
                    "worker-image-upgrade-0a1b.json": "baton.v12.worker-image-receipt/1",
                    "pool-policy-0a1b.json": "baton.v12.pool-policy-receipt/1"}
        documents = [(name, self.document("intent-" + name, data)) for name, data in intents.items()]
        documents += [(name, self.document("receipt-" + name, {"selection": {"worker": "w1"}})) for name in receipts]
        source = Dump.open(self.released_dump("intents", documents))
        self.assertEqual({name: source.versions[name] for name in list(intents) + list(receipts)},
                         dict.fromkeys(list(intents) + list(receipts), LABEL))
        _, applied = instance_convert.convert(source.path, self.place("output"))
        self.assertEqual(applied, instance_dump_fixture.CHAIN_FROM_12_14_13)
        output = Dump.open(self.place("output"))
        for name in intents:
            self.assertEqual(output.versions[name], LABEL, name)
            self.assertEqual(output.read_document(name), source.read_document(name), name)
        self.assertEqual({name: output.versions[name] for name in receipts}, receipts)
        self.assertEqual(dump_check.check(self.place("output"), table=instance_convert.acceptance_table())[0], [])

    def test_the_step_converts_a_dump_of_12_14_13_changing_only_the_control_store(self):
        """Job 0GB, 0 `review_lines` rows: the control store 20 -> 21 (the table's definition this build's, the store
        passing the dump check), every other part byte for byte but the marker each store gains (Job 0EI slice 6a,
        `instance_paths.EARLIER_KEY`); a dump of 12.14.16 or of this release fits only the identity steps after it
        (0K3-identity-1417), which convert nothing."""
        from baton_v12 import instance_paths
        from tools import dump_check
        source = self.released_dump()
        before = self.digest_tree(source)
        manifest, applied = instance_convert.convert(source, self.place("output"))
        self.assertEqual(applied, instance_dump_fixture.CHAIN_FROM_12_14_13)
        held = Dump.open(source).manifest
        layout = instance.layout("")
        control, marked = layout["control_store"], (layout["control_store"], layout["job_store"], layout["authority_store"])
        self.assertEqual([part for part in manifest["parts"] if part["name"] not in marked],
                         [part for part in held["parts"] if part["name"] not in marked])
        self.assertEqual({name: Dump.open(self.place("output")).meta_value(name, instance_paths.EARLIER_KEY) for name in marked},
                         dict.fromkeys(marked, held["identity"]["destination"]))
        # Owner R8: an unstamped part keeps its one schema version through the conversion; only the control store moves.
        self.assertEqual(held["versions"]["carried-attempts.jsonl"], LABEL)
        self.assertEqual(manifest["versions"], dict(held["versions"], **{control: "baton.v12.python.worker-manager/21"}))
        self.assertEqual(manifest["converted"], instance_dump_fixture.CHAIN_FROM_12_14_13)
        self.assertEqual(dump_check.check(self.place("output"), table=instance_convert.acceptance_table())[0], [])
        self.assertEqual(Dump.open(self.place("output")).versions["carried-attempts.jsonl"], LABEL)
        self.assertEqual(self.digest_tree(source), before)
        identical, again = instance_convert.convert(self.place("input-21"), self.place("again"))
        self.assertEqual(again, instance_dump_fixture.CHAIN_FROM_12_14_13[1:])
        # The identity conversion changes no part and no version (review J17A r1 #3).
        given = Dump.open(self.place("input-21")).manifest
        self.assertEqual((identical["parts"], identical["versions"]), (given["parts"], given["versions"]))

    def test_a_schema_20_store_not_as_12_14_13_served_it_refuses_naming_its_digest(self):
        """Review r1 EDGE: the input store at 20 has no owner DDL in this build, so it is held to the digest the step
        froze (`ACCEPTS_DDL`): an object 12.14.13 never created (an extra index on the line table) refuses, writing
        nothing, instead of being dropped by the rebuild."""
        source = self.released_dump()
        control = instance.layout("")["control_store"]
        instance_dump_fixture.with_control_store(source, self.place("stray"), lambda connection: connection.execute(
            "CREATE INDEX stray_line_state ON review_lines(state)"))
        self.refused(lambda: instance_convert.convert(self.place("stray"), self.place("none")),
                     "does not pass the dump check for step 0GB-control-21's input", control,
                     "the release it comes from served baton.v12.python.worker-manager/20 as "
                     + instance_convert.registered()[0].accepts_ddl["baton.v12.python.worker-manager/20"])
        self.assertFalse(os.path.exists(self.place("none")))

    def test_instance_convert_is_an_installed_command(self):
        source = self.released_dump()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = stack_command.cli(["instance", "convert", "--input", source, "--output", self.place("output")])
        self.assertEqual((code, err.getvalue()), (0, ""))
        self.assertIn(str(len(instance_dump_fixture.CHAIN_FROM_12_14_13)) + " step(s): " + ", ".join(instance_dump_fixture.CHAIN_FROM_12_14_13), out.getvalue())
        self.assertIn("converted " + source + " to " + self.place("output"), out.getvalue())
        # A refusal is one line, and nothing is written.
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = stack_command.cli(["instance", "convert", "--input", self.synthetic_dump(name="other"),
                                      "--output", self.place("second")])
        self.assertEqual((code, out.getvalue()), (2, ""))          # a refusal of the installed command
        self.assertTrue(err.getvalue().startswith("refused: the dump fits no registered step's input table"), err.getvalue())
        self.assertFalse(os.path.exists(self.place("second")))


class TheEarlierRecords(Fixture):
    """The registered step on an earlier release's records naming its destination (rule B, DB-9 item 7; Job 0EI slice
    6a): every record kept byte for byte, only the marker added to the store's `meta` -- and, at that destination, a
    reader reads them against the directory serving it (`instance_paths.earlier`); free text is never read for paths."""

    def test_an_authority_store_keeps_every_record_and_gains_only_its_marker(self):
        from baton_v12 import instance_paths
        from tools.convert_steps import control_21
        old = self.place("old-instance")
        os.makedirs(os.path.join(old, "db"))
        place = os.path.join(old, "db", "authority.sqlite3")
        Store.create(place, authority_uuid=UUID).close()
        receipt = json.dumps({"source": old + "/projects/a", "work_id": "w1"}, sort_keys=True)
        connection = sqlite3.connect(place)
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute("INSERT INTO operation VALUES ('op-1', ?, 'committed', ?, NULL, ?)",
                           (json.dumps({"instance_id": old, "reason": "stop " + old}), json.dumps({"n": 1}), NOW))
        connection.execute("INSERT INTO catalog_project VALUES ('p', 'P', 't', ?, 'reg')", (old + "/projects/a",))
        connection.execute("INSERT INTO work_capture VALUES ('w1', 'p', 'cap-1', ?)", (receipt,))
        connection.commit()

        def everything():
            tables = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            return {table: connection.execute('SELECT * FROM "' + table + '" ORDER BY rowid').fetchall() for table in tables}
        before = everything()
        control_21.earlier_marker(connection, None, {"destination": old, "authority_uuid": UUID})
        connection.commit()
        after = everything()
        added = sorted(set(after["meta"]) - set(before["meta"]))
        self.assertEqual(dict(after, meta=None), dict(before, meta=None))           # every record as it was
        self.assertEqual(added, [(instance_paths.EARLIER_KEY, old)])                 # and only the marker beside them
        at = type("AtPlace", (), {"path": place})()        # a store object, by the path of its database
        recorded = instance_paths.earlier_of(at, UUID)
        self.assertEqual(recorded, {"root": old, "serving": old, "authority_uuid": UUID})
        # A reader at that destination: a place, the instance, an earlier signature; free text is never read.
        self.assertEqual(instance_paths.resolve(old + "/projects/a", recorded), "projects/a")
        self.assertEqual(instance_paths.resolve("/elsewhere/repo", recorded), "/elsewhere/repo")
        self.assertTrue(instance_paths.is_instance(old, UUID, recorded))
        self.assertFalse(instance_paths.is_instance("/srv/another", UUID, recorded))
        self.assertEqual(instance_paths.mapped({"workspace_store": old + "/state/workspaces", "reason": old}, recorded),
                         {"workspace_store": "state/workspaces", "reason": old})
        self.assertTrue(instance_paths.same_signature(at, json.dumps({"instance_id": old, "reason": "stop " + old}),
                                                      json.dumps({"instance_id": UUID, "reason": "stop " + old}), UUID))
        self.assertFalse(instance_paths.same_signature(at, json.dumps({"instance_id": old, "reason": old}),
                                                       json.dumps({"instance_id": UUID, "reason": "."}), UUID))
        connection.close()
        # The Authority's own replay answers this build's request for the earlier act with its recorded result.
        with contextlib.closing(Store.open(place, expected_authority_uuid=UUID)) as store:
            refusal, replays = store.replay_refusal("op-1", json.dumps({"instance_id": UUID, "reason": "stop " + old}))
            self.assertEqual((refusal, replays), (None, True))
            refusal, _ = store.replay_refusal("op-1", json.dumps({"instance_id": "another", "reason": "stop " + old}))
            self.assertIsNotNone(refusal)

    def test_after_a_move_the_marker_maps_the_old_destination_and_nothing_else(self):
        """Job 0HC: the instance directory moved (export, convert, import elsewhere): THE side mapping reads the marker
        (`instance_paths.earlier_destination`) and maps a place under the old destination, and only such a place, to
        the same place under the new one (`current`, applied by `relative` and `joined`); the old destination names
        the instance; an earlier signature compares through it, as canonical JSON (`true` is not `1`)."""
        from baton_v12 import instance_paths
        from tests.authority.test_run_selection import moved_earlier_instance
        old, new = self.place("old-instance"), self.place("moved/new-instance")
        os.makedirs(os.path.join(old, "db"))
        Store.create(os.path.join(old, "db", "authority.sqlite3"), authority_uuid=UUID).close()
        self.assertIsNone(instance_paths.earlier_destination(old))                    # not converted: no mapping
        self.assertEqual(instance_paths.joined(old, "/elsewhere/repo"), "/elsewhere/repo")
        moved_earlier_instance(old, new)
        self.assertEqual(instance_paths.earlier_destination(new), old)
        self.assertEqual(instance_paths.current(new, old + "/repo"), new + "/repo")
        self.assertEqual(instance_paths.joined(new, old + "/state/workspaces"), new + "/state/workspaces")
        self.assertEqual(instance_paths.relative(new, old + "/repo"), "repo")
        self.assertEqual(instance_paths.relative(new, old), ".")
        for outside in (old + "-sibling/repo", "/elsewhere/repo", new + "/repo"):         # near misses: unchanged
            self.assertEqual(instance_paths.current(new, outside), outside)
        recorded = instance_paths.earlier(new, UUID)
        self.assertEqual(recorded, {"root": old, "serving": new, "authority_uuid": UUID})
        self.assertTrue(instance_paths.is_instance(old, UUID, recorded))
        self.assertFalse(instance_paths.is_instance(new + "-other", UUID, recorded))
        at = type("AtPlace", (), {"path": os.path.join(new, "db", "authority.sqlite3")})()
        self.assertTrue(instance_paths.same_signature(at, json.dumps({"instance_id": old, "source": old + "/repo"}),
                                                      json.dumps({"instance_id": UUID, "source": "repo"}), UUID))
        self.assertFalse(instance_paths.same_signature(at, json.dumps({"instance_id": old, "source": old + "/repo"}),
                                                       json.dumps({"instance_id": UUID, "source": "other"}), UUID))
        # The EDGE: parsed equality would take JSON true for 1; the comparison is canonical JSON.
        self.assertFalse(instance_paths.same_signature(at, json.dumps({"instance_id": old, "n": True}),
                                                       json.dumps({"instance_id": UUID, "n": 1}), UUID))
        self.assertFalse(instance_paths.differs({"instance_id": old, "n": 1}, {"instance_id": UUID, "n": 1}, recorded))
        self.assertTrue(instance_paths.differs({"instance_id": old, "n": True}, {"instance_id": UUID, "n": 1}, recorded))
        # Review r1 EDGE: the converter and the dump check read a dump against the destination it declares, never an
        # installation now there (here NEW, whose marker names OLD).
        with instance_paths.as_declared(new):
            self.assertEqual(instance_paths.relative(new, old + "/repo"), old + "/repo")
        self.assertEqual(instance_paths.relative(new, old + "/repo"), "repo")
        # Review r2 EDGE: an import checks a dump against its ORIGIN as declared -- an installation now at NEW (whose
        # marker names OLD) never makes an outside place look like one the converter left absolute.
        from tools import instance_import
        dump = type("Dump", (), {"parts": {"deployment.json": {"source": "deployment.json"}},
                                 "read_document": lambda self, name: json.dumps({"state_root": old + "/state"}).encode()})()
        self.assertEqual(instance_import.absolute_places(dump, new), [])
        inside = type(dump)()
        inside.read_document = lambda name: json.dumps({"state_root": new + "/state"}).encode()   # near miss: counted
        self.assertEqual(instance_import.absolute_places(inside, new), ["deployment.json"])

    def test_a_store_objects_failed_marker_read_is_raised_never_read_from_its_files(self):
        """Review r2 EDGE (DB-1/DB-4): the marker of a store object is read on its own connection only (`_held`); a
        store with no `meta` table yet holds none; any other failure is raised -- no fallback to the store files."""
        from baton_v12 import instance_paths
        root = self.place("cold")
        place = os.path.join(root, "db", "authority.sqlite3")
        os.makedirs(os.path.dirname(place))
        self.addCleanup(instance_paths._EARLIER.pop, root, None)
        fresh = sqlite3.connect(":memory:")
        fresh.row_factory = sqlite3.Row
        self.addCleanup(fresh.close)
        store = type("AtPlace", (), {"path": place, "_db": fresh})()
        self.assertEqual(instance_paths.instance_of(store), root)
        self.assertEqual(instance_paths._EARLIER[root], (None, None))
        instance_paths._EARLIER.pop(root)
        closed = sqlite3.connect(":memory:")
        closed.close()
        store._db = closed
        with mock.patch.object(instance_paths, "_marker", side_effect=AssertionError("read the store files")):
            with self.assertRaises(sqlite3.ProgrammingError):
                instance_paths.instance_of(store)
        self.assertNotIn(root, instance_paths._EARLIER)

    def test_a_store_without_a_declared_destination_is_unchanged(self):
        from tools.convert_steps import control_21
        place = self.place("plain.sqlite3")
        Store.create(place, authority_uuid=UUID).close()
        with contextlib.closing(sqlite3.connect(place)) as connection:
            before = connection.execute("SELECT * FROM meta ORDER BY key").fetchall()
            control_21.earlier_marker(connection, None, {})
            self.assertEqual(connection.execute("SELECT * FROM meta ORDER BY key").fetchall(), before)


class TheReleaseBuildCheck(Fixture):
    """`tools.release`: the registry record of the built commit (`_conversion`, at the clone's process boundary) and
    the check against the newest release (`check_conversion`)."""

    def record(self, steps, table):
        return instance_convert.registry_record(steps, table)

    def newest(self, conversion=None, stores=None, version=VERSION):
        return version, {"conversion": conversion, "store_schema_versions": stores}

    def released(self, steps):
        """The manifests of the releases of `steps`, one step each, as `release` writes them; the newest last."""
        newest = None
        for at in range(1, len(steps) + 1):
            conversion = release.released_conversion(self.record(steps[:at], steps[at - 1].produces), "r" + str(at), newest)
            newest = self.newest(conversion, version="r" + str(at))
        return newest

    def steps(self):
        return [Step("i0", None, TA, TA, {}, {}, None, "a" * 64), Step("i1", "i0", TA, TA, {}, {}, None, "b" * 64),
                Step("s", "i1", TA, TB, {}, {}, None, "c" * 64)]

    def test_each_release_registers_exactly_one_step(self):
        i0, i1, s = self.steps()
        release.check_conversion(self.record([i0, i1], TA), self.released([i0]))          # an identity step
        release.check_conversion(self.record([i0, i1, s], TB), self.released([i0, i1]))   # a changing step
        # Review r1 #1: release B registering no step (an unchanged table) is refused, so a later C cannot follow A.
        for steps, newest, needle in (([i0], self.released([i0]), "registers 0 step(s) after it"),
                                      ([i0, i1, s], self.released([i0]), "registers 2 step(s) after it"),
                                      ([i0, i1._replace(produces=TB)], self.released([i0, i1]), "registers 0 step(s)")):
            with self.assertRaises(release.ReleaseRefusal) as caught:
                release.check_conversion(self.record(steps, steps[-1].produces), newest)
            self.assertIn(needle, str(caught.exception))
            self.assertIn("each release registers one", str(caught.exception))
        # Each release's manifest binds each step to its release, one to one.
        self.assertEqual(self.released([i0, i1])[1]["conversion"]["releases"], [["r1", "i0"], ["r2", "i1"]])
        forged = self.released([i0, i1])
        forged[1]["conversion"]["releases"] = [["r2", "i1"]]
        with self.assertRaises(release.ReleaseRefusal) as caught:
            release.check_conversion(self.record([i0, i1, s], TB), forged)
        self.assertIn("not one step to each release", str(caught.exception))
        # Nothing to check: a first release, or a commit from before the converter.
        release.check_conversion(self.record([i0], TA), None)
        release.check_conversion(None, self.released([i0]))

    def test_an_edited_moved_or_removed_earlier_step_refuses(self):
        i0, i1, s = self.steps()
        for steps, needle in (([i0, i1._replace(digest="d" * 64), s], "the step i1 (sha256 " + "d" * 64),
                              ([i0], "no step there")):
            with self.assertRaises(release.ReleaseRefusal) as caught:
                release.check_conversion(self.record(steps, steps[-1].produces), self.released([i0, i1]))
            self.assertIn("never edited, moved or removed", str(caught.exception))
            self.assertIn(needle, str(caught.exception))

    def test_a_newest_release_from_before_the_converter_must_fit_the_first_step(self):
        steps = instance_convert.registered()
        # The first release with the converter (12.14.16) registered its first step alone.
        record = self.record(steps[:1], steps[0].produces)
        served = {store: int(record["first_accepts"][os.path.relpath(instance.layout("")[store])]["versions"][0].rsplit("/", 1)[1])
                  for store in release.STORE_SOURCES}
        release.check_conversion(record, self.newest(stores=served))
        with self.assertRaises(release.ReleaseRefusal) as caught:
            release.check_conversion(record, self.newest(stores=dict(served, job_store=served["job_store"] - 1)))
        self.assertIn("serves job_store " + str(served["job_store"] - 1), str(caught.exception))
        self.assertIn("does not accept", str(caught.exception))
        # The first release with the converter registers its first step alone.
        i0, i1, _ = self.steps()
        with self.assertRaises(release.ReleaseRefusal) as caught:
            release.check_conversion(self.record([i0, i1], TA), self.newest(stores={}))
        self.assertIn("registers its first step alone, and this build registers 2", str(caught.exception))

    def test_a_rebuild_of_the_newest_releases_commit_registers_no_further_step(self):
        """Review r2 C-c: rebuilding a certified commit is no successor release."""
        i0, i1, s = self.steps()
        newest = self.released([i0, i1])
        newest[1]["commit"] = "c" * 40
        release.check_conversion(self.record([i0, i1], TA), newest, commit="c" * 40)
        with self.assertRaises(release.ReleaseRefusal) as caught:
            release.check_conversion(self.record([i0, i1, s], TB), newest, commit="c" * 40)
        self.assertIn("is the newest release r2", str(caught.exception))
        # Another commit is a successor, and owes its one step.
        with self.assertRaises(release.ReleaseRefusal):
            release.check_conversion(self.record([i0, i1], TA), newest, commit="d" * 40)

    def test_a_fresh_root_binds_the_earlier_steps_to_releases_cut_elsewhere(self):
        """Review r2 concern: a first release in a fresh root with two steps records both, the earlier one unnamed,
        so its successor's check accepts the manifest this tool wrote."""
        i0, i1, s = self.steps()
        conversion = release.released_conversion(self.record([i0, i1], TA), "r2", None)
        self.assertEqual(conversion["releases"], [[None, "i0"], ["r2", "i1"]])
        release.check_conversion(self.record([i0, i1, s], TB), self.newest(conversion, version="r2"))

    def test_every_freeze_checks_the_registry_from_source(self):
        """Review r1 C-d: a bundle holds no step source, so the spec checks the registry before any freeze."""
        spec = (Path(release.__file__).resolve().parents[1] / "packaging" / "stack.spec").read_text()
        self.assertIn("_convert.check_registry(_convert.registered(), _convert.acceptance_table())", spec)

    def clone(self, with_converter=True):
        clone = Path(self.place("clone"))
        (clone / "v12" / "python" / "tools").mkdir(parents=True)
        if with_converter:
            (clone / release.CONVERTER).write_text("# the commit's own converter\n")
        return clone

    def run_registry(self, steps, table):
        """The clone's `python -m tools.instance_convert registry`, answered in process by this tree's entry over
        the given registry (a stand-in for the commit's own registry at its process boundary)."""
        calls = []

        def run(argv, *, cwd=None, env=None, timeout=None, log=None):
            calls.append((argv, cwd, env.get("PYTHONPATH")))
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(instance_convert, "registered", return_value=steps), \
                    mock.patch.object(instance_convert, "acceptance_table", return_value=table), \
                    contextlib.redirect_stderr(err):
                code = instance_convert.registry_main(argv[4:], stream=out)
            return subprocess.CompletedProcess(argv, code, out.getvalue(), err.getvalue())
        return run, calls

    def test_the_build_runs_the_commits_own_registry_check_in_its_clone(self):
        clone = self.clone()
        i0, i1, s = identities()
        run, calls = self.run_registry([i0, i1, s], TB)
        record = release._conversion(clone, "0" * 40, self.place("build.log"), run=run)
        self.assertEqual((record["last"], record["table"]), ("s", TB))
        argv, cwd, path = calls[0]
        self.assertEqual(argv, [sys.executable, "-B", "-m", "tools.instance_convert", "registry"])
        self.assertEqual((cwd, path), (str(clone / "v12" / "python"), str(clone / "v12" / "python" / "src")))
        # A registry missing an intermediate identity step refuses the build, naming the two releases.
        run, _ = self.run_registry([i0, s], TB)
        with self.assertRaises(release.ReleaseRefusal) as caught:
            release._conversion(clone, "0" * 40, self.place("build.log"), run=run)
        self.assertIn("no step between the release of step i0 and the release of step i1", str(caught.exception))
        self.assertIn("convert_steps", str(caught.exception))
        # A commit from before the converter is not checked (and its build records none).
        shutil.rmtree(clone)
        self.assertIsNone(release._conversion(self.clone(with_converter=False), "0" * 40, self.place("build.log"),
                                              run=lambda *a, **k: self.fail("ran")))



class TheBuildChecksTheRegistryBeforePackaging(release_fixture.Fixture):
    """Review r2 #1: `release.build` refuses a broken registry by its own check, naming the releases, before the
    packaging (whose freeze would refuse it with no names) ever runs."""

    def test_a_refused_registry_stops_the_build_before_packaging(self):
        refusal = release.ReleaseRefusal("the converter registry has no step between the release of step i0 and the "
                                         "release of step i1")
        with mock.patch.object(release, "_conversion", side_effect=refusal):
            with self.assertRaises(release.ReleaseRefusal) as caught:
                self.build()
        self.assertIn("between the release of step i0 and the release of step i1", str(caught.exception))
        self.assertEqual([argv for argv in self.run.calls if argv[0] == "just"], [])


if __name__ == "__main__":
    unittest.main()
