"""0FB (DEP-3a first rule, Job 0EI slice 7a): `instance stop --force` and the first-start interruption pass.

FAKE ENGINE, REAL OWNERS. The Job store, the control store, the stop epoch (`admission_drain.prepare_stop`), the attempt
(offered, claimed, activated and started through the real worker-manager owners), its provider selection and log room
are real; only Docker is a deterministic fake at the engine port's run capability, answering the exact vectors
`oci.state_vector` / `inspect_vector` / `logs_vector` / `destroy_vector` compose. The stack stop is injected where a
case is about the containers; the boot-id cases signal a real child process. No Docker, provider or credential is
used; nothing here is live coverage.
"""
import argparse
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

_DISTRIBUTION = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_DISTRIBUTION))
sys.path.insert(1, str(_DISTRIBUTION / "src"))

from baton_v12.authority.catalog import _Owner  # noqa: E402
from baton_v12.contracts import ContractRefusal  # noqa: E402
from baton_v12.exits import exits_of  # noqa: E402
from baton_v12.job_manager import JobStore, admission_drain  # noqa: E402
from baton_v12.worker_manager import attempts, interruption, model_attribution, request_runtime_start  # noqa: E402
from tests.manager import provider_fixtures, test_attempts as running  # noqa: E402
from tests.manager.test_offers import NOW, UUID  # noqa: E402
from tools import force_stop, instance, job_observation, stack  # noqa: E402

ABSENT = "Error response from daemon: No such container: "


class Engine:
    """Docker, faked at the engine port's run capability: containers by id, each with its labels and its logs."""

    def __init__(self):
        self.containers = {}
        self.calls = []
        self.down = False
        self.raced = None      # a container created when the first removal happens (a create that raced the fence)
        self.broken = {}       # (verb, runtime id) -> the answer Docker gives instead

    def add(self, runtime_id, labels, logs, mounts=None, running=True):
        """MOUNTS (Job 0JR): the binds its inspection reports, as `[(source, target)]`; None reports none at all;
        RUNNING its `State.Running`."""
        self.containers[runtime_id] = {"labels": labels, "logs": logs, "mounts": mounts, "running": running}

    def __call__(self, argv, *, seconds=None):
        self.calls.append(list(argv))
        verb = argv[1]
        if self.down:
            return {"status": 1, "stdout": "", "stderr": "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
                                                          "Is the docker daemon running?\n"}
        if verb == "ps":
            wanted = argv[argv.index("--filter") + 1].removeprefix("label=")
            key, _, value = wanted.partition("=")
            found = [one for one, held in self.containers.items() if held["labels"].get(key) == value]
            return {"status": 0, "stdout": "".join(one + " running\n" for one in found), "stderr": ""}
        runtime_id = argv[-1]
        if runtime_id not in self.containers:
            return {"status": 1, "stdout": "", "stderr": ABSENT + runtime_id + "\n"}
        held = self.containers[runtime_id]
        if (verb, runtime_id) in self.broken:
            return self.broken[verb, runtime_id]
        if verb == "inspect":
            binds = {} if held.get("mounts") is None else {"Mounts": [
                {"Source": source, "Destination": target, "RW": False} for source, target in held["mounts"]]}
            return {"status": 0, "stdout": json.dumps([{"Id": runtime_id, "Config": {"Labels": held["labels"]},
                                                        "State": {"Running": held.get("running", True)}, **binds}]),
                    "stderr": ""}
        if verb == "logs":
            return {"status": 0, "stdout": held["logs"], "stderr": "a provider warning\n"}
        if verb == "rm":
            del self.containers[runtime_id]
            if self.raced is not None:
                raced, self.raced = self.raced, None
                self.add(*raced)
            return {"status": 0, "stdout": runtime_id + "\n", "stderr": ""}
        raise AssertionError("unexpected engine vector " + repr(argv))


