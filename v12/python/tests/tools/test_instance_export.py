"""Job 0DY S2: `instance export` (DESIGN DEP-3a), on real stores and trees under temporary roots.

Two fixtures. The OWNER-START instance (`test_cancel_retained_proposal._held_retry`, real owners, the fake provider
and engine boundaries of `test_provider_selection`): a Job whose Run's first attempt ended (its provider killed), a
retry that never prepared, then the Run cancelled under an open prepare-stop -- a held attempt whose settlement is
pending -- with workspaces, a review line, attempt logs, a provider home holding a credential leaf and a discussion
thread. Its deployment places the trees beside the selector; an installed instance has them under `state/`
(`bootstrap`), so they are moved to the installed places (SIMULATED layout: the exporter reads no record, so the
records' paths do not matter to it). The MINIMAL instance: a selector `instance.emit` writes and a Job store
`JobStore.open` creates (`tests/job_manager/test_store.py`'s fixture), for the version and refusal cases. No Docker,
no provider, nothing live.
"""
import contextlib
import hashlib
import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from baton_v12 import exits
from tools import instance, instance_dump, instance_export, stack, stack_command
from tests.job_manager import fixtures
from tests.tools import test_mail_send


def _tree_digest(root):
    """The sha256 of every name and mode, each file's modification time and bytes under ROOT, SQLite's sidecars aside
    where a read-only open may create or maintain them (`-shm`, an empty `-wal`: coordination files, owner M128249;
    so a directory's own modification time, which their creation moves, is left out)."""
    found = hashlib.sha256()
    for directory, subdirectories, files in os.walk(root):
        subdirectories.sort()
        for name in [""] + sorted(files):
            place = os.path.join(directory, name) if name else directory
            if place.endswith("-shm") or (place.endswith("-wal") and not os.path.getsize(place)):
                continue
            held = os.lstat(place)
            found.update(json.dumps([os.path.relpath(place, root), held.st_mode,
                                     held.st_mtime_ns if name else None]).encode())
            if name and not os.path.islink(place):
                found.update(Path(place).read_bytes())
    return found.hexdigest()


# The two Job store tables schema 20 changed, as schema 19 wrote them.
SCHEMA_19_TABLES = ("""CREATE TABLE pool_workers (
  generation INTEGER NOT NULL REFERENCES pool_generations(generation),
  worker_id TEXT NOT NULL,
  lane TEXT NOT NULL CHECK (lane IN ('implementation', 'publication', 'review')),
  participant TEXT NOT NULL,
  canonical_principal TEXT NOT NULL,
  profile_name TEXT NOT NULL,
  profile_digest TEXT NOT NULL,
  eligible_kinds TEXT NOT NULL,
  PRIMARY KEY (generation, worker_id),
  UNIQUE (generation, participant),
  UNIQUE (generation, worker_id, lane, participant, canonical_principal)
)""", """CREATE TABLE stage_allocations (
  assignment_id TEXT PRIMARY KEY,
  stage_id TEXT NOT NULL,
  episode INTEGER NOT NULL,
  generation INTEGER NOT NULL,
  worker_id TEXT NOT NULL,
  lane TEXT NOT NULL CHECK (lane IN ('implementation', 'publication', 'review')),
  participant TEXT NOT NULL,
  canonical_principal TEXT NOT NULL,
  preferred_worker_id TEXT,
  selection_outcome TEXT NOT NULL CHECK (selection_outcome IN
    ('initial', 'preferred', 'fallback')),
  allocation_state TEXT NOT NULL CHECK (allocation_state IN
    ('reserved', 'recovery-required', 'released')),
  reserved_at TEXT NOT NULL,
  recovery_required_at TEXT,
  released_at TEXT,
  release_reason TEXT,
  FOREIGN KEY (stage_id, episode) REFERENCES episodes(stage_id, episode),
  FOREIGN KEY (generation, worker_id, lane, participant, canonical_principal)
    REFERENCES pool_workers(generation, worker_id, lane, participant,
                            canonical_principal),
  CHECK ((allocation_state = 'reserved' AND recovery_required_at IS NULL
          AND released_at IS NULL AND release_reason IS NULL)
      OR (allocation_state = 'recovery-required'
          AND recovery_required_at IS NOT NULL AND released_at IS NULL
          AND release_reason IS NULL)
      OR (allocation_state = 'released' AND released_at IS NOT NULL
          AND release_reason IS NOT NULL))
)""")


def as_schema_19(path):
    """(Moved from the retired `test_job_export`, Job 0DY S5; review r1: the genuine schema-19 table layout, not a
    stamp alone.) A schema-20 Job store holding no pool worker or allocation, rewritten as schema 19 wrote it: the two changed
    tables (and their indexes) in their schema-19 form, and the recorded version 19."""
    import sqlite3
    tables = ('stage_allocations', 'pool_workers')
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as db:
        assert db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == '20'
        for table in tables:
            assert db.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0] == 0, table
        indexes = [sql for (sql,) in db.execute("SELECT sql FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL AND tbl_name IN (?, ?)", tables)]
        db.execute('PRAGMA foreign_keys = OFF')
        db.execute('BEGIN IMMEDIATE')
        for table in tables:
            db.execute('DROP TABLE ' + table)
        for ddl in (*SCHEMA_19_TABLES, *indexes):
            db.execute(ddl)
        db.execute("UPDATE meta SET value = '19' WHERE key = 'schema_version'")
        db.execute('COMMIT')


def _cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = stack_command.cli(list(argv))
    return code, out.getvalue(), err.getvalue()


# An installed instance's places (`instance.layout`, `bootstrap`) of the owner-start fixture's trees and files, by their
# fixture names: `installed_layout` moves them there, an installed-layout case (`SingleWorkerCase.PLACES`) starts there.
INSTALLED_PLACES = {"integration.sqlite3": "db/integration.sqlite3", "task.json": "config/task.json",
                    "job-work": "state/job-work", "launch": "state/launch", "storage": "state/workspaces",
                    "source": "repo/source", "checkout": "repo/checkout", "credentials": "state/credentials"}


