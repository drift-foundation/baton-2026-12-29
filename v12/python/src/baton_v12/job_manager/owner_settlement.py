"""Durable owner settlement requests and exact attributable receipts."""

from ..records import read_rows
import json

from ..contracts import ContractRefusal, digest
from ..exits import attach, carried, exit as _exit, refusal as _refusal
from . import episodes, scheduler, submission
from .owner_phase_start import refuse, phase_matches
from .store import job_signature

KIND = 'owner.settle-attempt'
QUEUE = KIND + '.request'


def identity(operands):
    return KIND + ':' + digest(dict(job_id=operands['job_id'], operation=operands['operation_id']))[7:]


def replay(store, operands, actor, binding):
    operation = identity(operands)
    recorded = store.operation_record(operation)
    if recorded and recorded['kind'] == KIND and recorded['state'] == 'committed':
        # Runtime digest identifies the build that performed the original act.
        # Authenticate the caller and check every other installation operand.
        original = json.loads(recorded['result'])
        binding = dict(binding, runtime_digest=original['binding']['runtime_digest'])
    signature = job_signature(KIND, dict(operands=operands, actor=actor, binding=binding))
    return store.replay(operation, signature, kind=KIND)


def cessation_proofs(store):
    """Summarize only committed settlement receipts within the status read snapshot."""
    proofs = {}
    for result in _committed(store, KIND):
        if 'cleanup' not in result:
            # 02K: a settlement that finished a cleanup-only held ending
            # through its own conclude retained no custody of its own.
            continue
        cleanup = result['cleanup']
        allocation = result['allocation']
        token = cleanup['token']
        attempt = result['attempt_id']
        if (cleanup['attempt_id'] == allocation['assignment_id'] == attempt
                and cleanup['state'] == 'absent' and cleanup['cleanup'] == 'retained'
                and cleanup['runtime_id'] == token['container'] and allocation['allocation_state'] == 'released'
                and allocation['stage_id'] == result['stage_id'] and allocation['episode'] == result['episode']):
            proof = {key: result[key] for key in ('operation_id', 'job_id', 'work_id', 'stage_id', 'episode', 'attempt_id')}
            proofs[attempt] = dict(proof, runtime_id=cleanup['runtime_id'], worker_id=allocation['worker_id'],
                                   domain=token['domain'], generation=token['generation'])
    return proofs


def enqueue(store, instance, operands, actor):
    """0G8: journalled through the one served-request queue (`served_requests`), which retries a refused one."""
    from . import served_requests
    request = dict(request_id=identity(operands) + ':request', instance=str(instance), operands=operands, actor=actor)
    return served_requests.enqueue(store, KIND, request, answered=lambda held: request_answer(store, held))


def request_answer(store, request):
    from . import served_requests
    answer = served_requests.answer_of(store, request)
    if answer is not None and 'receipt_operation' in answer:
        found, receipt = store.replay(answer['receipt_operation'], answer['receipt_signature'], kind=KIND)
        if not found:
            refuse('queued settlement answer has no matching committed receipt; '
                   'retry the exact settle-attempt command for its recorded outcome')
        return {'receipt': receipt}
    return answer


def queued(store):
    """047: derived once per store change (`served_requests.queued`)."""
    from . import served_requests
    return served_requests.queued(store, KIND)


def answer_request(store, request, answer):
    # Job 00L, on the accepted Start receipt-reference fix: the committed
    # receipt is journalled under its own operation, so the acknowledgment
    # stores a bounded reference. Re-owning the whole receipt here pushed a
    # result at the configured document bounds over them -- a refusal while
    # recording the acknowledgment after the committed settlement.
    from . import served_requests
    if 'receipt' in answer:
        receipt = answer['receipt']
        given = {key: receipt[key] for key in ('operands', 'actor', 'binding')}
        answer = dict(receipt_operation=receipt['operation_id'],
                      receipt_signature=job_signature(KIND, given))
    return served_requests.answer(store, KIND, request, answer)


def select(store, operands, *, control=None, managed_integration=False, installed=None):
    matches = phase_matches(store, operands['job_id'], operands['phase'])
    if len(matches) != 1:
        refuse('settlement requires one unambiguous declared phase of the selected Job')
    row = matches[0]
    matches = [one for one in episodes.episodes_of(store, row['stage_id']) if one['attempt_id'] == operands['attempt_id']]
    if len(matches) != 1:
        refuse('settlement attempt does not belong to the selected Job and phase')
    stage = episodes.attempting(row, matches[0])
    allocation = scheduler.allocation_of(store, operands['attempt_id'])
    if allocation is None or any(allocation[key] != stage[key] for key in ('stage_id', 'episode')):
        refuse('settlement has no exact allocation')
    # 05L: the two direct-integration owner acts are selected over a
    # recovery-required allocation (a legacy `uncertain` integration row). They
    # are only SELECTED here; `settle` admits the ending and the release only
    # on what the runtime owner records (`_fenced`, `_recorded_ceased`).
    if allocation['allocation_state'] == 'recovery-required' and operands.get('ending') not in ('resolve-start', 'direct-integration') \
            and not _cancelled(store, stage):
        _refuse_recovery_required(operands, stage, managed_integration, installed, control)
    return stage, allocation


def _managed_integration(operations):
    """Whether this composition runs integration as a managed preparation (an ordinary worker runtime)."""
    given = getattr(getattr(operations, 'deployment', None), 'given', None)
    return type(given) is dict and given.get('integration_preparation') is True


def _argv(installed, words):
    """05L-D round 3: ONE BATON COMMAND AS DATA (an argv of exact words).

    `installed` is the installed command renderer of the caller that knows the
    selected instance (`command_errors.installed_line` with `--instance`: the
    owner commands and the serving manager pass it), and the argv is what its
    line splits back into. A caller that knows no instance passes none: the
    argv then starts with the bare command name and names no instance, and the
    command that selected the instance completes it before it is printed.
    """
    import shlex
    from ..worker_manager.integration_retirement import BATON
    if installed is None:
        return [BATON, *[str(word) for word in words]]
    return shlex.split(installed([shlex.quote(str(word)) for word in words]))


# Round 4 (C-d). WHAT WORKS FOR A MANAGED INTEGRATION HELD FOR RECOVERY depends on
# one recorded fact: whether its phase attempt names a runtime.
#
#   no runtime id  the preparation runs under its OWN attempt, which holds no
#                  phase allocation. The previewed settlement removal (02U)
#                  refuses the phase attempt ("an attempt with no runtime has
#                  nothing to remove"), and the preparation's own owner holds a
#                  start that identified no runtime for human inspection
#                  (`integration_worker.ManagedPreparation._failed_start`). The
#                  Job's cancellation is the command that works.
#   a runtime id   the apply runs under the phase attempt. The serving manager
#                  asks Docker about that runtime on every tick, and a running
#                  apply goes on. The previewed removal plans it and is then
#                  refused by the integration worker's own workspace adoption,
#                  and its capacity root stays open; a cancellation does not
#                  complete over an apply that died. So neither is advertised.
#
# NO SUPPORTED COMMAND RECOVERS EITHER ONE'S CAPACITY, and the refusal says so.
# The direct-integration commands refuse a managed deployment and are never named.
MANAGED_APPLY = ("no supported command recovers a managed integration while its apply names a runtime. With the manager serving, "
                 "its next tick asks Docker about that runtime and a running apply goes on; one that stopped without an answer "
                 "needs human inspection on the host, and its integration capacity stays held")
MANAGED_PREPARATION = ("no supported command recovers a managed integration whose phase attempt names no runtime: its preparation "
                       "runs under another attempt, which the phase's recorded reason in status names, and a preparation whose "
                       "start identified no runtime needs human inspection and cleanup on the host. The Job can be cancelled: "
                       "that ends the Job, and the serving manager then stops and removes its preparation and apply workers, "
                       "found through Docker by their attempt labels, and releases the integration capacity (06A); "
                       "the Job's status lists any worker still being cleaned up")