class Instance(unittest.TestCase):
    """An attempt RUNNING on runtime-1 (the real owners), its log room recorded, and the instance's Job store."""

    # The running attempt's own fixture steps, borrowed as functions (no test class of that module is bound here).
    VALID_WORK = running.TheRuntimeIsStartedOnceAndReconciled.VALID_WORK
    row = running.AttemptCase.row
    LOST_START = False  # Job 0FE: the start's reply lost, so the attempt's runtime is `uncertain` with no runtime id

    def setUp(self):
        running.AttemptCase.setUp(self)
        self.root = Path(self._root.name) / "instance"
        self.places = instance.layout(str(self.root))
        for key in ("logs", "state"):
            Path(self.places[key]).mkdir(parents=True, exist_ok=True)
        self.logs_root = os.path.join(self.places["logs"], "attempts")
        os.makedirs(os.path.join(self.logs_root, running.ATTEMPT))
        inputs, _given, _assignment = running.TheRuntimeIsStartedOnceAndReconciled.delivered(self)
        model_attribution.select(self.store, provider_fixtures.delivery(attempt=running.ATTEMPT), phase="implementation",
                                 logs_root=self.logs_root)
        self.adapter = running.Adapter()
        if self.LOST_START:
            self.adapter.start_failure = subprocess.TimeoutExpired(["docker", "create"], 30)
            self.adapter.listing = []
            with self.assertRaises(BaseException):
                request_runtime_start(self.store, self.adapter, attempt_id=running.ATTEMPT, inputs=inputs)
        else:
            request_runtime_start(self.store, self.adapter, attempt_id=running.ATTEMPT, inputs=inputs)
        self.labels = {"baton.v12." + key: str(value) for key, value in
                       running.TheRuntimeIsStartedOnceAndReconciled.labels(self).items()}
        self.jobs = JobStore.open(str(Path(self._root.name) / "jobs.sqlite3"), authority_uuid=self.labels["baton.v12.authority_uuid"],
                                  incarnation="force-stop-test", clock=lambda: NOW)
        self.addCleanup(self.jobs.close)
        self.owner = _Owner(self.jobs.authority_uuid, "fixture.owner", "principal:owner", 0, (str(self.root),))
        self.engine = Engine()
        if not self.LOST_START:                  # a lost start created nothing Docker shows
            self.engine.add("runtime-1", self.labels, "the worker's first line\nthe worker's last line\n")
        self.stopped = []
        self.unresolved = 0

    def stopper(self, root, *, stream):
        self.stopped.append(str(root))
        print("stopped: manager pid 1 (fake)", file=stream)
        return self.unresolved

    def force(self, request_id="force-1", reason="host reboot"):
        out = io.StringIO()
        code = force_stop.stop_with(self.jobs, self.store, self.owner, self.places, reason=reason, request_id=request_id,
                                    stream=out, engine_run=self.engine, stopper=self.stopper)
        return code, out.getvalue()

    def room(self):
        return Path(self.logs_root) / running.ATTEMPT


class ALostStartIsInterruptedToo(Instance):
    """Job 0FE (review r1 2): an attempt whose start's reply was lost -- its runtime `uncertain` with no runtime id --
    is interrupted by a force stop as a journalled start with no id is: Docker, asked by label, lists nothing of it
    after the force stop, so nothing of it can run; the export then carries it held instead of refusing it."""
    LOST_START = True

    def test_an_id_less_uncertain_attempt_is_interrupted(self):
        runtime = attempts.attempt_runtime_of(self.store, running.ATTEMPT)
        self.assertEqual((runtime["runtime_id"], runtime["execution_runtime"]), (None, "uncertain"))
        self.assertIn(running.ATTEMPT, interruption.shown_running(self.store, started=True))
        code, out = self.force()
        self.assertEqual(code, 0, out)
        # The engine was empty throughout: nothing was removed, the empty listing alone proves nothing of it runs.
        self.assertEqual([call for call in self.engine.calls if call[1] in ("logs", "rm")], [])
        self.assertEqual(interruption.of(self.store, running.ATTEMPT)["cause"], interruption.FORCE_STOP)


