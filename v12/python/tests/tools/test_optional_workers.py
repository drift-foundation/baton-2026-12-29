"""Job 0ET (owner ruling 2026-12-27, DESIGN DEP-0): workers are optional capacity.

An instance installed with NO worker and NO credential starts, registers its team and project, sets up mail,
creates a Job, opens a MANUAL host Run, notes and finishes its phase, finishes and archives the Job and reads its
status -- every step through the installed command an operator types.

REAL here: the installer (`instance bootstrap`, real `git` cloning a real source repository into the instance's own
integration target), the Authority, Job and Control stores, `catalog`, `mail setup`, `job create`, `job
open-host-run`, `run note-host-phase`, `run finish-host-phase`, `job finish`, `job archive` and `status`.
SIMULATED: `instance start` runs its real credential report and stops before spawning the two owned processes
(`stack._start_admitted` stands in; the spawn path is `tests.tools.test_stack`'s, which also starts a pool whose worker
lacks its login). No Docker, no provider, no credential file.
"""
import contextlib
import io
import json
import os
from pathlib import Path
from unittest import mock
from uuid import uuid4

from baton_v12 import instance_paths
from baton_v12.authority import Authority
from baton_v12.worker_manager import ControlStore
from tools import bootstrap, instance, job_manager, mail_command, project_catalog, stack, stack_command
from tests.tools import test_bootstrap, test_connected_creation, test_terminal_job_archive
from tests.tools.release_fixture import git

NOW = "2026-12-27T10:00:00.000Z"
TEAM, PROJECT = "6c1a0f3e-2d4b-4c8e-9a71-0e5b3d2f4a10", "9d2b1e4f-3a5c-4d9f-8b62-1f6c4e3a5b20"