def _managed_recovery(stage, control, installed=None):
    """(what is true, the exits that work) for a MANAGED integration phase held for recovery.

    Every command names the instance through `installed`, or is completed by
    the command that selected it (`completed_exits`). The cancellation's
    reason is the owner's own, so that exit is a TEMPLATE: `fill` names it.
    """
    from ..worker_manager import attempts
    runtime = attempts.attempt_runtime_of(control, stage["attempt_id"])
    if runtime is not None and runtime["runtime_id"] is not None:
        # Round 5 (C-d): whoever names the instance puts it ahead of `--json`, where status reads it (`command_errors.selecting`).
        return MANAGED_APPLY, [_exit("status", _argv(installed, ["status", "--json"]), "read what the manager records for this Run now; it changes nothing")]
    return MANAGED_PREPARATION, [
        _exit("cancel", _argv(installed, ["job", "cancel", stage["work_id"], "--reason", "<why>"]),
              "end this Job, with your own reason", fill=["<why>"])]


def _refuse_recovery_required(operands, stage=None, managed_integration=False, installed=None, control=None):
    """Refuse a settlement over a recovery-required allocation, naming the recovery that works for THIS attempt."""
    if stage is not None and stage['kind'] == 'integration' and not managed_integration:
        # 05L-D: a DIRECT integration is never sent to the removal preview. Docker's
        # answer by the journalled name settles it, with no owner confirmation.
        # Round 3: the command is data (`exits`), never inside this sentence.
        raise _refusal('refused', 'precondition',
                       "settlement cannot discharge a recovery-required allocation: this integration attempt's runtime is "
                       "not settled yet. The serving manager's next tick settles it from Docker's answer for its start's "
                       "container name; settle it now, then retry this settlement",
                       [_exit("settle", _argv(installed, ["attempt", "resolve-start", "--attempt", operands['attempt_id']]),
                              "settle this integration start now, from Docker's answer")])
    if stage is not None and stage['kind'] == 'integration':
        # Round 4 (C-d): a MANAGED integration is told what works for what its phase attempt records.
        said, exits = _managed_recovery(stage, control, installed)
        raise _refusal('refused', 'precondition', "settlement cannot discharge a recovery-required allocation: " + said, exits)
    # 02U: every other stage kind keeps the sentence it had.
    refuse(f"settlement cannot discharge a recovery-required allocation (runtime state is "
           f"UNCERTAIN: check the host); with the manager "
           f"stopped, run `run settlement-preview {operands['job_id']} --attempt "
           f"{operands['attempt_id']}`, then `run settlement-remove {operands['job_id']}` with the previewed "
           f"--digest and a --reason, then retry this settlement")


def _fenced(control, attempt_id):
    """05L: the runtime owner journalled "nothing started" for this attempt's start."""
    from ..worker_manager import integration_retirement
    return integration_retirement._nothing_started(control, attempt_id)


def _recorded_ceased(control, stage):
    """05L: the runtime owner records this integration attempt's EXACT runtime stopped or absent.

    That recorded fact (Docker's answer by the start's journalled name) is what
    admits the integration ending over a quarantined allocation, and the
    ending's committed retirement is what releases it. `uncertain` itself, or a
    start with no id and no recorded "nothing started", is never admitted.
    """
    from ..worker_manager import attempts
    runtime = attempts.attempt_runtime_of(control, stage['attempt_id'])
    return (stage['kind'] == 'integration' and runtime is not None and runtime['runtime_id'] is not None
            and runtime['execution_runtime'] in ('quiescent', 'destroyed'))


def ordinary_exits(store, operands, *, label='settle'):
    """05R round 3 (G3), round 4 (G3a): the ORDINARY settlement of this
    attempt as one complete installed command, STRUCTURED like every exit
    (`[{label, command, text}]`, `command` the argv): `run settle-attempt R
    --phase P --attempt A --instance I --request-id K`, the Run first, as that
    command takes it, naming this store's instance; or, with `command` None,
    the plain statement that none can be printed. The request id is
    derived from the act, so a paste replays. 0E5: `label` names it among
    several (an execution resume's pending effects)."""
    from . import temp_space_ledger, worker_lock
    text = "settle this attempt with its ordinary settlement"
    selector = worker_lock.selector_of(store)
    if selector is None:
        return [_exit(label, None, text + '; ' + worker_lock.NO_SELECTOR)]
    words = ['run', 'settle-attempt', operands['job_id'], '--phase', operands['phase'], '--attempt', operands['attempt_id']]
    return [_exit(label, worker_lock.argv(selector, words, 'ordinary-settlement'), text)]


def repeat_this_request(refused):
    """0JJ (Drift 01D): REFUSED, whose remedy is the SAME request again (a refusal records no receipt, so it is
    performed anew). Its exit is the requesting command's own repeat of its verb, operands and request id
    (`tools.owner_settlement._retry_exit`), attached where the request is answered; none is built here."""
    refused.repeat_request = True
    return refused


def with_ordinary_exits(store, refused, operands):
    """0F6: REFUSED, carrying this attempt's ordinary settlement (`ordinary_exits`) when its owner below could give no
    command (a never-started room that could not be removed: its cleanup owed). The worker manager knows neither the
    Run nor the phase; every Job-store caller that does -- the owner's settle, the cancellation tick -- completes it
    here. A refusal that already carries exits keeps them."""
    if not carried(refused):
        attach(refused, ordinary_exits(store, operands))
    return refused


def ordinary_said(store, operands):
    """The same exit as one phrase of a refusal."""
    from . import temp_space_ledger, worker_lock
    command = temp_space_ledger.line_of(ordinary_exits(store, operands)[0])
    return 'run exactly: ' + command if command else worker_lock.NO_SELECTOR