class AForceStopEndsEveryContainer(Instance):

    def test_a_running_attempt_is_fenced_its_logs_saved_its_container_removed_and_it_is_interrupted(self):
        self.assertIn(running.ATTEMPT, interruption.shown_running(self.store))
        self.engine.raced = ("runtime-raced", dict(self.labels, **{"baton.v12.runtime_attempt_id": "attempt-raced"}), "raced\n")
        code, out = self.force()
        self.assertEqual(code, 0, out)
        # Docker shows nothing of this instance; the raced create was found by asking again.
        self.assertEqual(self.engine.containers, {})
        self.assertIn("removed container runtime-raced", out)
        removals = [call[-1] for call in self.engine.calls if call[1] == "rm"]
        self.assertEqual(removals, ["runtime-1", "runtime-raced"])
        # Logs first, then removal, each by its inspected id.
        verbs = [(call[1], call[-1]) for call in self.engine.calls if call[1] in ("logs", "rm")]
        self.assertEqual(verbs, [("logs", "runtime-1"), ("rm", "runtime-1"), ("logs", "runtime-raced"), ("rm", "runtime-raced")])
        saved = (self.room() / force_stop.ENGINE_LOG).read_text()
        self.assertIn("== docker logs of container runtime-1, saved by force stop force-1", saved)
        self.assertIn("the worker's last line\n-- stderr --\na provider warning\n", saved)
        # A container no recorded attempt names keeps its logs under the instance's logs.
        self.assertIn("raced\n", (Path(self.places["logs"]) / force_stop.UNATTRIBUTED / "runtime-raced.log").read_text())
        # Dispatch is fenced by the execution stop epoch, and the stack stop ran once.
        opened = admission_drain.execution_state(self.jobs)["open"]
        self.assertEqual(opened["epoch"], 1)
        with self.assertRaises(ContractRefusal):
            admission_drain.require_execution(self.jobs)
        self.assertEqual(self.stopped, [self.places["state"]])
        # The attempt is interrupted, with its cause, reason, actor and evidence relative to the instance (rule B).
        held = interruption.of(self.store, running.ATTEMPT)
        self.assertEqual((held["cause"], held["reason"], held["request_id"]), (interruption.FORCE_STOP, "host reboot", "force-1"))
        self.assertEqual(held["actor"]["participant"], "fixture.owner")
        self.assertEqual(held["evidence"], {"attempt_log_room": "logs/attempts/" + running.ATTEMPT,
                                            "engine_logs": ["logs/attempts/" + running.ATTEMPT + "/engine.log"]})
        self.assertNotIn(str(self.root), json.dumps(held))
        self.assertEqual(attempts.attempt_runtime_of(self.store, running.ATTEMPT)["interrupted"], held)
        self.assertIsNone(interruption.of(self.store, "attempt-raced"))  # no such attempt is recorded here

    def test_a_done_force_stop_replayed_repeats_nothing(self):
        first = self.force()
        held = interruption.of(self.store, running.ATTEMPT)
        calls = len(self.engine.calls)
        # Work started after it (a new container of this instance) is never touched by its replay.
        self.engine.add("runtime-new", self.labels, "new work\n")
        code, out = self.force()
        self.assertEqual(code, 0, out)
        self.assertIn("already done: force stop force-1 (epoch 1) recorded 1 attempt(s) interrupted, its last pass "
                      "removed 1 container(s); nothing is repeated", out)
        self.assertEqual(len(self.engine.calls), calls)
        self.assertIn("runtime-new", self.engine.containers)
        self.assertEqual(self.stopped, [self.places["state"]])
        self.assertEqual(interruption.of(self.store, running.ATTEMPT), held)
        self.assertEqual([one["epoch"] for one in admission_drain.execution_state(self.jobs)["history"]], [1])
        self.assertEqual(first[0], 0)
        # The same id naming another reason is another act, never this one replayed.
        with self.assertRaises(ContractRefusal):
            self.force(reason="another reason")

    def test_an_open_stop_epoch_is_adopted(self):
        admission_drain.prepare_stop(self.jobs, self.owner, operation_id="prepare", instance_id=self.jobs.authority_uuid, reason="planned")
        code, out = self.force()
        self.assertEqual(code, 0, out)
        self.assertEqual([one["epoch"] for one in admission_drain.execution_state(self.jobs)["history"]], [1])
        self.assertIn("execution stop epoch 1", out)

    def test_docker_not_answering_is_the_one_refusal_and_the_same_id_continues(self):
        self.engine.down = True
        with self.assertRaises(force_stop.ForceStopRefusal) as raised:
            self.force()
        self.assertIn("Docker cannot be asked", str(raised.exception))
        found = exits_of(raised.exception)
        self.assertEqual([one["label"] for one in found], ["Start Docker", "Again"])
        self.assertEqual(found[0]["command"], ["sudo", "systemctl", "start", "docker"])
        self.assertIn("--force", found[1]["command"])
        self.assertEqual(found[1]["command"][found[1]["command"].index("--request-id") + 1], "force-1")
        # Step 1 is done (dispatch fenced); nothing was removed or recorded yet.
        self.assertIsNotNone(admission_drain.execution_state(self.jobs)["open"])
        self.assertIn("runtime-1", self.engine.containers)
        self.assertIsNone(interruption.of(self.store, running.ATTEMPT))
        self.engine.down = False
        code, out = self.force()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.engine.containers, {})
        self.assertEqual(interruption.of(self.store, running.ATTEMPT)["cause"], interruption.FORCE_STOP)


