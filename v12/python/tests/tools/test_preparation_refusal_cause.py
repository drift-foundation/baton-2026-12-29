"""Job 031: a recorded preparation refusal is the attempt's cause, and is logged.

The live shape is Work 030's (`OwnerPhaseStart.prelaunch_refused_implementation`):
real Job and Control stores, real manager sweeps and real stage execution; the
implementation attempt is claimed and its preparation refused with
policy/denied before any runtime starts. SIMULATED: the engine daemon and the
provider process, exactly as that fixture documents. Nothing live is read.

Covered:
(a) attempt diagnostics names the preparation refusal as the top-level cause
    (kind, reason, message, each with its source) and reads it complete;
(b) regression guard for Job 030: status, view and TUI say the refusal rather
    than `cause unknown`;
(c) the manager writes one line naming the Job, attempt, kind and message to
    its log stream (stderr, which a stack lands in `manager.log`) when the
    refusal is recorded, and later idle ticks do not repeat it;
(d) 08Z (owner rule 2026-12-21): a refusal that carries exits (the real
    line-ceiling refusal, `workspaces._line_ceiling`) has them printed, each
    command whole on its own line, in the manager's log and in status, the
    view and the TUI detail -- the same lines `command_errors.exit_lines` prints
    -- and, labelled, in `job status J`, `job decisions J` and the diagnostics.

The fixture module is imported as a module and every inherited test is nulled,
so only the cases below run here.
"""
import contextlib
import io
import json
import shlex
import unittest
from unittest import mock

from tests.tools import test_owner_phase_start as _owner

PHASE = 'job-a/implementation'
MESSAGE = 'fixture credential registry mode refusal'


class PreparationRefusalCause(_owner.OwnerPhaseStart):
    for _name in [n for n in dir(_owner.OwnerPhaseStart) if n.startswith('test')]:
        locals()[_name] = None
    del _name

    def refused(self):
        """Drive the live shape while capturing the manager's log stream."""
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
            failed, _writer, _line = self.prelaunch_refused_implementation()
        self.reconnect()
        from baton_v12.job_manager import status as projected
        document = json.loads(json.dumps(projected(self.job, self.ops, observed_at=_owner.fixtures.NOW)))
        job = next(one for one in document['jobs'] if one['job_id'] == self.JOB_ID)
        stage = next(one for one in job['stages'] if one['stage_id'] == PHASE)
        self.assertEqual(stage['attempt_id'], failed)
        self.assertEqual(stage['state'], 'exceptional')
        return failed, document, job, stage, stderr.getvalue()

    def test_a_attempt_diagnostics_cause_is_the_preparation_refusal(self):
        from tools import attempt_diagnostics
        from baton_v12.worker_manager import failure_cause
        failed, document, _job, _stage, _said = self.refused()
        row = next(one for one in attempt_diagnostics.rows_of(json.dumps(document).encode())
                   if one['stage']['stage_id']['value'] == PHASE)
        self.assertEqual(row['axes']['preparation_failure_recorded']['value'], True)
        cause = row['cause']
        self.assertIsNotNone(cause, json.dumps(row['completeness'], default=str))
        for name, value in (('component', 'preparation'), ('outcome', 'preparation-failed'),
                            ('kind', 'refusal'), ('category', 'policy'), ('code', 'denied'),
                            ('message', MESSAGE), ('cessation', 'unknown')):
            self.assertTrue(cause[name]['known'], name)
            self.assertEqual(cause[name]['value'], value, name)
            self.assertTrue(cause[name]['source'], name)
        self.assertEqual(cause['message']['source'], 'diagnostics.cause')
        self.assertEqual(row['completeness']['state'], 'complete', json.dumps(row['completeness'], default=str))
        self.assertFalse(row['completeness']['proves_cessation'])
        self.assertIsNone(row['unknown_why'])
        self.assertFalse(row['unrecognised'])
        # The composition itself: a known typed outcome, never `ceased` and never `unknown`.
        composed = failure_cause.attempt_failure_cause_of(self.control, failed)
        self.assertEqual(failure_cause.answer_of(composed), 'known-typed-outcome')
        self.assertEqual(sorted(composed['cause']), sorted(failure_cause.PREPARATION_CAUSE_MEMBERS))
        # ...and every fact names its owner in the producer's document.
        self.assertEqual(composed['cause']['message']['source'], 'attempts.attempt_preparation_failure_of.failure.message')
        self.assertEqual(composed['cause']['component']['source'], 'attempts.attempt_preparation_failure_of')

    def test_b_status_view_and_tui_reason_is_the_preparation_refusal(self):
        from tools import job_observation, job_viewer
        _failed, document, job, stage, _said = self.refused()
        reason = job_observation._reason(stage, stage['state'])
        self.assertNotIn('cause unknown', reason)
        self.assertIn('preparation refused before the runtime started (policy/denied): ' + MESSAGE, reason)
        view = job_observation.job_view(document, job)
        phase = next(one for one in view['phases'] if one.get('stage_id') == PHASE)
        self.assertNotIn('cause unknown', phase['reason'])
        self.assertIn('preparation refused before the runtime started', phase['reason'])
        snapshot = job_viewer.read_snapshot(json.dumps(document).encode(), received_at=1000.0)
        detail = '\n'.join(job_viewer.render_detail(snapshot, self.JOB_ID, now=1000.0))
        listing = '\n'.join(job_viewer.render_list(snapshot, now=1000.0))
        for text in (detail, listing):
            self.assertNotIn('cause unknown', text)
        self.assertIn('preparation refused before the runtime started', detail)

    def test_c_manager_logs_the_refusal_once_per_attempt(self):
        from baton_v12.job_manager import sweep
        failed, _document, _job, _stage, said = self.refused()
        lines = [one for one in said.splitlines() if one.startswith('preparation refused:')]
        self.assertEqual(len(lines), 1, said[:2000])
        for part in ('job=' + self.JOB_ID, 'stage=' + PHASE, 'attempt=' + failed, 'kind=refusal',
                     'reason=policy/denied', 'message=' + MESSAGE):
            self.assertIn(part, lines[0])
        # Later ticks over the ended attempt are idle for it: nothing is re-logged.
        later = io.StringIO()
        with contextlib.redirect_stderr(later), contextlib.redirect_stdout(io.StringIO()):
            for _ in range(3):
                sweep(self.job, self.ops, now=_owner.fixtures.NOW)
        self.assertNotIn('preparation refused:', later.getvalue())


