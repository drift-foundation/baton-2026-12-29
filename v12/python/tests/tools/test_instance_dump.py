"""Job 0DY S1: the instance dump format (`tools/instance_dump.py`, `v12/docs/INSTANCE-DUMP.md`; DESIGN DEP-3a).

Real SQLite stores (the four Baton stores created by their own owners, and synthetic tables for the value space),
real directory trees, real dump directories under a temporary root. No Docker, engine, provider or network.
"""
import hashlib
import io
import json
import os
import shutil
import sqlite3
import stat
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

from baton_v12.authority.schema import SCHEMA_VERSION, STORE_KIND
from baton_v12.authority.store import Store
from baton_v12.integration.store import IntegrationStore
from baton_v12.job_manager.store import JobStore
from baton_v12.worker_manager.store import ControlStore
from tools import build_stamp, command_errors, instance_dump
from tools.instance_dump import Dump, DumpRefusal, DumpWriter

UUID = "0" * 31 + "1"
NOW = "2026-12-27T00:00:00.000Z"


class Fixture(unittest.TestCase):
    def setUp(self):
        held = tempfile.TemporaryDirectory(prefix="v12-instance-dump-")
        self.addCleanup(held.cleanup)
        self.root = held.name
        self.instance = os.path.join(self.root, "instance")
        os.mkdir(self.instance)

    def place(self, name):
        return os.path.join(self.root, name)

    def writer(self, name):
        return DumpWriter.create(self.place(name), outside=self.instance, again=["dump", "--output", "FILE"])

    def connect(self, name, readonly=False):
        connection = sqlite3.connect("file:" + self.place(name) + ("?mode=ro" if readonly else ""), uri=True)
        self.addCleanup(connection.close)
        return connection

    def dump_stores(self, dump, names):
        """Dump each (part name, database file) into the new dump `dump`; returns its directory."""
        with self.writer(dump) as writer:
            for part, file in names:
                writer.add_store(part, self.connect(file, readonly=True), source=part, fallback="label")
            writer.finish(identity={"exported_at": NOW}, exporter="stamp")
        return self.place(dump)

    def files(self, directory):
        """{relative path: bytes} of every file under `directory`."""
        found = {}
        for here, _, names in os.walk(directory):
            for one in names:
                with open(os.path.join(here, one), "rb") as held:
                    found[os.path.relpath(os.path.join(here, one), directory)] = held.read()
        return found

    def round_trip(self, names):
        """Dump the stores, restore each into a scratch database, dump those again; both dumps' files."""
        first = Dump.open(self.dump_stores("first", names))
        restored = []
        for part, file in names:
            target = "restored-" + file
            first.restore_store(part, self.connect(target))
            restored.append((part, target))
        second = self.dump_stores("second", restored)
        return self.files(first.path), self.files(second), restored


