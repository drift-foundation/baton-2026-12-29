"""02T — the projection is regenerated only on new events.

SIMULATION LABEL. Real Job store, the real sweep/status derivations and the
real change-keyed caches; the provider/engine side is the deterministic
`FakeOperations` fixture, extended here so that every simulated event also
moves a real SQLite watermark -- exactly as every production event moves the
control store's. No live engine or provider is touched.

WHAT IS PROVED:

  * an unchanged store costs ~nothing: across many idle sweeps the retained
    snapshot is reused, no canonical observation is re-acquired, and the
    sweep's work does not grow with history;
  * every event kind invalidates: a submission, an admission, a claim, a
    canonical offer ending, a runtime attach, an exchange answer, a frozen
    output and an engine refresh each reach the very next sweep's projection
    and the very next status document;
  * a LIVE attempt is never cached: a runtime observed `running` is
    re-observed on every derivation even when no store changed, because its
    exchange moves through files no watermark covers;
  * the retained entry holds NO clock-derived value (owner ruling
    2026-12-14): `controls` is computed on every read and never retained, a
    deadline reached between ticks of an unchanged store is reached on the
    next read, and the trusted-clock watermark is read LIVE from the store
    on every read -- the sweep's discounted advance is never served from the
    detached copy's retained row (the reviewer's NOW+1000/NOW+500 rollback
    reproduction);
  * the serving inbox tick delivers only where a process can read: a
    `quiescent` or `destroyed` runtime's launch is not re-adopted, so the
    idle tick does not grow with finished history, while `running`,
    `start-requested` and `uncertain` runtimes keep receiving;
  * the idle-tick acceptance bound holds on the acceptance shape (~100
    Works/50 Jobs, no activity): the idle tick is bounded and performs no
    re-derivation at all. The STATUS acceptance bound is measured on the real
    detached status CLI read path in
    `tests.tools.test_offline_job_status.AcceptanceShapeStatusRead`, per the
    same ruling.
"""

import os
import sqlite3
import time
import unittest
from uuid import uuid4

from baton_v12.job_manager import projection, projection_cache, status, sweep
from baton_v12.job_manager.episodes import identities

from tests.job_manager.fixtures import admitted_submit as submit

if __package__:
    from .fixtures import (NOW, SOON, LATER, FakeOperations, JobManagerCase,
                           acceptance_fixture, job, stage, submission)
else:
    from fixtures import (NOW, SOON, LATER, FakeOperations, JobManagerCase,
                          acceptance_fixture, job, stage, submission)


class _Marked:
    """A real SQLite watermark the fake moves on every simulated event."""

    def __init__(self, path):
        self._connection = sqlite3.connect(path, isolation_level=None)
        self._connection.execute("CREATE TABLE IF NOT EXISTS marks (n)")
        # 0HI: and a control store's attempts table, empty: no runtime row the serving gate's live-attempt mark
        # reads (`attempts._live_attempt_ids`); a fake runtime lives at the provider boundary only.
        self._connection.execute("CREATE TABLE IF NOT EXISTS attempts (runtime_attempt_id, execution_runtime)")

    def close(self):
        self._connection.close()

    def bump(self):
        self._connection.execute("INSERT INTO marks (n) VALUES (1)")


class WatermarkedFake(FakeOperations):
    """`FakeOperations` whose every configured event moves the watermark.

    In production every provider/engine event is journalled in the control
    store before a projection can see it; the fake records events in plain
    dictionaries, so this wrapper moves a real store's watermark beside each
    one. The observation cache is the production class over that store.
    """

    def __init__(self, marked):
        super().__init__()
        self.marked = marked
        self.observation_cache = projection_cache.ObservationCache(marked)
        self.observe_count = 0

    def observe(self, stage):
        self.observe_count += 1
        return super().observe(stage)

    def _bumped(self, name, *args, **kwargs):
        result = getattr(super(), name)(*args, **kwargs)
        self.marked.bump()
        return result

    def observed(self, *args, **kwargs):
        return self._bumped("observed", *args, **kwargs)

    def frozen(self, *args, **kwargs):
        return self._bumped("frozen", *args, **kwargs)

    def commanded(self, *args, **kwargs):
        return self._bumped("commanded", *args, **kwargs)

    def canonical_state(self, *args, **kwargs):
        return self._bumped("canonical_state", *args, **kwargs)

    def starts(self, *args, **kwargs):
        return self._bumped("starts", *args, **kwargs)

    def refreshed(self, *args, **kwargs):
        return self._bumped("refreshed", *args, **kwargs)


class CacheCase(JobManagerCase):

    def setUp(self):
        super().setUp()
        self.jobs = self.store()
        self.marked = _Marked(os.path.join(self.root, "marks.sqlite3"))
        self.addCleanup(self.marked.close)
        self.acts = WatermarkedFake(self.marked)

    def state_of(self, stage_id):
        held = projection.stage_states(self.jobs, self.acts)
        return held[stage_id]["state"]

    def status_state(self, stage_id):
        document = status(self.jobs, self.acts, observed_at=NOW)
        return {stage["stage_id"]: stage["state"]
                for one in document["jobs"] for stage in one["stages"]}[
            stage_id]


class EveryEventKindInvalidates(CacheCase):
    """Each simulated provider/engine event reaches the next tick's reads."""

    def test_lifecycle_events_each_reach_the_next_sweep_and_status(self):
        gated = job("job-a", stages=[
            stage("implementation"),
            stage("review", depends_on=[{"job_id": "job-a",
                                         "kind": "implementation"}])])
        # EVENT: a submission. The store moved, so the first derivation sees
        # the new Job at once.
        submit(self.jobs, submission(jobs=[gated]))
        self.assertEqual(self.state_of("job-a/implementation"), "queued")
        # EVENT: the admission (sweep act; writes this store's receipt).
        sweep(self.jobs, self.acts, now=NOW)
        self.assertEqual(self.state_of("job-a/implementation"), "offered")
        self.assertEqual(self.status_state("job-a/implementation"), "offered")
        # EVENT: the canonical claim, recorded by the manager (fake journal
        # plus watermark) and adopted by the next sweep.
        offer_id, attempt_id = identities(self.jobs.authority_uuid,
                                          "job-a/implementation", 1)
        self.acts.committed("claim", offer_id, {"offer_id": offer_id,
                                                "state": "claimed"})
        self.acts.observed("job-a/implementation", claimed_by=True)
        sweep(self.jobs, self.acts, now=NOW)
        self.assertEqual(self.state_of("job-a/implementation"), "claimed")
        # EVENT: the runtime attach (engine).
        self.acts.observed("job-a/implementation", claimed_by=True,
                           runtime={"attempt_id": attempt_id,
                                    "runtime_id": "runtime-1",
                                    "execution_runtime": "running",
                                    "cleanup": None, "assignment": None})
        self.assertEqual(self.state_of("job-a/implementation"), "starting")
        # EVENT: the exchange answer (provider).
        self.acts.commanded("job-a/implementation", state="answered")
        self.assertEqual(self.state_of("job-a/implementation"), "answering")
        # EVENT: the frozen output (provider ending; cleanup settled).
        self.acts.frozen("job-a/implementation", "completed")
        self.assertEqual(self.state_of("job-a/implementation"), "completed")
        self.assertEqual(self.status_state("job-a/implementation"),
                         "completed")
        # ...and the dependent gate opens on the very next sweep.
        report = sweep(self.jobs, self.acts, now=SOON)
        self.assertIn(("admit", "job-a/review"), self.acts.calls)
        self.assertEqual(self.state_of("job-a/review"), "offered")

    def test_a_canonical_offer_ending_reaches_the_next_sweep(self):
        submit(self.jobs, submission(jobs=[job("job-c")]))
        sweep(self.jobs, self.acts, now=NOW)
        offer_id, attempt_id = identities(self.jobs.authority_uuid,
                                          "job-c/implementation", 1)
        # EVENT: the canonical store ends the offer (a replaceable ending).
        self.acts.canonical_state(offer_id, attempt_id,
                                  "abandoned-after-restart")
        sweep(self.jobs, self.acts, now=SOON)
        # The ended episode was recorded and replaced on that same tick.
        from baton_v12.job_manager import episodes
        history = episodes.episodes_of(self.jobs, "job-c/implementation")
        self.assertEqual([one["ended_state"] for one in history][:1],
                         ["abandoned-after-restart"])
        self.assertEqual(len(history), 2)

    def test_an_engine_refresh_reaches_the_projection(self):
        submit(self.jobs, submission(jobs=[job("job-d")]))
        sweep(self.jobs, self.acts, now=NOW)
        offer_id, attempt_id = identities(self.jobs.authority_uuid,
                                          "job-d/implementation", 1)
        self.acts.committed("claim", offer_id, {"offer_id": offer_id,
                                                "state": "claimed"})
        self.acts.observed("job-d/implementation", claimed_by=True,
                           runtime={"attempt_id": attempt_id,
                                    "runtime_id": "runtime-d",
                                    "execution_runtime": "running",
                                    "cleanup": None, "assignment": None})
        self.acts.commanded("job-d/implementation", state="working")
        self.assertEqual(self.state_of("job-d/implementation"), "running")
        # EVENT: the engine reports the runtime gone (fake engine refresh).
        self.acts.refreshed("job-d/implementation", "quiescent")
        sweep(self.jobs, self.acts, now=SOON)
        self.assertEqual(self.state_of("job-d/implementation"), "exceptional")


class LiveAttemptsAreNeverCached(CacheCase):

    def test_a_running_attempt_is_reobserved_without_any_store_change(self):
        submit(self.jobs, submission(jobs=[job("job-e")]))
        sweep(self.jobs, self.acts, now=NOW)
        offer_id, attempt_id = identities(self.jobs.authority_uuid,
                                          "job-e/implementation", 1)
        self.acts.committed("claim", offer_id, {"offer_id": offer_id,
                                                "state": "claimed"})
        self.acts.observed("job-e/implementation", claimed_by=True,
                           runtime={"attempt_id": attempt_id,
                                    "runtime_id": "runtime-e",
                                    "execution_runtime": "running",
                                    "cleanup": None, "assignment": None})
        projection.stage_states(self.jobs, self.acts)
        before = self.acts.observe_count
        projection.stage_states(self.jobs, self.acts)
        self.assertGreater(self.acts.observe_count, before,
                           "a running attempt must be re-observed on every "
                           "derivation; its exchange moves through files no "
                           "store watermark covers")
        # The same attempt, quiescent with a settled cleanup, IS reused.
        self.acts.frozen("job-e/implementation", "completed")
        projection.stage_states(self.jobs, self.acts)
        settled = self.acts.observe_count
        projection.stage_states(self.jobs, self.acts)
        self.assertEqual(self.acts.observe_count, settled)


class IntegrationObservationsAreNeverCached(unittest.TestCase):
    """04I: an integration stage's observation also reads the integration
    coordinator and the Authority, which the control-store watermark does not
    cover. A model-free import completes there with no control-store write, so
    a cached quiet answer would hide the completion; a worker stage's quiet
    answer is still reused."""

    def test_an_integration_stage_is_reobserved_on_an_unchanged_control_store(self):
        import tempfile
        with tempfile.TemporaryDirectory() as root:
            control = _Marked(os.path.join(root, "marks.db"))
            self.addCleanup(control.close)
            control.bump()
            cache = projection_cache.ObservationCache(control)
            quiet = {"runtime": None, "exchange": None, "integration": None}
            for kind, expected in (("integration", 2), ("implementation", 1)):
                acquired = []
                stage = {"stage_id": "job-a/" + kind, "episode": 1, "attempt_id": "attempt-" + kind,
                         "offer_id": "offer-" + kind, "kind": kind}
                for _ in range(2):
                    cache.observed(stage, lambda: acquired.append(1) or dict(quiet))
                self.assertEqual(len(acquired), expected, kind)


class AnEndedRuntimeReadsNoInbox(CacheCase):
    """02T: the serving inbox tick delivers only where a process can read.

    `StageExecution._inbox_tick` re-adopts an attempt's launch to write inbox
    pages into its exchange. A `quiescent` or `destroyed` runtime has no
    process left to fetch them, and re-adopting every finished attempt's
    launch (manifest digests included) made the idle tick's cost proportional
    to history rather than to activity. An `uncertain` runtime keeps
    receiving: a container this manager cannot see may still be reading. The
    stores and the live episode are real; the allocation and runtime rows are
    the control store's seam, supplied here directly.
    """

    def test_only_a_runtime_a_process_can_read_receives_delivery(self):
        from types import SimpleNamespace
        from unittest import mock
        from tools import stage_execution

        submit(self.jobs, submission(jobs=[job("job-i")]))
        sweep(self.jobs, self.acts, now=NOW)
        worker = mock.Mock()
        worker._adopted.return_value = None
        composed = stage_execution.StageExecution(
            None, authority=None, integration=None,
            workers=[{"worker_id": "worker-1",
                      "operations": SimpleNamespace(_worker=worker)}],
            given={},
            deployment=SimpleNamespace(jobs=self.jobs, control=object(),
                                       publication=None,
                                       integration_profile=None))

        live = {row[0] for row in self.jobs._connection.execute(
            "SELECT attempt_id FROM episodes WHERE ended_state IS NULL")}
        self.assertTrue(live)

        visited = []

        def adoptions(runtime, readable=live):
            worker._adopted.reset_mock()
            with mock.patch.object(stage_execution, "inbox_readable_attempts",
                                   return_value=set(readable)), \
                 mock.patch.object(stage_execution, "allocation_of",
                                   return_value={"worker_id": "worker-1"}), \
                 mock.patch.object(stage_execution, "runtime_axes_of",
                                   side_effect=lambda *_: visited.append(1) or runtime), \
                 mock.patch.object(stage_execution, "attempt_runtime_of",
                                   side_effect=AssertionError("047b: the inbox tick composes no attribution diagnostic")):
                composed._inbox_tick()
            return worker._adopted.call_count

        def runtime(word):
            return {"runtime_id": "runtime-1", "execution_runtime": word,
                    "cleanup": None, "assignment": None}

        for word, delivered in (("running", 1), ("start-requested", 1),
                                ("uncertain", 1), ("quiescent", 0),
                                ("destroyed", 0)):
            with self.subTest(execution_runtime=word):
                self.assertEqual(adoptions(runtime(word)), delivered)
        # The prior skips are kept: no runtime row, and no started runtime.
        self.assertEqual(adoptions(None), 0)
        self.assertEqual(adoptions(dict(runtime("running"),
                                        runtime_id=None)), 0)
        # 047b: ONLY ATTEMPTS WITH POSSIBLE INBOX WORK ARE VISITED. When the
        # control store names no readable runtime, no stage is visited at all.
        visited.clear()
        self.assertEqual(adoptions(runtime("running"), readable=()), 0)
        self.assertEqual(adoptions(runtime("running"), readable={"attempt-elsewhere"}), 0)
        self.assertEqual(visited, [])


class IdleCostIsProportionalToChange(CacheCase):
    """The acceptance shape: ~100 Works/50 Jobs, no activity."""

    def test_idle_sweeps_reuse_the_snapshot_and_every_observation(self):
        acceptance_fixture(self)
        sweep(self.jobs, self.acts, now=NOW)
        retained = getattr(self.jobs, "_projection_snapshot_cache")
        kept = retained["snapshot"]
        # THE RETAINED ENTRY HOLDS NO CLOCK-DERIVED VALUE (owner ruling
        # 2026-12-14): the control evaluations are computed per read and
        # travel only on the returned copy.
        self.assertNotIn("controls", kept)
        self.assertNotIn("now", retained)
        observed = self.acts.observe_count
        # 05P/04L: PROCESS CPU TIME, because the bound below is a CPU bound;
        # wall-clock time also measured the host's load and failed under it.
        started = time.process_time()
        rounds = 20
        for _ in range(rounds):
            sweep(self.jobs, self.acts, now=NOW)
        elapsed = (time.process_time() - started) / rounds
        # NO RE-DERIVATION AT ALL: the snapshot object is the retained one and
        # not one canonical observation was re-acquired across 20 idle ticks.
        self.assertIs(getattr(self.jobs, "_projection_snapshot_cache")
                      ["snapshot"], kept)
        self.assertEqual(self.acts.observe_count, observed)
        # The acceptance CPU bound, with margin for a loaded CI host: under
        # 2% of a 5-second tick is 0.1 s; an idle tick that re-derived would
        # cost this fixture far more than that.
        self.assertLess(elapsed, 0.1,
                        "an idle tick must cost ~nothing; measured %.3fs"
                        % elapsed)

    def test_one_event_updates_status_within_one_tick(self):
        # The status TIMING acceptance is deliberately not asserted here: a
        # warmed in-process projection is not the measured surface (owner
        # ruling 2026-12-14). The bound lives on the real detached status CLI
        # read path in tests.tools.test_offline_job_status.
        acceptance_fixture(self)
        sweep(self.jobs, self.acts, now=NOW)
        document = status(self.jobs, self.acts, observed_at=NOW)
        self.assertEqual(len(document["jobs"]), 50)
        self.assertEqual(
            {stage["state"] for one in document["jobs"]
             for stage in one["stages"]}, {"completed"})
        # ONE NEW EVENT -- a canonical offer expiry -- reaches the next tick.
        offer_id, attempt_id = identities(self.jobs.authority_uuid,
                                          "job-007/review", 1)
        self.acts.canonical_state(offer_id, attempt_id, "expired")
        sweep(self.jobs, self.acts, now=SOON)
        after = status(self.jobs, self.acts, observed_at=SOON)
        held = {stage["stage_id"]: stage for one in after["jobs"]
                for stage in one["stages"]}
        self.assertEqual(held["job-007/review"]["episodes"][0]["ended_state"],
                         "expired")

    def test_a_deadline_is_reached_on_an_unchanged_store(self):
        """Time-triggered facts are never served stale from the cache."""
        from tests.job_manager.test_job_control import JOB_SECONDS, at, controlled
        submit(self.jobs, controlled("job-t"))
        sweep(self.jobs, self.acts, now=NOW)
        snapshot = projection.materialized(self.jobs)
        evaluation = snapshot["controls"]["job-t"]
        self.assertIsNotNone(evaluation)
        deadline = evaluation["job"]["deadline_at"]
        self.assertFalse(evaluation["job"]["reached"])
        # No store write happens between the two reads; only the clock moves
        # past the deadline. The cache HIT is proved by the shared retained
        # members (each read returns its own copy, carrying evaluations the
        # retained entry never holds), and the evaluation at the later
        # instant reaches the deadline.
        self.instants.append(at(JOB_SECONDS + 60))
        again = projection.materialized(self.jobs)
        self.assertIsNot(again, snapshot)
        for member in ("stages", "jobs", "owned", "store"):
            self.assertIs(again[member], snapshot[member])
        self.assertNotIn(
            "controls",
            getattr(self.jobs, "_projection_snapshot_cache")["snapshot"])
        self.assertTrue(again["controls"]["job-t"]["job"]["reached"])
        self.assertFalse(snapshot["controls"]["job-t"]["job"]["reached"])

    def test_a_watermark_advance_is_read_live_on_a_cache_hit(self):
        """The reviewer's reproduction (owner ruling 2026-12-14): advance
        the trusted-clock watermark to NOW+1000 with the sweep's own
        discounted write, then read at NOW+500. The discount keeps the
        retained snapshot valid while its detached `meta` row still says
        NOW, so an evaluation against the detached row would call the
        rolled-back clock trusted; the cached read must instead answer
        exactly the live evaluation -- `uncertain` against the NOW+1000
        watermark -- because the watermark is read live on every read."""
        from baton_v12.job_manager import job_control
        from tests.job_manager.test_job_control import at, controlled
        submit(self.jobs, controlled("job-w"))
        sweep(self.jobs, self.acts, now=NOW)
        kept = getattr(self.jobs, "_projection_snapshot_cache")["snapshot"]
        # THE SWEEP'S OWN ADVANCE, exactly `manager._control`'s call: the
        # store watermark (0E3: the facts mark) does not move, so the next read
        # is a cache HIT over a detached copy whose watermark row is behind.
        self.assertEqual(job_control.observe(self.jobs, at(1000)), at(1000))
        self.assertEqual(job_control.watermark_in(kept["store"]._connection),
                         NOW)
        self.instants.append(at(500))
        held = projection.materialized(self.jobs)
        for member in ("stages", "jobs", "owned", "store"):
            self.assertIs(held[member], kept[member])
        live = job_control.evaluate(self.jobs._connection, "job-w", at(500))
        self.assertEqual(live["timing"], "uncertain")
        self.assertEqual(live["watermark"], at(1000))
        self.assertEqual(held["controls"]["job-w"], live)