def settle(store, control, operations, operands, actor, binding, *, installed=None):
    from ..worker_manager import attempts, review_cycles, tokens
    operation = identity(operands)
    given = dict(operands=operands, actor=actor, binding=binding)
    signature = job_signature(KIND, given)
    found, result = replay(store, operands, actor, binding)
    if found:
        _clear_settled_hold(store, result)
        return result
    stage, allocation = select(store, operands, control=control, managed_integration=_managed_integration(operations), installed=installed)
    if operands.get('ending') not in (None, 'direct-integration', 'resolve-start'):
        refuse('unknown owner ending')
    if operands.get('ending') and stage['kind'] != 'integration':
        refuse('direct integration ending requires an integration phase')
    if operands.get('ending') == 'resolve-start':
        # 05L-D: the integration start reconciler, run now at the owner's request. It is
        # the same reconciler the serving manager's tick runs, and nothing more.
        if getattr(operations, 'integrator', None) is None:
            raise _refusal('refused', 'precondition', 'this deployment composes no integrator, so it has no integration start to '
                           'settle, and no supported command settles one here',
                           [_exit("status", _argv(installed, ["status"]), "list this instance's Runs")])
        # Round 2 (C-c): through the composition, which commits a pending Job
        # cancellation first and reports only what this call did.
        resolved = (getattr(operations, 'resolve_start', None) or operations.integrator.resolve_start)(stage)
        result = dict(given, operation_id=operation, job_id=stage['job_id'], work_id=stage['work_id'],
                      stage_id=stage['stage_id'], episode=stage['episode'], attempt_id=stage['attempt_id'],
                      start_resolution=resolved, recorded_at=store._now())
        return store.transact(operation, KIND, signature, lambda _: result)
    if operands.get('accept_attribution') is not None:
        return _accept_unconfirmed(store, control, operations, stage, given, operation, signature)
    cleanup = _cancelled(store, stage) and getattr(operations, 'clean_up_cancelled', None) is not None
    if (unadmitted(control, stage['attempt_id']) and not (cleanup and _preparation_began(store, stage['attempt_id']) is not None)) \
            or store.operation_record(operation + UNADMITTED_INTENT_KEY) is not None:
        # 0H4 (review r2 2, 3): a reservation whose admission never happened holds nothing at its runtime owner (one
        # whose preparation began is refused there, naming what works). J15D review r1 8 / r2 8: ONLY a CANCELLED
        # managed integration's root whose preparation began goes on to its cancellation cleanup below.
        return _release_unadmitted(store, control, stage, given, operation, signature)
    # 0H4 (review r1 10): the integration OPERATION is excluded (`scheduler.integration_operation`), never a team's
    # producer keyed `integration`.
    if not scheduler.integration_operation(store, stage) and (never_started(control, stage['attempt_id']) or resuming(store, operands)):
        # 0E5 (no dead ends): an attempt whose runtime positively never started (its preparation failed, or nothing
        # was prepared) has no stopped execution to settle; its pre-launch custody settles through its owners,
        # in an open Run or a cancelled one (whose cleanup then has nothing of it left).
        return _settle_never_started(store, control, operations, stage, given, operation, signature)
    if cleanup and (
            operands.get('ending') is None or _managed_root(store, stage) is not None):
        # 06A (H3/H4): A CANCELLED RUN'S ATTEMPT is settled by running its cleanup
        # again (`run settle-attempt`), and a managed apply held for inspection is
        # ended by the owner's `attempt end-integration`; then the final check. An attempt
        # whose custody another owner settles (03U held-unable) goes on to that settlement.
        cleaned = _cancelled_cleanup(store, control, operations, stage, given, operation, signature,
                                     release_held=operands.get('ending') == 'direct-integration')
        if cleaned is not None:
            return cleaned
    if (allocation['allocation_state'] == 'recovery-required' and not _fenced(control, stage['attempt_id'])
            and not _recorded_ceased(control, stage)):
        # Selected for the direct ending, and nothing records the runtime settled.
        _refuse_recovery_required(operands, stage, _managed_integration(operations), installed, control)
    if stage['kind'] == 'integration' and getattr(operations, 'integrator', None) is not None:
        ended = operations.integrator.end_direct(stage)
        if ended is not None:
            runtime = attempts.attempt_runtime_of(control, stage['attempt_id'])
            if runtime['cleanup'] != 'retained' or runtime['execution_runtime'] not in ('destroyed', 'not-started'):
                refuse('direct integration ending has not committed retirement')
            allocation = _released_for_ending(store, control, stage['attempt_id'], runtime, operands, installed)
            result = dict(given, operation_id=operation, job_id=stage['job_id'], work_id=stage['work_id'],
                          stage_id=stage['stage_id'], episode=stage['episode'], attempt_id=stage['attempt_id'],
                          integration_ending=ended, allocation=allocation, recorded_at=store._now())
            return store.transact(operation, KIND, signature, lambda _: result)
    if operands.get('ending'):
        # 05R: THE SAME OWNER COMMAND ENDS A MANAGED APPLY THE MANAGER STOPPED
        # OVER ITS TEMP SPACE (`attempt end-integration`, the exit its refusal
        # and its status line name): it holds no direct grant, so it is
        # settled below as the stopped attempt it is, and its failure
        # settlement releases its lease and its capacity.
        stopped_apply = getattr(getattr(operations, 'integrator', None), 'stopped_apply', None)
        if stopped_apply is None or not stopped_apply(stage):
            # Round 3 (G3): the other command is printed whole, naming this
            # store's instance, or the refusal says that none can be printed.
            # Round 4 (G3a): and it travels as the refusal's `exits`, as argv.
            raise attach(ContractRefusal('refused', 'precondition', 'this attempt has no direct integration grant; for its ordinary settlement ' + ordinary_said(store, operands)),
                         ordinary_exits(store, operands))
    # I141: A RETRY OF AN INTERRUPTED SETTLEMENT (its capacity hold recorded, its assignment ending not
    # yet confirmed) finishes that settlement below, the path it was on; it is never answered as finished here.
    finished = None if scheduler.settlement_pending(store, stage['attempt_id']) else _finish_cleanup_hold(store, control, operations, stage)
    if finished is not None:
        result = dict(given, operation_id=operation, job_id=stage['job_id'], work_id=stage['work_id'],
                      stage_id=stage['stage_id'], episode=stage['episode'], attempt_id=stage['attempt_id'],
                      ending=finished, recorded_at=store._now())
        return store.transact(operation, KIND, signature, lambda _: result)
    intent = dict(given, stage=stage, allocation=allocation)
    store.transact(operation + ':intent', KIND + '.intent', job_signature(KIND + '.intent', given), lambda _: intent)
    scheduler.hold_settlement(store, stage['attempt_id'])
    cleanup = operations.settle_ended_attempt(stage=stage, retire_stopped=True)
    runtime = attempts.attempt_runtime_of(control, stage['attempt_id'])
    token = tokens.token_of(control, cleanup['token']['domain'], cleanup['token']['generation'])
    if (runtime['execution_runtime'] != 'destroyed' or runtime['cleanup'] != 'retained'
            or not token['returned'] or token['execution'] != stage['attempt_id']
            or token['container'] != runtime['runtime_id']):
        refuse('settlement requires committed custody and exact returned token before capacity release')
    current = scheduler.allocation_of(store, stage['attempt_id'])
    if current['allocation_state'] == 'recovery-required':
        _refuse_recovery_required(operands)
    review_cycles.end_retained_review(control, attempt_id=stage['attempt_id'])
    assignment = runtime['assignment']
    expected = attempts.assignment_of(control, stage['attempt_id'])
    if (expected is None or assignment['work_ref'] != {'authority_uuid': expected['authority_uuid'], 'work_id': stage['work_id']}
            or expected['work_id'] != stage['work_id'] or assignment['participant'] != expected['participant']
            or assignment['generation'] != expected['generation']):
        refuse('settled runtime and admitted assignment disagree')
    authority_ending = operations.release_settled_assignment(current['worker_id'], assignment, operation + ':authority-release')
    scheduler.confirm_settlement(store, stage['attempt_id'], assignment, authority_ending)
    # 05R: a managed apply the manager stopped over its temp space holds a
    # live target lease and an open capacity root that no report will ever
    # settle. Its failure settlement (cessation and no publication proved,
    # lease and capacity released) is this settlement's own step; it
    # releases the allocation itself, under its own reason.
    settle_failed = getattr(getattr(operations, 'integrator', None), 'settle_failed_apply', None) if stage['kind'] == 'integration' else None
    failed = None if settle_failed is None else settle_failed(stage)
    if failed is None:
        scheduler.release_settled(store, stage['attempt_id'], 'cleanup-retained')
    _clear_settled_hold(store, stage)
    result = dict(given, operation_id=operation, job_id=stage['job_id'], work_id=stage['work_id'],
                  stage_id=stage['stage_id'], episode=stage['episode'], attempt_id=stage['attempt_id'],
                  cleanup=cleanup, authority_ending=authority_ending, allocation=scheduler.allocation_of(store, stage['attempt_id']), recorded_at=store._now())
    if failed is not None:
        result['integration_failure'] = failed
    return store.transact(operation, KIND, signature, lambda _: result)