class StoreRoundTrip(Fixture):
    def authority(self, name="authority.sqlite3"):
        Store.create(self.place(name), authority_uuid=UUID).close()
        connection = self.connect(name)
        for at in range(5):
            connection.execute("INSERT INTO work_label_event (work_id, label, action, act, act_id, at) VALUES "
                               "(?, ?, 'added', 'work-label', ?, ?)", ("W1", "hot", "act-" + str(at), NOW))
        # The highest row is deleted: its counter (5) stays above every rowid left, which a replay cannot rebuild.
        connection.execute("DELETE FROM work_label_event WHERE seq = 5")
        connection.commit()
        return name

    def test_the_authority_store_round_trips_byte_for_byte_with_its_autoincrement_counters(self):
        name = self.authority()
        first, second, restored = self.round_trip([("db/authority.sqlite3", name)])
        self.assertEqual(first, second)
        schema = first["parts/db/authority.sqlite3/schema.sql"].decode()
        self.assertNotIn("sqlite_sequence", schema)
        self.assertIn("AUTOINCREMENT", schema)
        source, target = self.connect(name), self.connect(restored[0][1])
        query = "SELECT name, seq FROM sqlite_sequence ORDER BY name"
        self.assertEqual(target.execute(query).fetchall(), source.execute(query).fetchall())
        self.assertIn(("work_label_event", 5), source.execute(query).fetchall())
        self.assertEqual(target.execute("SELECT max(seq) FROM work_label_event").fetchone(), (4,))
        for connection in (source, target):
            connection.execute("INSERT INTO work_label_event (work_id, label, action, act, act_id, at) VALUES "
                               "('W1', 'hot', 'removed', 'work-unlabel', 'next', ?)", (NOW,))
            connection.commit()
        self.assertEqual({c.execute("SELECT max(seq) FROM work_label_event").fetchone() for c in (source, target)}, {(6,)})
        # The restored store is the Authority's own: its owner opens it.
        Store.open(self.place(restored[0][1]), expected_authority_uuid=UUID).close()
        manifest = Dump.open(self.place("first")).manifest
        self.assertEqual(manifest["versions"], {"db/authority.sqlite3": STORE_KIND + "/" + str(SCHEMA_VERSION)})
        self.assertEqual(manifest["parts"][0]["rows"]["work_label_event"], 4)

    def test_every_baton_store_round_trips_byte_for_byte(self):
        names = [("db/authority.sqlite3", self.authority())]
        for opener, file, extra in ((JobStore, "jobs.sqlite3", {"authority_uuid": UUID}), (ControlStore, "control.sqlite3", {}),
                                    (IntegrationStore, "integration.sqlite3", {})):
            opener.open(self.place(file), incarnation="fixture", clock=lambda: NOW, **extra).close()
            names.append(("db/" + file, file))
        first, second, restored = self.round_trip(names)
        self.assertEqual(first, second)
        jobs = dict(restored)["db/jobs.sqlite3"]
        self.assertEqual(self.connect(jobs).execute("SELECT type FROM sqlite_master WHERE name = "
                                                    "'allocations_one_live_per_worker'").fetchone(), ("index",))
        schema = first["parts/db/jobs.sqlite3/schema.sql"].decode()
        self.assertLess(schema.index('-- table "stage_allocations"'), schema.index('-- index "allocations_one_live_per_worker"'))
        JobStore.open_readonly(self.place(jobs), authority_uuid=UUID, incarnation="reader", clock=lambda: NOW).close()

    def value_store(self, name="values.sqlite3"):
        connection = self.connect(name)
        connection.executescript("""
            CREATE TABLE anything (a, b BLOB, c TEXT, d REAL, e INTEGER, f NUMERIC);
            CREATE TABLE shadowed (rowid TEXT, oid TEXT, value);
            CREATE TABLE keyed (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE,
                                doubled INTEGER GENERATED ALWAYS AS (id * 2) VIRTUAL);
            CREATE TABLE fired (note TEXT);
            CREATE INDEX anything_by_c ON anything (c);
            CREATE TRIGGER keyed_fires AFTER INSERT ON keyed BEGIN INSERT INTO fired (note) VALUES ('fired; ' || new.name); END;
            CREATE VIEW keyed_names AS SELECT name FROM keyed;
        """)
        rows = [(-7, 1, b"\x00\xff blob", "z\u00e9\u2028\U0001f600", 1.0 / 3, 2 ** 63 - 1, "3.0"),
                (3, -(2 ** 63), b"", "", float("inf"), -1, 2.5),
                (2 ** 40, -0.0, None, None, float("-inf"), None, "text"),
                (9, None, sqlite3.Binary(b"x" * 300), "7", 1e-308, 0, None)]
        connection.executemany("INSERT INTO anything (rowid, a, b, c, d, e, f) VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
        connection.executemany("INSERT INTO shadowed (_rowid_, rowid, oid, value) VALUES (?, ?, ?, ?)",
                               [(5, "r", "o", 1), (2, "s", "p", None)])
        connection.executemany("INSERT INTO keyed (name) VALUES (?)", [("one",), ("two",), ("three",)])
        connection.execute("DELETE FROM keyed WHERE name = 'three'")
        connection.commit()
        return name

    def typed(self, connection, table, rowid, columns):
        select = ", ".join("typeof(" + one + "), " + one for one in columns)
        return connection.execute("SELECT " + rowid + ", " + select + " FROM " + table + " ORDER BY " + rowid).fetchall()

    def test_rowids_blobs_reals_nulls_and_text_round_trip_exactly(self):
        name = self.value_store()
        first, second, restored = self.round_trip([("db/values.sqlite3", name)])
        self.assertEqual(first, second)
        source, target = self.connect(name), self.connect(restored[0][1])
        for table, rowid, columns in (("anything", "rowid", "abcdef"), ("shadowed", "_rowid_", ("rowid", "oid", "value")),
                                      ("keyed", "id", ("name", "doubled")), ("fired", "rowid", ("note",)),
                                      ("sqlite_sequence", "rowid", ("name", "seq"))):
            expected = self.typed(source, table, rowid, columns)
            self.assertEqual(self.typed(target, table, rowid, columns), expected, table)
        # Exact reals, signed zero included; the trigger did not fire for a replayed row.
        self.assertEqual(str(target.execute("SELECT d FROM anything WHERE rowid = -7").fetchone()[0]), str(1.0 / 3))
        self.assertEqual(target.execute("SELECT count(*) FROM fired").fetchone(), (3,))
        self.assertEqual(target.execute("SELECT * FROM keyed_names ORDER BY name").fetchall(), [("one",), ("two",)])
        lines = [json.loads(line) for line in first["parts/db/values.sqlite3/anything.jsonl"].decode().split("\n") if line]
        self.assertEqual([one["rowid"] for one in lines], [-7, 3, 9, 2 ** 40])
        self.assertEqual(lines[0]["values"]["b"], ["blob", "AP8gYmxvYg=="])
        self.assertEqual(lines[1]["values"]["d"], ["real", "inf"])
        self.assertEqual(lines[0]["values"]["f"], ["integer", 3])
        self.assertNotIn("doubled", json.loads(first["parts/db/values.sqlite3/keyed.jsonl"].decode().split("\n")[0])["values"])

    def test_an_unknown_sqlite_object_refuses_and_keeps_nothing(self):
        for bogus in ("sqlite_bogus", "sqlite_stat5"):
            with self.subTest(bogus=bogus):
                name = bogus + ".sqlite3"
                connection = self.connect(name)
                connection.execute("CREATE TABLE kept (x)")
                connection.execute("INSERT INTO kept VALUES (1)")
                connection.execute("ANALYZE")
                connection.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, False)
                connection.execute("PRAGMA writable_schema = ON")
                connection.execute("INSERT INTO sqlite_master (type, name, tbl_name, rootpage, sql) VALUES "
                                   "('table', ?, ?, 0, ?)", (bogus, bogus, "CREATE TABLE " + bogus + " (x)"))
                connection.commit()
                connection.close()
                with self.assertRaises(DumpRefusal) as refused:
                    self.dump_stores("refused-" + bogus, [("db/x", name)])
                self.assertIn(repr(bogus), str(refused.exception))
                self.assertEqual(refused.exception.part, "db/x")
                self.assertFalse(os.path.exists(self.place("refused-" + bogus)))

    def test_analyze_statistics_are_derived_and_not_carried(self):
        connection = self.connect("stats.sqlite3")
        connection.executescript("CREATE TABLE t (x); CREATE INDEX t_x ON t (x); INSERT INTO t VALUES (1), (2); ANALYZE;")
        self.assertEqual(connection.execute("SELECT count(*) FROM sqlite_master WHERE name = 'sqlite_stat1'").fetchone(), (1,))
        files = self.files(self.dump_stores("stats", [("db/stats", "stats.sqlite3")]))
        self.assertNotIn("sqlite_stat", files["parts/db/stats/schema.sql"].decode())
        self.assertEqual(sorted(one for one in files if one.startswith("parts/")),
                         ["parts/db/stats/schema.sql", "parts/db/stats/sqlite_sequence.jsonl", "parts/db/stats/t.jsonl"])

    def test_a_store_without_a_meta_stamp_takes_the_fallback_and_without_one_refuses(self):
        self.connect("plain.sqlite3").executescript("CREATE TABLE t (x); INSERT INTO t VALUES (1);")
        with self.writer("fallback") as writer:
            part = writer.add_store("db/plain", self.connect("plain.sqlite3", True), source="db/plain", fallback="release-label")
            self.assertEqual(part["version"], "release-label")
            with self.assertRaises(DumpRefusal) as refused:
                writer.add_store("db/other", self.connect("plain.sqlite3", True), source="db/other")
            self.assertIn("nothing is dumped without one", str(refused.exception))
            writer.finish(identity={})
        self.assertEqual(list(Dump.open(self.place("fallback")).parts), ["db/plain"])

    def test_text_that_is_not_utf8_refuses_naming_the_row(self):
        connection = self.connect("bad.sqlite3")
        connection.executescript("CREATE TABLE t (x); INSERT INTO t (rowid, x) VALUES (4, CAST(x'ff' AS TEXT));")
        with self.assertRaises(DumpRefusal) as refused:
            self.dump_stores("bad", [("db/bad", "bad.sqlite3")])
        self.assertIn("table t row 4", str(refused.exception))
        self.assertFalse(os.path.exists(self.place("bad")))

    def test_a_restore_refuses_a_database_that_is_not_empty(self):
        dump = Dump.open(self.dump_stores("one", [("db/values", self.value_store())]))
        target = self.connect("occupied.sqlite3")
        target.execute("CREATE TABLE already (x)")
        with self.assertRaises(DumpRefusal) as refused:
            dump.restore_store("db/values", target)
        self.assertIn("not empty", str(refused.exception))