def installed_layout(destination):
    """SIMULATED: the owner-start fixture's trees and its integration store moved to an installed instance's places
    (`instance.layout`, `bootstrap`). Its project-admission fixture store, which no instance holds, is removed; its
    attempt's credential slot moves to the credential home `state/credentials/credentials/`."""
    root = Path(destination)
    for name, place in (*INSTALLED_PLACES.items(), ("integration.sqlite3-wal", "db/integration.sqlite3-wal"),
                        ("integration.sqlite3-shm", "db/integration.sqlite3-shm")):
        if (root / name).exists():
            (root / place).parent.mkdir(parents=True, exist_ok=True)
            os.rename(root / name, root / place)
    for scratch in root.glob("scratch-attempt-*"):
        os.rename(scratch, root / "state" / "workspaces" / scratch.name)
    for slot in root.glob("credential-attempt-*"):
        (root / "state" / "credentials" / "credentials").mkdir(parents=True, exist_ok=True)
        os.rename(slot, root / "state" / "credentials" / "credentials" / slot.name)
    for fixture in (root / "db").glob("document-admission-fixture-*"):
        shutil.rmtree(fixture)


def swept(destination):
    """SIMULATED `instance credential-sweep`: the ended attempt's credential slot destroyed."""
    for slot in Path(destination, "state", "credentials", "credentials").iterdir():
        shutil.rmtree(slot)