def never_started(control, attempt_id):
    """0E5: whether the runtime owner positively records that this attempt's runtime never started, so only its
    pre-launch custody is left: nothing attached, live or uncertain and no preparation under way
    (`admission_drain._started_nothing`), and either no runtime record and no completed host preparation (a launch
    that died before preparing), or no runtime id, not-started (or fenced before start), cleanup pending and no start
    journalled (prepared or not: Job 0EI slice 3). 0EB (Drift 034): or its runtime owner records it ended with
    nothing started (`attempts.ended_without_start`: no runtime, no committed start, terminal cleanup --
    the worker's never-started settlement, or a cleanup of an installed runtime from before this change that journalled
    none), whatever its allocation's settlement still owes (an earlier refused settle-attempt's hold)."""
    from ..worker_manager import attempts, workspaces
    from .admission_drain import _started_nothing
    if control is None or not _started_nothing(control, attempt_id):
        return False
    runtime = attempts.attempt_runtime_of(control, attempt_id)
    unprepared = workspaces.preparation_completed(control, attempt_id) is None
    if runtime is None:
        return unprepared
    # Job 0EI slice 3: a completed preparation does not make it started -- nothing ran over its roots; one with no
    # never-start proof is fenced at the Authority before its settlement (`_settle_never_started`), after which no
    # start can commit.
    return ((runtime['runtime_id'] is None and runtime['cleanup'] == 'pending'
             and runtime['execution_runtime'] in ('not-started', 'cancel-requested')
             and control.operation_record(attempts._start_operation_id(attempts._require_attempt(control, attempt_id))) is None)
            or attempts.ended_without_start(control, attempt_id)
            # 0F6: or its never-started settlement committed and its room removal is still owed (cleanup pending).
            or (runtime['execution_runtime'] == 'destroyed' and attempts.ended_before_start(control, attempt_id)))


def records_only(control, attempt_id):
    """0E5 DEPLOY RULE (owner 2026-12-26, DESIGN): THE ONE classifier of what a deploy or upgrade carries. An attempt
    that holds only records -- it never started (`never_started`), so it has no container and no host custody --
    moves with the store, and the new runtime settles it at its first start through this module's never-started
    settlement. A completed host preparation is records too (Job 0EI slice 3, rule B: its workspace is a part of the
    instance tree, named by the attempt, and nothing compares a host fact of it). Anything else (a live or uncertain
    runtime, host custody) is host state the move could lose or duplicate: the deploy refuses it. Round 6: and its
    runtime owner holds its pre-launch custody (a runtime record, or the claimed offer its fence ends) -- a bare
    reservation, or a phase the control store does not know, is not carried, since no first start could settle it."""
    from ..worker_manager import attempts, offers
    return (never_started(control, attempt_id)
            and (attempts.attempt_runtime_of(control, attempt_id) is not None
                 or len(offers.claimed_offers_for(control, attempt_id)) == 1))


def held_facts(control, attempt_id):
    """0EC (Drift 0E4: views never hide information): what an owner needs to classify a held attempt, from its runtime
    owner's records -- its runtime id, execution and cleanup (`attempts.attempt_runtime_of`; all None with no runtime
    record), whether a host preparation completed (`workspaces.preparation_completed`), the workspace identity its row
    records (an earlier build's device:inode pin, `tokens.workspace_identity_of`; None when the attempt is named by its
    id alone) and what THE deploy classifier says of it (`records_only`)."""
    from ..worker_manager import attempts, tokens, workspaces
    runtime = attempts.attempt_runtime_of(control, attempt_id) or {}
    pinned = tokens.workspace_identity_of(control, attempt_id)
    return dict(runtime_record=bool(runtime), runtime_id=runtime.get('runtime_id'), execution=runtime.get('execution_runtime'),
                cleanup=runtime.get('cleanup'), preparation_recorded=workspaces.preparation_completed(control, attempt_id) is not None,
                workspace_identity=None if pinned in (None, attempt_id) else pinned, records_only=records_only(control, attempt_id))


# 0H4: how `unstarted_holds` classifies a live allocation of an attempt that never started.
RELEASE, UNADMITTED, INTEGRATION, OFFERED = 'release', 'unadmitted', 'integration', 'offered'
# 0H4 (review r2 2, 3): the holds `instance release-unstarted` releases.
RELEASED = (RELEASE, UNADMITTED)
# 0H4: what is said of each hold `instance release-unstarted` cannot release (`unstarted_holds`).
HOLD_SAID = {
    INTEGRATION: ("an integration operation's never-started attempt is settled by its own owner, never by the "
                  "never-started settlement; its ordinary settlement (the command below) says what works for it"),
    OFFERED: ("its offer was admitted and never claimed: no fence ends an unclaimed offer; the serving manager settles "
              "it once its settle-by instant passes, which releases the "
              "allocation with the phase queued; then run release-unstarted again"),
}


def unstarted_holds(store, control):
    """0H4 (Drift 2026-12-27; reviews r1 2, 3, 9, 10, r2 2, 3): each attempt that still holds a live worker allocation
    and never started (`never_started`), {job_id, stage_id, phase, attempt_id, hold}, `hold` saying what releases it:
    RELEASE -- its runtime owner holds its pre-launch custody (`records_only`) and it is no integration operation
    (`scheduler.integration_operation`): settled by `_settle_never_started` (fenced at the Authority, so no start can
    commit after; its phase queued again by `requeue_unstarted`); UNADMITTED -- a bare reservation the runtime owner
    holds nothing of (no offer in any state, no runtime record: its admission was deferred), an integration
    operation's included: released by `_release_unadmitted`; INTEGRATION -- a records-only integration operation,
    which its own owner settles; OFFERED -- an offer never claimed, which the serving manager settles at its deadline.
    RELEASE and UNADMITTED are `RELEASED`. Read outside a transaction."""
    from ..worker_manager import offers
    from .admission_drain import attempt_stage
    found = []
    for row in scheduler.allocation_rows(store):
        attempt = row["assignment_id"]
        if row["allocation_state"] == "released" or not never_started(control, attempt):
            continue
        stage = attempt_stage(store, attempt)
        if stage is None:
            continue
        if records_only(control, attempt):
            hold = INTEGRATION if scheduler.integration_operation(store, stage) else RELEASE
        else:
            hold = OFFERED if offers.offers_for(control, attempt) else UNADMITTED
        found.append(dict(job_id=stage["job_id"], stage_id=stage["stage_id"], phase=stage["kind"], attempt_id=attempt, hold=hold))
    return found


def unstarted_attempts(store, control):
    """[{job_id, stage_id, phase, attempt_id}] of each attempt that still holds a worker allocation and holds only
    records (`records_only`, THE classifier; `unstarted_holds` RELEASE or INTEGRATION): a deploy carries each
    (`tools.runtime_upgrade.records_only_attempts`)."""
    return [{key: one[key] for key in ("job_id", "stage_id", "phase", "attempt_id")}
            for one in unstarted_holds(store, control) if one["hold"] in (RELEASE, INTEGRATION)]


# 0H4: what `instance release-unstarted` does, as its exit says it.
RELEASE_UNSTARTED = ("release every attempt reserved but never started (each is fenced so it can no longer start, its "
                     "allocation is released and its phase stays queued for a new attempt); the stop then waits only "
                     "for what runs")


def release_exits(store):
    """0H4: THE `instance release-unstarted` exit on this store's instance (`worker_lock.argv`), its request id
    derived from the open stop epoch so a re-print replays; or, with no selector, the plain statement that none can be
    printed."""
    from . import admission_drain, worker_lock
    selector = worker_lock.selector_of(store)
    if selector is None:
        return [_exit('Release unstarted', None, RELEASE_UNSTARTED + '; ' + worker_lock.NO_SELECTOR)]
    opened = admission_drain.execution_state(store)['open']
    return [_exit('Release unstarted', worker_lock.argv(selector, ['instance', 'release-unstarted'], opened and opened['epoch']),
                  RELEASE_UNSTARTED)]


# 0EB: what is said of an attempt with a runtime whose host preparation never completed: host state, and no supported
# command settles it yet (the stopped settlement requires a completed preparation).
NO_SETTLEMENT_YET = ("no supported command settles this attempt yet: it has a runtime but its host preparation never "
                     "completed, and the stopped settlement requires a completed one (Job 0EA)")


def runtime_unprepared(control, attempt_id):
    """0EB: whether ATTEMPT_ID has a runtime attached while no host preparation of it completed (`NO_SETTLEMENT_YET`)."""
    from ..worker_manager import attempts, workspaces
    runtime = attempts.attempt_runtime_of(control, attempt_id)
    return runtime is not None and runtime['runtime_id'] is not None and workspaces.preparation_completed(control, attempt_id) is None


