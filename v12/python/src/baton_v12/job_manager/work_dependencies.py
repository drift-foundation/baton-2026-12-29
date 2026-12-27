"""Derived ordering observations and replayable removal/allocation fencing.

Authority and prerequisite evidence are read outside Job write transactions.
After nomination the graph only shrinks and successful DONE is final, so a
ready observation remains safe. Pending removals are serialized with allocation.
"""

from ..records import read_rows
from ..status_words import RECEIPT_UNAVAILABLE, job_named  # 04O: the one spelling
import json
import sqlite3
from dataclasses import asdict
from ..authority import Refusal
from uuid import uuid4
from ..contracts import ContractRefusal
from . import creation, successful_done, submission
from .store import job_signature

OBSERVE = 'work-dependencies.observe'
REQUEST = 'work-dependencies.remove-request'
REMOVE = 'work-dependencies.remove-intent'
IMPORT = 'work-dependencies.remove-import'


def _records(store, kind, job_id):
    return [value for row in read_rows(store._connection, 'operations', columns=('result',), equal=(('kind', kind), ('state', 'committed'),), order=('rowid',))
            for value in [json.loads(row[0])] if value['job_id'] == job_id]


def pending(store, job_id):
    completed = {one['request_id'] for one in _records(store, IMPORT, job_id)}
    return [one for one in _records(store, REMOVE, job_id) if one['request_id'] not in completed]


def _latest(store, kind, job_id, accept=lambda value: True):
    cursor = read_rows(store._connection, 'operations', columns=('result',), equal=(('kind', kind), ('state', 'committed'), ('result.job_id', job_id),), order=('-rowid',))
    try:
        for row in cursor:
            value = json.loads(row[0])
            if accept(value):
                return value
    finally:
        cursor.close()
    return None


def observation(store, job_id):
    return _latest(store, OBSERVE, job_id)


def _required(store, job_id, held):
    binding = creation.project_binding_of(store, job_id)
    return (binding is not None and 'prerequisites' in binding) or held is not None


def required(store, job_id):
    return _required(store, job_id, observation(store, job_id))


def gate(store, job_id):
    held = observation(store, job_id)
    if not _required(store, job_id, held):
        return None  # Explicit legacy binding: additions were never supported.
    mutating = pending(store, job_id)
    ready = bool(held and held['ready'] and not mutating)
    return dict(open=ready, state='removal pending' if mutating else 'prerequisites complete' if ready else 'prerequisites unobserved' if held is None else held['reason'],
                stage_id=job_id, observation=held)


def require_ready(store, job_id):
    # A second generic Job cannot borrow a nominated Work's identity. This
    # local check also protects callers holding a stale scheduler projection.
    from . import same_job_recovery
    continuation = same_job_recovery.review_nomination(store, job_id)
    if continuation is not None:
        require_ready(store, continuation['job_id'])
    from .job_control import run_lineage_in
    lineage = run_lineage_in(store._connection, job_id)
    works = {row['work_id'] for row in submission.stages_of(store, job_id)}
    # 0E7: a first Run the owner withdrew (0CW) owns nothing -- its binding stays in the journal; the Authority's
    # withdrawal receipt, read by `refresh`, names it in this Job's observation.
    withdrawn = set((observation(store, job_id) or {}).get('withdrawn') or ())
    for bound in _nominated_bindings(store, works):
        if bound['job_id'] not in lineage and bound != continuation and bound['job_id'] not in withdrawn:
            from . import job_words, mail_delivery
            from .job_archive import STEPS
            from .. import command_line
            selector = mail_delivery.selector(store)
            raise ContractRefusal('refused', 'precondition', 'captured Work belongs to another nominated Job', exits=[
                job_words.word_exit('Status', command_line.filled(STEPS['view'], job=bound['work_id'], instance=selector), 'read the Job and the Run that holds it'),
                job_words.word_exit('cancel', job_words.cancel_run(bound['work_id'], bound['job_id'], selector, reason='<reason>'),
                                    'cancel the Run that holds this Job; one not yet started is withdrawn')])
    held = gate(store, job_id)
    if held is not None and not held['open']:
        raise ContractRefusal('refused', 'precondition', held['state'])


def _nominated_bindings(store, works):
    """Every committed Job-store binding with prerequisites (a nominated Run) whose Work is in WORKS. A reader."""
    for row in store._connection.execute("SELECT result FROM operations WHERE kind=? AND state='committed'", (creation.PROJECT_BIND_KIND,)):
        bound = json.loads(row[0])
        if 'prerequisites' in bound and bound['work_id'] in works:
            yield bound