class PreparationRefusalExits(_owner.OwnerPhaseStart):
    """08Z (d): the recorded refusal's exits reach every text that shows it."""
    for _name in [n for n in dir(_owner.OwnerPhaseStart) if n.startswith('test')]:
        locals()[_name] = None
    del _name

    def refused(self):
        """Work 030's live shape, the implementation's preparation refused by the real line-ceiling refusal."""
        from baton_v12.worker_manager import workspaces
        from tools import single_worker
        actual = single_worker.layout_delivery
        raised = []

        def refuse_implementation(given, group):
            if given.get('launch_role') == 'implementation':
                try:
                    workspaces._line_ceiling('fixture ceiling of 1 file', 'harness.py')
                except Exception as refusal:
                    raised.append(refusal)
                    raise
            return actual(given, group)
        stderr = io.StringIO()
        self.reconnect()
        with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(single_worker, 'layout_delivery', side_effect=refuse_implementation):
            self.drive(self.job, self.ops, 'implementation', 'exceptional')
        self.ops.close()
        self.reconnect()
        from baton_v12.job_manager import status as projected
        document = json.loads(json.dumps(projected(self.job, self.ops, observed_at=_owner.fixtures.NOW)))
        job = next(one for one in document['jobs'] if one['job_id'] == self.JOB_ID)
        stage = next(one for one in job['stages'] if one['stage_id'] == PHASE)
        self.assertEqual(stage['state'], 'exceptional')
        self.assertTrue(raised)
        return raised[0], document, job, stage, stderr.getvalue()

    def test_d_the_manager_log_status_view_and_tui_print_the_exits(self):
        from tools import command_errors, job_observation, job_viewer
        refusal, document, job, stage, said = self.refused()
        carried = refusal.exits
        self.assertEqual([one['label'] for one in carried], ['cancel', 'replace'])
        commands = [shlex.join(one['command']) for one in carried]
        # The manager's log: the refusal line, then exactly the lines the CLI renderer prints for it, in order.
        logged = said.splitlines()
        at = next(index for index, line in enumerate(logged) if line.startswith('preparation refused:'))
        printed = command_errors.exit_lines(refusal)
        self.assertEqual(logged[at + 1:at + 1 + len(printed)], printed)
        for command in commands:
            self.assertTrue(any(line.endswith(command) for line in printed), (command, printed))
        # Status carries them as data, and every view prints exactly these lines (`exits.lines`: each command whole
        # under its template warning), each ONCE (review r2): status and the TUI detail, `job status J`, `job decisions J`.
        from baton_v12 import exits
        from tools import attempt_diagnostics, job_status
        self.assertEqual(stage['recorded_exits'], carried)
        expected = exits.lines(carried)
        self.assertEqual(printed, expected)
        self.assertTrue(all(job_observation.template_label(one['fill']) in expected[2 * at + 1] for at, one in enumerate(carried)))
        view = job_observation.job_view(document, job)
        snapshot = job_viewer.read_snapshot(json.dumps(document).encode(), received_at=1000.0)
        detail = [line.strip() for line in job_viewer.render_detail(snapshot, self.JOB_ID, now=1000.0)]
        _word, reason = job_status.run_words(document, {self.JOB_ID})[self.JOB_ID]
        decided = job_observation.action_facts(job_observation.owed_actions(document, job))
        for name, lines in (('status', [fact for phase in view['phases'] for fact in phase['facts']]), ('detail', detail),
                            ('job decisions', decided)):
            for line in expected:
                self.assertEqual(lines.count(line), 1, (name, line, lines))
        for line in expected:
            self.assertEqual(reason.count('; ' + line), 1, (line, reason))
        # ... and the diagnostics export carries them.
        row = next(one for one in attempt_diagnostics.rows_of(json.dumps(document).encode())
                   if one['stage']['stage_id']['value'] == PHASE)
        self.assertEqual([one['command'] for one in row['exits']], commands)