class OwnerStartExport(unittest.TestCase):

    def setUp(self):
        from tests.tools import test_cancel_retained_proposal as held
        from tools import job_status
        self.held = held
        self.case, self.attempt, self.retry = held._held_retry(self, prepared_failed=False)
        self.assertEqual(held._installed(self.case, "instance", "prepare-stop", "--request-id", "stop", "--reason",
                                         "export")[0], 0)
        document = instance.read(self.case.places["instance"])
        self.work = job_status.read(instance.settings(document))["jobs"][0]["stages"][0]["work_id"]
        self.assertEqual(held._installed(self.case, "job", "cancel", self.work, "--run", "job-a", "--reason", "move")[0], 0)
        self.assertEqual(held._installed(self.case, "job", "thread", "open", self.work, "--thread", "design",
                                         "--request-id", "thread-open")[0], 0)
        self.assertEqual(held._installed(self.case, "job", "thread", "post", self.work, "--thread", "design", "--body",
                                         "carried with the instance", "--request-id", "thread-post")[0], 0)
        self.destination = self.case.places["destination"]
        self.selector = self.case.places["instance"]
        installed_layout(self.destination)
        outside = tempfile.TemporaryDirectory(prefix="v12-export-")
        self.addCleanup(outside.cleanup)
        self.output = os.path.join(outside.name, "dump")

    def leaves(self):
        """(path, bytes) of every provider-home credential leaf the fixture's homes hold."""
        found = []
        for place in Path(self.destination, "state", "job-work").rglob(".credentials.json"):
            found.append((place, place.read_bytes()))
        self.assertTrue(found, "the fixture's provider home holds a credential leaf")
        return found

    def test_a_stopped_instance_exports_every_part_with_its_version_and_digest_and_nothing_under_it_changes(self):
        """Every inventory part is in the dump with its version and digest, the held attempt among its records with
        its hold and no runtime identity, no credential byte anywhere, and nothing under the instance changed."""
        from baton_v12.job_manager import SCHEMA_VERSION, STORE_KIND, owner_settlement
        from baton_v12.worker_manager import ControlStore, attempts, workspaces
        swept(self.destination)
        leaves = self.leaves()
        # An interrupted credential seed beside a leaf (`provider_policy.home`), and a broker root the owner placed
        # inside a carried tree (`BATON_BROKER_ROOT`), hold token bytes too.
        seed = leaves[0][0].parent / ".seed-0a1b"
        seed.write_bytes(b"interrupted-seed-token-0DYS2")
        broker = Path(self.destination, "deployment-state", "broker")
        (broker / "claude-team").mkdir(parents=True)
        (broker / "claude-team" / ".credentials.json").write_bytes(b"broker-token-0DYS2")
        Path(self.destination, "deployment-state", "kept.txt").write_text("deployment evidence")
        # Job 0EI slice 4: a seeded credential's lifecycle record (`provider_policy.home.CREDENTIAL_STATE`) says only
        # that the leaf is there; it stays behind with it, so the moved home reads `empty`.
        from baton_v12.provider_policy.home import CREDENTIAL_STATE
        provider_home_dir = next(one for one in leaves[0][0].parents if one.name == "home")
        marker = provider_home_dir / CREDENTIAL_STATE
        marker.write_text(json.dumps({"schema": "baton.credential-seed/1", "path": ".claude/.credentials.json", "state": "ready"}))
        leaves += [(seed, seed.read_bytes()), (broker / "claude-team" / ".credentials.json", b"broker-token-0DYS2")]
        environ = mock.patch.dict(os.environ, {"BATON_BROKER_ROOT": str(broker)})
        environ.start()
        self.addCleanup(environ.stop)
        with ControlStore.open_readonly(self.case.places["control_store"], incarnation="probe",
                                        clock=lambda: fixtures.NOW) as control:
            self.assertTrue(owner_settlement.records_only(control, self.retry), "the retry is held, records only")
            # THE acceptance shape: the killed first attempt (its runtime destroyed) is carried as held (Q2); the
            # retry, which never launched (no runtime record), is carried as records; neither refuses.
            inventory = {one["attempt_id"]: one for one in attempts.runtime_recovery_inventory(control)}
            self.assertEqual(instance_export._attempt_disposition(control, inventory[self.attempt]), "held")
            self.assertNotIn(self.retry, inventory)
            self.assertEqual(instance_export._attempt_disposition(control, dict(attempt_id=self.retry, runtime=None)),
                             "carry")
        before = _tree_digest(self.destination)
        code, out, err = _cli("instance", "export", "--instance", self.selector, "--output", self.output)
        self.assertEqual(code, 0, (out, err))
        self.assertEqual(_tree_digest(self.destination), before)
        dump = instance_dump.Dump.open(self.output)
        self.assertIn("exporting " + str(len(dump.parts)) + " parts of " + self.destination, out)
        carried = [name for name, row in instance_export.classify(self.destination) if row and row.rule in instance_export.CARRIED]
        self.assertLessEqual(set(carried), set(dump.versions))
        for name in (instance.IDENTITY_PART, "deployment.json", "install-inputs.json", "config/task.json", "db/authority.sqlite3",
                     "db/jobs.sqlite3", "db/control.sqlite3", "db/integration.sqlite3", "state/workspaces",
                     "state/launch", "state/job-work", "repo"):
            self.assertIn(name, dump.parts)
            self.assertTrue(dump.parts[name]["version"] and dump.parts[name]["sha256"], name)
        # DEP-3a R8 (review r1 #9): an unstamped part is at `instance_dump.UNSTAMPED`, never at a release label.
        self.assertEqual(dump.versions["state/launch"], instance_dump.UNSTAMPED)
        self.assertFalse([name for name, version in dump.versions.items() if version.startswith("release ")])
        fallback = instance_dump.UNSTAMPED
        # DEP-3a R8: the selector is not carried; its logical members are.
        self.assertNotIn(instance.FILENAME, dump.parts)
        self.assertEqual(dump.versions[instance.IDENTITY_PART], instance.IDENTITY_SCHEMA)
        self.assertEqual(json.loads(dump.read_document(instance.IDENTITY_PART))["authority_uuid"],
                         instance.read(self.selector)["authority_uuid"])
        self.assertEqual(dump.versions["db/jobs.sqlite3"], STORE_KIND + "/" + str(SCHEMA_VERSION))
        self.assertEqual(dump.versions["state/workspaces"], workspaces.WORKSPACE_AUTHORITY_SCHEMA)
        self.assertEqual(dump.versions["repo"], instance_dump.UNSTAMPED)
        self.assertEqual(dump.identity["destination"], self.destination)
        self.assertEqual(dump.identity["authority_uuid"], instance.read(self.selector)["authority_uuid"])
        self.assertEqual(dump.converted, [])
        # THE HELD ATTEMPT TRAVELS AS RECORDS (Q2): the restored control store still answers it records-only, with no
        # runtime identity, and the restored Job store holds its Run's pending cancellation cleanup.
        scratch = tempfile.mkdtemp(prefix="v12-restored-")
        self.addCleanup(shutil.rmtree, scratch)
        for name in ("db/control.sqlite3", "db/jobs.sqlite3", "db/authority.sqlite3"):
            with contextlib.closing(sqlite3.connect(os.path.join(scratch, os.path.basename(name)), isolation_level=None)) as db:
                dump.restore_store(name, db)
        with ControlStore.open_readonly(os.path.join(scratch, "control.sqlite3"), incarnation="restored",
                                        clock=lambda: fixtures.NOW) as control:
            self.assertTrue(owner_settlement.records_only(control, self.retry))
            self.assertIsNone((attempts.attempt_runtime_of(control, self.retry) or {}).get("runtime_id"))
        with contextlib.closing(sqlite3.connect(os.path.join(scratch, "jobs.sqlite3"))) as db:
            self.assertTrue(db.execute("SELECT count(*) FROM operations WHERE operation_id = 'job.cancel:job-a'").fetchone()[0])
        with contextlib.closing(sqlite3.connect(os.path.join(scratch, "authority.sqlite3"))) as db:
            self.assertIn("carried with the instance", json.dumps(db.execute("SELECT * FROM work_discussion").fetchall()))
        # SECRETS ARE NEVER CARRIED (Q1): no byte of a credential leaf is in any dump file, and the restored provider
        # home keeps everything else.
        for directory, _, files in os.walk(self.output):
            for name in files:
                data = Path(directory, name).read_bytes()
                for _place, token in leaves:
                    self.assertNotIn(token, data, os.path.join(directory, name))
        dump.restore_tree("state/job-work", os.path.join(scratch, "job-work"))
        self.assertFalse(os.path.lexists(os.path.join(scratch, "job-work", os.path.relpath(
            marker, os.path.join(self.destination, "state", "job-work")))), "the credential's lifecycle record stays")
        for place, _token in leaves[:-1]:
            relative = os.path.relpath(place, os.path.join(self.destination, "state", "job-work"))
            self.assertFalse(os.path.lexists(os.path.join(scratch, "job-work", relative)), relative)
            self.assertTrue(os.path.isfile(os.path.join(scratch, "job-work", os.path.dirname(relative), "CLAUDE.md")))
        dump.restore_tree("deployment-state", os.path.join(scratch, "deployment-state"))
        self.assertFalse(os.path.lexists(os.path.join(scratch, "deployment-state", "broker")))
        self.assertTrue(os.path.isfile(os.path.join(scratch, "deployment-state", "kept.txt")))

    def test_an_owner_write_during_the_export_refuses_the_dump_as_inconsistent_and_keeps_nothing(self):
        """A stopped stack still accepts owner writes: a thread post (a store) or a configuration edit (a file) made
        between the export's read and its write refuses the dump, which is removed."""
        swept(self.destination)
        add_tree = instance_dump.DumpWriter.add_tree

        def post():
            # The owner's own `job thread post` through the installed command.
            code, said = self.held._installed(self.case, "job", "thread", "post", self.work, "--thread", "design",
                                              "--body", "meanwhile", "--request-id", "meanwhile")
            self.assertEqual(code, 0, said)

        def edit():
            with open(os.path.join(self.destination, "config", "task.json"), "a") as held:
                held.write("\n")
        for label, write in (("store", post), ("file", edit)):
            with self.subTest(label):
                done = []

                def meanwhile(writer, *args, **named):
                    answer = add_tree(writer, *args, **named)
                    if not done:
                        done.append(write())
                    return answer
                with mock.patch.object(instance_dump.DumpWriter, "add_tree", meanwhile):
                    with self.assertRaises(instance_export.ExportRefusal) as raised:
                        instance_export.export(self.selector, self.output, stream=io.StringIO())
                self.assertIn("changed while it was exported", str(raised.exception))
                self.assertFalse(os.path.lexists(self.output))
                self.assertEqual(exits.exits_of(raised.exception)[-1]["label"], "3. Again")

    def test_a_credential_slot_is_never_carried_and_refuses_nothing(self):
        """Job 0FE (DEP-3a first rule, Q1): the ended attempt's credential slot, unswept, is a credential place: never
        carried, by rule and never as a refusal; nothing under the instance changes."""
        slots = list(Path(self.destination, "state", "credentials", "credentials").iterdir())
        self.assertTrue(slots, "the fixture holds the ended attempt's slot")
        before = _tree_digest(self.destination)
        instance_export.export(self.selector, self.output, stream=io.StringIO())
        dump = instance_dump.Dump.open(self.output)
        self.assertNotIn("state/credentials", dump.parts)
        self.assertFalse([name for name in dump.parts if name.startswith("state/credentials")])
        self.assertEqual(_tree_digest(self.destination), before)