if __name__ == "__main__":
    unittest.main()


class AManualBudgetIsEvaluatedPerRead(CacheCase):
    """0E3: a store holding a MANUAL Job keeps its retained snapshot (it used
    to be re-derived on every read, closed MANUAL Jobs included). The MANUAL
    wall budget and each phase's selection are clock-derived and evaluated
    per read, never retained, so a budget running out between two reads of an
    unchanged store is expired on the cache hit."""

    def test_the_cache_hit_reads_the_budget_at_its_own_instant(self):
        from baton_v12.job_manager import manual
        from tests.job_manager.fixtures import admitted_manual, research_phase
        from tests.job_manager.test_job_control import at
        admitted_manual(self.jobs, "research", {"scope": ["docs"], "wall_seconds": 20})
        research_phase(self.jobs, "research", "routing")
        manual.start_phase(self.jobs, "research", "routing")      # selected at NOW: the budget ends at NOW + 20 s
        submit(self.jobs, submission(jobs=[job("job-a")]))
        execution = manual.execution_job_id("research", "routing")
        # The selected phase's execution stage (its submission needs the host lineage this case has not):
        # one owned entry naming it, beside the store's real ones.
        executing = {"stage": {"job_id": execution, "stage_id": execution + "/research"}, "manual_phase": None}

        def read(seconds):
            self.instants.append(at(seconds))
            held = projection.materialized(self.jobs)
            self.assertTrue(all(entry["manual_phase"] is None for entry in held["owned"].values()), "no stage executes a phase")
            snapshot = dict(getattr(self.jobs, "_projection_snapshot_cache")["snapshot"])
            snapshot["owned"] = dict(snapshot["owned"], executing=executing)
            phase = projection_cache.evaluated_manual(snapshot, self.jobs._now(), self.jobs)["owned"]["executing"]["manual_phase"]
            return held, phase, held["manual_jobs"][0]["budget"]
        held, phase, budget = read(5)
        retained = getattr(self.jobs, "_projection_snapshot_cache")["snapshot"]
        self.assertEqual((phase["expired"], budget["expired"], budget["remaining_seconds"]), (False, False, 15))
        self.assertEqual((phase["job_id"], phase["phase"], phase["state"], phase["timing"]), ("research", "routing", "selected", "trusted"))
        self.assertNotIn("manual_jobs", retained, "nothing clock-derived is retained")
        self.assertIsNone(executing["manual_phase"], "a fresh entry per read, the retained one untouched")
        held, phase, budget = read(25)
        self.assertIs(getattr(self.jobs, "_projection_snapshot_cache")["snapshot"], retained, "the unchanged store's cache hit")
        self.assertEqual((phase["expired"], budget["expired"], budget["remaining_seconds"]), (True, True, 0))
        self.assertEqual(held["manual_jobs"], manual.snapshot(self.jobs, at(25)), "the hit is the fresh derivation")