# 0E5: the reason an owner's settlement of a never-started attempt carries to the Authority's fence.
NEVER_STARTED = 'owner settle-attempt: this attempt never started'
# Review r5 C-d: the kind of the intent a never-started settlement commits before its first effect (`resuming`).
NEVER_STARTED_INTENT = KIND + '.never-started-intent'
# 0EB: its own key beside the request's identity, never the ordinary settlement's `:intent` -- a request an earlier
# runtime refused there (its intent committed) is then settled here under the same request id.
NEVER_STARTED_INTENT_KEY = ':never-started-intent'


def resuming(store, operands):
    """Review r5 C-d: whether THIS settlement request (its `identity`) committed a never-started settlement's intent
    and no receipt yet -- interrupted after some of its acts committed (its custody, its capacity) -- so the same
    request resumes it from what is committed (each act replays or is skipped as done), never refused because its
    attempt no longer looks never-started."""
    # 0EB: under its own key, or the `:intent` key an interrupted one of an installed runtime from before this change used.
    return any(record is not None and record['state'] == 'committed' and record['kind'] == NEVER_STARTED_INTENT
               for record in (store.operation_record(identity(operands) + key) for key in (NEVER_STARTED_INTENT_KEY, ':intent')))


def _settle_never_started(store, control, operations, stage, given, operation, signature):
    """0E5: settle a never-started attempt of an open Run, by the acts a cancelled Run's never-started attempt is
    settled by (`settle_prelaunch_custody`: its review attachment released, its assignment fenced at the Authority
    unless the Authority shows it ended, then the fenced never-started settlement, which returns a writer's line to
    the checkpoint it held, untouched), then its capacity. Nothing ran, so nothing of the Run's line is lost: a
    later Start continues from it."""
    from ..worker_manager import attempts
    from . import admission_drain
    settle, fence = getattr(operations, 'settle_prelaunch_custody', None), getattr(operations, 'fence_unstarted_attempt', None)
    if settle is None or fence is None:
        refuse('this deployment composes no never-started settlement for this attempt')
    store.transact(operation + NEVER_STARTED_INTENT_KEY, NEVER_STARTED_INTENT, job_signature(NEVER_STARTED_INTENT, given), lambda _: dict(given))
    if not attempts.ended_before_start(control, stage['attempt_id']) and not attempts.ended_without_start(control, stage['attempt_id']):
        # Nothing records why it never started (its launch died before preparing): the Authority fences its exact
        # assignment first, after which no start can commit -- the pre-attach fence is then its never-start proof.
        fence(stage, reason=NEVER_STARTED)
    try:
        ended = settle(stage, reason=NEVER_STARTED)
    except ContractRefusal as refused:
        raise with_ordinary_exits(store, refused, given['operands'])
    if scheduler.settlement_pending(store, stage['attempt_id']):
        # 0EB (Drift 034): a settlement hold an earlier refused settle-attempt recorded (the hold commits before the
        # settlement's first effect) is completed with its exact assignment's ending, as the ordinary settlement does.
        assignment = attempts.attempt_runtime_of(control, stage['attempt_id'])['assignment']
        worker = scheduler.allocation_of(store, stage['attempt_id'])['worker_id']
        scheduler.confirm_settlement(store, stage['attempt_id'], assignment,
                                     operations.release_settled_assignment(worker, assignment, operation + ':authority-release'))
    _release_unstarted_capacity(store, control, stage['attempt_id'])
    _clear_settled_hold(store, stage)
    result = dict(given, operation_id=operation, job_id=stage['job_id'], work_id=stage['work_id'],
                  stage_id=stage['stage_id'], episode=stage['episode'], attempt_id=stage['attempt_id'],
                  never_started=ended, allocation=scheduler.allocation_of(store, stage['attempt_id']), recorded_at=store._now())
    return store.transact(operation, KIND, signature, lambda _: result)


# 0H4: the release reason of a reservation whose admission never happened (`_release_unadmitted`), and its intent.
UNADMITTED_RELEASE = 'released-before-admission'
UNADMITTED_INTENT = KIND + '.unadmitted-intent'
UNADMITTED_INTENT_KEY = ':unadmitted-intent'


def unadmitted(control, attempt_id):
    """0H4: whether the runtime owner holds NOTHING of ATTEMPT_ID -- no offer in any state (its admission never
    issued one), nothing started or prepared (`never_started`) and no runtime record."""
    from ..worker_manager import attempts, offers
    return (control is not None and never_started(control, attempt_id) and attempts.attempt_runtime_of(control, attempt_id) is None
            and not offers.offers_for(control, attempt_id))


def _preparation_began(store, attempt_id):
    """0H4: the open managed-integration capacity root (`integration_capacity`) of ATTEMPT_ID's allocation when its
    preparation began -- a phase past planned, or a preparation intent -- else None."""
    from . import integration_capacity
    root = integration_capacity.root_of_allocation(store, attempt_id)
    if root is None or root['lifecycle'] != 'open':
        return None
    capacity = integration_capacity.integration_capacity_of(store, root['orchestration_id'])
    began = any(one['state'] != 'planned' for one in capacity['members']) or \
        integration_capacity.preparation_intent_of(store, root['orchestration_id']) is not None
    return root if began else None


def _release_unadmitted(store, control, stage, given, operation, signature):
    """0H4 (review r2 2, 3): release a reservation whose admission never happened (`unadmitted`), under an open stop
    epoch (whose fence refuses every new admission: `admission_drain.begin_effect`), and queue its phase again as a new
    attempt (`episodes.requeue_unstarted`). The caller holds instance ownership, or is the serving manager between its
    sweeps (`tools.owner_settlement._perform`), so no admission of it is in flight. A managed integration's capacity root
    (`integration_capacity`) is ended first when nothing of it began -- open, every phase still planned, no preparation
    intent: its child was held before its Work existed -- else this refuses naming what works for it. Each act replays,
    so the same request completes an interrupted release."""
    from . import admission_drain, integration_capacity
    if admission_drain.execution_state(store)['open'] is None:
        from . import worker_lock
        selector = worker_lock.selector_of(store)
        prepare = [admission_drain.prepare_stop_exit(None if selector is None else worker_lock.argv(
            selector, ['instance', 'prepare-stop', '--reason', '<reason>'], 'release-unadmitted', stage['attempt_id']),
            'Prepare stop')]
        raise _refusal('refused', 'precondition', 'this attempt was never admitted: it is released only under an open '
                       'stop epoch, whose fence holds every new admission (prepare a stop first)', prepare)
    store.transact(operation + UNADMITTED_INTENT_KEY, UNADMITTED_INTENT, job_signature(UNADMITTED_INTENT, given), lambda _: dict(given))
    attempt = stage['attempt_id']
    root = integration_capacity.root_of_allocation(store, attempt)
    if root is not None and root['lifecycle'] == 'open':
        if _preparation_began(store, attempt) is not None:
            said, exits = _managed_recovery(stage, control)
            raise _refusal('refused', 'precondition', 'this integration was never admitted, but its preparation began: ' + said, exits)
        integration_capacity.begin_integration_ending(store, orchestration_id=root['orchestration_id'], reason=UNADMITTED_RELEASE)
    if scheduler.allocation_of(store, attempt)['allocation_state'] != 'released':
        scheduler.release(store, attempt, UNADMITTED_RELEASE)
    live = episodes.live_of(store, stage['stage_id'])
    opened = None
    if live is not None and live['attempt_id'] == attempt:
        opened = episodes.requeue_unstarted(store, stage_id=stage['stage_id'], attempt_id=attempt,
                                            evidence={'released_before_admission': operation})['opened']
    result = dict(given, operation_id=operation, job_id=stage['job_id'], work_id=stage['work_id'], stage_id=stage['stage_id'],
                  episode=stage['episode'], attempt_id=attempt, unadmitted=dict(opened=opened),
                  allocation=scheduler.allocation_of(store, attempt), recorded_at=store._now())
    return store.transact(operation, KIND, signature, lambda _: result)


