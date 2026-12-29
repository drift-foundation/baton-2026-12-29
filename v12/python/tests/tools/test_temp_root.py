"""0HR (host rule, owner 2026-12-28): every Baton process of an instance puts its temporary files under ONE
per-instance temp root, by default /tmp/<team>/ (no team: /tmp/baton-<project>/), configurable at bootstrap and by
`instance set-temp-root`; `tools.instance.temp_root` decides it and `stack_command.main` -- the one entry every
process of an instance runs through -- makes it the process's TMPDIR, which its children inherit.

DETERMINISTIC AND OFFLINE: a stand-in runtime of ordinary files (`test_instance.Fixture`), a really installed instance
(`test_connected_creation.ConnectedCreationCase`) with the REAL publisher and status reader, and the single-worker
simulated engine (`test_single_worker.SingleWorkerCase`); no Docker, no provider. The one stand-in process, the
manager of the start case, is LABELLED (a real manager would reach the engine).
"The top of /tmp" is SIMULATED by a fresh directory that is both the ambient TMPDIR and the base the default root is
made in (`instance.TEMP_BASE_ENV`), so "no loose entry at the top of /tmp" is exactly "that directory holds the root
and nothing else" after the act.
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

_DISTRIBUTION = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_DISTRIBUTION))
sys.path.insert(1, str(_DISTRIBUTION / "src"))
from tools import instance, mail_command, stack
from tests.tools.test_instance import Fixture as InstanceFixture
from tests.tools import test_connected_creation as _connected     # modules, never their TestCases (TESTING §6)
from tests.tools import test_single_worker as _single
from tests.tools.test_instance_export import _cli               # the one installed-CLI capture

# SIMULATED MANAGER (labelled): acknowledges as `scheduler serve` does, naming the incarnation it was given, makes one
# temporary file where its environment says, and waits to be stopped.
MANAGER = ("import sys, tempfile, time; tempfile.mkstemp(prefix='manager-'); "
           "print(%r + repr(sys.argv[1]) + \" operations='tools.stage_execution:factory'\", flush=True); time.sleep(120)"
           % stack.SERVING_ACKNOWLEDGEMENT)


def simulated_tmp(case, top):
    """TOP stands for /tmp for the rest of CASE: the ambient TMPDIR, the base a default root is made in and the base
    a ttl bucket is judged against."""
    Path(top).mkdir()
    for patched in (mock.patch.dict(os.environ, {"TMPDIR": str(top), instance.TEMP_BASE_ENV: str(top)}),
                    mock.patch.object(tempfile, "tempdir", None), mock.patch.object(instance, "TEMP_BASE", str(top))):
        patched.start()
        case.addCleanup(patched.stop)
    return Path(top)


class Fixture(InstanceFixture):
    def setUp(self):
        super().setUp()
        self.top = simulated_tmp(self, self.root / "top")

    def installed(self, project="proj", **members):
        """An instance installed as bootstrap places one, `<folder>/<project>/instance`."""
        (self.root / project).mkdir(exist_ok=True)
        _destination, places, document = self.prepared(project + "/instance", **members)
        Path(places["deployment"]).write_text(json.dumps({"schema": "baton.v12.stage-execution-deployment/1"}))
        return places["instance"], document

    cli = staticmethod(_cli)


class TheOneDecision(Fixture):
    def test_the_team_names_the_root_under_tmp(self):
        _place, document = self.installed(team="pushcoin")
        self.assertEqual(instance.temp_root(document), str(self.top / "pushcoin"))
        self.assertEqual(instance.temp_root(document, environ={}), str(self.top / "pushcoin"))
        with mock.patch.object(instance, "TEMP_BASE", "/tmp"):
            self.assertEqual(instance.temp_root(document, environ={}), "/tmp/pushcoin")

    def test_the_mail_team_comes_first(self):
        _place, document = self.installed(team="pushcoin")
        with mock.patch.object(mail_command, "configured", return_value={"team": "drift"}):
            self.assertEqual(instance.temp_root(document), str(self.top / "drift"))

    def test_an_unreadable_mail_configuration_falls_back_to_the_recorded_team(self):
        _place, document = self.installed(team="pushcoin")
        with mock.patch.object(mail_command, "configured", side_effect=ValueError("malformed mail.json")):
            self.assertEqual(instance.temp_root(document), str(self.top / "pushcoin"))

    def test_an_instance_with_no_team_uses_its_project(self):
        _place, document = self.installed("pushcoin-v5")
        self.assertEqual(instance.temp_root(document), str(self.top / "baton-pushcoin-v5"))

    def test_a_configured_root_wins_and_ignores_the_base(self):
        chosen = str(self.root / "mine")
        _place, document = self.installed(team="pushcoin", temp_root=chosen)
        self.assertEqual(instance.temp_root(document, environ={}), chosen)

    def test_a_configured_root_in_a_ttl_bucket_or_relative_is_no_selector(self):
        for wrong in (str(self.top / "pushcoin/ttl/1h/x"), "relative/dir"):
            place, _document = self.installed(temp_root=wrong)
            with self.assertRaises(instance.InstanceRefusal) as raised:
                instance.read(place)
            self.assertIn("temp_root", str(raised.exception))
        self.assertIsNone(instance.malformed_temp_root(str(self.top / "pushcoin/state")))   # near miss: no ttl
        self.assertIsNone(instance.malformed_temp_root("/var/tmp/ttl/1h"))       # a ttl not under /tmp/<team>/


class TheRootIsEnteredAndRefused(Fixture):
    def test_the_process_tmpdir_is_given_back_when_the_command_ends(self):
        place, _document = self.installed(team="pushcoin")
        seen = {}
        with mock.patch.object(stack, "status", lambda root, **_named: seen.update(TMPDIR=os.environ["TMPDIR"],
                                                                                   tempdir=tempfile.gettempdir()) or 0):
            code, _out, err = self.cli("status", "--instance", place)
        self.assertEqual(code, 0, err)
        self.assertEqual(seen, {"TMPDIR": str(self.top / "pushcoin"), "tempdir": str(self.top / "pushcoin")})
        self.assertEqual(os.environ["TMPDIR"], str(self.top))
        self.assertIsNone(tempfile.tempdir)

    def test_an_instance_directory_selector_is_entered_too(self):
        """`run fresh-attempt --instance` takes the instance DIRECTORY (`job_manager._deployment_root`)."""
        from tools import stack_command
        place, _document = self.installed(team="pushcoin")
        with stack_command._temp_root(os.path.dirname(place), os.path.dirname(place), ["run", "fresh-attempt"]):
            self.assertEqual(os.environ["TMPDIR"], str(self.top / "pushcoin"))

    def test_a_world_writable_root_is_refused(self):
        place, _document = self.installed(team="pushcoin")
        (self.top / "pushcoin").mkdir()
        os.chmod(self.top / "pushcoin", 0o777)
        with mock.patch.object(stack, "status", side_effect=AssertionError("ran in a refused root")):
            code, _out, err = self.cli("status", "--instance", place)
        self.assertNotEqual(code, 0)
        self.assertIn("is writable by every user", err)
        os.chmod(self.top / "pushcoin", 0o775)                  # near miss: group-writable, as /tmp/<team> is made
        with mock.patch.object(stack, "status", lambda root, **_named: 0):
            self.assertEqual(self.cli("status", "--instance", place)[0], 0)

    def test_a_configured_root_through_a_link_into_a_ttl_bucket_is_refused(self):
        bucket = self.top / "pushcoin" / "ttl" / "1h"
        bucket.mkdir(parents=True)
        os.symlink(str(bucket), str(self.root / "innocent"))
        place, _document = self.installed(team="pushcoin")
        code, _out, err = self.cli("instance", "set-temp-root", str(self.root / "innocent" / "state"), "--instance", place)
        self.assertEqual(code, 2)
        self.assertIn("ttl bucket", err)

    def test_host_git_is_given_the_root_too(self):
        from baton_v12 import host_git
        place, _document = self.installed(team="pushcoin")
        seen = {}
        with mock.patch.object(stack, "status", lambda root, **_named: seen.update(host_git.environment()) or 0):
            self.cli("status", "--instance", place)
        self.assertEqual(seen["TMPDIR"], str(self.top / "pushcoin"))

    def test_a_root_that_is_a_link_is_refused_naming_set_temp_root(self):
        place, _document = self.installed(team="pushcoin")
        os.symlink(str(self.root), str(self.top / "pushcoin"))
        with mock.patch.object(stack, "status", side_effect=AssertionError("ran in a refused root")):
            code, _out, err = self.cli("status", "--instance", place)
        self.assertNotEqual(code, 0)
        self.assertIn("temp root " + str(self.top / "pushcoin") + " is a link", err)
        self.assertIn("instance set-temp-root '<directory>' --instance " + place, err)
        # ...and the fix itself runs.
        mine = str(self.root / "mine")
        code, out, err = self.cli("instance", "set-temp-root", mine, "--instance", place)
        self.assertEqual(code, 0, err)
        with mock.patch.object(stack, "status", lambda root, **_named: 0):
            code, _out, err = self.cli("status", "--instance", place)
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.isdir(mine))
        self.assertEqual(os.stat(mine).st_mode & 0o777, 0o700)


class SetTempRoot(Fixture):
    def test_it_records_and_clears_the_root(self):
        place, _document = self.installed(team="pushcoin")
        mine = str(self.root / "mine")
        code, out, err = self.cli("instance", "set-temp-root", mine, "--instance", place)
        self.assertEqual((code, out.strip()), (0, place + " temp root " + mine), err)
        self.assertEqual(json.loads(Path(place).read_text())["temp_root"], mine)
        code, out, err = self.cli("instance", "set-temp-root", "--default", "--instance", place)
        self.assertEqual((code, out.strip()), (0, place + " temp root " + str(self.top / "pushcoin") + " (default)"), err)
        self.assertNotIn("temp_root", json.loads(Path(place).read_text()))

    def test_a_ttl_bucket_or_a_relative_root_is_refused_and_nothing_changes(self):
        place, _document = self.installed(team="pushcoin")
        before = Path(place).read_bytes()
        for wrong in (str(self.top / "pushcoin/ttl/4h"), "rel"):
            code, _out, err = self.cli("instance", "set-temp-root", wrong, "--instance", place)
            self.assertEqual(code, 2)
            self.assertIn("Nothing was changed", err)
        code, _out, err = self.cli("instance", "set-temp-root", "--instance", place)
        self.assertEqual(code, 2)
        self.assertEqual(Path(place).read_bytes(), before)


class TheRealPublisherAndStatusRead(_connected.ConnectedCreationCase):
    """A really installed instance (team `pushcoin`): `instance start` runs the REAL publisher -- whose long-lived
    status reader (`WarmReader`, formerly `/tmp/v12-status-reader-*`) and its `job_manager status --serve-reads`
    child read the real stores -- beside the labelled simulated manager; a real `status` read; `instance stop`."""

    def setUp(self):
        super().setUp()
        self.installed(team="pushcoin", jobs=[], line_declared_base="a" * 40, canonical_target_id="target-1")
        self.selector = instance.layout(self.state)["instance"]
        self.top = simulated_tmp(self, Path(self.root) / "top")

    def test_start_status_and_stop_leave_no_loose_entry_at_the_top_of_tmp(self):
        real = stack._spawn

        def spawn(root, name, argv, environ, extra=None):
            if name == stack.MANAGER:
                argv = [sys.executable, "-c", MANAGER, argv[argv.index("--incarnation") + 1]]
            return real(root, name, argv, environ, extra)
        with mock.patch.object(stack, "_spawn", spawn):
            code, out, err = _cli("instance", "start", "--instance", self.selector)
        self.addCleanup(_cli, "instance", "stop", "--instance", self.selector)
        self.assertEqual(code, 0, (out, err))
        root = self.top / "pushcoin"
        deadline = time.monotonic() + 30
        while not any(one.startswith("v12-status-reader-") for one in os.listdir(root)) and time.monotonic() < deadline:
            time.sleep(0.05)
        held = os.listdir(root)
        self.assertTrue(any(one.startswith("v12-status-reader-") for one in held), held)
        self.assertTrue(any(one.startswith("manager-") for one in held), held)
        code, out, err = _cli("status", "--instance", self.selector)
        self.assertEqual(code, 0, (out, err))
        code, out, err = _cli("instance", "stop", "--instance", self.selector)
        self.assertEqual(code, 0, (out, err))
        self.assertEqual(os.listdir(self.top), ["pushcoin"])
        self.assertFalse(instance.ttl_bucket(str(root)))


class AWorkerAttemptRunsInTheRoot(_single.SingleWorkerCase):
    """One worker attempt through the single-worker composition and its simulated engine, inside the instance's root
    as `stack_command.main` enters it for the manager: its host-side temporary files stay in the root, and the
    container is not handed the host's TMPDIR (it keeps its own)."""

    def test_a_worker_attempt_leaves_no_loose_entry_at_the_top_of_tmp(self):
        top = simulated_tmp(self, Path(tempfile.mkdtemp(prefix="v12-0hr-")) / "top")
        self.addCleanup(lambda: __import__("shutil").rmtree(top.parent, ignore_errors=True))
        document = {"destination": str(top.parent / "proj" / "instance"), "team": "pushcoin"}
        engine = _single.Engine()
        with instance.entered_temp_root(document, "<instance.json>") as root:
            job, control = self.stores("0hr")
            _single.submit(job, self.submission)
            operations = self.operations(job, control, engine)
            stage = self.commanded(job, operations)["jobs"][0]["stages"][0]
            operations.close()
            job.close()
            control.close()
        self.assertEqual(stage["state"], "waiting")
        self.assertEqual(len(engine.starts), 1)
        self.assertEqual(os.listdir(top), ["pushcoin"])
        self.assertNotIn(root, json.dumps(engine.vectors))