def grow_journal(store, size, job_id):
    """Grow `store`'s journal by `size` real rows: dispatch intents/ends and inbox `fetched` records."""
    from baton_v12.job_manager import admission_drain, worker_inbox
    from baton_v12.job_manager.store import job_signature
    for n in range(size // 4):
        intent = admission_drain.begin_effect(store, dict(attempt_id="old-%d" % n, job_id="job-old"), "admit")
        admission_drain.end_effect(store, intent)
    for n in range(size // 2):
        operands = dict(job_id=job_id, attempt_id="old-%d" % n, last_sequence=1)
        store.transact("fetched-%d" % n, worker_inbox.FETCHED, job_signature(worker_inbox.FETCHED, operands), lambda _, one=operands: one)


class JournalScansAreKeyedOnTheWatermark(JobManagerCase):
    """047: whole-journal scans decode once per store CHANGE.

    SIMULATION LABEL: real Job store and real sweep, poll predicates and
    status derivation; FakeOperations stands in for the provider/engine side.
    The journal is grown with real dispatch intents/ends and real inbox
    `fetched` records. Cost is counted as JSON decodes, which is what grew.
    """

    def grown(self, size):
        import json as _json
        from baton_v12.job_manager import admission_drain, worker_inbox
        from baton_v12.job_manager.store import job_signature
        self.job_path = os.path.join(self.root, "jobs-%d.sqlite3" % size)
        store = self.store()
        operations = FakeOperations()
        submit(store, submission(jobs=[job("job-a")]))
        sweep(store, operations, now=NOW)
        grow_journal(store, size, "job-a")
        return store, operations, _json

    def poll(self, store):
        from baton_v12.job_manager import admission_drain, owner_phase_start, owner_settlement, recovery_admission
        return (admission_drain.pending_effects(store), owner_phase_start.queued(store),
                owner_settlement.queued(store), recovery_admission.pending(store))

    def idle_decodes(self, size):
        from unittest import mock
        store, operations, json_module = self.grown(size)
        loads = json_module.loads
        for _ in range(2):  # warm: the first derivations after growth decode once
            sweep(store, operations, now=LATER)
            self.poll(store)
            status(store, operations, observed_at=LATER)
        counted = []
        with mock.patch("json.loads", side_effect=lambda *a, **k: counted.append(1) or loads(*a, **k)):
            for _ in range(3):
                sweep(store, operations, now=LATER)
                for _ in range(5):
                    self.poll(store)
                status(store, operations, observed_at=LATER)
        return len(counted), store

    def test_idle_tick_poll_and_status_cost_stays_flat_as_the_journal_grows(self):
        small, _ = self.idle_decodes(500)
        large, _ = self.idle_decodes(5000)
        self.assertLess(large, small + 50, "idle decodes grew with the journal: %d at 500 ops, %d at 5000" % (small, large))

    def test_a_single_new_event_is_seen_on_the_next_call(self):
        from baton_v12.job_manager import admission_drain, main_thread, worker_inbox
        from baton_v12.job_manager.store import job_signature
        _, store = self.idle_decodes(500)
        settled = admission_drain.pending_effects(store)
        intent = admission_drain.begin_effect(store, dict(attempt_id="new-1", job_id="job-new"), "admit")
        self.assertEqual([one["operation_id"] for one in admission_drain.pending_effects(store)],
                         [one["operation_id"] for one in settled] + [intent["operation_id"]])
        admission_drain.end_effect(store, intent)
        self.assertEqual(admission_drain.pending_effects(store), settled)
        # A write by ANOTHER connection (a CLI process) is seen too.
        before = worker_inbox.fetched_of(store, "job-a", "new-attempt")
        self.assertIsNone(before)
        other = self.store(incarnation="cli")
        operands = dict(job_id="job-a", attempt_id="new-attempt", last_sequence=7)
        other.transact("fetched-new", worker_inbox.FETCHED, job_signature(worker_inbox.FETCHED, operands), lambda _: operands)
        self.assertEqual(worker_inbox.fetched_of(store, "job-a", "new-attempt"), 7)
        # Callers own their copies: mutating an answer never changes the next one.
        main_thread._records(store, worker_inbox.FETCHED, "job-a").clear()
        self.assertTrue(main_thread._records(store, worker_inbox.FETCHED, "job-a"))

    def test_the_serving_poll_runs_its_predicates_only_after_the_store_moves(self):
        from tools.job_manager import _QuietPoll
        store = self.store()
        calls = []
        poll = _QuietPoll(store, lambda: calls.append(1) or False)
        for _ in range(10):
            self.assertFalse(poll())
        self.assertEqual(len(calls), 1)
        other = self.store(incarnation="cli")
        submit(other, submission(jobs=[job("job-z")]))
        self.assertFalse(poll())
        self.assertEqual(len(calls), 2)
        found = _QuietPoll(store, lambda: calls.append(1) or True)
        self.assertTrue(found())
        self.assertTrue(found())  # a true answer is never remembered
        self.assertEqual(len(calls), 4)


class TheFactsMarkMovesWithEveryWriteButTheClock(JobManagerCase):
    """0E3: the Job store's one change mark (`projection_cache.store_watermark`,
    `store.facts_in`) -- read by the projection cache, the serving gate, its
    request poll and the publisher -- moves with every row written through a
    writable `JobStore`, a committed act and a deferral written outside any
    act alike, and not with the trusted-clock advance of an idle fallback
    sweep; also on a store from before the mark (no row yet)."""

    def test_an_act_and_a_deferral_move_it_and_a_clock_advance_does_not(self):
        from baton_v12.job_manager import job_control, manager
        from tests.job_manager.fixtures import as_before_the_facts_mark
        from tests.job_manager.test_job_control import at
        jobs = self.store()
        submit(jobs, submission())
        as_before_the_facts_mark(self.job_path)
        self.assertEqual(projection_cache.store_watermark(jobs), 0)
        for instant in (at(3600), at(7200)):
            clock = job_control.watermark_in(jobs._connection)
            job_control.observe(jobs, instant)
            self.assertNotEqual(job_control.watermark_in(jobs._connection), clock, "the clock advanced and committed")
            self.assertEqual(projection_cache.store_watermark(jobs), 0, "a clock-only commit leaves the mark")
        owed = dict(stage_id="job-a/implementation", episode=1, act="conclude", attempt_id="attempt-1")
        manager._defer(jobs, owed, dict(category="busy", code="quiescing", message="the runtime is still quiescing"))
        deferred = projection_cache.store_watermark(jobs)
        self.assertNotEqual(deferred, 0, "a deferral, written outside any act, moves it")
        manager._defer(jobs, owed, dict(category="busy", code="quiescing", message="the runtime is still quiescing"))
        self.assertEqual(projection_cache.store_watermark(jobs), deferred, "an unchanged repeat writes nothing")
        submit(jobs, submission(submission_id="sub-2", jobs=[job("job-c")]))
        self.assertNotEqual(projection_cache.store_watermark(jobs), deferred, "an act moves it")
        other = self.store(incarnation="cli")
        before = projection_cache.store_watermark(jobs)
        submit(other, submission(submission_id="sub-3", jobs=[job("job-d")]))
        self.assertNotEqual(projection_cache.store_watermark(jobs), before, "another connection's act moves it")


class AnOpenTransactionIsNeverCached(JobManagerCase):
    """047 review: rows written inside a transaction and rolled back are never
    served from a memo or a remembered quiet poll."""

    def uncommitted_effect(self, store):
        """BEGIN, then one dispatch intent copied from a committed one. Answers its id."""
        from baton_v12.job_manager import admission_drain
        connection = store._connection
        row = dict(connection.execute("SELECT * FROM operations WHERE kind = ? LIMIT 1", (admission_drain.EFFECT_KIND,)).fetchone())
        connection.execute("BEGIN")
        row["operation_id"] = admission_drain.EFFECT_KIND + ":admit:rolled-back"
        import json as _json
        row["result"] = _json.dumps(dict(_json.loads(row["result"]), operation_id=row["operation_id"], attempt_id="rolled-back"))
        connection.execute("INSERT INTO operations (" + ", ".join(row) + ") VALUES (" + ", ".join("?" for _ in row) + ")", tuple(row.values()))
        return row["operation_id"]

    def setUp(self):
        super().setUp()
        from baton_v12.job_manager import admission_drain
        self.jobs = self.store()
        intent = admission_drain.begin_effect(self.jobs, dict(attempt_id="seed", job_id="job-seed"), "admit")
        admission_drain.end_effect(self.jobs, intent)

    def test_each_memoized_scan_reflects_a_rollback(self):
        from baton_v12.job_manager import admission_drain, ending, main_thread, owner_phase_start, owner_settlement, recovery_admission, worker_inbox
        scans = [lambda: [one["operation_id"] for one in admission_drain.pending_effects(self.jobs)],
                 lambda: ending.pending_endings(self.jobs), lambda: recovery_admission.pending(self.jobs),
                 lambda: owner_phase_start.queued(self.jobs), lambda: owner_settlement.queued(self.jobs),
                 lambda: main_thread._records(self.jobs, worker_inbox.FETCHED, "job-a")]
        committed = [scan() for scan in scans]
        written = self.uncommitted_effect(self.jobs)
        self.assertIn(written, scans[0]())          # the transaction sees its own row
        for scan in scans[1:]:
            scan()                                   # every scan read inside it
        self.jobs._connection.rollback()
        self.assertEqual([scan() for scan in scans], committed)
        self.assertNotIn(written, scans[0]())

    def test_the_poll_reflects_a_rollback(self):
        from baton_v12.job_manager import admission_drain
        from tools.job_manager import _QuietPoll
        poll = _QuietPoll(self.jobs, lambda: bool(admission_drain.pending_effects(self.jobs)))
        self.assertFalse(poll())
        self.uncommitted_effect(self.jobs)
        self.assertTrue(poll())
        self.jobs._connection.rollback()
        self.assertFalse(poll())
        # A quiet answer read inside a transaction is not remembered either.
        quiet = []
        remembered = _QuietPoll(self.jobs, lambda: quiet.append(1) or False)
        self.jobs._connection.execute("BEGIN")
        remembered()
        self.jobs._connection.rollback()
        remembered()
        self.assertEqual(len(quiet), 2)


class ReEntryReconcilesOnlyWhenSomethingMoved(CacheCase):
    """047b: the serving loop re-entered after an early wake recovers again
    only when a store moved; otherwise it sweeps once and keeps serving."""

    def test_serve_sweeps_instead_of_reconciling_on_a_quiet_reentry(self):
        from unittest import mock
        from baton_v12.job_manager import manager
        called = []
        with mock.patch.object(manager, "reconcile", side_effect=lambda *a, **k: called.append("reconcile") or {}), \
             mock.patch.object(manager, "sweep", side_effect=lambda *a, **k: called.append("sweep") or {}):
            manager.serve(self.jobs, self.acts, clock=lambda: NOW, sleep=lambda _: None,
                          should_continue=lambda: False)
            manager.serve(self.jobs, self.acts, clock=lambda: NOW, sleep=lambda _: None,
                          should_continue=lambda: False, reconcile_first=False)
        self.assertEqual(called, ["reconcile", "sweep"])

    def test_the_serving_marks_move_with_either_store_and_not_inside_a_transaction(self):
        from tools.job_manager import _serving_marks
        control = self.control()
        quiet = _serving_marks(self.jobs, control)
        self.assertIsNotNone(quiet)
        self.assertEqual(_serving_marks(self.jobs, control), quiet)
        submit(self.jobs, submission(jobs=[job("job-moved")]))
        moved = _serving_marks(self.jobs, control)
        self.assertNotEqual(moved, quiet)
        self.jobs._connection.execute("BEGIN")
        self.assertIsNone(_serving_marks(self.jobs, control))
        self.jobs._connection.rollback()


class _Engine:
    """0DR: the engine adapter boundary the gate asks (`deployment._engine_run`),
    simulated: it answers `ps` with the listing it holds, or fails."""

    def __init__(self):
        self.listing, self.status, self.vectors = "c1 running\n", 0, []

    def __call__(self, argv, *, seconds=None):
        self.vectors.append(list(argv))
        if self.status is None:
            raise OSError("engine unreachable")
        return {"status": self.status, "stdout": self.listing, "stderr": ""}


class _IdleServing(CacheCase):
    """0DR: the serving loop driven tick by tick over the real `_sweep_gate`
    (helpers shared by `IdleServingSweepsNothing` and 0E3's measured case)."""

    INTERVAL, IDLE = 5, 60          # 12 ticks per fallback sweep

    def setUp(self):
        super().setUp()
        import types
        self.engine = _Engine()
        self.acts.deployment = types.SimpleNamespace(_engine_run=self.engine)
        self.taken = types.SimpleNamespace(idle_sweep_seconds=self.IDLE, interval=self.INTERVAL, engine="docker")
        self.seconds = [0.0]                # the gate's monotonic clock, advanced by each wait
        self.control = self.marked          # the control store whose mark the gate reads

    def gate(self, taken=None):
        from tools.job_manager import _sweep_gate
        return _sweep_gate(taken or self.taken, self.jobs, self.control, lambda: self.acts, monotonic=lambda: self.seconds[0])

    def large(self):
        """The acceptance shape (50 Jobs, all completed) plus a 5,000-row journal."""
        acceptance_fixture(self)
        grow_journal(self.jobs, 5000, "job-000")

    def serve(self, ticks, during=None, gate=True, chosen=None, woken=False, reclaim=None):
        """Serve `ticks` ticks after the entry sweep; answers the ticks (1-based) that swept.
        `during(tick)` runs inside the wait before that tick, as another process would. 0EE: `woken`, every wait
        ends early at its interval's end and the loop is entered again over the same gate, owing no recovery
        pass, as `tools/job_manager.py` does while `mail_intake.pending()` keeps answering yes."""
        from unittest import mock
        from baton_v12.job_manager import manager
        swept, tick, original = [], [0], manager.sweep

        class Woken(Exception):
            pass

        def counted(*args, **kwargs):
            swept.append(tick[0])
            return original(*args, **kwargs)

        def wait(seconds):
            self.assertEqual(seconds, self.INTERVAL)
            tick[0] += 1
            self.seconds[0] += seconds
            if during is not None:
                during(tick[0])
            if woken and tick[0] < ticks:
                raise Woken()
        if chosen is None and gate:
            chosen = self.gate()
        with mock.patch.object(manager, "sweep", side_effect=counted):
            while True:
                try:
                    manager.serve(self.jobs, self.acts, clock=lambda: self.instants[-1], sleep=wait, reconcile_first=False,
                                  should_continue=lambda: tick[0] < ticks, gate=chosen,
                                  reclaim=None if reclaim is None else lambda now: reclaim(tick[0]) or {})
                    break
                except Woken:
                    continue
        return [one for one in swept if one > 0]


class IdleServingSweepsNothing(_IdleServing):
    """0DR: a serving tick sweeps only when something it reads could have
    changed. SIMULATION LABEL: real Job store, real sweep and serve loop, the
    real `_sweep_gate` composition over real SQLite watermarks; the engine is
    the simulated runner above, the provider side `WatermarkedFake`."""

    def test_an_idle_loop_over_a_large_store_sweeps_nothing_and_reads_only_marks(self):
        self.large()
        statements = []

        def during(tick):
            if tick == 1:                   # after the entry sweep: only the ticks are traced
                self.jobs._connection.set_trace_callback(statements.append)
                self.marked._connection.set_trace_callback(statements.append)
        try:
            swept = self.serve(self.IDLE // self.INTERVAL - 1, during=during)
        finally:
            self.jobs._connection.set_trace_callback(None)
            self.marked._connection.set_trace_callback(None)
        self.assertEqual(swept, [], "an idle tick sweeps nothing")
        self.assertTrue(statements)
        self.assertEqual(set(statements), {"PRAGMA data_version"},
                         "an idle tick reads only the two stores' marks")
        # And the same ticks without the gate sweep every time.
        self.assertEqual(self.serve(3, gate=False), [1, 2, 3])

    def test_a_write_by_another_process_is_swept_on_the_next_tick(self):
        acceptance_fixture(self)
        other = self.store(incarnation="cli")
        swept = self.serve(8, during=lambda tick: tick == 5 and submit(other, submission(jobs=[job("job-new")])))
        self.assertIn(5, swept)
        self.assertNotIn(4, swept)
        self.assertNotIn(8, swept)

    def test_a_container_change_is_swept_on_the_next_tick_and_an_unreadable_engine_always(self):
        acceptance_fixture(self)

        def during(tick):
            if tick == 4:
                self.engine.listing = "c1 exited\n"
            if tick == 7:
                self.engine.status = None
        swept = self.serve(9, during=during)
        self.assertIn(4, swept)
        self.assertNotIn(5, swept)
        self.assertEqual([one for one in swept if one >= 7], [7, 8, 9])
        # Only THIS instance's containers are listed: another team's never wake it.
        self.assertTrue(all(vector[:2] == ["docker", "ps"] and "label=baton.v12.authority_uuid=" + self.jobs.authority_uuid in vector
                            for vector in self.engine.vectors))

    def test_a_control_store_write_by_another_process_is_swept_on_the_next_tick(self):
        acceptance_fixture(self)
        other = _Marked(os.path.join(self.root, "marks.sqlite3"))
        self.addCleanup(other.close)
        swept = self.serve(8, during=lambda tick: tick == 5 and other.bump())
        self.assertIn(5, swept)
        self.assertNotIn(4, swept)
        self.assertNotIn(8, swept)

    def test_a_store_change_sweeps_without_asking_the_engine(self):
        acceptance_fixture(self)
        other = self.store(incarnation="cli")
        asked = []

        def during(tick):
            if tick == 3:
                asked.append(len(self.engine.vectors))
                submit(other, submission(jobs=[job("job-new")]))
            if tick == 4:
                asked.append(len(self.engine.vectors))
        self.serve(4, during=during)
        # Tick 3 decided on the marks alone; the engine is next asked only after the sweep wrote nothing new.
        self.assertLessEqual(asked[1] - asked[0], 1)

    def test_a_deadline_is_swept_at_the_tick_that_reaches_it(self):
        """0HI (supersedes 0DR's "reached by the bounded fallback"): the next control deadline is asked as each
        sweep begins (`job_control.next_deadline`); the tick whose clock reaches it sweeps and fences the Job, and
        the ticks after it are quiet again."""
        from baton_v12.job_manager import cancellation, job_control
        from tests.job_manager.test_job_control import JOB_SECONDS, at, controlled
        submit(self.jobs, controlled("job-t"))
        self.assertIsNotNone(job_control.next_deadline(self.jobs, self.instants[-1]))
        self.serve(4)                       # the admission settles first
        fenced = {}

        def during(tick):
            if tick == 3:                   # quiet by now; only the clock moves past the deadline
                self.instants.append(at(JOB_SECONDS + 1))
            fenced[tick] = cancellation.fence_of(self.jobs, "job-t") is not None
        swept = self.serve(9, during=during)
        self.assertIn(3, swept, "the tick that reaches the deadline sweeps: %s" % swept)
        self.assertNotIn(1, swept)
        self.assertNotIn(2, swept)
        self.assertFalse(fenced[3])
        self.assertTrue(fenced[4], "that sweep journals the deadline's fence")
        self.assertIn(cancellation.fence_of(self.jobs, "job-t")["trigger"], ("stage-deadline", "job-deadline"))
        self.assertNotIn(9, swept, "and quiet again: %s" % swept)
        # Near misses: no deadline later than the fence's instant is left for this Job, and an unparseable instant
        # is never reached.
        self.assertIsNone(job_control.next_deadline(self.jobs, at(JOB_SECONDS + 1)))
        self.assertFalse(job_control.reached(at(10), "not an instant"))
        self.assertTrue(job_control.reached(at(10), at(10)))
        self.assertFalse(job_control.reached(at(10), at(9)))

    def test_a_token_expiry_is_swept_and_reclaimed_at_the_tick_that_reaches_it_and_a_renewal_defers_it(self):
        """0HI r3 (review r2 #4) and r4 (review r3 #4): each governed token's expiry (`tools.job_manager._token_expiries`,
        the native execution bound the reclaim pass enforces) is one more deadline, matched to ITS attempt. With two
        running attempts, A's token expiring while B's stays valid sweeps and reclaims at the tick that reaches it --
        never mistaken for a renewal because B's later expiry is the earliest left. A renewal of A moves no mark, so the
        tick that reaches A's old expiry asks again and stays quiet; the tick that reaches the renewed one sweeps and
        reclaims. Ordinary and interrupted ticks (a re-entry: `SweepGate.pressed`, whose fallback is not due).
        SIMULATION LABEL: the tokens are the patched answer of `_token_expiries` (its real reading is `test_tool`'s
        `TheServingGateWakesAtTheNextTokenExpiry`); the rest is this class's real loop and gate."""
        from unittest import mock
        from baton_v12.job_manager import job_control
        from tests.job_manager.test_job_control import at
        from tools import job_manager
        acceptance_fixture(self)
        base = 0
        for renewed in (False, True):
            for woken in (False, True):
                with self.subTest(renewed=renewed, woken=woken):
                    base += 1000                                     # the clock only moves forward
                    self.instants.append(at(base))
                    self.serve(2)                                    # settled
                    held, asked = {"attempt-a": at(base + 50), "attempt-b": at(base + 500)}, []

                    def expiries(control):
                        asked.append(dict(held))
                        return {one: (when, job_control.reached(when, self.instants[-1])) for one, when in held.items()}

                    def during(tick):
                        if tick == 2 and renewed:
                            held["attempt-a"] = at(base + 200)       # A renewed: no mark moves
                        if tick == 3:
                            self.instants.append(at(base + 100))     # past A's first expiry; B still valid
                        if tick == 6:
                            self.instants.append(at(base + 300))     # past A's renewed one; B still valid
                    reclaimed = []
                    with mock.patch.object(job_manager, "_token_expiries", side_effect=expiries):
                        swept = self.serve(9, during=during, woken=woken, reclaim=reclaimed.append)
                    expired = 6 if renewed else 3
                    self.assertIn(expired, swept, swept)
                    self.assertIn(expired, reclaimed, "A's expiry is the reclaim's sweep: %s" % reclaimed)
                    self.assertEqual([one for one in reclaimed if one > 0 and one != expired], [], reclaimed)
                    self.assertEqual([one for one in swept if one > expired], [], "B is valid: quiet again: %s" % swept)
                    if renewed:
                        self.assertNotIn(3, swept, "A's renewal is asked again, not swept: %s" % swept)
                        self.assertIn({"attempt-a": at(base + 200), "attempt-b": at(base + 500)}, asked)

    def test_forget_sweeps_the_next_tick(self):
        """0HI r2: what the serving loop records between two runs that no mark covers (a message the mail intake
        recorded in the Authority, `tools.job_manager._serve`) makes the next tick sweep."""
        acceptance_fixture(self)
        gate = self.gate()
        gate.begin()
        gate.swept()
        self.assertFalse(gate.due())
        gate.forget()
        self.assertTrue(gate.due())

    def test_a_settings_change_is_swept_on_the_next_tick(self):
        """0HI r2 (review r1 #7): the instance's settings are one more mark (`stack.settings_mark`), so a written
        configuration (the temp-space setting `pool` writes, here the deployment document) sweeps the next tick."""
        from unittest import mock
        from tools import stack
        acceptance_fixture(self)
        config = os.path.join(self.root, "deployment.json")
        with open(config, "w", encoding="utf-8") as held:
            held.write("{}")
        with mock.patch.dict(os.environ, {stack.CONFIG_ENV: config}):
            def during(tick):
                if tick == 4:
                    with open(config, "w", encoding="utf-8") as held:
                        held.write('{"changed": true}')
            swept = self.serve(7, during=during)
        self.assertIn(4, swept)
        self.assertNotIn(3, swept)
        self.assertNotIn(7, swept)

    def test_early_wakes_never_postpone_the_fallback_reclaim(self):
        from unittest import mock
        from baton_v12.job_manager import manager
        acceptance_fixture(self)
        gate = self.gate()
        reclaimed, waits = [], [0]

        class Woken(Exception):
            """A request ending the wait early, as production's `Asked` does."""

        def wait(seconds):
            # Every fifth wait is cut short after 4 s, BEFORE its tick's gate runs: mail every 24 s.
            waits[0] += 1
            if waits[0] % 5 == 0:
                self.seconds[0] += 4
                raise Woken()
            self.seconds[0] += seconds
        while self.seconds[0] < 3 * self.IDLE:
            try:
                with mock.patch.object(manager, "sweep", side_effect=lambda *a, **k: {}):
                    manager.serve(self.jobs, self.acts, clock=lambda: NOW, sleep=wait, reconcile_first=False, gate=gate,
                                  should_continue=lambda: True, reclaim=lambda now: reclaimed.append(self.seconds[0]))
            except Woken:
                pass
        self.assertTrue(reclaimed)
        self.assertTrue(all(later - earlier <= self.IDLE for earlier, later in zip([0.0] + reclaimed, reclaimed)), reclaimed)

    def test_a_wait_interrupted_every_time_still_reclaims_on_elapsed_time(self):
        """0DS: mail ending EVERY wait (no tick ever reaches its gate) still gets
        the reclaim pass and the fallback sweep within the ceiling."""
        from unittest import mock
        from baton_v12.job_manager import manager
        acceptance_fixture(self)
        gate = self.gate()
        reclaimed, swept = [], []

        class Woken(Exception):
            """Mail at the end of every interval, as production's `Asked` raises."""

        def wait(seconds):
            self.seconds[0] += seconds
            raise Woken()
        while self.seconds[0] < 4 * self.IDLE:
            try:
                with mock.patch.object(manager, "sweep", side_effect=lambda *a, **k: swept.append(self.seconds[0]) or {}):
                    report = manager.serve(self.jobs, self.acts, clock=lambda: NOW, sleep=wait, reconcile_first=False, gate=gate,
                                           should_continue=lambda: True, reclaim=lambda now: reclaimed.append(self.seconds[0]) or ["held"])
            except Woken:
                pass
        self.assertGreaterEqual(len(reclaimed), 3, reclaimed)
        self.assertTrue(all(later - earlier <= self.IDLE for earlier, later in zip([0.0] + reclaimed, reclaimed)), reclaimed)
        self.assertLess(len(reclaimed), len(swept), "an entry not yet due reclaims nothing")
        # The entry's reclaim answer is kept in its report, as the tick's is.
        self.seconds[0] += self.IDLE
        with mock.patch.object(manager, "sweep", side_effect=lambda *a, **k: {}):
            report = manager.serve(self.jobs, self.acts, clock=lambda: NOW, sleep=wait, reconcile_first=False, gate=gate,
                                   should_continue=lambda: False, reclaim=lambda now: ["held"])
        self.assertEqual(report, {"reclaimed": ["held"]})

    def test_a_slow_unchanged_engine_answer_never_carries_the_fallback_past_its_ceiling(self):
        """0DS: the ceiling is asked after the probe too; an engine answering
        unchanged after up to one tick still leaves full ticks <= the ceiling apart."""
        import types
        for interval, answer in ((5, 5), (7, 4), (20, 20), (45, 20)):   # 0DS r2: a 20 s probe before a 45 s wait
            self.seconds[0] = 0.0
            gate = self.gate(types.SimpleNamespace(idle_sweep_seconds=60, interval=interval, engine="docker"))
            original = self.engine

            def slow(argv, *, seconds=None):
                self.seconds[0] += answer           # bounded by one tick (`seconds=interval`)
                return original(argv, seconds=seconds)
            self.acts.deployment = types.SimpleNamespace(_engine_run=slow)
            gate.begin()
            gate.swept()
            decided = [0.0]                   # every full tick's decision, the sweep's own probe included between them
            while self.seconds[0] < 600:
                self.seconds[0] += interval
                if gate.due():
                    decided.append(self.seconds[0])
                    gate.swept()
            gaps = [later - earlier for earlier, later in zip(decided, decided[1:])]
            self.assertTrue(gaps and max(gaps) <= 60, (interval, answer, gaps))

    def test_interrupted_waits_and_a_slow_engine_together_still_reclaim_within_the_ceiling(self):
        """0DS r1 C-d: every wait cut short after 5 s AND every engine answer taking 4 s
        (entries 9 s apart, the review's case): reclaims stay <= the ceiling apart."""
        import types
        from unittest import mock
        from baton_v12.job_manager import manager
        acceptance_fixture(self)
        original = self.engine

        def slow(argv, *, seconds=None):
            self.seconds[0] += 4
            return original(argv, seconds=seconds)
        self.acts.deployment = types.SimpleNamespace(_engine_run=slow)
        gate = self.gate()
        reclaimed = []

        class Woken(Exception):
            """Mail ending every wait early, as production's `Asked` does."""

        def wait(seconds):
            self.seconds[0] += 5
            raise Woken()
        while self.seconds[0] < 5 * self.IDLE:
            try:
                with mock.patch.object(manager, "sweep", side_effect=lambda *a, **k: {}):
                    manager.serve(self.jobs, self.acts, clock=lambda: NOW, sleep=wait, reconcile_first=False, gate=gate,
                                  should_continue=lambda: True, reclaim=lambda now: reclaimed.append(self.seconds[0]))
            except Woken:
                pass
        gaps = [later - earlier for earlier, later in zip([0.0] + reclaimed, reclaimed)]
        self.assertGreaterEqual(len(reclaimed), 4, reclaimed)
        self.assertLessEqual(max(gaps), self.IDLE, gaps)

    def test_the_fallback_never_exceeds_the_configured_seconds(self):
        import types
        for interval in (5, 7, 45, 90):
            self.seconds[0] = 0.0
            gate = self.gate(types.SimpleNamespace(idle_sweep_seconds=60, interval=interval, engine="docker"))
            gate.begin()
            gate.swept()
            full = [0.0]
            while self.seconds[0] < 600:
                self.seconds[0] += interval
                if gate.due():
                    gate.swept()
                    full.append(self.seconds[0])
            gaps = {later - earlier for earlier, later in zip(full, full[1:])}
            # never more than 60 s apart, unless one tick is itself longer
            self.assertEqual(gaps, {max(interval, 60 // interval * interval)}, interval)

    def test_a_store_commit_during_a_slow_engine_answer_sweeps_this_tick(self):
        acceptance_fixture(self)
        other = self.store(incarnation="cli")
        gate = self.gate()
        gate.begin()
        gate.swept()
        self.assertFalse(gate.due())
        answer = self.engine.__call__

        def slow(argv, *, seconds=None):
            submit(other, submission(jobs=[job("job-during")]))   # committed while the engine was answering
            return answer(argv, seconds=seconds)
        self.acts.deployment.__dict__["_engine_run"] = slow
        self.assertTrue(gate.due())

    def test_a_container_change_left_after_a_fallback_sweep_is_swept_next_tick(self):
        acceptance_fixture(self)
        gate = self.gate()
        gate.begin()
        gate.swept()
        self.seconds[0] += self.IDLE        # the fallback: decided without asking the engine
        self.assertTrue(gate.due())
        self.engine.listing = "c1 exited\n"  # changed after the sweep's last observation
        gate.swept()
        self.assertTrue(gate.due(), "a digest other than the last known one sweeps again")
        gate.swept()
        self.assertFalse(gate.due())

    def test_a_completed_integration_is_quiet_and_an_unsettled_one_is_not(self):
        cache = projection_cache.ObservationCache(self.marked)
        stage_doc = {"stage_id": "job-a/integration", "episode": 1, "attempt_id": "a-1", "offer_id": "o-1", "kind": "integration"}
        quiet_runtime = {"execution_runtime": "destroyed"}
        cache.observed(stage_doc, lambda: {"runtime": quiet_runtime, "exchange": None, "integration": {"state": "completed"}})
        self.assertEqual(cache.uncached, 0)
        for unsettled in ({"runtime": quiet_runtime, "exchange": None, "integration": {"state": "answered"}},
                          {"runtime": {"execution_runtime": "running"}, "exchange": None, "integration": {"state": "completed"}}):
            cache.observed(stage_doc, lambda one=unsettled: one)
        self.assertEqual(cache.uncached, 2)

    def test_an_unclaimed_integration_is_quiet_and_a_claimed_one_is_not(self):
        """0E3: an integration stage waiting on its dependencies (nothing claimed it) no longer counts as live."""
        from baton_v12.job_manager.delegation import unobserved
        cache = projection_cache.ObservationCache(self.marked)
        stage_doc = {"stage_id": "job-a/integration", "episode": 1, "attempt_id": "a-1", "offer_id": "o-1", "kind": "integration"}
        for _ in range(2):
            cache.observed(stage_doc, unobserved)
        self.assertEqual(cache.uncached, 0)
        cache.observed(stage_doc, lambda: dict(unobserved(), claimed_by="o-1"))
        self.assertEqual(cache.uncached, 1, "a claimed one is still live: its import can complete with no control-store write")

    def held(self, word="uncertain"):
        """A claimed attempt whose runtime axis is not quiet (a held `uncertain` one) at the provider boundary."""
        submit(self.jobs, submission(jobs=[job("job-h")]))
        sweep(self.jobs, self.acts, now=NOW)
        offer_id, attempt_id = identities(self.jobs.authority_uuid, "job-h/implementation", 1)
        self.acts.committed("claim", offer_id, {"offer_id": offer_id, "state": "claimed"})
        self.acts.observed("job-h/implementation", claimed_by=True,
                           runtime={"attempt_id": attempt_id, "runtime_id": "runtime-h",
                                    "execution_runtime": word, "cleanup": None, "assignment": None})

    def test_0G2_a_slow_engine_never_carries_the_reclaim_past_the_ceiling(self):
        """Review r1 C-d: the live count's own engine probe (a held attempt, every container stopped) is skipped
        when it could carry the next full tick past the ceiling (`SweepGate.fallback_due(entry=True)`), as `swept` skips its own
        (0DS r2): with every engine answer taking a whole second, the reclaim still runs within the ceiling."""
        import types
        from baton_v12.job_manager import manager
        self.held()
        self.engine.listing = "c1 exited\n"

        def slow(argv, *, seconds=None):
            self.seconds[0] += 1
            return self.engine(argv, seconds=seconds)
        self.acts.deployment = types.SimpleNamespace(_engine_run=slow)
        gate = self.gate()
        reclaimed, ticks = [], [0]

        def wait(seconds):
            ticks[0] += 1
            self.seconds[0] += seconds
        manager.serve(self.jobs, self.acts, clock=lambda: NOW, sleep=wait, reconcile_first=False, gate=gate,
                      should_continue=lambda: self.seconds[0] < 5 * self.IDLE,
                      reclaim=lambda now: reclaimed.append(self.seconds[0]))
        self.assertGreaterEqual(len(reclaimed), 4, reclaimed)
        self.assertTrue(all(later - earlier <= self.IDLE for earlier, later in zip(reclaimed, reclaimed[1:])), reclaimed)
        self.assertLess(len(reclaimed), ticks[0] // 2, "and the ticks between are quiet: %s of %s" % (len(reclaimed), ticks[0]))

    def test_0HI_an_integration_or_an_exchange_without_a_runtime_counts_as_live(self):
        """0HI (supersedes 0G2's engine near misses): an integration's observation and an exchange with no runtime
        recorded are no mark's (`uncached_beyond_engine`), so each keeps the next tick sweeping; a live runtime's
        observation is not counted there: its files are the gate's mark (`ALiveAttemptIsOneMoreMark`)."""
        cache = projection_cache.ObservationCache(self.marked)
        stage_doc = {"stage_id": "job-a/integration", "episode": 1, "attempt_id": "a-1", "offer_id": "o-1", "kind": "integration"}
        cache.observed(stage_doc, lambda: {"runtime": {"execution_runtime": "uncertain"}, "exchange": None, "integration": {"state": "answered"}})
        self.assertEqual((cache.uncached, cache.uncached_beyond_engine), (1, 1))
        cache.observed({"stage_id": "job-b/implementation", "episode": 1, "attempt_id": "b-1", "offer_id": "o-2", "kind": "implementation"},
                       lambda: {"claimed_by": "o-2", "runtime": {"execution_runtime": "uncertain"}, "exchange": None})
        self.assertEqual((cache.uncached, cache.uncached_beyond_engine), (2, 1), "a runtime's: its files are a mark")
        cache.observed({"stage_id": "job-c/implementation", "episode": 1, "attempt_id": "c-1", "offer_id": "o-3", "kind": "implementation"},
                       lambda: {"claimed_by": "o-3", "runtime": None, "exchange": {"state": "observed"}})
        self.assertEqual((cache.uncached, cache.uncached_beyond_engine), (3, 2), "an exchange with no runtime: no mark's")

    def test_zero_sweeps_every_tick_and_the_default_is_five_minutes(self):
        import types
        from unittest import mock
        from baton_v12.job_manager import manager
        from tools import job_manager
        zero = types.SimpleNamespace(idle_sweep_seconds=0, interval=5, engine="docker")
        acceptance_fixture(self)
        self.assertEqual(self.serve(4, chosen=self.gate(zero)), [1, 2, 3, 4])
        self.assertEqual(self.engine.vectors, [], "0 asks the engine nothing")
        # 0DS r1: and with every wait interrupted, each re-entry still reclaims (no gate state can starve it).
        reclaimed = []

        class Woken(Exception):
            """Mail ending every wait."""

        def wait(seconds):
            self.seconds[0] += 1
            raise Woken()
        gate = self.gate(zero)
        for _ in range(3):
            with self.assertRaises(Woken), mock.patch.object(manager, "sweep", side_effect=lambda *a, **k: {}):
                manager.serve(self.jobs, self.acts, clock=lambda: NOW, sleep=wait, reconcile_first=False, gate=gate,
                              should_continue=lambda: True, reclaim=lambda now: reclaimed.append(now))
        self.assertEqual(len(reclaimed), 3)
        import argparse
        parser = argparse.ArgumentParser()
        job_manager._serve_options(parser)
        taken = parser.parse_args(["--control", "c", "--operations", "m:a"])
        self.assertEqual((taken.idle_sweep_seconds, taken.interval), (300, 5), "0HI: the 5-minute backstop")
        # A composition with no engine runner has no containers to ask about.
        self.acts.deployment = None
        self.assertEqual(self.gate()._digest(), ())


def pad_control(path, rows, unchecked=0):
    """SIMULATED history: `rows` committed control-store operations of ~0.5 KB,
    the last `unchecked` of them left in the WAL (autocheckpoint off), as a
    long-running instance's control store holds them."""
    import json
    connection = sqlite3.connect(path, isolation_level=None)
    connection.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    try:
        columns = list(connection.execute("PRAGMA table_info(operations)"))
        names = [column[1] for column in columns]
        blob = json.dumps({"pad": "x" * 400})
        fixed = {"state": "committed", "refusal": None, "kind": "history.pad"}

        def value(column, n):
            if column[1] == "operation_id":
                return "history-%d" % n
            if column[1] in fixed:
                return fixed[column[1]]
            return n if "INT" in (column[2] or "").upper() else blob
        insert = "INSERT INTO operations (%s) VALUES (%s)" % (",".join(names), ",".join("?" * len(names)))
        for first in range(0, rows, 2000):
            if first >= rows - unchecked:
                connection.execute("PRAGMA wal_autocheckpoint = 0")
            connection.execute("BEGIN")
            connection.executemany(insert, [[value(column, n) for column in columns] for n in range(first, min(rows, first + 2000))])
            connection.execute("COMMIT")
    finally:
        connection.close()


class ALiveAttemptIsOneMoreMark(_IdleServing):
    """0HI acceptance (0GW's shape for the scheduler): with an attempt running, PushCoin's scheduler swept every
    tick (half a core): the gate's live count moved at every sweep that observed a live runtime, and the control
    store was marked by `data_version`, which every liveness heartbeat moves. Now the control store is marked by
    its facts mark (`records.facts_mark`), and a live runtime's files are one more mark
    (`attempts._live_attempts_mark`, the publisher's): a heartbeat, a growing log and lease renewals sweep nothing;
    a worker event, an admission, a stage ending (a control-store write) and a container change are swept on the
    next tick; the fallback still sweeps.

    SIMULATION LABEL: real Job and control stores, the real serving loop over `_sweep_gate`, the attempt's real
    control-store rows, provider selection, log room and exchange directory; the heartbeat is the real writer
    (`attempts.observe_activity`) on another connection, as the manager commits it; the stage's runtime is observed
    at the fake provider boundary (`WatermarkedFake`), the engine is the simulated runner."""

    def setUp(self):
        super().setUp()
        from baton_v12.worker_manager import ControlStore
        from tests.tools.test_stack import live_attempt
        submit(self.jobs, submission(jobs=[job("job-run")]))
        sweep(self.jobs, self.acts, now=NOW)
        offer_id, self.attempt = identities(self.jobs.authority_uuid, "job-run/implementation", 1)
        self.acts.committed("claim", offer_id, {"offer_id": offer_id, "state": "claimed"})
        self.acts.observed("job-run/implementation", claimed_by=True,
                           runtime={"attempt_id": self.attempt, "runtime_id": "runtime-run",
                                    "execution_runtime": "running", "cleanup": None, "assignment": None})
        _logs_root, self.room, self.events = live_attempt(self.control_path, self.root, self.attempt, clock=self.clock)
        (self.room / "provider.stream.log").write_bytes(b"started")
        self.control = ControlStore.open(self.control_path, incarnation="scheduler", clock=self.clock)
        self.addCleanup(self.control.close)
        self.manager = ControlStore.open(self.control_path, incarnation="manager", clock=self.clock)
        self.addCleanup(self.manager.close)
        self.acts.observation_cache = projection_cache.ObservationCache(self.control)
        self.beats = []

    def beat(self, tick):
        """The manager's liveness heartbeat on another connection, and the provider's log growing."""
        from baton_v12.worker_manager import attempts
        self.beats.append(attempts.observe_activity(self.manager, attempt_id=self.attempt,
                                                    bytes_observed=4096 * (len(self.beats) + 1)))
        with open(self.room / "provider.stream.log", "ab") as log:
            log.write(b"x" * 4096)

    def test_heartbeats_and_a_growing_log_sweep_only_at_the_fallback(self):
        from baton_v12.worker_manager import attempts
        ceiling = self.IDLE // self.INTERVAL
        self.assertIsNotNone(attempts._live_attempts_mark(self.control, (self.attempt,)), "the attempt's files are marked")
        swept = self.serve(3 * ceiling, during=self.beat)
        self.assertEqual(len(swept), 3, "the fallback alone: %s" % swept)
        self.assertTrue(all(later - earlier == ceiling for earlier, later in zip(swept, swept[1:])), swept)
        self.assertEqual(self.beats[-1]["bytes_observed"], 4096 * len(self.beats), "every heartbeat was committed")
        # And the same ticks without the gate sweep every time.
        self.assertEqual(self.serve(3, gate=False, during=self.beat), [1, 2, 3])

    def test_a_scheduling_change_is_swept_on_the_next_tick_beside_heartbeats(self):
        from tests.tools.test_stack import runtime_row
        other = self.store(incarnation="cli")
        changes = {3: lambda: (self.events / "0001.json").write_text("{}"),                      # a worker event
                   5: lambda: submit(other, submission(submission_id="later", jobs=[job("job-new")])),  # an admission
                   7: lambda: setattr(self.engine, "listing", "c1 exited\n"),                     # its container stopped
                   9: lambda: runtime_row(self.control_path, "quiescent", every=True)}           # the stage's runtime ended

        def during(tick):
            self.beat(tick)
            if tick in changes:
                changes[tick]()
        swept = self.serve(11, during=during)
        for tick in changes:
            self.assertIn(tick, swept, "change at tick %d: %s" % (tick, swept))
        self.assertNotIn(11, swept, "quiet again: %s" % swept)

    def test_a_tick_that_does_not_sweep_still_reads_the_live_attempts_runtime(self):
        """0HI r2 (review r1 concerns): between two sweeps each tick still runs the live attempts' own runtime read
        (`manager.refresh_live`: activity count, temp-space measurement and stop), for those attempts only."""
        from unittest import mock
        from baton_v12.job_manager import manager
        read = []
        original = manager._refresh

        def counted(store, operations, only=None):
            read.append(only)
            return original(store, operations, only=only)
        for woken in (False, True):      # 0HI r3 (review r2 C-d): a quiet re-entry is such a tick too
            with self.subTest(woken=woken):
                del read[:]
                with mock.patch.object(manager, "_refresh", side_effect=counted):
                    swept = self.serve(6, during=self.beat, woken=woken)
                between = [one for one in read if one is not None]
                self.assertEqual(len(between), 6 - len(swept), "every tick that did not sweep: %s, %s" % (swept, read))
                self.assertGreater(len(between), 3, swept)
                self.assertTrue(all(one == frozenset({self.attempt}) for one in between), between)

    def test_a_kept_observation_survives_heartbeats_and_not_a_fact_or_a_quiet_attempts_activity(self):
        """0HI r3 (review r2 #1): the kept quiescent observations are keyed by the control store's facts mark and
        the quiet attempts' activity (`ObservationCache._observing`), so the backstop sweep beside a running attempt
        reuses them instead of reading every stage again after each heartbeat; a fact or a quiet attempt's activity
        row moving still reads them again; a store whose facts mark cannot be read keys on its watermark."""
        from tests.tools.test_stack import runtime_row
        runtime_row(self.control_path, "destroyed", attempt_id="attempt-done")
        cache = projection_cache.ObservationCache(self.control)
        stage_doc = {"stage_id": "job-a/implementation", "episode": 1, "attempt_id": "attempt-done", "offer_id": "o-1"}
        acquired = []

        def acquire():
            acquired.append(1)
            return {"runtime": {"execution_runtime": "destroyed"}, "exchange": None}

        def read():
            cache.observed(stage_doc, acquire)
            return len(acquired)
        self.assertEqual(read(), 1)
        for tick in range(3):
            self.beat(tick)                         # the running attempt's heartbeat, on another connection
            self.assertEqual(read(), 1, "a heartbeat keeps it")
        self.manager._connection.execute("UPDATE attempts SET activity_bytes = 1, activity_at = ? "
                                         "WHERE runtime_attempt_id = 'attempt-done'", (NOW,))
        self.assertEqual(read(), 2, "a quiet attempt's activity reads it again")
        runtime_row(self.control_path, "quiescent", attempt_id="attempt-other")
        self.assertEqual(read(), 3, "a fact reads it again")
        self.assertEqual(read(), 3)
        bare = projection_cache.ObservationCache(self.marked)    # no facts mark: the watermark keys it
        bare.observed(stage_doc, acquire)
        self.marked.bump()
        bare.observed(stage_doc, acquire)
        self.assertEqual(len(acquired), 5)

    def test_a_quiet_memo_on_the_live_control_store_survives_heartbeats_and_not_a_fact(self):
        """0HI r3 (review r2 #1, measured: most of a backstop sweep re-derived every ended attempt's diagnosis): a
        `watermark_memo(quiet=True)` entry on the serving scheduler's LIVE control store is keyed on its facts mark, as
        a warm reader's is (0GW), so another attempt's heartbeat keeps it; a fact re-derives it; without `quiet` the
        heartbeat still does (near miss)."""
        from baton_v12.records import watermark_memo
        from tests.tools.test_stack import runtime_row
        derived = {True: [], False: []}

        def read(quiet):
            return watermark_memo(self.control, ("0HI.probe", quiet), lambda store: derived[quiet].append(1) or len(derived[quiet]),
                                  also=("activity", None), quiet=quiet)
        self.assertEqual((read(True), read(False)), (1, 1))
        for tick in range(3):
            self.beat(tick)
            self.assertEqual(read(True), 1, "a heartbeat keeps the quiet entry")
        self.assertEqual(read(False), 2, "and moves the whole version")
        runtime_row(self.control_path, "quiescent", attempt_id="attempt-other")
        self.assertEqual(read(True), 2, "a fact re-derives it")

    def test_near_misses_a_row_beside_the_heartbeat_and_unmarkable_files_sweep(self):
        from unittest import mock
        from baton_v12.worker_manager import attempts

        def during(tick):
            self.beat(tick)
            if tick == 3:     # one statement moving the heartbeat and another column: a fact moved
                self.manager._connection.execute("UPDATE attempts SET activity_bytes = ?, adapter_name = ? "
                                                 "WHERE runtime_attempt_id = ?", (4096 * len(self.beats), "b", self.attempt))
        swept = self.serve(5, during=during)
        self.assertIn(3, swept)
        self.assertNotIn(5, swept)
        with mock.patch.object(attempts, "live_files_mark", return_value=None):
            self.assertEqual(self.serve(3, during=self.beat), [1, 2, 3], "files that cannot be marked: every tick")


class AnIdleInstanceOnALargeStoreCostsNearlyNothing(_IdleServing):
    """0E3 acceptance, MEASURED, on a PushCoin-shaped store scaled down:
    archived and visible Jobs over a long journal, a Job whose integration
    stage waits on its implementation, a closed MANUAL Job, a controlled Job,
    and a control store with history and a non-empty WAL that the gate and the
    observation cache read. Over ten simulated minutes the scheduler sweeps
    only at its fallback, each fallback sweep answers the retained snapshot,
    and the publisher reads once and re-renders until the backstop, across the
    fallback sweeps' trusted-clock advances; each process costs under a few
    percent of a core.

    SIMULATION LABEL: real Job and control stores, the real serving loop over
    `_sweep_gate`, the real `PublisherGate`/`Publisher` and, as the
    publisher's read, the real warm status read (`reading.read_status` with
    `WarmReads`) run in-process instead of as its child; the engine is the
    simulated runner, the provider side `WatermarkedFake`, the control history
    `pad_control`'s rows. CPU is process time per simulated second, so host
    load does not count."""

    VISIBLE, ARCHIVED, JOURNAL, CONTROL, UNCHECKED, MINUTES = 40, 160, 20000, 6000, 1000, 10
    SHARE = 0.03            # "below a few percent" of one core, each process

    def setUp(self):
        super().setUp()
        from baton_v12.job_manager import manual
        from baton_v12.worker_manager import ControlStore
        from tests.job_manager.fixtures import admitted_manual, archive_receipt
        from tests.job_manager.test_job_control import controlled
        documents = acceptance_fixture(self, jobs_count=self.VISIBLE + self.ARCHIVED)
        for document in documents[:self.ARCHIVED]:
            for one in document["stages"]:
                archive_receipt(self.jobs, one["work_id"])
        grow_journal(self.jobs, self.JOURNAL, "job-000")
        self.session.open_work("0000000a-W9000")
        submit(self.jobs, submission(submission_id="integrate", jobs=[job("job-integrate", stages=[
            stage("implementation", "0000000a-W9000"),
            stage("integration", "0000000a-W9000", depends_on=[{"job_id": "job-integrate", "kind": "implementation"}])])]))
        submit(self.jobs, controlled("job-controlled", submission_id="controlled"))   # its fallback sweep advances the trusted clock
        admitted_manual(self.jobs, "host-closed", {"scope": ["docs"], "wall_seconds": 100})
        manual.close_job(self.jobs, "host-closed")
        self.control = ControlStore.open(self.control_path, incarnation="control", clock=self.clock)
        self.addCleanup(self.control.close)
        pad_control(self.control_path, self.CONTROL, self.UNCHECKED)
        self.acts.observation_cache = projection_cache.ObservationCache(self.control)

    def settle(self):
        """The new Jobs' admissions settle first: then nothing moves but the clock."""
        for _ in range(5):
            settled = projection_cache.store_watermark(self.jobs)
            sweep(self.jobs, self.acts, now=NOW)
            if projection_cache.store_watermark(self.jobs) == settled:
                return
        self.fail("the store never settled")

    def idle(self, minutes, read=None, io=None, poll=None, beat=None, woken=False, writer=None, intake=None):
        """Serve `minutes` idle minutes beside a publisher cycling each tick; answers (swept, reads, gate, CPU shares)
        plus, with `io` (a `(bytes, read calls)` counter of this process), each side's `(bytes, read calls)`.
        `read(status_read)`, when given, wraps the publisher's in-process status read. 0G2: with `poll` (a list),
        a plain `status` leaves a fresh-read request (`stack.requests_path`) before every cycle and `poll` collects
        whether that cycle's publication answered it (`stack.answered`). 0GW: `beat(tick)`, when given, runs before
        every cycle as another process would (a live attempt's heartbeat). 0EE: with `authority_path` set, the
        publisher's gate and read take that Authority store through the deployment configuration; `writer(tick)`
        (another process: outside both shares) and `intake(tick)` (the serving manager's own work between two runs:
        the scheduler's share) run before each publisher cycle; `woken` as `serve`."""
        import json
        import subprocess
        from baton_v12.job_manager import reading
        from baton_v12.job_manager.reading import WarmReads
        from tests.job_manager.test_job_control import at
        from tests.tools.test_stack import _FakeRead
        from tools import stack
        warm, spent = WarmReads(), {"reads": [], "publisher": 0.0, "io": [0, 0], "writer": 0.0, "writer_io": [0, 0]}
        self.addCleanup(warm.close)

        authority = getattr(self, "authority_path", None)

        def status_read(now):
            return reading.read_status(self.job_path, authority_uuid=self.jobs.authority_uuid, incarnation="publisher",
                                       clock=lambda: now, control_store=self.control_path, warm=warm, authority_store=authority)

        def start(_command, **_kwargs):
            now = at(self.seconds[0])
            spent["reads"].append(now)
            document = status_read(now) if read is None else read(lambda: status_read(now))
            return _FakeRead(subprocess.CompletedProcess([], 0, stdout=json.dumps(document), stderr=""), finished=True)
        settings = {"BATON_V12_JOB_STORE": self.job_path, "BATON_V12_CONTROL_STORE": self.control_path,
                    "BATON_V12_AUTHORITY_UUID": self.jobs.authority_uuid}
        if authority is not None:
            configuration = os.path.join(self.root, "deployment.json")
            with open(configuration, "w", encoding="utf-8") as held:
                json.dump({"authority_store": authority}, held)
            settings[stack.CONFIG_ENV] = configuration
        gate = stack.PublisherGate(clock=lambda: at(self.seconds[0]), monotonic=lambda: self.seconds[0])
        self.addCleanup(gate.close)
        state = os.path.join(self.root, "state")
        os.makedirs(state, exist_ok=True)
        publisher = stack.Publisher(state, settings, gate=gate, start=start)
        self.addCleanup(publisher.close)

        def cycle(tick):
            self.instants.append(at(self.seconds[0]))
            if beat is not None:
                beat(tick)
            if writer is not None:              # another process: counted in neither share
                before, started = io() if io is not None else (0, 0), time.process_time()
                writer(tick)
                spent["writer"] += time.process_time() - started
                after = io() if io is not None else (0, 0)
                spent["writer_io"] = [spent["writer_io"][n] + after[n] - before[n] for n in range(2)]
            if intake is not None:
                intake(tick)
            before = io() if io is not None else (0, 0)
            if poll is not None:
                stack.requests_path(state).mkdir(exist_ok=True)
                request = time.time_ns()
                place = stack.requests_path(state) / ("%d-%d" % (request, len(poll)))
                place.touch()
            started = time.process_time()
            publisher.cycle()
            spent["publisher"] += time.process_time() - started
            if poll is not None:
                place_of = stack.snapshot_path(state)
                published = json.loads(place_of.read_bytes()) if place_of.exists() else None
                poll.append(stack.answered(request, stack.read_started(published)))
                place.unlink()
            after = io() if io is not None else (0, 0)
            spent["io"] = [spent["io"][n] + after[n] - before[n] for n in range(2)]
        ticks = minutes * 60 // self.INTERVAL
        before = io() if io is not None else (0, 0)
        started = time.process_time()
        swept = self.serve(ticks, during=cycle, woken=woken)
        total = time.process_time() - started
        after = io() if io is not None else (0, 0)
        seconds = ticks * self.INTERVAL
        answer = (swept, spent["reads"], gate, (total - spent["publisher"] - spent["writer"]) / seconds, spent["publisher"] / seconds)
        if io is None:
            return answer
        return answer + (tuple(after[n] - before[n] - spent["io"][n] - spent["writer_io"][n] for n in range(2)), tuple(spent["io"]))

    def test_ten_idle_minutes_cost_each_process_under_a_few_percent(self):
        self.settle()
        retained = getattr(self.jobs, "_projection_snapshot_cache")["snapshot"]
        swept, reads, gate, scheduler, publishing = self.idle(self.MINUTES)
        ticks = self.MINUTES * 60 // self.INTERVAL
        self.assertEqual(swept, list(range(self.IDLE // self.INTERVAL, ticks + 1, self.IDLE // self.INTERVAL)),
                         "the scheduler sweeps only at its fallback, the waiting integration stage included")
        self.assertIsNotNone(projection_cache.cached_snapshot(self.jobs, None, None), "the retained snapshot is current")
        self.assertIs(getattr(self.jobs, "_projection_snapshot_cache")["snapshot"], retained,
                      "every fallback sweep answers the retained snapshot, a closed MANUAL Job held")
        self.assertEqual(len(reads), 2, "the publisher reads once, then at the backstop: %s" % reads)
        self.assertGreaterEqual(gate.renders, ticks - 4, "every other cycle re-rendered")
        self.assertLess(scheduler, self.SHARE, "scheduler %.2f%% of a core" % (100 * scheduler))
        self.assertLess(publishing, self.SHARE, "publisher %.2f%% of a core" % (100 * publishing))

    def test_0G2_a_plain_status_every_cycle_and_a_held_attempt_cost_no_read_and_no_sweep(self):
        """0G2 acceptance, MEASURED: copilots polling plain `status` made one full read each, and a held attempt
        (an `uncertain` runtime whose container exited) made every publisher cycle a full read and every scheduler
        tick a sweep, so team instances idled at a core each. With a plain `status` before EVERY cycle and such an
        attempt held, over three idle minutes: each request is answered by that cycle's publication with no read
        after the first (nothing changed), the scheduler sweeps only at its fallback, and each process costs under
        a few percent of a core. SIMULATION LABEL as the class's; the held attempt is observed at the fake provider
        boundary, its control-store row committed as production's runtime change commits it, and the engine (the
        scheduler's `_Engine`) lists this instance's one container exited. 0GW: the publisher asks no engine; the
        held attempt's files are its mark (it names no log room here)."""
        from tests.tools.test_stack import runtime_row
        submit(self.jobs, submission(submission_id="held", jobs=[job("job-held")]))
        sweep(self.jobs, self.acts, now=NOW)
        offer_id, attempt_id = identities(self.jobs.authority_uuid, "job-held/implementation", 1)
        self.acts.committed("claim", offer_id, {"offer_id": offer_id, "state": "claimed"})
        self.acts.observed("job-held/implementation", claimed_by=True,
                           runtime={"attempt_id": attempt_id, "runtime_id": "runtime-held",
                                    "execution_runtime": "uncertain", "cleanup": None, "assignment": None})
        runtime_row(self.control_path, "uncertain", attempt_id="attempt-held")
        self.engine.listing = "c1 exited\n"
        for _ in range(5):                  # what else moves settles first; the held stage never does
            sweep(self.jobs, self.acts, now=NOW)
        polled, minutes = [], 3
        swept, reads, gate, scheduler, publishing = self.idle(minutes, poll=polled)
        ticks = minutes * 60 // self.INTERVAL
        self.assertEqual(polled, [False] + [True] * (ticks - 1),
                         "every plain status answered by the cycle after it, once the first read has landed")
        self.assertEqual(len(reads), 1, "one read, then re-renders: %s" % reads)
        self.assertLessEqual(len(swept), ticks // (self.IDLE // self.INTERVAL) + 1, swept)
        # 0G2's acceptance is under 2% of a core each (review r1), tighter than the class's few percent.
        self.assertLess(scheduler, 0.02, "scheduler %.2f%% of a core" % (100 * scheduler))
        self.assertLess(publishing, 0.02, "publisher %.2f%% of a core" % (100 * publishing))


class AnAuthorityWriterCostsNearlyNothing(AnIdleInstanceOnALargeStoreCostsNearlyNothing):
    """0EE acceptance, MEASURED: 0E3's PushCoin-shaped store plus an Authority
    store, which the publisher's gate marks and its read takes, with the
    Authority writers an idle instance has: the serving manager's mail intake
    OPENING IT WRITABLY EVERY 10 s WITH NOTHING TO RECORD (the scheduler's
    share; `mail_intake.run` through `job_capture_command._open`) while the
    manager's wait ENDS EARLY AT EVERY INTERVAL (`mail_intake.pending()`
    answering yes while a message stays kept or unrecorded), and the team now
    and then marking a message read (`mail.mark_read`, FYI: another process, in
    neither share). Before: the writable close's TRUNCATE checkpoint of the
    empty WAL moved the Authority's `data_version` at every open, so the
    publisher read the whole instance every 10 s, and every early wake swept
    at its entry. Now each process stays under 2% of a core: the scheduler
    sweeps only at its fallback, the publisher reads once, once per read mark
    (a published mail count moved) and at its backstop.

    SIMULATION LABEL: as `AnIdleInstanceOnALargeStoreCostsNearlyNothing`,
    plus a real Authority store holding real incoming mail (`mail.post_text`
    through `post_work_discussion`) and real read marks; the early wakes are
    the serving loop's re-entry (`serve(woken=True)`)."""

    SHARE = 0.02
    WORK, MAIL, READ_AT = "0000000a-W9100", 4, (30, 90)     # read marks at 2.5 and 7.5 minutes

    def setUp(self):
        super().setUp()
        from baton_v12.authority import Authority
        from tests.tools.test_mail_running_job import Posting, message
        self.authority_path = os.path.join(self.root, "authority.sqlite3")
        self.posting = Posting()
        with Authority.create(self.authority_path, authority_uuid=self.jobs.authority_uuid) as authority:
            authority.create_work(self.WORK, "mail", operation_id="mail-work")
            for n in range(self.MAIL):
                self.posting.record_mail(authority, self.WORK, message("m%d" % n, "Message %d" % n))
        self.unread = [message("m%d" % n, "Message %d" % n)["message_id"] for n in range(self.MAIL)]

    def authority(self):
        from baton_v12.authority import Authority
        return Authority.open(self.authority_path, expected_authority_uuid=self.jobs.authority_uuid)

    def read_one(self, tick):
        """The team's `mail show` marking one message read (FYI), now and then."""
        from baton_v12 import mail
        if tick in self.READ_AT:
            with self.authority() as authority:
                marked = mail.mark_read(authority, self.posting.owner_of(authority), self.WORK, [self.unread.pop(0)])
                self.assertEqual(len(marked), 1)

    def open_writably(self, tick):
        """The serving manager's mail intake: a writable open with nothing to record, every 10 s."""
        if tick % 2 == 0:
            with self.authority():
                pass

    def test_ten_idle_minutes_cost_each_process_under_a_few_percent(self):
        self.settle()
        swept, reads, gate, scheduler, publishing = self.idle(self.MINUTES, woken=True, writer=self.read_one,
                                                               intake=self.open_writably)
        ticks = self.MINUTES * 60 // self.INTERVAL
        # An early wake's entry is the full tick one interval sooner (`fallback_due(entry=True)`).
        fallback = self.IDLE // self.INTERVAL - 1
        self.assertEqual(swept, list(range(fallback, ticks + 1, fallback)),
                         "early wakes sweep only at the fallback, never at each re-entry")
        self.assertLessEqual(len(reads), 2 + len(self.READ_AT),
                             "an empty writable open is no change to read; a read mark is one: %s" % reads)
        self.assertGreaterEqual(len(reads), 1 + len(self.READ_AT), "each read mark is read: %s" % reads)
        self.assertLess(scheduler, self.SHARE, "scheduler %.2f%% of a core" % (100 * scheduler))
        self.assertLess(publishing, self.SHARE, "publisher %.2f%% of a core" % (100 * publishing))


    def test_0GW_a_running_attempt_heartbeating_every_cycle_costs_no_read(self):
        """0GW acceptance, MEASURED: with an attempt running the publisher re-read every store back to back (a core
        on a team's stores). Its liveness heartbeat (`attempts.observe_activity`, every cycle here: the manager's is
        about every 12 s) and a plain `status` before every cycle, over three idle minutes: one read, every request
        answered by the cycle after it, every publication carrying the latest heartbeat, the publisher under 2% of
        a core. SIMULATION LABEL as the class's; the running attempt is a control-store row and its heartbeat the
        real writer, committed through the control store as the manager commits it."""
        import json
        from baton_v12.worker_manager import attempts
        from tests.tools.test_stack import runtime_row
        from tools import stack
        runtime_row(self.control_path, "running", attempt_id="attempt-run")
        self.settle()
        polled, minutes, beats = [], 3, []

        def beat(tick):
            beats.append(attempts.observe_activity(self.control, attempt_id="attempt-run", bytes_observed=4096 * tick))
        swept, reads, gate, _scheduler, publishing = self.idle(minutes, poll=polled, beat=beat)
        ticks = minutes * 60 // self.INTERVAL
        self.assertEqual(polled, [False] + [True] * (ticks - 1))
        self.assertEqual(len(reads), 1, "one read, then re-renders: %s" % reads)
        self.assertLess(publishing, 0.02, "publisher %.2f%% of a core" % (100 * publishing))
        live = json.loads(stack.snapshot_path(os.path.join(self.root, "state")).read_bytes())
        self.assertEqual(gate._cached["live"]["observed_at"], live["observed_at"])
        self.assertEqual(beats[-1]["bytes_observed"], 4096 * ticks)


class AWholeWarmReadReadsAgainOnlyTheRunsThatChanged(CacheCase):
    """0GW: a whole warm read (the publisher's) compares the store rows with the previous whole read's and reads
    again, through the scoped read, only the Runs whose rows changed or that have not ended; an archived or ended
    Run nothing touched -- nor any Run related to it (`read_snapshot._scope`) -- is the previous entry re-derived at
    the new instant. The document equals a cold whole read's at the same instant. SIMULATION LABEL: the real Job and
    control stores, the real status read (`reading.read_status`) and its warm memos; the provider side is the
    fixture's fake, whose completed stages a detached read sees claimed with no runtime."""

    ARCHIVED = 8

    def setUp(self):
        super().setUp()
        from baton_v12.job_manager import manual
        from baton_v12.worker_manager import ControlStore
        from tests.job_manager.fixtures import admitted_manual, archive_receipt
        from tests.job_manager.test_job_control import controlled
        documents = acceptance_fixture(self, jobs_count=12)
        for document in documents[:self.ARCHIVED]:
            for one in document["stages"]:
                archive_receipt(self.jobs, one["work_id"])
        submit(self.jobs, controlled("job-live", submission_id="live"))
        admitted_manual(self.jobs, "host-closed", {"scope": ["docs"], "wall_seconds": 100})
        manual.close_job(self.jobs, "host-closed")
        sweep(self.jobs, self.acts, now=NOW)
        self.control = ControlStore.open(self.control_path, incarnation="control", clock=self.clock)
        self.addCleanup(self.control.close)
        self.archived = {document["job_id"] for document in documents[:self.ARCHIVED]}

    def read(self, warm, now):
        from baton_v12.job_manager import reading
        return reading.read_status(self.job_path, authority_uuid=self.jobs.authority_uuid, incarnation="publisher",
                                   clock=lambda: now, control_store=self.control_path, warm=warm)

    def warmed(self):
        from baton_v12.job_manager.reading import WarmReads
        warm = WarmReads()
        self.addCleanup(warm.close)
        self.read(warm, NOW)
        self.assertEqual(warm.reused, 0, "the first whole read reads every Run")
        return warm

    def cold(self, now):
        from baton_v12.job_manager.reading import WarmReads
        warm = WarmReads()
        self.addCleanup(warm.close)
        return self.read(warm, now)

    def reused(self, warm, now):
        """The read at `now` and the Runs it reused (what `_incremental` was handed, or none)."""
        from unittest import mock
        from baton_v12.job_manager import reading
        with mock.patch.object(reading, "_incremental", wraps=reading._incremental) as spied:
            document = self.read(warm, now)
        return document, set(spied.call_args[0][0]) if spied.called else set()

    def defer(self, job_id):
        """A real committed act naming one Run's stage: a deferral of its owed act, as the scheduler writes it."""
        from baton_v12.job_manager import manager
        manager._defer(self.jobs, dict(stage_id=job_id + "/implementation", episode=1, act="conclude", attempt_id="attempt-x"),
                       dict(category="busy", code="quiescing", message="the runtime is still quiescing"))

    def test_a_change_to_one_live_run_reuses_the_archived_runs_and_equals_a_cold_read(self):
        warm = self.warmed()
        self.defer("job-live")
        document, reused = self.reused(warm, SOON)
        self.assertTrue(self.archived <= reused, reused)
        self.assertNotIn("job-live", reused, "the changed Run is read again")
        self.assertIn("host-closed", reused, "0H9 r2: an unrelated MANUAL Run is reused too")
        self.assertEqual((warm.reused, warm.reread), (len(reused), len(document["jobs"]) - len(reused)))
        self.assertEqual(document, self.cold(SOON))

    def test_nothing_changed_reuses_and_still_equals_a_cold_read_at_the_new_instant(self):
        from tests.job_manager.test_job_control import at
        warm = self.warmed()
        document, reused = self.reused(warm, at(4000))
        self.assertTrue(self.archived <= reused)
        self.assertEqual(document, self.cold(at(4000)), "clock-derived members re-derived at the new instant")

    def test_a_change_to_an_archived_run_reads_it_again(self):
        warm = self.warmed()
        one = sorted(self.archived)[0]
        self.defer(one)
        document, reused = self.reused(warm, SOON)
        self.assertNotIn(one, reused)
        self.assertTrue(self.archived - {one} <= reused)
        self.assertEqual(document, self.cold(SOON))

    def test_a_run_related_to_a_changed_one_is_read_again(self):
        from unittest import mock
        from baton_v12.job_manager import read_snapshot
        related = sorted(self.archived)[1]
        real = read_snapshot._scope

        def scope(connection, job_ids, *args, **kwargs):
            found = real(connection, job_ids, *args, **kwargs)
            if set(job_ids) == {related}:
                return (found[0] | {"job-live"},) + tuple(found[1:])
            return found
        with mock.patch.object(read_snapshot, "_scope", side_effect=scope):
            warm = self.warmed()
            self.defer("job-live")
            _document, reused = self.reused(warm, SOON)
        self.assertNotIn(related, reused, "its relation closure names the changed Run")
        self.assertTrue(self.archived - {related} <= reused)

    def pause(self, account="claude-acct"):
        """A real deployment-wide act every ready Job's view reads (`account_pause.state`), naming no Run's
        ownership: an account pause, through its own writer (`account_pause.pause`)."""
        from baton_v12.authority.catalog import _Owner
        from baton_v12.job_manager import account_pause
        owner = _Owner(self.jobs.authority_uuid, "fixture.owner", "principal:owner", 0, (str(self.root),))
        account_pause.pause(self.jobs, owner, operation_id="pause-" + account, account=account)

    def unselected(self):
        """A change naming no Run that no Run's view selects: a `meta` row of no reader."""
        self.jobs._connection.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('test.unowned', '1')")

    def pooled(self, warm, now, table="pool_workers", row=None):
        """The read at `now` after a change of a row naming no Run that a ready Job's view selects (the scheduler
        reads the whole pool). SIMULATED: the changed row, by the comparison a whole read makes (`reading._changed`)."""
        from unittest import mock
        from baton_v12.job_manager import reading
        real = reading._changed
        extra = ("jobs", table, row or {"worker_id": "added", "generation": 1})
        with mock.patch.object(reading, "_changed", side_effect=lambda before, after: real(before, after) + [extra]):
            return self.reused(warm, now)

    def test_0H9_a_change_no_run_is_named_by_reads_again_only_the_runs_whose_view_selected_it(self):
        """0H9 (supersedes 0GW's "a change no Run owns makes the read whole"): each Run is keyed on its own rows. 0H9
        r3 (review r2 items 3 and C-f): a change naming no Run (or naming one only inside, as a pause lists its
        running Jobs) reads again each open, MANUAL or host Run whose view selected that row (`WarmReads.deriving`),
        never a settled one; a row no view selected reads none again."""
        warm = self.warmed()
        self.unselected()
        document, reused = self.reused(warm, SOON)
        self.assertTrue(self.archived | {"job-live", "host-closed"} <= reused, reused)
        self.assertEqual(document, self.cold(SOON))
        self.pause()        # read again exactly where a view selected the pause journal; the document is the cold one
        document, reused = self.reused(warm, LATER)
        self.assertTrue(self.archived <= reused, reused)
        self.assertEqual(document, self.cold(LATER))
        _document, reused = self.pooled(warm, LATER)
        self.assertTrue(self.archived <= reused, reused)
        self.assertNotIn("job-live", reused, "a ready Job's view reads the pool")

    def test_0H9_r4_a_change_one_runs_own_part_selected_keeps_every_other_run_derived_with_it(self):
        """0H9 r4 (review r3 item 3): selections are kept per Run (`records.attributed`), not one index for every Run
        derived together: the first whole read derives `job-live` and `host-closed` together; a pool change only
        `job-live`'s own eligibility selected reads it again and keeps the open host Run. Near miss: a row of a table
        the derivation reads for every Run together (the enforced temp-space records) reads both open Runs again."""
        warm = self.warmed()
        document, reused = self.pooled(warm, SOON)
        self.assertNotIn("job-live", reused, "its own part reads the pool")
        self.assertIn("host-closed", reused, "derived with it, but its own part never read the pool")
        self.assertTrue(self.archived <= reused, reused)
        self.assertEqual(document, self.cold(SOON))
        _document, reused = self.pooled(warm, LATER, "temp_space_enforced", {"attempt_id": "x"})
        self.assertFalse({"job-live", "host-closed"} & reused, reused)
        self.assertTrue(self.archived <= reused, reused)

    def test_0H9_nothing_changed_reuses_every_run_open_and_manual_too_and_equals_a_cold_read(self):
        """The backstop's case: no row changed, so an open Run (its deadlines and timing re-derived at the new
        instant, `projection.at_instant`) and a MANUAL one (its wall budget) are reused too. 0H9 r2: and so they are
        after another Run's change (review r1 item 3); near miss: after a change no Run is named by that its view
        selected, an open Run is read again."""
        from tests.job_manager.test_job_control import at
        warm = self.warmed()
        self.reused(warm, at(10))
        document, reused = self.reused(warm, at(4000))
        self.assertTrue(self.archived | {"job-live", "host-closed"} <= reused, reused)
        self.assertEqual(document, self.cold(at(4000)), "clock-derived members re-derived at the new instant")
        self.defer(sorted(self.archived)[0])
        document, reused = self.reused(warm, at(4100))
        self.assertTrue({"job-live", "host-closed"} <= reused, reused)
        self.assertEqual(document, self.cold(at(4100)))
        _document, reused = self.pooled(warm, at(4200))
        self.assertNotIn("job-live", reused)

    def runtime_of(self, job_id, runtime, runtime_id):
        """SIMULATED: the control-store attempt row of `job_id`'s implementation attempt, runtime `runtime`, its
        container `runtime_id` (`attached_runtime`)."""
        _offer, attempt = identities(self.jobs.authority_uuid, job_id + "/implementation", 1)
        self.attached_runtime(attempt, runtime_id, runtime)
        return attempt

    def test_0H9_a_record_naming_only_a_runs_container_reads_only_that_run_again(self):
        """A record no ownership column names but that names a Run's attempt's runtime -- the memory-kill account of
        its ended container (`model_attribution.retain_memory`, the manager's writer), named by `runtime_id` alone --
        reads that Run again and keeps every other settled Run. Near miss: the same record for a container no attempt
        has is the instance's: the settled Runs are all kept."""
        from baton_v12.worker_manager import ControlStore, model_attribution
        one = sorted(self.archived)[0]
        attempt = self.runtime_of(one, "destroyed", "c" * 64)
        warm = self.warmed()
        with ControlStore.open(self.control_path, incarnation="memory", clock=self.clock) as store:
            self.assertIsNotNone(model_attribution.retain_memory(store, attempt, "c" * 64, {"memory_observation": {
                "oom_killed": True, "memory_bytes": 4096}}, ended=True))
        document, reused = self.reused(warm, SOON)
        self.assertNotIn(one, reused, "the Run whose container the record names is read again")
        self.assertTrue(self.archived - {one} <= reused, reused)
        self.assertEqual(document, self.cold(SOON))
        with ControlStore.open(self.control_path, incarnation="memory", clock=self.clock) as store:
            self.assertIsNotNone(model_attribution.retain_memory(store, "attempt-nobody", "d" * 64, {"memory_observation": {
                "oom_killed": True, "memory_bytes": 4096}}, ended=True))
        document, reused = self.reused(warm, SOON)
        self.assertTrue(self.archived <= reused, reused)
        self.assertEqual(document, self.cold(SOON))

    def test_0H9_a_heartbeat_alone_reads_no_run_again_and_the_reused_run_carries_it(self):
        """A liveness heartbeat (`attempts.observe_activity`: two columns the facts mark ignores) is no change: the
        running Run is reused and its heartbeat read again from the read's snapshot (`projection.reactivate`), so the
        document equals a cold read's."""
        from baton_v12.worker_manager import ControlStore, attempts
        attempt = self.runtime_of("job-live", "running", "e" * 64)
        warm = self.warmed()
        self.reused(warm, SOON)
        with ControlStore.open(self.control_path, incarnation="beat", clock=self.clock) as store:
            attempts.observe_activity(store, attempt_id=attempt, bytes_observed=8192)
        document, reused = self.reused(warm, LATER)
        self.assertIn("job-live", reused)
        self.assertEqual(document, self.cold(LATER))

    def test_0H9_a_run_still_shutting_down_or_integrating_is_never_reused(self):
        """Its cleanup is judged from the Authority and the integration store (`projection.cleanup_readers`), which no
        compared row covers; 0H9 r2 (review r1 concern): so is an integration claimed, answering or held -- it can
        complete through the coordinator and the Authority alone. Near misses: a complete shutdown and a completed
        integration are settled, an open Run with no cancellation is open, a settled Run with a live runtime too."""
        from baton_v12.job_manager import reading
        ended = {"job_id": "j", "stages": [{"state": "exceptional"}]}
        self.assertIsNone(reading._reuse_kind(dict(ended, cancellation={"shutdown": "within-bound"}), []))
        self.assertIsNone(reading._reuse_kind({"job_id": "j", "stages": [{"state": "integrating"}]}, []))
        for state in ("claimed", "answering", "exceptional"):
            self.assertIsNone(reading._reuse_kind({"job_id": "j", "stages": [{"kind": "integration", "state": state}]}, []), state)
        self.assertEqual(reading._reuse_kind({"job_id": "j", "stages": [{"kind": "integration", "state": "completed"}]}, []), "settled")
        self.assertEqual(reading._reuse_kind(dict(ended, cancellation={"shutdown": "complete"}), []), "settled")
        self.assertEqual(reading._reuse_kind(ended, [("attempt", ("live", "mark"))]), "open")
        self.assertEqual(reading._reuse_kind({"job_id": "j", "stages": [{"state": "queued"}]}, []), "open")
        self.assertEqual(reading._reuse_kind(dict(ended, mode="MANUAL"), []), "open")

    def test_0H9_r2_a_file_moving_while_a_run_is_derived_reads_it_again_next(self):
        """Review r1 concern: a live worker publishing an exchange event while a read derives its Run. The file
        identities that Run is next compared on are the ones taken BEFORE this read derived it (`WarmReads.reusable`),
        so the next read finds them moved and reads it again; the read after that reuses it. SIMULATED: the event is
        the mark (`attempts.live_files_mark`) moving inside the derivation."""
        from unittest import mock
        from baton_v12.job_manager import reading
        from baton_v12.worker_manager import attempts
        attempt = self.runtime_of("job-live", "running", "f" * 64)
        warm = self.warmed()
        marks = {"now": "before"}
        real = reading.status

        def deriving(*args, **kwargs):
            marks["now"] = "after"
            return real(*args, **kwargs)
        with mock.patch.object(attempts, "live_files_mark", side_effect=lambda store, one: [marks["now"]] if one == attempt else []):
            with mock.patch.object(reading, "status", side_effect=deriving):
                _document, reused = self.reused(warm, SOON)
            self.assertNotIn("job-live", reused, "its mark moved since the warm read")
            _document, reused = self.reused(warm, SOON)
            self.assertNotIn("job-live", reused, "the event landed while it was derived: read again")
            document, reused = self.reused(warm, SOON)
            self.assertIn("job-live", reused, "then reused")
        self.assertEqual(document, self.cold(SOON))

    def test_0H9_r3_a_read_where_nothing_committed_loads_neither_store(self):
        """Review r1/r2 item 4: the backstop's read (no commit since the bound read before it, `WarmReads.rows_of`)
        takes both stores' rows as that read loaded them and reads no table; it equals a cold read. Near miss: after a
        commit, the store is read again."""
        from unittest import mock
        from baton_v12.job_manager import read_snapshot
        from tests.job_manager.test_job_control import at
        warm = self.warmed()
        self.reused(warm, at(10))
        from baton_v12.worker_manager import schema
        listed = []

        class Tables(tuple):
            def __iter__(self):
                listed.append(1)
                return super().__iter__()
        with mock.patch.object(read_snapshot, "_read_tables", wraps=read_snapshot._read_tables) as loaded, \
                mock.patch.object(schema, "TABLES", Tables(schema.TABLES)):
            document, reused = self.reused(warm, at(4000))
        self.assertFalse(loaded.called, "no Job store table was read")
        self.assertEqual(listed, [], "no control-store table either")
        self.assertTrue(self.archived | {"job-live"} <= reused)
        self.assertEqual(document, self.cold(at(4000)))
        self.defer("job-live")
        with mock.patch.object(read_snapshot, "_read_tables", wraps=read_snapshot._read_tables) as loaded:
            document, _reused = self.reused(warm, at(4100))
        self.assertTrue(loaded.called)
        self.assertEqual(document, self.cold(at(4100)))

    def test_0H9_r2_a_change_of_temp_space_reads_again_the_open_runs_that_selected_it(self):
        """What a scoped read loads whole, whatever Run it names (`read_snapshot.load`: capacity, temp space), any
        open Run's view may read: its change reads again each that selected it (r3), though its row names one Run."""
        warm = self.warmed()
        named = sorted(self.archived)[0]
        _document, reused = self.pooled(warm, SOON, "temp_space_failed", {"attempt_id": "x", "job_id": named})
        self.assertTrue(self.archived - {named} <= reused, reused)
        self.assertNotIn("job-live", reused, "a ready Job's view reads the temp-space failures")

    def test_a_new_submission_is_read(self):
        """0H9 r2 (review r1 item 4, supersedes "the read is whole"): the new Run is read and takes its place in the
        whole read's order (`reading._run_ids`); every settled Run is still reused. Near miss: a submission sorting
        before the others' (`submission.job_rows` orders by submission) lands first, as in a cold read."""
        warm = self.warmed()
        submit(self.jobs, submission(submission_id="new", jobs=[job("job-new")]))
        document, reused = self.reused(warm, SOON)
        self.assertIn("job-new", [one["job_id"] for one in document["jobs"]])
        self.assertTrue(self.archived <= reused, reused)
        self.assertEqual(document, self.cold(SOON))
        submit(self.jobs, submission(submission_id="0-first", jobs=[job("job-first")]))
        document, reused = self.reused(warm, LATER)
        self.assertTrue(self.archived <= reused, reused)
        self.assertEqual(document, self.cold(LATER))
        # 0J1 r2 (review C-d): placed where a whole read places it (`projection.run_order`: by submission), first
        # for one sorting first and last (the near miss) for one sorting last.
        for submission_id, name, at in (("0", "job-0", 0), ("zzz-last", "job-zzz-last", -1)):
            submit(self.jobs, submission(submission_id=submission_id, jobs=[job(name)]))
            document, reused = self.reused(warm, LATER)
            self.assertTrue(self.archived <= reused, (submission_id, reused))
            ordinary = [one["job_id"] for one in document["jobs"] if one.get("mode") != "MANUAL"]
            self.assertEqual(ordinary[at], name, ordinary)
            self.assertEqual(document, self.cold(LATER))

    def test_r2_a_reused_runs_attempt_files_moving_reads_it_again(self):
        """Review r1 EDGE: reuse keeps the file checks an ended attempt's memo makes (`attempts._ended_memo`): a log
        room or custody identity that moved with no store write reads that Run again; the others stay reused."""
        from unittest import mock
        from baton_v12.worker_manager import attempts
        from tests.tools.test_stack import runtime_row
        one = sorted(self.archived)[0]
        _offer, target = identities(self.jobs.authority_uuid, one + "/implementation", 1)
        runtime_row(self.control_path, "destroyed", attempt_id=target)    # an ended runtime: its files are checked
        warm = self.warmed()
        real = attempts._log_room_identity
        with mock.patch.object(attempts, "_log_room_identity",
                               side_effect=lambda store, attempt: ("moved",) if attempt == target else real(store, attempt)):
            _document, reused = self.reused(warm, SOON)
        self.assertNotIn(one, reused)
        self.assertTrue(self.archived - {one} <= reused, reused)
        _document, reused = self.reused(warm, SOON)
        self.assertNotIn(one, reused, "moved back: read again once more")
        _document, reused = self.reused(warm, SOON)
        self.assertIn(one, reused, "then reused")

    def test_r3_an_ended_run_whose_attempt_may_still_run_is_reused_only_on_its_live_mark(self):
        """Review r2 C-f / K: a Run can end (exceptional) with its worker still running; its exchange still moves, so
        that attempt's log room is never enumerated by the ended check (`attempts._ended_identity`). 0H9: it is reused
        only while the mark the publisher watches holds (`attempts.live_files_mark`, through the room's no-follow
        descriptor); that mark moving reads it again. 0H9 r2: it is an open Run: another Run's change keeps it, a
        change no Run is named by that its view selected reads it again."""
        from unittest import mock
        from baton_v12.worker_manager import attempts
        from tests.tools.test_stack import runtime_row
        warm = self.warmed()
        one = sorted(self.archived)[0]
        _offer, target = identities(self.jobs.authority_uuid, one + "/implementation", 1)
        runtime_row(self.control_path, "running", attempt_id=target)
        listed = []
        real = attempts._log_room_identity
        with mock.patch.object(attempts, "_log_room_identity",
                               side_effect=lambda store, attempt: listed.append(attempt) or real(store, attempt)):
            document, reused = self.reused(warm, SOON)
            self.assertNotIn(one, reused)
            self.assertTrue(self.archived - {one} <= reused, reused)
            self.defer("job-live")
            document, reused = self.reused(warm, SOON)
            self.assertIn(one, reused, "0H9 r2: another Run's change, its live mark holds: reused")
            document, reused = self.pooled(warm, SOON)
            self.assertNotIn(one, reused, "a change its view selected: read again, as an open Run")
            document, reused = self.reused(warm, SOON)
            self.assertIn(one, reused, "nothing changed and its live mark holds")
            with mock.patch.object(attempts, "live_files_mark", return_value=["moved"]):
                _document, reused = self.reused(warm, SOON)
            self.assertNotIn(one, reused, "its live mark moved")
        self.assertNotIn(target, listed, "a live attempt's room is never listed")
        self.assertEqual(document, self.cold(SOON))
        runtime_row(self.control_path, "destroyed", every=True)
        self.reused(warm, SOON)
        _document, reused = self.reused(warm, SOON)
        self.assertIn(one, reused, "the near miss: once its runtime ended, reused again")


        warm = self.warmed()
        warm.context = ["another configuration"]
        _document, reused = self.reused(warm, SOON)
        self.assertEqual(reused, set())

    # 0J1 (2026-12-28, PushCoin live: the publisher's reader at a core while Runs started and ended): every attempt
    # start and end writes records that name their Run only THROUGH another record -- its tokens (`owner`,
    # `container`, `launch`), provider selection (nested), manifest, memory observation (`runtime_id`) -- and each
    # made the read whole (28 s on a copy of the team's stores), with every ended attempt derived again (8 s).

    def ended_runtime(self, attempt_id, runtime_id):
        """SIMULATED: an ended runtime of `attempt_id` attached as `runtime_id` (`attached_runtime`)."""
        self.attached_runtime(attempt_id, runtime_id, "destroyed")

    def attached_runtime(self, attempt_id, runtime_id, runtime, *more):
        """SIMULATED: `attempt_id`'s runtime in state `runtime` attached as `runtime_id` (`test_stack.runtime_row`),
        then each further `(statement, parameters)` of `more` on the same control-store connection."""
        from baton_v12.worker_manager import ControlStore
        from tests.tools.test_stack import runtime_row
        runtime_row(self.control_path, runtime, attempt_id=attempt_id)
        store = ControlStore.open(self.control_path, incarnation="runtime-row", clock=self.clock)
        try:
            store._connection.execute("UPDATE attempts SET runtime_id = ? WHERE runtime_attempt_id = ?", (runtime_id, attempt_id))
            for statement, parameters in more:
                store._connection.execute(statement, parameters)
        finally:
            store.close()

    def journal(self, kind, operands, name):
        """SIMULATED: one committed journalled act of `kind` with `operands`, through the control store's journal."""
        from baton_v12.worker_manager.store import manager_signature
        self.control.transact(kind + ":" + name, kind, manager_signature(kind, operands), lambda _connection: dict(operands))

    def attempt_of(self, job_id):
        return identities(self.jobs.authority_uuid, job_id + "/implementation", 1)[1]

    def test_0J1_an_attempt_ending_named_only_by_its_runtime_reads_only_its_run_again(self):
        """The real memory-kill record of an ended container (`model_attribution.retain_memory`) names only the
        runtime: it is that attempt's Run's (the attempt row naming the runtime), the other archived Runs stay
        reused, and the document equals a cold read's."""
        from baton_v12.worker_manager import model_attribution
        one = sorted(self.archived)[0]
        self.ended_runtime(self.attempt_of(one), "runtime-one")
        warm = self.warmed()
        self.assertIsNotNone(model_attribution.retain_memory(self.control, self.attempt_of(one), "runtime-one",
                                                             {"memory_observation": {"oom_killed": False, "memory_bytes": 4096}}, ended=True))
        document, reused = self.reused(warm, SOON)
        self.assertNotIn(one, reused)
        self.assertTrue(self.archived - {one} <= reused, reused)
        self.assertEqual(document, self.cold(SOON))

    def test_0J1_a_token_and_a_selection_name_their_run_through_the_attempt(self):
        """A token's acquisition names its attempt (`attempt`), a provider selection names it nested (`delivery`),
        and the token's later acts name only its `owner` (the acquisition's) and `container` (the attempt's runtime):
        each reads only that Run again."""
        one, two = sorted(self.archived)[:2]
        self.ended_runtime(self.attempt_of(two), "runtime-two")
        warm = self.warmed()
        self.journal("resource-token.acquired", {"attempt": self.attempt_of(one), "execution": self.attempt_of(one), "domain": "workspace:1:2",
                                                 "generation": 1, "owner": "owner-one"}, "a")
        self.journal("provider.selection", {"delivery": {"attempt_id": self.attempt_of(one), "adapter_digest": "sha256:" + "1" * 64},
                                            "phase": "implementation"}, "b")
        _document, reused = self.reused(warm, SOON)
        self.assertNotIn(one, reused)
        self.assertTrue(self.archived - {one} <= reused, reused)
        self.journal("resource-token.launch", {"domain": "workspace:1:2", "generation": 1, "launch": "runtime.start:x", "owner": "owner-one"}, "c")
        _document, reused = self.reused(warm, SOON)
        self.assertNotIn(one, reused, "its owner names it through the acquisition")
        self.assertTrue(self.archived - {one} <= reused, reused)
        self.journal("resource-token.activating", {"container": "runtime-two", "domain": "workspace:3:4", "generation": 1, "owner": "owner-two"}, "d")
        document, reused = self.reused(warm, SOON)
        self.assertNotIn(two, reused, "its container is the attempt's runtime")
        self.assertTrue(self.archived - {two} <= reused, reused)
        self.assertEqual(document, self.cold(SOON))

    def test_0J1_near_miss_a_runtime_no_attempt_names_reads_no_settled_run_again(self):
        """J15G (owner ruling 2026-12-28, item 3: 0H9's rule holds): a memory record of a runtime no attempt names
        names no Run, so it is a shared row -- no settled Run is read again, and the document is the cold one."""
        from baton_v12.worker_manager import model_attribution
        warm = self.warmed()
        model_attribution.retain_memory(self.control, "attempt-" + "0" * 64, "runtime-nobody",
                                        {"memory_observation": {"oom_killed": False, "memory_bytes": 4096}}, ended=True)
        document, reused = self.reused(warm, SOON)
        self.assertTrue(self.archived <= reused, reused)
        self.assertEqual(document, self.cold(SOON))

    def lock(self, name, listed):
        """A real account lock through its writer on the Job store (`worker_lock.lock`), its record listing `listed`
        as live stages. SIMULATED: which allocations it finds (`worker_lock.live_on`) and how each moves off."""
        from unittest import mock
        from baton_v12.authority.catalog import _Owner
        from baton_v12.job_manager import worker_lock
        owner = _Owner(self.jobs.authority_uuid, "fixture.owner", "principal:owner", 0, (str(self.root),))
        found = [dict(worker_id="worker-1", run=job_id, phase="implementation", stage_id=job_id + "/implementation", attempt=self.attempt_of(job_id),
                      state="reserved", stage={}) for job_id in listed]
        with mock.patch.object(worker_lock, "live_on", return_value=found), \
                mock.patch.object(worker_lock, "_move_off", return_value=dict(settle=None, reassign=None, next="left to finish")):
            worker_lock.lock(self.jobs, owner, operation_id="lock-" + name, account="acct-" + name, reason="maintenance", selector="fixture")

    def test_0J1_near_miss_a_deployment_wide_act_listing_runs_reads_only_the_selecting_runs_again(self):
        """J15G (owner ruling 2026-12-28, item 3: 0H9's rule holds; review r2 item 3): a record LISTING Runs -- a
        lock's `live_stages`, written to the Job store by its own writer -- never makes the read whole and never reads
        a Run again for being listed (`run_scope.atoms`: never inside a list). job-live's view reads the locks
        (SIMULATED: its own part of the status derivation, `records.attributed` -- each of its stages'
        `projection._with_review_hold` -- also asks `worker_lock.state`, as a ready Job's eligibility does): it is read
        again after each lock, listed or not; the listed Runs whose views did not
        select the lock -- the host Run (open) and a settled one -- are reused, exactly as for a lock listing nothing
        (the near miss); the document is the cold one."""
        from unittest import mock
        from baton_v12.job_manager import projection, worker_lock
        real = projection._with_review_hold

        def held(store, stage, operations):
            if str(stage.get("stage_id", "")).startswith("job-live/"):
                worker_lock.state(store)
            return real(store, stage, operations)
        with mock.patch.object(projection, "_with_review_hold", side_effect=held):
            warm = self.warmed()
            self.lock("none", [])
            _document, unlisted = self.reused(warm, SOON)
            self.assertNotIn("job-live", unlisted, "its view selected the lock: read again")
            self.lock("listed", ["host-closed", sorted(self.archived)[0]])
            document, reused = self.reused(warm, LATER)
            self.assertEqual(reused, unlisted, "being listed reads no Run again")
            self.assertIn("host-closed", reused, "listed, its view selected no lock")
            self.assertTrue(self.archived <= reused, reused)
            self.assertNotIn("job-live", reused, "its view selected the lock: read again")
            self.assertEqual(document, self.cold(LATER))

    def admitted(self, observation_factory=None):
        """SIMULATED Authority beside the fixture's stores; the read through it composes the admission report (what
        the publisher's reader composes: `admission_drain.report`, its `run_states` and recovery inventory), through
        `observation_factory` when given (`running_live`)."""
        from baton_v12.authority import Authority
        path = os.path.join(self.root, "authority.sqlite3")
        authority = Authority.create(path, authority_uuid=self.jobs.authority_uuid)
        self.addCleanup(authority.dispose)
        from baton_v12.job_manager import reading

        def read(warm, now):
            return reading.read_status(self.job_path, authority_uuid=self.jobs.authority_uuid, incarnation="publisher", clock=lambda: now,
                                       control_store=self.control_path, warm=warm, authority_store=path, instance_id=self.jobs.authority_uuid,
                                       observation_factory=observation_factory)
        self.read = read

    def running_live(self):
        """Review r2 #8: job-live's implementation EXECUTING as the publisher's reader projects it -- the job store's
        episode adopting the claim (the fake manager's claim, swept), the control store's claimed offer for its
        attempt (SIMULATED row, as `test_attempts` writes one) and its attached running runtime, and the worker's
        exchange `working` (SIMULATED at the provider boundary: the observation factory's `observe_exchange`). Answers
        the observation factory the reads take (`admitted`)."""
        import types
        stage_id = "job-live/implementation"
        offer_id, attempt_id = identities(self.jobs.authority_uuid, stage_id, 1)
        self.acts.committed("claim", offer_id, {"offer_id": offer_id, "state": "claimed"})
        self.acts.observed(stage_id, claimed_by=True)
        sweep(self.jobs, self.acts, now=NOW)
        self.attached_runtime(attempt_id, "runtime-live", "running", (
                "INSERT INTO offers (offer_id, work_id, authority_uuid, participant, runtime_attempt_id, incarnation, input_digest, "
                "policy_digest, profile_digest, verifier, verifier_spent, work_scope, work_route, claim_event_seq, claim_principal, "
                "claim_scope, claim_role, claim_grant, claim_policy_generation, issued_at, expires_at, state, intent_digest, accepted_at, "
                "settle_by, claim_operation_id, claim_signature) VALUES (?, 'work-live', ?, 'worker.one', ?, 'm', 'd', 'd', 'p', 'v', 1, "
                "'scope', 'route', 2, 'principal:one', 'scope', 'route', 'direct', 1, ?, ?, 'claimed', 'i', ?, ?, 'claim:live', 's')",
                (offer_id, self.jobs.authority_uuid, attempt_id, NOW, NOW, NOW, NOW)))
        working = {"transport": "baton.worker-exchange/1", "sequence_id": "sequence-live", "state": "working"}
        return lambda jobs, control: types.SimpleNamespace(observe_exchange=lambda stage, *a, **k: dict(working) if stage["attempt_id"] == attempt_id else None)

    def stage_state(self, document, stage_id):
        return next(stage["state"] for job in document["jobs"] for stage in job.get("stages") or () if stage.get("stage_id") == stage_id)

    def counted(self, warm, now):
        """The read at `now`, the Runs it reused; the Runs `run_states` decided, the Runs whose stages it observed
        (`projection.observing`, the one boundary of every stage observation) and whose Job metadata it derived
        (`project_views.binding`, one of `projection.materialized`'s per-Job members); the attempts an ended attempt's
        derivation was computed for (`attempts._ended_memo` deriving, not answering a kept one); and the Runs whose
        stages' pending endings were derived (`ending._pending_of`)."""
        from unittest import mock
        from baton_v12.job_manager import admission_drain, ending, project_views, projection
        from baton_v12.worker_manager import attempts
        counts = {name: set() for name in ("decided", "observed", "described", "derived", "pended")}
        inside = []
        real_states, real_observing, real_memo = admission_drain.run_states, projection.observing, attempts._ended_memo
        real_binding, real_pending = project_views.binding, ending._pending_of

        def states(store, job_ids, operations=None):
            # J15G: on the base a reused Run's answer is kept by `WarmReads.states` (0H9), which asks `run_states`
            # only for the others: every Run it is asked about is decided.
            counts["decided"].update(job_ids)
            inside.append(True)
            try:
                return real_states(store, job_ids, operations)
            finally:
                inside.pop()

        def observing(store, operations, attempt, job, **named):
            if inside:
                counts["observed"].add(job["job_id"])
            return real_observing(store, operations, attempt, job, **named)

        def binding(store, job_id):
            if inside:
                counts["described"].add(job_id)
            return real_binding(store, job_id)

        def memo(store, attempt_id, key, compute, also=None):
            return real_memo(store, attempt_id, key, lambda one: counts["derived"].add(attempt_id) or compute(one), also)

        def pending(store, stage_id, rows, superseded):
            counts["pended"].add(rows[stage_id]["job_id"])
            return real_pending(store, stage_id, rows, superseded)
        with mock.patch.object(admission_drain, "run_states", side_effect=states), \
                mock.patch.object(projection, "observing", side_effect=observing), \
                mock.patch.object(project_views, "binding", side_effect=binding), \
                mock.patch.object(ending, "_pending_of", side_effect=pending), \
                mock.patch.object(attempts, "_ended_memo", side_effect=memo):
            document, reused = self.reused(warm, now)
        return document, reused, counts

    def test_0J1_a_change_to_one_run_decides_and_derives_again_only_what_it_reads_again(self):
        """Bounded work per read with a Run executing (review r1 #8: its runtime running): after a change to it in
        both stores (a deferral, its attempt's provider selection), `run_states` decides only the Runs the read did
        not reuse and observes only their stages (C-b, C-c: a whole snapshot no longer composes every stage), and no
        ended attempt of a reused Run is derived again; the document equals a cold read's. Near miss: a change no Run
        owns decides and derives every one again."""
        self.admitted(self.running_live())
        for one in self.archived:
            self.ended_runtime(self.attempt_of(one), "runtime-" + one)
        ended = {self.attempt_of(one) for one in self.archived}
        for one in self.archived | {"job-live"}:
            # SIMULATED role bindings (the scheduler's row, `scheduler.py`): the Runs `run_states` is asked about.
            self.jobs._connection.execute("INSERT INTO role_assignments (job_id, role, worker_id, participant, canonical_principal) "
                                          "VALUES (?, 'implementation', 'worker-1', 'worker.one', 'principal:one')", (one,))
        warm = self.warmed()
        document, reused, counts = self.counted(warm, SOON)
        decided, observed, derived = counts["decided"], counts["observed"], counts["derived"]
        self.assertEqual(self.stage_state(document, "job-live/implementation"), "running", "measured while it executes")
        self.assertTrue(self.archived <= reused)
        self.assertEqual(decided & self.archived, set(), "nothing changed: no reused Run decided again")
        self.assertEqual(derived & ended, set(), "nothing changed: no ended attempt derived again")
        self.defer("job-live")
        self.journal("provider.selection", {"delivery": {"attempt_id": self.attempt_of("job-live")}, "phase": "implementation"}, "live")
        document, reused, counts = self.counted(warm, SOON)
        decided, observed, derived = counts["decided"], counts["observed"], counts["derived"]
        self.assertEqual(self.stage_state(document, "job-live/implementation"), "running")
        self.assertTrue(self.archived <= reused, reused)
        self.assertIn("job-live", decided)
        self.assertEqual(decided & reused, set(), "a reused Run's terminal answer is kept")
        self.assertEqual(observed, {"job-live"}, "only the decided Runs' stages are observed")
        self.assertEqual(counts["described"], {"job-live"}, "review r2 #4: only the decided Runs' Job metadata is derived")
        self.assertEqual(counts["pended"] & reused, set(), "review r2 #4: no reused Run's pending endings are derived again")
        self.assertIn("job-live", counts["pended"])
        self.assertEqual(derived & ended, set(), "a commit no record of their Runs saw keeps their derivations")
        self.assertEqual(document, self.cold(SOON))
        # J15G (join, pending owner ruling): 0J1's near miss here -- a change no Run owns reads every Run again -- is
        # the opposite of 0H9's accepted rule (a shared row reads only the open Runs whose view selected it,
        # `test_0H9_a_change_no_run_is_named_by_reads_again_only_the_runs_whose_view_selected_it`); the near miss
        # below is the one both accept: a read not compared with a predecessor (a new reader) decides and derives
        # every one again.
        from baton_v12.job_manager.reading import WarmReads
        fresh = WarmReads()
        self.addCleanup(fresh.close)
        document, reused, counts = self.counted(fresh, SOON)
        self.assertEqual(reused, set())
        self.assertTrue(self.archived <= counts["decided"])
        self.assertEqual(counts["derived"] & ended, ended, "the near miss: a whole read derives every ended attempt again")
        self.assertTrue(self.archived <= counts["pended"], "and every Run's pending endings")
        self.assertEqual(document, self.cold(SOON))

    def test_0J1_r2_the_inventory_keeps_an_ended_attempts_runtime_until_its_provider_home_moves(self):
        """Review r1 EDGE (recovery inventory memo): the admission report's recovery inventory keeps an ENDED attempt's
        runtime facts (`attempts.attempt_runtime_of`) across whole reads, keyed also by the provider home they read
        (`model_attribution.home_identity_of`, SIMULATED here per attempt): one whose home moved is derived again,
        an equal identity is not (near miss); r3: its workspace token's records are kept as well (`tokens.generation_of`).
        J15G: on the base (0H9 r2) the inventory keeps each ended attempt's whole entry (`attempts._inventory_entry`:
        its runtime facts and token), counted here; other readers of a runtime (a held attempt's facts,
        `owner_settlement.held_facts`, 0EC) are not the inventory's."""
        from unittest import mock
        from baton_v12.worker_manager import attempts, model_attribution, tokens
        self.admitted()
        for one in self.archived:
            self.ended_runtime(self.attempt_of(one), "runtime-" + one)
        ended = {self.attempt_of(one) for one in self.archived}
        homes = {one: ("home", 1) for one in ended}
        derived, tokened = [], []
        real_entry, real_generation = attempts._inventory_entry, tokens.generation_of
        with mock.patch.object(model_attribution, "home_identity_of", side_effect=lambda store, one: homes.get(one, ("no-selection",))), \
                mock.patch.object(attempts, "_inventory_entry", side_effect=lambda store, row, **named: derived.append(row["runtime_attempt_id"]) or real_entry(store, row, **named)), \
                mock.patch.object(tokens, "generation_of", side_effect=lambda store, domain, **named: tokened.append(named.get("execution")) or real_generation(store, domain, **named)):
            warm = self.warmed()
            self.assertTrue(ended <= set(derived), "the first read derives them")
            for moved, expected in ((None, set()), ("same", set()), ("moved", {sorted(ended)[0]})):
                one = sorted(ended)[0]
                if moved == "same":
                    homes[one] = tuple(["home", 1])
                elif moved == "moved":
                    homes[one] = ("home", 2)
                del derived[:], tokened[:]
                _document, reused = self.reused(warm, SOON)
                self.assertEqual(set(derived) & ended, expected, moved)
                # Review r2 EDGE: and the Run whose provider home moved is read again (its attribution holder).
                self.assertEqual({job for job in self.archived if self.attempt_of(job) in expected} & reused, set(), moved)
                # r3: and its workspace token's records are kept too; its `expired` is judged at each read
                # (`test_0J1_r3_the_inventory_keeps_a_tokens_records_and_judges_its_expiry_at_each_read`).
                self.assertEqual(set(tokened) & (ended - expected), set(), "no kept token's records are read again but a Run read again")

    def test_0J1_r3_the_inventory_keeps_a_tokens_records_and_judges_its_expiry_at_each_read(self):
        """Review r1 EDGE (an obsolete `expired` across a deadline): the recovery inventory keeps a workspace token's
        records (`tokens.token_of`, SIMULATED here) across reads with no store write, and judges `expired` at each
        read's instant (J15G: the base's `tokens._expired_at`, 0H9 r2, which 0J1's `_expired` duplicated): the deadline
        passing with no write flips it. Near miss: a store write derives them again. J15G (review r2 item 1): for an
        ENDED attempt (its whole entry kept, `_ended_memo`) and a RUNNING one (its token's records kept on its own
        rows, its runtime read fresh) alike."""
        for index, runtime in enumerate(("destroyed", "running")):
            with self.subTest(runtime=runtime):
                self.token_kept(self.attempt_of(sorted(self.archived)[index]), runtime)

    def token_kept(self, attempt, runtime):
        from unittest import mock
        from baton_v12.worker_manager import ControlStore, attempts, tokens
        from tests.tools.test_stack import runtime_row
        runtime_row(self.control_path, runtime, attempt_id=attempt)
        now = ["2026-12-14T18:00:00.000Z"]
        store = ControlStore.open(self.control_path, incarnation="inventory", clock=lambda: now[0])
        self.addCleanup(store.close)
        derived = []

        def standing(control, domain, generation):
            derived.append(generation)
            return {"expires_at": "2026-12-14T18:05:00.000Z", "expiry_judged_at": None, "generation": generation, "expired": False}

        def token():
            return next(one["token"] for one in attempts.runtime_recovery_inventory(store) if one["attempt_id"] == attempt)
        with mock.patch.object(tokens, "generation_of", side_effect=lambda store, domain, execution=None, operation=None: 1 if execution == attempt else None), \
                mock.patch.object(tokens, "token_of", side_effect=standing):
            self.assertFalse(token()["expired"])
            now[0] = "2026-12-14T18:06:00.000Z"
            self.assertTrue(token()["expired"], "the deadline passed with no store write")
            self.assertEqual(len(derived), 1, "its records were kept")
            store._connection.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('test.write', '1')")
            self.assertTrue(token()["expired"])
            self.assertEqual(len(derived), 2, "the near miss: a store write derives them again")

    def test_0J1_r2_a_provider_homes_identity_moves_with_what_status_of_reads(self):
        """`provider_home.status_identity`, the key the inventory keeps a runtime on: equal while nothing moved (the
        near miss), and moved by a same-size rewrite of the record, a permission change and its removal -- each a
        change of what `status_of` answers or could answer."""
        from baton_v12.worker_manager import provider_home
        root = os.path.realpath(os.path.join(self.root, "homes"))
        bound = {"authority_uuid": self.jobs.authority_uuid, "job_id": "job-x", "worker_id": "worker-1"}
        home = provider_home.location(root, bound)
        os.makedirs(home)
        os.chmod(home, 0o700)
        record = os.path.join(home, "record.json")
        self.assertEqual(provider_home.status_of(root, bound)["state"], "unknown")

        def write(holder):
            # The real writer (`provider_home._write`: a durable replace, mode 0600).
            with provider_home._directory(home) as fd:
                provider_home._write(fd, {"schema": provider_home.SCHEMA, "identity": bound, "state": "ready", "holder": holder})
        write("holder-1")
        first = provider_home.status_identity(root, bound)
        self.assertEqual(provider_home.status_of(root, bound)["holder"], "holder-1")
        self.assertEqual(provider_home.status_identity(root, bound), first, "nothing moved")
        write("holder-2")
        second = provider_home.status_identity(root, bound)
        self.assertNotEqual(second, first, "a same-size rewrite")
        self.assertEqual(provider_home.status_of(root, bound)["holder"], "holder-2")
        os.chmod(home, 0o755)
        third = provider_home.status_identity(root, bound)
        self.assertNotEqual(third, second, "a permission change")
        self.assertEqual(provider_home.status_of(root, bound)["state"], "unknown")
        os.chmod(home, 0o700)
        os.unlink(record)
        self.assertNotIn(provider_home.status_identity(root, bound), (first, second, third), "removed")
        self.assertEqual(provider_home.status_identity(None, bound), ("no-root",))


class EachRunsKeptAnswersAreKeyedOnItsOwnRows(unittest.TestCase):
    """0H9: what a warm whole read keeps per Run besides its entry -- its attempts' ended derivations
    (`records.watermark_memo(owner=...)`) and its terminality (`reading.WarmReads.states`) -- is kept across another
    Run's change and derived again on its own. 0H9 r2 (review r1 C-e): an ended derivation is keyed on the rows it
    selected (`records._tracked`, `WarmScope.forget`), so a change no Run is named by -- the instance's -- derives
    again only the derivations that selected that row. Pure: detached `Records` and the memo the warm reader binds,
    no store."""

    def bound(self, version, rows=("store", 1, "rows", 0), tables=None):
        from baton_v12.records import Records
        records = Records(tables or {"operations": [{"operation_id": "op-a", "kind": "k"}, {"operation_id": "op-b", "kind": "k"}]})
        records.warm, records.warm_mark, records.warm_quiet = self.scope, ("store", 1, version, version), ("store", 1, "facts", version)
        records.warm_rows = rows
        return type("Store", (), {"_connection": records})()

    def derive(self, operation_id):
        from baton_v12.records import read_rows

        def derive(store):
            self.derived.append(operation_id)
            return [dict(row) for row in read_rows(store._connection, "operations", equal=(("operation_id", operation_id),))]
        return derive

    def test_an_ended_attempts_memo_is_derived_again_only_when_a_row_it_selected_changes(self):
        from baton_v12.records import WarmScope, watermark_memo
        self.scope, self.derived = WarmScope(), []
        first = watermark_memo(self.bound(1), "a", self.derive("op-a"), quiet=True, owner="attempt-a")
        self.assertEqual(first, [{"operation_id": "op-a", "kind": "k"}])
        # The store's version moved (any change): kept.
        watermark_memo(self.bound(2), "a", self.derive("op-a"), quiet=True, owner="attempt-a")
        self.assertEqual(self.derived, ["op-a"])
        # A changed row it did not select (another record, of any Run or none): kept.
        self.scope.forget({"operations": [{"operation_id": "op-b", "kind": "k"}], "meta": [{"key": "x"}]})
        watermark_memo(self.bound(3), "a", self.derive("op-a"), quiet=True, owner="attempt-a")
        self.assertEqual(self.derived, ["op-a"])
        # A changed row it selected: derived again.
        self.scope.forget({"operations": [{"operation_id": "op-a", "kind": "changed"}]})
        watermark_memo(self.bound(4), "a", self.derive("op-a"), quiet=True, owner="attempt-a")
        self.assertEqual(self.derived, ["op-a", "op-a"])
        # A read the reader did not compare (`warm_rows` moved): derived again.
        watermark_memo(self.bound(4, rows=("store", 1, "rows", 1)), "a", self.derive("op-a"), quiet=True, owner="attempt-a")
        self.assertEqual(len(self.derived), 3)
        # Near miss: a memo naming no owner is keyed on the store's version, as before.
        watermark_memo(self.bound(4), "plain", self.derive("op-a"), quiet=True)
        watermark_memo(self.bound(5), "plain", self.derive("op-a"), quiet=True)
        self.assertEqual(len(self.derived), 5)

    def test_a_kept_inner_derivation_counts_its_selections_for_the_enclosing_one(self):
        """The enclosing derivation is derived after its inner one was kept (a snapshot memo of this read): the
        inner's selections still count for it, so a change of the inner's row derives the enclosing one again."""
        from baton_v12.records import WarmScope, snapshot_memo, watermark_memo
        self.scope, self.derived = WarmScope(), []
        store = self.bound(1)
        snapshot_memo(store, "inner", self.derive("op-b"))
        watermark_memo(store, "outer", lambda one: snapshot_memo(one, "inner", self.derive("op-b")), quiet=True, owner="attempt-a")
        self.assertEqual(self.derived, ["op-b"], "the inner answer was kept")
        self.scope.forget({"operations": [{"operation_id": "op-a", "kind": "changed"}]})
        watermark_memo(self.bound(2), "outer", lambda one: snapshot_memo(one, "inner", self.derive("op-b")), quiet=True, owner="attempt-a")
        self.assertEqual(self.derived, ["op-b"], "near miss: a row neither selected changed: kept")
        self.scope.forget({"operations": [{"operation_id": "op-b", "kind": "changed"}]})
        watermark_memo(self.bound(2), "outer", lambda one: snapshot_memo(one, "inner", self.derive("op-b")), quiet=True, owner="attempt-a")
        self.assertEqual(self.derived, ["op-b", "op-b"], "the enclosing one is derived again")

    def test_a_selection_on_a_json_member_is_matched_on_the_changed_row(self):
        from baton_v12.records import selected, selection_index
        on = lambda *equal: selection_index({("operations", equal)})
        self.assertTrue(selected(on(("result.job_id", "j")), "operations", {"result": '{"job_id": "j"}'}))
        self.assertFalse(selected(on(("result.job_id", "j")), "operations", {"result": '{"job_id": "k"}'}))
        self.assertFalse(selected(on(("result.job_id", "j")), "meta", {"result": '{"job_id": "j"}'}), "another table")
        self.assertTrue(selected(on(("result.job_id", "j")), "operations", {"other": 1}), "untellable: selected")
        self.assertTrue(selected(on(), "operations", {"kind": "k"}), "a whole-table selection selects every row")

    def test_a_whole_table_taken_directly_is_a_selection_of_every_row(self):
        """0H9 r3: a derivation that takes a table directly (`Records.tables`), not through `read_rows`, selected all
        of it; outside a derivation nothing is counted."""
        from baton_v12.records import Records, selecting
        records = Records({"capacity_allocations": [], "meta": []})
        records.tables.get("meta")
        with selecting(records) as held:
            records.tables["capacity_allocations"]
            records.tables.get("missing")
        self.assertEqual(held, {("capacity_allocations", ()), ("missing", ())})

    def test_J15G_a_sweep_keeps_an_unused_entry_of_the_current_rows_version_only(self):
        """J15G (0J1 r3 beside 0H9): a read that asked none of a Run's own derivations keeps those keyed on the store's
        current rows version (`WarmScope.rows_mark`); one of another version, or keyed on the store version, is
        dropped as before (near misses)."""
        from baton_v12.records import Records, WarmScope, watermark_memo
        records = Records({})
        records.warm, records.warm_mark = WarmScope(), ("store", 7, 1, 1)
        records.warm_rows = records.warm.rows_mark = ("store", 7, "rows", 1)
        store = type("Store", (), {"_connection": records})()
        watermark_memo(store, "own", lambda _store: 1, quiet=True, owner="attempt-a")
        watermark_memo(store, "whole", lambda _store: 2, quiet=True)
        records.warm.sweep()
        records.warm.sweep()        # a read that used neither
        self.assertEqual(set(records.warm.entries), {"own"})
        records.warm.rows_mark = ("store", 7, "rows", 2)    # the version moved: a read not compared
        records.warm.sweep()
        self.assertEqual(records.warm.entries, {})

    def test_the_version_moves_for_a_read_not_compared_and_forgets_what_a_compared_one_changed(self):
        from unittest import mock
        from baton_v12.job_manager.reading import WarmReads
        from baton_v12.records import Records, WarmScope
        warm = WarmReads()
        records = Records({})
        records.warm, records.warm_mark = WarmScope(), ("store", 7, 1, 1)
        control = type("Control", (), {"_connection": records})()
        with mock.patch("baton_v12.job_manager.reading._files_of", return_value=[]):
            warm._versions(control, {}, {"run-a": ["attempt-a"]})
            first = records.warm_rows
            with mock.patch.object(records.warm, "forget") as forget:
                # 0J1 r3: `changed` by store; only the control store's rows reach the control snapshot's memo.
                warm._versions(control, {"control": {"operations": [{"operation_id": "x"}]}, "jobs": {"stages": [{"stage_id": "s"}]}}, {})
            forget.assert_called_once_with({"operations": [{"operation_id": "x"}]})
            self.assertEqual(records.warm_rows, first, "a compared read keeps the version")
            warm._versions(control, None, {})
            self.assertNotEqual(records.warm_rows, first, "a read not compared moves it")
            self.assertEqual(warm._files, {}, "the file identities are taken after the version is set")
            # 0J1 r3: the Job store snapshot's kept Run derivations (`ending._pending_endings`) likewise.
            jobs = Records({})
            jobs.warm, jobs.warm_mark = WarmScope(), ("jobs", 3, 1, 1)
            holder = type("Jobs", (), {"_connection": jobs})()
            warm._versions(control, {}, {}, holder)
            kept = jobs.warm_rows
            with mock.patch.object(jobs.warm, "forget") as forget:
                warm._versions(control, {"control": {"operations": [{"operation_id": "y"}]}}, {}, holder)
                forget.assert_not_called()
                warm._versions(control, {"jobs": {"stages": [{"stage_id": "s"}]}}, {}, holder)
            forget.assert_called_once_with({"stages": [{"stage_id": "s"}]})
            self.assertEqual(jobs.warm_rows, kept, "a compared read keeps the Job store's version")
            warm._versions(control, None, {}, holder)
            self.assertNotEqual(jobs.warm_rows, kept)
            # J15G (review r2 item 5): a Job snapshot that missed its binding moves the version of both stores, so no
            # entry kept before it is used again; a bound one (the near miss) keeps it.
            kept, held = jobs.warm_rows, records.warm_rows
            warm._versions(control, {}, {}, holder)
            self.assertEqual((jobs.warm_rows, records.warm_rows), (kept, held))
            unbound = type("Jobs", (), {"_connection": Records({})})()
            warm._versions(control, {}, {}, unbound)
            self.assertNotEqual(records.warm_rows, held, "an unbound Job snapshot moves the version")
            warm._versions(control, {}, {}, holder)
            self.assertNotEqual(jobs.warm_rows, kept, "and the Job store's kept entries are not used again")

    def test_a_run_waiting_for_a_worker_another_run_holds_is_read_again_when_that_run_changes(self):
        """0H9 r2: an open Run whose ready phase waits for its bound worker names the Run holding it
        (`projection.bound_holders`), whose attempt its view observes: that Run's change reads it again. Near miss: the
        same change, the Run not waiting, keeps it."""
        from unittest import mock
        from baton_v12.job_manager import read_snapshot
        from baton_v12.job_manager.reading import WarmReads
        waiting = {"job_id": "a", "stages": [{"stage_id": "a/s", "state": "ready", "capacity_wait": {
            "state": "WAITING", "bound": "w", "causes": [{"kind": "bound-worker", "worker_id": "w", "busy": {"job_id": "b"}}]}}]}
        holder = {"job_id": "b", "stages": [{"stage_id": "b/s", "state": "running"}]}
        before = {("jobs", "stages"): {1: {"stage_id": "b/s", "job_id": "b", "work_id": None}}}
        after = {("jobs", "stages"): {1: {"stage_id": "b/s", "job_id": "b", "work_id": None, "changed": True}}}
        live = type("Live", (), {"_connection": None, "read_snapshot": lambda self: mock.MagicMock()})()
        for job, expected in ((waiting, False), (dict(waiting, stages=[{"stage_id": "a/s", "state": "ready"}]), True)):
            warm = WarmReads()
            warm._previous = {"jobs": {"a": job, "b": holder}, "rows": before, "runs": {"a": {"a"}, "b": {"b"}, "b/s": {"b"}},
                              "context": None, "files": {}}
            with mock.patch.object(read_snapshot, "_scope", return_value=(set(), set(), set())):
                found = warm.reusable(live, after, {"a": {"a"}, "b": {"b"}, "b/s": {"b"}})
            self.assertEqual("a" in found, expected, job)
            self.assertNotIn("b", found)

    def test_a_run_whose_related_run_is_read_again_for_any_reason_is_read_again(self):
        """0H9 r3 (review r2 concern): a dependent's gates read its predecessor's state, so the predecessor read again
        for any reason -- here its files moved, no row changed -- reads the dependent again too, and so on down the
        chain. Near miss: nothing moved, both are reused."""
        from unittest import mock
        from baton_v12.job_manager import read_snapshot
        from baton_v12.job_manager.reading import WarmReads
        jobs = {one: {"job_id": one, "stages": [{"stage_id": one + "/s", "state": "ready"}]} for one in ("a", "b", "c")}
        related = {"a": {"a"}, "b": {"b", "a"}, "c": {"c", "b"}}
        live = type("Live", (), {"_connection": None, "read_snapshot": lambda self: mock.MagicMock()})()
        for moved, expected in ((["moved"], set()), (None, {"a", "b", "c"})):
            warm = WarmReads()
            warm._previous = {"jobs": jobs, "rows": {}, "runs": {}, "context": None, "files": {"a": [("attempt-a", ("live", "mark"))]}}
            files = {"a": [("attempt-a", ("live", moved or "mark"))]}
            with mock.patch.object(read_snapshot, "_scope", side_effect=lambda connection, one: (related[next(iter(one))], set(), set())), \
                    mock.patch("baton_v12.job_manager.reading._files_of", side_effect=lambda control, held: files[held[0]]):
                found = warm.reusable(live, {}, {}, object(), {"a": ["a"]})
            self.assertEqual(set(found), expected, moved)

    def test_a_manual_runs_execution_attempts_are_its_own(self):
        """0H9 r3 (review r2 item 5): a MANUAL phase's execution is rendered inside its MANUAL Run
        (`manual_status.combine`), so its attempts' files and heartbeats are that Run's (`reading._attempts_of`)."""
        from baton_v12.job_manager.reading import _attempts_of
        from baton_v12.records import Records
        tables = {"stages": [{"stage_id": "exec/s", "job_id": "exec"}, {"stage_id": "plain/s", "job_id": "plain"}],
                  "episodes": [{"stage_id": "exec/s", "attempt_id": "attempt-exec"}, {"stage_id": "plain/s", "attempt_id": "attempt-plain"}],
                  "manual_jobs": [{"job_id": "manual"}],
                  "manual_phases": [{"job_id": "manual", "phase": "research", "selected_at": "t", "execution_job_id": "exec"}]}
        found = _attempts_of(type("Jobs", (), {"_connection": Records(tables)})())
        self.assertEqual(found["manual"], ["attempt-exec"])
        self.assertEqual(found["plain"], ["attempt-plain"], "near miss: an ordinary Run's are its own")

    def test_a_kept_recovery_inventory_entry_judges_its_token_at_this_reads_instant(self):
        """Review r1 EDGE: an ended attempt's inventory entry is kept across reads (`attempts._ended_memo`); its token's
        `expired` is the clock's (`tokens.token_of`), so it is judged again at each read (`tokens._expired_at`). Near
        miss: a token judged expired stays expired."""
        import json
        from unittest import mock
        from baton_v12.worker_manager import attempts
        kept = {"attempt_id": "attempt-a", "runtime": None, "token": {"expires_at": "2026-12-14T18:00:00.000Z", "expiry_judged_at": None, "expired": False}}
        store = type("Store", (), {"_now": lambda self: "2026-12-14T18:00:01.000Z"})()
        with mock.patch.object(attempts, "_attempts", return_value=[{"runtime_attempt_id": "attempt-a", "execution_runtime": "destroyed"}]), \
                mock.patch.object(attempts, "_ended_memo", side_effect=lambda *args, **named: json.loads(json.dumps(kept))):
            self.assertTrue(attempts._runtime_recovery_inventory(store)[0]["token"]["expired"])
            store._now = lambda: "2026-12-14T17:59:59.000Z"
            self.assertFalse(attempts._runtime_recovery_inventory(store)[0]["token"]["expired"])
            kept["token"]["expiry_judged_at"] = "2026-12-14T17:00:00.000Z"
            self.assertTrue(attempts._runtime_recovery_inventory(store)[0]["token"]["expired"])

    def test_a_re_render_walking_the_document_once_equals_one_walk_per_step(self):
        """0H9 r2 (review r1 C-b): the publisher's re-render walks the document once (`PublisherGate.render`) for every
        clock-derived step (`projection.at_instant`, `reactivate`, `resummarized`); the result equals each step's
        own walk, members derived again during it included."""
        import json
        from baton_v12.job_manager import work_views
        run = {"job_id": "m", "mode": "MANUAL", "stages": [{"execution_cancellation": None}], "observed_at": NOW,
               "nested": [{"observed_at": NOW, "token": {"expired": {"known": True, "value": False},
                                                          "expires_at": {"known": True, "value": NOW},
                                                          "expiry_judged_at": {"known": True, "value": None}}}]}
        document = {"observed_at": NOW, "jobs": [run], "rows": [dict(work_views.run_summary(run), display_name="stale")]}
        one, two = json.loads(json.dumps(document)), json.loads(json.dumps(document))
        projection.at_instant(one, None, NOW, SOON)
        projection.resummarized(one)
        mappings = list(projection.each_mapping(two))
        projection.at_instant(two, None, NOW, SOON, mappings)
        projection.resummarized(two, mappings)
        self.assertEqual(one, two)
        self.assertEqual(two["observed_at"], SOON)
        self.assertTrue(two["jobs"][0]["nested"][0]["token"]["expired"]["value"], "expired at its instant")
        self.assertIsNone(two["rows"][0]["display_name"], "the summary derived again")

    def test_a_reused_run_keeps_its_terminality_and_every_other_run_is_asked(self):
        from unittest import mock
        from baton_v12.job_manager import admission_drain
        from baton_v12.job_manager.reading import WarmReads
        warm = WarmReads()
        warm._prior = {"kept": (False, True, "done"), "changed": (False, True, "failed")}
        with mock.patch.object(admission_drain, "bound_runs", return_value=["kept", "changed", "new"]), \
                mock.patch.object(admission_drain, "run_states", return_value={"changed": (True, False, None), "new": (True, False, None)}) as asked:
            answer = warm.states(object(), None, {"kept": {}})
        self.assertEqual(asked.call_args[0][1], ["changed", "new"], "only the Runs not reused are asked")
        self.assertEqual(answer, {"kept": (False, True, "done"), "changed": (True, False, None), "new": (True, False, None)})

    def test_an_archived_manual_entry_is_given_no_budget_at_a_new_instant(self):
        """An archived MANUAL Run's entry (`job_archive`) carries no wall budget, so the re-derivation at a new instant
        (`projection.at_instant`) adds none; a live one's is derived again (`tests...test_0H9_nothing_changed...`)."""
        document = {"jobs": [{"job_id": "archived-manual", "mode": "MANUAL", "archived": True, "stages": []}]}
        projection.at_instant(document, None, NOW, SOON)
        self.assertNotIn("budget", document["jobs"][0])


class RunStatesObservesOnlyTheRunsItIsAsked(CacheCase):
    """0H9: `admission_drain.run_states` over a DETACHED snapshot (the status read's, `read_snapshot.load`), which
    `projection.materialized` passes through unscoped, observes only the asked Runs' stages -- not every stage of the
    store for a few Runs' answers -- and answers as over the live store. SIMULATION LABEL as the module's."""

    def test_a_detached_snapshot_observes_only_the_asked_runs_stages(self):
        from unittest import mock
        from baton_v12.job_manager import admission_drain, read_snapshot
        documents = acceptance_fixture(self, jobs_count=4)
        asked = [documents[1]["job_id"]]
        live = admission_drain.run_states(self.jobs, asked, self.acts)
        real = projection.materialized
        with mock.patch.object(projection, "materialized", side_effect=real) as spied:
            detached = admission_drain.run_states(read_snapshot.load(self.jobs), asked, self.acts)
        self.assertEqual(detached, live)
        stages = spied.call_args[0][1]
        self.assertTrue(stages and {one["job_id"] for one in stages} == set(asked), stages)


class TheStackSamplerIsOptIn(unittest.TestCase):

    def test_off_by_default_and_writes_folded_stacks_when_asked(self):
        import tempfile
        import threading
        from tools.job_manager import STACK_SAMPLES, _stack_sampler
        self.assertIsNone(_stack_sampler({}))
        place = tempfile.TemporaryDirectory(prefix="v12-sampler-")
        self.addCleanup(place.cleanup)       # 0AI: no sampler output left behind
        path = os.path.join(place.name, "samples.txt")
        busy = threading.Event()

        def spin():
            while not busy.is_set():
                sum(range(1000))
        worker = threading.Thread(target=spin)
        worker.start()
        try:
            sampler = _stack_sampler({STACK_SAMPLES: path, "BATON_V12_STACK_SAMPLE_SECONDS": "0.01"}, thread_id=worker.ident)
            time.sleep(0.2)
            sampler.final()  # what atexit runs: stop and flush while the target still runs
            self.assertFalse(sampler.is_alive())
        finally:
            busy.set()
            worker.join()
        with open(path, encoding="utf-8") as reading:
            text = reading.read()
        self.assertTrue(text.startswith("# baton-v12 stack samples: "))
        self.assertIn(":spin:", text)
