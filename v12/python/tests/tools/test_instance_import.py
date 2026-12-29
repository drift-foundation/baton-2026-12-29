"""Job 0DY S4b: `instance import` (DESIGN DEP-3a *Import is clean*) and the move's end-to-end acceptance.

THE INSTANCE is the owner-start fixture of `test_instance_export.OwnerStartExport` given an installed instance's
records (`instance_dump_fixture.installed`): real owners, the fake provider and engine boundaries of
`test_provider_selection`; a Job whose Run's first attempt ended (its provider killed), a retry that never prepared,
then the Run cancelled under an open prepare-stop -- a records-only attempt whose settlement hold is pending -- with a
discussion thread, workspaces, a review line, attempt logs (evidence) and a provider home holding a credential leaf.
It is moved for real: `instance export` while its runtime says it is release 12.14.13, its control store rewritten as
that release wrote it (`instance_dump_fixture.released_export`; Job 0GB), converted from source (a dev build) and
imported by a runtime that says it is release 12.14.14, `instance convert`, `instance check-dump`, the old instance moved aside,
`instance import` at the same destination (every file a new inode), then `instance start` (`ProviderSignalConclusion.
started`: the real lifecycle lock and readiness gate; SIMULATED: the manager process, a thread running its
first-start pass). The import installs a copy of the old instance's runtime from another directory (one release, the
same bytes), whose built command's `identity` answer -- substituted as every installer suite substitutes it
(`bootstrap._identity_of`) -- names that directory, so it differs from the old one's. Mail threads and the team's
identity travel in `MailImport` (the really installed `test_mail_send` instance, installed with a team name). No
Docker, no provider, nothing live.
"""
import contextlib
import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from baton_v12 import exits, instance_paths, mail
from tools import bootstrap, command_errors, instance, instance_dump, instance_export, instance_import, runtime_upgrade
from tests.job_manager import fixtures
from tests.tools import instance_dump_fixture, test_instance_export, test_mail_send
from tests.tools.test_instance_export import _cli
from tests.manager import test_provider_context as provider_context_tests

TEAM_EXITS = ["1. Start", "2. Retry"]


def _files(root):
    for directory, _subdirectories, files in os.walk(root):
        for name in files:
            yield os.path.join(directory, name)


_identity = instance_dump_fixture.importing_runtime
_imported = instance_dump_fixture.imported


def _elsewhere(test, distro, root, label="elsewhere"):
    """A copy of the runtime DISTRO under ROOT (at LABEL/distro): the same bytes from another directory."""
    copy = os.path.join(root, label, "distro")
    shutil.copytree(distro, copy, symlinks=True)
    test.addCleanup(shutil.rmtree, os.path.dirname(copy), ignore_errors=True)
    return copy


def _refused(test, dump, distro, *more):
    """The import's refusal: (its text, its exits' labels, its exits)."""
    with _identity(distro), test.assertRaises(instance_import.ImportRefusal) as raised:
        instance_import.import_dump(dump, stream=io.StringIO(), distro=distro,
                                    **({"destination": more[1]} if more else {}))
    found = exits.exits_of(raised.exception)
    return str(raised.exception), [one["label"] for one in found], found


def _naming(root, old):
    """Where anything under the instance ROOT names the place OLD: (file, table, column, kind) of each store row
    holding it ("kind" its operation kind when it has one), (file,) of each other file. The runtime and the selector
    describe this installation (the selector names the runtime it was given) and are not read."""
    found = []
    for place in _files(root):
        if "/distro/" in place or place.endswith((runtime_upgrade.IMPORT_JOURNAL, instance.FILENAME)):
            continue
        data = Path(place).read_bytes()
        if old.encode() not in data:
            continue
        if not data.startswith(b"SQLite format 3"):
            found.append((os.path.relpath(place, root),))
            continue
        with contextlib.closing(sqlite3.connect("file:" + place + "?mode=ro", uri=True)) as db:
            for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
                columns = [one[1] for one in db.execute('PRAGMA table_info("' + table + '")')]
                for row in db.execute('SELECT * FROM "' + table + '"'):
                    held = dict(zip(columns, row))
                    for column, value in held.items():
                        if type(value) in (str, bytes) and old.encode() in (value if type(value) is bytes else value.encode()):
                            found.append((os.path.relpath(place, root), table, column, held.get("kind")))
    return sorted(set(found), key=repr)


# Job 0EI slice 6a: what an instance this release created still names its old destination in once moved (`_naming`;
# files by their first three components). Each is a writer of an absolute place this slice did not convert.
STILL_NAMING = {
    ("db/control.sqlite3", "intake_artifacts", "custody_locator", None), ("db/control.sqlite3", "manifests", "body", None),
    ("db/control.sqlite3", "operations", "result", "cleanup.writer-cessation"),
    ("db/control.sqlite3", "operations", "result", "intake.record"),
    ("db/control.sqlite3", "operations", "signature", "cleanup.writer-cessation"),
    ("db/control.sqlite3", "operations", "signature", "intake.record"),
    ("db/control.sqlite3", "output_artifacts", "locator", None),
    ("db/jobs.sqlite3", "operations", "result", "account.pause-identities"),
    ("db/jobs.sqlite3", "operations", "result", "admission.document-bound"),
    ("db/jobs.sqlite3", "operations", "result", "admission.request-status"),
    ("db/jobs.sqlite3", "operations", "result", "owner.start-observation"),
    ("db/jobs.sqlite3", "operations", "result", "temp-space.emptying-intended"),
    ("db/jobs.sqlite3", "operations", "result", "temp-space.reserve"),
    ("db/jobs.sqlite3", "operations", "signature", "account.pause-identities"),
    ("db/jobs.sqlite3", "operations", "signature", "admission.request-status"),
    ("db/jobs.sqlite3", "operations", "signature", "temp-space.reserve"),
    ("state/workspaces/.baton-manager-instance",), ("state/workspaces/.baton-review-lines",),
}


def _status_json(selector, fixture_runtime=False, plain=False):
    """What the installed `status --json --instance SELECTOR` prints, at the fixture's clock (`_installed`).
    FIXTURE_RUNTIME: the instance is the export fixture's, whose selector records a placeholder runtime
    (`instance_dump_fixture.installed`); SIMULATED: its runtime check answers the runtime that is there. PLAIN: what
    plain `status` prints, as text."""
    from tests.tools.test_cancel_retained_proposal import _installed
    from tools import stack
    held = (mock.patch.object(instance, "verify", lambda document: instance.manifest(
        instance.layout(document["destination"])["distro"])) if fixture_runtime else contextlib.nullcontext())
    printed, status = io.StringIO(), stack.status
    # `stack.status` binds its stream when defined; the command's output is taken from it, unchanged.
    with held, mock.patch.object(stack, "status", lambda *a, **k: status(*a, **dict(k, stream=printed))):
        code, out = _installed(type("Case", (), {"places": {"instance": selector}}), "status", *(() if plain else ("--json",)))
    assert code == 0, out
    return printed.getvalue() if plain else json.loads(printed.getvalue())


def _logical(status, destination):
    """A status read without its identity fields: every place it names under DESTINATION written relative to it, and
    the read's own instants (`*observed_at` and `elapsed_seconds`, at any depth), instance identity and store revision
    counters (`job_revision`, `runtime_revision`: commit counts, and the original was read before it was exported)
    dropped."""
    text = json.dumps(status, sort_keys=True).replace(json.dumps(destination)[1:-1], "<D>")

    def without(value, top=False):
        if type(value) is dict:
            return {key: without(one) for key, one in value.items()
                    if not key.endswith("observed_at") and key not in ("elapsed_seconds", "job_revision", "runtime_revision")
                    and not (top and key == "instance_id")}
        return [without(one) for one in value] if type(value) is list else value
    return without(json.loads(text), top=True)


def _cleaned(held):
    """The one cleanup guard of `job replace-run` and `job revise` (`cancellation.require_cleaned`), read only."""
    from baton_v12.job_manager import JobStore, cancellation
    from baton_v12.worker_manager import ControlStore
    with JobStore.open_readonly(held["job_store"], authority_uuid=held["authority_uuid"], incarnation="probe",
                                clock=lambda: fixtures.NOW) as jobs, \
            ControlStore.open_readonly(held["control_store"], incarnation="probe", clock=lambda: fixtures.NOW) as control:
        cancellation.require_cleaned(jobs, "job-a", control)


class MoveCase(unittest.TestCase):
    """THE MOVE FIXTURE, once: the owner-start instance given an installed one's records, `prepare`d, exported as
    release 12.14.13 wrote it (`export`), converted and checked by the commands, then (after `before_move`) moved
    aside; each test imports the dump at its own destination."""

    PREFIX = "v12-import-"

    @classmethod
    def prepare(cls):
        """The instance as this case's move finds it, before the export."""

    @classmethod
    def export(cls, dump, released):
        """The old release's dump at RELEASED (`instance_dump_fixture.released_export`)."""
        instance_dump_fixture.released_export(cls.selector, dump, released)

    @classmethod
    def before_move(cls):
        """What this case reads of the original before it is moved aside."""

    @classmethod
    def setUpClass(cls):
        cls.case = test_instance_export.OwnerStartExport("test_a_credential_slot_is_never_carried_and_refuses_nothing")
        cls.case.setUp()
        cls.addClassCleanup(cls.case.doCleanups)
        cls.root = tempfile.mkdtemp(prefix=cls.PREFIX)
        cls.addClassCleanup(shutil.rmtree, cls.root, ignore_errors=True)
        instance_dump_fixture.installed(cls.case, cls.root, carried=False)
        cls.destination, cls.selector = cls.case.destination, cls.case.selector
        cls.prepare()
        cls.dump = os.path.join(cls.root, "dump")
        cls.released = os.path.join(cls.root, "dump-12.14.13")
        cls.converted = os.path.join(cls.root, "converted")
        cls.export(cls.dump, cls.released)
        for argv in (("instance", "convert", "--input", cls.released, "--output", cls.converted),
                     ("instance", "check-dump", cls.converted)):
            code, out, err = _cli(*argv)
            assert code == 0, (argv, out, err)
        cls.before_move()
        # The old instance is moved aside; most tests import at its own destination.
        cls.aside = cls.destination + instance_import.ASIDE
        os.rename(cls.destination, cls.aside)
        cls.addClassCleanup(instance_import._remove, cls.aside)
        cls.distro = instance.layout(cls.aside)["distro"]

    def tearDown(self):
        if os.path.lexists(self.destination):
            instance_import._remove(self.destination)