class LoggedRefusalSecretBoundary(unittest.TestCase):
    """The logged line carries the record's message only past the secret boundary."""

    ATTEMPT = {'job_id': 'job-a', 'attempt_id': 'attempt-1'}

    def said(self, failure):
        from baton_v12.job_manager import manager
        stream = io.StringIO()
        with contextlib.redirect_stderr(stream):
            manager._log_preparation_refusal(PHASE, self.ATTEMPT, None if failure is None else {'failure': failure})
        return stream.getvalue()

    def test_a_live_secret_in_the_message_is_withheld(self):
        from baton_v12.contracts import remember_secret, forget_secret
        secret = 'canary-' + 's' * 32
        remember_secret(secret)
        try:
            said = self.said({'kind': 'refusal', 'category': 'policy', 'code': 'denied',
                              'message': 'token ' + secret + ' refused'})
        finally:
            forget_secret(secret)
        self.assertNotIn(secret, said)
        self.assertIn('message withheld by the secret boundary', said)
        self.assertEqual(len(said.splitlines()), 1)

    def test_a_recorded_exit_is_logged_whole_after_the_line_and_a_malformed_one_is_not(self):
        from baton_v12 import exits
        from tools import command_errors
        held = [exits.exit('cancel', ['baton-v12-stack', 'job', 'cancel', 'job-a', '--reason', 'x' * 3000], 'cancel it')]
        said = self.said({'kind': 'refusal', 'category': 'integrity', 'code': 'limit', 'message': 'over', 'exits': held})
        lines = said.splitlines()
        self.assertEqual(lines[1:], command_errors.exit_lines(exits.attach(type('Held', (), {})(), held)))
        self.assertTrue(lines[2].endswith(shlex.join(held[0]['command'])))  # never cut, whatever its length
        # Near miss: an exit whose command is not an argv is no remedy; only the refusal line is logged.
        said = self.said({'kind': 'refusal', 'category': 'integrity', 'code': 'limit', 'message': 'over',
                          'exits': [dict(held[0], command='job cancel')]})
        self.assertEqual(len(said.splitlines()), 1)
        from baton_v12 import command_line
        self.assertEqual(command_errors.MAX_DIAGNOSTIC, command_line.MAX_LINE)

    def test_a_multiline_message_stays_one_line_and_a_missing_record_logs_nothing(self):
        said = self.said({'kind': 'refusal', 'category': 'integrity', 'code': 'path',
                          'message': 'the input root\nis partial'})
        self.assertEqual(said.count('\n'), 1)
        self.assertIn('message=the input root is partial', said)
        self.assertEqual(self.said(None), '')
