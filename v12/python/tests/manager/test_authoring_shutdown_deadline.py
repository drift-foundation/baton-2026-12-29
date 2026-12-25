"""Bounded shutdown: candidate-native composition and retained honest outcomes."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from tools.authoring_shutdown import Shutdown, bounded
from tests.manager import disk_roots, shutdown_fixture


class FastContract(unittest.TestCase):
    def test_blocking_step_is_interrupted_and_alarm_restored(self):
        handler = signal.getsignal(signal.SIGALRM)
        started = time.monotonic()
        with self.assertRaisesRegex(TimeoutError, 'publication'):
            with bounded(started + .05, 'publication'):
                time.sleep(5)
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(signal.getsignal(signal.SIGALRM), handler)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0, 0))

    def test_one_deadline_reserves_each_finalization_phase_without_reset(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            packet = {'run_id': 'one', 'submission': {'job_id': 'job-one'},
                      'bounds': {'total_seconds': 100, 'cleanup_seconds': 60}}
            deadline = time.monotonic() + 3
            (path / 'request').write_text(json.dumps({'run_id': 'one', 'deadline': deadline}))
            budget = Shutdown(packet, path / 'request', path / 'progress')
            budget.begin()
            self.assertEqual(budget.deadline, deadline)
            deadlines = [budget.until(phase) for phase in ('cleanup', 'accounting', 'workload-publication', 'guard-stop', 'guard-publication')]
            self.assertEqual(deadlines, sorted(deadlines))
            self.assertLess(deadlines[-1], deadline)
            (path / 'request').write_text(json.dumps({'run_id': 'one', 'deadline': deadline + 100}))
            budget.begin()
            self.assertEqual(budget.deadline, deadline)
            self.assertEqual(packet['bounds'], {'total_seconds': 100, 'cleanup_seconds': 60})

    def test_a_request_written_after_begin_bounds_the_reported_deadline(self):
        """Job 050 (rc.4 cut, absent_cleanup): the outer computed its deadline
        microseconds before this budget began on its own clock and wrote the
        request after it; the progress reported a deadline 210 us LATER than
        the one requested. An injected clock reproduces that order exactly."""
        now = [time.monotonic()]
        clock = lambda: now[0]
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            packet = {'run_id': 'one', 'submission': {'job_id': 'job-one'},
                      'bounds': {'total_seconds': 100, 'cleanup_seconds': 30}}
            requested = now[0] + 30 - 12
            now[0] += 0.000210312
            budget = Shutdown(packet, path / 'request', path / 'progress', clock=clock)
            budget.begin()
            self.assertGreater(budget.deadline, requested)
            (path / 'request').write_text(json.dumps({'run_id': 'one', 'deadline': requested}))
            now[0] += 0.001
            calls = []
            budget.call('guard-stop', 'guard stop/join', lambda: calls.append(budget.until('guard-stop')))
            progress = json.loads((path / 'progress').read_text())
            self.assertLessEqual(progress['deadline'], requested)
            self.assertLess(progress['step_deadline'], requested)
            self.assertLess(calls[0], requested)
            # A LATER request never raises the deadline, and the reserve fixed
            # for it is not re-derived from a later instant.
            reserve = budget.reserve
            (path / 'request').write_text(json.dumps({'run_id': 'one', 'deadline': requested + 50}))
            now[0] += 1
            budget.call('guard-publication', 'final publication', lambda: None)
            self.assertEqual((budget.deadline, budget.reserve), (requested, reserve))

    def test_the_controller_report_never_states_a_deadline_after_its_request(self):
        from tools.authoring_enforcement import requested_progress
        progress = {'step': 'final enforcement publication', 'deadline': 77256.579975081, 'step_deadline': 77256.0}
        self.assertEqual(requested_progress(progress, 77256.579764769),
                         dict(progress, deadline=77256.579764769, manager_deadline=77256.579975081))
        earlier = dict(progress, deadline=77256.5)
        self.assertEqual(requested_progress(earlier, 77256.579764769), earlier)
        self.assertEqual(requested_progress(progress, None), progress)
        self.assertIsNone(requested_progress(None, 77256.579764769))

    def test_exhausted_step_does_not_execute(self):
        calls = []
        with self.assertRaises(TimeoutError):
            with bounded(time.monotonic() - 1, 'cleanup'):
                calls.append(1)
        self.assertEqual(calls, [])

    def test_the_bound_ends_on_its_own_clock_not_on_the_real_alarm(self):
        # 0BD: the real-time alarm only wakes the check; while the step's clock stands
        # short of the deadline it re-arms, and once the clock passes it the step ends.
        # The clock stands at 100 for the arming read and three alarms, then passes the
        # deadline: the step ends at exactly the fifth read, however the host schedules it.
        handler, started, checks = signal.getsignal(signal.SIGALRM), time.monotonic(), []
        def clock():
            checks.append(1)
            return 100.0 if len(checks) <= 4 else 101.0
        with self.assertRaisesRegex(TimeoutError, 'held step'):
            with bounded(100.05, 'held step', clock):
                time.sleep(5)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(len(checks), 5)
        self.assertEqual(signal.getsignal(signal.SIGALRM), handler)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0, 0))

    def test_a_slow_progress_write_spends_the_steps_clock_not_a_separate_alarm(self):
        # 0BD (0B8 EDGEs 2/7/8): the progress write stays inside the step's bound -- a
        # stalled write never escapes the budget -- and spends exactly what the budget's
        # clock says it took. On a held clock the step still runs; on real time a write
        # longer than the step's slice ends the step before it starts.
        real_write = Path.write_text
        def slow(path, text, *args, **kwargs):
            time.sleep(.3)
            return real_write(path, text, *args, **kwargs)
        packet = {'run_id': 'one', 'submission': {'job_id': 'job-one'}, 'bounds': {'total_seconds': 100, 'cleanup_seconds': .4}}
        for clock, ran in ((lambda: 100.0, [1]), (time.monotonic, [])):
            with self.subTest(held=clock is not time.monotonic), tempfile.TemporaryDirectory() as root:
                budget, calls = Shutdown(packet, Path(root) / 'request', Path(root) / 'progress', clock=clock), []
                self.assertLess(budget.until('cleanup') - clock(), .3)
                with patch.object(Path, 'write_text', slow):
                    try:
                        budget.call('cleanup', 'cleanup sweep', lambda: calls.append(1))
                    except TimeoutError as fault:
                        self.assertIn('cleanup sweep', str(fault))
                self.assertEqual(calls, ran)


class IntendedScenarioGuard(unittest.TestCase):
    """W384870 C7: a journal that did not reach the mode's scenario cannot pass."""
    ENVELOPE_REFUSAL = 'ContractRefusal: selected envelope cannot support the populated provider and verification limits'

    def journal(self, mode, *, engine=('ps', 'create', 'start', 'ps', 'inspect', 'stop'), acquire=True, refusals=(), injections=True, extra=()):
        rows = [dict(event='manager_started', manager=1)]
        if acquire:
            rows.append(dict(event='token_acquire', operands=['attempt', 'eligible', 'execution', 'operation', 'permission'], permission=True))
        rows += [dict(event='fake_engine', argv=['docker', step, 'runtime-single-1']) for step in engine]
        rows += [dict(event='start_refused', refusal=refusal) for refusal in refusals]
        if injections and mode in shutdown_fixture.INJECTIONS:
            held = mode in shutdown_fixture.HELD_MODES
            rows += [dict(event='clock_held', at='defer')] if held else []
            rows.append(dict(event=shutdown_fixture.INJECTIONS[mode]))
            rows += [dict(event='clock_released', by=shutdown_fixture.INJECTIONS[mode], lag=0)] if held else []
        return rows + list(extra)

    def test_every_mode_passes_its_own_intended_journal(self):
        for mode in shutdown_fixture.RUNTIME_MODES:
            self.assertEqual(shutdown_fixture.unreached(mode, self.journal(mode)), [], mode)
        for mode in shutdown_fixture.CREATE_REFUSAL_MODES:
            scripted = "ContractRefusal: the engine refused to start this runtime: '" + shutdown_fixture.SCRIPTED_CREATE_REFUSAL + "; normal baseline return control'"
            self.assertEqual(shutdown_fixture.unreached(mode, self.journal(mode, engine=('ps', 'create', 'ps'), refusals=[scripted])), [], mode)
        self.assertEqual(shutdown_fixture.unreached('pre_signal', self.journal('pre_signal', engine=(), acquire=False)), [])

    def test_an_early_start_refusal_cannot_pass_an_engine_reaching_mode(self):
        # The eight-day vacuous journal: no create, no start, an envelope refusal.
        vacuous = self.journal('blocked_sweep', engine=('ps',), refusals=[self.ENVELOPE_REFUSAL], injections=False)
        missing = shutdown_fixture.unreached('blocked_sweep', vacuous)
        self.assertTrue(any('never created' in fact for fact in missing), missing)
        self.assertTrue(any('never started' in fact for fact in missing), missing)
        self.assertTrue(any(self.ENVELOPE_REFUSAL in fact for fact in missing), missing)
        self.assertTrue(any('blocked_serving_sweep' in fact for fact in missing), missing)
        # A refused ACQUISITION (the remaining-window refusal) is named too.
        refused = self.journal('unknown', engine=('ps',), injections=False, extra=[dict(event='token_acquire_refused', refusal='ContractRefusal: remaining execution envelope cannot support the populated invocation limits')])
        self.assertTrue(any('remaining execution envelope' in fact for fact in shutdown_fixture.unreached('unknown', refused)))

    def test_an_unscripted_refusal_cannot_pass_a_create_refusal_mode(self):
        # The same vacuous journal satisfied the old `normal` branch: held outcome, final snapshot.
        vacuous = self.journal('normal', engine=('ps',), refusals=[self.ENVELOPE_REFUSAL])
        missing = shutdown_fixture.unreached('normal', vacuous)
        self.assertTrue(any('scripted create refusal never reached' in fact for fact in missing), missing)
        self.assertTrue(any('unscripted refusal' in fact and self.ENVELOPE_REFUSAL in fact for fact in missing), missing)
        started = self.journal('stuck_workload', refusals=["ContractRefusal: the engine refused to start this runtime: '" + shutdown_fixture.SCRIPTED_CREATE_REFUSAL + "'"])
        self.assertTrue(any('started although create was scripted to refuse' in fact for fact in shutdown_fixture.unreached('stuck_workload', started)))

    def test_a_missing_selected_injection_is_detected(self):
        for mode, injection in shutdown_fixture.INJECTIONS.items():
            journal = self.journal(mode, injections=False, **({'engine': ('ps', 'create', 'ps'), 'refusals': ["x: '" + shutdown_fixture.SCRIPTED_CREATE_REFUSAL + "'"]} if mode in shutdown_fixture.CREATE_REFUSAL_MODES else {'engine': (), 'acquire': False} if mode == 'pre_signal' else {}))
            self.assertIn('selected injection ' + injection + ' never happened', shutdown_fixture.unreached(mode, journal), mode)

    def test_a_held_mode_must_reach_its_stall_under_the_held_clock(self):
        # 0B8: the stall counts only when the clock was held at defer and released BY it.
        for mode in shutdown_fixture.HELD_MODES:
            unheld = [row for row in self.journal(mode) if not row['event'].startswith('clock_')]
            missing = shutdown_fixture.unreached(mode, unheld)
            self.assertIn('the manager clock was never held at defer', missing)
            self.assertIn('the held clock was not released by ' + shutdown_fixture.INJECTIONS[mode], missing)
            other = [dict(row, by='something else') if row['event'] == 'clock_released' else row for row in self.journal(mode)]
            missing = shutdown_fixture.unreached(mode, other)
            self.assertIn('the held clock was not released by ' + shutdown_fixture.INJECTIONS[mode], missing)
            self.assertNotIn('the manager clock was never held at defer', missing)
            # A release before the stall, or a hold after it, is named rather than counted.
            journal = self.journal(mode)
            stall = next(index for index, row in enumerate(journal) if row['event'] == shutdown_fixture.INJECTIONS[mode])
            release = [row for row in journal if row['event'] == 'clock_released']
            released_first = [row for row in journal[:stall] if row['event'] != 'clock_released'] + release + [row for row in journal[stall:] if row['event'] != 'clock_released']
            held_late = [row for row in journal if row['event'] != 'clock_held'] + [dict(event='clock_held', at='defer')]
            for reordered in (released_first, held_late):
                self.assertIn('the hold, ' + shutdown_fixture.INJECTIONS[mode] + ' and the release are out of order', shutdown_fixture.unreached(mode, reordered))

    def test_a_pre_invocation_signal_mode_must_invoke_nothing(self):
        invoked = self.journal('pre_signal', engine=('ps', 'create'), acquire=True)
        missing = shutdown_fixture.unreached('pre_signal', invoked)
        self.assertIn('pre-invocation signal mode expected no token acquisition', missing)
        self.assertIn('pre-invocation signal mode expected no engine create', missing)

    def test_every_matrix_mode_declares_a_scenario(self):
        modes = ('normal', 'blocked_sweep', 'absent_cleanup', 'delayed_snapshot', 'snapshot_before', 'stuck_snapshot', 'stuck_workload', 'stuck_cleanup', 'stuck_accounting', 'unknown', 'pre_signal')
        self.assertEqual(sorted(modes), sorted(shutdown_fixture.RUNTIME_MODES + shutdown_fixture.CREATE_REFUSAL_MODES + ('pre_signal',)))
        self.assertEqual(shutdown_fixture.unreached('unlisted', self.journal('unlisted')), ['mode unlisted declares no intended scenario'])


