"""Append-only title/objective revisions of a captured parked Job (Job 015).

Owner decision 2026-12-15 (DESIGN, "Parked Job nomination"): the capture
receipt stays revision 1 with its original bytes; each later revision is one
immutable row here, numbered from 2. Readers see the CURRENT revision through
`current`, which `capture.work_capture` applies, so status, TUI, viewer and
nomination all agree; `history` keeps every earlier text.

A revision refuses once the Job is terminal, and while its current Run has not
ended: that Run executes the revision bound when it was selected. 0B6 (owner
2026-12-25): once the Run has ended (cancelled, failed, refused), the Job is
revised and the next Run (`job replace-run`) executes the new revision; the
ended Run's records keep the revision it ran. The rule is every Job's, however
it was created: a Job created with its first Run (`job create --schedule`) has no
capture, so its text is that Run's and its revisions are recorded beside it in the
Job store (`work_views.record_revision`); this module decides them all.
"""
import json

from ..records import read_documents as read_rows
from .catalog import _name, _owner, _uuid
from .errors import Refusal
from .identity import check_work_id, signature_of

SCHEMA = 'baton.v12.work-objective-revision/1'
TABLE = 'work_objective_revision'
# Every command a refusal here names, with its operands (review 2026-12-15:
# tests/tools/test_job_capture_command.py parses each one under the installed
# router). `create` (the parked `job create`, tools/job_capture_command) is `job_words.create`, in `step`.
STEPS = dict(
    ruling=('run', 'thread', 'ruling', '{run}', '--instance', '{instance}', '--body', '<text>', '--request-id', '{request_id}'),
    # 08B: `job revise J`, the exit of a Job whose objective is past the bound a schedule holds.
    revise=('job', 'revise', '{job}', '--objective', '<text>', '--request-id', '{request_id}', '--instance', '{instance}'),
)


def words(name, **operands):
    """The exact words of one command-table entry (`STEPS`), filled by the one filler (`command_line.filled`)."""
    from .. import command_line
    return command_line.filled(STEPS[name], **operands)


def step(name, **operands):
    """One named command, in backticks for a refusal (082: the one renderer, `command_line.inline`); `close` is the
    archive owner's, and so is `status` (its `view`: one Job-status argv); `schedule` (080) is the one `job schedule J` argv (`templates.schedule_words`)."""
    from .. import command_line
    if name == 'schedule':
        from ..job_manager import templates
        return command_line.inline(templates.schedule_words(operands['job'], command_line.instance(operands.get('instance')),
                                                            run_id='<new-uuid>'))
    if name in ('close', 'status'):
        from .job_archive import step as archive_step
        return archive_step('view' if name == 'status' else name, **operands)
    if name == 'create':
        # 085: the one `job create` argv (`job_words.create`), with 082's selector and fresh request id.
        from ..job_manager import job_words
        return command_line.inline(job_words.create(command_line.instance(operands.get('instance')), title='<title>',
                                                    objective='<objective>', request=command_line.fresh_request_id()))
    return command_line.inline(words(name, **operands))


def stale_nomination(capture, current):
    """The refusal for a schedule request composed before a revision.

    The request (its Run id and retained request file) is bound to the text
    it was composed with, so an exact retry refuses forever: the exit is a
    NEW request on the current text.
    """
    job = (current or capture or {}).get('display_id') or (capture or {}).get('work_id') or 'J'
    then = (capture or {}).get('objective_revision')
    now = (current or {}).get('objective_revision')
    return ('Job ' + str(job) + ' was revised after this schedule request was composed (the request binds objective revision '
            + str(then) + ', the Job is at revision ' + str(now) + '), and this request id stays refused. Re-read it with '
            + step('status', job=job) + ', then retry ' + step('schedule', job=job)
            + ' with your other operands unchanged and a NEW request id (--run-id and --request-file)')


def revisions(core, work_id):
    """Revision receipts after the capture, oldest first; [] before any."""
    check_work_id(work_id)
    if read_rows(core._store._db, 'sqlite_master', columns=('name',), equal=(('type', 'table'), ('name', TABLE),)).fetchone() is None:
        return []
    return [json.loads(row['receipt']) for row in read_rows(core._store._db, TABLE, columns=('receipt',),
                                                             equal=(('work_id', work_id),), order=('revision',))]