class AttemptExport(unittest.TestCase):
    """THE one acceptance shape of an admitted attempt (`instance_export._attempt_disposition`): records only -> carried;
    runtime ended -> carried as held (Q2); otherwise running -> carried as recorded and held at the destination's first
    start (`test_instance_import.CopiedRunningImport` runs that round trip); only a serving stack refuses."""

    def test_a_records_only_never_prepared_retry_with_pending_cleanup_is_exported(self):
        """The retry whose preparation failed (`test_cancel_retained_proposal._held_retry(prepared_failed=True)`, which
        `test_a_prepared_workspace_is_host_state_and_never_carried` proves records-only), its Run cancelled so its
        cleanup is pending: exported as records, nothing under the instance changed."""
        from baton_v12.job_manager import owner_settlement
        from baton_v12.worker_manager import ControlStore
        from tests.tools import test_cancel_retained_proposal as held
        from tools import job_status
        case, _attempt, retry = held._held_retry(self, prepared_failed=True)
        self.assertEqual(held._installed(case, "instance", "prepare-stop", "--request-id", "stop", "--reason",
                                         "export")[0], 0)
        document = instance.read(case.places["instance"])
        work = job_status.read(instance.settings(document))["jobs"][0]["stages"][0]["work_id"]
        self.assertEqual(held._installed(case, "job", "cancel", work, "--run", "job-a", "--reason", "move")[0], 0)
        destination, selector = case.places["destination"], case.places["instance"]
        installed_layout(destination)
        if Path(destination, "state", "credentials", "credentials").is_dir():
            swept(destination)
        with ControlStore.open_readonly(case.places["control_store"], incarnation="probe",
                                        clock=lambda: fixtures.NOW) as control:
            self.assertTrue(owner_settlement.records_only(control, retry))
        outside = tempfile.TemporaryDirectory(prefix="v12-export-")
        self.addCleanup(outside.cleanup)
        output = os.path.join(outside.name, "dump")
        before = _tree_digest(destination)
        instance_export.export(selector, output, stream=io.StringIO())
        self.assertEqual(_tree_digest(destination), before)
        self.assertIn("db/control.sqlite3", instance_dump.Dump.open(output).parts)

    def test_a_running_attempt_is_carried_and_only_a_serving_stack_refuses(self):
        """A genuinely running attempt: the owner-start fixture's implementation attempt while its provider turn is
        under way (`test_cancel_retained_proposal._signal_ended_claude`, exported from inside the turn, before the
        provider answers). Stopped (DEP-3b step 3: a read-only copy IS the stop): exported as recorded, the attempt
        named once on the export's output, never refused (DEP-3a first rule). Serving (a SIMULATED live manager
        record): the one refusal -- a live process, never a record -- short, its steps numbered 1, 2, 3, the force
        stop among them, no attempt named. Nothing under the instance changes either way."""
        import subprocess
        import sys
        from tests.tools import test_cancel_retained_proposal as held
        from tests.tools import test_provider_selection as providers
        seen = {}
        turn = providers.SelectedBase.turn

        def exported_meanwhile(case, control, role, attempt_id, roots, **operands):
            if not seen:
                selector = case.places["instance"]
                state = instance.read(selector)["state"]
                outside = tempfile.TemporaryDirectory(prefix="v12-export-")
                self.addCleanup(outside.cleanup)
                for label in ("stopped", "serving"):
                    if label == "serving":
                        created = not os.path.isdir(state)
                        os.makedirs(state, exist_ok=True)
                        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
                        self.addCleanup(child.wait)
                        self.addCleanup(child.kill)
                        stack.write_record(state, stack.MANAGER, {"schema": stack.SCHEMA, "name": stack.MANAGER,
                                                                  "pid": child.pid, "started_at": stack.started_at(child.pid)})
                    before = _tree_digest(case.places["destination"])
                    said, found, out = None, None, io.StringIO()
                    try:
                        instance_export.export(selector, os.path.join(outside.name, label), stream=out)
                    except instance_export.ExportRefusal as refused:
                        said, found = str(refused), exits.exits_of(refused)
                    seen[label] = (attempt_id, said, found, out.getvalue(), _tree_digest(case.places["destination"]) == before,
                                   os.path.lexists(os.path.join(outside.name, label)))
                    if label == "serving":
                        stack.clear_record(state, stack.MANAGER)
                        if created:
                            os.rmdir(state)
                # J15A review r1 item 2: the same records as release 12.14.13 wrote them (control store at schema 20,
                # `instance_dump_fixture.control_as_schema_20`, on a copy) still name the running attempt.
                from tests.tools import instance_dump_fixture
                from tools import instance_maintenance
                copy = os.path.join(outside.name, "control-12.14.13.sqlite3")
                with contextlib.closing(instance_maintenance._readonly(instance.layout(instance.read(selector)["destination"])["control_store"])) as reader:
                    instance_maintenance._backup(reader, copy)
                with contextlib.closing(sqlite3.connect(copy, isolation_level=None)) as connection:
                    instance_dump_fixture.control_as_schema_20(connection)
                listed = instance_export.recorded_running({"places": {"control_store": copy}})
                with contextlib.closing(sqlite3.connect(copy)) as connection:
                    kept = instance_dump.store_version(connection)
                seen["released"] = (listed, kept)
            return turn(case, control, role, attempt_id, roots, **operands)
        with mock.patch.object(providers.SelectedBase, "turn", exported_meanwhile):
            held._signal_ended_claude(self, returncode=-9, installed=True)   # the installed layout (`INSTALLED_PLACES`)
        attempt, said, _found, out, unchanged, written = seen["stopped"]
        self.assertIsNone(said)
        self.assertIn("carried    attempt " + attempt + " (runtime running): " + instance_export.CARRIED_RUNNING + "\n", out)
        self.assertTrue(unchanged)
        self.assertTrue(written)
        self.assertEqual(seen["released"], ((["attempt " + attempt + " (runtime running)"], None),
                                            "baton.v12.python.worker-manager/20"))      # listed; the copy unchanged
        # J15A review r2: a control store this release cannot read lists no attempt and says so apart, never as a
        # carried running attempt (near miss of the listing above).
        held = tempfile.TemporaryDirectory(prefix="v12-export-")
        self.addCleanup(held.cleanup)
        unreadable = os.path.join(held.name, "not-a-store.sqlite3")
        Path(unreadable).write_bytes(b"not a database")
        running, said = instance_export.recorded_running({"places": {"control_store": unreadable}})
        self.assertEqual(running, [])
        self.assertIn("this release cannot read " + unreadable + " to list the attempts its records show running (", said)
        self.assertNotIn(instance_export.CARRIED_RUNNING, said)
        attempt, said, found, _out, unchanged, written = seen["serving"]
        self.assertIn("is not stopped (manager live)", said)
        self.assertNotIn(attempt, said)
        self.assertLess(len(said), 300, said)
        self.assertEqual([one["label"] for one in found],
                         ["1. Prepare stop", "1. Confirm the stop", "2. Stop", "2. Force stop", "3. Again"])
        self.assertTrue(unchanged)
        self.assertFalse(written)