class Moved(MoveCase):
    """The move fixture (`MoveCase`) of the owner-start instance as it is."""

    @classmethod
    def prepare(cls):
        cls.leaves = cls.case.leaves()
        cls.work, cls.retry = cls.case.work, cls.case.retry

    @classmethod
    def before_move(cls):
        # Job 0EI slice 6: what the original's installed `status --json` says before it is moved
        # (`test_an_import_elsewhere_...`).
        cls.status = _status_json(cls.selector, fixture_runtime=True)

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        with open(instance.layout(cls.aside)["instance"], encoding="utf-8") as moved:   # a moved selector names D
            cls.old_identity = json.load(moved)["identity"]

    def beside(self):
        """Every name beside the destination that an import could make (the destination, its round trip's scratch,
        the moved instance): what an import that refused must leave as it found it. The parent is the test run's
        shared temporary directory, so other names there are other cases'."""
        name = os.path.basename(self.destination)
        return sorted(one for one in os.listdir(os.path.dirname(self.destination)) if one in (name, "." + name)
                      or one.startswith((name + ".", "." + name + ".")))

    def test_the_moved_instance_round_trips_and_its_first_start_settles_the_carried_attempt(self):
        """THE ACCEPTANCE: the import writes every part as dumped at new inodes, from a runtime of the same bytes in
        another directory (its selector this runtime's, its identity differing from the old one's), and its own round
        trip passes; a second export of the imported instance equals the input byte for byte (the import's carry
        journal describes this installation and is never exported); no credential byte arrived; the discussion thread
        is there; the stack was not started. The first start settles the carried attempt; afterwards nothing is
        unsettled (the ended first attempt owes nothing) and the execution resumes. (This
        fixture's Job was submitted, so it has no objective to revise and no selected Run to replace: the revision and
        replacement after the move are `Drift034Import`'s.)"""
        from tests.tools.test_cancel_retained_proposal import ProviderSignalConclusion, _installed
        from tools import job_status, stack
        distro = _elsewhere(self, self.distro, self.root)
        code, out, err = _imported(self.converted, distro)
        self.assertEqual(code, 0, out + err)
        self.assertIn("compared   the round trip exported it again: every artifact equal to the dump's", out)
        self.assertIn("carried    attempt " + self.retry + " of Run job-a", out)
        self.assertIn("next       ", out)
        held = instance.read(self.selector)
        self.assertEqual(instance.verify(held)["digest"], instance.manifest(self.distro)["digest"])
        self.assertNotEqual(held["identity"], self.old_identity)
        self.assertEqual(held["identity"]["at"], distro)
        self.assertEqual(stack.serving(held["state"]), [])
        for name in ("job_store", "control_store", "authority_store"):
            self.assertNotEqual(os.stat(instance.layout(self.destination)[name]).st_ino,
                                os.stat(instance.layout(self.aside)[name]).st_ino)
        # The import's own round trip, again from outside: byte-equal artifacts, nothing differs.
        again = os.path.join(self.root, "again")
        self.addCleanup(shutil.rmtree, again, ignore_errors=True)
        manifest = instance_export.export(self.selector, again, stream=io.StringIO())
        input_manifest = instance_dump.Dump.open(self.converted).manifest
        self.assertEqual(instance_import.differences(input_manifest, manifest), [])
        self.assertEqual((manifest["digest"], manifest["versions"]), (input_manifest["digest"], input_manifest["versions"]))
        self.assertFalse(os.path.lexists(Path(self.destination, runtime_upgrade.CARRIED_JOURNAL)))
        journal = [json.loads(one) for one in Path(self.destination, runtime_upgrade.IMPORT_JOURNAL).read_text().splitlines()]
        self.assertEqual([(one["attempt_id"], one["by"]) for one in journal], [(self.retry, instance_import.BY)])
        # DB-9 item 2 (Job 0EI slice 4): the instance gets its own import id, local to this installation (the old
        # one had none); the re-export above, equal to the dump, did not carry it.
        from baton_v12.worker_manager import workspaces
        self.assertRegex(Path(self.destination, workspaces.IMPORT_ID).read_text(), r"\A[0-9a-f]{32}\n\Z")
        self.assertFalse(os.path.lexists(Path(self.aside, workspaces.IMPORT_ID)))
        # Modes do not travel: every restored document and store is the owner's alone (the credential registry's
        # owner refuses any other).
        import stat
        for name in ("deployment.json", "config/mail.json", "db/jobs.sqlite3"):
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.destination, name)).st_mode), instance_import.PRIVATE, name)
        # Q1: no credential byte was carried.
        for place in _files(self.destination):
            data = Path(place).read_bytes()
            for _leaf, token in self.leaves:
                self.assertNotIn(token, data, place)
        with contextlib.closing(sqlite3.connect(instance.layout(self.destination)["authority_store"])) as db:
            self.assertIn("carried with the instance", json.dumps(db.execute("SELECT * FROM work_discussion").fetchall()))
        # Before the first start the cancelled Run's cleanup is owed: the one guard refuses revise and replace-run.
        with self.assertRaises(Exception):
            _cleaned(held)
        configuration = json.loads(Path(held["deployment"]).read_text())
        said = ProviderSignalConclusion.started(self, self.case.case, held, configuration)
        self.assertEqual(said.count("settled    carried attempt " + self.retry + " of Run job-a"), 1, said)
        found = job_status.read(instance.settings(held))
        self.assertEqual(found["jobs"][0]["cancellation"]["cleanup"], {"state": "done"})
        self.assertEqual(runtime_upgrade.unresolved(found), [])
        self.assertEqual(found["admission_control"]["safety"]["blockers"], [])
        _cleaned(held)
        self.assertEqual(_installed(self.case.case, "instance", "resume-execution", "--request-id", str(uuid.uuid4()),
                                    "--epoch", "1")[0], 0)

    def test_a_worker_whose_image_the_host_lacks_is_unavailable_with_its_exits_until_the_image_is_there(self):
        """Job 0G3 (DESIGN DEP-3a first rule; 0ET's one mechanism): imported onto a host whose engine has none of its
        pool workers' images, the import and `instance start` succeed; the manager's first start asks the engine
        (SIMULATED at the engine port: Docker's exact `No such image` answer) and freezes each worker unavailable, so
        start, status and the workers page name `pool install-images` and `pool upgrade-image` (each a valid installed
        command line). A credential freeze keeps the image judgment, and a near-miss engine answer proves nothing and
        changes nothing. Then the printed `pool install-images` (the real installed command; SIMULATED: its `docker
        build`, yielding the reproducible image ID each worker names) builds them, and the next start finds them: no
        worker lacks its image. (Admission's hold and the Job's wait: `test_account_pause.UnavailableWorkers`; the
        serving manager admitting a Job once the image is built, with no restart:
        `test_creation_while_serving.AnImageBuiltWhileServing`.)"""
        from baton_v12.job_manager import JobStore, account_pause
        from tests.tools import test_cli_help as cli
        from tests.tools.test_cancel_retained_proposal import ProviderSignalConclusion
        from tools import account_identities, job_observation, job_status
        # Its own destination: no later case reads a store at the path this one's starts wrote.
        where = os.path.join(self.root, "imageless", "moved-project", "instance")
        self.addCleanup(lambda: os.path.lexists(where) and instance_import._remove(os.path.dirname(where)))
        code, out, err = _imported(self.dump, self.distro, "--destination", where)
        self.assertEqual(code, 0, out + err)
        selector = instance.layout(where)["instance"]
        held = instance.read(selector)
        configuration = json.loads(Path(held["deployment"]).read_text())
        images = {one["worker_id"]: one["deployment"]["image_digest"] for one in configuration["workers"]}
        lacking, present, asked = sorted(images)[0], set(), []   # a new host: the engine has none of their images

        def engine(argv, *, seconds=None):
            asked.append(list(argv))
            if argv[1:3] == ["image", "inspect"]:
                return ({"status": 0, "stdout": argv[-1] + "\n", "stderr": ""} if argv[-1] in present else
                        {"status": 1, "stdout": "", "stderr": answer(argv[-1]) + "\n"})
            self.assertEqual(argv[1], "ps", argv)               # the force-stop pass: no container of it on this host
            return {"status": 0, "stdout": "", "stderr": ""}

        def imageless():
            """{worker: its image entry} of each worker frozen unavailable for its image (this fixture's workers
            also lack their credential registry, 0ET's other entry)."""
            with JobStore.open_readonly(held["job_store"], authority_uuid=held["authority_uuid"], incarnation="probe",
                                        clock=lambda: fixtures.NOW) as jobs:
                return {worker: entry for worker, entries in account_pause.unavailable(jobs).items()
                        for entry in entries if entry.get("image")}

        # THE HOST LACKS ITS IMAGE: the first start after the import succeeds and names the worker unavailable with
        # its exits (`instance start` repeats the first start's lines).
        answer = lambda image: "Error: No such image: " + image
        said = ProviderSignalConclusion.started(self, self.case.case, held, configuration, engine_run=engine)
        self.assertIn("\nworker    " + lacking + " unavailable: image " + images[lacking] + " is not on this host; the "
                      "instance starts without it", said)
        self.assertIn(" pool install-images ", said)
        self.assertIn(" pool upgrade-image ", said)
        self.assertIn(["docker", "image", "inspect", "--format", "{{.Id}}", images[lacking]], asked)
        self.assertEqual(sorted(imageless()), sorted(images))
        found = job_status.read(instance.settings(held))
        worker = next(one for one in found["admission_control"]["workers"] if one["worker_id"] == lacking)
        [entry] = [one for one in worker["no_credential"] if one.get("image")]
        commands = [one["command"] for one in entry["exits"] if one["command"]]
        self.assertEqual([command[1:3] for command in commands],
                         [["pool", "install-images"], ["instance", "stop"], ["pool", "upgrade-image"], ["instance", "start"]])
        self.assertIn(lacking, commands[2])
        for command in commands:
            self.assertEqual(cli.invocation_problems(command[1:], cli.installed_leaves()), [], command)
        self.assertIn(("NO IMAGE: image " + images[lacking] + " is not on this host"),
                      [said for said, _steps in job_observation.credential_words(worker)])
        # A credential freeze (as `account add` re-freezes) judges credentials only and keeps the image judgment.
        with JobStore.open(held["job_store"], authority_uuid=held["authority_uuid"], incarnation="probe",
                           clock=lambda: fixtures.NOW) as jobs:
            account_pause.record_identities(jobs, account_identities.of_instance(selector), source="account add")
        self.assertEqual(sorted(imageless()), sorted(images))
        # A NEAR MISS (another daemon sentence) proves nothing either way: what is frozen stands.
        answer = lambda image: "Error response from daemon: no such image " + image
        ProviderSignalConclusion.started(self, self.case.case, held, configuration, engine_run=engine)
        self.assertEqual(sorted(imageless()), sorted(images))
        # The printed `pool install-images` builds it (the real installer; SIMULATED: its `docker build`, which yields
        # the reproducible image ID the workers name); the next start finds it too (no restart is needed while serving:
        # `test_creation_while_serving.AnImageBuiltWhileServing`).
        from tests.tools import worker_context_fixture
        code, built, err = worker_context_fixture.install_images(os.path.join(where, "..", "images"), images[lacking], present)
        self.assertEqual(code, 0, err)
        self.assertEqual({one["digest"] for one in json.loads(built)["providers"].values()}, {images[lacking]})
        ProviderSignalConclusion.started(self, self.case.case, held, configuration, engine_run=engine)
        self.assertEqual(imageless(), {})
        self.assertFalse(any(one.get("image") for other in job_status.read(instance.settings(held))["admission_control"]["workers"]
                             for one in other.get("no_credential") or ()))

    def test_an_import_elsewhere_starts_and_reads_as_the_original(self):
        """Job 0EI slice 6a (Q5 (c), rule B): this release's dump of an instance it created, imported at ANOTHER
        destination (another instances root and project), round-trips, names nothing under the old destination but
        the writers this slice did not convert, reads exactly as the original did apart from its identity fields (its
        places), and starts: the first start settles the carried attempt and the execution resumes."""
        from tests.tools.test_cancel_retained_proposal import ProviderSignalConclusion, _installed
        from tools import job_status
        elsewhere = os.path.join(self.root, "elsewhere", "moved-project", "instance")
        self.addCleanup(lambda: os.path.lexists(elsewhere) and instance_import._remove(os.path.dirname(elsewhere)))
        code, out, err = _imported(self.dump, self.distro, "--destination", elsewhere)
        self.assertEqual(code, 0, out + err)
        self.assertIn("compared   the round trip exported it again: every artifact equal to the dump's", out)
        selector = instance.layout(elsewhere)["instance"]
        held = instance.read(selector)
        self.assertEqual(held["destination"], elsewhere)
        # What still names the old destination, EXACTLY (a new writer of an absolute place fails here): the writers
        # this slice did not convert (reported; none of them is read as a place by status or the first start, which
        # the comparisons below prove).
        self.maxDiff = None
        found = {one if len(one) > 1 else (os.sep.join(one[0].split(os.sep)[:3]),) for one in _naming(elsewhere, self.destination)}
        self.assertEqual(found, STILL_NAMING)
        self.assertEqual(_logical(_status_json(selector), elsewhere), _logical(self.status, self.destination))
        configuration = json.loads(Path(held["deployment"]).read_text())
        said = ProviderSignalConclusion.started(self, self.case.case, held, configuration)
        self.assertEqual(said.count("settled    carried attempt " + self.retry + " of Run job-a"), 1, said)
        found = _status_json(selector)
        self.assertEqual(runtime_upgrade.unresolved(found), [])
        self.assertEqual(found["admission_control"]["safety"]["blockers"], [])
        # AND AFTER THE START (review r3 item 1): the same dump imported at its own destination and started the same
        # way reads exactly as the moved one, identity fields and revision counters apart.
        code, out, err = _imported(self.dump, self.distro)
        self.assertEqual(code, 0, out + err)
        original = instance.read(self.selector)
        said = ProviderSignalConclusion.started(self, self.case.case, original,
                                                json.loads(Path(original["deployment"]).read_text()))
        self.assertEqual(said.count("settled    carried attempt " + self.retry + " of Run job-a"), 1, said)
        self.assertEqual(_logical(found, elsewhere), _logical(_status_json(self.selector), self.destination))

    def test_the_converted_12_14_13_dump_imports_elsewhere_starts_and_reads_as_the_original(self):
        """Job 0HC (DB-9 item 7, the side mapping): the 12.14.13 dump converted by the registered step (its stores
        marked with the destination it was written at) imports at ANOTHER destination, round-trips (the marker travels
        as recorded), reads exactly as the original did apart from its identity fields, and starts: the first start
        settles the carried attempt. Its stores name the old destination as their marker, the converter's record."""
        from tests.tools.test_cancel_retained_proposal import ProviderSignalConclusion
        elsewhere = os.path.join(self.root, "elsewhere-converted", "moved-project", "instance")
        self.addCleanup(lambda: os.path.lexists(elsewhere) and instance_import._remove(os.path.dirname(elsewhere)))
        code, out, err = _imported(self.converted, self.distro, "--destination", elsewhere)
        self.assertEqual(code, 0, out + err)
        self.assertIn("compared   the round trip exported it again: every artifact equal to the dump's", out)
        self.assertEqual(instance_paths.earlier_destination(elsewhere), self.destination)
        selector = instance.layout(elsewhere)["instance"]
        held = instance.read(selector)
        self.maxDiff = None
        self.assertEqual(_logical(_status_json(selector), elsewhere), _logical(self.status, self.destination))
        said = ProviderSignalConclusion.started(self, self.case.case, held, json.loads(Path(held["deployment"]).read_text()))
        self.assertEqual(said.count("settled    carried attempt " + self.retry + " of Run job-a"), 1, said)
        found = _status_json(selector)
        self.assertEqual(runtime_upgrade.unresolved(found), [])
        self.assertEqual(found["admission_control"]["safety"]["blockers"], [])

    def test_a_12_14_13_dump_with_review_lines_converts_keeping_every_row(self):
        """Job 0GB: the dump of release 12.14.13 (control store 20, its review line's devices recorded) does not pass
        this release's check; the registered step 20 -> 21 rewrites the table, keeping every row byte for byte, its
        result passes, and it imports with every row intact (the byte-equal export again: the acceptance above)."""
        from tools import dump_check, instance_convert
        part = instance.layout("")["control_store"]
        released, converted = instance_dump.Dump.open(self.released), instance_dump.Dump.open(self.converted)
        self.assertEqual((released.versions[part], converted.versions[part]),
                         ("baton.v12.python.worker-manager/20", "baton.v12.python.worker-manager/21"))
        self.assertEqual(converted.converted, instance_dump_fixture.CHAIN_FROM_12_14_13)
        found, _, _ = dump_check.check(self.released, table=instance_convert.acceptance_table())
        self.assertEqual({(one["part"], one["violation"]) for one in found}, {(part, dump_check.UNKNOWN_VERSION)})
        rows = []
        for dump in (released, converted):
            with contextlib.closing(sqlite3.connect(":memory:")) as connection:
                dump.restore_store(part, connection)
                rows.append(connection.execute("SELECT rowid, * FROM review_lines ORDER BY rowid").fetchall())
        self.assertTrue(rows[0])
        self.assertEqual(rows[1], rows[0])
        self.assertEqual({(one[7], one[8]) for one in rows[1]}, {(2049, 4097)})
        # Copilot ruling (J15A r2, DESIGN Q7): the move is the one path from 20 to 21 -- the converted dump imports, and
        # the imported control store, at 21, holds every row byte for byte (no store opener ever reads schema 20).
        code, out, err = _imported(self.converted, self.distro)
        self.assertEqual(code, 0, out + err)
        with contextlib.closing(sqlite3.connect(instance.layout(self.destination)["control_store"])) as connection:
            self.assertEqual(instance_dump.store_version(connection), "baton.v12.python.worker-manager/21")
            self.assertEqual(connection.execute("SELECT rowid, * FROM review_lines ORDER BY rowid").fetchall(), rows[0])
        # Every other part is the export's, byte for byte, version included: owner R8, no artifact carries a release
        # version (Job 0GB r3), so the old runtime's, the converter's and the importing runtime's labels all differ and
        # the import's strict round trip (the acceptance above) still holds.
        # (Job 0EI slice 6a: the same step rewrites the place documents relative to `D` and adds its marker to each
        # store's `meta` -- every record of every store kept byte for byte, DB-9 item 7.)
        layout = instance.layout("")
        journals = {layout["job_store"]: "operations", layout["authority_store"]: "operation"}
        for name in (*journals, part):
            held = []
            for dump in (released, converted):
                with contextlib.closing(sqlite3.connect(":memory:")) as connection:
                    dump.restore_store(name, connection)
                    tables = [one[0] for one in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT IN ('review_lines') ORDER BY name")]
                    held.append({table: connection.execute(
                        'SELECT rowid, * FROM "' + table + '"' + (" WHERE key != ?" if table == "meta" else "")
                        + " ORDER BY rowid", (instance_paths.EARLIER_KEY,) if table == "meta" else ()).fetchall()
                        for table in tables if not (name == part and table == "meta")})
            self.assertEqual((released.meta_value(name, instance_paths.EARLIER_KEY),
                              converted.meta_value(name, instance_paths.EARLIER_KEY)), (None, self.destination), name)
            self.assertTrue(held[0], name)
            self.assertEqual(held[1], held[0], name)
        changed = {part, "deployment.json", "install-inputs.json", "bootstrap.json", *journals}
        kept = [name for name in converted.parts if name not in changed]
        self.assertEqual({name: converted.parts[name] for name in kept}, {name: released.parts[name] for name in kept})
        self.assertEqual(set(converted.parts), set(released.parts))
        self.assertFalse([version for version in converted.versions.values() if version.startswith("release ")])
        self.assertIn(instance_dump.UNSTAMPED, set(converted.versions.values()))
        from tools import release_label
        self.assertEqual((release_label.running(), release_label.stated(release_label.read(self.distro))),
                         (None, instance_dump_fixture.IMPORTING))

    def test_a_dump_edited_by_hand_and_resealed_imports_as_edited(self):
        """R10: a team transforms a dump on purpose with its own tools, `instance check-dump --seal`s it, and imports
        it; the imported instance holds the edit and the round trip passes against the edited dump."""
        edited = os.path.join(self.root, "edited")
        self.addCleanup(shutil.rmtree, edited, ignore_errors=True)
        shutil.copytree(self.converted, edited)
        part = instance_dump.Dump.open(edited).part("config/worker-temp-space.json")
        place = Path(edited, instance_dump.entry_of(part))
        document = json.loads(place.read_text())
        changed = {key: (value // 2 if type(value) is int and value > 1 else value) for key, value in document.items()}
        self.assertNotEqual(changed, document)
        place.write_text(json.dumps(changed))
        code, out, err = _imported(edited, self.distro)
        self.assertNotEqual(code, 0, out)
        self.assertIn("digest mismatch", out + err)
        self.assertFalse(os.path.lexists(self.destination))
        self.assertEqual(_cli("instance", "check-dump", edited, "--seal")[0], 0)
        code, out, err = _imported(edited, self.distro)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(json.loads(Path(self.destination, "config", "worker-temp-space.json").read_text()), changed)

    def test_a_carried_unfinished_intent_is_named_before_the_start(self):
        """Job 0FE (review r1 concern): a pool policy transition carried unfinished blocks the start until its retry
        finishes it, so the import's next steps name that retry (`fresh_attempt_ports.pending_refusal`, its recorded
        operands) before the start; a selection that is no object (review r2 near miss) leaves the placeholders
        rather than failing after the publication. (SIMULATED: the intent added to the dump as a team would, then
        sealed.)"""
        from tools import pool_policy
        for selection, words in (({"operation": "op-1", "expected_configuration": "e" * 64},
                                  "--request-id op-1 --expected-configuration " + "e" * 64),
                                 (["op-1"], "--request-id '<request-id>' --expected-configuration '<expected-configuration>'")):
            with self.subTest(selection=selection):
                self.tearDown()                      # the previous subtest's import
                edited = os.path.join(self.root, "with-intent")
                shutil.rmtree(edited, ignore_errors=True)
                self.addCleanup(shutil.rmtree, edited, ignore_errors=True)
                shutil.copytree(self.converted, edited)
                manifest_place = Path(edited, instance_dump.MANIFEST)
                manifest = json.loads(manifest_place.read_text())
                template = next(one for one in manifest["parts"] if one["name"] == "config/worker-temp-space.json")
                # Rule B (0EI slice 6): a converted dump names a part under `D` relative to it, like its neighbours.
                part = dict(template, name=pool_policy.INTENT, source=pool_policy.INTENT,
                            version=pool_policy.INTENT_SCHEMA)
                Path(edited, instance_dump.entry_of(part)).write_text(json.dumps({
                    "schema": pool_policy.INTENT_SCHEMA, "selection": selection}))
                manifest["parts"] = sorted(manifest["parts"] + [part], key=lambda one: one["name"])
                manifest_place.write_text(json.dumps(manifest))
                self.assertEqual(_cli("instance", "check-dump", edited, "--seal")[0], 0)
                code, out, err = _imported(edited, self.distro)
                self.assertEqual(code, 0, out + err)
                nexts = [line for line in out.splitlines() if line.startswith("next ")]
                self.assertEqual(len(nexts), 3, out)
                self.assertIn("finish the pending policy transition with its recorded operands", nexts[0])
                self.assertIn("pool transition-policy --instance " + self.selector + " " + words, nexts[1])
                self.assertIn(" start", nexts[2])

    def test_a_round_trip_difference_refuses_with_the_team_exits_and_leaves_nothing_behind(self):
        """SIMULATED importer defect: one restored member's modification time is one nanosecond later than the dump's.
        The round trip names the part and member; nothing is published, no temporary is left, the exits are the
        team's two."""
        before = self.beside()
        restore = instance_dump.Dump.restore_tree

        def later(dump, name, destination):
            restore(dump, name, destination)
            if name == "state/launch":
                held = os.lstat(destination).st_mtime_ns + 1
                os.utime(destination, ns=(held, held))
        with mock.patch.object(instance_dump.Dump, "restore_tree", later):
            said, labels, _found = _refused(self, self.converted, self.distro)
        self.assertIn("part state/launch: round-trip difference (sha256)", said)
        self.assertEqual(labels, TEAM_EXITS)
        self.assertFalse(os.path.lexists(self.destination))
        self.assertEqual(self.beside(), before)

    def test_what_a_refused_import_cannot_remove_is_named_with_its_removal(self):
        """C-d: a refused import never says nothing is left when something is: SIMULATED, the destination's removal
        fails; the refusal names it with the command that removes it, before the team's exits."""
        remove = instance_import._remove

        def stuck(place):
            if place != self.destination:
                remove(place)
        with mock.patch.object(instance_export, "export", side_effect=instance_export.ExportRefusal("SIMULATED")), \
                mock.patch.object(instance_import, "_remove", stuck):
            said, labels, found = _refused(self, self.converted, self.distro)
        self.assertIn(self.destination + " could not be removed", said)
        self.assertNotIn("no temporary file is left", said)
        self.assertEqual(labels, ["Remove " + self.destination] + TEAM_EXITS)
        self.assertEqual(found[0]["command"], ["rm", "-rf", "--", self.destination])
        self.assertEqual(self.beside(), sorted([os.path.basename(self.destination), os.path.basename(self.aside)]))

    def test_a_scratch_that_cannot_be_removed_refuses_before_the_publication_naming_it(self):
        """Review r2 C-d: the round trip's scratch is removed inside the cleanup handler, before the selector is
        published. SIMULATED: its removal fails; nothing is published, the refusal names the scratch with its removal
        before the team's exits."""
        remove, stuck = instance_import._remove, []

        def sticky(place):
            if os.path.basename(place).startswith("." + os.path.basename(self.destination) + ".import-"):
                stuck.append(place)
                raise OSError("SIMULATED: the scratch cannot be removed")
            remove(place)
        with mock.patch.object(instance_import, "_remove", sticky):
            said, labels, found = _refused(self, self.converted, self.distro)
        [scratch] = set(stuck)
        self.addCleanup(remove, scratch)
        self.assertIn(scratch + " could not be removed", said)
        self.assertEqual(labels, ["Remove " + scratch] + TEAM_EXITS)
        self.assertEqual(found[0]["command"], ["rm", "-rf", "--", scratch])
        self.assertFalse(os.path.lexists(self.destination))

    def test_a_dump_that_fails_the_check_an_occupied_and_another_destination_refuse_before_any_write(self):
        before = self.beside()
        damaged = os.path.join(self.root, "damaged")
        self.addCleanup(shutil.rmtree, damaged, ignore_errors=True)
        shutil.copytree(self.converted, damaged)
        [table] = [one for one in Path(damaged, "parts", "db", "jobs.sqlite3").glob("*.jsonl") if one.stat().st_size][:1]
        data = bytearray(table.read_bytes())
        data[-2] ^= 1
        table.write_bytes(bytes(data))
        said, labels, _found = _refused(self, damaged, self.distro)
        self.assertIn("does not pass `instance check-dump`", said)
        self.assertIn("db/jobs.sqlite3", said)
        self.assertEqual(labels, TEAM_EXITS)
        self.assertEqual(self.beside(), before)
        # Item 9: a dump the converter cannot even open (no manifest) refuses with the team's exits too.
        from tools import instance_convert
        os.unlink(os.path.join(damaged, instance_dump.MANIFEST))
        with self.assertRaises(instance_dump.DumpRefusal) as raised:
            instance_convert.convert(damaged, os.path.join(self.root, "never"))
        self.assertEqual([one["label"] for one in exits.exits_of(raised.exception)], TEAM_EXITS)
        self.assertFalse(os.path.lexists(os.path.join(self.root, "never")))
        # Review r2 item 9: a refusal that names its own exit (an output inside the input) carries the team's too.
        with self.assertRaises(command_errors.CommandRefusal) as raised:
            instance_convert.convert(self.released, os.path.join(self.released, "inside"))
        labels = [one["label"] for one in exits.exits_of(raised.exception)]
        self.assertEqual(labels[-2:], TEAM_EXITS)
        self.assertGreater(len(labels), 2, labels)
        self.assertEqual([name for name in os.listdir(self.released) if ".convert-" in name], [])  # scratch removed
        self.assertFalse(os.path.lexists(os.path.join(self.released, "inside")))
        # Occupied: whatever is there is left exactly as it is.
        os.mkdir(self.destination)
        Path(self.destination, "kept").write_text("somebody's")
        said, labels, found = _refused(self, self.converted, self.distro)
        self.assertIn("is occupied", said)
        self.assertEqual(labels, ["3. Move aside", "4. Again"] + TEAM_EXITS)
        # Review r2 (EDGE): the class's earlier move left `ASIDE` there (as going back after a move does), so the
        # exit names the first free name, never a move into that directory (which would nest the instance in it).
        self.assertTrue(os.path.isdir(self.aside))
        self.assertEqual(found[0]["command"], ["mv", "--", self.destination, self.destination + instance_import.ASIDE + "-2"])
        self.assertEqual(os.listdir(self.destination), ["kept"])
        os.mkdir(self.destination + instance_import.ASIDE + "-2")
        self.addCleanup(shutil.rmtree, self.destination + instance_import.ASIDE + "-2", True)
        _said, _labels, found = _refused(self, self.converted, self.distro)
        self.assertEqual(found[0]["command"], ["mv", "--", self.destination, self.destination + instance_import.ASIDE + "-3"])
        os.rmdir(self.destination + instance_import.ASIDE + "-2")
        shutil.rmtree(self.destination)
        # Another destination is no refusal (Q5 (c)), neither for an instance this release created (Job 0EI slice 6a:
        # `test_an_import_elsewhere_...`) nor for one the converter made from an earlier release's dump (Job 0HC:
        # `test_the_converted_12_14_13_dump_imports_elsewhere_...`).


def _images_record(distro, record):
    """RECORD (bytes; None: none) as the runtime DISTRO's worker-images record; DISTRO."""
    from tools import worker_image_install
    place = Path(distro, worker_image_install.RECORD)
    if place.exists():
        place.unlink()
    if record is not None:
        place.write_bytes(record)
    return distro


def _record(digit):
    """A worker-images record (`worker_image_install`'s own encoding) of the image context DIGIT * 64."""
    from tools import worker_image_install
    return worker_image_install.encoded(worker_image_install._held(Path("/nonexistent-0JL"), digit * 64, {}, {}))


class RuntimeRecordMove(MoveCase):
    """Job 0JL: the move fixture (`MoveCase`) of an instance whose runtime A holds a worker-images record, its dump
    written by `instance export` (this release's) with its control store as release 12.14.13 wrote it
    (`instance_dump_fixture.as_schema_20`), then imported onto runtime B. SIMULATED: the fixture's runtime holds the
    record A (`_images_record`) and its selector names that runtime's digest, as an installed one does (the
    fixture's names a placeholder)."""

    PREFIX = "v12-import-record-"

    @classmethod
    def prepare(cls):
        from tools import worker_image_install
        cls.name = instance_export.BESIDE + worker_image_install.RECORD
        distro = _images_record(instance.layout(cls.destination)["distro"], _record("a"))
        held = json.loads(Path(cls.selector).read_text())
        runtime = instance.manifest(distro)
        Path(cls.selector).write_text(json.dumps(dict(held, runtime={"files": runtime["files"], "digest": runtime["digest"]})))

    @classmethod
    def export(cls, dump, released):
        code, out, err = _cli("instance", "export", "--instance", cls.selector, "--output", dump)
        assert code == 0, (out, err)
        instance_dump_fixture.as_schema_20(dump, released)

    def exported_again(self, label):
        """`instance export` of the imported instance: its dump."""
        again = os.path.join(self.root, "again-" + label)
        self.addCleanup(shutil.rmtree, again, ignore_errors=True)
        code, out, err = _cli("instance", "export", "--instance", self.selector, "--output", again)
        self.assertEqual(code, 0, out + err)
        return instance_dump.Dump.open(again)

    def test_onto_a_runtime_with_another_record_or_none_it_compares_what_it_carried(self):
        """The dump carries A's record and names A's digest; runtime B holds another record, or none. The import
        leaves the record to B, its round trip compares every other artifact byte for byte and says which it left, and
        the export of the imported instance carries B's record (or none)."""
        converted = instance_dump.Dump.open(self.converted)
        self.assertEqual(converted.read_document(self.name), _record("a"))
        for label, record in (("runtime-b", _record("b")), ("runtime-none", None)):
            with self.subTest(runtime=label):
                self.tearDown()
                code, out, err = _imported(self.converted, _images_record(_elsewhere(self, self.distro, self.root, label), record))
                self.assertEqual(code, 0, out + err)
                self.assertIn("compared   the round trip exported it again: every artifact equal to the dump's but "
                              + self.name + ", left to the new runtime (a record inside the runtime; the dump is of an "
                              "instance installed with another runtime)\n", out)
                exported = self.exported_again(label)
                self.assertEqual(exported.read_document(self.name) if self.name in exported.parts else None, record)
                without = lambda manifest: {**manifest, "parts": [one for one in manifest["parts"] if one["name"] != self.name]}  # noqa: E731
                self.assertEqual(instance_import.differences(without(converted.manifest), without(exported.manifest)), [])

    def test_onto_the_same_runtime_it_compares_whole(self):
        """A runtime of the same bytes in another directory is the same runtime (its digest): the round trip compares
        every part, the record included; a dump whose record is not its runtime's then refuses (SIMULATED: the
        record edited in the dump and resealed, R10), leaving nothing behind."""
        code, out, err = _imported(self.converted, _elsewhere(self, self.distro, self.root, "runtime-same"))
        self.assertEqual(code, 0, out + err)
        self.assertIn("compared   the round trip exported it again: every artifact equal to the dump's\n", out)
        self.assertEqual(self.exported_again("same").read_document(self.name), _record("a"))
        self.tearDown()
        edited = os.path.join(self.root, "edited")
        self.addCleanup(shutil.rmtree, edited, ignore_errors=True)
        shutil.copytree(self.converted, edited)
        Path(edited, instance_dump.entry_of(instance_dump.Dump.open(edited).part(self.name))).write_bytes(_record("b"))
        self.assertEqual(_cli("instance", "check-dump", edited, "--seal")[0], 0)
        said, labels, _found = _refused(self, edited, _elsewhere(self, self.distro, self.root, "runtime-same-2"))
        self.assertIn("part " + self.name + ": round-trip difference (sha256)", said)
        self.assertEqual(labels, TEAM_EXITS)
        self.assertFalse(os.path.lexists(self.destination))


def installed_storage(case):
    """SIMULATED, before the deployment records it: the fixture's workspace storage placed where an installed instance
    keeps it -- `state/workspaces` under its destination (`pool.py`) -- so it moves with the instance."""
    place = os.path.join(case.state, "state", "workspaces")
    os.makedirs(os.path.dirname(place), exist_ok=True)
    os.rename(case.storage, place)
    case.storage = case.config["workspace_storage"] = place


class MovedWithOpenControls(unittest.TestCase):
    """Job 0EI slice 6a acceptance (2), through the installed commands: the owner-start instance with an open stop
    epoch (`instance prepare-stop`, the fixture's), an open admission drain (`scheduler drain`) and a PENDING
    execution-resume request (`instance resume-execution` while a manager serves -- SIMULATED: its guard is held, so
    the request is recorded for the serving owner) is exported by this release and imported at ANOTHER destination. Its
    status names each, by the instance's Authority UUID; each request id run again there is the same act; after the
    first start the pending request run again resumes execution and `scheduler resume` closes the drain."""

    def test_the_stop_the_drain_and_the_pending_resume_move_and_resume(self):
        from baton_v12.worker_manager import workspaces
        from tests.tools.test_cancel_retained_proposal import ProviderSignalConclusion, _installed
        from tools import fresh_attempt_ports
        case = test_instance_export.OwnerStartExport("test_a_credential_slot_is_never_carried_and_refuses_nothing")
        case.setUp()
        self.addCleanup(case.doCleanups)
        root = tempfile.mkdtemp(prefix="v12-import-controls-")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        instance_dump_fixture.installed(case, root, carried=False)
        here = case.case
        self.assertEqual(_installed(here, "scheduler", "drain", "--reason", "move", "--request-id", "drain-1")[0], 0)

        class Serving:                                   # SIMULATED: the serving manager holds the instance's guard
            def held(self):
                raise workspaces.ManagerActive("refused", "precondition", "a manager serves this instance")
        with mock.patch.object(fresh_attempt_ports.InstanceOwnership, "of", lambda *a, **k: Serving()):
            code, said = _installed(here, "instance", "resume-execution", "--epoch", "1", "--request-id", "resume-1")
        self.assertEqual(code, 0, said)
        dump = os.path.join(root, "dump")
        instance_export.export(case.selector, dump, stream=io.StringIO())
        os.rename(case.destination, case.destination + instance_import.ASIDE)
        self.addCleanup(instance_import._remove, case.destination + instance_import.ASIDE)
        distro = instance.layout(case.destination + instance_import.ASIDE)["distro"]
        elsewhere = os.path.join(root, "elsewhere", "moved-project", "instance")
        self.addCleanup(lambda: os.path.lexists(elsewhere) and instance_import._remove(os.path.dirname(elsewhere)))
        code, out, err = _imported(dump, distro, "--destination", elsewhere)
        self.assertEqual(code, 0, out + err)
        selector = instance.layout(elsewhere)["instance"]
        moved = type("Case", (), {"places": {"instance": selector}})
        held = instance.read(selector)
        uuid_ = held["authority_uuid"]
        control = _status_json(selector)["admission_control"]
        self.assertEqual((control["stop"]["open"]["epoch"], control["stop"]["open"]["instance_id"]), (1, uuid_))
        self.assertEqual((control["drain"]["open"]["epoch"], control["drain"]["open"]["instance_id"]), (1, uuid_))
        self.assertEqual([(one["operation_id"], one["instance_id"]) for one in control["pending_execution_resumes"]],
                         [("resume-1", uuid_)])
        # The same request ids at the new destination: the same acts (nothing new opens).
        self.assertEqual(_installed(moved, "instance", "prepare-stop", "--request-id", "stop", "--reason", "export")[0], 0)
        self.assertEqual(_installed(moved, "scheduler", "drain", "--reason", "move", "--request-id", "drain-1")[0], 0)
        code, said = _installed(moved, "scheduler", "drain", "--reason", "other", "--request-id", "drain-1")
        self.assertNotEqual(code, 0, said)                     # a changed request under a used id is refused
        control = _status_json(selector)["admission_control"]
        self.assertEqual((len(control["stop"]["history"]), len(control["drain"]["history"])), (1, 1))
        configuration = json.loads(Path(held["deployment"]).read_text())
        ProviderSignalConclusion.started(self, here, held, configuration)
        # The pending request, run again: the act it asked for, now with no manager serving.
        code, said = _installed(moved, "instance", "resume-execution", "--epoch", "1", "--request-id", "resume-1")
        self.assertEqual(code, 0, said)
        self.assertEqual(_installed(moved, "scheduler", "resume", "--epoch", "1", "--request-id", "undrain-1")[0], 0)
        control = _status_json(selector)["admission_control"]
        self.assertEqual((control["stop"]["open"], control["drain"]["open"], control["pending_execution_resumes"]),
                         (None, None, []))
        self.assertEqual(_installed(moved, "instance", "resume-execution", "--epoch", "1", "--request-id", "resume-1")[0], 0)
        self.assertEqual(len(_status_json(selector)["admission_control"]["stop"]["history"]), 2)


class TeamCopyOf12_14_13(unittest.TestCase):
    """Job 0HC, owner ruling 2026-12-28 (option (b)): an unmodified team copy of 12.14.13, whose provider adapters that
    build realized -- with ITS worker instructions (SIMULATED: the instance is built, run and exported while the
    packaged instructions are other bytes, as 12.14.13's were: 12940 bytes, sha256:11fd0011..., against this build's) --
    is refused by this build as written, converts (the registered step composes each provider adapter with this
    build's code at the worker's own image and CLI build, `worker_image_upgrade.recomposed`), imports at ANOTHER
    destination and answers plain `status` with no further step; its first start settles the carried attempt."""

    EARLIER = b"# Worker instructions\n\nAs an earlier build delivered them (SIMULATED: not this build's bytes).\n"

    def test_the_relocated_team_copy_answers_plain_status_and_starts(self):
        from baton_v12 import provider_policy
        from tests.tools.test_cancel_retained_proposal import ProviderSignalConclusion
        from tools import installed_worker, stage_execution
        # SIMULATED, the earlier build on both sides: the host's and its image's (the fake worker's own module).
        with mock.patch.object(provider_policy, "worker_instructions", lambda: self.EARLIER), \
                mock.patch("provider_policy.worker_instructions", lambda: self.EARLIER):
            case = test_instance_export.OwnerStartExport("test_a_credential_slot_is_never_carried_and_refuses_nothing")
            case.setUp()
            self.addCleanup(case.doCleanups)
            root = tempfile.mkdtemp(prefix="v12-import-team-")
            self.addCleanup(shutil.rmtree, root, ignore_errors=True)
            instance_dump_fixture.installed(case, root, carried=False)
            original = _status_json(case.selector, fixture_runtime=True)
            released = instance_dump_fixture.released_export(case.selector, os.path.join(root, "dump"),
                                                             os.path.join(root, "dump-12.14.13"))
        destination = case.destination
        documents = {name: json.loads(instance_dump.Dump.open(released).read_document(name))
                     for name in ("deployment.json", "install-inputs.json")}
        self.assertTrue(installed_worker.provider_workers(documents["deployment.json"]))
        # The cause: this build refuses the deployment as that build wrote it (its adapters are that build's).
        with self.assertRaises(Exception) as refused:
            stage_execution.held_configuration(instance_paths.loaded(documents["deployment.json"], destination), host=False)
        self.assertIn("adapter is not this build's selected realization", str(refused.exception))
        # Review r4 K: ONE pass rewrites a document both ways -- as 12.14.13 wrote it, its places absolute AND its
        # adapters that build's: decoded once, both changed, serialized once; a document neither changes passes as is.
        from tools import worker_image_upgrade
        from tools.convert_steps import control_21
        version = instance_dump.Dump.open(released).parts["deployment.json"]["version"]
        absolute = instance_paths.loaded(documents["deployment.json"], destination)
        self.assertNotEqual(instance_paths.stored(absolute, destination), absolute)
        data, said = control_21.configuration(json.dumps(absolute).encode(), version, {"destination": destination})
        expected = instance_paths.stored(worker_image_upgrade.recomposed(absolute), destination)
        self.assertEqual((data, said), ((json.dumps(expected, indent=2, sort_keys=True) + "\n").encode(), version))
        self.assertNotEqual(worker_image_upgrade.recomposed(documents["deployment.json"]), documents["deployment.json"])
        current = json.dumps(expected).encode()                    # near miss: relative and this build's already
        self.assertEqual(control_21.configuration(current, version, {"destination": destination}), (current, version))
        converted = os.path.join(root, "converted")
        for argv in (("instance", "convert", "--input", released, "--output", converted), ("instance", "check-dump", converted)):
            code, out, err = _cli(*argv)
            self.assertEqual(code, 0, (argv, out, err))
        for name, before in documents.items():
            after = json.loads(instance_dump.Dump.open(converted).read_document(name))
            # Only the provider adapters changed (their digests with them): image, profile and manifest, and so the pool
            # and its generation, are the same.
            self.assertEqual(after.get("pool_generation"), before.get("pool_generation"), name)
            if "workers" not in before:                    # install inputs that configure no worker: unchanged
                self.assertEqual(after, before, name)
                continue
            for old, new in zip(installed_worker.provider_workers(before), installed_worker.provider_workers(after)):
                self.assertNotEqual(new["deployment"]["adapter_digest"], old["deployment"]["adapter_digest"])
                self.assertEqual(new["deployment"]["provider_contract"]["adapter"],
                                 provider_policy.adapter(old["deployment"]["provider_contract"]["selection"],
                                                         network=old["deployment"]["network"],
                                                         **provider_policy.adapter_options(old["deployment"]["provider_contract"]["adapter"])))
                changed = sorted(key for key in {*new["deployment"], *old["deployment"]}
                                 if new["deployment"].get(key) != old["deployment"].get(key))
                self.assertEqual(changed, ["adapter_digest", "provider_contract"], [
                    (key, old["deployment"].get(key), new["deployment"].get(key)) for key in changed
                    if key not in ("adapter_digest", "provider_contract")])
                self.assertEqual(new["deployment"]["provider_contract"]["runtime_profile"],
                                 old["deployment"]["provider_contract"]["runtime_profile"])
        stage_execution.held_configuration(instance_paths.loaded(json.loads(instance_dump.Dump.open(converted).read_document(
            "deployment.json")), destination), host=False)
        aside = destination + instance_import.ASIDE
        os.rename(destination, aside)
        self.addCleanup(instance_import._remove, aside)
        elsewhere = os.path.join(root, "elsewhere", "team-project", "instance")
        self.addCleanup(lambda: os.path.lexists(elsewhere) and instance_import._remove(os.path.dirname(elsewhere)))
        code, out, err = _imported(converted, instance.layout(aside)["distro"], "--destination", elsewhere)
        self.assertEqual(code, 0, out + err)
        selector = instance.layout(elsewhere)["instance"]
        said = _status_json(selector, plain=True)
        self.assertTrue(said.strip())
        self.assertNotIn(destination + os.sep, said)
        self.assertNotIn("adapter", said)
        found = _status_json(selector)
        self.maxDiff = None
        self.assertEqual(_logical(found, elsewhere), _logical(original, destination))
        held = instance.read(selector)
        started = ProviderSignalConclusion.started(self, case.case, held, json.loads(Path(held["deployment"]).read_text()))
        self.assertEqual(started.count("settled    carried attempt " + case.retry + " of Run job-a"), 1, started)
        found = _status_json(selector)
        self.assertEqual(runtime_upgrade.unresolved(found), [])
        self.assertEqual(found["admission_control"]["safety"]["blockers"], [])


class Drift034Import(unittest.TestCase):
    """0EB's shape moved by import (`CancelledCorrectionRoundAfterAnOlderRuntime.drift_034`: a captured Job whose
    cancelled Run's correction round never prepared and holds a pending settlement hold, as an older runtime left
    it; its workspace storage under the instance, `installed_storage`), exported, converted, checked and imported at
    its own destination; the new runtime's first start settles the carried
    round, then the installed `job revise` and `job replace-run` succeed on the imported instance. SIMULATED as in
    that suite: the provider and engine (the fixture's, `composing`), and the manager process (`started`)."""

    def moved(self):
        """THE MOVE of 0EB's shape, once per test: prepare-stop, exported as release 12.14.13 wrote it, converted,
        checked, the old instance moved aside and the dump imported at its own destination with the runtime it had.
        Answers (the drift suite, its case, the first Run, the carried correction attempt, the destination, the imported
        selector document, the workspace storage's inode before the move)."""
        from tests.job_manager.test_run_replacement_dispatch import CancelledCorrectionRoundAfterAnOlderRuntime
        drift = CancelledCorrectionRoundAfterAnOlderRuntime(
            "test_a_deploy_carries_it_the_first_start_settles_it_then_revise_and_replace_run_succeed")
        self.addCleanup(drift.doCleanups)
        case, held, first, correction = drift.drift_034(placed=installed_storage)
        code, out, err = case.router(["instance", "prepare-stop", "--request-id", "stop", "--reason", "move",
                                      "--instance", case.selector])
        self.assertEqual(code, 0, err)
        document = instance.read(case.selector)
        destination = document["destination"]
        root = tempfile.mkdtemp(prefix="v12-import-drift-")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        dump = os.path.join(root, "dump")
        # As release 12.14.13 wrote it (Job 0GB), so the move crosses the registered step.
        released = instance_dump_fixture.released_export(case.selector, dump, os.path.join(root, "dump-12.14.13"))
        converted = os.path.join(root, "converted")
        self.assertEqual(_cli("instance", "convert", "--input", released, "--output", converted)[0], 0)
        self.assertEqual(_cli("instance", "check-dump", converted)[0], 0)
        storage = os.path.join(destination, "state", "workspaces")
        before = os.stat(storage).st_ino
        aside = destination + instance_import.ASIDE
        os.rename(destination, aside)
        self.addCleanup(instance_import._remove, aside)
        self.addCleanup(lambda: os.path.lexists(destination) and instance_import._remove(destination))
        code, out, err = _imported(converted, instance.layout(aside)["distro"])
        self.assertEqual(code, 0, out + err)
        self.assertIn("carried    attempt " + correction, out)
        return drift, case, first, correction, destination, instance.read(case.selector), before

    def test_the_first_start_settles_the_carried_round_then_revise_and_replace_run_succeed(self):
        from baton_v12.authority import Authority
        from baton_v12.job_manager import scheduler
        from tests.job_manager.test_run_replacement_dispatch import ReplaceRunCommand
        from tests.tools.test_cancel_retained_proposal import ProviderSignalConclusion
        from tools import job_status
        drift, case, first, correction, destination, imported, before = self.moved()
        # The workspace storage moved with the instance: recreated under it, another object than the old one.
        storage = os.path.join(destination, "state", "workspaces")
        self.assertTrue(os.listdir(storage))
        self.assertNotEqual(os.stat(storage).st_ino, before)
        configuration = json.loads(Path(imported["deployment"]).read_text())
        with drift.composing(case):
            said = ProviderSignalConclusion.started(self, case, imported, configuration)
        self.assertEqual(said.count("settled    carried attempt " + correction), 1, said)
        from baton_v12.job_manager import JobStore
        with JobStore.open_readonly(imported["job_store"], authority_uuid=imported["authority_uuid"], incarnation="probe",
                                    clock=lambda: fixtures.NOW) as jobs:
            self.assertFalse(scheduler.settlement_pending(jobs, correction))
            self.assertEqual(scheduler.allocation_of(jobs, correction)["allocation_state"], "released")
        self.assertEqual(job_status.read(instance.settings(imported))["admission_control"]["safety"]["blockers"], [])
        code, out, err = case.router(["instance", "resume-execution", "--request-id", "resume", "--epoch", "1",
                                      "--instance", case.selector])
        self.assertEqual(code, 0, err)
        self.assertEqual(ReplaceRunCommand.revise(self, case, "Revised after the move")["revision"], 2)
        answer = ReplaceRunCommand.command(self, case, reason="Run the revised objective")
        self.assertEqual(answer["predecessor"], case.job)
        with Authority.open_readonly(instance.layout(destination)["authority_store"]) as authority:
            self.assertEqual(authority.job_runs(first["work_id"])["selected_job_id"], answer["run_id"])


    def test_the_first_start_re_derives_a_pool_generation_one_behind_and_its_manager_activates_it(self):
        """Job 0JL (owner ruling 2026-12-29, option (c), release blocker 3 of 0JE; review r3 C-c): the import is a pure
        carry of an instance whose configured pool generation is the active one, and this runtime's model catalog
        freezes another pool document, so it mints the next (`pool.lags`, read by `pool check`; SIMULATED: the newer
        runtime's catalog, as a catalog overlay starting Jobs at tier 2, in place before the first start, which every
        generation freezes, `model_catalog.frozen`). Its first `instance start` (the real start,
        `ProviderSignalConclusion.started`) re-derives it -- recorded, one line -- and its manager composes where
        production does, BEFORE its acknowledgement: the deployment read by the factory's reader
        (`stage_execution._configuration`) and composed as the serving composition (`stopped_settlement._composed`
        with this suite's engine and credential seams, `composing`), which activates the pool. Generation N+1 is the
        active one when the manager acknowledges; the test activates nothing itself."""
        from baton_v12.job_manager import JobStore, model_catalog, scheduler
        from tests.tools.test_cancel_retained_proposal import ProviderSignalConclusion
        from tools import pool, stage_execution, stopped_settlement
        drift, case, _first, _correction, destination, imported, _before = self.moved()
        configured = pool.read_configuration(imported["deployment"])["pool_generation"]
        with JobStore.open_readonly(imported["job_store"], authority_uuid=imported["authority_uuid"], incarnation="probe",
                                    clock=lambda: fixtures.NOW) as jobs:
            self.assertEqual(scheduler.active_generation(jobs)["generation"], configured)
            self.assertEqual(scheduler.active_pool_document(jobs)["catalog"]["start_tier"], 1)
        self.assertIsNone(pool.stale_generation(imported["deployment"]))
        overlay = Path(model_catalog.overlay_path(destination))
        overlay.parent.mkdir(parents=True, exist_ok=True)
        overlay.write_text(json.dumps({"schema": model_catalog.SCHEMA, "models": [], "start_tier": 2}))
        self.assertIn("so the next start re-derives it", pool.stale_generation(imported["deployment"]))
        seen = {}

        def compose(store, control):
            with mock.patch.dict(os.environ, instance.settings(imported)):
                configuration = stage_execution._configuration()
            composed = stopped_settlement._composed(configuration, store, control)
            try:
                seen["at acknowledgement"] = scheduler.active_generation(store)["generation"]
            finally:
                composed.close()
        with drift.composing(case):
            said = ProviderSignalConclusion.started(self, case, imported, json.loads(Path(imported["deployment"]).read_text()),
                                                    compose=compose)
        self.assertEqual(said.count("pool      generation %d -> %d: re-derived for this runtime and model catalog; this "
                                    "start activates it" % (configured, configured + 1)), 1, said)
        self.assertEqual(pool.read_configuration(imported["deployment"])["pool_generation"], configured + 1)
        self.assertEqual(seen, {"at acknowledgement": configured + 1})
        with JobStore.open_readonly(imported["job_store"], authority_uuid=imported["authority_uuid"], incarnation="probe",
                                    clock=lambda: fixtures.NOW) as jobs:
            self.assertEqual(scheduler.active_pool_document(jobs)["catalog"]["start_tier"], 2)

class _Killed(BaseException):
    """SIMULATED: the worker process is killed (no unwinding into the exchange)."""


def _force_stop_engine(engine):
    """The fixture's fake engine at the engine port's run capability, answering the force stop's vectors as Docker does
    (`oci.state_vector`'s `{{.ID}} {{.State}}` listing, `oci.logs_vector`); every other vector, removal included, is
    the fixture's own."""
    def run(argv, *, seconds=None):
        if argv[1] == "ps" and argv[-1] == "{{.ID}} {{.State}}":
            answer = engine(argv, seconds=seconds)
            rows = [json.loads(line) for line in answer["stdout"].splitlines() if line.strip()]
            return dict(answer, stdout="".join(row["ID"] + " running\n" for row in rows))
        if argv[1] == "logs":
            return {"status": 0, "stdout": "the worker's last line\n", "stderr": ""}
        return engine(argv, seconds=seconds)
    return run


def _moved(test, selector, root):
    """Job 0FE: the stopped instance at SELECTOR moved with the installed commands -- `instance export` into ROOT,
    `instance check-dump`, the old instance moved aside, `instance import` at the same destination -- and the round
    trip checked from outside: the imported instance exports byte for byte as the dump. Its selector record."""
    destination = os.path.dirname(selector)
    dump = os.path.join(root, "dump")
    for argv in (("instance", "export", "--instance", selector, "--output", dump), ("instance", "check-dump", dump)):
        code, out, err = _cli(*argv)
        test.assertEqual(code, 0, (argv, out, err))
        test.moved_said = test.__dict__.get("moved_said", "") + out
    instance_dump_fixture.import_in_place(test, destination, dump)
    manifest = instance_export.export(selector, os.path.join(root, "again"), stream=io.StringIO())
    test.assertEqual(instance_import.differences(instance_dump.Dump.open(dump).manifest, manifest), [])
    test.assertEqual(manifest["digest"], instance_dump.Dump.open(dump).manifest["digest"])
    return instance.read(selector)


def _decision_exit(test, case, printed, label):
    """(exit status, output) of the exit labelled LABEL that the installed `job decisions` PRINTED, run as printed on
    CASE's instance (`_as_printed`: its executable and instance checked): its `<instance>` fill the instance, every
    other fill a fresh id."""
    from baton_v12 import command_line
    from tests.tools.test_cancel_retained_proposal import _as_printed
    [found] = [one["exit"] for one in json.loads(printed)["actions"] if (one.get("exit") or {}).get("label") == label]
    test.assertIn("<instance>", found["fill"])
    return _as_printed(case, found["command"], executable=command_line.executable(),
                       fills={"<instance>": case.places["instance"]})


class ForceStoppedImport(unittest.TestCase):
    """Job 0FE (DEP-3a first rule, *Import is clean*; 0EI slice 7b): THE FORCE-STOP ROUND TRIP. The owner-start
    instance (`test_cancel_retained_proposal._signal_ended_claude`: real owners, the Claude agent through the real
    exchange; SIMULATED: the provider process and the engine) completes its implementation and runs its review; the
    review's worker is killed right after its provider turn is recorded in its session ledger (SIMULATED, `_Killed`),
    so the review attempt is RUNNING with a provider session. Then, with the installed commands: `instance stop --force` (the fake engine at the engine
    port: the container's logs saved, the container removed, the attempt recorded interrupted), `instance export`,
    `instance check-dump`, the old instance moved aside, `instance import` at the same destination, `instance start`
    (`ProviderSignalConclusion.started`). Nothing refuses because of Baton state; status and `job decisions` offer the
    interrupted attempt's three exits; the imported instance exports byte for byte as the dump. No Docker, no
    provider, nothing live."""

    FORCED = True                       # `instance stop --force` before the export
    CAUSE = ("operator force stop", "host reboot", "force-1")

    def interrupted(self, before=None, compose=None):
        """The force-stopped (FORCED), exported, checked, imported and started instance: (case, attempt, held, root).
        Job 0JR: BEFORE(held, case), when given, runs on the imported instance before its start, and COMPOSE is the
        start's composition (`ProviderSignalConclusion.started`)."""
        from baton_v12.worker_manager import attempts
        from tests.tools import test_cancel_retained_proposal as owner_start
        from tests.tools.test_cancel_retained_proposal import ProviderSignalConclusion, _installed
        from tools import job_manager
        import claude_agent
        case, _implementation = owner_start._signal_ended_claude(self, returncode=0, installed=True,
                                                                 reported=["fixture-reported", "fixture-additional"])
        # The review runs; its provider's terminal names the session whose transcript it wrote into the review's HOME
        # (`CLAUDE_REAL`). A review writes no line, so it resumes like any stage (design K, owner ruling 2026-12-24).
        case.terminal_changes = {"session_id": owner_start.CLAUDE_REAL}
        case.drive(case.job, case.ops, "review", "waiting")
        attempt = case.only_attempt(case.ops, "review")
        honest = claude_agent.ClaudeAgent._session_event

        def cut(agent, event, **value):
            honest(agent, event, **value)
            if event == "invocation" and value.get("kind") == "turn" and value.get("completed"):
                raise _Killed("SIMULATED: the worker is killed after its provider turn, before it reported")
        with mock.patch.object(claude_agent.ClaudeAgent, "_session_event", cut), self.assertRaises(_Killed):
            case.turn(case.control, "review", attempt, case.mounted(case.ops, "review", attempt))
        case.ops.close()
        runtime_id = attempts.attempt_runtime_of(case.control, attempt)["runtime_id"]
        if self.FORCED:
            with mock.patch.object(job_manager, "_engine_runner", _force_stop_engine(case.engine)):
                code, out = _installed(case, "instance", "stop", "--force", "--reason", "host reboot", "--request-id", "force-1")
            self.assertEqual(code, 0, out)
        root = tempfile.mkdtemp(prefix="v12-import-force-")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        destination, selector = case.places["destination"], case.places["instance"]
        instance_dump_fixture.installed(type("Case", (), {"destination": destination, "selector": selector}), root,
                                        carried=False)
        held = _moved(self, selector, root)
        if not self.FORCED:
            # The export carried the attempt as its records show it, running, and named it.
            self.assertIn("carried    attempt " + attempt + " (runtime running): " + instance_export.CARRIED_RUNNING,
                          self.moved_said)
            # SIMULATED: the destination's host has no container of it (a copy moved to another engine).
            case.engine(["docker", "rm", "--force", runtime_id])
        if before is not None:
            before(held, case)
        configuration = json.loads(Path(held["deployment"]).read_text())
        self.started_said = ProviderSignalConclusion.started(self, case, held, configuration,
                                                             engine_run=_force_stop_engine(case.engine), compose=compose)
        return case, attempt, held, root

    def decisions(self, case, held):
        """The owner's acts due, as status (`decision_actions`) and the installed `job decisions` print them."""
        from tests.tools.test_cancel_retained_proposal import _installed
        from tools import job_observation, job_status
        found = job_status.read(instance.settings(held))
        job = found["jobs"][0]
        actions = job_observation.decision_actions(job, job_observation.job_view(found, job)["phases"])
        code, printed = _installed(case, "job", "decisions", job["stages"][0]["work_id"])
        self.assertEqual(code, 0, printed)
        return actions, printed

    def test_a_force_stopped_running_attempt_moves_and_offers_resume_replace_and_cancel(self):
        from baton_v12.worker_manager import interruption
        from tests.tools.test_cancel_retained_proposal import _installed, _printed
        from baton_v12.worker_manager import ControlStore
        case, attempt, held, _root = self.interrupted()
        with ControlStore.open_readonly(held["control_store"], incarnation="probe", clock=lambda: fixtures.NOW) as control:
            record = interruption.of(control, attempt)
        self.assertEqual((record["cause"], record.get("reason"), record.get("request_id")), self.CAUSE)
        actions, printed = self.decisions(case, held)
        # Replace follows the cancel: replace-run needs an ended Run (`ForceStoppedSelectedRun` runs the pair).
        self.assertEqual([one["command"].split()[1:3] for one in actions],
                         [["run", "start-phase"], ["job", "cancel"], ["job", "replace-run"]], actions)
        self.assertTrue(actions[0]["reason"].startswith("interrupted by " + ": ".join(filter(None, self.CAUSE[:2]))),
                        actions[0])
        self.assertEqual([one["exit"]["label"] for one in json.loads(printed)["actions"]], ["Resume", "Cancel", "Replace"])


    def served(self, case):
        """The imported instance served by the fixture's composition again: its stores and composition reopened over
        the imported instance's (SIMULATED: the serving manager's own composition)."""
        case.job, case.control = case.stores("imported")
        case.reconnect()

    def test_resume_continues_the_interrupted_attempts_provider_session(self):
        """The Resume exit (`run start-phase`, run as status prints it) on the imported instance: after the
        stop epoch is resumed, the next attempt runs and resumes THE SAME provider session the interrupted attempt's
        turn recorded (`session_continuity`: decision `resume`, from the interrupted attempt)."""
        from baton_v12.job_manager import sweep
        from baton_v12.worker_manager import attempts, session_continuity
        case, attempt, held, _root = self.interrupted()
        _actions, printed = self.decisions(case, held)
        # The serving manager observes the removed container (Docker's own absence sentence), so the attempt's runtime
        # ends; once its workspace token's lifetime has passed, the manager's reclaim pass settles it; the Resume exit
        # then starts the phase again.
        self.started(case, attempt)
        self.assertEqual(attempts.attempt_runtime_of(case.control, attempt)["execution_runtime"], "destroyed")
        code, out = _decision_exit(self, case, printed, "Resume")
        self.assertEqual(code, 0, out)
        case.reconnect()
        case.drive(case.job, case.ops, "review", "waiting")
        successor = case.only_attempt(case.ops, "review")
        self.assertNotEqual(successor, attempt)
        settled = session_continuity.settled_of(case.control, attempt)
        self.assertIsNotNone(settled["session_id"], settled)
        decision = session_continuity.decision_of(case.control, successor)
        self.assertEqual((decision["mode"], decision["session_id"], decision["from_attempt"]),
                         ("resume", settled["session_id"], attempt), decision)
        # The successor's turn runs through the fake provider (SIMULATED: the provider process), in place in the
        # interrupted attempt's carried provider home: it RESUMES that session, which its settlement records.
        report = {"schema": "baton.review-uncertainty/1", "findings": "One criterion cannot be verified inside the Run."}
        self.assertEqual(case.turn(case.control, "review", successor, case.mounted(case.ops, "review", successor),
                                   edits={"review-report.json": json.dumps(report)}), 0)
        for _ in range(8):
            if session_continuity.settled_of(case.control, successor) is not None:
                break
            sweep(case.job, case.ops, now=fixtures.NOW)
        resumed = session_continuity.settled_of(case.control, successor)
        self.assertEqual((resumed["outcome"], resumed["session_id"], resumed["phase"]),
                         ("resumed", settled["session_id"], "review"), resumed)


    def started(self, case, attempt):
        """The imported instance started: its stop epoch (FORCED) resumed, the serving manager reconnected, and the interrupted
        attempt's runtime settled by the manager's reclaim pass once its token lifetime has passed."""
        from tests.tools import test_owner_phase_start as owner_phase_start
        from tests.tools.test_cancel_retained_proposal import _installed
        if self.FORCED:                 # the force stop's epoch; a copied instance never had one open
            resumed = _installed(case, "instance", "resume-execution", "--request-id", str(uuid.uuid4()), "--epoch", "1")
            self.assertEqual(resumed[0], 0, resumed)
        self.served(case)
        owner_phase_start.reclaimed_after_expiry(self, case, attempt)

    def test_cancel_ends_the_run_and_leaves_only_its_replacement_due(self):
        """The Cancel exit (`job cancel`, as `job decisions` prints it) on the started imported instance: the Run's
        cancellation completes (the interrupted attempt's runtime ended and settled); the interrupted attempt's
        Resume/Replace/Cancel are gone and the one act due is a cancelled Run's own: replace it."""
        from baton_v12.job_manager import cancellation, sweep
        case, attempt, held, _root = self.interrupted()
        _actions, printed = self.decisions(case, held)
        self.started(case, attempt)
        code, out = _decision_exit(self, case, printed, "Cancel")
        self.assertEqual(code, 0, out)
        case.reconnect()
        for _ in range(3):
            sweep(case.job, case.ops, now=fixtures.NOW)
        report = cancellation.report(case.job, case.JOB_ID, now="2099-01-01T00:00:00.000Z",
            observed_of=lambda entry: cancellation.observed_from(case.control, entry["attempt"]["attempt_id"]))
        self.assertEqual(report["shutdown"], "complete", report)
        due = self.decisions(case, held)[0]
        self.assertEqual([(one["phase"], one["exit"]["label"]) for one in due], [("job-a/review", "replace")], due)
        self.assertTrue(due[0]["reason"].endswith("; the Run is cancelled; replace the Run"), due)


class CopiedRunningImport(ForceStoppedImport):
    """Job 0FE (DEP-3b step 3, the first adopting release: the read-only copy IS the stop): THE SAME ROUND TRIP WITH
    NO FORCE STOP. The review attempt, its records showing it running, is exported as recorded (named, never
    refused), checked, imported and started; the destination's engine has no container of it (SIMULATED), so the
    first start records it interrupted (`force_stop.first_start`, `ABSENT_AT_START`) and it offers the same three
    exits: Resume continues the same provider session, Cancel ends the Run and leaves its replacement due."""
    FORCED = False
    CAUSE = ("runtime absent at first start", None, None)

    def test_the_imported_first_start_re_derives_the_pool_redelivers_every_stale_layout_and_serves(self):
        """Job 0JR (copilot ruling 2026-12-29, C-f; review r1 9, r2 9): THE COMBINED ACCEPTANCE, through the real first
        start and its serving composition. The moved instance's three workers each select the verifier layout from
        their OWN launch home, each holding the document an older runtime delivered (SIMULATED: the selection and the
        homes set in its deployment, a layout composed for another adapter digest), its configured pool generation is
        one behind this runtime's catalog (SIMULATED as in 0JL: a catalog overlay), and its review attempt is recorded
        running with no container on this engine. `instance start` re-derives the pool generation (one line), then
        composes (`stage_execution.operations_from` over the deployment its reader reads, the fixture's engine at the
        port) BEFORE acknowledging: Docker shows no container bound, so every stale layout is re-delivered for this
        runtime, one line each; the composition activates generation N+1; the first start records the attempt
        interrupted, and the start serves. A second composition with the layouts current asks nothing and writes
        nothing."""
        from baton_v12.job_manager import model_catalog, scheduler
        from baton_v12.worker_manager import source_boundary
        from tools import pool, single_worker, stage_execution
        stale, places, generations = {}, {}, {}

        def before(held, case):
            document = pool.read_configuration(held["deployment"])
            for one in document["workers"]:
                one["deployment"]["verifier_layout"] = source_boundary.image_layout_marker()
                one["deployment"]["launch_home"] = os.path.join("state", "launch", one["worker_id"])
            Path(held["deployment"]).write_text(json.dumps(document))
            overlay = Path(model_catalog.overlay_path(held["destination"]))
            overlay.parent.mkdir(parents=True, exist_ok=True)
            overlay.write_text(json.dumps({"schema": model_catalog.SCHEMA, "models": [], "start_tier": 2}))
            self.assertIn("so the next start re-derives it", pool.stale_generation(held["deployment"]))
            generations["configured"] = pool.read_configuration(held["deployment"])["pool_generation"]
            with mock.patch.dict(os.environ, instance.settings(held)):
                configuration = stage_execution._configuration()
            from baton_v12.worker_manager import ControlStore
            with ControlStore.open(held["control_store"], incarnation="older-runtime", clock=lambda: fixtures.NOW) as control:
                group = single_worker.configured_workspace_group(control)
                for one in stage_execution.held_configuration(configuration)["workers"]:
                    given = one["deployment"]
                    os.makedirs(given["launch_home"], 0o700, exist_ok=True)
                    older = single_worker.layout_delivery(dict(given, adapter_digest="sha256:" + "e" * 64), group)
                    places[one["worker_id"]], stale[one["worker_id"]] = older.place, Path(older.place).read_bytes()

        def composing(case):
            def compose(store, control):
                with mock.patch.dict(os.environ, instance.settings(held_of[0])):
                    configuration = stage_execution._configuration()
                composed = stage_execution.operations_from(
                    configuration, store, control, lifetime_policy=stage_execution.native_lifetime_policy(configuration),
                    engine_run=_force_stop_engine(case.engine), credential_provider=lambda provider, reference: "a-secret",
                    clock=lambda: fixtures.NOW)
                try:
                    generations.setdefault("at acknowledgement", scheduler.active_generation(store)["generation"])
                finally:
                    composed.close()

            def into_log(store, control):
                # The manager's stderr IS its log (`job_manager serve`), which `instance start` repeats from.
                from tools import stack
                if not self.__dict__.get("logging", True):
                    return compose(store, control)
                with open(stack.log_path(Path(held_of[0]["state"]), stack.MANAGER), "a") as log, \
                        contextlib.redirect_stderr(log):
                    compose(store, control)
            return into_log
        held_of = []

        def remembered(held, case):
            held_of.append(held)
            before(held, case)
            self._compose = composing(case)
        case, _attempt, held, _root = self.interrupted(before=remembered, compose=lambda store, control: self._compose(store, control))
        said = self.started_said
        configured = generations["configured"]
        self.assertEqual(len(set(places.values())), 3, places)          # three workers, three launch homes
        self.assertEqual(said.count("pool      generation %d -> %d: re-derived for this runtime and model catalog; this "
                                    "start activates it" % (configured, configured + 1)), 1, said)
        self.assertEqual(generations["at acknowledgement"], configured + 1)
        for worker, place in places.items():
            self.assertNotEqual(Path(place).read_bytes(), stale[worker], worker)
            self.assertNotEqual(json.loads(Path(place).read_bytes())["adapter_digest"], "sha256:" + "e" * 64, worker)
        self.assertEqual(said.count("re-delivered for this runtime"), 3, said)
        self.assertLess(said.index("pool      generation"), said.index("re-delivered for this runtime"))
        self.assertLess(said.index("re-delivered for this runtime"), said.index("interrupted attempt " + _attempt))
        self.assertIn("this start submitted no Job", said)
        before_bytes = {worker: Path(place).read_bytes() for worker, place in places.items()}
        from baton_v12.job_manager import JobStore
        from baton_v12.worker_manager import ControlStore
        with JobStore.open(held["job_store"], authority_uuid=held["authority_uuid"], incarnation="again",
                           clock=lambda: fixtures.NOW) as store, \
                ControlStore.open(held["control_store"], incarnation="again", clock=lambda: fixtures.NOW) as control:
            import io
            again = io.StringIO()
            self.logging = False
            with contextlib.redirect_stderr(again):
                self._compose(store, control)
        self.assertEqual(again.getvalue().count("verifier layout of "), 0, again.getvalue())
        self.assertEqual({worker: Path(place).read_bytes() for worker, place in places.items()}, before_bytes)


class ForceStoppedSelectedRun(unittest.TestCase):
    """Job 0FE (review r1 9): THE FORCE-STOP ROUND TRIP OF AN AUTHORITY-SELECTED RUN, then its replacement. The
    installed instance of `test_parked_work_nomination.JoinedNomination` (a bootstrap-installed layout; a captured
    Work scheduled with `start-work`, so the Authority selects its Run; real owners, SIMULATED: the engine and the
    scripted worker) has its implementation attempt RUNNING; `instance stop --force` (the fake engine at the engine
    port), the move (`_moved`), `instance start` (`ProviderSignalConclusion.started`) and the stop epoch resumed; the
    serving manager settles the interrupted attempt's runtime. Then, as `job decisions` prints them, Cancel and, once
    the Run has ended, Replace: a new Run is admitted, selected by the Authority, launched and acting."""

    def test_cancel_then_replace_selects_and_runs_a_new_run(self):
        from types import SimpleNamespace
        from baton_v12.job_manager import JobStore, cancellation
        from baton_v12.worker_manager import ControlStore, interruption
        from tests.job_manager.test_run_replacement_dispatch import ReplaceRunCommand
        from tests.tools import test_owner_phase_start as owner_phase_start
        from tests.tools.test_cancel_retained_proposal import ProviderSignalConclusion, _installed
        from tests.tools.test_parked_work_nomination import JoinedNomination
        from tools import job_manager
        case = JoinedNomination("runTest")
        self.addCleanup(case.doCleanups)
        case.setUp()
        held = case.deployment()
        case.capture_pair()
        first = case.start()
        case.adopted(held)
        attempt = case.driven(held, case.job)["attempt_id"]
        for one in (held["composed"], held["jobs"], held["control"]):
            one.close()
        with mock.patch.object(job_manager, "_engine_runner", _force_stop_engine(case.engine)):
            code, out, err = _cli("instance", "stop", "--force", "--reason", "host reboot", "--request-id", "force-1",
                                  "--instance", case.selector)
        self.assertEqual(code, 0, out + err)
        imported = _moved(self, case.selector, case.root)
        ProviderSignalConclusion.started(self, None, imported, json.loads(Path(imported["deployment"]).read_text()))
        shim = SimpleNamespace(places=instance.layout(os.path.dirname(case.selector)))
        self.assertEqual(_installed(shim, "instance", "resume-execution", "--request-id", str(uuid.uuid4()),
                                    "--epoch", "1")[0], 0)
        # The serving manager's composition over the imported stores (SIMULATED: the manager process).
        served = {"jobs": JobStore.open(imported["job_store"], authority_uuid=imported["authority_uuid"],
                                        incarnation="serving-2", clock=lambda: fixtures.NOW),
                  "control": ControlStore.open(imported["control_store"], incarnation="manager-2", clock=lambda: fixtures.NOW),
                  "composed": None, "configured": None}
        self.addCleanup(served["control"].close)
        self.addCleanup(served["jobs"].close)
        case.adopted(served)
        self.addCleanup(lambda: served["composed"].close())
        self.assertEqual(interruption.of(served["control"], attempt)["cause"], interruption.FORCE_STOP)
        case.ticked(served, rounds=3)
        owner_phase_start.reclaimed_after_expiry(self, SimpleNamespace(engine=case.engine, control=served["control"],
                                                                       job=served["jobs"], ops=served["composed"]), attempt)
        code, printed = _installed(shim, "job", "decisions", first["work_id"])
        self.assertEqual(code, 0, printed)
        self.assertEqual([one["exit"]["label"] for one in json.loads(printed)["actions"] if one.get("exit")],
                         ["Resume", "Cancel", "Replace"])
        code, out = _decision_exit(self, shim, printed, "Cancel")
        self.assertEqual(code, 0, out)
        case.ticked(served, rounds=3)
        report = cancellation.report(served["jobs"], case.job, now="2099-01-01T00:00:00.000Z",
            observed_of=lambda entry: cancellation.observed_from(served["control"], entry["attempt"]["attempt_id"]))
        self.assertEqual(report["shutdown"], "complete", report["targets"])
        code, out = _decision_exit(self, shim, printed, "Replace")
        self.assertEqual(code, 0, out)
        answer = json.loads(out)
        ReplaceRunCommand.launched(self, case, served, first, answer, attempt)
        self.assertEqual(served["composed"].authority.job_runs(first["work_id"])["selected_job_id"], answer["run_id"])


class LogicalIdentity(unittest.TestCase):
    """R8: the part that carries the selector's logical members, read by the selector's own rule; near misses."""

    def test_its_members_are_held_to_the_selectors_rule(self):
        document = json.loads(instance.logical_identity({"authority_uuid": "0" * 8, "channel": "dev", "team": "ours",
                                                         "destination": "/somewhere", "runtime": {}}))
        self.assertEqual(document, {"schema": instance.IDENTITY_SCHEMA, "authority_uuid": "0" * 8, "channel": "dev",
                                    "team": "ours"})
        self.assertIsNone(instance.malformed_identity(document, "P"))
        # Review r2 concern: a selector from before Job 04A names no channel; its identity names the one `emit` writes.
        self.assertEqual(json.loads(instance.logical_identity({"authority_uuid": "0" * 8}))["channel"],
                         instance.DEFAULT_CHANNEL)
        for change, said in (({"destination": "/x"}, "holds destination"), ({"authority_uuid": ""}, "authority_uuid"),
                             ({"channel": "nightly"}, "channel"), ({"team": "Our Team"}, "team"),
                             ({"schema": instance.SCHEMA}, "this reads")):
            self.assertIn(said, instance.malformed_identity(dict(document, **change), "P"), change)


class MailImport(test_mail_send.MailCase):
    """A mail thread and the team's identity travel (DEP-3a): the really installed `test_mail_send` instance, installed
    with the team name `ours`, its `mail setup` and one `mail send`, moved by export and import at the same destination
    of a host whose team name link is gone; the import makes the link, and the imported instance lists the thread and
    sends as the same team. A team name the import cannot make refuses before anything is written."""

    def installed(self, **members):
        return super().installed(team="ours", **members)

    def test_a_mail_thread_and_the_team_identity_travel_with_the_instance(self):
        from baton_v12.authority.identity import derived
        from baton_v12.mail import parse_envelope
        from tools import mail_command
        self.set_up()
        box = self.other_team()
        request, _said = self.send("--body", "Which version reads the export?")
        envelope = parse_envelope(self.file(box, "new", derived(request, "mail") + ".json"), mail_command._team_name)
        # 0F8: the team's AWAY notice and when it last read its mail travel too, absolute times shown with their ages.
        self.run_mail("away", "--message", "moving to a new box", "--until", "2026-12-24T08:00Z", at="2026-12-23T09:00:00.000Z")
        self.run_mail("show", derived(request, "mail"), at="2026-12-23T09:30:00.000Z")
        document = instance.read(self.selector)
        destination = document["destination"]
        listed = self.run_mail("list")
        self.assertIn("  ours  AWAY: away since 2026-12-23T09:00:00.000Z (1h00m ago), until 2026-12-24T08:00:00.000Z (in "
                      "22h00m): moving to a new box  last read 2026-12-23T09:30:00.000Z (30m00s ago)  mailbox", listed)
        outside = tempfile.mkdtemp(prefix="v12-import-mail-")
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        dump = os.path.join(outside, "dump")
        instance_export.export(self.selector, dump, stream=io.StringIO())
        aside = destination + instance_import.ASIDE
        os.rename(destination, aside)
        self.addCleanup(instance_import._remove, aside)
        # 0F8 (review r1 #3): moved aside before the import, senders still see the notice and the last read: both live
        # in the shared mail root (the mailbox, the registry entry), never read through the instance.
        config = mail_command.configured(aside)
        entry = mail_command.registered(config, "ours")
        self.assertIn("moving to a new box", mail_command.away(config, entry))
        self.assertEqual(mail_command.presence(entry, None), "last read 2026-12-23T09:30:00.000Z")
        from tools import instance_name
        folder, directory = instance_name.beside(destination)
        link = os.path.join(folder, "ours")
        self.assertEqual(os.readlink(link), directory)
        # A name that is no link (a directory somebody made) refuses before any write, with the team's exits.
        os.unlink(link)
        os.mkdir(link)
        said, labels, _found = _refused(self, dump, instance.layout(aside)["distro"])
        self.assertIn("the team name of this instance cannot move here", said)
        self.assertEqual(labels, TEAM_EXITS)
        self.assertFalse(os.path.lexists(destination))
        os.rmdir(link)
        # On a host without the link, the import makes it.
        code, out, err = _imported(dump, instance.layout(aside)["distro"])
        self.assertEqual(code, 0, out + err)
        self.assertEqual(os.readlink(link), directory)
        self.assertIn("team name  " + link + " names this instance", out)
        # Review J15B r1 EDGE: the copy moved aside in the same project directory reaches the team's registry path through
        # the team name, yet owns none of its mail (`mail_command.owner_notice`); the imported instance does.
        self.assertIn("moved aside: the team name of team ours", mail_command.mailbox_state(aside)["unavailable"])
        self.assertNotIn("unavailable", mail_command.mailbox_state(destination))
        # Review J15B r2 EDGE: nor does `mail setup` (`register`, take) register the copy moved aside.
        with self.assertRaisesRegex(mail.MailRefusal, "moved aside: the team name of team ours"):
            mail_command.register(instance.read(instance.layout(aside)["instance"]), mail_command.configured(aside),
                                  clock=lambda: "2026-12-28T12:00:00.000Z", take=True)
        # Review r2 C-b: a move whose rename happened and whose sync failed says so (`instance_name.names_instance`,
        # `job load`'s outcome check), with the command that makes it durable and the team's exits.
        with mock.patch.object(instance_name, "name_instance", side_effect=OSError("SIMULATED: the sync failed")), \
                self.assertRaises(instance_import.ImportRefusal) as raised:
            instance_import._team(destination, "ours", io.StringIO())
        self.assertIn("now names it, but that change may not be durable", str(raised.exception))
        found = exits.exits_of(raised.exception)
        self.assertEqual([one["label"] for one in found], ["Team name"] + TEAM_EXITS)
        self.assertEqual(found[0]["command"], ["sync", "--", folder])
        held = instance.read(self.selector)
        self.assertEqual((held["authority_uuid"], held.get("team")), (document["authority_uuid"], "ours"))
        self.assertEqual(Path(destination, "config", "mail.json").read_bytes(), Path(aside, "config", "mail.json").read_bytes())
        self.assertEqual(self.run_mail("list"), listed)
        _request, said = self.send("--body", "Imported and still the same team.")
        replies = [parse_envelope(self.file(box, "new", name), mail_command._team_name) for name in os.listdir(os.path.join(box, "new"))]
        self.assertEqual({one["from"]["team"] for one in replies}, {envelope["from"]["team"]})
        self.assertEqual(len(replies), 2, said)

    def test_a_named_team_imported_into_a_sibling_project_takes_its_name_and_its_mail(self):
        """Review J15B r1 item 10 (rule B, Job 0EI slice 6): imported into a SIBLING project directory beside its stopped
        source, the team name moves to the imported instance, whose mail reads as the source's did (relocated status
        equality); the stopped source no longer owns the team's mail."""
        from tools import instance_name, mail_command
        self.set_up()
        self.other_team()
        self.send("--body", "Read before the move.")
        destination = instance.read(self.selector)["destination"]
        before = mail_command.mailbox_state(destination)
        self.assertNotIn("unavailable", before)
        outside = tempfile.mkdtemp(prefix="v12-import-sibling-", dir=self.root)
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        dump = os.path.join(outside, "dump")
        instance_export.export(self.selector, dump, stream=io.StringIO())
        folder, directory = instance_name.beside(destination)
        sibling = os.path.join(folder, directory + "-moved", instance_name.HOME)
        self.addCleanup(lambda: os.path.lexists(sibling) and instance_import._remove(os.path.dirname(sibling)))
        code, out, err = _imported(dump, instance.layout(destination)["distro"], "--destination", sibling)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(os.readlink(os.path.join(folder, "ours")), directory + "-moved")
        self.assertEqual(mail_command.mailbox_state(sibling), before)
        self.assertIn("unavailable", mail_command.mailbox_state(destination))

    def test_a_named_team_imported_into_another_instances_root_takes_its_registry_entry(self):
        """Review J15B r2 item 10, copilot rule r4: imported under ANOTHER instances root, the registry entry moves to the
        imported instance only from this dump's exact, stopped source (`mail_command.handover`). While that source serves
        (SIMULATED: its stack reads live) the import refuses that move, changes nothing and names the stop and the `mail
        setup` that make the move; with the source stopped the entry names the imported instance, its mail reads as the
        source's did, its serving registration succeeds and the source no longer owns the mail."""
        from tools import instance_name, mail_command, stack
        self.set_up()
        self.other_team()
        self.send("--body", "Read before the move.")
        destination = instance.read(self.selector)["destination"]
        before = mail_command.mailbox_state(destination)
        config = mail_command.configured(destination)
        entry = mail_command.registered(config, "ours")
        outside = tempfile.mkdtemp(prefix="v12-import-root-", dir=self.root)
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        dump = os.path.join(outside, "dump")
        instance_export.export(self.selector, dump, stream=io.StringIO())
        live = os.path.realpath(instance.layout(destination)["state"])
        real = stack.serving
        with mock.patch.object(stack, "serving", side_effect=lambda root: [("manager", "live")] if os.path.realpath(root) == live else real(root)):
            code, out, err = _imported(dump, instance.layout(destination)["distro"], "--destination",
                                       os.path.join(outside, "first", "moved", instance_name.HOME))
        self.assertEqual(code, 0, out + err)
        self.assertIn("the team's registry entry was not moved: team ours's registry entry stays as it is: its owner "
                      + destination + " is serving", out)
        self.assertIn(" stop", out)
        self.assertIn("mail setup --instance", out)
        self.assertIn("--mailbox " + config["mailbox"], out)
        self.assertEqual(mail_command.registered(config, "ours"), entry)
        elsewhere = os.path.join(outside, "root", "moved", instance_name.HOME)
        code, out, err = _imported(dump, instance.layout(destination)["distro"], "--destination", elsewhere)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(os.readlink(os.path.join(outside, "root", "ours")), "moved")
        moved = instance.read(instance.layout(elsewhere)["instance"])
        config = mail_command.configured(elsewhere)
        self.assertEqual(mail_command.registered(config, "ours")["instance"], mail_command.owning_instance(moved))
        self.assertIn("mail       the registry entry of team ours names this instance", out)
        self.assertEqual(mail_command.mailbox_state(elsewhere), before)
        self.assertEqual(mail_command.register(moved, config, clock=lambda: "2026-12-28T12:00:00.000Z")["instance"],
                         mail_command.owning_instance(moved))
        self.assertIn("unavailable", mail_command.mailbox_state(destination))

    def test_an_older_dump_never_takes_the_entry_from_a_later_move_of_its_instance(self):
        """Copilot rule r4 (review J15B r3 item 10): export A, move the team to sibling B (export again, import beside
        it), then import A's FIRST dump under another root. The entry's owner is B -- the same Authority, another
        installation, not this dump's source -- so the import refuses that move, stopped or serving (SIMULATED), and
        the entry still names B."""
        from tools import instance_name, mail_command, stack
        self.set_up()
        self.other_team()
        self.send("--body", "Read before the moves.")
        destination = instance.read(self.selector)["destination"]
        config = mail_command.configured(destination)
        outside = tempfile.mkdtemp(prefix="v12-import-older-", dir=self.root)
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        first, second = os.path.join(outside, "first"), os.path.join(outside, "second")
        instance_export.export(self.selector, first, stream=io.StringIO())
        instance_export.export(self.selector, second, stream=io.StringIO())
        folder, directory = instance_name.beside(destination)
        sibling = os.path.join(folder, directory + "-b", instance_name.HOME)
        self.addCleanup(lambda: os.path.lexists(sibling) and instance_import._remove(os.path.dirname(sibling)))
        code, out, err = _imported(second, instance.layout(destination)["distro"], "--destination", sibling)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(os.readlink(os.path.join(folder, "ours")), directory + "-b")
        entry = mail_command.registered(config, "ours")
        b_state = os.path.realpath(instance.layout(sibling)["state"])
        real = stack.serving
        for serving in (False, True):
            with self.subTest(serving=serving), mock.patch.object(stack, "serving", side_effect=lambda root: [("manager", "live")]
                                                                  if serving and os.path.realpath(root) == b_state else real(root)):
                elsewhere = os.path.join(outside, "root-" + str(serving), "a-again", instance_name.HOME)
                code, out, err = _imported(first, instance.layout(destination)["distro"], "--destination", elsewhere)
                self.assertEqual(code, 0, out + err)
                self.assertIn("team ours's registry entry stays as it is:", out)
                self.assertIn("not by " + destination + ", which this dump was exported from", out)
                self.assertIn("mail setup --instance", out)
                self.assertEqual(mail_command.registered(config, "ours"), entry)

    def test_a_source_directory_another_authority_took_keeps_its_team_name(self):
        """Review J15B r2 EDGE: the exported source's directory now holds ANOTHER installation (SIMULATED: its installed
        selector names another Authority UUID), so the sibling import does not take the team name from it."""
        from tools import instance_name
        self.set_up()
        destination = instance.read(self.selector)["destination"]
        outside = tempfile.mkdtemp(prefix="v12-import-other-", dir=self.root)
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        dump = os.path.join(outside, "dump")
        instance_export.export(self.selector, dump, stream=io.StringIO())
        folder, directory = instance_name.beside(destination)
        sibling = os.path.join(folder, directory + "-moved", instance_name.HOME)
        self.addCleanup(lambda: os.path.lexists(sibling) and instance_import._remove(os.path.dirname(sibling)))
        real = instance.installed
        other = lambda place: dict(real(place), authority_uuid="f" * 32) if os.path.realpath(place) == os.path.realpath(destination) else real(place)
        with mock.patch.object(instance, "installed", side_effect=other):
            code, out, err = _imported(dump, instance.layout(destination)["distro"], "--destination", sibling)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(os.readlink(os.path.join(folder, "ours")), directory)
        self.assertIn("the team name was not moved", out + err)

    def test_a_12_14_13_dump_without_review_lines_converts_imports_and_exports_again_byte_equal(self):
        """Job 0GB, the store with 0 `review_lines` rows: the dump of release 12.14.13 (control store 20) converts by
        the registered step, passes the check, imports, and a second export equals the converted dump byte for byte."""
        from tools import dump_check, instance_convert
        self.set_up()
        self.run_mail("away", "--message", "upgrading to 14.15")          # 0F8: both mail-root documents travel
        destination = instance.read(self.selector)["destination"]
        outside = tempfile.mkdtemp(prefix="v12-import-20-")
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        dump, converted, again = (os.path.join(outside, name) for name in ("dump", "converted", "again"))
        released = instance_dump_fixture.released_export(self.selector, dump, os.path.join(outside, "dump-12.14.13"))
        part = instance.layout("")["control_store"]
        with contextlib.closing(sqlite3.connect(":memory:")) as connection:
            instance_dump.Dump.open(released).restore_store(part, connection)
            self.assertEqual(connection.execute("SELECT count(*) FROM review_lines").fetchone()[0], 0)
        self.assertEqual(_cli("instance", "convert", "--input", released, "--output", converted)[0], 0)
        # Its private scratch is gone, the restored workspace tree with its read-only directories included.
        self.assertEqual([name for name in os.listdir(outside) if ".convert-" in name], [])
        self.assertEqual(dump_check.check(converted, table=instance_convert.acceptance_table())[0], [])
        instance_dump_fixture.import_in_place(self, destination, converted)
        held = instance_dump.Dump.open(converted).manifest
        # 0F8 (review r2 #9): unfiltered, its team's mail-root documents included, carried through the conversion.
        self.assertEqual(sorted(name for name in held["versions"] if name.startswith("beside/mail-")),
                         ["beside/mail-away.json", "beside/mail-registry.json"])
        manifest = instance_export.export(self.selector, again, stream=io.StringIO())
        self.assertEqual(instance_import.differences(held, manifest), [])
        self.assertEqual((manifest["digest"], manifest["versions"][part]), (held["digest"], "baton.v12.python.worker-manager/21"))



    def test_a_host_without_the_teams_mail_root_documents_gets_them_from_the_dump(self):
        """0F8: the dump carries the team's AWAY notice and registry entry beside the instance (`mail_command.carried`);
        an import on a host that has neither writes both, and the entry it wrote names the imported instance with its
        last read kept, so senders there see the notice and when the team last read its mail."""
        from baton_v12.authority.identity import derived
        from tools import mail_command
        self.set_up()
        self.other_team()
        request, _said = self.send("--body", "b")
        self.run_mail("away", "--message", "--clear is not a flag here\nask the human", at="2026-12-23T09:00:00.000Z")
        self.run_mail("show", derived(request, "mail"), at="2026-12-23T09:30:00.000Z")
        destination = instance.read(self.selector)["destination"]
        config = mail_command.configured(destination)
        away, entry = mail.away_path(config["mailbox"]), mail_command.registry_place(config, "ours")
        notice = Path(away).read_bytes()
        outside = tempfile.mkdtemp(prefix="v12-import-mail-")
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        dump = os.path.join(outside, "dump")
        instance_export.export(self.selector, dump, stream=io.StringIO())
        self.assertEqual(sorted(name for name in instance_dump.Dump.open(dump).parts if name.startswith("beside/mail-")),
                         ["beside/mail-away.json", "beside/mail-registry.json"])
        aside = destination + instance_import.ASIDE
        os.rename(destination, aside)
        self.addCleanup(instance_import._remove, aside)
        os.unlink(away)                                   # a host without the team's mail root documents
        os.unlink(entry)
        code, out, err = _imported(dump, instance.layout(aside)["distro"])
        self.assertEqual(code, 0, out + err)
        self.assertEqual(Path(away).read_bytes(), notice)
        written = mail_command.registered(config, "ours")
        self.assertEqual(written["instance"], mail_command.owning_instance(instance.read(self.selector)))
        test_mail_send.assert_12_14_14_reads(self, entry)
        # Job 0K3: the last read is never carried; on this host it is the mailbox's own record, untouched.
        self.assertIn("  ours  AWAY: away since 2026-12-23T09:00:00.000Z (1h00m ago): --clear is not a flag here\nask the "
                      "human  last read 2026-12-23T09:30:00.000Z (30m00s ago)  mailbox", self.run_mail("list"))

    def legacy_dump(self):
        """Job 0K3 (owner 2026-12-29): the instance's dump as 12.14.15/16 made it, built apart from this release's
        export: its registry part is the team's entry with `last_read` in it, every other part this export's. Answers
        (dump, the entry's place, its bytes on this host)."""
        from tools import mail_command
        self.set_up()
        entry = mail_command.registry_place(mail_command.configured(instance.read(self.selector)["destination"]), "ours")
        own = Path(entry).read_bytes()
        outside = tempfile.mkdtemp(prefix="v12-import-legacy-")
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        instance_export.export(self.selector, os.path.join(outside, "made"), stream=io.StringIO())
        held = instance_dump.Dump.open(os.path.join(outside, "made"))
        name = instance_export.BESIDE + mail_command.CARRIED_REGISTRY
        self.assertEqual(held.read_document(name), own)
        legacy = mail.document_bytes(dict(json.loads(own), last_read="2026-12-23T09:30:00.000Z"))
        dump = os.path.join(outside, "dump")
        with instance_dump.DumpWriter.create(dump, outside=os.path.join(outside, "made"), again=["export", "--output", "FILE"]) as writer:
            for one, record in sorted(held.parts.items()):
                if one == name:
                    writer.add_bytes(one, legacy, source=record["source"], version=record["version"])
                else:
                    writer.copy_part(held, one)
            writer.finish(identity=held.identity, converted=held.converted, exporter=held.manifest["exporter"])
        self.assertIn(b'"last_read"', instance_dump.Dump.open(dump).read_document(name))
        return dump, entry, own

    def imported_legacy(self, dump):
        """Move the instance aside and import the 12.14.15/16 DUMP (`legacy_dump`): clean, its round trip equal."""
        from tools import instance_convert
        self.assertEqual([name for name in instance_convert.acceptance_table() if "last-read" in name], [])
        self.assertEqual([one.id for one in instance_convert.registered()], instance_dump_fixture.CHAIN_FROM_12_14_13)
        destination = instance.read(self.selector)["destination"]
        aside = destination + instance_import.ASIDE
        os.rename(destination, aside)
        self.addCleanup(instance_import._remove, aside)
        code, out, err = _imported(dump, instance.layout(aside)["distro"])
        self.assertEqual(code, 0, out + err)
        self.assertIn("compared   the round trip exported it again: every artifact equal to the dump's\n", out)

    def test_a_12_14_16_dump_whose_entry_holds_its_last_read_imports_with_the_six_members(self):
        """Job 0K3 (owner 2026-12-29): a dump 12.14.15/16 made carries the registry entry with `last_read` in it. On
        a host without the team's entry the import writes it with exactly the six members 12.14.14 reads, dropping
        the time (a last read is never carried), and its round trip expects it so. No part, no converter step is for
        presence."""
        from tools import mail_command
        dump, entry, own = self.legacy_dump()
        os.unlink(entry)                                  # a host without the team's entry
        self.imported_legacy(dump)
        test_mail_send.assert_12_14_14_reads(self, entry)
        self.assertEqual(Path(entry).read_bytes(), own)
        self.assertEqual(mail_command.registered(mail_command.configured(instance.read(self.selector)["destination"]),
                                                 "ours")["instance"],
                         mail_command.owning_instance(instance.read(self.selector)))

    def test_an_entry_12_14_16_wrote_with_its_last_read_is_exported_with_the_six_members(self):
        """Job 0K3 review r5: export carries the team's entry as this release writes it (`mail.registry_bytes`), a
        12.14.15/16 `last_read` in it dropped; a six-member entry is carried byte for byte."""
        dump, entry, own = self.legacy_dump()
        Path(entry).write_bytes(instance_dump.Dump.open(dump).read_document("beside/mail-registry.json"))
        again = os.path.join(os.path.dirname(dump), "again")
        instance_export.export(self.selector, again, stream=io.StringIO())
        self.assertEqual(instance_dump.Dump.open(again).read_document("beside/mail-registry.json"), own)

    def test_a_12_14_16_dump_imports_onto_a_host_keeping_the_same_six_member_entry(self):
        """Job 0K3 review r5: a host keeping the team's six-member entry the 12.14.15/16 dump carries with its
        `last_read` is no difference: the round trip compares the entries normalized, and the host's is kept."""
        dump, entry, own = self.legacy_dump()
        self.imported_legacy(dump)
        self.assertEqual(Path(entry).read_bytes(), own)
        test_mail_send.assert_12_14_14_reads(self, entry)

class ImportedContext(provider_context_tests.ContextCase):
    """Review r2 C-d (DESIGN DEP-3a: the provider context storage is carried with `state/job-work`; DB-9 items 2 and
    7): a provider context carried by a REAL `instance export` and `instance import` continues on the imported
    instance. The instance is installed by the real installer (`test_connected_creation.ConnectedCreationCase`, no
    worker, no Job); the context fixture's stores are the instance's own, its workspace storage, nominated source and
    context storage at the instance's places (`instance.layout`). The instance is exported, moved aside and imported at
    its own destination, every object at new inodes, with a new import id. A delivered use is adopted and finalized
    there, and a correction round restores the same conversation, without a replacement refusal; its records arrive
    verbatim. SIMULATED as `ContextCase` is: the Authority session and the provider's output."""

    PLACES = {"control": "db/control.sqlite3", "jobs": "db/jobs.sqlite3", "workspaces": "state/workspaces",
              "source": "repo/source", "contexts": "state/job-work/contexts"}

    def instance_root(self):
        from tests.tools import test_connected_creation
        installer = test_connected_creation.ConnectedCreationCase()
        installer.setUp()
        self.addCleanup(installer.doCleanups)
        self.installer = installer
        state, _said = installer.installed(workers=[], jobs=[])
        self.assertEqual(installer.owned["authority_uuid"], provider_context_tests.UUID)
        return Path(state)

    def moved(self):
        """Export the stopped instance, move it aside and import the dump; the stores reopened on the import."""
        from baton_v12.job_manager import JobStore
        from baton_v12.worker_manager import ControlStore, context_delivery
        self.control.close()
        self.jobs.close()
        destination, outside = str(self.root), str(self.root.parent.parent)
        test_instance_export.installed_layout(destination)   # its project-admission fixture store, which no instance holds
        places = instance.layout(destination)
        dump = os.path.join(outside, "dump")
        instance_export.export(places["instance"], dump, stream=io.StringIO())
        os.rename(destination, destination + instance_import.ASIDE)
        self.addCleanup(instance_import._remove, destination + instance_import.ASIDE)
        self.addCleanup(lambda: os.path.lexists(destination) and instance_import._remove(destination))
        code, out, err = _imported(dump, _elsewhere(self, instance.layout(destination + instance_import.ASIDE)["distro"], outside))
        self.assertEqual(code, 0, (out, err))
        now = provider_context_tests.NOW
        self.control = self.store = ControlStore.open(self.path, incarnation="context-imported", clock=lambda: now)
        self.jobs = JobStore.open(str(self.place("jobs")), authority_uuid=provider_context_tests.UUID,
                                  incarnation="jobs-imported", clock=lambda: now)
        self.custody = context_delivery.configured_context_storage(self.control)

    def records(self):
        """The context's storage record, admission requests and transitions, each journal row whole."""
        from baton_v12.worker_manager import context_delivery, provider_context
        kinds = (context_delivery.STORAGE_KIND, provider_context.ADMISSION_REQUEST_KIND, provider_context.TRANSITION_KIND)
        return {one: self.control.operation_record(one) for kind in kinds for one in self.control.operation_ids(kind)}

    def test_a_delivered_use_is_adopted_and_finalized_on_the_imported_instance(self):
        from baton_v12.worker_manager import context_delivery, provider_context, workspaces
        first, state = self.state()
        before = self.records()
        self.moved()
        self.assertIsNotNone(workspaces.import_id(self.control))
        self.assertEqual(self.records(), before, "the import rewrites no record")
        self.assertEqual(context_delivery.adopt_context_use(self.control, self.custody, attempt_id=self.attempt_id), first)
        self.end_runtime(first)
        self.assertEqual(self.finalize()["status"], "ready")
        self.assertEqual(provider_context.context_use_of(self.control, self.attempt_id)["status"], "ready")

    def test_a_correction_round_restores_the_same_conversation_on_the_imported_instance(self):
        from baton_v12.worker_manager import context_delivery, provider_context
        first, first_attempt = self.correction()
        self.moved()
        self.assertEqual(self.admit()["generation"], 1)
        delivered = context_delivery.materialize_context_use(self.control, self.custody, attempt_id=self.attempt_id)
        self.assertEqual(context_delivery.adopt_context_use(self.control, self.custody, attempt_id=self.attempt_id), delivered)
        state = provider_context_tests.profile()["state_paths"][0]
        self.assertEqual((Path(delivered.home) / state).read_bytes(),
                         (self.private / first.context_id / "generations/1/state" / state).read_bytes())
        self.assertEqual(provider_context._use(self.control, first_attempt)[1]["payload"]["conversation_id"],
                         provider_context._use(self.control, self.attempt_id)[1]["payload"]["conversation_id"])


if __name__ == "__main__":
    unittest.main()