class StoreRoundTripEdges(Fixture):
    """Review r1 EDGEs 2, 9 and 10: a generated `rowid` column, triggers over replayed rows, quoted identifiers."""

    def test_a_generated_column_named_rowid_does_not_hide_the_physical_rowid(self):
        connection = self.connect("generated.sqlite3")
        connection.executescript("CREATE TABLE t (x INTEGER, rowid INTEGER GENERATED ALWAYS AS (x * 10) VIRTUAL);"
                                 "INSERT INTO t (_rowid_, x) VALUES (8, 5);")
        first, second, restored = self.round_trip([("db/generated", "generated.sqlite3")])
        self.assertEqual(first, second)
        line = json.loads(first["parts/db/generated/t.jsonl"])
        self.assertEqual((line["rowid"], line["values"]), (8, {"x": ["integer", 5]}))
        self.assertEqual(self.connect(restored[0][1]).execute("SELECT _rowid_, x, rowid FROM t").fetchall(), [(8, 5, 50)])

    def test_no_trigger_fires_for_any_replayed_row_meta_included(self):
        connection = self.connect("audited.sqlite3")
        connection.executescript("""
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE audit (seq INTEGER PRIMARY KEY AUTOINCREMENT, what TEXT);
            CREATE TRIGGER meta_audited AFTER INSERT ON meta BEGIN INSERT INTO audit (what) VALUES (new.key); END;
            INSERT INTO meta VALUES ('store_kind', 'fixture'), ('schema_version', '1');
        """)
        first, second, restored = self.round_trip([("db/audited", "audited.sqlite3")])
        self.assertEqual(first, second)
        target = self.connect(restored[0][1])
        self.assertEqual(target.execute("SELECT seq, what FROM audit ORDER BY seq").fetchall(),
                         [(1, "store_kind"), (2, "schema_version")])
        self.assertEqual(target.execute("SELECT seq FROM sqlite_sequence WHERE name = 'audit'").fetchone(), (2,))
        self.assertEqual(Dump.open(self.place("first")).versions, {"db/audited": "fixture/1"})

    def test_any_identifier_reads_back_exactly(self):
        connection = self.connect("named.sqlite3")
        connection.executescript('CREATE TABLE t (x); CREATE INDEX "by key" ON t (x); '
                                 'CREATE VIEW "a ""quoted"" view" AS SELECT x FROM t; INSERT INTO t VALUES (1);')
        first, second, restored = self.round_trip([("db/named", "named.sqlite3")])
        self.assertEqual(first, second)
        self.assertIn('-- index "by key"\n', first["parts/db/named/schema.sql"].decode())
        self.assertEqual(sorted(self.connect(restored[0][1]).execute("SELECT name FROM sqlite_master WHERE type != 'table'")),
                         [('a "quoted" view',), ("by key",)])

    def test_identifiers_holding_unicode_line_separators_read_back_exactly(self):
        """Review r2 EDGE 10: U+0085, U+2028 and U+2029 are no record ends."""
        names = sorted("by\u0085next" + "\u2028" * at + "\u2029" for at in range(2))
        connection = self.connect("separators.sqlite3")
        connection.execute("CREATE TABLE t (x)")
        for name in names:
            connection.execute('CREATE INDEX "' + name + '" ON t (x)')
        connection.execute('CREATE VIEW "v\u2028w" AS SELECT x /* \u2029 */ FROM t')
        connection.commit()
        first, second, restored = self.round_trip([("db/separators", "separators.sqlite3")])
        self.assertEqual(first, second)
        self.assertEqual([one for (one,) in self.connect(restored[0][1]).execute(
            "SELECT name FROM sqlite_master WHERE type != 'table' ORDER BY name")], sorted(names + ["v\u2028w"]))