def _withdrawn(store, authority, works, job_id):
    """0E7: the other first Runs nominated on WORKS that the owner withdrew (0CW), by the Authority's own withdrawal
    receipt of that exact selection (`Authority.work_job_withdrawal`), sorted."""
    return sorted(bound['job_id'] for bound in _nominated_bindings(store, works)
                  if bound['job_id'] != job_id and (authority.work_job_withdrawal(bound['job_id']) or {}).get('selection') == bound)


def _evaluated(store, authority, work_id):
    graph = authority.prerequisites(work_id)
    details = []
    for edge in graph['edges']:
        if edge['removal']:
            continue
        runs = authority.job_runs(edge['requires'])
        job_id = runs['satisfying_job_id']
        reason, done = 'has no nominated Job', None
        if job_id is not None:
            done = successful_done.receipt_of(store, job_id)
            if done is None or done['receipt'] != runs['done_receipt']:
                done = None
                reason = RECEIPT_UNAVAILABLE
            else:
                reason = 'DONE'
        elif runs['selected_job_id'] is not None:
            job_id = runs['selected_job_id']
            selected = authority.work_selection(edge['requires'])
            bound = creation.project_binding_of(store, job_id)
            if runs['revision'] <= 1 and selected and selected['activation'] and bound == selected['selection'] and submission.stages_of(store, job_id) and all(row['work_id'] == edge['requires'] for row in submission.stages_of(store, job_id)):
                # A Job-store DONE not yet copied to Authority is not DONE here;
                # refresh copies it through its owner (`record_satisfying`).
                reason = AWAITING_AUTHORITY if successful_done.receipt_of(store, job_id) else 'not DONE'
            else:
                reason = ('not DONE' if bound and 'replacement' in bound
                          else _not_started(store, authority, edge['requires']) or 'Job association unavailable or admission incomplete')
        else:
            # 0B2 review r1: scheduled `--source-base ready` while a manager serves -- recorded, not yet nominated.
            reason = _not_started(store, authority, edge['requires']) or reason
        details.append(dict(edge_id=edge['edge_id'], work_id=edge['requires'], display_id=shown_id(authority, edge['requires']),
                            job_id=job_id, done=done, reason=reason,
                            # 04O review r2: the prerequisite's own Job status, read here whatever a view's filter shows.
                            status=authority.project_work(edge['requires']).get('status')))
    return graph, details


# A prerequisite DONE in the Job store whose satisfying record the manager's next pass copies to Authority (0B7):
# not DONE yet for readiness, but nothing more is owed by anyone (0DK).
AWAITING_AUTHORITY = 'DONE, awaiting its Authority record'


def evaluate(store, authority, work_id):
    from .projection import _observing_outside_a_boundary
    _observing_outside_a_boundary(store, "Work prerequisite evaluation")
    # 0B7 (owner 2026-12-25): DONE is Authority's satisfying record only (`successful_done.record_satisfying`'s copy),
    # read with the edges in ONE Authority snapshot -- the facts `prerequisites.add` decides on, so a Job is never
    # ready on a graph an addition has already grown. A Job-store receipt alone waits for its copy.
    # Authority's own read transaction (each nested reader joins it), as `record_satisfying` reaches its owner.
    graph, details = authority._core._store.read_snapshot(lambda: _evaluated(store, authority, work_id))
    blocked = [one for one in details if one['done'] is None]
    return dict(graph=graph, prerequisites=details, ready=not blocked,
                reason='; '.join(one['display_id'] + ': ' + one['reason'] for one in blocked) or 'prerequisites complete')


# 0B2 (owner 2026-12-25): a prerequisite whose own first Run is a pending `--source-base ready` request (nominated,
# not yet created) is not started yet -- never "admission incomplete", which stays for the truly unavailable case.
NOT_STARTED = 'not started yet (waits on its own prerequisites)'
NOT_STARTED_BASE = 'not started yet (waits to take its declared base)'
NOT_STARTED_PENDING = 'not started yet (its creation request is pending)'
_NOT_STARTED = (NOT_STARTED, NOT_STARTED_BASE, NOT_STARTED_PENDING)


def shown_id(authority, work_id):
    """0B2: how a Job is named to the team: its display id; one that has none says so (never the raw Work id as if
    it were its name)."""
    return job_named(authority.work_display_id(work_id), work_id)