def unstarted_settlements(store):
    """0H7: the owner's committed never-started settlement receipts (`_settle_never_started`), keyed by attempt id;
    one journal decode per store change (047)."""
    from .projection_cache import journal_memo
    return journal_memo(store, "owner_settlement.unstarted_settlements", _unstarted_settlements)


def _unstarted_settlements(store):
    return {result['attempt_id']: result for result in _committed(store, KIND) if 'never_started' in result}


def unstarted_settling(store):
    """0H7 (review r1 8): the attempt ids whose never-started settlement the owner BEGAN -- its intent committed
    before the settlement's first effect (`_settle_never_started`; an earlier runtime's `:intent` key too) -- whether or
    not its receipt committed. Nothing prepares such an attempt: the same request completes it."""
    from .projection_cache import journal_memo
    return journal_memo(store, "owner_settlement.unstarted_settling", lambda one: frozenset(
        result['operands']['attempt_id'] for result in _committed(one, NEVER_STARTED_INTENT)) | frozenset(unstarted_settlements(one)))


def _committed(store, kind):
    """The committed results of this module's KIND records (receipts or intents). The primary-key prefix bounds this
    status read even on a large journal."""
    rows = read_rows(store._connection, 'operations', columns=('result',), equal=(('kind', kind), ('state', 'committed'),),
                     glob=(('operation_id', KIND + ':*'),))
    return [json.loads(row['result']) for row in rows]


# 0H7: what happens after a never-started attempt is settled (refusals; the status views say the same words).
from ..episode_endings import UNSTARTED_REQUEUE as REQUEUED  # noqa: E402


def _release_unstarted_capacity(store, control, attempt_id):
    """A settled never-started attempt's capacity: its allocation released (`FAILED_BEFORE_RUNTIME`) and its launch or
    dispatch call, if one was left in flight, ended -- it can no longer act (`admission_drain.failed_before_runtime`)."""
    from . import admission_drain
    if scheduler.allocation_of(store, attempt_id)['allocation_state'] != 'released':
        scheduler.release_settled(store, attempt_id, admission_drain.FAILED_BEFORE_RUNTIME)
    admission_drain.settle_failed_launches(store, control)


def requeue_unstarted(store, control, operations=None):
    """0H7 (Drift 2026-12-27): THE PHASE OF A SETTLED NEVER-STARTED ATTEMPT IS QUEUED AGAIN, at every manager pass,
    level-triggered on durable records, so a Run settled before this change recovers too. For each live episode of
    an open (not cancelled, not superseded) Run whose attempt holds the owner's never-started settlement
    (`unstarted_settlements`) and whose runtime owner records it ended with nothing started
    (`review_cycles.unstarted`), and with no owner Start pending (that Start opens the successor itself): every review
    attachment on its Work's lines held by an attempt proven
    never-started or abandoned is ended by its own owner (`review_cycles.end_released_reviews`) on the Run's own line
    (`owner_phase_start.selected_line`), then the episode
    ends `never-started-settled` and its successor opens in one act (`episodes.requeue_unstarted`). An attachment
    still held by an attempt that may run keeps the phase where it is; it is answered `held`, naming its holder.

    0IQ (Drift 039): so is every WRITER on that line held by an attempt proven never-started
    (`review_cycles.release_unstarted_writers`: one an earlier release granted to an attempt it had already settled).
    And a live attempt whose preparation was refused because such a writer held its line
    (`review_cycles.held_line_preparations`: the one recoverable preparation refusal) is never left FAILED: once the
    holder is released, its own pre-launch custody is settled by its worker (OPERATIONS' `settle_prelaunch_custody`, as
    a cancelled Run's is) and its capacity released, then its phase is queued again the same way.
    Answers one dict per attempt acted on: {stage_id, episode, attempt_id, outcome ('requeued'|'held'|'refused'), ...}."""
    from ..worker_manager import review_cycles
    if control is None:
        return []
    answers = [_requeued(store, control, attempt_id, receipt, {'settlement': receipt['operation_id']})
               for attempt_id, receipt in sorted(unstarted_settlements(store).items())]
    from .admission_drain import attempt_stage
    settle = getattr(operations, 'settle_prelaunch_custody', None)
    for attempt_id in review_cycles.held_line_preparations(control) if settle is not None else ():
        stage = attempt_stage(store, attempt_id)
        if stage is None or attempt_id in unstarted_settling(store):
            continue    # review r1: a settlement the owner began (its intent or receipt) is the owner's to complete

        def settled(stage, live, attempt_id=attempt_id):
            settle(episodes.attempting(stage, live), reason=PREPARATION_REQUEUED)
            _release_unstarted_capacity(store, control, attempt_id)
        answers.append(_requeued(store, control, attempt_id, stage,
                                 {'preparation_refused': review_cycles.no_writer('writing')}, settle=settled))
    return [one for one in answers if one is not None]


# 0IQ: the reason the requeue of a refused preparation carries to its attempt's pre-launch settlement.
PREPARATION_REQUEUED = 'manager requeue: this attempt never started; its preparation was refused over a released writer'


def _requeued(store, control, attempt_id, stage, evidence, settle=None):
    """THE one requeue of STAGE (`{stage_id, job_id, work_id}`) off its live never-started ATTEMPT_ID
    (`requeue_unstarted`), its holders released first and SETTLE (when given) settling the attempt itself; None when
    it is not that stage's live attempt or its Run is not open."""
    from ..worker_manager import review_cycles
    from . import cancellation, owner_phase_start
    from .run_replacement import fence_in
    live = episodes.live_of(store, stage['stage_id'])
    if live is None or live['attempt_id'] != attempt_id:
        return None
    if cancellation.fence_of(store, stage['job_id']) is not None or fence_in(store._connection, stage['job_id']) is not None:
        return None
    if owner_phase_start.pending(store, stage['job_id']):
        return None    # review r1: the owner's own pending Start opens the successor from the same episode (it replays)
    member = dict(stage_id=stage['stage_id'], episode=live['episode'], attempt_id=attempt_id, job_id=stage['job_id'])
    try:
        if not review_cycles.unstarted(control, attempt_id):
            return None
        line = owner_phase_start.selected_line(store, stage['job_id'], stage['work_id'])
        held = (review_cycles.end_released_reviews(control, authority_uuid=store.authority_uuid, work_id=stage['work_id'], line_id=line)
                + review_cycles.release_unstarted_writers(control, authority_uuid=store.authority_uuid, work_id=stage['work_id'], line_id=line))
        if held:
            return dict(member, outcome='held', holders=held)
        if settle is not None:
            settle(stage, live)
        opened = episodes.requeue_unstarted(store, stage_id=stage['stage_id'], attempt_id=attempt_id, evidence=evidence)
    except ContractRefusal as refusal:
        # Contained to its attempt: a closed Job (deadline, MANUAL, owner closure) keeps its phase where it is.
        return dict(member, outcome='refused', refusal=str(refusal))
    return dict(member, outcome='requeued', opened=opened['opened'])


def holder_said(store, holders):
    """0H7: the sentence and exits of a requeue HELD by review attachments (`requeue_unstarted`): each holder by its
    attempt, Run and phase, with the exit that settles it (`admission_drain.attempt_exits`)."""
    from . import admission_drain
    named, found = [], []
    for one in holders:
        stage = admission_drain.attempt_stage(store, one['attempt_id'])
        named.append(admission_drain.attempt_named(one['attempt_id'], stage))
        found += admission_drain.attempt_exits(store, one['attempt_id'], stage)
    # 0IQ: a line's writer (`review_cycles.active_writers`) holds it as an attachment does.
    held = ("the writer of its line" if 'writer_id' in holders[0] else
            "the review attachment on checkpoint " + holders[0]['checkpoint_id'])
    return ("this attempt never started; its phase is queued again once " + held
            + " ends: it is held by " + "; ".join(named)
            + ". Settle that attempt (the command below); then " + REQUEUED), found


