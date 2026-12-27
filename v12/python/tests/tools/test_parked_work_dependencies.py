"""Joined deterministic ordering proof through installed owner commands.

Runtime/provider work uses the connected fixture's deterministic engine, never
live models. Receipts are created by real owner APIs, not forged by fixtures.
"""
from tests.job_manager.fixtures import admitted_submit as admitted_document
import io
import json
import subprocess
import sys
from pathlib import Path
from uuid import uuid4
from unittest import mock

from baton_v12.authority import Authority, Refusal
from baton_v12.contracts import ContractRefusal
from baton_v12.job_manager import scheduler, submission, successful_done, work_dependencies
from tools import prerequisite_command, job_manager
from tests.tools import test_parked_work_nomination as nomination
from tests.tools.test_command_refusals import installed  # 01L S6b: old argv -> job VERB J


class Dependencies(nomination.NominationCase):
    def command(self, *argv):
        out = io.StringIO()
        self.assertEqual(prerequisite_command.main([*argv, '--instance', self.selector], stream=out), 0)
        return json.loads(out.getvalue())

    def add(self, dependent=1, prerequisite=0, request=None):
        return self.command('prerequisite', 'add', '--work', self.captures[dependent]['work_id'],
                            '--requires', self.captures[prerequisite]['work_id'], '--request-id', request or str(uuid4()))

    def remove(self, edge, request=None):
        return self.command('prerequisite', 'remove', '--edge', edge['edge_id'], '--request-id', request or str(uuid4()))

    def mark(self, job, request=None, reason='Owner confirms successful completion'):
        return self.command('mark-done', '--job', job, '--request-id', request or str(uuid4()), '--reason', reason)

    def refresh(self, store):
        with Authority.open(self.owned['authority_store']) as authority:
            work_dependencies.refresh(store, authority)

    def nominate_a(self):
        return self.start(work=self.captures[0]['work_id'], job_id=str(uuid4()), request_file=str(Path(self.root, 'a-start.json')))

    def with_job(self, argv):
        """01L S6b: `job prerequisite remove J --edge E` names the edge's Job."""
        argv = list(argv)
        if argv[:2] == ['prerequisite', 'remove'] and '--work' not in argv:
            edge = argv[argv.index('--edge') + 1]
            with Authority.open_readonly(self.owned['authority_store']) as authority:
                try:
                    owner = authority.prerequisite_edge(edge)['work_id']
                except Refusal:
                    owner = self.captures[1]['work_id']
            argv += ['--work', owner]
        return argv

    def stack(self, *argv):
        from contextlib import redirect_stdout
        from tools import stack_command
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(stack_command.main(installed(['work', *self.with_job(argv), '--instance', self.selector])), 0)
        return json.loads(out.getvalue())

    def test_operation_id_round_trip_display_and_refusals(self):
        with Authority.open_readonly(self.owned['authority_store']) as authority:
            a, b = [authority.work_display_id(c['work_id']) for c in self.captures]
        request = str(uuid4())
        args = ('prerequisite', 'add', '--work', b, '--requires', a, '--request-id', request)
        edge = self.stack(*args)
        self.assertEqual(edge, self.stack(*args))
        self.assertEqual(edge, self.stack('prerequisite', 'add', '--work', self.captures[1]['work_id'],
            '--requires', self.captures[0]['work_id'], '--request-id', request))
        view = self.stack('prerequisites', '--work', b)
        self.assertEqual(view['display_id'], b)
        self.assertFalse(view['ready'])
        detail = view['prerequisites'][0]
        self.assertEqual(detail['edge_id'], edge['edge_id'])
        self.assertEqual(detail['work_id'], self.captures[0]['work_id'])
        self.assertEqual(detail['display_id'], a)
        self.assertEqual(detail['state'], 'parked')
        self.assertEqual(detail['reason'], 'has no nominated Job')
        with self.assertRaisesRegex(Refusal, 'cycle'):
            self.stack('prerequisite', 'add', '--work', a, '--requires', b, '--request-id', str(uuid4()))
        with self.assertRaises(Refusal):
            self.stack('prerequisite', 'add', '--work', a, '--requires', b, '--request-id', request)
        with self.assertRaises(Refusal):
            self.stack('prerequisite', 'add', '--work', b, '--requires', 'unknown-work', '--request-id', str(uuid4()))
        from tools.command_errors import CommandRefusal
        with self.assertRaisesRegex((Refusal, CommandRefusal), 'unknown prerequisite edge'):
            self.stack('prerequisite', 'remove', '--edge', str(uuid4()), '--request-id', str(uuid4()))
        removal = str(uuid4())
        args = ('prerequisite', 'remove', '--edge', edge['edge_id'], '--request-id', removal)
        receipt = self.stack(*args)
        self.assertEqual(receipt, self.stack(*args))
        view = self.stack('prerequisites', '--work', b)
        self.assertTrue(view['ready'])
        self.assertEqual(view['prerequisites'], [])
        replacement = self.add()
        with self.assertRaises((Refusal, ContractRefusal)):
            self.stack('prerequisite', 'remove', '--edge', replacement['edge_id'], '--request-id', removal)
        with mock.patch('tools.project_catalog._authenticate', side_effect=Refusal('owner authentication refused')):
            for argv in (('prerequisite', 'add', '--work', b, '--requires', a),
                         ('prerequisite', 'remove', '--edge', replacement['edge_id'])):
                with self.assertRaisesRegex(Refusal, 'owner authentication'):
                    self.stack(*argv, '--request-id', str(uuid4()))

    def test_graph_replay_cycle_removal_readd_and_parked_preservation(self):
        request = str(uuid4())
        edge = self.add(request=request)
        self.assertEqual(self.add(request=request), edge)
        with self.assertRaises(Refusal):
            self.add(dependent=0, prerequisite=1)
        with self.assertRaises(Refusal):
            self.add(dependent=0, prerequisite=0)
        with self.assertRaises(Refusal):
            self.add(dependent=0, prerequisite=1, request=request)
        removal_request = str(uuid4())
        removed = self.remove(edge, removal_request)
        self.assertEqual(self.remove(edge, removal_request), removed)
        new = self.add()
        self.assertNotEqual(new['edge_id'], edge['edge_id'])
        self.assertEqual(self.remove(edge), removed)
        self.assertEqual(self.add(request=request), edge)
        view = self.command('prerequisites', '--work', self.captures[1]['work_id'])
        self.assertFalse(view['ready'])
        self.assertEqual(view['graph']['revision'], 3)
        self.assertEqual(len(view['graph']['edges']), 2)
        inverse = self.command('dependents', '--work', self.captures[0]['work_id'])
        self.assertEqual(len(inverse['edges']), 2)
        self.parked(0)
        self.parked(1)
        store, _ = self.rows()
        self.assertEqual(submission.job_rows(store), [])
        self.assertEqual(scheduler.allocation_rows(store), [])

    def test_blocked_nomination_owner_done_and_exact_replay(self):
        edge = self.add()
        self.start()
        store, _ = self.rows()
        self.refresh(store)
        self.assertFalse(work_dependencies.gate(store, self.job)['open'])
        self.assertIn('no nominated Job', work_dependencies.gate(store, self.job)['state'])
        a = self.nominate_a()['job_id']
        self.refresh(store)
        self.assertFalse(work_dependencies.gate(store, self.job)['open'])
        before = submission.stages_of(store, a)
        request = str(uuid4())
        done = self.mark(a, request)
        self.assertEqual(done, self.mark(a, request))
        with self.assertRaises(ContractRefusal):
            self.mark(a, request, reason='Changed intent')
        self.assertEqual(before, submission.stages_of(store, a))
        from baton_v12.job_manager import owner_phase_start
        from tools import instance, manual_job
        actor = manual_job._owner_actor(instance.read(self.selector), self.selector)
        with Authority.open(self.owned['authority_store']) as authority, self.assertRaises(ContractRefusal):
            owner_phase_start.request(store, authority, a, 'implementation', operation_id='after-done', actor=actor)
        self.assertEqual(successful_done.receipt_of(store, a)['kind'], 'owner-marked')
        self.refresh(store)
        self.assertTrue(work_dependencies.gate(store, self.job)['open'])
        self.assertEqual(scheduler.allocation_rows(store), [])
        self.assertEqual(self.add()['edge_id'], edge['edge_id'], 'an active pair is a no-op naming its edge')
        self.capture_c()
        with self.assertRaisesRegex(Refusal, 'could start at any moment; add a prerequisite while it is still gated'):
            self.add(prerequisite=2)  # 0B7: every edge met -- B could start at any moment
        self.assertEqual(self.remove(edge)['edge_id'], edge['edge_id'])

    def lane(self, **changes):
        """0AK: `job schedule B --source-base ready`; its JSON answer (waiting or created)."""
        return self.start(source_commit=None, source_base='ready', **changes)

    def status(self, index=1):
        from contextlib import redirect_stdout
        from tools import work_show
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(work_show.main(['--instance', self.selector, '--work', self.captures[index]['work_id']]), 0)
        return json.loads(out.getvalue())

    def serve(self, store):
        """The serving manager's one pass over the pending creation requests."""
        from types import SimpleNamespace
        from baton_v12.worker_manager import ControlStore
        taken = SimpleNamespace(authority_uuid=self.owned['authority_uuid'], store=self.owned['job_store'], control=self.owned['control_store'])
        with ControlStore.open_readonly(self.owned['control_store'], incarnation='serving-0ak', clock=job_manager._utc_clock()) as control:
            return job_manager._answer_requests(taken, store, control)

    def declare(self, commit):
        from tools.fresh_attempt_ports import DeploymentBinding
        DeploymentBinding(self.state).declare_base(commit)

    def test_0ak_source_base_ready_waits_then_takes_the_declared_base_once(self):
        """0AK (owner 2026-12-25): a serial lane -- B waits on A reserving nothing; when A is DONE, B's first Run
        takes the declared base at that moment, exactly once, and status/rounds say so."""
        from types import SimpleNamespace
        from baton_v12.job_manager import creation, creation_requests
        from tests.tools.test_parked_work_nomination import commit
        from tools import instance, job_rounds
        self.add()
        waiting = self.lane()
        self.assertEqual((waiting['state'], waiting['job_id']), ('waiting', self.job))
        self.assertIn('; its first Run starts from the declared base when they are met', waiting['reason'])
        self.assertEqual([one['command'][1:3] for one in waiting['exits']], [['job', 'status'], ['job', 'prerequisites']])
        store, _ = self.rows()
        held = creation_requests.status(store, self.job)
        self.assertEqual((held['state'], held['source']), ('pending', None), 'a hold is not an answer; no base taken yet')
        self.assertEqual(submission.job_rows(store), [])
        # Review r1 (1): NOMINATED NOW -- selected for this Run, not activated, so it cannot be revised meanwhile.
        with Authority.open(self.owned['authority_store']) as authority:
            selected = authority.work_selection(self.captures[1]['work_id'])
            self.assertEqual((selected['selection']['job_id'], selected['activation']), (self.job, None))
            with self.assertRaisesRegex(Refusal, 'a Job is revised only once its Run has ended'):
                authority.revise_work(self.owner, work=self.captures[1]['work_id'], operation_id=str(uuid4()), objective='Changed meanwhile')
        shown = self.status()
        self.assertEqual(shown['admission'], 'scheduled-waiting')
        self.assertEqual((shown['scheduled']['job_id'], shown['scheduled']['source_base']), (self.job, 'ready'))
        self.assertIn('; its first Run starts from the declared base when they are met', shown['scheduled']['reason'])
        # The exact repeat waits again; a second schedule of the waiting Job is refused naming its status.
        self.assertEqual(self.lane()['state'], 'waiting')
        for argv in (dict(source_commit=None, source_base='ready'), {}):
            with self.assertRaisesRegex(ContractRefusal, 'is scheduled with --source-base ready: its first Run ' + self.job) as refused:
                self.start(job_id=str(uuid4()), request_file=str(Path(self.root, str(uuid4()) + '.json')), **argv)
            self.assertEqual(refused.exception.exits[0]['command'][1:3], ['job', 'status'])
        # The installed `job schedule J` and `job rounds J` say the same, never "already has a Run" / "schedule it".
        from tools import start_work, command_errors
        from baton_v12.authority import Authority as Opened
        with self.assertRaisesRegex(ContractRefusal, 'waits to take its base.*nothing was scheduled'):
            start_work.main(['--instance', self.selector, '--work', self.captures[1]['work_id'], '--source-base', 'ready', '--template', 'implementation-review/1',
                             '--task', 'Again', '--acceptance', 'x', '--work-scope', 'v12'])
        with Opened.open_readonly(self.owned['authority_store']) as authority:
            pin = SimpleNamespace(display_id=authority.work_display_id(self.captures[1]['work_id']), work_id=self.captures[1]['work_id'])
        with mock.patch.object(job_rounds.job_command, 'current_run', return_value=self.job), \
                self.assertRaisesRegex(ContractRefusal, 'it has no rounds yet'):
            job_rounds.main(pin, [], authority=None, selector=dict(instance.read(self.selector), path=self.selector))
        # The serving manager's pass holds it too: nothing created, nothing adopted, still pending.
        serve = lambda: self.serve(store)  # noqa: E731
        self.assertIsNone(serve())
        self.assertEqual(creation_requests.status(store, self.job)['state'], 'pending')
        # A is DONE; main moved on and was declared after A was scheduled: the serving pass creates B from THAT base.
        self.mark(self.nominate_a()['job_id'])
        later = commit(self.source, 'A integrated')
        self.declare(later)
        self.assertIsNotNone(serve())
        self.assertEqual(creation_requests.status(store, self.job)['state'], 'created')
        receipt = self.lane()
        self.assertEqual(receipt['binding']['project_source']['revision'], later)
        self.assertEqual(creation.run_source(store, self.job),
                         dict(revision=later, source_base='ready', text='source ' + later[:8] + ', taken when prerequisites were met'))
        self.assertEqual(self.status()['source']['text'], 'source ' + later[:8] + ', taken when prerequisites were met')
        rounds = dict(run='r', job='0AB', phases=[], exchanges=[], unavailable=None, source=creation.run_source(store, self.job))
        self.assertEqual(job_rounds.text_lines(rounds)[0], 'Job 0AB · Run r · source ' + later[:8] + ', taken when prerequisites were met')
        # Exactly one binding: a later declared base never moves it, and a replay takes nothing again.
        self.declare(commit(self.source, 'C integrated'))
        with mock.patch.object(nomination.ProjectAdmission, 'ready_source', side_effect=AssertionError('replay takes no base')):
            self.assertEqual(self.lane(), receipt)
        self.assertEqual(creation_requests.status(store, self.job)['source']['revision'], later)

    def job_verb(self, *argv):
        """An installed `job VERB J ...` on this instance; its JSON answer."""
        from contextlib import redirect_stdout
        from tools import stack_command
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(stack_command.main(['job', *argv, '--instance', self.selector]), 0)
        return json.loads(out.getvalue())

    def revise(self, objective):
        from tools import job_capture_command
        out = io.StringIO()
        job_capture_command.revise_main(['--instance', self.selector, '--work', self.captures[1]['work_id'], '--objective', objective,
                                         '--request-id', str(uuid4()), '--json'], stream=out)
        return json.loads(out.getvalue())

    def test_0cw_a_waiting_ready_first_run_is_withdrawn_by_cancel_then_revised_and_rescheduled(self):
        """0CW (Drift, owner: no dead-end fences): `job revise` of a Job whose `--source-base ready` first Run waits
        to take its base refuses naming `job cancel`, which WITHDRAWS that Run (it never refers to it as a Job): the
        Job is PARKED, revised, and scheduled again as a new first Run taking the revised objective."""
        from baton_v12.job_manager import creation_requests
        from tools import job_cancellation
        from tools.command_errors import CommandRefusal
        with Authority.open_readonly(self.owned['authority_store']) as authority:
            shown = authority.work_display_id(self.captures[1]['work_id'])
        self.add()
        first = self.job
        self.assertEqual(self.lane()['state'], 'waiting')
        with self.assertRaises((ContractRefusal, CommandRefusal)) as refused:
            self.revise('Narrowed scope')
        from baton_v12 import exits
        said = str(refused.exception)
        self.assertIn('its first Run ' + first + ' is nominated and waits to take its base', said)
        self.assertIn('nothing was revised; to change it first, withdraw that Run with `job cancel` (the Job is PARKED again)', said)
        cancel = exits.exits_of(refused.exception)[-1]
        self.assertEqual(cancel['command'][1:6], ['job', 'cancel', shown, '--run', first])
        self.assertEqual(cancel['fill'], ['<reason>'])
        # `job cancel-status` of it says it has not started -- never "stage rows name Job ... holds no such Job".
        with self.assertRaises(ContractRefusal) as unstarted:
            job_cancellation.execute('cancel-status', self.selector, job_id=first)
        self.assertIn('Run ' + first + ' has not started (its creation request is pending)', unstarted.exception.message)
        self.assertNotIn('no such Job', unstarted.exception.message)
        self.assertEqual([one['command'][1:3] for one in unstarted.exception.exits], [['job', 'status'], ['job', 'cancel']])
        # The printed exit (`job cancel J --run R`) withdraws it: the Authority's reservation, then the request.
        withdrawn = self.job_verb('cancel', shown, '--run', first, '--reason', 'owner narrows the scope first')
        self.assertEqual((withdrawn['state'], withdrawn['withdrawn_run'], withdrawn['job']), ('withdrawn', first, shown))
        self.assertEqual(withdrawn['authority']['selection']['job_id'], first)
        self.parked(1)
        store, _ = self.rows()
        self.assertEqual(creation_requests.status(store, first)['state'], 'refused')
        self.assertIn('was withdrawn by the owner\'s `job cancel` before it started', creation_requests.status(store, first)['answer']['message'])
        # Scheduled again unrevised, then:
        first = self.job = str(uuid4())
        self.assertEqual(self.lane(request_file=str(Path(self.root, 'second.json')))['state'], 'waiting')
        # A crash after the Authority half (the request not yet answered): PARKED already, and nothing can create it --
        # the serving pass's reservation of the withdrawn Run refuses and answers the request -- and a retry is a no-op.
        from baton_v12.job_manager import creation_requests as requests_module
        with mock.patch.object(requests_module, 'settle', side_effect=RuntimeError('crash between the halves')), \
                self.assertRaisesRegex(RuntimeError, 'crash between the halves'):
            self.job_verb('cancel', shown, '--run', first, '--reason', 'owner narrows the scope first')
        self.parked(1)
        self.assertEqual(creation_requests.status(store, first)['state'], 'pending')
        self.assertIsNone(self.serve(store))
        self.assertEqual(submission.job_rows(store), [])
        answered = creation_requests.status(store, first)
        self.assertEqual(answered['state'], 'refused', 'the pass answers it: its reservation refuses the withdrawn Run')
        self.assertIn('was withdrawn by `job cancel` before it started', answered['answer']['message'])
        # The retry (as `job cancel` composes it; the Job no longer selects this Run) reports the withdrawal.
        from tools import instance, start_work
        withdrawn = start_work.withdraw(instance.read(self.selector), self.selector, first, reason='again', clock=job_manager._utc_clock())
        self.assertEqual((withdrawn['state'], withdrawn['withdrawn_run'], withdrawn['job'], withdrawn['authority']), ('withdrawn', first, shown, None))
        self.assertEqual([one['command'][1:3] for one in withdrawn['exits']], [['job', 'revise'], ['job', 'schedule']])
        with self.assertRaises(CommandRefusal) as again:
            self.job_verb('cancel', shown, '--reason', 'owner narrows the scope first')
        self.assertIn('Job ' + shown + ' has no Run yet', str(again.exception))
        self.assertEqual(exits.exits_of(again.exception)[0]['command'][1:3], ['job', 'schedule'])
        self.assertEqual(creation_requests.status(store, first)['state'], 'refused')
        self.assertEqual(submission.job_rows(store), [])
        self.assertIsNone(self.serve(store), 'a withdrawn request is never performed')
        self.assertEqual(submission.job_rows(store), [])
        # Its selection never comes back by replaying it.
        with Authority.open(self.owned['authority_store']) as authority, self.assertRaisesRegex(Refusal, 'was withdrawn by `job cancel`'):
            authority.reserve_work_job(self.owner, capture=authority.work_capture(self.captures[1]['work_id']), source={}, job_id=first,
                                       request_digest='sha256:x', route='r', producers=['p'])
        # PARKED: revised, then scheduled again -- a new first Run bound to the revised objective.
        self.assertEqual(self.revise('Narrowed scope')['revision'], 2)
        self.job = str(uuid4())
        self.assertEqual(self.lane(request_file=str(Path(self.root, 'again.json')))['state'], 'waiting')
        with Authority.open_readonly(self.owned['authority_store']) as authority:
            selection = authority.work_selection(self.captures[1]['work_id'])['selection']
        self.assertEqual((selection['job_id'], selection['objective_revision'], selection['objective']), (self.job, 2, 'Narrowed scope'))
        # Review r1 (EDGE): a creation interrupted after its activation (no Run-store Job yet) is never withdrawn: the
        # cancel refuses changing nothing, the request stays pending, its exits read the Job and cancel it again.
        from tests.tools.test_parked_work_nomination import commit
        self.mark(self.nominate_a()['job_id'])
        self.declare(commit(self.source, 'A integrated'))
        # The process dies there (a BaseException: no pass survives to answer the request).
        with mock.patch('baton_v12.job_manager.submission.submit', side_effect=KeyboardInterrupt('killed after activation')), \
                self.assertRaises(KeyboardInterrupt):
            self.serve(store)
        with Authority.open_readonly(self.owned['authority_store']) as authority:
            self.assertIsNotNone(authority.work_selection(self.captures[1]['work_id'])['activation'])
        from baton_v12.job_manager import stage_roles
        self.assertFalse(stage_roles.holds(store, self.job))
        with self.assertRaises((ContractRefusal, CommandRefusal)) as underway:
            self.job_verb('cancel', shown, '--reason', 'no longer wanted')
        self.assertIn('Run ' + self.job + ' has started', str(underway.exception))
        self.assertIn('its creation is under way (its request stays pending and the serving manager completes it), so nothing was withdrawn', str(underway.exception))
        self.assertEqual([(one['command'][1:3], one['command'][4:6] if one['command'][2] == 'cancel' else None) for one in exits.exits_of(underway.exception)],
                         [(['job', 'status'], None), (['job', 'cancel'], ['--run', self.job])])
        self.assertEqual(creation_requests.status(store, self.job)['state'], 'pending')
        # The serving manager completes it; then `job cancel` is the ordinary cancellation, never a withdrawal.
        self.assertIsNotNone(self.serve(store))
        self.assertEqual(creation_requests.status(store, self.job)['state'], 'created')
        cancelled = self.job_verb('cancel', shown, '--reason', 'no longer wanted')
        self.assertEqual((cancelled['job_id'], cancelled['request']['job_id']), (self.job, self.job))
        self.assertNotIn('withdrawn_run', cancelled)

    def test_0cw_an_uncaptured_creation_request_is_never_withdrawn_as_a_parked_job(self):
        """Review r1: a pending `job create --schedule` request names no captured Job: `job cancel` of its Run refuses
        saying so, with the instance status as its exit -- never a PARKED answer naming the Run as a Job."""
        from baton_v12 import exits
        from tools import instance, job_cancellation
        held = dict(request=dict(schema='baton.v12.project-job-request/1'), status=dict(state='pending'))
        run = str(uuid4())
        for command in ('cancel-job', 'cancel-status'):
            with self.assertRaises(ContractRefusal) as refused:
                job_cancellation._withdrawn(command, instance.read(self.selector), self.selector, run, held, 'why', None, {})
            self.assertIn('Run ' + run + ' is a `job create --schedule` creation request (pending) that has not created its Job yet',
                          refused.exception.message)
            self.assertEqual([one['command'][1:] for one in exits.exits_of(refused.exception)], [['status', '--instance', self.selector]])

    def test_0b2_a_lane_shows_each_waiting_job_on_its_own_row(self):
        """0B2 (owner 2026-12-25): A <- B <- C, B and C `--source-base ready`. Each pending creation is its JOB's fact:
        B's and C's rows DEPS (04O; was WAITING "waits on A", "B not started yet"), each Needs line by display id; no creation-request line in
        the admission header (its count stays); the request id in B's Details; after A is DONE B's request leaves."""
        from baton_v12.job_manager import creation_requests, reading, work_views
        from baton_v12.job_manager.admission_drain import summary
        from tools import job_tui
        with Authority.open(self.owned['authority_store']) as authority:
            self.captures.append(authority.capture_work(self.owner, project_uuid=self.creation_project, source=self.source, display_name='C',
                                                        objective='Implement objective C', labels=['backlog'], operation_id=str(uuid4())))
            a, b, c = [authority.work_display_id(one['work_id']) for one in self.captures]
        self.add()
        self.add(dependent=2, prerequisite=1)
        self.declare(self.nomination_commit)
        a_job = self.nominate_a()['job_id']
        c_job = str(uuid4())
        self.assertEqual(self.lane()['state'], 'waiting')
        self.assertEqual(self.lane(work=self.captures[2]['work_id'], job_id=c_job, request_file=str(Path(self.root, 'c.json')))['state'], 'waiting')
        store, _ = self.rows()

        def read():
            document = reading.read_status(self.owned['job_store'], authority_uuid=self.owned['authority_uuid'], incarnation='lane-status',
                                           clock=job_manager._utc_clock(), authority_store=self.owned['authority_store'])
            rows = work_views.works_by_id(document)
            # The published snapshot's admission member (`admission_drain.report`), its pending creations real.
            document['admission_control'] = dict(drain=dict(open=None), stop=dict(open=None), requests=[], recovery_requests=[], workers=[],
                                                 creation_requests=creation_requests.pending(store), safety=dict(safe_to_stop=False), switch=dict(ready_to_switch=False))
            return document, [rows[one['work_id']] for one in self.captures]
        document, (_, b_work, c_work) = read()
        # 04O (review r2): DEPS, not WAITING, and no reasoning on any view: the Details' one line names the edges by
        # display id; `job prerequisites J` says why.
        for work, line in ((b_work, 'Needs: ' + a + ' (open) · Needed by: ' + c), (c_work, 'Needs: ' + b + ' (open)')):
            seen = work_views.view(document, work)
            self.assertEqual(job_tui._row_status(work, seen), ('DEPS', ''))
            self.assertEqual(seen['headline_reason'], '')
            self.assertIn(line, seen['details'])
            self.assertNotIn(work['work_id'], line, 'prerequisites by display id, never the Work id')
        with Authority.open_readonly(self.owned['authority_store']) as authority:
            prerequisite, = work_dependencies.evaluate(store, authority, self.captures[2]['work_id'])['prerequisites']
        self.assertEqual((prerequisite['display_id'], prerequisite['reason']), (b, work_dependencies.NOT_STARTED))
        # Review r1: the human status says each sentence whole under its Job; the TUI sub-row wraps, never cuts.
        from tools import job_observation, stack
        out = io.StringIO()
        stack._print_job_outcomes(dict(state='fresh', canonical=True, document=document), out)
        self.assertNotIn('waits on', out.getvalue())
        session = mock.Mock(state=mock.Mock(job_id=None, job_at=None, query=''))
        view = job_tui.view_of(mock.Mock(document=document, observed_at=document.get('observed_at')))
        under = [line for block in job_tui._list_rows(session.state, view, 60)[0] for line in block[1:]]
        self.assertNotIn('waits on', ' '.join(under))
        self.assertFalse([one for one in job_observation.work_row_said(work_views.view(document, c_work)) if 'waits on' in one])
        # Owner 2026-12-25: the TUI header and the Jobs list say nothing of pending creations (no line, no count);
        # the admission output an operator reads for a safe stop counts and lists them.
        header = summary(document, jobs_view=True)
        self.assertIn('pending: 0', header[0])
        self.assertFalse([line for line in header if 'creation-request-' in line], header)
        admission = summary(document)
        self.assertIn('pending: 2', admission[0])
        self.assertEqual(len([line for line in admission if line.startswith('creation-request-')]), 2, admission)
        b_request = creation_requests.status(store, self.job)['request_id']
        self.assertIn('Creation request: ' + b_request, '\n'.join(work_views.view(document, b_work)['details']))
        self.assertEqual(b_work['creation_request']['request_id'], b_request, 'status --json keeps it on the Job')
        # A is DONE: the serving pass creates B; B's request leaves its row, C now waits on a started B.
        self.mark(a_job)
        self.assertIsNotNone(self.serve(store))
        self.assertEqual(creation_requests.status(store, self.job)['state'], 'created')
        document, (_, b_work, c_work) = read()
        self.assertNotIn('creation_request', b_work)
        self.assertEqual(job_tui._row_status(c_work, work_views.view(document, c_work)), ('DEPS', ''))
        self.assertIn('pending: 1', summary(document)[0])

    def test_0ak_a_base_that_cannot_be_taken_holds_naming_the_fix(self):
        from baton_v12.job_manager import creation_requests
        from tools.fresh_attempt_ports import BindingRefusal
        # No prerequisites: ready at once, but the fixture's declared base (a*40) is no commit in the source.
        waiting = self.lane()
        self.assertEqual(waiting['state'], 'waiting')
        # 0D5 r3: the commit travels in the hold's ids, never inside the sentence; the row says the sentence, the
        # Job's Details (and the answer's `ids`) the whole commit.
        self.assertIn('the declared base cannot be taken', waiting['reason'])
        self.assertNotIn('a' * 13, waiting['reason'])
        self.assertEqual(waiting['ids'], [['declared base', 'a' * 40]])
        # Review r3 (8): `job status J` keeps the commit too, in the scheduled request's ids.
        scheduled = self.status()['scheduled']
        self.assertEqual((scheduled['reason'], scheduled['ids']), (waiting['reason'], [['declared base', 'a' * 40]]))
        from baton_v12.job_manager import reading, work_views
        from tools import job_observation, job_tui
        held = reading.read_status(self.owned['job_store'], authority_uuid=self.owned['authority_uuid'], incarnation='held-commit',
                                   clock=job_manager._utc_clock(), authority_store=self.owned['authority_store'])
        work = work_views.works_by_id(held)[self.captures[1]['work_id']]
        seen = work_views.view(held, work)
        self.assertIn('Reason: WAITING — ' + waiting['reason'] + ' (declared base ' + 'a' * 40 + ')', seen['details'])
        rows = [job_tui._row_status(work, seen)[1], job_observation.row_reason(seen), job_observation.index_status(work, seen)[1]]
        self.assertTrue(all('a' * 13 not in row for row in rows), rows)
        status, head, named = waiting['exits']
        self.assertEqual(status['command'][1:3], ['job', 'status'])
        # Review r1 (EDGE): never the commit the source lacks -- its HEAD, or a commit the owner names.
        self.assertEqual(head['command'][1:], ['instance', 'repository', 'update', '--instance', str(self.selector)])
        self.assertEqual((named['command'][1:], named['fill']),
                         (['instance', 'repository', 'update', '--commit', '<commit>', '--instance', str(self.selector)], ['<commit>']))
        with mock.patch('tools.creation_ports.NewJobBinding.source_binding', side_effect=BindingRefusal('no line_declared_base')):
            waiting = self.lane()
        self.assertIn('declares no base to take', waiting['reason'])
        self.assertEqual(waiting['exits'][1]['command'][1:], ['instance', 'repository', 'update', '--instance', str(self.selector)])
        store, _ = self.rows()
        self.assertEqual(creation_requests.status(store, self.job)['state'], 'pending')
        self.assertEqual(submission.job_rows(store), [])
        # 0B2 review r1: the Job's row says the held base and its Details print the repair commands whole.
        from baton_v12.job_manager import reading, work_views
        from tools import job_observation, job_tui
        document = reading.read_status(self.owned['job_store'], authority_uuid=self.owned['authority_uuid'], incarnation='held-base',
                                       clock=job_manager._utc_clock(), authority_store=self.owned['authority_store'])
        work = work_views.works_by_id(document)[self.captures[1]['work_id']]
        seen = work_views.view(document, work)
        said = job_observation.work_row_said(seen)
        self.assertEqual((seen['headline'], said[0]), ('WAITING', waiting['reason']))
        self.assertTrue(any('instance repository update' in line for line in said[1:]), said)
        # Review r2: the row's sub-row carries the exact fix too, the command whole on its own line.
        word, detail = job_tui._row_status(work, seen)
        sentence, command = detail.split('\n')
        self.assertEqual((word, sentence), ('WAITING', waiting['reason']))
        self.assertTrue(command.startswith(job_observation.COMMAND_FACT) and command.endswith('instance repository update --instance ' + str(self.selector)), command)
        # Review r3: the rendered 80-column frame shows that command as a command (`command_lines`), one paste-able
        # unit -- split only between shell words with ` \\` continuations, never wrapped as prose.
        label, text = job_observation.split_command_fact(command)
        state = mock.Mock(job_id=None, job_at=None, query='')
        view = job_tui.view_of(mock.Mock(document=document, observed_at=document.get('observed_at')))
        block = next(block for block in job_tui._list_rows(state, view, 80)[0] if any(sentence[:30] in line for line in block))
        # 0BH: the command is its own sub-row, `↳ ` at the row's mark, within the JOB column.
        at = next(index for index, line in enumerate(block) if line.lstrip().startswith(job_tui.SUB_ROW + label))
        shown = block[at:]
        mark = len(shown[0]) - len(shown[0].lstrip())
        self.assertEqual(shown, job_tui._sub_row(command, mark, job_tui._list_layout(view, 80)[2], 80))
        self.assertTrue(all(len(line) <= 80 for line in shown), shown)
        # Pasted back, it is the command exactly: split between words with ` \\` -- or, a word (this fixture's long
        # instance path) wider than the screen, hard-wrapped under its "ONE command" note, joined with nothing.
        if any('ONE command' in line for line in shown):
            pasted = ''.join(line for line in shown if not line.startswith(' '))
        else:
            self.assertTrue(all(line.endswith(' \\') for line in shown[1:-1]), shown)
            pasted = ' '.join(line.strip().removesuffix(' \\').strip() for line in shown).removeprefix(job_tui.SUB_ROW + label).strip()
        self.assertEqual(pasted, text)
        self.declare(self.nomination_commit)
        self.assertEqual(self.lane()['binding']['project_source']['revision'], self.nomination_commit)

    def test_0b2_names_holds_and_pending_prerequisites_honestly(self):
        """0B2 review r2 (EDGE): a Job with no display id says so, never its raw Work id as a name; an older release's
        held-base sentence ("Job 00B's prerequisites are met but ...") stays WAITING with its fix; a prerequisite whose
        ordinary creation is pending reads "not started yet", never "has no nominated Job"."""
        from baton_v12.job_manager import creation_requests
        unnamed = mock.Mock(work_display_id=mock.Mock(return_value=None))
        self.assertEqual(work_dependencies.shown_id(unnamed, '0000000a-W1234567890abcdef'), 'Job 90abcdef (no display id)')
        fix = [dict(label='Declare a base', command=['baton', 'instance', 'repository', 'update'], text='declares it')]
        old = dict(request_id='creation-request-x', job_id='j', recorded_at='t', request=dict(source_base='ready'),
                   hold=dict(message="Job 00B's prerequisites are met but this instance declares no base to take (x)", exits=fix))
        # 04O: the published Job (its met edge), read through `status_words.prerequisites_of`.
        met = dict(prerequisites=dict(edges=[dict(edge_id='e', work_id='w', requires='p', removal=None)]),
                   dependency_view=dict(ready=True, prerequisites=[dict(work_id='p', display_id='00A', done=dict(receipt='r'), reason='DONE')]))
        fact = creation_requests.job_fact(old, met)
        self.assertEqual((fact['word'], fact['sentence'], fact['fix']), ('WAITING', old['hold']['message'], fix))
        store, _ = self.rows()
        plain = dict(request=dict(capture=dict(work_id='w')))
        with mock.patch.object(creation_requests, 'pending_for', return_value=plain):
            self.assertEqual(work_dependencies._not_started(store, None, 'w'), work_dependencies.NOT_STARTED_PENDING)

    def test_0ak_a_waiting_schedule_prerequisite_can_be_removed_and_then_it_starts(self):
        """0AK (review r2 1): the waiting nomination is unactivated; the owner's removal of its prerequisite is fenced
        like an activated one's, never told to resume (which waits on that very prerequisite)."""
        from baton_v12.job_manager import creation_requests
        edge = self.add()
        self.declare(self.nomination_commit)
        self.assertEqual(self.lane()['state'], 'waiting')
        removed = self.remove(edge)
        self.assertEqual(removed['edge_id'], edge['edge_id'])
        store, _ = self.rows()
        self.assertEqual(creation_requests.status(store, self.job)['state'], 'pending')
        self.assertEqual(self.lane()['binding']['project_source']['revision'], self.nomination_commit)

    def shown(self, index):
        """0B2: reasons name a prerequisite by its display id."""
        with Authority.open(self.owned['authority_store']) as authority:
            return authority.work_display_id(self.captures[index]['work_id'])

    def capture_c(self):
        with Authority.open(self.owned['authority_store']) as authority:
            self.captures.append(authority.capture_work(self.owner, project_uuid=self.creation_project, source=self.source,
                display_name='C', objective='C', operation_id=str(uuid4())))

    def active(self, index=1):
        with Authority.open_readonly(self.owned['authority_store']) as authority:
            return [edge['edge_id'] for edge in authority.prerequisites(self.captures[index]['work_id'])['edges'] if not edge['removal']]

    def test_0b7_a_lane_job_held_by_unmet_a_moves_its_gate_to_a2(self):
        """0B7 (owner 2026-12-25, PushCoin): B is scheduled `--source-base ready` and held by unmet A. Add B->A2 (C
        here), then remove B->A: B waits on A2 alone, and starts from the declared base once A2 is DONE."""
        from baton_v12.job_manager import creation_requests
        self.capture_c()
        old = self.add()
        self.declare(self.nomination_commit)
        self.assertEqual(self.lane()['state'], 'waiting')
        new = self.add(prerequisite=2)
        self.remove(old)
        self.assertEqual(self.active(), [new['edge_id']])
        waiting = self.lane()
        self.assertEqual(waiting['state'], 'waiting')
        self.assertIn(self.shown(2), waiting['reason'])
        self.assertNotIn(self.shown(0), waiting['reason'])
        store, _ = self.rows()
        self.assertEqual(creation_requests.status(store, self.job)['state'], 'pending')
        self.mark(self.start(work=self.captures[2]['work_id'], job_id=str(uuid4()), request_file=str(Path(self.root, 'c-start.json')))['job_id'])
        self.assertEqual(self.lane()['binding']['project_source']['revision'], self.nomination_commit)

    def test_0b7_a_nominated_job_with_no_unmet_prerequisite_refuses_an_addition(self):
        self.capture_c()
        self.assertEqual(self.lane()['state'], 'waiting')  # no edges: only the fixture's untakeable base holds it
        with self.assertRaisesRegex(Refusal, 'could start at any moment; add a prerequisite while it is still gated \\(or before scheduling\\)'):
            self.add(prerequisite=2)
        self.assertEqual(self.active(), [])

    def test_0b7_a_done_racing_the_addition_has_one_outcome_in_either_order(self):
        """Both facts are Authority rows: whichever commits second sees the first."""
        self.capture_c()
        self.add()
        self.assertEqual(self.lane()['state'], 'waiting')
        a = self.nominate_a()['job_id']
        # Addition first: it commits, and A's DONE then leaves B waiting on C.
        new = self.add(prerequisite=2)
        self.mark(a)
        self.assertIn(self.shown(2), self.lane()['reason'])
        self.remove(new)
        # DONE first (A now DONE, no other unmet edge): the addition refuses and the graph is unchanged.
        with self.assertRaisesRegex(Refusal, 'could start at any moment'):
            self.add(prerequisite=2, request=str(uuid4()))
        self.assertEqual(len(self.active()), 1)

    def done_in_job_store_only(self):
        """B (nominated, admitted) waits on A; A is marked DONE with the copy to Authority cut (a crash between the
        two writes): the Job-store receipt exists, Authority's satisfying record does not."""
        self.add()
        self.start()
        a = self.nominate_a()['job_id']
        store, _ = self.rows()
        with mock.patch.object(successful_done, 'record_satisfying'):
            self.mark(a)
        self.assertIsNotNone(successful_done.receipt_of(store, a))
        return store, a

    def test_0b7_a_job_store_done_counts_only_once_authority_holds_it(self):
        store, a = self.done_in_job_store_only()
        with Authority.open_readonly(self.owned['authority_store']) as authority:
            view = work_dependencies.evaluate(store, authority, self.captures[1]['work_id'])
        self.assertFalse(view['ready'])
        self.assertIn('DONE, awaiting its Authority record', view['reason'])
        # A is unmet in Authority, so B is still gated and takes a new edge.
        self.capture_c()
        extra = self.add(prerequisite=2)
        # The existing refresh redoes the copy (`prerequisite remove` runs it): B is ready one copy later.
        self.remove(extra)
        self.assertTrue(work_dependencies.gate(store, self.job)['open'])
        with Authority.open_readonly(self.owned['authority_store']) as authority:
            self.assertEqual(authority.job_runs(self.captures[0]['work_id'])['satisfying_job_id'], a)
        self.assertEqual(scheduler.allocation_rows(store), [])

    def test_0b7_an_addition_and_done_between_evaluations_reads_never_make_b_ready(self):
        """Review r3 (concern): the edges and their DONE are read in ONE Authority snapshot. B->C is added and A's
        DONE copied (each committing on its own connection) after evaluation read B's edges but before it read A's
        DONE; the evaluation still sees one instant (A unmet), and the next one sees B waiting on C."""
        store, a = self.done_in_job_store_only()
        self.capture_c()
        real, fired = Authority.job_runs, []
        def interleaved(authority, work_id):
            if not fired:
                fired.append(work_id)
                self.add(prerequisite=2)
                with Authority.open(self.owned['authority_store']) as other:
                    successful_done.record_satisfying(store, other, a)
            return real(authority, work_id)
        with Authority.open(self.owned['authority_store']) as authority, mock.patch.object(Authority, 'job_runs', interleaved):
            view = work_dependencies.evaluate(store, authority, self.captures[1]['work_id'])
        self.assertEqual(fired, [self.captures[0]['work_id']])
        self.assertFalse(view['ready'])
        self.assertEqual([one['work_id'] for one in view['prerequisites']], [self.captures[0]['work_id']])
        self.refresh(store)
        gate = work_dependencies.gate(store, self.job)
        self.assertFalse(gate['open'])
        self.assertIn(self.shown(2), gate['state'])
        self.assertNotIn(self.captures[0]['work_id'] + ':', gate['state'])

    def test_0b7_a_cycle_through_a_gated_nominated_job_refuses(self):
        self.capture_c()
        self.add()
        back = self.add(dependent=2, prerequisite=1)
        self.assertEqual(self.lane()['state'], 'waiting')
        with self.assertRaisesRegex(Refusal, 'prerequisite cycle'):
            self.add(prerequisite=2)
        with self.assertRaisesRegex(Refusal, 'prerequisite cycle'):
            self.add(dependent=1, prerequisite=1)
        self.assertEqual(len(self.active()), 1)
        self.assertEqual(self.active(2), [back['edge_id']])

    def test_0ak_an_invalid_scope_refuses_before_the_selection_is_reserved(self):
        """0AK (review r2 EDGE): the resolver's own scope rule refuses before nomination, so a corrected schedule runs."""
        with self.assertRaises(ContractRefusal):
            self.lane(work_scope='../src', job_id=str(uuid4()), request_file=str(Path(self.root, 'bad-scope.json')))
        self.parked(1)
        self.assertEqual(self.lane()['state'], 'waiting')

    def test_0ak_source_base_is_explicit_and_exclusive(self):
        with self.assertRaisesRegex(ContractRefusal, 'not both'):
            self.start(source_base='ready')
        with self.assertRaisesRegex(ContractRefusal, '--source-base ready'):
            self.start(source_commit=None)
        with self.assertRaises(SystemExit):
            self.start(source_commit=None, source_base='later')
        store, _ = self.rows()
        self.assertEqual(submission.job_rows(store), [])
        self.parked(1)

    def test_all_remaining_prerequisites_and_removal_import_restart(self):
        with Authority.open(self.owned['authority_store']) as authority:
            self.captures.append(authority.capture_work(self.owner, project_uuid=self.creation_project, source=self.source,
                display_name='C', objective='C', operation_id=str(uuid4())))
        first, second = self.add(), self.add(prerequisite=2)
        self.start()
        a = self.nominate_a()['job_id']
        self.mark(a)
        store, _ = self.rows()
        self.refresh(store)
        self.assertFalse(work_dependencies.gate(store, self.job)['open'])
        request = str(uuid4())
        original = Authority.remove_prerequisite
        def interrupted(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError('cut after Authority removal')
        with mock.patch.object(Authority, 'remove_prerequisite', interrupted), self.assertRaises(RuntimeError):
            self.remove(second, request)
        self.assertTrue(work_dependencies.pending(store, self.job))
        with self.assertRaises(ContractRefusal):
            work_dependencies.require_ready(store, self.job)
        self.refresh(store)
        self.assertFalse(work_dependencies.pending(store, self.job))
        self.assertTrue(work_dependencies.gate(store, self.job)['open'])
        self.assertEqual(self.remove(second, request)['edge_id'], second['edge_id'])
        self.assertIsNone(successful_done.receipt_of(store, self.captures[2]['work_id']))
        self.parked(2)

    def test_direct_reservation_and_owner_authentication_refuse(self):
        self.add()
        self.start()
        store, _ = self.rows()
        from baton_v12.job_manager import episodes
        row = submission.stages_of(store, self.job)[0]
        stage = episodes.attempting(row, episodes.live_of(store, row['stage_id']))
        with self.assertRaises(ContractRefusal):
            scheduler.reserve(store, stage)
        self.assertEqual(scheduler.allocation_rows(store), [])
        with mock.patch('tools.manual_job.os.getuid', return_value=987654), self.assertRaises((ContractRefusal, Refusal)):
            self.mark(self.job)

    def test_concurrent_opposite_edges(self):
        def argv(left, right):
            return [sys.executable, '-m', 'tools.stack_command', 'job', 'prerequisite', 'add', self.captures[left]['work_id'],
                    '--instance', self.selector, '--requires', self.captures[right]['work_id'], '--request-id', str(uuid4())]
        children = [subprocess.Popen(argv(a, b), cwd=Path(__file__).resolve().parents[2], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for a, b in ((0, 1), (1, 0))]
        outcomes = []
        try:
            for child in children:
                out, err = child.communicate(timeout=45)
                outcomes.append(child.returncode)
            self.assertEqual(outcomes.count(0), 1, outcomes)
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.wait()


    def test_manual_done_preserves_closed_and_never_selected_phases(self):
        from baton_v12.job_manager import manual, projection
        from baton_v12.job_manager.delegation import Unobserved
        from tools import job_observation
        store, _ = self.rows()
        admitted_manual(store, 'manual-report', dict(scope=['v12'], wall_seconds=600))
        manual.add_phase(store, 'manual-report', 'report', dict(kind='research', statement='Report', scope=['v12'], depends_on=[],
            work_id=self.captures[0]['work_id'], profile_name='research', profile_digest='sha256:'+'a'*64,
            input_digest='sha256:'+'b'*64, policy_digest='sha256:'+'c'*64))
        manual.close_job(store, 'manual-report')
        before = manual.snapshot(store)[0]
        self.assertIsNone(successful_done.receipt_of(store, 'manual-report'))
        self.mark('manual-report')
        after = manual.snapshot(store)[0]
        self.assertEqual(before['phases'], after['phases'])
        self.assertEqual(before['closed_at'], after['closed_at'])
        with self.assertRaises(ContractRefusal):
            manual.start_phase(store, 'manual-report', 'report')
        document = projection.status(store, Unobserved(), observed_at=store._now())
        job = next(job for job in document['jobs'] if job['job_id'] == 'manual-report')
        self.assertEqual(job_observation.job_view(document, job)['headline'], 'DONE')
        self.parked(0)

    def test_cancelled_prerequisite_is_not_done_and_owner_mark_retains_cancellation(self):
        from baton_v12.job_manager import cancellation, episodes, job_control
        self.add()
        self.start()
        a = self.nominate_a()['job_id']
        store, _ = self.rows()
        cancelled = cancellation.request(store, job_id=a, reason='Owner cancelled original attempt')
        self.refresh(store)
        self.assertFalse(work_dependencies.gate(store, self.job)['open'])
        self.mark(a)
        self.refresh(store)
        self.assertTrue(work_dependencies.gate(store, self.job)['open'])
        self.assertEqual(cancellation.request(store, job_id=a, reason='Owner cancelled original attempt'), cancelled)
        row = submission.stages_of(store, a)[0]
        with self.assertRaises(ContractRefusal):
            scheduler.reserve(store, episodes.attempting(row, episodes.live_of(store, row['stage_id'])))
        self.assertEqual(job_control.closed_of(store, a)['cause'], 'owner-done')

    def test_generic_submission_alias_and_missing_evidence_stay_blocked(self):
        from baton_v12.job_manager import creation, episodes
        self.add()
        self.start()
        store, _ = self.rows()
        original = creation.resolution_of(store, self.job)['submission']
        document = json.loads(json.dumps(original))
        document['submission_id'] = 'generic-alias'
        document['jobs'][0]['job_id'] = 'generic-alias'
        for stage in document['jobs'][0]['stages']:
            for dependency in stage.get('depends_on', []):
                dependency['job_id'] = 'generic-alias'
        admitted_document(store, document)
        self.refresh(store)
        self.assertFalse(work_dependencies.gate(store, 'generic-alias')['open'])
        row = submission.stages_of(store, 'generic-alias')[0]
        with self.assertRaises(ContractRefusal):
            scheduler.reserve(store, episodes.attempting(row, episodes.live_of(store, row['stage_id'])))
        with mock.patch.object(Authority, 'work_selection', side_effect=OSError('store unavailable')):
            self.refresh(store)
        self.assertIn('unavailable', work_dependencies.gate(store, self.job)['state'])
        self.assertEqual(scheduler.allocation_rows(store), [])

    def test_removal_intent_cut_before_authority_and_addition_nomination_race(self):
        edge = self.add()
        self.start()
        request = str(uuid4())
        with mock.patch.object(Authority, 'remove_prerequisite', side_effect=OSError('before Authority removal')), self.assertRaises(OSError):
            self.remove(edge, request)
        store, _ = self.rows()
        self.assertTrue(work_dependencies.pending(store, self.job))
        self.refresh(store)
        self.assertFalse(work_dependencies.pending(store, self.job))
        self.assertTrue(work_dependencies.gate(store, self.job)['open'])
        # 0B7: nominated with no unmet edge left -- it could start at any moment.
        with self.assertRaisesRegex(Refusal, 'could start at any moment'):
            self.add()

    def test_owner_start_cannot_revive_done_and_pending_start_blocks_mark(self):
        from baton_v12.job_manager import owner_phase_start
        from tools import instance, manual_job
        self.start()
        store, _ = self.rows()
        actor = manual_job._owner_actor(instance.read(self.selector), self.selector)
        with Authority.open(self.owned['authority_store']) as authority:
            start = owner_phase_start.request(store, authority, self.job, 'implementation', operation_id='pending-start', actor=actor, body='Owner selects phase')
        with self.assertRaisesRegex(ContractRefusal, 'Start is pending'):
            self.mark(self.job)
        self.assertIsNone(successful_done.receipt_of(store, self.job))


    def test_shared_status_reads_are_inert_and_show_parked_and_nominated_reasons(self):
        import hashlib
        from baton_v12.job_manager import reading, work_views
        self.add()
        paths = [self.owned['authority_store'], self.owned['job_store']]
        before = [hashlib.sha256(Path(path).read_bytes()).hexdigest() for path in paths]
        document = reading.read_status(self.owned['job_store'], authority_uuid=self.owned['authority_uuid'],
            incarnation='dependency-status', clock=job_manager._utc_clock(), authority_store=self.owned['authority_store'])
        work = next(work for work in document['works'] if work['work_id'] == self.captures[1]['work_id'])
        # 04O: a parked Job held by its prerequisite says DEPS and names it on one Details line, its reasoning only in
        # `job prerequisites J`.
        a = next(one['display_id'] for one in document['works'] if one['work_id'] == self.captures[0]['work_id'])
        parked = work_views.view(document, work)
        self.assertEqual(parked['headline'], 'DEPS')
        self.assertIn('Needs: ' + a + ' (open)', parked['details'])
        self.assertNotIn('no nominated Job', '\n'.join(parked['details']))
        self.assertEqual(before, [hashlib.sha256(Path(path).read_bytes()).hexdigest() for path in paths])
        self.start()
        store, _ = self.rows()
        self.refresh(store)
        document = reading.read_status(self.owned['job_store'], authority_uuid=self.owned['authority_uuid'],
            incarnation='dependency-status', clock=job_manager._utc_clock(), authority_store=self.owned['authority_store'])
        from tools import job_observation
        job = next(job for job in document['jobs'] if job['job_id'] == self.job)
        view = job_observation.job_view(document, job)
        self.assertEqual((view['headline'], view['headline_reason']), ('DEPS', ''))  # 04O: a Run held by its prerequisite
        # 04O review r1 (8): A DONE before the manager's refresh -- the headline and the line read one state.
        self.mark(self.nominate_a()['job_id'])
        document = reading.read_status(self.owned['job_store'], authority_uuid=self.owned['authority_uuid'],
            incarnation='dependency-status', clock=job_manager._utc_clock(), authority_store=self.owned['authority_store'])
        job = next(job for job in document['jobs'] if job['job_id'] == self.job)
        line = job_observation.run_prerequisite_line(work_views.works_by_id(document), job)
        # 04O round 5 (owner 2026-12-26): mark-done copies DONE to Authority at once, so the Needs line is all done
        # while the projection the gate holds is still blocked: DEPS, no reason, no sub-row, never UNKNOWN, and the
        # phase names what the classification names -- until the manager's next pass (`refresh`) opens the gate.
        self.assertEqual(line, 'Needs: ' + a + ' (done)')
        observed = job_observation.job_view(document, job)
        self.assertEqual((observed['headline'], observed['headline_reason'], observed['wait_reasons']), ('DEPS', '', []))
        self.assertFalse([phase['reason'] for phase in job_observation.phase_views(document, job) if 'blocker unknown' in phase['reason']])
        self.refresh(store)
        document = reading.read_status(self.owned['job_store'], authority_uuid=self.owned['authority_uuid'],
            incarnation='dependency-status', clock=job_manager._utc_clock(), authority_store=self.owned['authority_store'])
        job = next(job for job in document['jobs'] if job['job_id'] == self.job)
        self.assertEqual(job_observation.run_prerequisite_line(work_views.works_by_id(document), job), 'Needs: ' + a + ' (done)')
        self.assertNotIn(job_observation.job_view(document, job)['headline'], ('DEPS', 'BLOCKED'))

    def test_external_owners_are_never_read_under_job_transaction(self):
        store, _ = self.rows()
        authority = mock.Mock()
        control = mock.Mock()
        with store.read_snapshot():
            for operation in (lambda: work_dependencies.evaluate(store, authority, self.captures[0]['work_id']),
                              lambda: work_dependencies.refresh(store, authority),
                              lambda: work_dependencies.remove(store, authority, self.owner, edge_id=str(uuid4()), operation_id=str(uuid4())),
                              lambda: successful_done.mark(store, authority, control, str(uuid4()), operation_id=str(uuid4()), reason='done', actor={})):
                with self.assertRaises(ContractRefusal):
                    operation()
        self.assertEqual(authority.mock_calls, [])
        self.assertEqual(control.mock_calls, [])


    def test_cross_path_changed_removal_request_never_strands_intent(self):
        first = self.add()
        request = str(uuid4())
        self.remove(first, request)
        second = self.add()
        self.start()
        with self.assertRaises((Refusal, ContractRefusal)):
            self.remove(second, request)
        store, _ = self.rows()
        self.assertEqual(work_dependencies.pending(store, self.job), [])
        # Reverse cut: retain a nominated intent before the Authority write,
        # then attempt to reuse its UUID for a different parked edge.
        with Authority.open(self.owned['authority_store']) as authority:
            self.captures.append(authority.capture_work(self.owner, project_uuid=self.creation_project, source=self.source,
                display_name='C', objective='Parked C', operation_id=str(uuid4())))
        parked = self.add(dependent=2)
        request = str(uuid4())
        with mock.patch.object(Authority, 'remove_prerequisite', side_effect=OSError('cut before Authority')), self.assertRaises(OSError):
            self.remove(second, request)
        with self.assertRaises(ContractRefusal):
            self.remove(parked, request)
        self.refresh(store)
        self.assertEqual(work_dependencies.pending(store, self.job), [])
        with Authority.open_readonly(self.owned['authority_store']) as authority:
            self.assertIsNone(authority.prerequisite_edge(parked['edge_id'])['removal'])
            self.assertIsNotNone(authority.prerequisite_edge(second['edge_id'])['removal'])

    def test_concurrent_cross_path_removal_request_has_one_winner(self):
        nominated = self.add()
        self.start()
        with Authority.open(self.owned['authority_store']) as authority:
            self.captures.append(authority.capture_work(self.owner, project_uuid=self.creation_project, source=self.source,
                display_name='C', objective='Parked C', operation_id=str(uuid4())))
        parked = self.add(dependent=2)
        request = str(uuid4())
        children = [subprocess.Popen([sys.executable, '-m', 'tools.stack_command', 'job', 'prerequisite', 'remove', edge['work_id'],
            '--instance', self.selector, '--edge', edge['edge_id'], '--request-id', request],
            cwd=Path(__file__).resolve().parents[2], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for edge in (nominated, parked)]
        try:
            answers = []
            for child in children:
                out, err = child.communicate(timeout=45)
                answers.append(child.returncode)
            self.assertEqual(answers.count(0), 1)
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.wait()
        store, _ = self.rows()
        self.refresh(store)
        self.assertEqual(work_dependencies.pending(store, self.job), [])

    def test_legacy_generic_recovers_after_authority_becomes_available(self):
        from tests.job_manager import fixtures
        store, _ = self.rows()
        admitted_document(store, fixtures.submission())
        with mock.patch.object(Authority, 'work_capture', side_effect=OSError('unavailable')):
            self.refresh(store)
        self.assertFalse(work_dependencies.gate(store, 'job-a')['open'])
        self.refresh(store)
        self.assertTrue(work_dependencies.gate(store, 'job-a')['open'])


class JoinedDependencies(nomination.JoinedNomination):
    command = Dependencies.command
    add = Dependencies.add
    remove = Dependencies.remove
    mark = Dependencies.mark

    stack = Dependencies.stack
    with_job = Dependencies.with_job
    capture_c = Dependencies.capture_c
    lane = Dependencies.lane
    job_verb = Dependencies.job_verb
    revise = Dependencies.revise
    serve = Dependencies.serve
    declare = Dependencies.declare

    def test_0e7_a_rescheduled_first_run_after_a_withdrawal_is_admitted_and_a_live_nomination_still_refuses(self):
        """0E7 (PushCoin, 0CW regression), through the serving scheduler: a `--source-base ready` first Run whose
        creation was refused after its binding still owns its Job (a refusal is no withdrawal); once the owner withdraws
        it with `job cancel`, the Job revised and scheduled again is admitted when its prerequisite is DONE, by the
        Authority's withdrawal receipt -- the withdrawn binding stays in the journal. Read without that receipt, the admit
        is deferred naming `job status` and `job cancel` of the binding's Run, and retried when the receipt is read.
        Another Job on the same Work, beside the live nomination, is still refused."""
        from baton_v12.job_manager import creation, creation_requests, episodes, projection
        from tests.tools.test_parked_work_nomination import commit
        held = self.deployment()
        self.capture_pair()
        work = self.captures[1]['work_id']
        with Authority.open_readonly(self.owned['authority_store']) as authority:
            shown = authority.work_display_id(work)
        self.add()
        refused = self.job
        self.assertEqual(self.lane(request_file=str(Path(self.root, 'refused.json')))['state'], 'waiting')
        store = held['jobs']
        with mock.patch.object(nomination.ProjectAdmission, 'ready_source', side_effect=ContractRefusal('refused', 'precondition', 'base unreadable')):
            self.assertIsNone(self.serve(store))
        self.assertEqual(creation_requests.status(store, refused)['state'], 'refused')
        self.assertIsNotNone(creation.project_binding_of(store, refused))
        with Authority.open(self.owned['authority_store']) as authority:
            self.assertEqual(authority.work_selection(work)['selection']['job_id'], refused)
            self.assertIsNone(authority.work_job_withdrawal(refused), 'a refusal after binding is not a withdrawal')
            self.assertEqual(work_dependencies._withdrawn(store, authority, {work}, str(uuid4())), [])
        # The owner withdraws it, revises and schedules again.
        self.assertEqual(self.job_verb('cancel', shown, '--run', refused, '--reason', 'owner revises first')['state'], 'withdrawn')
        with Authority.open(self.owned['authority_store']) as authority:
            self.assertEqual(work_dependencies._withdrawn(store, authority, {work}, str(uuid4())), [refused])
        self.assertEqual(self.revise('Revised after the withdrawal')['revision'], 2)
        self.job = str(uuid4())
        self.assertEqual(self.lane(request_file=str(Path(self.root, 'rescheduled.json')))['state'], 'waiting')
        self.mark(self.start(work=self.captures[0]['work_id'], job_id=str(uuid4()), request_file=str(Path(self.root, 'a.json')))['job_id'])
        self.declare(commit(self.source, 'A integrated'))
        self.assertIsNotNone(self.serve(store))
        self.assertEqual(creation_requests.status(store, self.job)['state'], 'created')
        self.adopted(held)
        # Without the withdrawal receipt (an installed runtime from before this change read none) the admit is deferred, its exits journalled as data...
        with mock.patch.object(Authority, 'work_job_withdrawal', return_value=None):
            self.ticked(held, rounds=2)
        def deferrals():
            job = next(one for one in projection.status(store, held['composed'], observed_at=store._now())['jobs'] if one['job_id'] == self.job)
            return [one for stage in job['stages'] for one in stage.get('deferral') or () if one['act'] == 'admit']
        deferral, = deferrals()
        self.assertEqual(deferral['message'], 'captured Work belongs to another nominated Job')
        self.assertEqual([one['command'][1:] for one in deferral['exits']],
                         [['job', 'status', work, '--instance', self.selector],
                          ['job', 'cancel', work, '--run', refused, '--instance', self.selector, '--reason', '<reason>']])
        self.assertEqual(scheduler.allocation_rows(held['jobs'], self.job + '/implementation'), [])
        # ...and retried by the next sweep once the receipt is read: admitted, the deferral cleared.
        implementation = self.driven(held, self.job)
        self.assertEqual(deferrals(), [])
        self.assertEqual(implementation['work_id'], work)
        self.assertEqual(len(scheduler.allocation_rows(held['jobs'], self.job + '/implementation')), 1)
        self.assertEqual(work_dependencies.observation(store, self.job)['withdrawn'], [refused])
        # Another Job on the same Work, beside the live nomination: refused, naming that Run.
        document = json.loads(json.dumps(creation.resolution_of(store, self.job)['submission']))
        document['submission_id'] = document['jobs'][0]['job_id'] = 'generic-alias'
        for stage in document['jobs'][0]['stages']:
            for dependency in stage.get('depends_on', []):
                dependency['job_id'] = 'generic-alias'
        admitted_document(store, document)
        self.adopted(held)
        self.ticked(held, rounds=1)
        self.assertEqual(work_dependencies.observation(store, 'generic-alias')['withdrawn'], [refused])
        row = submission.stages_of(store, 'generic-alias')[0]
        with self.assertRaisesRegex(ContractRefusal, 'captured Work belongs to another nominated Job') as other:
            scheduler.reserve(store, episodes.attempting(row, episodes.live_of(store, row['stage_id'])))
        self.assertEqual(other.exception.exits[1]['command'][1:6], ['job', 'cancel', work, '--run', self.job])
        self.assertEqual(scheduler.allocation_rows(held['jobs'], 'generic-alias/implementation'), [])

    def test_owner_removal_releases_running_scheduler_without_restart(self):
        from baton_v12.job_manager import reading
        held = self.deployment()
        self.capture_pair()
        edge = self.stack('prerequisite', 'add', '--work', self.captures[1]['work_id'],
            '--requires', self.captures[0]['work_id'], '--request-id', str(uuid4()))
        self.start()
        self.adopted(held)
        self.ticked(held, rounds=3)
        self.assertEqual(self.engine.starts, [])
        self.assertIn('has no nominated Job', work_dependencies.gate(held['jobs'], self.job)['state'])
        self.stack('prerequisite', 'remove', '--edge', edge['edge_id'], '--request-id', str(uuid4()))
        self.assertTrue(work_dependencies.gate(held['jobs'], self.job)['open'])
        self.assertNotIn(self.captures[0]['work_id'], work_dependencies.gate(held['jobs'], self.job)['state'])
        document = reading.read_status(self.owned['job_store'], authority_uuid=self.owned['authority_uuid'],
            incarnation='removed-dependency-status', clock=job_manager._utc_clock(), authority_store=self.owned['authority_store'])
        from tools import job_observation
        job = next(job for job in document['jobs'] if job['job_id'] == self.job)
        self.assertNotIn('has no nominated Job', job_observation.job_view(document, job)['headline_reason'])
        # Keep the very same scheduler/composition alive across the owner command.
        self.driven(held, self.job)
        self.assertEqual(len(self.engine.starts), 1)

    def test_wait_restart_removal_and_completion_launch_once(self):
        held = self.deployment()
        self.capture_pair()
        edge = self.add()
        self.start()
        self.adopted(held)
        self.ticked(held, rounds=3)
        self.assertEqual(self.engine.starts, [])
        self.assertEqual(scheduler.allocation_rows(held['jobs']), [])
        self.adopted(held)
        self.ticked(held, rounds=3)
        self.assertEqual(self.engine.starts, [])
        self.remove(edge)
        implementation = self.driven(held, self.job)
        self.adopted(held)
        self.ticked(held, rounds=3)
        self.assertEqual(len(self.engine.starts), 1)
        self.assertEqual(len(scheduler.allocation_rows(held['jobs'])), 1)
        self.assertEqual(implementation['work_id'], self.captures[1]['work_id'])
        self.parked(0)
        self.assertEqual(self.remove(edge, str(uuid4()))['edge_id'], edge['edge_id'])

    def test_done_releases_all_edges_and_unrelated_work_reaches_review(self):
        from baton_v12.job_manager import creation, job_integration
        from baton_v12.worker_manager import review_cycles
        held = self.deployment()
        self.capture_pair()
        self.add()
        with Authority.open(self.owned['authority_store']) as authority:
            self.captures.append(authority.capture_work(self.owner, project_uuid=self.creation_project, source=self.source,
                display_name='C', objective='Independent C', operation_id=str(uuid4())))
        self.add(prerequisite=2)
        self.start()
        a = self.start(work=self.captures[0]['work_id'], job_id=str(uuid4()), request_file=str(Path(self.root, 'a.json')))['job_id']
        c = self.start(work=self.captures[2]['work_id'], job_id=str(uuid4()), request_file=str(Path(self.root, 'c.json')))['job_id']
        self.mark(a)
        self.adopted(held)
        producer = self.driven(held, c)
        self.assertEqual(len(self.engine.starts), 1)
        self.assertEqual(self.turn(held, 'implementation', producer['attempt_id'], c), 0)
        reviewer = self.driven(held, c, kind='review')
        worker = self.worker_of(held['composed'], 'review')
        attachment = review_cycles.review_for_attempt(held['control'], attempt_id=reviewer['attempt_id'], generation=worker.stage.deployment.generation_of(reviewer['attempt_id']))
        checkpoint = review_cycles.checkpoint_of(held['control'], attachment['checkpoint_id'])
        self._judging = self.reviewing_agent(checkpoint['evidence'], verdict='accepted')
        self.assertEqual(self.turn(held, 'review', reviewer['attempt_id'], c), 0)
        self.driven(held, c, kind='review', want='completed')
        self.assertEqual(scheduler.allocation_rows(held['jobs'], self.job + '/implementation'), [])
        self.assertIsNone(successful_done.receipt_of(held['jobs'], c))
        # Real accepted review is not DONE. A deterministic trusted integration
        # adapter proves the selected target at its normal product boundary.
        class Adapter:
            name = 'deterministic-ordering-test/1'
            def prove(self, accepted, target):
                return dict(adapter=self.name, verdict_id=accepted['verdict_id'], candidate=accepted['head_object'], target=target, evidence='deterministic fixture target')
        from tools.manual_job import _owner_actor
        from tools import instance
        actor = _owner_actor(instance.read(self.selector), self.selector)
        receipt = job_integration.record(held['jobs'], c, candidate=checkpoint['head_object'],
            target=dict(identity='test-target', revision='accepted-revision'), actor=actor,
            operations=held['composed'], control=held['control'], adapter=Adapter())
        self.assertEqual(successful_done.receipt_of(held['jobs'], c)['receipt'], receipt)
        self.adopted(held)
        self.driven(held, self.job)
        self.assertEqual(len(self.engine.starts), 3)
        self.ticked(held, rounds=3)
        self.assertEqual(len(self.engine.starts), 3)
        self.assertEqual(self.mark(c), receipt)
        self.assertIsNone(successful_done.owner_receipt(held['jobs']._connection, c))

    def test_removal_races_completion_and_allocation_after_restart(self):
        held = self.deployment()
        self.capture_pair()
        edge = self.add()
        self.start()
        a = self.start(work=self.captures[0]['work_id'], job_id=str(uuid4()), request_file=str(Path(self.root, 'a.json')))['job_id']
        self.adopted(held)
        # Both installed owner commands run in distinct processes; scheduler
        # ticks race them on separate SQLite handles. Do not tick before the
        # mark completes: A is intentionally owner-disposed before execution.
        commands = [ ['mark-done', '--job', a, '--reason', 'Successful owner disposition'],
                     ['prerequisite', 'remove', '--edge', edge['edge_id']] ]
        children = []
        for args in commands:
            route = 'manager' if args[0] == 'mark-done' else 'work'
            children.append(subprocess.Popen([sys.executable, '-m', 'tools.stack_command', *installed([route, *self.with_job(args),
                '--instance', self.selector, '--request-id', str(uuid4())])], cwd=Path(__file__).resolve().parents[2], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        try:
            out, err = children[0].communicate(timeout=45)
            self.assertEqual(children[0].returncode, 0, err)
            self.ticked(held, rounds=3)
            out, err = children[1].communicate(timeout=45)
            # Either removal reserves first, or allocation wins and removal
            # refuses. Both orderings leave canonical DONE sufficient.
            if children[1].returncode:
                self.assertIn('execution already admitted', err)
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.wait()
        self.adopted(held)
        self.driven(held, self.job)
        self.ticked(held, rounds=3)
        self.assertEqual(len(self.engine.starts), 1)
        self.assertEqual(len(scheduler.allocation_rows(held['jobs'])), 1)

    def test_allocation_wins_removal_and_running_mark_refuse(self):
        held = self.deployment()
        self.capture_pair()
        edge = self.add()
        self.start()
        a = self.start(work=self.captures[0]['work_id'], job_id=str(uuid4()), request_file=str(Path(self.root, 'a.json')))['job_id']
        self.mark(a)
        self.adopted(held)
        self.driven(held, self.job)
        with self.assertRaisesRegex(ContractRefusal, 'execution already admitted'):
            self.remove(edge)
        # 0B7: allocated -- its edges are met, so an addition refuses.
        self.capture_c()
        with self.assertRaisesRegex(Refusal, 'could start at any moment'):
            self.add(prerequisite=2)
        with self.assertRaises(ContractRefusal):
            self.mark(self.job)
        with Authority.open_readonly(self.owned['authority_store']) as authority:
            self.assertIsNone(authority.prerequisite_edge(edge['edge_id'])['removal'])
        self.assertEqual(len(self.engine.starts), 1)

    def test_cancelled_and_expired_dependents_do_not_revive(self):
        from baton_v12.job_manager import cancellation, job_control
        from tests.job_manager import fixtures
        held = self.deployment()
        self.capture_pair()
        edge = self.add()
        self.start()
        self.adopted(held)
        self.ticked(held, rounds=2)
        cancellation.request(held['jobs'], job_id=self.job, reason='Cancel while waiting')
        self.remove(edge)
        self.ticked(held, rounds=3)
        self.assertEqual(self.engine.starts, [])
        self.assertEqual(scheduler.allocation_rows(held['jobs']), [])
        # A separate nominated dependent reaches its ordinary deadline while
        # waiting. Removing its only edge does not reset that deadline.
        with Authority.open(self.owned['authority_store']) as authority:
            self.captures.append(authority.capture_work(self.owner, project_uuid=self.creation_project, source=self.source,
                display_name='D', objective='Expiry', operation_id=str(uuid4())))
        edge = self.add(dependent=2)
        other = self.start(work=self.captures[2]['work_id'], job_id=str(uuid4()), request_file=str(Path(self.root, 'expiry.json')), control_profile='documentation/1')['job_id']
        self.adopted(held)
        self.ticked(held, rounds=2)
        from baton_v12.job_manager import episodes
        row = submission.stages_of(held['jobs'], other)[0]
        attempt = episodes.attempting(row, episodes.live_of(held['jobs'], row['stage_id']))
        # Advance the trusted Job clock; no budget row is edited by this test.
        with mock.patch.object(held['jobs'], '_now', return_value='2099-01-01T00:00:00.000Z'):
            self.assertIsNotNone(job_control.closed_of(held['jobs'], other))
            self.remove(edge)
            with Authority.open(self.owned['authority_store']) as authority:
                work_dependencies.refresh(held['jobs'], authority)
            with self.assertRaises(ContractRefusal):
                scheduler.reserve(held['jobs'], attempt)
        self.assertEqual(self.engine.starts, [])
        self.assertEqual(scheduler.allocation_rows(held['jobs']), [])

    def completed_prerequisite(self):
        from baton_v12.worker_manager import review_cycles
        held = self.deployment()
        self.capture_pair()
        self.add()
        self.start()
        a = self.start(work=self.captures[0]['work_id'], job_id=str(uuid4()), request_file=str(Path(self.root, 'completed-a.json')))['job_id']
        self.adopted(held)
        producer = self.driven(held, a)
        self.assertEqual(self.turn(held, 'implementation', producer['attempt_id'], a), 0)
        reviewer = self.driven(held, a, kind='review')
        worker = self.worker_of(held['composed'], 'review')
        attachment = review_cycles.review_for_attempt(held['control'], attempt_id=reviewer['attempt_id'], generation=worker.stage.deployment.generation_of(reviewer['attempt_id']))
        checkpoint = review_cycles.checkpoint_of(held['control'], attachment['checkpoint_id'])
        self._judging = self.reviewing_agent(checkpoint['evidence'], verdict='accepted')
        self.assertEqual(self.turn(held, 'review', reviewer['attempt_id'], a), 0)
        self.driven(held, a, kind='review', want='completed')
        from tools import instance, manual_job
        actor = manual_job._owner_actor(instance.read(self.selector), self.selector)
        return held, a, checkpoint, actor

    def test_decline_then_owner_done_preserves_history_and_releases_dependents(self):
        from baton_v12.job_manager import job_integration, projection
        held, a, checkpoint, actor = self.completed_prerequisite()
        declined = job_integration.decline(held['jobs'], a, candidate=checkpoint['head_object'], reason='Do not integrate this report',
            actor=actor, operations=held['composed'], control=held['control'])
        self.ticked(held, rounds=2)
        self.assertEqual(len(self.engine.starts), 2)
        self.assertIsNone(successful_done.receipt_of(held['jobs'], a))
        self.mark(a)
        self.assertEqual(job_integration.declined_of(held['jobs'], a), declined)
        shown = projection._integration_of(held['jobs'], a)
        self.assertEqual(shown['integration_declined'], declined)
        self.assertEqual(shown['successful_done']['kind'], 'owner-marked')
        self.driven(held, self.job)
        self.assertEqual(len(self.engine.starts), 3)

    def test_mark_wins_racing_integration_and_decline_commit(self):
        from baton_v12.job_manager import job_integration
        held, a, checkpoint, actor = self.completed_prerequisite()
        original = job_integration._phase_identity
        triggered = False
        def cut(store, job_id):
            nonlocal triggered
            answer = original(store, job_id)
            if not triggered:
                triggered = True
                # A second installed owner process commits between disposition
                # preflight and compare-and-commit. All receipt APIs stay real.
                child = subprocess.run([sys.executable, '-m', 'tools.stack_command', *installed(['manager', 'mark-done',
                    '--instance', self.selector, '--job', a, '--request-id', str(uuid4()), '--reason', 'Successful report'])],
                    cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=45)
                self.assertEqual(child.returncode, 0, child.stderr)
            return answer
        class Adapter:
            name = 'deterministic-ordering-test/1'
            def prove(self, accepted, target):
                return dict(adapter=self.name, verdict_id=accepted['verdict_id'], candidate=accepted['head_object'], target=target, evidence='simulation')
        with mock.patch.object(job_integration, '_phase_identity', cut), self.assertRaisesRegex(ContractRefusal, 'owner-marked DONE'):
            job_integration.record(held['jobs'], a, candidate=checkpoint['head_object'], target=dict(identity='target', revision='revision'),
                actor=actor, operations=held['composed'], control=held['control'], adapter=Adapter())
        with self.assertRaisesRegex(ContractRefusal, 'owner-marked DONE'):
            job_integration.decline(held['jobs'], a, candidate=checkpoint['head_object'], reason='Late decline',
                actor=actor, operations=held['composed'], control=held['control'])
        self.assertIsNone(job_integration.receipt_of(held['jobs'], a))
        self.assertIsNone(job_integration.declined_of(held['jobs'], a))
        self.assertEqual(successful_done.receipt_of(held['jobs'], a)['kind'], 'owner-marked')


from tests.job_manager.fixtures import admitted_manual