def _not_started(store, authority, work_id):
    """0B2: why prerequisite WORK_ID, whose first Run is a pending creation request, has not started -- a `--source-base
    ready` one's own prerequisites (read the same way, never cyclic: the graph refuses cycles) or its base; any other
    one's pending request -- else None."""
    from . import creation_requests
    held = creation_requests.pending_for(store, work_id)
    if held is None:
        return None
    if 'source_base' not in held['request']:
        return NOT_STARTED_PENDING
    return NOT_STARTED_BASE if evaluate(store, authority, work_id)['ready'] else NOT_STARTED


def waits_on(evaluated):
    """0B2: THE phrase naming what a Job waits on, by display id: "waits on 00O", "waits on 00P not started yet
    (waits on its own prerequisites)", "waits on 00Q (has no nominated Job)", comma-separated."""
    def one(held):
        if held['reason'] == 'not DONE':
            return held['display_id']
        if held['reason'] in _NOT_STARTED:
            return held['display_id'] + ' ' + held['reason']
        return held['display_id'] + ' (' + held['reason'] + ')'
    return 'waits on ' + ', '.join(one(held) for held in evaluated['prerequisites'] if held['done'] is None)


# 0B2: how a `--source-base ready` Job's waiting is said -- composed here once; the hold (`ProjectAdmission.ready_source`)
# and the Job's row (`creation_requests.job_fact`) both use it.
MET = 'its prerequisites are met but '


def base_held(hold):
    """0B2: whether a `--source-base ready` hold is about its base (prerequisites met), whatever release wrote it
    (an older one began "Job 00B's prerequisites are met but")."""
    return MET[len('its '):] in str((hold or {}).get('message') or '')


def waiting_sentence(evaluated):
    """0B2: "waits on 00O; its first Run starts from the declared base when they are met"."""
    return waits_on(evaluated) + '; its first Run starts from the declared base when they are met'


def refresh(store, authority):
    from .projection import _observing_outside_a_boundary
    _observing_outside_a_boundary(store, "Work prerequisite refresh")
    # Resume only requests already authenticated and reserved by the owner.
    from ..authority.catalog import _Owner
    # 0B7: every Job-store DONE is copied to Authority BEFORE any Job is evaluated, so readiness (Authority's
    # record only) follows a DONE in the same pass; a cut between the two writes is redone here.
    jobs = submission.job_rows(store)
    for job in jobs:
        successful_done.record_satisfying(store, authority, job['job_id'])
    for job in jobs:
        for intent in pending(store, job['job_id']):
            try:
                remove(store, authority, _Owner(**intent['owner']), edge_id=intent['edge_id'], operation_id=intent['request_id'])
            except (OSError, ValueError, ContractRefusal, Refusal, sqlite3.Error):
                pass  # Durable intent still closes only this Job's gate.
        job_id = job['job_id']
        binding = creation.project_binding_of(store, job_id)
        try:
            from . import same_job_recovery
            continuation = same_job_recovery.review_nomination(store, job_id)
            if continuation is not None:
                binding = continuation
            if binding is not None and 'prerequisites' not in binding:
                continue  # A historical binding predates edges; additions after selection refuse.
            if binding is None:
                captured = [row['work_id'] for row in submission.stages_of(store, job_id) if authority.work_capture(row['work_id']) is not None]
                if not captured and observation(store, job_id) is None:
                    continue
                # A generic submission cannot masquerade as the captured Work's
                # elected first Job, including before that Work is nominated.
                value = dict(ready=not captured, reason='captured Work requires its elected nomination and dependency coverage' if captured else 'no captured Work prerequisites')
            else:
                selection = authority.work_selection(binding['work_id'])
                if 'replacement' in binding:
                    runs = authority.job_runs(binding['work_id'])
                    if runs['selected_job_id'] != job_id or runs['acting_job_id'] != job_id:
                        raise ValueError('replacement is not the selected acting Run')
                elif not selection or selection['selection'] != binding or not selection['activation']:
                    raise ValueError('dependent nomination unavailable')
                value = evaluate(store, authority, binding['work_id'])
            withdrawn = _withdrawn(store, authority, {row['work_id'] for row in submission.stages_of(store, job_id)}, job_id)
            if withdrawn:
                value['withdrawn'] = withdrawn
        except (OSError, ValueError, ContractRefusal, Refusal, sqlite3.Error) as exc:
            last = _latest(store, OBSERVE, job_id, lambda one: 'graph' in one)
            value = dict(ready=False, reason='prerequisite evidence unavailable: ' + str(exc), last_evidence=last)
        value.update(job_id=job_id)
        # Journal CHANGES only. An identical observation adds no evidence; its
        # `observed_at` is when these facts were first recorded. Admission
        # still refreshes and rechecks immediately before allocating.
        held = observation(store, job_id)
        if held is not None and {k: v for k, v in held.items() if k != 'observed_at'} == json.loads(json.dumps(value)):
            continue
        value.update(observed_at=store._now())
        operation = str(uuid4())
        store.transact(operation, OBSERVE, job_signature(OBSERVE, value), lambda connection: value)