class HeldClockContract(unittest.TestCase):
    """0B8: the held clock stands still while the manager works, moves by main-thread sleeps only."""
    def setUp(self):
        self.now, self.journal = [100.0], shutdown_fixture.Journal()
        self.clock = shutdown_fixture.HeldClock(self.journal, real=lambda: self.now[0], sleep=lambda seconds: self.now.__setitem__(0, self.now[0] + seconds))

    def test_unheld_it_is_real_time(self):
        self.assertEqual(self.clock(), 100.0)
        self.now[0] = 101.5
        self.assertEqual(self.clock(), 101.5)
        self.clock.sleep(1)
        self.assertEqual(self.clock(), 102.5)

    def test_held_work_costs_nothing_and_deliberate_sleeps_cost_what_they_slept(self):
        self.clock.hold('defer')
        self.now[0] += 3                     # the manager working under load
        self.assertEqual(self.clock(), 100.0)
        self.clock.sleep(.75)                # the cleanup window's own tick
        self.assertEqual(self.clock(), 100.75)
        self.clock.hold('again')             # a second hold does not move it
        self.now[0] += 1
        self.clock.release('stall')
        self.assertEqual(self.clock(), 100.75)
        self.now[0] += 2
        self.assertEqual(self.clock(), 102.75)
        self.assertEqual([(row['event'], row.get('at'), row.get('by'), row.get('lag')) for row in self.journal.rows],
                         [('clock_held', 'defer', None, None), ('clock_released', None, 'stall', 4.0)])

    def test_another_process_follows_the_holders_published_clock(self):
        # The controller kills at the requested deadline, so it must read the same held clock.
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'deadline-clock.json'
            owner = shutdown_fixture.HeldClock(self.journal, path, real=lambda: self.now[0], sleep=lambda seconds: self.now.__setitem__(0, self.now[0] + seconds))
            reader = shutdown_fixture.HeldClock(shutdown_fixture.Journal(), path, real=lambda: self.now[0])
            self.assertEqual(reader(), 100.0)
            owner.hold('defer')
            self.now[0] += 3
            owner.sleep(.5)
            self.assertEqual((owner(), reader()), (100.5, 100.5))
            reader.sleep(2)                  # the controller's own poll never advances it
            self.assertEqual((owner(), reader()), (100.5, 100.5))
            owner.release('stall')
            self.now[0] += 1
            self.assertEqual((owner(), reader()), (101.5, 101.5))

    def test_a_sleep_off_the_main_thread_does_not_advance_a_held_clock(self):
        import threading
        self.clock.hold('defer')
        worker = threading.Thread(target=self.clock.sleep, args=(5,))
        worker.start()
        worker.join()
        self.assertEqual(self.clock(), 100.0)

    def test_it_can_be_read_while_the_main_thread_is_inside_it(self):
        # 0BD: the product's step alarm reads this clock from a signal handler on the main thread.
        shutdown_fixture.signal_safe(self.clock).hold('defer')
        with self.clock.lock:
            self.assertEqual(self.clock(), 100.0)