def current(core, receipt, revision=None):
    """The capture receipt as of its latest revision, or (0B6) as of `revision`: the capture a schedule bound, so its
    exact replay is the request it was.

    An unrevised Job (and revision 1) returns the capture receipt itself, byte-identical, so
    every historical comparison and digest is unchanged.
    """
    if receipt is None:
        return None
    later = [one for one in revisions(core, receipt['work_id']) if revision is None or one['revision'] <= revision]
    if not later:
        return receipt
    last = later[-1]
    return dict(receipt, display_name=last['display_name'], objective=last['objective'],
                objective_revision=last['revision'])


def history(core, receipt):
    """Every revision the Job has had: revision 1 (capture) then each revision, oldest first.

    08B (owner 2026-12-20): the CURRENT revision carries its full `objective`; each earlier one
    carries `objective_sha256` and `objective_chars` instead, so a 32 KiB brief revised N times is
    not shown N times. The stored rows keep every text unchanged."""
    if receipt is None:
        return []
    from ..contracts import digest_of_bytes
    first = dict(revision=1, display_name=receipt['display_name'], objective=receipt['objective'],
                 operation_id=receipt['operation_id'], actor=receipt['actor'], at=receipt['at'])
    every = [first] + [dict(revision=row['revision'], display_name=row['display_name'], objective=row['objective'],
                            operation_id=row['operation_id'], actor=row['actor'], at=row['at'])
                       for row in revisions(core, receipt['work_id'])]
    for one in every[:-1]:
        text = one.pop('objective')
        one.update(objective_sha256=digest_of_bytes(text.encode('utf-8')), objective_chars=len(text))
    return every


def live_run(job, run, reason=None, instance=None, pending=None, cancelled=False):
    """0B6: THE refusal of a revision while Job `job`'s current Run `run` has not ended -- never a dead end: its exits
    (`job_words`, the one argv builders) cancel that Run, then revise the Job, then run the revision on a new Run.
    `pending`: the predecessor of a replacement Run `run` not admitted yet (nothing to cancel): its exits withdraw
    that replacement instead, then revise and replace the predecessor again. `cancelled` (0BF): Run `run` is already
    cancelled, so its first exit follows that cancellation (`job_words.ending_exit`) instead of cancelling again."""
    from .. import command_line
    from ..exits import attach
    from ..job_manager import job_words
    selector = command_line.instance(instance)
    if pending is not None:
        from ..job_manager.job_archive import STEPS
        said = ('Job ' + job + ': its replacement Run ' + run + ' of Run ' + pending + ' is not admitted yet, and a Job is '
                'revised only once its Run has ended: withdraw that replacement, then revise the Job and replace Run '
                + pending + ' again (the commands below, in order)')
        first = job_words.word_exit('withdraw', command_line.filled(STEPS['withdraw_replacement'], job=job, run=pending,
                                                                    instance=selector), 'withdraw the pending replacement first')
        run = pending
    else:
        said = ('Job ' + job + ': ' + (reason or 'its Run ' + run + ' has not ended')
                + ', and a Job is revised only once its Run has ended (cancelled, failed or refused): '
                + ('Run ' + run + ' is cancelled, so follow that cancellation until its cleanup is complete' if cancelled
                   else 'cancel Run ' + run)
                + ', then revise the Job and run the revision on a new Run (the commands below, in order)')
        first = job_words.ending_exit(job, run, selector, cancelled=cancelled)
    return attach(Refusal(said), [
        first,
        job_words.word_exit('revise', words('revise', job=job, instance=selector, request_id='<new-uuid>'),
                            'once that is complete, revise the Job'),
        job_words.word_exit('replace', job_words.replace_run(job, run, selector, request='<new-uuid>', reason='<reason>'),
                            'then run the revised objective on a new Run')])