class AnInstanceWithNoWorker(test_connected_creation.ConnectedCreationCase):
    def setUp(self):
        super().setUp()
        self.home = os.path.realpath(os.path.join(self.root, "home"))
        os.makedirs(os.path.join(self.home, "xdg"), mode=0o700)
        environ = mock.patch.dict(os.environ, {"HOME": self.home, "XDG_CONFIG_HOME": os.path.join(self.home, "xdg")})
        environ.start()
        self.addCleanup(environ.stop)
        source = Path(self.root, "owners-source")
        source.mkdir()
        git(source, "init", "-q", "-b", "main")
        Path(source, "README").write_text("the owner's project\n")
        git(source, "add", "-A")
        git(source, "commit", "-qm", "first")
        self.commit = git(source, "rev-parse", "HEAD")
        # AN EMPTY POOL: no worker, so no credential registry or login anywhere.
        document = self.document(workers=[], jobs=[], line_declared_base=self.commit, canonical_target_id=self.commit)
        document.pop("state_root", None)
        inputs = Path(self.root, "operator-inputs.json")
        inputs.write_text(json.dumps(document))
        said = {"command": "baton-v12-stack", "frozen": True, "python": "3.13.7", "platform": "Linux", "machine": "x86_64",
                "schema_assets": {"agent-session-1.0": 10, "input-manifest-template": 30, "worker-control-1.0": 20},
                "native_rpds": str(Path(self.stand_in_runtime()) / "_internal" / "lib.so")}
        out = io.StringIO()
        with mock.patch.object(bootstrap, "_identity_of", lambda command, runtime=None, distro=None: said):
            code = bootstrap.main(["--inputs", str(inputs), *test_bootstrap.placing(self.state), "--distro", self.stand_in_runtime(),
                                   "--repository-source", str(source)], stream=out)
        self.assertEqual(code, 0, out.getvalue())
        self.selector = instance.layout(self.state)["instance"]
        self.held = instance.read(self.selector)
        with ControlStore.open(self.held["control_store"], incarnation="manager-1", clock=lambda: NOW):
            pass  # the manager's first run, standing in: it creates the control store

    def stack(self, *argv, expected=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = stack_command.cli(list(argv))
        self.assertEqual(code, expected, (out.getvalue(), err.getvalue()))
        return out.getvalue(), err.getvalue()

    def job_manager(self, *argv):
        out = io.StringIO()
        self.assertEqual(job_manager.main(list(argv), clock=lambda: NOW, stream=out), 0)
        return json.loads(out.getvalue())

    def catalog(self, *argv):
        """(exit code, what it printed): the answer, or the refusal and its exits."""
        out = io.StringIO()
        code = project_catalog.main([argv[0], "--instance", self.selector, *argv[1:]], stream=out)
        return code, out.getvalue()

    def test_start_mail_job_create_host_run_note_finish_archive_and_status_need_no_worker(self):
        # J15C: read as every owner reads it (rule B, DB-9: the deployment names its places relative to the instance).
        configuration = instance_paths.load(self.held["deployment"])
        self.assertEqual(configuration["workers"], [])
        # START: the credential report finds nothing to say; nothing refuses.
        said = io.StringIO()
        with mock.patch.object(stack, "_start_admitted", return_value=0) as admitted:
            self.assertEqual(stack.start(os.path.join(self.state, "logs"), instance.settings(self.held), stream=said), 0)
        admitted.assert_called_once()
        self.assertNotIn("unavailable", said.getvalue())
        # PROJECT REGISTRATION ON AN EMPTY POOL: the instance's integration target is its installed source.
        target = configuration["integration_target"]
        self.assertTrue(os.path.isdir(target))
        self.assertEqual(self.catalog("register-team", "--team", TEAM, "--name", "Team", "--request-id", "first-team")[0], 0)
        # A near miss (the owner's original checkout, not an installed source) refuses, naming the allowed one as an exit.
        code, said = self.catalog("register-project", "--project", PROJECT, "--team", TEAM, "--name", "Project",
                                  "--source", str(Path(self.root, "owners-source")), "--request-id", "first-project")
        self.assertEqual(code, 2, said)
        self.assertIn("is not a source this instance installed; allowed: " + target + ". Nothing was registered", said)
        self.assertIn("Run exactly as shown: ", said)
        self.assertIn(" --source " + target, said)
        # Review r1 (EDGE): an identity the Authority refuses is said as itself, never masked by a source exit.
        code, said = self.catalog("register-project", "--project", "not-a-uuid", "--team", TEAM, "--name", "Project",
                                  "--source", str(Path(self.root, "owners-source")), "--request-id", "bad-project")
        self.assertEqual(code, 2, said)
        self.assertIn("catalog identity must be a canonical UUIDv4", said)
        self.assertNotIn("Run exactly as shown: ", said)
        code, said = self.catalog("register-project", "--project", PROJECT, "--team", TEAM, "--name", " ",
                                  "--source", str(Path(self.root, "owners-source")), "--request-id", "blank-project")
        self.assertEqual(code, 2, said)
        self.assertIn("catalog display name must be nonblank text", said)
        self.assertNotIn("Run exactly as shown: ", said)
        code, out = self.catalog("register-project", "--project", PROJECT, "--team", TEAM, "--name", "Project",
                                 "--source", target, "--request-id", "first-project")
        self.assertEqual(code, 0, out)
        # J15C review r1 C-c: the receipt names the source as the Authority records it (rule B, DB-9: inside the instance, `D`-relative).
        self.assertEqual(json.loads(out)["source"], instance_paths.relative(instance.read(self.selector)["destination"], target))
        # MAIL SETUP.
        out = io.StringIO()
        self.assertEqual(mail_command.main(["setup", "--instance", self.selector, "--team", "ours", "--project", PROJECT],
                                           stream=out, clock=lambda: NOW), 0, out.getvalue())
        self.assertIn("mail is set up for team ours", out.getvalue())
        # JOB CREATE.
        receipt = json.loads(self.stack("job", "create", "--instance", self.selector, "--project", PROJECT, "--title", "Host fix",
                                        "--objective", "Fix it on the host", "--request-id", str(uuid4()), "--json")[0])
        job = receipt["display_id"]
        # A MANUAL HOST RUN, A NOTE AND ITS FINISHED PHASE.
        run = self.job_manager("open-host-run", "--instance", self.selector, "--work", receipt["work_id"], "--request-id",
                               str(uuid4()), "--statement", "Fix it on the host", "--phase", "implementation")["run"]["job_id"]
        self.job_manager("note-host-phase", "--instance", self.selector, "--job", run, "--phase", "implementation",
                         "--body", "done by hand", "--request-id", str(uuid4()))
        self.job_manager("finish-host-phase", "--instance", self.selector, "--job", run, "--phase", "implementation",
                         "--outcome", "success", "--evidence", "commit " + self.commit, "--note", "Landed")
        # FINISH (closes on the host phase's commit; 0G0: finish never archives), then ARCHIVE archives, and a
        # second ARCHIVE answers already archived.
        with Authority.open(instance.layout(self.state)["authority_store"]) as authority:
            scope = authority.project_work(receipt["work_id"])["scope"]
            if not authority.holds_capability("baton.slaw", "close", scope=scope):
                authority.grant_capability("baton.slaw", "close", scope=scope)
        finished = json.loads(self.stack("job", "finish", job, "--instance", self.selector, "--json")[0])
        self.assertEqual((finished["outcome"], finished["commit"], finished["archived"]), ("satisfied-elsewhere", self.commit, False))
        archived = json.loads(self.stack("job", "archive", job, "--instance", self.selector, "--json")[0])
        self.assertEqual((archived["archived"], archived["result"]), (True, "archived"))
        out, _ = self.stack("job", "archive", job, "--instance", self.selector)
        self.assertIn("already", out)
        # STATUS: no worker to show, and the finished Job archived.
        code, out, err = test_terminal_job_archive.installed_command("status", "--instance", self.selector, "--json")
        self.assertEqual(code, 0, err)
        document = json.loads(out)
        self.assertEqual(document["admission_control"]["workers"], [])
        self.assertTrue(document["work_archives"][receipt["work_id"]]["archived"])


class AJobWhoseWorkersLackTheirLogin(test_connected_creation.ConnectedCreationCase):
    """Review r1 finding 4 (DESIGN DEP-0, item 4): impl-a and review-a, the two workers that can take a new Job's
    implementation, both select broker account claude-team, whose saved login does not exist. The REAL installer
    installs them, the REAL `job_manager create` binds the Job (it used to refuse in the binding's credential
    preflight), the deployment's freeze makes both unavailable and the Job is WAITING naming each worker and its
    `account add`; running that printed command after the login exists makes them available with no restart.
    SIMULATED: the provider login itself (the login file is written here, as `test_account_command`'s fake CLI does)."""

    def setUp(self):
        super().setUp()
        from tools import account_command
        self.broker = Path(self.root, "broker")
        (self.broker / "claude-team").mkdir(parents=True, mode=0o700)
        self.entry = account_command._entry(self.broker, "claude-team")
        registry = Path(self.root, "credential-sources.json")
        registry.unlink()
        account_command._publish_private(registry, {"schema": "baton.user-credential-sources/1", "broker_root": str(self.broker),
                                                    "sources": [self.entry]})

    def workers(self):
        selecting = dict(credential_slots=["claude"], credential_profile={"claude": {"provider": "operator-file", "reference": "claude-team"}})
        workers = [self.stage_worker("impl-a", "implementation", "baton.impl-a", **selecting),
                   self.stage_worker("review-a", "review", "baton.reviewer", review_route=self.INTEGRATION_ROUTE, **selecting),
                   *[one for one in super().workers() if one["worker_id"] not in ("impl-a", "review-a")]]
        for one in workers:
            one["deployment"]["credential_sources"] = str(Path(self.root, "credential-sources.json"))
        return workers

    def test_the_job_binds_waits_naming_each_worker_and_the_printed_account_add_frees_it_without_restart(self):
        from baton_v12.job_manager import account_pause, episodes, scheduler, submission
        from tools import account_command, stage_execution
        from tests.tools import test_broker_accounts
        self.installed()
        selector = instance.layout(self.state)["instance"]
        held = self.answered()  # binds and submits: no credential preflight refuses the binding
        self.assertIn(held["job_id"], self.bindings())
        store, _creation = self.rows()
        # THE SERVING DEPLOYMENT'S OWN COMPOSE: it activates the pool and freezes each worker's credentials.
        with ControlStore.open(self.owned["control_store"], incarnation="manager-2", clock=lambda: NOW) as control:
            stage_execution.operations_from(self.configuration(), store, control).release()
        # (integ-a selects fixture:fixture/one, which this registry does not name: the real resolver refuses it too.)
        self.assertEqual(sorted(account_pause.unavailable(store)), ["impl-a", "integ-a", "review-a"])
        stage = submission.stages_of(store, held["job_id"])[0]
        attempt = episodes.attempting(stage, episodes.live_of(store, stage["stage_id"]))
        wait = scheduler.capacity_wait(store, attempt)
        self.assertEqual((wait["state"], wait["reason"]),
                         ("WAITING", "worker impl-a has no credential; worker review-a has no credential"))
        add = {step["label"]: step["command"] for step in wait["causes"][0]["exits"]}["account add"]
        self.assertEqual(add[1:6], ["account", "add", "claude-team", "--instance", selector])
        # The login now exists (the provider login, simulated); the operator runs the printed `account add`.
        login = Path(self.entry["path"])
        login.write_text(json.dumps(test_broker_accounts.claude_doc(test_broker_accounts.T0 + 86400)))
        login.chmod(0o600)
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"BATON_BROKER_ROOT": str(self.broker)}):
            self.assertEqual(account_command.main(add[2:], stream=out, clock=lambda: float(test_broker_accounts.T0)), 0, out.getvalue())
        self.assertEqual(sorted(account_pause.unavailable(store)), ["integ-a"])  # the command re-froze: no restart
        self.assertIsNone(scheduler.capacity_wait(store, attempt))