class NothingIsRemovedUnidentifiedOrUnsaved(Instance):
    """A container is removed only after its inspection names it and this instance, and its logs are saved in full."""

    def refused(self):
        with self.assertRaises(force_stop.ForceStopRefusal) as raised:
            self.force()
        self.assertIn("runtime-1", self.engine.containers)
        self.assertEqual([call for call in self.engine.calls if call[1] == "rm"], [])
        self.assertEqual([one["label"] for one in exits_of(raised.exception)], ["Again"])
        return str(raised.exception)

    def test_a_failed_inspection_is_not_removed(self):
        self.engine.broken["inspect", "runtime-1"] = {"status": 1, "stdout": "", "stderr": "permission denied\n"}
        self.assertIn("runtime-1: its inspection failed (permission denied)", self.refused())

    def test_an_inspection_naming_another_container_or_instance_is_not_removed(self):
        self.engine.broken["inspect", "runtime-1"] = {"status": 0, "stdout": json.dumps([{"Id": "runtime-2"}]), "stderr": ""}
        self.assertIn("does not name exactly this container", self.refused())
        labels = dict(self.labels, **{"baton.v12.authority_uuid": "another"})
        self.engine.broken["inspect", "runtime-1"] = {"status": 0, "stdout": json.dumps([{"Id": "runtime-1", "Config": {"Labels": labels}}]),
                                                      "stderr": ""}
        self.assertIn("does not carry this instance's Authority label", self.refused())

    def test_unreadable_logs_are_not_removed(self):
        self.engine.broken["logs", "runtime-1"] = {"status": 1, "stdout": "", "stderr": "log driver none\n"}
        self.assertIn("its logs could not be read (log driver none)", self.refused())

    def test_a_fifo_where_the_log_goes_refuses_at_once(self):
        os.mkfifo(self.room() / force_stop.ENGINE_LOG)
        self.assertIn("runtime-1: its logs could not be saved (", self.refused())

    def test_a_stack_process_left_unstopped_is_not_done_and_the_same_id_finishes(self):
        self.unresolved = 1
        with self.assertRaises(force_stop.ForceStopRefusal) as raised:
            self.force()
        self.assertIn("done only once that process is stopped", str(raised.exception))
        self.assertEqual(self.engine.containers, {})
        self.unresolved = 0
        code, out = self.force()
        self.assertEqual(code, 0, out)
        self.assertIn("already interrupted " + running.ATTEMPT, out)
        self.assertIn("already done", self.force()[1])

    def test_a_replay_after_execution_resumed_is_refused_before_removing_anything(self):
        self.engine.down = True
        with self.assertRaises(force_stop.ForceStopRefusal):
            self.force()
        self.engine.down = False
        admission_drain.resume_execution(self.jobs, self.owner, operation_id="resume", instance_id=self.jobs.authority_uuid,
                                         epoch=1)
        with self.assertRaises(force_stop.ForceStopRefusal) as raised:
            self.force()
        self.assertIn("execution was resumed after force stop force-1", str(raised.exception))
        again = exits_of(raised.exception)[0]["command"]
        self.assertNotEqual(again[again.index("--request-id") + 1], "force-1")
        self.assertIn("runtime-1", self.engine.containers)
        self.assertEqual(self.stopped, [self.places["state"]])

    def test_a_hard_link_where_the_log_goes_is_never_written_through(self):
        other = Path(self._root.name) / "another.log"
        other.write_text("another log\n")
        os.link(other, self.room() / force_stop.ENGINE_LOG)
        self.assertIn("runtime-1: its logs could not be saved (not a regular file with one link", self.refused())
        self.assertEqual(other.read_text(), "another log\n")

    def test_a_retry_after_a_later_failure_keeps_the_first_removals_log_place(self):
        self.engine.add("runtime-x", self.labels, "unattributed\n")
        self.engine.broken["logs", "runtime-x"] = {"status": 1, "stdout": "", "stderr": "log driver none\n"}
        with self.assertRaises(force_stop.ForceStopRefusal):
            self.force()
        self.assertNotIn("runtime-1", self.engine.containers)
        held = interruption.of(self.store, running.ATTEMPT)
        self.assertEqual(held["evidence"]["engine_logs"], ["logs/attempts/" + running.ATTEMPT + "/engine.log"])
        del self.engine.broken["logs", "runtime-x"]
        code, out = self.force()
        self.assertEqual(code, 0, out)
        self.assertEqual(interruption.of(self.store, running.ATTEMPT), held)
        self.assertIn("recorded 1 attempt(s) interrupted", self.force()[1])

    def test_a_crash_between_the_epoch_and_the_journal_then_a_resume_is_refused(self):
        admission_drain.prepare_stop(self.jobs, self.owner, operation_id=force_stop.epoch_operation("force-1"),
                                     instance_id=self.jobs.authority_uuid, reason="force stop: host reboot")
        admission_drain.resume_execution(self.jobs, self.owner, operation_id="resume", instance_id=self.jobs.authority_uuid,
                                         epoch=1)
        with self.assertRaises(force_stop.ForceStopRefusal) as raised:
            self.force()
        self.assertIn("execution was resumed after force stop force-1", str(raised.exception))
        self.assertIn("runtime-1", self.engine.containers)
        self.assertEqual(self.stopped, [])

    def test_the_again_exit_keeps_a_dash_reason_one_word(self):
        found = force_stop.again(self.places, "-outage", "force-1")["command"]
        self.assertIn("--reason=-outage", found)