def _cancelled(store, stage):
    from . import cancellation
    return cancellation.fence_of(store, stage['job_id']) is not None


def _managed_root(store, stage):
    from .integration_capacity import root_of_allocation
    return None if stage['kind'] != 'integration' else root_of_allocation(store, stage['attempt_id'])


def _cancelled_cleanup(store, control, operations, stage, given, operation, signature, *, release_held):
    """06A (H1+H2) for ONE attempt of a cancelled Run, at the owner's request.

    The same cleanup the serving manager runs every tick, whatever any record
    says, then the capacity reconciliation the tick runs, then the final check
    from current facts (`cancellation.leftovers`). Anything still held refuses
    with the supported command for each leftover, as data."""
    from . import cancellation, projection
    record = cancellation.fence_of(store, stage['job_id'])
    reason = cancellation.order_reason(store, stage['job_id'], record)
    job = submission.job_of(store, stage['job_id'])
    options = {'release_held': True} if release_held else {}
    try:
        settle = getattr(operations, 'settle_unstarted_attempt', None)
        if settle is not None and cancellation.unstarted_settlement_owed(
                {'runtime': attempts_of(control, stage['attempt_id'])}, cancellation.targets_of(store, stage['job_id'])):
            # 06A r5 (H2): an attempt fenced before it started is ended by the fence's own owner (Work 030).
            settle(stage)
        if _managed_root(store, stage) is not None:
            # 06A r5 (H3): A MANAGED APPLY WHOSE TARGET ALREADY CARRIES ITS PUBLICATION is
            # settled by its integration's own recovery, never undone: the same exchange the
            # serving manager's tick owes this attempt (`projection.owed_exchange`), run here
            # first, exactly as the tick runs it before its cleanup.
            for act, owed in projection.owed_exchange(projection.stage_states(store, operations)):
                if act == 'conclude' and owed['attempt_id'] == stage['attempt_id']:
                    operations.conclude(owed, job)
        answer = operations.clean_up_cancelled(stage, job, reason=reason, **options)
    except ContractRefusal as refusal:
        answer = {'state': 'pending', 'why': str(refusal)}
    if answer is not None and answer.get('deferred') is True:
        return None
    held = projection.stage_states(store, operations)
    scheduler.reconcile_allocations(store, held)
    entry = held.get(stage['stage_id']) or {}
    if scheduler.settlement_pending(store, stage['attempt_id']) or cancellation.cancelled_ended_review(
            entry.get('cancellation'), entry.get('ending'), (entry.get('observed') or {}).get('runtime'),
            scheduler.allocation_of(store, stage['attempt_id'])):
        # I141: THE CAPACITY BELONGS TO AN ORDINARY SETTLEMENT, which it goes on to (the rules
        # `reconcile_allocations` defers to): an interrupted one already holding it for its exact
        # assignment ending (whether or not the review's ending has settled since), or the one a
        # held-unable review whose custody is settled still owes.
        return None
    axes = attempts_of(control, stage['attempt_id'])
    _end_cancelled_assignment(store, operations, stage, axes, operation)
    if axes is not None and axes['execution_runtime'] == 'not-started':
        axes = None
    left = [one for one in cancellation.leftovers(
        store, stage['job_id'], [(stage, axes)], facts_of=projection.facts_reader(control),
        integration_of=projection.integration_reader(operations),
        assigned_of=projection.assignment_reader(operations)) if one['stage_id'] == stage['stage_id']]
    if left:
        holds = sorted({hold for one in left for hold in one['holds']})
        raise _refusal('refused', 'precondition',
                       f"the cancelled attempt {stage['attempt_id']} still holds {', '.join(holds)}"
                       + (f" ({answer['why']})" if answer and answer.get('why') else ''),
                       [_exit(one['label'], one['command'], one['text']) for item in left for one in item['exits']])
    if answer is not None and answer.get('state') == 'pending':
        # 0JJ (Drift 01D): never `done` while its cleanup is pending -- the fence's gate still holding the Run, or
        # Docker not answering after its custody was retained; the SAME request again (a refusal records no
        # receipt to replay) carries it once that is answered (the serving manager's next pass does, too).
        held = (f"its gate {answer['gate']} still holds the Run" if answer.get('gate') else "its cleanup is pending")
        raise repeat_this_request(ContractRefusal('refused', 'precondition', f"the cancelled attempt {stage['attempt_id']} "
                                                  f"is not cleaned up: {held}: {answer.get('why')}"))
    if answer is not None and answer.get('state') == 'released' and cancellation.cleaned_of(store, stage['attempt_id']) is None:
        cancellation.record_cleaned(store, job_id=stage['job_id'], attempt_id=stage['attempt_id'], state='released',
                                    acted=answer.get('acted') is True)
    result = dict(given, operation_id=operation, job_id=stage['job_id'], work_id=stage['work_id'],
                  stage_id=stage['stage_id'], episode=stage['episode'], attempt_id=stage['attempt_id'],
                  cancelled_cleanup='done', allocation=scheduler.allocation_of(store, stage['attempt_id']),
                  recorded_at=store._now())
    return store.transact(operation, KIND, signature, lambda _: result)


def _end_cancelled_assignment(store, operations, stage, axes, operation):
    """0GC/0GE (Drift 03A): A CANCELLED RUN'S ATTEMPT WHOSE CUSTODY IS RETAINED ENDS ITS EXACT AUTHORITY ASSIGNMENT.
    The assignment is otherwise ended only by the attempt's own ending (its checkpoint freeze or writer release), and
    an ending that died before that step -- then had its container removed -- can never run again; the live assignment
    then held the Run for ever (`scheduler.replacement_barrier`) while its cancellation reported complete. Only when
    the Authority still holds exactly this attempt's assignment, through the ordinary settlement's own release
    (`release_settled_assignment`, journalled under this settlement's operation); anything else is left as it is."""
    authority = getattr(operations, 'authority', None)
    release = getattr(operations, 'release_settled_assignment', None)
    if (authority is None or release is None or axes is None or axes.get('cleanup') not in ('complete', 'retained')
            or not axes.get('assignment') or authority.assignment_of(stage['work_id']) != axes['assignment']):
        return None
    allocation = scheduler.allocation_of(store, stage['attempt_id'])
    if allocation is None:
        return None
    return release(allocation['worker_id'], axes['assignment'], operation + ':authority-release')


def attempts_of(control, attempt_id):
    from ..worker_manager import attempts
    return attempts.attempt_runtime_of(control, attempt_id)


def _released_for_ending(store, control, attempt_id, runtime, operands, installed=None):
    """The allocation's ONE release for a committed direct-integration ending.

    05L: a scheduler sweep may already have released this capacity as
    `launch-failed-before-runtime`, from the runtime owner's recorded start
    failure. Both releases share one operation identity, so submitting
    `cleanup-retained` over it would collide. That existing release is
    validated and reused: it must be the released allocation of this attempt,
    and the runtime owner must record no runtime for it. Any other existing
    release goes to the scheduler, which replays an exact repeat and refuses a
    changed one.
    """
    current = scheduler.allocation_of(store, attempt_id)
    if (current is not None and current['allocation_state'] == 'released'
            and current['release_reason'] == 'launch-failed-before-runtime'):
        if runtime['runtime_id'] is not None:
            raise _refusal('refused', 'precondition', 'the allocation was released as launch-failed-before-runtime and the attempt '
                           'records runtime ' + str(runtime['runtime_id']) + '; the release and the runtime disagree, so nothing '
                           'is reused. No supported command resolves this; inspect the Run in status',
                           [_exit("status", _argv(installed, ["status"]), "list this instance's Runs")])
        return current
    if current is not None and current['allocation_state'] == 'recovery-required':
        # 05L: THE RELEASE GATE. `release_settled` refuses a recovery-required
        # allocation; the exceptions are the integration start recorded as
        # "nothing started" and the integration attempt whose exact runtime was
        # recorded absent, each with its retirement just committed.
        if not (_fenced(control, attempt_id) if runtime['runtime_id'] is None else runtime['execution_runtime'] == 'destroyed'):
            refuse(_recovery_required(operands, {'kind': 'integration'}))
        return scheduler.release(store, attempt_id, 'cleanup-retained')
    return scheduler.release_settled(store, attempt_id, 'cleanup-retained')