class MailExport(test_mail_send.MailCase):
    """A mail thread (DESIGN DEP-3a "mail threads"): the really installed instance of `test_mail_send.MailCase`, its
    `mail setup` and one `mail send`, whose thread lives in the Authority and its configuration in `config/mail.json`."""

    def test_a_mail_thread_travels_with_the_instance(self):
        from baton_v12.authority import Authority
        from baton_v12.authority.identity import derived
        from baton_v12.mail import parse_envelope
        from tools import mail_command
        self.set_up()
        box = self.other_team()
        request, _said = self.send("--body", "Which version reads the export?")
        envelope = parse_envelope(self.file(box, "new", derived(request, "mail") + ".json"),
                                  mail_command._team_name)
        # 0F8: an AWAY notice and the time the team last read its mail.
        self.run_mail("away", "--message", "moving")
        self.run_mail("show", derived(request, "mail"))
        document = instance.read(self.selector)
        outside = tempfile.TemporaryDirectory(prefix="v12-export-")
        self.addCleanup(outside.cleanup)
        output = os.path.join(outside.name, "dump")
        before = _tree_digest(document["destination"])
        instance_export.export(self.selector, output, stream=io.StringIO())
        self.assertEqual(_tree_digest(document["destination"]), before)
        dump = instance_dump.Dump.open(output)
        self.assertIn("config/mail.json", dump.parts)
        self.assertEqual((dump.versions["beside/mail-away.json"], dump.versions["beside/mail-registry.json"]),
                         ("baton.mail-away/1", "baton.mail-registry/1"))
        restored = os.path.join(outside.name, "authority.sqlite3")
        with contextlib.closing(sqlite3.connect(restored, isolation_level=None)) as db:
            dump.restore_store("db/authority.sqlite3", db)
        with Authority.open_readonly(restored) as authority:
            held = authority.work_discussion(envelope["from"]["job"])
        self.assertEqual([one["thread"] for one in held["threads"]], ["mail-" + envelope["thread_id"]])
        self.assertEqual(len(held["posts"]), 1)


def _files_below(root):
    """Every non-directory entry below `root` (relative), which must exist as a directory."""
    assert os.path.isdir(root), root
    return sorted(os.path.relpath(os.path.join(directory, name), root) for directory, _, names in os.walk(root) for name in names)


