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

    def serve(self, ticks, during=None, gate=True, chosen=None):
        """Serve `ticks` ticks after the entry sweep; answers the ticks (1-based) that swept.
        `during(tick)` runs inside the wait before that tick, as another process would."""
        from unittest import mock
        from baton_v12.job_manager import manager
        swept, tick, original = [], [0], manager.sweep

        def counted(*args, **kwargs):
            swept.append(tick[0])
            return original(*args, **kwargs)

        def wait(seconds):
            self.assertEqual(seconds, self.INTERVAL)
            tick[0] += 1
            self.seconds[0] += seconds
            if during is not None:
                during(tick[0])
        if chosen is None and gate:
            chosen = self.gate()
        with mock.patch.object(manager, "sweep", side_effect=counted):
            manager.serve(self.jobs, self.acts, clock=lambda: self.instants[-1], sleep=wait, reconcile_first=False,
                          should_continue=lambda: tick[0] < ticks, gate=chosen)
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

    def test_a_deadline_is_reached_by_the_bounded_fallback(self):
        from baton_v12.job_manager import cancellation
        from tests.job_manager.test_job_control import JOB_SECONDS, at, controlled
        submit(self.jobs, controlled("job-t"))
        ceiling = self.IDLE // self.INTERVAL
        fenced = {}

        def during(tick):
            if tick == 3:                   # quiet by now; only the clock moves past the deadline
                self.instants.append(at(JOB_SECONDS + 1))
            fenced[tick] = cancellation.fence_of(self.jobs, "job-t") is not None
        swept = self.serve(ceiling + 6, during=during)
        self.assertNotIn(3, swept)
        expired = min(tick for tick in swept if tick >= 3)
        last = max([0] + [tick for tick in swept if tick < 3])
        self.assertEqual(expired - last, ceiling, "the fallback sweep is the ceiling-th tick after the last sweep")
        self.assertLess(expired - 3, ceiling, "so a passed deadline waits less than the fallback")
        self.assertFalse(fenced[expired])
        self.assertTrue(fenced[expired + 1], "that sweep journals the deadline's fence")
        self.assertIn(cancellation.fence_of(self.jobs, "job-t")["trigger"], ("stage-deadline", "job-deadline"))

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

    def test_a_live_attempt_is_swept_every_tick(self):
        submit(self.jobs, submission(jobs=[job("job-e")]))
        sweep(self.jobs, self.acts, now=NOW)
        offer_id, attempt_id = identities(self.jobs.authority_uuid, "job-e/implementation", 1)
        self.acts.committed("claim", offer_id, {"offer_id": offer_id, "state": "claimed"})
        self.acts.observed("job-e/implementation", claimed_by=True,
                           runtime={"attempt_id": attempt_id, "runtime_id": "runtime-e",
                                    "execution_runtime": "running", "cleanup": None, "assignment": None})
        self.assertEqual(self.serve(5), [1, 2, 3, 4, 5])
        # Settled, the same attempt is quiet again.
        self.acts.frozen("job-e/implementation", "completed")
        swept = self.serve(6)
        self.assertNotIn(6, swept)

    def held(self, word="uncertain"):
        """A claimed attempt whose runtime axis is not quiet (a held `uncertain` one) at the provider boundary."""
        submit(self.jobs, submission(jobs=[job("job-h")]))
        sweep(self.jobs, self.acts, now=NOW)
        offer_id, attempt_id = identities(self.jobs.authority_uuid, "job-h/implementation", 1)
        self.acts.committed("claim", offer_id, {"offer_id": offer_id, "state": "claimed"})
        self.acts.observed("job-h/implementation", claimed_by=True,
                           runtime={"attempt_id": attempt_id, "runtime_id": "runtime-h",
                                    "execution_runtime": word, "cleanup": None, "assignment": None})

    def test_0G2_a_held_attempt_whose_container_stopped_sweeps_only_at_the_fallback(self):
        """0G2: PushCoin's idle scheduler swept every tick. A held attempt's `uncertain` runtime is uncached (a
        runtime may write files), but with the engine showing every container of this instance stopped no process
        can write them: the ticks sweep only at the fallback. A container running again sweeps the next tick and
        every tick while it runs; an unreadable engine answer fails toward sweeping."""
        self.held()
        self.engine.listing = "c1 exited\nc2 dead\nc3 created\n"
        ceiling = self.IDLE // self.INTERVAL
        swept = self.serve(3 * ceiling + 1)
        self.assertEqual(swept, [1, ceiling + 1, 2 * ceiling + 1, 3 * ceiling + 1],
                         "review r2 finding 5: the fallback alone, never a tick after it")

        def during(tick):
            if tick == 3:
                self.engine.listing = "c1 running\n"
        swept = self.serve(6, during=during)
        self.assertEqual([one for one in swept if one >= 3], [3, 4, 5, 6], "running: every tick")
        self.engine.listing = "c1 exited\n"
        self.serve(2)
        self.engine.status = None
        self.assertEqual(self.serve(3), [1, 2, 3], "an unreadable engine: every tick")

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

    def test_0G2_the_engine_never_quiets_an_integration_or_a_paused_container(self):
        """Near misses: an integration's observation is no container's (`uncached_beyond_engine`), and a state word
        other than created, exited or dead (here paused) may still hold a process: both keep every tick sweeping."""
        from tools.job_manager import none_running
        self.held()
        self.engine.listing = "c1 paused\n"
        self.assertEqual(self.serve(3), [1, 2, 3])
        self.assertFalse(none_running(("c1 paused",)))
        self.assertFalse(none_running(None))
        self.assertFalse(none_running(("c1 exited extra",)))
        self.assertTrue(none_running(("", "c1 exited", "c2 dead", "c3 created")))
        cache = projection_cache.ObservationCache(self.marked)
        stage_doc = {"stage_id": "job-a/integration", "episode": 1, "attempt_id": "a-1", "offer_id": "o-1", "kind": "integration"}
        cache.observed(stage_doc, lambda: {"runtime": {"execution_runtime": "uncertain"}, "exchange": None, "integration": {"state": "answered"}})
        self.assertEqual((cache.uncached, cache.uncached_beyond_engine), (1, 1))
        cache.observed({"stage_id": "job-b/implementation", "episode": 1, "attempt_id": "b-1", "offer_id": "o-2", "kind": "implementation"},
                       lambda: {"claimed_by": "o-2", "runtime": {"execution_runtime": "uncertain"}, "exchange": None})
        self.assertEqual((cache.uncached, cache.uncached_beyond_engine), (2, 1), "a runtime's: the engine answers for it")

    def test_zero_sweeps_every_tick_and_the_default_is_a_minute(self):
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
        self.assertEqual((taken.idle_sweep_seconds, taken.interval), (60, 5))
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

    def idle(self, minutes, read=None, io=None, poll=None, beat=None):
        """Serve `minutes` idle minutes beside a publisher cycling each tick; answers (swept, reads, gate, CPU shares)
        plus, with `io` (a `(bytes, read calls)` counter of this process), each side's `(bytes, read calls)`.
        `read(status_read)`, when given, wraps the publisher's in-process status read. 0G2: with `poll` (a list),
        a plain `status` leaves a fresh-read request (`stack.requests_path`) before every cycle and `poll` collects
        whether that cycle's publication answered it (`stack.answered`). 0GW: `beat(tick)`, when given, runs before
        every cycle as another process would (a live attempt's heartbeat)."""
        import json
        import subprocess
        from baton_v12.job_manager import reading
        from baton_v12.job_manager.reading import WarmReads
        from tests.job_manager.test_job_control import at
        from tests.tools.test_stack import _FakeRead
        from tools import stack
        warm, spent = WarmReads(), {"reads": [], "publisher": 0.0, "io": [0, 0]}
        self.addCleanup(warm.close)

        def status_read(now):
            return reading.read_status(self.job_path, authority_uuid=self.jobs.authority_uuid, incarnation="publisher",
                                       clock=lambda: now, control_store=self.control_path, warm=warm)

        def start(_command, **_kwargs):
            now = at(self.seconds[0])
            spent["reads"].append(now)
            document = status_read(now) if read is None else read(lambda: status_read(now))
            return _FakeRead(subprocess.CompletedProcess([], 0, stdout=json.dumps(document), stderr=""), finished=True)
        settings = {"BATON_V12_JOB_STORE": self.job_path, "BATON_V12_CONTROL_STORE": self.control_path,
                    "BATON_V12_AUTHORITY_UUID": self.jobs.authority_uuid}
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
        swept = self.serve(ticks, during=cycle)
        total = time.process_time() - started
        after = io() if io is not None else (0, 0)
        seconds = ticks * self.INTERVAL
        answer = (swept, spent["reads"], gate, (total - spent["publisher"]) / seconds, spent["publisher"] / seconds)
        if io is None:
            return answer
        return answer + (tuple(after[n] - before[n] - spent["io"][n] for n in range(2)), tuple(spent["io"]))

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
        self.assertNotIn("host-closed", reused, "a MANUAL Run is always read again")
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

    def test_near_miss_a_change_no_run_owns_makes_the_read_whole(self):
        warm = self.warmed()
        self.jobs._connection.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('test.unowned', '1')")
        document, reused = self.reused(warm, SOON)
        self.assertEqual((reused, warm.reused), (set(), 0))
        self.assertEqual(document, self.cold(SOON))

    def test_a_new_submission_is_read(self):
        """Its journalled act names its Runs only inside the submitted document (no top-level ownership member), so
        the read is whole -- a submission is rare; exactness first."""
        warm = self.warmed()
        submit(self.jobs, submission(submission_id="new", jobs=[job("job-new")]))
        document, _reused = self.reused(warm, SOON)
        self.assertIn("job-new", [one["job_id"] for one in document["jobs"]])
        self.assertEqual(document, self.cold(SOON))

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

    def test_r3_an_ended_run_whose_attempt_may_still_run_is_never_reused_nor_its_files_listed(self):
        """Review r2 C-f / K: a Run can end (exceptional) with its worker still running; its exchange still moves, so
        a Run naming an attempt whose runtime has not ended is read again on every read, and that attempt's log room
        is never enumerated by the reuse check (`attempts._ended_identity`)."""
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
            for _ in range(2):
                document, reused = self.reused(warm, SOON)
                self.assertNotIn(one, reused)
                self.assertTrue(self.archived - {one} <= reused, reused)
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