class TreeArchive(Fixture):
    def tree(self, name="tree"):
        root = self.place(name)
        os.makedirs(os.path.join(root, "repo", ".git", "objects"))
        for path, body, mode in (("repo/.git/HEAD", b"ref: refs/heads/main\n", 0o644), ("repo/run.sh", b"#!/bin/sh\n", 0o755),
                                 ("repo/.git/objects/ab", b"\x00object", 0o444), ("b", b"", 0o600)):
            with open(os.path.join(root, path), "wb") as out:
                out.write(body)
            os.chmod(os.path.join(root, path), mode)
        os.symlink("../b", os.path.join(root, "repo", "link"))
        os.link(os.path.join(root, "b"), os.path.join(root, "hard"))
        deep = os.path.join(root, "deep")
        os.mkdir(deep)
        for _ in range(sys.getrecursionlimit() // 2 + 10):
            deep = os.path.join(deep, "d")
            os.mkdir(deep)
        os.chmod(os.path.join(root, "repo"), 0o750)
        for at, (here, directories, files) in enumerate(os.walk(root)):
            for one in directories + files:
                os.utime(os.path.join(here, one), ns=(1, 1_700_000_000_123_456_789 + at), follow_symlinks=False)
        return root

    def archive(self, dump, root):
        with self.writer(dump) as writer:
            part = writer.add_tree("state/workspaces", root, source="state/workspaces", version="baton.workspace-authority/1")
            writer.finish(identity={})
        return part

    def test_the_tree_archive_is_deterministic(self):
        root = self.tree()
        one, two = self.archive("one", root), self.archive("two", root)
        self.assertEqual(one["sha256"], two["sha256"])
        self.assertEqual(self.files(self.place("one")), self.files(self.place("two")))
        with tarfile.open(os.path.join(self.place("one"), "parts", "state", "workspaces.tar")) as held:
            members = held.getmembers()
        self.assertEqual(members[0].name, ".")
        self.assertEqual({(one.uname, one.gname) for one in members}, {("", "")})
        self.assertEqual({one.uid for one in members}, {os.getuid()})
        names = [one.name for one in members]
        self.assertEqual(names, sorted(names, key=lambda name: () if name == "." else tuple(name.split("/"))))
        kinds = {one.name: one for one in members}
        self.assertTrue(kinds["hard"].islnk() and kinds["hard"].linkname == "b")
        self.assertTrue(kinds["repo/link"].issym() and kinds["repo/link"].linkname == "../b")
        self.assertEqual(stat.S_IMODE(kinds["repo/run.sh"].mode), 0o755)

    def test_a_restored_tree_archives_to_the_same_bytes(self):
        root = self.tree()
        first = self.archive("one", root)
        dump = Dump.open(self.place("one"))
        dump.restore_tree("state/workspaces", self.place("restored"))
        self.assertEqual(self.archive("two", self.place("restored"))["sha256"], first["sha256"])
        restored = os.lstat(os.path.join(self.place("restored"), "repo"))
        self.assertEqual((stat.S_IMODE(restored.st_mode), restored.st_mtime_ns),
                         (0o750, os.lstat(os.path.join(root, "repo")).st_mtime_ns))
        self.assertEqual(os.readlink(os.path.join(self.place("restored"), "repo", "link")), "../b")
        self.assertEqual(os.lstat(os.path.join(self.place("restored"), "hard")).st_ino,
                         os.lstat(os.path.join(self.place("restored"), "b")).st_ino)

    def test_a_restored_tree_keeps_its_members_groups_and_refuses_a_group_the_user_is_not_in(self):
        """Job 0FE (review r1 5): a member in the instance's dedicated workspace group (a supplementary group of the
        exporting user) is restored in that group, set-id bit and all, by the same unprivileged user, so the round trip
        archives the same bytes; a group the user is not in refuses, naming the member and the group."""
        root = self.tree()
        if os.geteuid() == 0:
            self.assertTrue(True)  # root restores owners through tarfile itself
            return
        others = sorted(set(os.getgroups()) - {os.getegid()})
        if others:
            os.chown(os.path.join(root, "repo"), -1, others[0])
            os.chmod(os.path.join(root, "repo"), 0o2750)
            os.chown(os.path.join(root, "b"), -1, others[0], follow_symlinks=False)
            first = self.archive("one", root)
            Dump.open(self.place("one")).restore_tree("state/workspaces", self.place("restored"))
            restored = os.lstat(os.path.join(self.place("restored"), "repo"))
            self.assertEqual((restored.st_gid, stat.S_IMODE(restored.st_mode)), (others[0], 0o2750))
            self.assertEqual(os.lstat(os.path.join(self.place("restored"), "b")).st_gid, others[0])
            self.assertEqual(self.archive("two", self.place("restored"))["sha256"], first["sha256"])
            shutil.rmtree(self.place("restored"))
        # A group this user is not in (one past every group it has) refuses.
        self.archive("three", root)
        place = os.path.join(self.place("three"), "parts", "state", "workspaces.tar")
        with tarfile.open(place) as held:
            members = [(member, held.extractfile(member).read() if member.isreg() else None) for member in held.getmembers()]
        foreign = max(set(os.getgroups()) | {os.getegid()}) + 1
        with tarfile.open(place, "w", format=tarfile.PAX_FORMAT) as archive:
            for member, data in members:
                if member.name == "b":
                    member.gid = foreign
                archive.addfile(member, io.BytesIO(data) if data is not None else None)
        instance_dump.seal(self.place("three"))
        with self.assertRaises(DumpRefusal) as refused:
            Dump.open(self.place("three")).restore_tree("state/workspaces", self.place("restored"))
        self.assertIn("the archive member b belongs to group " + str(foreign) + ", which this user", str(refused.exception))

    def test_a_modification_time_before_1970_round_trips(self):
        root = self.tree()
        os.utime(os.path.join(root, "b"), ns=(1, -1_234_567_891))
        first = self.archive("one", root)
        Dump.open(self.place("one")).restore_tree("state/workspaces", self.place("restored"))
        self.assertEqual(os.lstat(os.path.join(self.place("restored"), "b")).st_mtime_ns, -1_234_567_891)
        self.assertEqual(self.archive("two", self.place("restored"))["sha256"], first["sha256"])

    def test_a_file_that_is_no_file_directory_or_link_refuses(self):
        root = self.tree()
        os.mkfifo(os.path.join(root, "pipe"))
        with self.assertRaises(DumpRefusal) as refused:
            self.archive("one", root)
        self.assertIn(os.path.join(root, "pipe"), str(refused.exception))
        self.assertFalse(os.path.exists(self.place("one")))

    def test_an_archive_member_outside_the_root_refuses_before_anything_is_extracted(self):
        self.archive("one", self.tree())
        place = os.path.join(self.place("one"), "parts", "state", "workspaces.tar")
        with tarfile.open(place, "w", format=tarfile.PAX_FORMAT) as archive:
            for name in (".", "../escaped"):
                member = tarfile.TarInfo(name)
                member.type = tarfile.DIRTYPE if name == "." else tarfile.REGTYPE
                member.pax_headers = {instance_dump.MTIME_NS: "1"}
                archive.addfile(member)
        instance_dump.seal(self.place("one"))
        with self.assertRaises(DumpRefusal) as refused:
            Dump.open(self.place("one")).restore_tree("state/workspaces", self.place("restored"))
        self.assertIn("'../escaped'", str(refused.exception))
        self.assertFalse(os.path.exists(self.place("restored")) or os.path.exists(self.place("escaped")))


class Integrity(Fixture):
    def dump(self, tag=""):
        self.root = os.path.join(self.root, "dump" + tag)
        os.mkdir(self.root)
        self.connect("s.sqlite3").executescript("CREATE TABLE t (x); INSERT INTO t VALUES ('one'), ('two');")
        document = self.place("pool.json")
        with open(document, "w") as out:
            out.write('{"schema": "baton.v12.pool/1"}\n')
        tree = self.place("tree")
        os.mkdir(tree)
        with open(os.path.join(tree, "f"), "w") as out:
            out.write("tree\n")
        with self.writer("dump") as writer:
            writer.add_store("db/s.sqlite3", self.connect("s.sqlite3", True), source="db/s.sqlite3", fallback="label")
            writer.add_document("config/pool.json", document, source="config/pool.json", version="baton.v12.pool/1")
            writer.add_tree("state/launch", tree, source="state/launch", version="label")
            writer.finish(identity={"exported_at": NOW})
        return self.place("dump")

    def test_a_changed_byte_fails_the_digest_check_naming_the_part(self):
        for relative, part in (("parts/db/s.sqlite3/t.jsonl", "db/s.sqlite3"), ("parts/config/pool.json", "config/pool.json"),
                               ("parts/state/launch.tar", "state/launch")):
            with self.subTest(part=part):
                dump = self.dump(part.replace("/", "-"))
                Dump.open(dump)
                place = os.path.join(dump, relative)
                with open(place, "r+b") as held:
                    first = held.read(1)
                    held.seek(0)
                    held.write(bytes([first[0] ^ 1]))
                with self.assertRaises(DumpRefusal) as refused:
                    Dump.open(dump)
                self.assertEqual(refused.exception.part, part)
                self.assertIn("part " + part + ": its file " + relative + " does not match", str(refused.exception))

    def test_a_manifest_with_an_unknown_or_missing_member_is_refused(self):
        dump = self.dump()
        manifest_place = os.path.join(dump, instance_dump.MANIFEST)
        with open(manifest_place) as held:
            original = json.load(held)
        cases = [("top", lambda m: m.update(extra=1), "unknown member(s) extra"),
                 ("part", lambda m: m["parts"][0].update(compressed=True), "unknown member(s) compressed"),
                 ("missing", lambda m: m.pop("converted"), "lacks the member(s) converted"),
                 ("format", lambda m: m.update(schema="baton.v12.instance-dump/2"), "not " + instance_dump.FORMAT),
                 ("version", lambda m: m["parts"][1].update(version="baton.v12.pool/2"), "versions map"),
                 ("digest", lambda m: (m["parts"][0].update(version="x"), m["versions"].update({"config/pool.json": "x"})),
                  "digest does not match")]
        for label, change, words in cases:
            with self.subTest(label):
                manifest = json.loads(json.dumps(original))
                change(manifest)
                with open(manifest_place, "w") as out:
                    json.dump(manifest, out)
                with self.assertRaises(DumpRefusal) as refused:
                    Dump.open(dump)
                self.assertIn(words, str(refused.exception))
        with open(manifest_place, "w") as out:
            out.write('{"schema": "a", "schema": "b"}')
        with self.assertRaises(DumpRefusal):
            Dump.open(dump)

    def test_a_file_the_manifest_does_not_name_or_a_missing_one_refuses(self):
        dump = self.dump()
        with open(os.path.join(dump, "parts", "stray"), "w") as out:
            out.write("x")
        with self.assertRaises(DumpRefusal) as refused:
            Dump.open(dump)
        self.assertIn("parts/stray", str(refused.exception))
        os.unlink(os.path.join(dump, "parts", "stray"))
        os.unlink(os.path.join(dump, "parts", "db", "s.sqlite3", "sqlite_sequence.jsonl"))
        with self.assertRaises(DumpRefusal) as refused:
            Dump.open(dump)
        self.assertEqual(refused.exception.part, "db/s.sqlite3")
        os.unlink(os.path.join(dump, instance_dump.MANIFEST))
        with self.assertRaises(DumpRefusal) as refused:
            Dump.open(dump)
        self.assertIn("never finished", str(refused.exception))

    def test_an_intact_dump_reads_back_whole(self):
        dump = Dump.open(self.dump())
        self.assertEqual(dump.versions, {"config/pool.json": "baton.v12.pool/1", "db/s.sqlite3": "label", "state/launch": "label"})
        self.assertEqual(dump.read_document("config/pool.json"), b'{"schema": "baton.v12.pool/1"}\n')
        self.assertEqual(dump.part("db/s.sqlite3")["rows"], {"t": 2})
        self.assertEqual((dump.identity, dump.converted), ({"exported_at": NOW}, []))
        # The build's stamp (`build_stamp.stamped`), which a frozen build carries embedded.
        self.assertEqual(dump.manifest["exporter"], build_stamp.stamped(observe=False).get("version"))
        with self.assertRaises(DumpRefusal):
            dump.read_document("db/s.sqlite3")


class Writer(Fixture):
    def test_the_dump_is_a_new_private_directory_outside_the_instance(self):
        with self.writer("dump") as writer:
            writer.finish(identity={})
        self.assertEqual(stat.S_IMODE(os.stat(self.place("dump")).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.place("dump"), instance_dump.MANIFEST)).st_mode), 0o600)
        for path in (self.place("dump"), os.path.join(self.instance, "inside")):
            with self.subTest(path=path):
                with self.assertRaises(command_errors.CommandRefusal) as refused:
                    DumpWriter.create(path, outside=self.instance, again=["dump", "--output", "FILE"])
                # The refusal carries the rerun as a structured exit with FILE to fill in (`open_new_output`).
                self.assertIn(["dump", "--output", "FILE"], [one["command"] for one in refused.exception.exits])
        self.assertFalse(os.path.exists(os.path.join(self.instance, "inside")))

    def test_parts_need_a_normalized_name_that_overlaps_no_other_and_a_version(self):
        document = self.place("d.json")
        with open(document, "w") as out:
            out.write("{}")
        with self.writer("dump") as writer:
            writer.add_document("config/a.json", document, source="config/a.json", version="v")
            for name, version, words in (("config/a.json", "v", "at or around"), ("config/a.json/x", "v", "at or around"),
                                         ("config", "v", "at or around"),
                                         ("../a", "v", "not a normalized"), ("/abs", "v", "not a normalized"),
                                         ("config/./b", "v", "not a normalized"), ("config/b.json", None, "without one")):
                with self.subTest(name=name):
                    with self.assertRaises(DumpRefusal) as refused:
                        writer.add_document(name, document, source=name, version=version)
                    self.assertIn(words, str(refused.exception))
            writer.finish(identity={})
        self.assertEqual(list(Dump.open(self.place("dump")).parts), ["config/a.json"])

    def test_names_and_entries_overlap_whatever_lies_between_them(self):
        """Review r1 concerns: `repo` and `repo/data` with `repo.json` sorted between them; a tree `repo` and a
        document `repo.tar` sharing the entry `parts/repo.tar`. Both refuse in the writer and in the reader."""
        document, tree = self.place("d.json"), self.place("tree")
        with open(document, "w") as out:
            out.write("{}")
        os.mkdir(tree)
        for first, second in ((("repo", "tree"), ("repo/data", "document")), (("repo", "tree"), ("repo.tar", "document"))):
            with self.subTest(second=second[0]):
                with self.writer("dump-" + second[0].replace("/", "-")) as writer:
                    writer.add_tree(first[0], tree, source=first[0], version="v")
                    writer.add_document("repo.json", document, source="repo.json", version="v")
                    with self.assertRaises(DumpRefusal) as refused:
                        writer.add_document(second[0], document, source=second[0], version="v")
                    self.assertIn("at or around", str(refused.exception))
                    writer.finish(identity={})
                parts = [{"name": first[0], "kind": first[1]}, {"name": "repo.json", "kind": "document"},
                         {"name": second[0], "kind": second[1]}]
                self.assertTrue(instance_dump._overlapping(parts))
        self.assertEqual(instance_dump._overlapping([{"name": "parts/x", "kind": "document"}, {"name": "x", "kind": "document"}]), [])

    def test_a_dump_of_more_parts_than_one_canonical_object_holds_finishes(self):
        document = self.place("d.json")
        with open(document, "w") as out:
            out.write("{}")
        with self.writer("many") as writer:
            for at in range(600):
                writer.add_document("config/task-%04d.json" % at, document, source="config/task-%04d.json" % at, version="v")
            writer.finish(identity={})
        dump = Dump.open(self.place("many"))
        self.assertEqual(len(dump.parts), 600)
        self.assertEqual(dump.manifest["digest"], self.array_digest(dump.manifest["parts"]))

    @staticmethod
    def array_digest(parts):
        """DEP-3a's `digest`, computed independently: sha256 of the parts array's canonical JSON (ASCII names,
        strings and non-negative integers only, so sorted keys and no spaces are its canonical form)."""
        return hashlib.sha256(json.dumps(parts, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def test_the_digest_is_the_canonical_json_of_the_parts_array(self):
        """Review r2 item 7: a one-part manifest written by DEP-3a's rule opens; a newline-joined digest does not."""
        document = self.place("d.json")
        with open(document, "w") as out:
            out.write("{}")
        with self.writer("small") as writer:
            writer.add_document("config/a.json", document, source="config/a.json", version="v")
            manifest = writer.finish(identity={})
        self.assertEqual(manifest["digest"], self.array_digest(manifest["parts"]))
        from baton_v12.contracts import canonical
        self.assertEqual(manifest["digest"], canonical.digest(manifest["parts"]).removeprefix("sha256:"))
        place = os.path.join(self.place("small"), instance_dump.MANIFEST)
        with open(place, "w") as out:
            json.dump(dict(manifest, digest=hashlib.sha256(canonical.canonical_bytes(manifest["parts"][0]) + b"\n").hexdigest()), out)
        with self.assertRaises(DumpRefusal) as refused:
            Dump.open(self.place("small"))
        self.assertIn("digest does not match", str(refused.exception))

    def test_an_unreadable_build_stamp_records_no_exporter(self):
        """Review r2 concern: a frozen build whose stamp is missing or malformed (`stamped` -> None)."""
        with mock.patch.object(build_stamp, "stamped", return_value=None):
            with self.writer("unstamped") as writer:
                manifest = writer.finish(identity={})
        self.assertIsNone(manifest["exporter"])
        self.assertIsNone(Dump.open(self.place("unstamped")).manifest["exporter"])

    def test_a_document_version_is_its_in_band_schema_and_a_journal_spanning_versions_has_none(self):
        version = instance_dump.document_version
        self.assertEqual(version(b'{"schema": "baton.v12.stack-instance/1", "x": 1}\n', "instance.json"), "baton.v12.stack-instance/1")
        self.assertEqual(version(b'{"schema": "j/1"}\n{"schema": "j/1"}\n', "history.jsonl"), "j/1")
        self.assertIsNone(version(b"plain text\n", "notes"))
        self.assertIsNone(version(b'{"x": 1}\n', "unstamped.json"))
        self.assertIsNone(version(b"", "empty.jsonl"))
        # Job 0FE (DEP-3a first rule): lines that disagree are carried as they are, each keeping its own version.
        for journal in (b'{"schema": "j/1"}\n{"schema": "j/2"}\n', b'{"schema": "j/1"}\n{"x": 1}\n'):
            with self.subTest(journal=journal):
                self.assertIsNone(version(journal, "history.jsonl"))


if __name__ == "__main__":
    unittest.main()