class AnyFirstStartMarksAnOrphanInterrupted(Instance):
    """A stop by an earlier release (no force stop): the records show the attempt running, Docker has no container."""

    def first_start(self):
        out = io.StringIO()
        return force_stop.first_start(self.store, run=self.engine, places=self.places, stream=out), out.getvalue()

    def test_an_attempt_whose_container_docker_lacks_is_interrupted(self):
        del self.engine.containers["runtime-1"]
        done, out = self.first_start()
        self.assertEqual(done, [running.ATTEMPT])
        self.assertTrue(out.startswith(stack.FIRST_START + "interrupted attempt " + running.ATTEMPT), out)
        held = interruption.of(self.store, running.ATTEMPT)
        self.assertEqual(held["cause"], interruption.ABSENT_AT_START)
        self.assertEqual(held["evidence"], {"attempt_log_room": "logs/attempts/" + running.ATTEMPT})
        # Asked again (a restart), nothing more is recorded.
        self.assertEqual(self.first_start()[0], [])

    def test_a_container_docker_still_has_is_left_running(self):
        self.assertEqual(self.first_start()[0], [])
        self.assertIsNone(interruption.of(self.store, running.ATTEMPT))

    def test_dockers_no_such_object_sentence_counts(self):
        del self.engine.containers["runtime-1"]
        honest = self.engine.__call__

        def object_form(argv, *, seconds=None):
            answer = honest(argv, seconds=seconds)
            return dict(answer, stderr="Error: No such object: runtime-1\n") if argv[1] == "inspect" else answer
        done = force_stop.first_start(self.store, run=object_form, places=self.places, stream=io.StringIO())
        self.assertEqual(done, [running.ATTEMPT])

    def test_only_the_exact_absence_sentence_counts(self):
        del self.engine.containers["runtime-1"]
        honest = self.engine.__call__

        def near_miss(argv, *, seconds=None):
            answer = honest(argv, seconds=seconds)
            return dict(answer, stderr=answer["stderr"].rstrip("\n") + " (while the daemon restarts)\n")
        done = force_stop.first_start(self.store, run=near_miss, places=self.places, stream=io.StringIO())
        self.assertEqual(done, [])
        self.assertIsNone(interruption.of(self.store, running.ATTEMPT))