class DeferredInjectionWitness(unittest.TestCase):
    """W384870 M385131: the deferred injection at the REAL `Termination` boundary, in this process.

    HANDLER-LEVEL AND OS-DELIVERY EVIDENCE, DETERMINISTICALLY ORDERED. Each case installs
    the real handler, delivers real signals to itself with `os.kill`, and acknowledges every
    delivery before the next send, so the stop-before and stop-after orderings the composition
    can only observe are each forced here. The SIGTERM a case sends stands in for the
    controller's stop; it is not the controller's send, which only the composition exercises.
    """
    def setUp(self):
        from tools.authoring_baseline import Termination
        self.journal = shutdown_fixture.Journal()
        observed = shutdown_fixture.observed_termination(self.journal)
        observed.start()
        self.addCleanup(observed.stop)
        self.termination = Termination().install()
        self.addCleanup(self.termination.restore)
        for number in (signal.SIGTERM, signal.SIGINT):
            self.assertEqual(signal.getsignal(number), self.termination._handle, 'the real handler must own the number before this process signals itself')

    def callbacks(self):
        return [(row['signal'], row['mode'], row['raised']) for row in self.journal.rows if row['event'] == 'termination_callback']

    def stop(self):
        """The stand-in controller stop: one real SIGTERM to this process, acknowledged by its callback."""
        seen = len(self.journal.rows)
        os.kill(os.getpid(), signal.SIGTERM)
        deadline = time.monotonic() + shutdown_fixture.ACKNOWLEDGEMENT_SECONDS
        while time.monotonic() < deadline:
            if any(row['event'] == 'termination_callback' and row['signal'] == signal.SIGTERM for row in self.journal.rows[seen:]):
                return
        self.fail('the stand-in controller stop was never handled')

    def test_a_stop_before_the_injection_interrupts_and_the_deferred_injection_returns(self):
        with self.assertRaises(KeyboardInterrupt):
            self.stop()
        self.assertEqual(self.termination.received, ['signal 15'])
        self.termination.defer()
        returned = shutdown_fixture.inject(self.termination, self.journal)
        self.assertEqual(shutdown_fixture.deferred_injection_unreached(self.journal.rows), [])
        self.assertEqual(shutdown_fixture.controller_ordering(self.journal.rows), 'controller stop before the injection')
        self.assertTrue(returned['acknowledged'])
        self.assertEqual(self.termination.received, ['signal 15', 'signal 2'])
        self.assertEqual(self.callbacks(), [(15, 'raise', 'KeyboardInterrupt'), (2, 'defer', None)])

    def test_a_stop_after_the_injection_is_recorded_while_deferring_and_returns(self):
        self.termination.defer()
        shutdown_fixture.inject(self.termination, self.journal)
        self.stop()
        self.assertEqual(shutdown_fixture.deferred_injection_unreached(self.journal.rows), [])
        self.assertEqual(shutdown_fixture.controller_ordering(self.journal.rows), 'controller stop after the injection, while deferring')
        self.assertEqual(self.termination.received, ['signal 2', 'signal 15'])
        self.assertEqual(self.callbacks(), [(2, 'defer', None), (15, 'defer', None)])

    def test_the_same_number_delivered_twice_is_recorded_twice_in_order(self):
        # The historical exact-two expectation, kept where it is deterministic: both
        # deliveries are this process's own and each is acknowledged before the next send.
        with self.assertRaises(KeyboardInterrupt):
            self.stop()
        self.termination.defer()
        self.stop()
        self.assertEqual(self.termination.received, ['signal 15', 'signal 15'])
        self.assertEqual(self.callbacks(), [(15, 'raise', 'KeyboardInterrupt'), (15, 'defer', None)])

    def test_a_missing_injection_fails_the_witness_despite_a_prior_callback(self):
        with self.assertRaises(KeyboardInterrupt):
            self.stop()
        self.termination.defer()
        started = time.monotonic()
        returned = shutdown_fixture.inject(self.termination, self.journal, send=lambda pid, number: None)
        self.assertFalse(returned['acknowledged'])
        self.assertGreaterEqual(time.monotonic() - started, shutdown_fixture.ACKNOWLEDGEMENT_SECONDS)
        missing = shutdown_fixture.deferred_injection_unreached(self.journal.rows)
        self.assertTrue(any('never acknowledged' in fact for fact in missing), missing)
        self.assertTrue(any('no handler callback for the injected number' in fact for fact in missing), missing)
        self.assertTrue(any('0 injected records appended' in fact for fact in missing), missing)
        self.assertEqual(self.termination.received, ['signal 15'])
        self.assertEqual(shutdown_fixture.controller_ordering(self.journal.rows), 'controller stop before the injection')

    def test_a_handler_that_still_raises_at_the_injection_fails_the_witness(self):
        # No `defer()`: the handler is still in raise mode when the injection lands, so the
        # interruption escapes `inject` and the injection never returns.
        with self.assertRaises(KeyboardInterrupt):
            shutdown_fixture.inject(self.termination, self.journal)
        missing = shutdown_fixture.deferred_injection_unreached(self.journal.rows)
        self.assertTrue(any('0 deferred injections returned' in fact for fact in missing), missing)
        self.assertTrue(any('still in raise mode' in fact for fact in missing), missing)
        self.assertTrue(any('raised KeyboardInterrupt' in fact for fact in missing), missing)
        self.assertEqual([row['event'] for row in self.journal.rows], ['deferred_signal_sent', 'termination_callback'])
        self.assertEqual(self.callbacks(), [(2, 'raise', 'KeyboardInterrupt')])

    def test_synthetic_journals_name_a_prior_record_a_double_delivery_and_a_rewritten_list(self):
        def rows(before, after, **callback):
            callback = dict(dict(event='termination_callback', signal=2, mode='defer', raised=None, received=after, main_thread=True), **callback)
            return [dict(event='deferred_signal_sent', signal=2, mode='defer', received_before=before, main_thread=True), callback,
                    dict(event='deferred_signal_returned', signal=2, acknowledged=True, callback=callback, received_before=before, received=after)]
        self.assertEqual(shutdown_fixture.deferred_injection_unreached(rows(['signal 15'], ['signal 15', 'signal 2'])), [])
        self.assertEqual(shutdown_fixture.deferred_injection_unreached(rows([], ['signal 2', 'signal 15'])), [])
        prior = shutdown_fixture.deferred_injection_unreached(rows(['signal 2'], ['signal 2', 'signal 2']))
        self.assertTrue(any('a prior callback cannot witness it' in fact for fact in prior), prior)
        doubled = shutdown_fixture.deferred_injection_unreached(rows([], ['signal 2', 'signal 2']))
        self.assertTrue(any('2 injected records appended' in fact for fact in doubled), doubled)
        rewritten = shutdown_fixture.deferred_injection_unreached(rows(['signal 15'], ['signal 2']))
        self.assertTrue(any('rewritten' in fact for fact in rewritten), rewritten)
        raised = shutdown_fixture.deferred_injection_unreached(rows([], ['signal 2'], raised='KeyboardInterrupt'))
        self.assertTrue(any('raised KeyboardInterrupt' in fact for fact in raised), raised)
        self.assertEqual(shutdown_fixture.controller_ordering(rows([], ['signal 2'])), 'no controller stop')
        self.assertEqual(shutdown_fixture.controller_ordering(rows([], ['signal 2']) + [dict(event='outer_signal', signal=15)]), 'controller stop sent, not seen by the Termination handler')
        self.assertEqual(shutdown_fixture.controller_ordering([]), 'no deferred injection')