class BootstrapTakesIt(unittest.TestCase):
    def test_the_installer_option_is_checked_before_any_effect(self):
        from tools import bootstrap, instance_name
        self.assertIn("--temp-root", instance_name.INSTALLER)
        taken = bootstrap.arguments().parse_args(["--inputs", "x.json", "--temp-root", instance.TEMP_BASE + "/pushcoin/ttl/1h"])
        with self.assertRaises(bootstrap.BootstrapRefusal) as raised:
            bootstrap.placed(taken)
        self.assertIn("ttl bucket", str(raised.exception))
        taken = bootstrap.arguments().parse_args(["--inputs", "x.json", "--temp-root", "/srv/tmp"])
        with self.assertRaises(bootstrap.BootstrapRefusal) as raised:
            bootstrap.placed(taken)
        self.assertIn("goes with --project", str(raised.exception))

    def test_emit_records_it_only_when_given(self):
        held = {"files": 1, "digest": "d"}
        plain = instance.emit("/i/proj/instance", authority_uuid="u", identity={}, runtime=held)
        given = instance.emit("/i/proj/instance", authority_uuid="u", identity={}, runtime=held, temp_root="/srv/t")
        self.assertNotIn("temp_root", plain)
        self.assertEqual(given["temp_root"], "/srv/t")


if __name__ == "__main__":
    unittest.main()