def _accept_unconfirmed(store, control, operations, stage, given, operation, signature):
    """Work 02P: the owner accepts a held result whose model use is unconfirmed.

    Never automatic and never for a provider failure. The acceptance is
    recorded beside the frozen assessment (which is unchanged); the ending's
    own `conclude` then proceeds exactly as for a matched result. If it cannot
    finish now, the manager's next tick retries it; no custody is settled here.
    """
    from ..contracts import ContractRefusal
    from ..worker_manager import model_attribution
    if given['operands']['accept_attribution'] != 'unconfirmed':
        refuse('attribution acceptance names an unknown choice')
    admitted, reason = acceptance_admissible(store, stage, hold_refusal=model_attribution.hold_refusal(control, stage['attempt_id']))
    if not admitted:
        refuse(reason)
    accepted = model_attribution.accept_unconfirmed(control, stage['attempt_id'], operation_id=operation, actor=given['actor'])
    try:
        answer = operations.conclude(stage, submission.job_of(store, stage['job_id']))
        concluded = {'outcome': answer.get('outcome')} if isinstance(answer, dict) else {'concluding': True}
    except ContractRefusal as refusal:
        concluded = {'concluding': True, 'pending': str(refusal)[:2000]}
    result = dict(given, operation_id=operation, job_id=stage['job_id'], work_id=stage['work_id'],
                  stage_id=stage['stage_id'], episode=stage['episode'], attempt_id=stage['attempt_id'],
                  attribution_acceptance=accepted, ending=concluded, recorded_at=store._now())
    return store.transact(operation, KIND, signature, lambda _: result)


def acceptance_admissible(store, stage, *, hold_refusal):
    """02P: THE ONE RULE for owner acceptance of unconfirmed attribution.

    Both the status offer (`model_attribution_acceptance: available`) and the
    `settle-attempt --accept-unconfirmed-attribution` refusal ask this, so the
    offer and the refusal cannot disagree. `hold_refusal` is the control-store
    half (`model_attribution.hold_refusal`): None when the frozen hold itself
    is acceptable. Answers (True, None) or (False, reason).
    """
    from . import cancellation, ending
    attempt = stage['attempt_id']
    if cancellation.fence_of(store, stage['job_id']) is not None:
        # The manager gates endings of a cancelled Job; this verb must not
        # bypass that by concluding directly.
        return False, 'attribution acceptance refused: the Job is cancelled'
    latest = (episodes.episodes_of(store, stage['stage_id']) or [None])[-1]
    if (latest is None or latest['attempt_id'] != attempt or latest['episode'] != stage['episode']
            or latest['ended_state'] is not None):
        return False, 'attribution acceptance requires the phase\'s current live attempt; this attempt was replaced'
    allocation = scheduler.allocation_of(store, attempt)
    if allocation is None or allocation['allocation_state'] != 'reserved':
        return False, 'attribution acceptance requires an unsettled allocation; this attempt is already released or settled'
    if (store.operation_record('allocation.settlement-hold:' + attempt) is not None
            or ending.settlement_of(store, stage['stage_id'], stage['episode']) is not None):
        return False, 'attribution acceptance refused: this attempt has a settlement intent or a settled ending'
    if hold_refusal is not None:
        return False, hold_refusal
    return True, None


def _clear_settled_hold(store, stage):
    """02K: no held reason survives an ending that has settled. Idempotent;
    asked on the first settlement and on every replay, so a crash between the
    ending's settlement and the reason's removal leaves nothing stale. A hold
    that settlement does not remove (anything but runtime cleanup) stays
    recorded and DECISION until the owner's explicit start-phase or
    cancel-job; a cleanup-only hold is finished by the next `conclude`."""
    from . import ending, manager
    registered = ending.ending_of(store, stage['stage_id'], stage['episode'])
    if registered is not None and registered['settlement'] is not None:
        manager._resolve(store, {'stage_id': stage['stage_id'], 'episode': stage['episode'], 'act': 'conclude'})


def _finish_cleanup_hold(store, control, operations, stage):
    """02K item 1: a held ending whose ONLY blocker is runtime cleanup.

    The verdict (or answer) is already recorded; what the owner's settlement
    removes is the cleanup. So the settlement first asks the ending's own
    `conclude` again -- the accepted cleanup, gate discharge and routing, with
    the reviewer's verdict intact -- and records that it finished. If the
    cleanup still cannot settle, nothing is answered here and the ordinary
    retained-custody settlement below proceeds; the hold stays recorded and
    DECISION. Any other hold is never finished, closed or relabelled here.
    """
    from . import ending, manager
    from ..contracts import ContractRefusal
    held = next((row for row in (held_rows(store, stage)) if row['code'].startswith('cleanup/')), None)
    if held is None:
        return None
    try:
        operations.conclude(stage, submission.job_of(store, stage['job_id']))
    except ContractRefusal as refusal:
        # The cleanup may have settled and a LATER step of the same ending be
        # waiting on the scheduler (a correction round opens only after the
        # reviewer's capacity is released); the manager's next ticks finish
        # it, so the owner's retained-custody settlement must not run over a
        # runtime the ending itself already cleaned up.
        from ..worker_manager import attempts
        runtime = attempts.attempt_runtime_of(control, stage['attempt_id'])
        # ONLY the scheduler wait: the ending's own cleanup committed and the
        # correction round waits for the reviewer's capacity, which the
        # ending's own release returns on the next ticks. `retained` is the
        # retention policy's positive cleanup (artifacts kept, runtime
        # absent), the value the ending's own `authorize_cleanup` commits.
        # Every other refusal falls through to the ordinary retained-custody
        # settlement, which releases custody, the assignment and capacity.
        if (runtime['execution_runtime'] == 'destroyed' and runtime['cleanup'] in ('retained', 'complete')
                and _scheduler_wait(store, stage)):
            return {'concluding': True, 'pending': str(refusal)[:2000]}
        return None
    registered = ending.ending_of(store, stage['stage_id'], stage['episode'])
    if registered is None or registered['settlement'] is None:
        return None
    manager._resolve(store, {'stage_id': stage['stage_id'], 'episode': stage['episode'], 'act': 'conclude'})
    return registered['settlement']['evidence']


def held_rows(store, stage):
    """02K: the recorded held-ending reasons of this exact attempt."""
    from . import manager, projection
    return [row for row in projection.deferral_of(store, stage['stage_id']) or []
            if row.get('act') == 'conclude' and row.get('episode') == stage['episode']
            and row.get('attempt_id') == stage['attempt_id'] and row.get('category') == manager.HELD_CATEGORY]


def _scheduler_wait(store, stage):
    """02K: the state of a correction round waiting for the reviewer's
    capacity -- decided on state, never on refusal wording: this attempt's
    allocation is still held and nothing blocks its automatic release, so the
    manager's next ticks release it and the ending finishes."""
    from . import episodes, integration_capacity
    allocation = scheduler.allocation_of(store, stage['attempt_id'])
    return (allocation is not None and allocation['allocation_state'] in episodes._HOLDING
            and integration_capacity.release_blocker(store, stage['attempt_id']) is None)