def revise(core, owner, *, work, operation_id, display_name=None, objective=None, ended_run=None, scheduled=None):
    """One title/objective revision. `ended_run`: the trusted composition's proof (`tools.replace_run.require_ended`)
    that the Job's current Run has ended; `scheduled`: for a Job with no capture, its current text as the Job store
    holds it (`work_views.job_text`: title, objective, objective_revision). Both are current-state witnesses, never
    operands of the request. An uncaptured Job's receipt (`home` "job-store") is recorded by the caller in the Job
    store (`work_views.record_revision`); a captured Job's here."""
    from .capture import work_capture
    from .display import display_of, resolve
    actor = _owner(core, owner)
    _uuid(operation_id)
    if display_name is None and objective is None:
        raise Refusal('a revision names a new title (--title), a new objective (--objective) or both')
    if display_name is not None:
        _name(display_name)
    if objective is not None:
        from .capture import check_objective
        check_objective(objective, 'revised objective')
    work_id = resolve(core, work)
    operands = dict(work_id=work_id, display_name=display_name, objective=objective, actor=actor)
    at = core._now()

    def act():
        shown = display_of(core, work_id) or work_id
        captured = work_capture(core, work_id)
        if captured is None and (scheduled or {}).get('objective') is not None:
            captured = dict(display_name=scheduled['title'], objective=scheduled['objective'],
                            objective_revision=scheduled.get('objective_revision') or 1)
        if captured is None:
            raise Refusal('Job ' + shown + ' has no recorded objective to revise; '
                          'record the new text as a new Job with ' + step('create'))
        row = core._work(work_id)
        from . import job_archive
        archived = (job_archive.history(core, work_id) or [{}])[-1].get('archived')
        if row['status'] != 'open' or archived:
            raise Refusal('Job ' + shown + ' is ' + ('archived' if archived else 'closed') + '; a terminal Job keeps its text. '
                          'Record the new text as a new Job with ' + step('create'))
        from . import run_selection
        runs = run_selection.read(core, work_id)
        if runs['selected_job_id'] is not None:
            # 0B6 (owner 2026-12-25, superseding 2026-12-15 (a) "revise only while parked"): a Job whose current Run
            # has ended is revised, however it was created; a DONE Run's Job is redone as a successor Job; a live
            # Run is cancelled first.
            if runs['satisfying_job_id'] is not None:
                from .. import command_line
                from ..job_manager import job_words
                raise job_words.successor_refusal('Job ' + shown + ' was satisfied by Run ' + runs['satisfying_job_id']
                                                  + ', so its text is not revised', shown, command_line.instance())
            pending = runs['history'][-1] if runs['history'] and runs['history'][-1]['disposition'] == 'replacement-pending' else None
            if pending is not None:
                raise live_run(shown, runs['selected_job_id'], pending=pending['predecessor'])
            if ended_run is None or ended_run != runs['selected_job_id']:
                raise live_run(shown, runs['selected_job_id'])
        elif row['phase'] != 'parked':
            raise Refusal('Job ' + shown + ' is ' + row['phase'] + ' with no Run selected, and a Job is revised only while '
                          'parked or once its Run has ended; to change it, create a successor with ' + step('create')
                          + ' and close this Job with ' + step('close', job=shown))
        title = captured['display_name'] if display_name is None else display_name
        text = captured['objective'] if objective is None else objective
        if title == captured['display_name'] and text == captured['objective']:
            raise Refusal('Job ' + shown + ' revision ' + str(captured['objective_revision'])
                          + ' already has this title and objective; nothing to revise')
        revision = captured['objective_revision'] + 1
        receipt = dict(schema=SCHEMA, authority_uuid=core.authority_uuid, work_id=work_id,
                       display_id=display_of(core, work_id), revision=revision, previous_revision=revision - 1,
                       display_name=title, objective=text,
                       changed=[name for name, value in (('title', display_name), ('objective', objective)) if value is not None],
                       operation_id=operation_id, actor=actor, at=at)
        if work_capture(core, work_id) is None:
            receipt['home'] = 'job-store'
            return receipt
        core._store.run('INSERT INTO ' + TABLE + ' VALUES (?, ?, ?, ?)', work_id, revision, operation_id,
                        json.dumps(receipt, sort_keys=True))
        return receipt

    return core._store.replay(operation_id, signature_of('work-objective-revise', operands), act, at=at)