def remove(store, authority, owner, *, edge_id, operation_id):
    """Persist intent, mutate Authority, import receipt. Each cut is replayable."""
    from .projection import _observing_outside_a_boundary
    _observing_outside_a_boundary(store, "Work prerequisite removal")
    from ..authority.catalog import _Owner, _uuid
    _uuid(operation_id)
    if type(owner) is not _Owner or owner.authority_uuid != authority.authority_uuid or authority.authority_uuid != store.authority_uuid:
        raise Refusal("prerequisite removal requires authenticated installed owner authority")
    edge = authority.prerequisite_edge(edge_id)
    from ..authority.identity import signature_of
    actor = {key: value for key, value in asdict(owner).items() if key != 'sources'}
    expected = signature_of('prerequisite.remove', dict(edge_id=edge_id, actor=actor))
    def collision():
        record = authority.operation_record(operation_id)
        return record is not None and (record['signature'] != expected or record['state'] != 'committed')
    if collision():
        prior = store.operation_record(operation_id + ':intent')
        if prior is not None and prior['state'] == 'committed' and prior['kind'] == REMOVE:
            intent = json.loads(prior['result'])
            if intent['edge_id'] == edge_id and {key: value for key, value in intent['owner'].items() if key != 'sources'} == actor:
                rejected = dict(intent, refused='Authority operation collision')
                store.transact(operation_id + ':import', IMPORT, job_signature(IMPORT, intent), lambda connection: rejected)
        raise Refusal('prerequisite removal request identity already carries another operation')
    request = dict(edge_id=edge_id, actor=actor)
    store.transact(operation_id + ':request', REQUEST, job_signature(REQUEST, request), lambda connection: request)
    selected = authority.work_selection(edge['work_id'])
    if selected is None:
        try:
            return authority.remove_prerequisite(owner, edge_id=edge_id, operation_id=operation_id)
        except Refusal:
            # A nomination may have won Authority's transaction. Only that
            # concrete change switches to the fenced path; other errors stand.
            selected = authority.work_selection(edge['work_id'])
            if selected is None:
                raise
    binding = selected['selection']
    job_id = binding['job_id']
    if edge['removal'] and not any(one['request_id'] == operation_id for one in pending(store, job_id)):
        return authority.remove_prerequisite(owner, edge_id=edge_id, operation_id=operation_id)
    # 0AK (review r2 1): a `--source-base ready` nomination waits UNACTIVATED for its prerequisites; with no admission
    # and no allocation yet it is fenced like an activated one (below), never told to resume first.
    from . import creation_requests
    scheduled = creation_requests.scheduled_for(store, edge['work_id'])
    waiting = scheduled is not None and scheduled['job_id'] == job_id
    if creation.project_binding_of(store, job_id) != binding or (selected['activation'] is None and not waiting):
        raise ContractRefusal('refused', 'precondition', 'resume the retained nomination before removing its prerequisite')
    value = dict(job_id=job_id, edge_id=edge_id, request_id=operation_id, selection=binding, owner=dict(actor, sources=[]))
    def reserve(connection):
        creation.require_nomination_admission(connection, job_id)
        if connection.execute('SELECT 1 FROM stage_allocations a JOIN stages s USING(stage_id) WHERE s.job_id=? LIMIT 1', (job_id,)).fetchone():
            raise ContractRefusal('refused', 'precondition', 'execution already admitted; prerequisite removal refused')
        return value
    store.transact(operation_id + ':intent', REMOVE, job_signature(REMOVE, value), reserve)
    from ..authority.prerequisites import WaitingRemoval
    fence = WaitingRemoval(binding, operation_id, edge_id)
    try:
        receipt = authority.remove_prerequisite(owner, edge_id=edge_id, operation_id=operation_id, selection=fence)
    except Refusal:
        if collision():
            # A definitive changed/retired operation cannot remove this edge.
            # Import that refusal to retire only this hold, never the graph.
            rejected = dict(value, refused='Authority operation collision')
            store.transact(operation_id + ':import', IMPORT, job_signature(IMPORT, value), lambda connection: rejected)
        raise
    result = dict(value, receipt=receipt, graph=authority.prerequisites(edge['work_id']))
    store.transact(operation_id + ':import', IMPORT, job_signature(IMPORT, value), lambda connection: result)
    return receipt