class MinimalExport(unittest.TestCase):

    def setUp(self):
        from baton_v12.job_manager import JobStore
        held = tempfile.TemporaryDirectory(prefix="v12-export-")
        self.addCleanup(held.cleanup)
        self.root = held.name
        self.destination = os.path.join(self.root, "project", "instance")
        os.makedirs(os.path.join(self.destination, "state"))
        os.makedirs(os.path.join(self.destination, "db"))
        self.places = instance.layout(self.destination)
        from tools import cli_renames
        document = instance.emit(self.destination, authority_uuid=fixtures.UUID,
                                 identity={"fixture": True, "cli_spelling": cli_renames.SPELLING},
                                 runtime={"files": 1, "digest": "0" * 64}, now=1)
        Path(self.places["instance"]).write_text(json.dumps(document))
        self.selector = self.places["instance"]
        with JobStore.open(self.places["job_store"], authority_uuid=fixtures.UUID, incarnation="jobs-1",
                           clock=lambda: fixtures.NOW):
            pass
        self.output = os.path.join(self.root, "dump")

    def exported(self):
        out = io.StringIO()
        before = _tree_digest(self.destination)
        instance_export.export(self.selector, self.output, stream=out)
        # Nothing is run and nothing under the instance is written: no lifecycle lock an installation never took.
        self.assertEqual(_tree_digest(self.destination), before)
        self.assertFalse(os.path.lexists(stack.lock_path(self.places["state"])))
        return instance_dump.Dump.open(self.output)

    def refused(self):
        before = _tree_digest(self.destination)
        with self.assertRaises(instance_export.ExportRefusal) as raised:
            instance_export.export(self.selector, self.output, stream=io.StringIO())
        self.assertIn("Nothing was written.", str(raised.exception))
        self.assertFalse(os.path.lexists(self.output))
        self.assertEqual(_tree_digest(self.destination), before)
        return str(raised.exception), exits.exits_of(raised.exception)

    def test_the_job_store_exports_at_its_own_recorded_version_whatever_this_build_serves(self):
        """Version agnostic: the version is the store's own stamp, never a schema constant -- this build's, and the
        previous one's (the store rewritten as that release wrote it, `as_schema_19`)."""
        from baton_v12.job_manager import SCHEMA_VERSION, STORE_KIND
        self.assertEqual(self.exported().versions["db/jobs.sqlite3"], STORE_KIND + "/" + str(SCHEMA_VERSION))
        shutil.rmtree(self.output)
        as_schema_19(self.places["job_store"])
        dump = self.exported()
        self.assertEqual(dump.versions["db/jobs.sqlite3"], STORE_KIND + "/19")

    def test_a_stopped_instance_with_a_schema_19_control_store_exports_at_its_own_version(self):
        """Review r2 #7 (DEP-3a first rule): the export stays version-agnostic. A control store as schema 19 wrote it
        (the per-checkpoint UNIQUE verdict, recorded version 19), which this build's reader refuses, is exported as
        its records at its own stamp; no earlier-version reader is opened for it."""
        from baton_v12.worker_manager import ControlStore, schema
        self.assertFalse(os.path.lexists(self.places["control_store"]))
        ControlStore.open(self.places["control_store"], incarnation="fixture", clock=lambda: "2026-12-27T00:00:00.000Z").close()
        self.assertEqual(self.exported().versions["db/control.sqlite3"], schema.STORE_KIND + "/" + str(schema.SCHEMA_VERSION))
        shutil.rmtree(self.output)
        with contextlib.closing(sqlite3.connect(self.places["control_store"], isolation_level=None)) as db:
            definition = schema.SCHEMA[schema.SCHEMA.index("CREATE TABLE checkpoint_verdicts ("):]
            definition = definition[:definition.index(") STRICT;") + len(") STRICT;")]
            definition = definition.replace("checkpoint_verdicts (", "old_verdicts (", 1).replace(
                "checkpoint_id         TEXT NOT NULL REFERENCES", "checkpoint_id         TEXT NOT NULL UNIQUE REFERENCES")
            self.assertIn("UNIQUE REFERENCES", definition)
            db.execute("PRAGMA foreign_keys = OFF")
            db.execute("BEGIN IMMEDIATE")
            db.execute(definition)
            db.execute("INSERT INTO old_verdicts SELECT * FROM checkpoint_verdicts")
            db.execute("DROP TABLE checkpoint_verdicts")
            db.execute("ALTER TABLE old_verdicts RENAME TO checkpoint_verdicts")
            db.execute("UPDATE meta SET value = '19' WHERE key = 'schema_version'")
            db.execute("COMMIT")
        with self.assertRaisesRegex(Exception, "is schema '19'; this build is"):   # the near miss: this build's reader refuses it
            ControlStore.open_readonly(self.places["control_store"], incarnation="probe", clock=lambda: "2026-12-27T00:00:00.000Z")
        dump = self.exported()
        self.assertEqual(dump.versions["db/control.sqlite3"], schema.STORE_KIND + "/19")
        self.assertEqual(dump.identity["project"], "project")
        self.assertEqual(dump.identity["instances_root"], self.root)

    def test_the_inventory_classifies_by_name_pattern_and_an_unknown_name_refuses_naming_it(self):
        for name, rule in (("config/task.json", instance_export.DOCUMENT), ("config/task-0a1b.json", instance_export.DOCUMENT),
                           ("worker-image-0a1b.json", instance_export.DOCUMENT),
                           ("worker-image-upgrade.json", instance_export.DOCUMENT),
                           ("pool-policy-transition.json", instance_export.DOCUMENT),
                           ("publication-staging", instance_export.TREE), ("state/credentials", instance_export.SECRET),
                           ("credential-state", instance_export.SECRET),
                           ("pool-policy-0a1b.json", instance_export.DOCUMENT),
                           ("db/jobs.sqlite3", instance_export.STORE), ("db/jobs.sqlite3-wal", instance_export.COMPANION),
                           ("distro.retired-0a1b", instance_export.RUNTIME), ("state/manager.log", instance_export.DERIVED),
                           # Job 0FE: a force stop's saved logs of a container no attempt room holds travel; the rest
                           # of `logs/` is rebuilt (near miss).
                           ("logs/force-stop", instance_export.TREE), ("logs/manager.log", instance_export.DERIVED),
                           ("logs/force-stops", instance_export.DERIVED)):
            self.assertEqual(instance_export.row_of(name).rule, rule, name)
        for name in ("config/task-0a1b.txt", "config/tasks.json", "stray.txt", "state/job-work/x", "db/jobs.sqlite"):
            self.assertIsNone(instance_export.row_of(name), name)
        stray = os.path.join(self.destination, "config", "task-0a1b.txt")
        os.makedirs(os.path.dirname(stray))
        Path(stray).write_text("not a task document")
        said, found = self.refused()
        self.assertIn("does not classify " + stray, said)
        self.assertEqual([one["label"] for one in found], ["3. Again"])
        self.assertEqual(found[0]["command"][-4:], ["--instance", self.selector, "--output", "<new-dump-dir>"])
        self.assertEqual(found[0]["fill"], ["<new-dump-dir>"])

    def test_a_serving_stack_refuses_with_the_working_order_as_exits(self):
        """0BN: read only from the stack's own records: prepare-stop and its confirmation (`runtime_upgrade.
        stop_head`), then stop, or (Job 0FE, DEP-3a first rule) the force stop that always works, before the export
        again."""
        import subprocess
        import sys
        from tools import runtime_upgrade
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        stack.write_record(self.places["state"], stack.MANAGER, {"schema": stack.SCHEMA, "name": stack.MANAGER,
                                                                 "pid": child.pid, "started_at": stack.started_at(child.pid)})
        said, found = self.refused()
        self.assertIn("is not stopped (manager live)", said)
        self.assertEqual([one["label"] for one in found],
                         ["1. Prepare stop", "1. Confirm the stop", "2. Stop", "2. Force stop", "3. Again"])
        held = instance.read(self.selector)
        self.assertEqual(found[:2], runtime_upgrade.stop_head(self.places, held.get("identity")))
        self.assertEqual(found[2]["command"], instance.lifecycle_argv(self.places, "stop", instance.channel(held),
                                                                      held.get("identity")))
        force = found[3]["command"]
        self.assertEqual(force[force.index("stop"):], ["stop", "--force", "--reason", "<reason>", "--request-id",
                                                       "<request-id>", "--instance", self.selector])
        self.assertEqual(found[3]["fill"], ["<reason>", "<request-id>"])

    def test_a_same_length_edit_keeping_the_modification_time_refuses_as_inconsistent(self):
        """DEP-3a: change detection compares file contents, not metadata."""
        place = Path(self.destination, "config", "templates", "plan.json")
        place.parent.mkdir(parents=True)
        place.write_text('{"a": 1}')
        held = os.lstat(place)
        add_store = instance_dump.DumpWriter.add_store

        def meanwhile(writer, *args, **named):
            place.write_text('{"a": 2}')
            os.utime(place, ns=(held.st_atime_ns, held.st_mtime_ns))
            return add_store(writer, *args, **named)
        with mock.patch.object(instance_dump.DumpWriter, "add_store", meanwhile):
            with self.assertRaises(instance_export.ExportRefusal) as raised:
                instance_export.export(self.selector, self.output, stream=io.StringIO())
        self.assertIn("changed while it was exported (config/templates)", str(raised.exception))
        self.assertFalse(os.path.lexists(self.output))

    def test_no_credential_location_is_carried_whether_equal_to_inside_or_containing_a_part(self):
        """Q1, ONE predicate: a broker root equal to a carried tree, nested in one or containing one, an interrupted
        seed and a credential slot's contents are never carried (Job 0FE: the slot directory itself travels empty, the
        custody root a moved attempt's refresh reads); the backstop refuses a credential's bytes found anywhere in the dump."""
        token = b"broker-token-0DYS2-round-3"
        launch = Path(self.destination, "state", "launch", "attempt.log")
        launch.parent.mkdir(parents=True)
        launch.write_text("attempt evidence")
        slot = Path(self.destination, "state", "workspaces", "scratch-attempt-1", "credentials")
        slot.mkdir(parents=True)
        Path(slot.parent, "result.txt").write_text("workspace content")
        for case, broker, gone in (("equal", "deployment-state", "deployment-state"),
                                   ("nested", "deployment-state/broker", None),
                                   ("containing", "state", "state/launch")):
            with self.subTest(case):
                root = Path(self.destination, broker)
                (root / "claude-team").mkdir(parents=True, exist_ok=True)
                (root / "claude-team" / ".credentials.json").write_bytes(token)
                (root / "claude-team" / ".seed-0a1b").write_bytes(token + b"-seed")
                if case != "containing":
                    Path(self.destination, "deployment-state", "kept.txt").write_text("deployment evidence")
                with mock.patch.dict(os.environ, {"BATON_BROKER_ROOT": str(root)}):
                    if case == "containing":
                        # Inside the instance's state container, the broker's files are no inventory entry.
                        self.assertIn("does not classify", self.refused()[0])
                        shutil.rmtree(root / "claude-team")
                        dump = self.exported()
                    else:
                        dump = self.exported()
                for directory, _, files in os.walk(self.output):
                    for name in files:
                        self.assertNotIn(token, Path(directory, name).read_bytes(), name)
                if gone:
                    self.assertNotIn(gone, dump.parts)
                else:
                    restored = tempfile.mkdtemp(prefix="v12-restored-")
                    self.addCleanup(shutil.rmtree, restored)
                    dump.restore_tree("deployment-state", os.path.join(restored, "d"))
                    self.assertTrue(os.path.isfile(os.path.join(restored, "d", "kept.txt")))
                    self.assertFalse(os.path.lexists(os.path.join(restored, "d", "broker")))
                if case != "containing":
                    restored = tempfile.mkdtemp(prefix="v12-restored-")
                    self.addCleanup(shutil.rmtree, restored)
                    dump.restore_tree("state/workspaces", os.path.join(restored, "w"))
                    self.assertTrue(os.path.isfile(os.path.join(restored, "w", "scratch-attempt-1", "result.txt")))
                    self.assertEqual(_files_below(os.path.join(restored, "w", "scratch-attempt-1", "credentials")), [])
                shutil.rmtree(self.output)
                shutil.rmtree(Path(self.destination, "deployment-state"), ignore_errors=True)
        # THE BACKSTOP: the same bytes copied anywhere a part carries refuse the dump, which is removed.
        elsewhere = Path(self.root, "broker")
        (elsewhere / "claude-team").mkdir(parents=True)
        (elsewhere / "claude-team" / ".credentials.json").write_bytes(token)
        Path(self.destination, "config", "templates").mkdir(parents=True)
        Path(self.destination, "config", "templates", "copied.json").write_bytes(token)
        with mock.patch.dict(os.environ, {"BATON_BROKER_ROOT": str(elsewhere)}):
            with self.assertRaises(instance_export.ExportRefusal) as raised:
                instance_export.export(self.selector, self.output, stream=io.StringIO())
        self.assertIn("a credential's bytes were found in the dump", str(raised.exception))
        self.assertFalse(os.path.lexists(self.output))

    def test_an_attempt_credential_slot_is_never_carried_and_refuses_nothing(self):
        """Job 0FE (DEP-3a first rule, Q1): an attempt's slot (`credential_sweep.held_attempts`), empty or holding a
        file, in the instance's credential home and in a workspace's, is a credential place: its contents never carried,
        never a refusal; the workspace around it is carried, the slot directory empty (the moved attempt's custody root)."""
        for home in (os.path.join("state", "credentials"), os.path.join("state", "workspaces", "scratch-attempt-1")):
            with self.subTest(home):
                slot = Path(self.destination, home, "credentials", "attempt-1")
                slot.mkdir(parents=True)
                (slot / "token").write_bytes(b"slot-secret-0FE-never-carried")
                Path(self.destination, home, "kept.txt").write_text("beside the slot")
                try:
                    dump = self.exported()
                finally:
                    shutil.rmtree(Path(self.destination, home))
                self.assertNotIn("state/credentials", dump.parts)
                for directory, _, files in os.walk(self.output):
                    for name in files:
                        self.assertNotIn(b"slot-secret-0FE", Path(directory, name).read_bytes(), name)
                if "workspaces" in home:
                    restored = tempfile.mkdtemp(prefix="v12-restored-")
                    self.addCleanup(shutil.rmtree, restored)
                    dump.restore_tree("state/workspaces", os.path.join(restored, "w"))
                    self.assertTrue(os.path.isfile(os.path.join(restored, "w", "scratch-attempt-1", "kept.txt")))
                    self.assertEqual(_files_below(os.path.join(restored, "w", "scratch-attempt-1", "credentials")), [])
                shutil.rmtree(self.output)

    def test_unfinished_intents_and_publication_staging_travel_as_records(self):
        """Job 0FE (DEP-3a first rule; supersedes S2's intent and staging refusals): a pending image switch, policy
        transition, runtime upgrade, forward upgrade and store conversion (record, partial and converted copy), and an
        interrupted publication's staged files, are records: each is carried as it is, byte for byte, and nothing
        refuses; its owner finishes it in the importing instance."""
        from tools import instance_maintenance, job_store_conversion, runtime_upgrade
        selection = {"worker": "impl-1", "from_image": "sha256:" + "1" * 64, "image": "sha256:" + "3" * 64,
                     "cli_build": "2.1.248", "source": "/srv/v12"}
        written = {"worker-image-upgrade.json": json.dumps({"selection": selection}).encode(),
                   "pool-policy-transition.json": json.dumps({"selection": {"operation": "op-1",
                                                                             "expected_configuration": "e" * 64}}).encode(),
                   # J15A review r1 C-c: each record stamped as its writer stamps it (12.14.13 included); the two
                   # intents above unstamped, as 12.14.13 writes them.
                   "runtime-upgrade.json": json.dumps({"schema": runtime_upgrade.SCHEMA, "to": {}}).encode(),
                   "upgrade.json": json.dumps({"schema": instance_maintenance.UPGRADE_SCHEMA, "phase": "convert",
                                               "distro": "/opt/next/distro"}).encode(),
                   "db/jobs.sqlite3.to-19.json": json.dumps({"schema": job_store_conversion.RECORD_SCHEMA,
                                                             "state": "preparing"}).encode(),
                   "db/jobs.sqlite3.to-19.partial": b"SQLite format 3\x00 a partial copy",
                   # Review r1 C-c: SQLite's rollback journal of an interrupted write into the partial copy.
                   "db/jobs.sqlite3.to-19.partial-journal": b"a hot journal",
                   "db/authority.sqlite3.to-10": b"SQLite format 3\x00 a converted copy",
                   "publication-staging/recovery-1/staged.txt": b"an interrupted publication's staged file",
                   "logs/force-stop/runtime-x.log": b"== docker logs of container runtime-x, saved by force stop f ==\n",
                   "logs/manager.log": b"rebuilt by the importing release\n"}
        for name, data in written.items():
            Path(self.destination, name).parent.mkdir(parents=True, exist_ok=True)
            Path(self.destination, name).write_bytes(data)
        dump = self.exported()
        for name in ("worker-image-upgrade.json", "pool-policy-transition.json"):   # 0DYS5: DEP-3a R8, never a release
            self.assertEqual(dump.versions[name], instance_dump.UNSTAMPED, name)
        from tools import instance_convert
        table = instance_convert.acceptance_table()
        for name, data in written.items():
            if name.startswith(("publication-staging/", "logs/")):
                continue
            self.assertEqual(dump.read_document(name), data, name)
        self.assertNotIn("logs/manager.log", dump.parts)
        dump.restore_tree("logs/force-stop", os.path.join(self.root, "restored-force-stop"))
        self.assertEqual(Path(self.root, "restored-force-stop", "runtime-x.log").read_bytes(), written["logs/force-stop/runtime-x.log"])
        # Every part it carries is one the importing release's acceptance table names, AT the version it was exported
        # with (J15A review r1 C-c: the intents above are unstamped, as 12.14.13 writes them), so the move accepts it.
        for part in dump.parts:
            _pattern, row = instance_convert.row_of(table, part)
            self.assertIsNotNone(row, part)
            self.assertTrue(instance_convert.accepts(row, dump.versions[part]), (part, dump.versions[part]))
        restored = tempfile.mkdtemp(prefix="v12-restored-")
        self.addCleanup(shutil.rmtree, restored)
        dump.restore_tree("publication-staging", os.path.join(restored, "p"))
        self.assertEqual(Path(restored, "p", "recovery-1", "staged.txt").read_bytes(),
                         written["publication-staging/recovery-1/staged.txt"])


if __name__ == "__main__":
    unittest.main()


class TheCredentialMarkerIsNeverFollowed(unittest.TestCase):
    """Job 0EI slice 4 (review r1 concern): the home's credential lifecycle record is excluded as itself. A marker that
    is a link is not that record, so what it points at -- a retained transcript -- is still carried."""

    def test_a_marker_link_excludes_nothing_it_points_at(self):
        from baton_v12.provider_policy.home import CREDENTIAL_STATE
        from tests.manager.disk_roots import disk_backed_under
        root = Path(disk_backed_under(self))
        transcript = root / "job" / "h1" / "home" / ".claude" / "projects" / "-output" / "session.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text("{}\n")
        (root / "job" / "h1" / "home" / CREDENTIAL_STATE).symlink_to(transcript)
        self.assertNotIn("job/h1/home/" + CREDENTIAL_STATE, instance_export._credential_leaves(str(root)))
        (root / "job" / "h1" / "home" / CREDENTIAL_STATE).unlink()
        (root / "job" / "h1" / "home" / CREDENTIAL_STATE).write_text("{}")
        self.assertIn("job/h1/home/" + CREDENTIAL_STATE, instance_export._credential_leaves(str(root)))