class AnInterruptedAttemptOffersItsExits(unittest.TestCase):
    """`held_for_owner` (status, the TUI, `job decisions` and the deploy refusals read it): resume, replace, cancel."""

    def stage(self, **interrupted):
        held = dict({"schema": interruption.SCHEMA, "attempt_id": "attempt-1", "cause": interruption.FORCE_STOP,
                     "reason": "host reboot"}, **interrupted)
        return {"stage_id": "run-a/implementation", "kind": "implementation", "attempt_id": "attempt-1", "state": "running",
                "runtime": {"runtime_id": "runtime-1", "execution_runtime": "running", "interrupted": held}}

    def job(self, **more):
        return dict({"job_id": "run-a", "host": {"work_id": "0AB"}, "stages": []}, **more)

    def test_resume_replace_and_cancel(self):
        act = job_observation.held_for_owner(self.stage(), self.job(), {"attempt_id": "attempt-1"}, instance="I")
        self.assertTrue(act["reason"].startswith("interrupted by operator force stop: host reboot; resume its provider session"),
                        act["reason"])
        # Job 0FE: replace-run needs an ended Run, so Replace follows the cancel (as a live failed review's does).
        self.assertEqual([one[0] for one in act["exits"]], ["Resume", "Cancel", "Replace"])
        self.assertEqual(act["exits"][0][1], ["run", "start-phase", "run-a", "--instance", "I", "--phase", "implementation",
                                              "--request-id", "<stable-operation-id>"])
        self.assertEqual(act["exits"][2][1][:3], ["job", "replace-run", "0AB"])
        self.assertIn("--expect-run", act["exits"][2][1])
        self.assertEqual(act["exits"][2][2], job_observation.REPLACE_ENDED)

    def test_a_first_start_interruption_says_its_cause(self):
        act = job_observation.held_for_owner(self.stage(cause=interruption.ABSENT_AT_START, reason=None), self.job(),
                                             {"attempt_id": "attempt-1"})
        self.assertTrue(act["reason"].startswith("interrupted by runtime absent at first start; "), act["reason"])

    def test_another_attempts_record_or_a_cancelled_run_offers_nothing_here(self):
        self.assertIsNone(job_observation.held_for_owner(self.stage(attempt_id="attempt-0"), self.job(), {"attempt_id": "attempt-1"}))
        self.assertIsNone(job_observation.held_for_owner(self.stage(), self.job(cancellation={"state": "requested"}),
                                                         {"attempt_id": "attempt-1"}))


class TheStopActsOnThisBootsProcessesOnly(unittest.TestCase):
    """`stack.ownership`: the recorded incarnation is boot id and kernel start time."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="v12-force-stop-boot-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.child = subprocess.Popen(["sleep", "60"])
        self.addCleanup(lambda: (self.child.poll() is None and self.child.kill(), self.child.wait()))
        self.record = {"schema": stack.SCHEMA, "name": stack.MANAGER, "pid": self.child.pid,
                       "started_at": stack.started_at(self.child.pid)}

    def test_a_record_from_another_boot_signals_nothing(self):
        stack.write_record(self.root, stack.MANAGER, dict(self.record, boot_id="another-boot"))
        self.assertEqual(stack.ownership(stack.read_record(self.root, stack.MANAGER)), stack.GONE)
        out = io.StringIO()
        self.assertEqual(stack.stop(self.root, stream=out, grace=1), 0)
        self.assertIn("not running: manager", out.getvalue())
        time.sleep(0.1)
        self.assertIsNone(self.child.poll(), "a process named by another boot's record was signalled")

    def test_this_boots_record_and_an_earlier_releases_record_are_stopped(self):
        self.assertIsNotNone(stack.boot_id())
        for record in (dict(self.record, boot_id=stack.boot_id()), dict(self.record)):
            self.assertEqual(stack.ownership(record), stack.LIVE)
        stack.write_record(self.root, stack.MANAGER, dict(self.record, boot_id=stack.boot_id()))
        out = io.StringIO()
        stack.stop(self.root, stream=out, grace=5)
        self.child.wait(timeout=10)
        self.assertIn("stopped: manager pid " + str(self.child.pid), out.getvalue())

    def test_a_malformed_boot_id_is_unknown(self):
        self.assertEqual(stack.ownership(dict(self.record, boot_id=7)), stack.UNKNOWN)

    def test_a_recorded_boot_id_this_boot_cannot_read_its_own_of_is_unknown(self):
        original = stack.BOOT_ID
        stack.BOOT_ID = str(self.root / "no-boot-id")
        self.addCleanup(setattr, stack, "BOOT_ID", original)
        self.assertEqual(stack.ownership(dict(self.record, boot_id="any-boot")), stack.UNKNOWN)
        self.assertEqual(stack.ownership(dict(self.record)), stack.LIVE)


class TheCommandTakesItsWords(unittest.TestCase):

    def test_reason_without_force_is_refused(self):
        out = io.StringIO()
        code = force_stop.main(argparse.Namespace(force=False, reason="x", request_id=None, instance=None), stream=out)
        self.assertEqual(code, 2)
        self.assertIn("belong to `instance stop --force`", out.getvalue())

    def test_force_needs_an_instance(self):
        with tempfile.TemporaryDirectory(prefix="v12-force-stop-root-") as root:
            out = io.StringIO()
            code = stack.main(["--root", root, "stop", "--force", "--reason", "x", "--request-id", "r-1"], stream=out,
                              environ={}, dispatched=False)
        self.assertEqual(code, 2)
        self.assertIn("needs --instance", out.getvalue())


if __name__ == "__main__":
    unittest.main()