class Composition(unittest.TestCase):
    def test_real_baseline_shutdown_matrix(self):
        source = Path(__file__).resolve().parents[4]
        retained = os.environ.get('BATON_SHUTDOWN_EVIDENCE')
        if retained:
            output = Path(retained)
            output.mkdir(parents=True, exist_ok=False)
        else:
            output = Path(disk_roots.disk_backed_under(self))
        modes = ('normal', 'blocked_sweep', 'absent_cleanup', 'delayed_snapshot',
                 'snapshot_before', 'stuck_snapshot', 'stuck_workload', 'stuck_cleanup', 'stuck_accounting', 'unknown', 'pre_signal')
        results = []
        for mode in modes:
            with self.subTest(mode=mode):
                root = output / mode
                root.mkdir()
                shutdown_fixture.prepare(source, root, mode)
                started = time.monotonic()
                env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONPATH=os.pathsep.join([str(source / 'v12/python'), str(source / 'v12/python/src')]))
                with (root / 'outer.log').open('w') as log:
                    child = subprocess.Popen([sys.executable, '-B', str(Path(shutdown_fixture.__file__).resolve()), '--fixture', str(source), '--packet', str(root / 'packet.json')], env=env, stdout=log, stderr=subprocess.STDOUT)
                    try:
                        code = child.wait(timeout=20)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait(timeout=5)
                        self.fail('outer timeout; retained named manager evidence requires cleanup investigation')
                events = [json.loads(line) for line in (root / 'events.jsonl').read_text().splitlines()]
                # W384870 C7 review 17:17:47Z: the mode must reach ITS scenario; an early
                # start refusal, a missing injection or an unstarted runtime fails it.
                self.assertEqual(shutdown_fixture.unreached(mode, events), [])
                managers = [row['manager'] for row in events if row['event'] == 'manager_started']
                reaped = [row['manager'] for row in events if row['event'] == 'manager_reaped']
                self.assertTrue(managers)
                self.assertEqual(managers, reaped)
                for pid in managers:
                    with self.assertRaises(ProcessLookupError):
                        os.kill(pid, 0)
                from baton_v12.worker_manager import ControlStore, workspaces
                from tools.authoring_enforcement import utc
                packet = json.loads((root / 'packet.json').read_text())
                with ControlStore.open(packet['deployment']['control_store'], incarnation='shutdown-test-cleanup', clock=utc) as control:
                    held = workspaces.hold_manager_instance(control, str(root / 'storage'))
                    held.release()
                reports = list(root.glob('outcome.json.enforcement-*.json'))
                self.assertEqual(len(reports), 1, (root / 'outer.log').read_text())
                report = json.loads(reports[0].read_text())
                self.assertTrue(report['child_exited'])
                self.assertEqual(report['state'], 'held', 'a fake create/refused workload is never accepted')
                final = any(row['event'] == 'snapshot_replaced' and row['finished'] for row in events)
                outcome = (root / 'outcome.json').exists()
                self.assertEqual(report['original_envelope']['packet']['bounds'], packet['bounds'])
                if mode in ('normal', 'blocked_sweep', 'absent_cleanup', 'snapshot_before', 'stuck_cleanup', 'stuck_accounting', 'unknown'):
                    self.assertTrue(outcome, (root / 'outcome.json.authoring.log').read_text())
                    self.assertTrue(final, report)
                    self.assertNotEqual(report['child_status'], -9)
                    workload = json.loads((root / 'outcome.json').read_text())
                    self.assertEqual(workload['state'], 'held')
                    self.assertFalse(workload['retry'])
                    if mode in ('blocked_sweep', 'absent_cleanup'):
                        rows = list(report['enforcement']['attempts'].values())
                        self.assertTrue(rows)
                        # W384870 C7: the token's lifetime is the controller's permission
                        # envelope (no bare duration, no renewals), not an injected 2 s.
                        for row in rows:
                            policy = row['token']['permission']['policy']
                            self.assertEqual((policy['run'], policy['total_seconds'], policy['cleanup_seconds']), (packet['run_id'], packet['bounds']['total_seconds'], packet['bounds']['cleanup_seconds']))
                            self.assertIsNone(row['token']['seconds'])
                            self.assertEqual((row['token']['renewals'], row['token']['renewals_remaining']), (0, 0))
                        # W384870 C7: the envelope's stop_at is enforced through PRODUCTION
                        # CANCELLATION, not an early expiry reclaim (the controller's own
                        # `held_before_expiry` contract, test_authoring_enforcement): the exact
                        # runtime is stopped despite the blocked/absent serving side, and the
                        # token stays held -- neither returned nor revoked -- for the
                        # stopped-execution settlement owner. Before 30245386 this matrix
                        # injected a 2 s token so expiry reclaim settled it inside the run.
                        for row in rows:
                            self.assertEqual((row['observation']['runtime_id'], row['observation']['state']), ('runtime-single-1', 'quiescent'))
                            self.assertEqual((row['token']['container'], row['token']['returned'], row['token']['revoked']), ('runtime-single-1', False, False))
                            self.assertEqual(row['faults'], [])
                        stops = [row['argv'][-1] for row in events if row['event'] == 'fake_engine' and row['argv'][1] == 'stop']
                        self.assertEqual(set(stops), {'runtime-single-1'}, 'the exact runtime is stopped despite the blocked serving side')
                        self.assertTrue(workload['outstanding_cleanup'], 'pending output/cleanup is retained as an actionable hold')
                        request = json.loads(next(root.glob('*.shutdown.json')).read_text())
                        self.assertLessEqual(report['shutdown_progress']['deadline'], request['deadline'])
                        published = [row['monotonic'] for row in events if row['event'] == 'snapshot_replaced' and row['finished']]
                        self.assertLess(max(published), request['deadline'])
                    if mode in ('stuck_cleanup', 'stuck_accounting'):
                        self.assertIn('timed out', str(workload))
                    if mode == 'absent_cleanup':
                        # M385131: the injected deferred signal is acknowledged by ITS OWN
                        # handler callback and returns normally; the controller's stop is
                        # its own evidence (sent, and runtime stopped/retained/published
                        # above), landing before or after the injection as the serving
                        # tick phase decides. Both orderings are forced deterministically
                        # in `DeferredInjectionWitness`; here the one seen is recorded.
                        self.assertEqual(shutdown_fixture.deferred_injection_unreached(events), [])
                        ordering = shutdown_fixture.controller_ordering(events)
                        self.assertNotIn(ordering, ('no deferred injection', 'no controller stop'), ordering)
                    if mode == 'unknown':
                        rows = list(report['enforcement']['attempts'].values())
                        # W384870 C7: an engine that cannot be asked preserves the fence and the
                        # hold (`test_unknown_engine_stop_preserves_fence_and_hold_then_retries`):
                        # the token is neither returned nor revoked and the fault is carried.
                        self.assertTrue(any(row.get('token') and row['token']['container'] == 'runtime-single-1' and not row['token']['returned'] and not row['token']['revoked'] for row in rows))
                        self.assertTrue(any((row.get('observation') or {}).get('state') == 'uncertain' for row in rows))
                        self.assertTrue(any('selected fake engine uncertainty' in fault for row in rows for fault in row['faults']))
                elif mode == 'pre_signal':
                    self.assertFalse(report['author_invocation_started'])
                    self.assertFalse(outcome)
                    self.assertTrue(final)
                else:
                    self.assertIsNotNone(report['shutdown_progress'])
                    self.assertTrue(report['enforcement']['faults'] or report['shutdown_progress']['faults'])
                    if mode == 'stuck_workload':
                        self.assertFalse(outcome)
                        self.assertIn('workload publication', str(report))
                    else:
                        self.assertTrue(outcome)
                        self.assertFalse(final)
                elapsed = time.monotonic() - started
                self.assertLess(elapsed, 15)
                results.append(dict(case=mode, code=code, seconds=elapsed, managers_reaped=reaped,
                                    manager_pids_absent=managers, guard_reacquired=True,
                                    outcome_present=outcome, final_snapshot=final,
                                    controller_ordering=shutdown_fixture.controller_ordering(events) if mode == 'absent_cleanup' else None,
                                    clock_hold_lag=[row['lag'] for row in events if row['event'] == 'clock_released']))
                (output / 'summary.json').write_text(json.dumps(results, indent=2) + '\n')


if __name__ == '__main__':
    unittest.main()
