"""Durable execution stop and worker closure controls.

Admission is owned by Authority. These independent controls serialize with
the scheduler in the Job journal. No control deletes storage or settles a
runtime. Unknown evidence never supplies a safety answer.
"""

from ..records import read_rows
from ..exits import exit as _exit
import json
import os
import threading
from contextlib import contextmanager

from ..authority.catalog import _Owner
from ..contracts import ContractRefusal
from ..contracts.errors import refuse as _refuse
from ..worker_manager import boundaries
from .. import instance_paths
from .store import job_signature

KIND = "instance.execution-control"
DRAIN_KIND = "instance.admission-control"
WORKER_KIND = "worker.assignment-control"
EFFECT_KIND = "instance.dispatch-intent"
END_KIND = "instance.dispatch-returned"


def _owner(store, owner):
    if type(owner) is not _Owner or owner.authority_uuid != store.authority_uuid:
        _refuse("control requires authenticated installed owner authority")
    return dict(participant=owner.participant, principal=owner.principal, uid=owner.uid, authority_uuid=owner.authority_uuid)


def _records(connection, kind):
    return [json.loads(row[0]) for row in read_rows(connection, 'operations', columns=('result',), equal=(('kind', kind), ('state', 'committed'),), order=('rowid',))]


def _this_instance(store, held, instance_id):
    """Whether the recorded epoch HELD is INSTANCE_ID's: one an earlier build wrote names the instance by its directory
    (rule B, DB-9 item 7; `instance_paths.is_instance`). HELD is not changed."""
    return held["instance_id"] == instance_id or (instance_id == store.authority_uuid and instance_paths.is_instance(
        held["instance_id"], instance_id, instance_paths.earlier_of(store)))


def execution_state(store):
    history = _records(store._connection, KIND)
    current = history[-1] if history else None
    return dict(open=current if current and current["action"] == "prepare-stop" else None, history=history)


# 0CT: the journal kinds under which an epoch control's request id records its epoch (its request, then its
# receipt under the bare id), so a replay without --epoch acts on its own epoch.
EPOCH_REQUESTS = {"lossless-stop": ("instance.lossless-stop-request:",), "resume-execution": ("instance.execution-resume-request:",),
                  "resume-admissions": ()}


def recorded_epoch(store, verb, operation_id):
    """0CT: the epoch request id `operation_id` of control `verb` already recorded (a replay), else None."""
    from .cost_tier import committed_result
    for operation in [prefix + operation_id for prefix in EPOCH_REQUESTS[verb]] + [operation_id]:
        result = committed_result(store, operation)
        if type(result) is dict and type(result.get("epoch")) is int:
            return result["epoch"]
    return None


def require_execution(store):
    held = execution_state(store)["open"]
    if held is not None:
        _refuse(f"execution held by stop epoch {held['epoch']}; explicit resume-execution required")


def drain_state(store):
    """Current admission-drain epoch and complete history, newest last."""
    history = _records(store._connection, DRAIN_KIND)
    current = history[-1] if history else None
    return dict(open=current if current and current["action"] == "drain" else None, history=history)


def drain_admissions(store, owner, *, operation_id, instance_id, reason):
    """Open the first-dispatch fence (owner ruling for 00W).

    Submission keeps assigning and storing Job IDs; the scheduler's committing
    reservation transaction holds the first dispatch of not-yet-underway Jobs
    while this epoch is open. Enforcement is transactional in this store, so
    no serving-manager notification or restart is needed.
    """
    actor = _owner(store, owner)
    boundaries.text(instance_id, "instance identity")
    boundaries.text(reason, "drain reason")
    if not reason.strip():
        _refuse("drain requires a nonblank reason")
    operands = dict(action="drain", instance_id=instance_id, actor=actor, reason=reason)
    def perform(connection):
        held = drain_state(store)
        if held["open"] is not None:
            _refuse(f"admission drain epoch {held['open']['epoch']} is already open")
        epoch = 1 + max((item["epoch"] for item in held["history"]), default=0)
        return dict(schema="baton.v12.admission-drain/1", operation_id=operation_id, epoch=epoch, at=store._now(), **operands)
    return store.transact(operation_id, DRAIN_KIND, job_signature(DRAIN_KIND, operands), perform)


def resume_admissions(store, owner, *, operation_id, instance_id, epoch):
    """Close exactly the named open drain epoch.

    The level-triggered sweep then dispatches each eligible queued Job once;
    this operation itself launches nothing.
    """
    actor = _owner(store, owner)
    boundaries.text(instance_id, "instance identity")
    if type(epoch) is not int or epoch < 1:
        _refuse("resume requires a positive drain epoch")
    operands = dict(action="resume", instance_id=instance_id, actor=actor, epoch=epoch)
    def perform(connection):
        held = drain_state(store)["open"]
        if held is None or held["epoch"] != epoch or not _this_instance(store, held, instance_id):
            recorded = "closed" if any(item["action"] == "drain" and item["epoch"] == epoch
                                       for item in drain_state(store)["history"]) else "unknown"
            _refuse(f"admission drain epoch {epoch} is {recorded}")
        return dict(schema="baton.v12.admission-resume/1", operation_id=operation_id, at=store._now(), **operands)
    return store.transact(operation_id, DRAIN_KIND, job_signature(DRAIN_KIND, operands), perform)


def job_underway(store, job_id):
    """Whether any stage of this Job ever committed a worker reservation."""
    return store._connection.execute(
        "SELECT 1 FROM stage_allocations JOIN stages USING (stage_id) WHERE stages.job_id=? LIMIT 1",
        (job_id,)).fetchone() is not None


def require_first_dispatch(store, job_id):
    """The drain gate, called inside the scheduler's reservation transaction.

    A held first dispatch is a retryable typed observation, never a terminal
    refusal: the identity is not consumed and the next sweep after resume
    reserves it exactly once.
    """
    opened = drain_state(store)["open"]
    if opened is None:
        return
    if job_underway(store, job_id):
        return
    raise ContractRefusal("refused", "precondition",
                          f"held-drain: first dispatch of queued Job {job_id} is held by admission "
                          f"drain epoch {opened['epoch']}; resume admissions to dispatch queued Jobs")


def request_stop(store, owner, *, operation_id, instance_id, reason):
    actor = _owner(store, owner)
    boundaries.text(instance_id, "instance identity")
    boundaries.text(reason, "stop reason")
    if not reason.strip():
        _refuse("stop requires a nonblank reason")
    operands = dict(operation_id=operation_id, instance_id=instance_id, reason=reason, actor=actor)
    kind = "instance.stop-request"
    found, result = store.replay(kind + ":" + operation_id, job_signature(kind, operands), kind=kind)
    if found:
        return result
    completed = dict(action="prepare-stop", instance_id=instance_id, actor=actor, reason=reason)
    found, result = store.replay(operation_id, job_signature(KIND, completed), kind=KIND)
    if found:
        return result
    def perform(connection):
        opened = execution_state(store)["open"]
        if opened is not None:
            _refuse(f"stop epoch {opened['epoch']} is already open")
        pending = pending_stops(store)
        if pending:
            _refuse(f"stop request {pending[0]['operation_id']} is already pending")
        return dict(schema="baton.v12.stop-request/1", state="accepted", **operands)
    return store.transact(kind + ":" + operation_id, kind, job_signature(kind, operands), perform)


def pending_stops(store):
    return [row for row in _records(store._connection, "instance.stop-request") if store.operation_record(row["operation_id"]) is None]


def prepare_stop(store, owner, *, operation_id, instance_id, reason):
    actor = _owner(store, owner)
    boundaries.text(instance_id, "instance identity")
    boundaries.text(reason, "stop reason")
    if not reason.strip():
        _refuse("stop requires a nonblank reason")
    operands = dict(action="prepare-stop", instance_id=instance_id, actor=actor, reason=reason)
    def perform(connection):
        held = execution_state(store)
        if held["open"] is not None:
            _refuse(f"stop epoch {held['open']['epoch']} is already open")
        epoch = 1 + max((item["epoch"] for item in held["history"]), default=0)
        return dict(schema="baton.v12.execution-stop/1", operation_id=operation_id, epoch=epoch, at=store._now(), **operands)
    return store.transact(operation_id, KIND, job_signature(KIND, operands), perform)


def resume_execution(store, owner, *, operation_id, instance_id, epoch, again=None):
    """Close exactly the named open stop epoch. 0E5 (no dead ends): refused while a dispatch effect has no recorded
    end, naming each (`pending_effects_refusal`), its exit, then `again` (the caller's exit repeating this command)."""
    actor = _owner(store, owner)
    if type(epoch) is not int or epoch < 1:
        _refuse("execution resume requires a positive stop epoch")
    operands = dict(action="resume-execution", instance_id=instance_id, actor=actor, epoch=epoch)
    def perform(connection):
        held = execution_state(store)["open"]
        if held is None or held["epoch"] != epoch or not _this_instance(store, held, instance_id):
            _refuse("stop epoch is closed, unknown or belongs to another instance")
        if pending_effects(store):
            raise pending_effects_refusal(store, pending_effects(store), again)
        return dict(schema="baton.v12.execution-resume/1", operation_id=operation_id, at=store._now(), **operands)
    return store.transact(operation_id, KIND, job_signature(KIND, operands), perform)


LOSSLESS_KIND = "instance.lossless-stop"
LOSSLESS_REQUEST = "instance.lossless-stop-request"
LOSSLESS_ANSWER = "instance.lossless-stop-answer"


def _lossless_operands(store, owner, instance_id, epoch):
    actor = _owner(store, owner)
    boundaries.text(instance_id, "instance identity")
    if type(epoch) is not int or epoch < 1:
        _refuse("lossless stop requires the observed positive stop epoch")
    return dict(instance_id=instance_id, epoch=epoch, actor=actor)


def _require_epoch(store, instance_id, epoch, what="lossless stop"):
    """Refuse unless EPOCH is this instance's open prepare-stop epoch; WHAT names the act refused (0H4: shared)."""
    opened = execution_state(store)["open"]
    if opened is None or opened["epoch"] != epoch or not _this_instance(store, opened, instance_id):
        _refuse(what + " requires an open prepare-stop epoch for this instance")


def prepare_stop_exit(argv, label="1. Prepare stop"):
    """0CT, 0H4 (review r3 D): THE ONE "prepare a stop first" exit -- ARGV is the caller's `instance prepare-stop`
    template in its own spelling (None: no instance to name), its words to fill are the owner's."""
    from .. import command_line
    from ..exits import exit
    return exit(label, argv, "first fence every new stage reservation, the next phases of underway Runs included "
                "(a drain holds only first dispatch); nothing running is cancelled", argv and command_line.fill_of(argv))


def request_lossless_stop(store, owner, *, operation_id, instance_id, epoch):
    operands = _lossless_operands(store, owner, instance_id, epoch)
    found, result = store.replay(LOSSLESS_REQUEST + ":" + operation_id, job_signature(LOSSLESS_REQUEST, operands), kind=LOSSLESS_REQUEST)
    if found:
        return result
    found, result = store.replay(operation_id, job_signature(LOSSLESS_KIND, operands), kind=LOSSLESS_KIND)
    if found:
        return result
    def perform(connection):
        _require_epoch(store, instance_id, epoch)
        return dict(schema="baton.v12.lossless-stop-request/1", operation_id=operation_id,
                    state="accepted", **operands)
    return store.transact(LOSSLESS_REQUEST + ":" + operation_id, LOSSLESS_REQUEST,
                          job_signature(LOSSLESS_REQUEST, operands), perform)


def request_resume_execution(store, owner, *, operation_id, instance_id, epoch):
    operands = _lossless_operands(store, owner, instance_id, epoch)
    kind = "instance.execution-resume-request"
    found, result = store.replay(kind + ":" + operation_id, job_signature(kind, operands), kind=kind)
    if found:
        return result
    found, result = store.replay(operation_id, job_signature(KIND, dict(action="resume-execution", **operands)), kind=KIND)
    if found:
        return result
    def perform(connection):
        _require_epoch(store, instance_id, epoch)
        return dict(schema="baton.v12.execution-resume-request/1", operation_id=operation_id,
                    state="accepted", **operands)
    return store.transact(kind + ":" + operation_id, kind, job_signature(kind, operands), perform)


def pending_execution_resumes(store):
    return [row for row in _records(store._connection, "instance.execution-resume-request")
            if store.operation_record(row["operation_id"]) is None
            and store.operation_record("instance.execution-resume-answer:" + row["operation_id"]) is None]


def pending_lossless_stops(store):
    return [row for row in _records(store._connection, LOSSLESS_REQUEST)
            if store.operation_record(row["operation_id"]) is None
            and store.operation_record(LOSSLESS_ANSWER + ":" + row["operation_id"]) is None]


def lossless_stop(store, control, owner, *, operation_id, instance_id, epoch, ownership):
    """Claim lossless quiescence, never signal or cancel a runtime.

    The serving owner borrows its guard at a sweep boundary. An offline caller
    acquires that same guard. The receipt is a revision-stamped event, not a
    reusable shutdown authorization or a claim about supervisor processes.
    """
    operands = _lossless_operands(store, owner, instance_id, epoch)
    signature = job_signature(LOSSLESS_KIND, operands)
    found, receipt = store.replay(operation_id, signature, kind=LOSSLESS_KIND)
    if found:
        return receipt
    with ownership.held():
        _require_epoch(store, instance_id, epoch)
        reconcile_effects(store, control)
        observed = safety(store, control)
        if not observed["safe_to_stop"]:
            raise unsafe_refusal(store, control, observed)
        # Runtime-owner I/O is outside the Job transaction. The instance guard
        # excludes its writers; the transaction below serializes resume and
        # all host-preparation/dispatch intents with the claim.
        if revision(control) != observed["runtime_revision"]:
            _refuse("runtime evidence changed before lossless stop")
        def perform(connection):
            _require_epoch(store, instance_id, epoch)
            if revision(store) != observed["job_revision"] or pending_effects(store):
                _refuse("owner evidence changed before lossless stop")
            return dict(schema="baton.v12.lossless-stop/1", operation_id=operation_id,
                        observed_at=observed["observed_at"], job_revision=observed["job_revision"],
                        runtime_revision=observed["runtime_revision"], **operands)
        return store.transact(operation_id, LOSSLESS_KIND, signature, perform)


def unsafe_refusal(store, control, observed):
    """The refusal of a lossless stop `safety` (OBSERVED) holds unsafe. 0H4 (Drift 2026-12-27, no dead ends): when a
    blocker is an attempt reserved but never started that `instance release-unstarted` releases
    (`owner_settlement.unstarted_holds` RELEASED), which would otherwise launch at resume-execution and keep this stop
    waiting for its turn, it says so and carries that one command (`owner_settlement.release_exits`)."""
    from ..exits import refusal
    from . import owner_settlement
    message = "lossless stop unsafe: " + "; ".join(observed["blockers"])
    held = {one["attempt_id"] for one in observed["attempts"]}
    unstarted = [one["attempt_id"] for one in owner_settlement.unstarted_holds(store, control)
                 if one["hold"] in owner_settlement.RELEASED and one["attempt_id"] in held]
    if not unstarted:
        return ContractRefusal("refused", "precondition", message)
    return refusal("refused", "precondition", message + ". Reserved but never started: " + ", ".join(unstarted)
                   + "; release them (the command below), then run lossless-stop again", owner_settlement.release_exits(store))


RELEASE_KIND = "instance.release-unstarted"


def release_selection(store, owner, *, operation_id, instance_id, epoch, attempts):
    """0H4 (review r1): journal what one `instance release-unstarted` request releases -- the open stop EPOCH and the
    ATTEMPTS selected under it ({job_id, phase, attempt_id}, `owner_settlement.RELEASED` holds) -- once, under
    its request id: a replay answers the recorded selection, so the same request never settles an attempt reserved
    later; the same id under another epoch is another act and collides. Refused unless EPOCH is this instance's open
    stop epoch."""
    operands = dict(action="release-unstarted", instance_id=instance_id, actor=_owner(store, owner), epoch=epoch)
    def perform(connection):
        _require_epoch(store, instance_id, epoch, "release-unstarted")
        return dict(schema="baton.v12.release-unstarted/1", operation_id=operation_id, attempts=attempts,
                    at=store._now(), **operands)
    return store.transact(operation_id, RELEASE_KIND, job_signature(RELEASE_KIND, operands), perform)


def answer_lossless_refusal(store, request, refusal, *, kind=LOSSLESS_ANSWER):
    from ..exits import exits_of
    # 0E5 (review r1): the refusal's exits travel with its answer, so drain-status shows the commands it promises.
    value = dict(operation_id=request["operation_id"], state="refused",
                 code=refusal.code, blockers=str(refusal), exits=exits_of(refusal))
    return store.transact(kind + ":" + request["operation_id"], kind,
                          job_signature(kind, request), lambda connection: value)


def worker_state(store, worker_id):
    history = [row for row in _records(store._connection, WORKER_KIND) if row["worker_id"] == worker_id]
    current = history[-1] if history else None
    return dict(worker_id=worker_id, closed=bool(current and current["action"] != "reopen"),
                retired=bool(current and current["action"] == "retire"), current=current, history=history)


def allows_first_assignment(store, worker_id):
    state = worker_state(store, worker_id)
    return not state["closed"] and not state["retired"]


def _worker_change(store, owner, *, operation_id, worker_id, action, reason=None):
    actor = _owner(store, owner)
    boundaries.identity(worker_id, "worker identity")
    operands = dict(action=action, worker_id=worker_id, actor=actor, reason=reason)
    if action == "close" and (type(reason) is not str or not reason.strip()):
        _refuse("worker closure requires a nonblank reason")
    def perform(connection):
        if connection.execute("SELECT 1 FROM pool_workers WHERE worker_id=?", (worker_id,)).fetchone() is None:
            _refuse("unknown worker identity")
        held = worker_state(store, worker_id)
        if held["retired"]:
            _refuse("worker is permanently retired")
        if (action == "close" and held["closed"]) or (action == "reopen" and not held["closed"]):
            _refuse("worker already has the requested closure state")
        return dict(schema="baton.v12.worker-control/1", operation_id=operation_id, at=store._now(), **operands)
    return store.transact(operation_id, WORKER_KIND, job_signature(WORKER_KIND, operands), perform)


def close_worker(store, owner, *, operation_id, worker_id, reason):
    return _worker_change(store, owner, operation_id=operation_id, worker_id=worker_id, action="close", reason=reason)


def reopen_worker(store, owner, *, operation_id, worker_id):
    return _worker_change(store, owner, operation_id=operation_id, worker_id=worker_id, action="reopen")


EXECUTING = ("offered", "claimed", "starting", "waiting", "running", "reviewing", "integrating", "answering")


def run_states(store, job_ids, operations=None):
    """07H (owner rulings 2026-12-17/18/19): `{Run: (live, terminal, disposition)}` for the
    Runs `job_ids` -- THE ONLY place Run liveness, terminality or disposition is
    decided; every reader asks it (complete-run, owner closure, the close,
    satisfied-elsewhere, finish and archive gates and their exits, `job
    decisions`, worker pins, pool check, the producer check, activation). It
    reads only these Runs' rows (`projection.materialized_runs`), never
    the whole store, and must be asked outside a transaction: pass its answer in.

    run_terminal: a final disposition -- owner closure or completion,
    integrated, declined, DONE, superseded, a closed host or MANUAL Run -- or a
    committed cancellation whose shutdown the cancellation owner reports
    complete (`cancellation.reported`, from the same cleanup facts status
    reads: `projection.cleanup_readers`), or, when not live, a failure of a Run
    with no cancellation. A cancellation whose cleanup is not done is never terminal.
    run_live: otherwise, a worker executes it (an unreleased allocation, a
    pending launch or ending of an attempt whose allocation is not released, or
    an executing stage whose takeover is allowed
    and whose observed runtime has not ceased) or execution is still owed (a
    stage not ended, not `projection.held` and not failed). Anything else
    (INTEGRATE, an owner hold, an identical-resubmission hold, an
    offer that lapsed before claim) is neither: the owner completes it.

    `operations` observes the manager (`observer(control)`); without one only
    this store's record is read (`Unobserved`), which cannot see a worker's
    observed failure or cessation, so every holder of a control store passes it.

    `disposition` names a terminal Run's final disposition (`completed` by the
    owner, `closed` by the owner, `integrated`, `declined`, `done`,
    `superseded`, `host-closed`, `manual-closed`, `cancelled`, `failed`), else None."""
    from . import cancellation, ending, host_phases, job_integration, owner_closure, projection, run_replacement, successful_done
    from .delegation import Unobserved
    connection = store._connection
    hosts = host_phases._all(store, host_phases.CLOSE)
    answer, open_ids = {}, []
    for job_id in dict.fromkeys(job_ids):
        manual = read_rows(connection, "manual_jobs", equal=(("job_id", job_id),)).fetchone()
        closure = owner_closure.receipt_in(connection, job_id)
        final = ("completed" if closure is not None and closure.get("completed") else "closed" if closure is not None
                 else "done" if successful_done.receipt_of(store, job_id)
                 else "integrated" if job_integration.receipt_of(store, job_id)
                 else "declined" if job_integration.declined_of(store, job_id)
                 else "superseded" if run_replacement.superseded_in(connection, job_id)
                 else "host-closed" if hosts.get(job_id)
                 else "manual-closed" if manual is not None and manual["closed_at"] is not None else None)
        if final is not None:
            answer[job_id] = (False, True, final)
        else:
            open_ids.append(job_id)
    if not open_ids:
        return answer
    # 0H9: a detached snapshot is passed through by `materialized`'s loader unscoped, so only these Runs' stages are
    # named to it -- not every stage of the store observed for a few Runs' answers (`projection.materialized_runs`).
    snapshot = projection.materialized_runs(store, open_ids)
    by = {}
    for entry in projection.stage_states(store, operations or Unobserved(), snapshot=snapshot).values():
        by.setdefault(entry["stage"]["job_id"], []).append(entry)
    # A manager effect (dispatch intent or episode ending) of an attempt whose allocation is released executes
    # nothing: a released allocation is never reserved again and is released only once its runtime is gone (the
    # 1dc pre-claim expiry, a launch that failed before any runtime, a stopped settlement's answered exchange).
    released = {row["assignment_id"] for entries in by.values() for entry in entries for row in entry["allocations"]
                if row["allocation_state"] == "released"}
    pending = {one["job_id"] for one in list(pending_effects(store)) + list(ending.pending_endings(store))
               if one.get("attempt_id") not in released}

    def executing(entry):
        runtime = (entry.get("observed") or {}).get("runtime")
        return (entry["state"] in EXECUTING and entry.get("takeover_allowed", True)
                and not (type(runtime) is dict and cancellation._ceased(runtime)))
    for job_id in open_ids:
        entries = by.get(job_id, [])
        record = snapshot["cancellations"].get(job_id)
        # The cancellation owner's `complete` is final, and 06A's final check gives it only once nothing is left
        # (custody, token, capacity, a managed root, lease or entry): until then the Run is not terminal.
        # I141: judged from the same cleanup facts status reads (`projection.cleanup_readers`): a workspace
        # token not given back, say, keeps the cancellation incomplete here exactly as status shows it.
        if record is not None and _reported(store, snapshot, job_id, entries, operations)["shutdown"] == "complete":
            answer[job_id] = (False, True, "cancelled")
            continue
        failed = any(entry["state"] == "exceptional" for entry in entries)
        live = (job_id in pending or any(executing(entry) for entry in entries)
                or any(row["allocation_state"] != "released" for entry in entries for row in entry["allocations"])
                or not failed and any(entry["state"] in ("blocked", "queued", "changes-requested") and not projection.held(entry)
                                      for entry in entries))
        # A CANCELLATION IS TERMINAL ONLY AS `complete` (above): one whose cleanup is not done is never
        # called terminal here, whatever else is true; a Run with no cancellation is terminal as failed.
        terminal = not live and failed and record is None
        answer[job_id] = (live, terminal, ("failed" if failed else "cancelled") if terminal else None)
    return answer


def _reported(store, snapshot, job_id, entries, operations):
    """The Run's cancellation report (`cancellation.reported`) from this materialized snapshot, judged from the
    same cleanup facts status reads (`projection.cleanup_readers`); None when it has no cancellation."""
    from . import cancellation, projection
    record = snapshot["cancellations"].get(job_id)
    if record is None:
        return None
    return cancellation.reported(record, snapshot["cancellation_targets"].get(job_id, []), entries,
                                 observed_of=lambda entry: entry.get("observed"), now=store._now(), store=store,
                                 **projection.cleanup_readers(operations))


def cancellation_report(store, job_id, operations=None):
    """I141: Run `job_id`'s cancellation report as `run_states` judges it (None: no cancellation)."""
    from . import projection
    from .delegation import Unobserved
    snapshot = projection.materialized_runs(store, [job_id])
    entries = [entry for entry in projection.stage_states(store, operations or Unobserved(), snapshot=snapshot).values()
               if entry["stage"]["job_id"] == job_id]
    return _reported(store, snapshot, job_id, entries, operations)


def observer(control):
    """07H: the read-only observation of the manager `run_states` takes (`reading._ReadOnly`), or None."""
    from .reading import _ReadOnly
    return None if control is None else _ReadOnly(control)


def terminal_runs(store, job_ids, operations=None):
    """07H: the Runs `run_states` calls terminal."""
    return terminal_of(run_states(store, job_ids, operations))


def terminal_of(states):
    """07H: the Runs a `run_states` answer (0H9 r2: a fresh one, or one a warm reader kept, `reading.WarmReads.states`)
    calls terminal."""
    return {job_id for job_id, (_live, terminal, _how) in states.items() if terminal}


def job_terminal(store, job_id, operations=None):
    """W02X, 07H: whether the Run is terminal (`run_states`)."""
    return job_id in terminal_runs(store, [job_id], operations)


def bound_runs(store, worker_id=None):
    """07H: the Runs with a role binding (to `worker_id`, when given) -- the only Runs a pin check asks about."""
    return sorted({row["job_id"] for row in read_rows(store._connection, 'role_assignments', order=('job_id', 'role')).fetchall()
                   if worker_id is None or row["worker_id"] == worker_id})


def outstanding_bindings(store, worker_id=None, settled=None, operations=None):
    """Role bindings of Runs that are not terminal. `settled` (`terminal_runs`) is
    passed by a caller inside a transaction, where `run_states` cannot be asked."""
    rows = [dict(row) for row in read_rows(store._connection, 'role_assignments', order=('job_id', 'role')).fetchall()
            if worker_id is None or row["worker_id"] == worker_id]
    if settled is None:
        settled = terminal_runs(store, sorted({row["job_id"] for row in rows}), operations) if rows else set()
    return [row for row in rows if row["job_id"] not in settled]


def live_allocations(store, worker_id=None, settled=None, operations=None):
    """07H: unreleased stage allocations (of `worker_id`, when given) whose Run is not terminal
    (`run_states`); an unreleased allocation of a terminal Run is cleanup, not a pin. `settled`
    (`terminal_runs`) is passed by a caller inside a transaction."""
    from . import scheduler, submission
    rows = [row for row in scheduler.allocation_rows(store) if row["allocation_state"] != "released"
            and (worker_id is None or row["worker_id"] == worker_id)]
    if not rows:
        return []
    runs = {stage["stage_id"]: stage["job_id"] for stage in submission.stage_rows(store)}
    if settled is None:
        settled = terminal_runs(store, sorted({runs[row["stage_id"]] for row in rows if row["stage_id"] in runs}), operations)
    return [row for row in rows if runs.get(row["stage_id"]) not in settled]


def _pins(store, settled=None, operations=None):
    """Every live pin: (retained worker row, blocker, its stages)."""
    from . import scheduler, submission
    required = []
    for binding in outstanding_bindings(store, settled=settled, operations=operations):
        rows = store._connection.execute("SELECT * FROM pool_workers WHERE worker_id=? AND participant=? AND canonical_principal=? ORDER BY generation DESC LIMIT 1",
                                        (binding["worker_id"], binding["participant"], binding["canonical_principal"])).fetchall()
        if not rows:
            _refuse("outstanding binding has no retained worker: " + binding["job_id"] + "/" + binding["role"])
        stages = [stage for stage in submission.stages_of(store, binding["job_id"])
                  if scheduler.binding_role(store, binding["job_id"], stage["kind"]) == binding["role"]]
        required.append((dict(rows[0]), binding["job_id"] + "/" + binding["role"], stages))
    for allocation in live_allocations(store, settled=settled, operations=operations):
        old = next(w for w in scheduler.pool_workers(store, allocation["generation"]) if w["worker_id"] == allocation["worker_id"])
        stages = [stage for stage in submission.stage_rows(store) if stage["stage_id"] == allocation["stage_id"]]
        required.append((old, allocation["assignment_id"], stages))
    return required


def _serves_all(store, new, stages):
    """084L: whether a worker's NEW pool entry still serves every stage its pin holds (`scheduler.worker_serves`: a
    configured role restricts nothing within its lane, owner Round 12)."""
    from .scheduler import stage_record, worker_serves
    return all(worker_serves(new, stage_record(store, stage)) for stage in stages)


def validate_pool(store, pool, principals, settled=None):
    """Pure own-store checks, called inside the activation transaction with
    `settled` (`terminal_runs`, read before it: 07H, a terminal Run pins nothing)."""
    proposed = {w["worker_id"]: dict(w, canonical_principal=principals[w["participant"]]) for w in pool["workers"]}
    for worker_id in proposed:
        if worker_state(store, worker_id)["retired"]:
            _refuse("proposed pool contains retired worker " + worker_id)
    for old, blocker, stages in _pins(store, settled):
        new = proposed.get(old["worker_id"])
        # Rule B (DB-9 item 1): a pin holds the worker by id, so a new runtime profile strands nothing; a live stage
        # keeps running on its reserved worker. Only another participant or principal, or a worker that no longer
        # serves the pinned stages, does.
        if new is None or any(new[key] != old[key] for key in ("participant", "canonical_principal")) or not _serves_all(store, new, stages):
            _refuse("pool would strand worker " + old["worker_id"] + " bound to " + blocker + "; wait or explicitly reassign after settlement")


_EFFECT_CALLS = threading.local()


def _reset_effect_calls():
    _EFFECT_CALLS.active = ()


os.register_at_fork(after_in_child=_reset_effect_calls)


def _settled_runtime(item):
    runtime, token = item["runtime"], item["token"]
    return (runtime["execution_runtime"] in ("quiescent", "destroyed")
            and runtime["cleanup"] in ("complete", "retained")
            and token is not None and token.get("returned") is True and not token.get("activating", True))


def _settled_unstarted(control, item):
    """Work 030: a settled never-started attempt holds no token and no runtime; its positive absence with terminal
    cleanup settles it (0E5: its offer, and its runtime and resource use in `safety`, alike)."""
    from ..worker_manager import owner_phase_start as custody
    return (item["runtime"]["cleanup"] in ("complete", "retained") and item["token"] is None
            and item["runtime"]["runtime_id"] is None and custody._ceased(control, item))


def _unsettled_offers(control, runtimes):
    from ..worker_manager import offers
    settled = {item["attempt_id"] for item in runtimes if _settled_runtime(item) or _settled_unstarted(control, item)}
    # A claimed offer is immutable claim history, not evidence that its exact
    # runtime outlives the positive cleanup/resource-owner settlement.
    return [item for item in offers.outstanding_offers(control)
            if item["state"] != "claimed" or item["runtime_attempt_id"] not in settled]


@contextmanager
def effect(store, stage, action):
    """Nested manager/adapter calls share the one admitted in-flight effect.

    Once its intent commits, a racing stop accounts it as potentially launched.
    A second inner fence must not strand that same call. Other threads, stores
    and invocations still acquire their own journal gate.
    """
    key = (id(store), stage["attempt_id"], action)
    active = getattr(_EFFECT_CALLS, "active", ())
    if key in active:
        yield
        return
    intent = begin_effect(store, stage, action)
    _EFFECT_CALLS.active = active + (key,)
    try:
        yield
    except BaseException:
        # A thrown adapter call is not proof that an external effect ended.
        raise
    else:
        end_effect(store, intent)
    finally:
        _EFFECT_CALLS.active = active


# 0H4 (review r2 9): the owed acts that start no container -- admission (reserve, offer) and claim -- whose intent is
# settled by the positive absence of anything they could have left acting (`_unstarted_admit`).
UNSTARTED_ACTS = ("admit", "claim")


def _unstarted_admit(intent, runtimes, offered, preparing):
    """D-r: an admit (0H4: or claim) intent whose call created nothing that can still act.

    Admission only reserves and offers through the control store; it starts no
    container (that is the separate launch act). So an admit intent is settled
    when its attempt has no runtime record, no unsettled offer and no
    outstanding host preparation -- all positive control-store observations.
    Without this, an admit deferred by a busy worker or by the stop fence stays
    pending forever and blocks both safe-to-stop and execution resume.
    Launch and dispatch intents keep the strict runtime-settlement rule.
    0H4 (review r2 9): a claim intent alike -- a claim starts no container either, and a refused one whose offer then
    lapsed (no unsettled offer: `_unsettled_offers` keeps a claimed one until its runtime settles) left nothing.
    """
    attempt = intent["attempt_id"]
    return (intent.get("action") in UNSTARTED_ACTS and attempt not in runtimes
            and attempt not in offered and attempt not in preparing)


def reconcile_effects(store, control):
    """Close uncertain calls only from positive runtime-owner settlement.

    Caller holds instance ownership. No cancellation, expiry or runtime action
    is performed here, and absence of a runtime never supplies evidence --
    except for an admit intent, which starts no runtime (`_unstarted_admit`).
    """
    from ..worker_manager import attempts, workspaces
    before = revision(control)
    runtimes = {item["attempt_id"]: item for item in attempts.runtime_recovery_inventory(control)}
    offered = {item["runtime_attempt_id"] for item in _unsettled_offers(control, runtimes.values())}
    preparing = {item["attempt_id"] for item in workspaces.outstanding_preparations(control)}
    ended = []
    for intent in pending_effects(store):
        attempt = intent["attempt_id"]
        observed = runtimes.get(attempt)
        if _unstarted_admit(intent, runtimes, offered, preparing) or failed_before_runtime(store, intent, control):
            # 0E5: and a launch or dispatch whose attempt was released having started nothing.
            ended.append(intent)
            continue
        if observed is None or attempt in offered | preparing:
            continue
        if _settled_runtime(observed):
            ended.append(intent)
    if revision(control) != before:
        _refuse("runtime evidence changed during effect reconciliation")
    for intent in ended:
        end_effect(store, intent)
    return ended


def begin_effect(store, stage, action):
    from . import run_replacement
    operands = dict(attempt_id=stage["attempt_id"], job_id=stage["job_id"], action=action)
    suffix = action + ":" + stage["attempt_id"]
    operation = EFFECT_KIND + ":" + suffix
    # A later returned-call retry is a new in-flight observation. Reusing an
    # already-ended intent would hide that call from a racing stop. An
    # unresolved call keeps its original identity for reconciliation.
    ordinal = 1
    while store.operation_record(END_KIND + ":" + suffix) is not None:
        ordinal += 1
        suffix = action + ":" + stage["attempt_id"] + ":" + str(ordinal)
        operation = EFFECT_KIND + ":" + suffix
    def perform(connection):
        require_execution(store)
        run_replacement.require_unfenced(connection, stage["job_id"])
        return dict(operands, operation_id=operation, at=store._now())
    # A replay is evidence of an old effect, not permission to start one while stopped.
    require_execution(store)
    run_replacement.require_unfenced(store._connection, stage["job_id"])
    return store.transact(operation, EFFECT_KIND, job_signature(EFFECT_KIND, operands), perform)


def end_effect(store, intent):
    operation = END_KIND + intent["operation_id"][len(EFFECT_KIND):]
    return store.transact(operation, END_KIND, job_signature(END_KIND, intent), lambda connection: intent)


FAILED_BEFORE_RUNTIME = "launch-failed-before-runtime"


def failed_before_runtime(store, intent, control=None):
    """Work 03P: a launch/dispatch call whose attempt provably started nothing.

    The thrown call left its intent in flight (`effect` never ends an intent
    on an exception). The scheduler later released that attempt's allocation
    as `launch-failed-before-runtime` only from the runtime owner's positive
    start/preparation failure with no uncertain runtime and no failed cleanup.
    That committed release is the settlement this intent waits for. With the
    control store, its runtime record must also show no attached runtime (a
    fenced never-started `cancel-requested` axis is not one), no live or
    uncertain runtime and no outstanding host preparation. Anything else --
    a reserved or recovery-required allocation, another release reason, an
    attached runtime -- keeps the intent pending.

    09G: an admit call is over the same way once a complete cancellation
    retired or fenced its attempt unstarted (`_cancelled_before_admission`),
    so the serving tick ends it here and the replacement barrier never waits.
    """
    from . import scheduler
    if intent.get("action") == "admit":
        return _cancelled_before_admission(store, intent, control)
    if intent.get("action") not in ("launch", "dispatch"):
        return False
    attempt = intent["attempt_id"]
    allocation = scheduler.allocation_of(store, attempt)
    if (allocation is None or allocation["allocation_state"] != "released"
            or allocation["release_reason"] != FAILED_BEFORE_RUNTIME):
        return False
    return control is None or _started_nothing(control, attempt)


# 09G: the cancellation target states of an attempt whose admit call can no longer act.
CANCELLED_UNSTARTED = frozenset(("retired-before-admission", "fenced-unstarted"))


def _cancelled_before_admission(store, intent, control):
    """09G: an admit call a COMPLETE cancellation proves over.

    A refused admission (a frozen tier no worker carries, say) throws inside
    `effect`, so its intent stays in flight, and no runtime will ever report
    an ending for it. Once the Run's cancellation owner reports shutdown
    `complete` with this attempt `retired-before-admission` or
    `fenced-unstarted` (or `ceased` after that fence, proved ended before
    start), and the runtime owner shows no attached or live
    runtime, no unsettled offer and no outstanding host preparation, the call
    can no longer produce anything (a cancelled Job owes no admission and
    `scheduler.reserve` refuses one: `projection.held`).
    That report is the settlement; without the control store it is unknown.
    Read outside a transaction, like `run_states`.
    """
    from . import cancellation
    attempt = intent["attempt_id"]
    if control is None or cancellation.fence_of(store, intent["job_id"]) is None:
        return False
    report = cancellation_report(store, intent["job_id"], observer(control))
    if report is None or report["shutdown"] != "complete":
        return False
    from ..worker_manager import attempts
    target = next((one for one in report["targets"] if one["attempt_id"] == attempt), None)
    if target is None:
        return False
    # A fenced never-started attempt reads `ceased` once its cleanup completes; the
    # fence order and the runtime owner's positive never-start still say it never ran.
    if target["state"] not in CANCELLED_UNSTARTED and not (
            target["state"] == "ceased" and any(one["effect"] == cancellation.FENCE_UNSTARTED for one in target["orders"])
            and attempts.ended_before_start(control, attempt)):
        return False
    runtimes = attempts.runtime_recovery_inventory(control)
    if any(one["runtime_attempt_id"] == attempt for one in _unsettled_offers(control, runtimes)):
        return False
    return _started_nothing(control, attempt)


def _started_nothing(control, attempt):
    """The runtime owner's positive never-start of `attempt`: no attached,
    live or uncertain runtime, no failed cleanup, no outstanding preparation."""
    from ..worker_manager import attempts, workspaces
    runtime = attempts.attempt_runtime_of(control, attempt)
    if runtime is not None and (runtime.get("runtime_id") is not None
                                or runtime.get("execution_runtime") not in ("not-started", "cancel-requested", "quiescent", "destroyed")
                                or runtime.get("cleanup") == "failed"):
        return False
    if any(item["attempt_id"] == attempt for item in workspaces.outstanding_preparations(control)):
        return False
    return True


def settle_failed_launches(store, control):
    """End every in-flight launch, dispatch or admit intent `failed_before_runtime` proves over.

    The allocation release reason alone is not proof (a start failure can be
    recorded after a runtime attached), so the runtime owner's control store
    is required: without it nothing is ended. Contained per intent: one
    refusal is reported and the rest still settle, so a serving tick is never
    crashed by one record.
    """
    ended, refused = [], []
    if control is None:
        return dict(ended=ended, refused=refused)
    for intent in pending_effects(store):
        try:
            if failed_before_runtime(store, intent, control):
                end_effect(store, intent)
                ended.append(intent)
        except (ContractRefusal, KeyError, ValueError) as problem:
            refused.append(dict(operation_id=intent["operation_id"], message=str(problem)))
    return dict(ended=ended, refused=refused)


def settle_prelaunch_custody(store, operations, control, *, skip=()):
    """Work 03Q: a CANCELLED Run's never-started attempts settle through their owner.

    For every attempt of a Run whose cancellation is requested, released as
    `launch-failed-before-runtime` and whose runtime owner still records
    pending cleanup with positive never-start, the worker that holds its
    claim settles its custody (`settle_prelaunch_custody`): line writer,
    review attachment, cleanup and -- for a fenced attempt -- its Authority
    gate. That ends the offer, custody and attachment holds the replacement
    barrier reads, from the owner's own records rather than a skip.

    Only cancelled Runs: an open Run's owner Start retries a pre-launch
    failure itself and owns that line custody. Without the control store or
    the capability nothing is settled. Contained per attempt.
    """
    from . import cancellation, episodes, scheduler, submission
    from ..authority import Refusal
    from ..worker_manager import attempts
    settled, refused = [], []
    settle = getattr(operations, "settle_prelaunch_custody", None)
    if control is None or settle is None:
        return dict(settled=settled, refused=refused)
    for job in submission.job_rows(store):
        if cancellation.fence_of(store, job["job_id"]) is None:
            continue
        for stage in submission.stages_of(store, job["job_id"]):
            for allocation in scheduler.allocation_rows(store, stage["stage_id"]):
                attempt = allocation["assignment_id"]
                try:
                    if (allocation["allocation_state"] != "released" or allocation["release_reason"] != FAILED_BEFORE_RUNTIME
                            or attempt in skip):
                        continue
                    runtime = attempts.attempt_runtime_of(control, attempt)
                    if (runtime is None or runtime.get("runtime_id") is not None or runtime.get("cleanup") != "pending"
                            or not (attempts.provider_home_cessation_of(control, attempt) or {}).get("ended_before_start")):
                        continue
                    episode = next((one for one in episodes.episodes_of(store, stage["stage_id"]) if one["attempt_id"] == attempt), None)
                    if episode is None:
                        continue
                    fence = cancellation.fence_of(store, job["job_id"])
                    settled.append(settle(episodes.attempting(stage, episode), reason=fence["reason"]))
                except (ContractRefusal, Refusal, OSError, KeyError, ValueError) as problem:
                    # Authority refusals and I/O on the owner's crossing are this
                    # item's; they are reported and the tick keeps serving.
                    refused.append(dict(attempt_id=attempt, message=type(problem).__name__ + ": " + str(problem)))
    return dict(settled=settled, refused=refused)


def retire_ceased_writers(store, operations, control):
    """Work 03U: a CANCELLED Run's started-and-ceased attempts release their writers.

    For every attempt of a Run whose cancellation is requested and whose
    allocation is released, an active line writer of that attempt whose
    runtime the runtime owner proves ceased (destroyed, cleanup settled,
    token returned) is retired by the worker that holds its claim. A live or
    uncertain runtime is skipped and keeps holding. Without the control store
    or capability nothing is retired. Contained per attempt.
    """
    from . import cancellation, episodes, scheduler, submission
    from ..authority import Refusal
    from ..worker_manager import attempts
    from ..worker_manager import owner_phase_start as custody
    retired, refused = [], []
    retire = getattr(operations, "retire_ceased_writer", None)
    if control is None or retire is None:
        return dict(retired=retired, refused=refused)
    inventory = None
    for job in submission.job_rows(store):
        if cancellation.fence_of(store, job["job_id"]) is None:
            continue
        for stage in submission.stages_of(store, job["job_id"]):
            for allocation in scheduler.allocation_rows(store, stage["stage_id"]):
                attempt = allocation["assignment_id"]
                try:
                    if allocation["allocation_state"] != "released":
                        continue
                    if not control._connection.execute("SELECT 1 FROM line_writers WHERE runtime_attempt_id=? AND state='active'",
                                                       (attempt,)).fetchone():
                        continue
                    if inventory is None:
                        inventory = {one["attempt_id"]: one for one in attempts.runtime_recovery_inventory(control)}
                    record = inventory.get(attempt)
                    if (record is None or record["runtime"]["runtime_id"] is None
                            or record["runtime"]["execution_runtime"] != "destroyed" or not custody._ceased(control, record)):
                        continue
                    episode = next((one for one in episodes.episodes_of(store, stage["stage_id"]) if one["attempt_id"] == attempt), None)
                    if episode is None:
                        continue
                    attempting = episodes.attempting(stage, episode)
                    if cancellation.held_unable_selected(store, control, attempting, stage["kind"],
                                                         attempts._require_attempt(control, attempt)["worker_disposition"]):
                        continue  # retire_held_unable verifies its proposal, then retires this writer
                    retired.append(retire(attempting))
                except (ContractRefusal, Refusal, OSError, KeyError, ValueError) as problem:
                    refused.append(dict(attempt_id=attempt, message=type(problem).__name__ + ": " + str(problem)))
    return dict(retired=retired, refused=refused)


PENDING_EFFECTS = "dispatch effects require reconciliation before execution resume"
# 0E5 (review r1): how many pending effects a resume refusal names in its sentence (each is in its exits regardless).
NAMED_EFFECTS = 6


def attempt_stage(store, attempt_id):
    """0E5: the validated stage row (`submission.stage_row`) whose allocation is ATTEMPT_ID, or None."""
    from . import scheduler, submission
    allocation = scheduler.allocation_of(store, attempt_id)
    return None if allocation is None else submission.stage_row(store, allocation["stage_id"])


# 0E5: what is said of an attempt no supported command settles (no recorded phase reservation).
NO_RESERVATION = ("no supported command settles this attempt: it holds no recorded phase reservation, so neither "
                  "settle-attempt nor the serving manager's failed-launch pass can end it")


def attempt_exits(store, attempt_id, stage):
    """0E5: the exit that settles ATTEMPT_ID of STAGE (`attempt_stage`): its ordinary settlement
    (`owner_settlement.ordinary_exits`), or, with no recorded phase reservation, the plain statement that no supported
    command settles it."""
    from . import owner_settlement
    if stage is None:
        return [_exit("Settle " + attempt_id, None, NO_RESERVATION)]
    return owner_settlement.ordinary_exits(store, dict(job_id=stage["job_id"], phase=stage["kind"], attempt_id=attempt_id),
                                           label="Settle " + attempt_id)


def attempt_named(attempt_id, stage):
    """0E5: ATTEMPT_ID as a refusal names it: its Run, Job and phase (`attempt_stage`)."""
    if stage is None:
        return "attempt " + attempt_id + " (no phase reservation is recorded for it)"
    return "attempt " + attempt_id + " of Run " + stage["job_id"] + " (Job " + stage["work_id"] + "), phase " + stage["kind"]


def pending_effects_refusal(store, pending, again=None):
    """0E5 (no dead ends): the refusal of an execution resume over PENDING dispatch intents (`pending_effects`): each
    named by its action, Run, Job, attempt and phase (the first `NAMED_EFFECTS` in the sentence, the rest counted),
    with the exit that ends it (`attempt_exits`), after which the resume reconciles it (`reconcile_effects`) -- then
    AGAIN, the caller's exit repeating the resume (None: said in prose)."""
    from ..exits import refusal
    named, found = [], []
    for intent in pending:
        stage = attempt_stage(store, intent["attempt_id"])
        named.append(intent["action"] + " of " + attempt_named(intent["attempt_id"], stage))
        found += attempt_exits(store, intent["attempt_id"], stage)
    more = len(named) - NAMED_EFFECTS
    listed = "; ".join(named[:NAMED_EFFECTS]) + (" and " + str(more) + " more (each in the commands below)" if more > 0 else "")
    from .owner_settlement import REQUEUED
    found += [] if again is None else [again]
    return refusal("refused", "precondition", PENDING_EFFECTS + "; each has no recorded end: " + listed + ". Settle "
                   "each attempt (the commands below), then run resume-execution again: it reconciles each effect "
                   "whose runtime its owners record settled. Nothing is lost by settling an attempt that never "
                   "started: " + REQUEUED + ".", found)


def pending_effects(store):
    """Dispatch effects with no recorded end; one journal decode per store change (047)."""
    from .projection_cache import journal_memo
    return journal_memo(store, "admission_drain.pending_effects", _pending_effects)


def _pending_effects(store):
    ended = {row["operation_id"] for row in _records(store._connection, END_KIND)}
    return [row for row in _records(store._connection, EFFECT_KIND) if row["operation_id"] not in ended]


def safety(store, control):
    """Read owner evidence outside transactions; a changing read is unknown.

    The execution fence closes the set of possible new dispatchers. Existing
    runtimes and incomplete intents still require positive settlement. A bare
    scheduler reservation is provably unstarted only when neither the offer
    owner nor the dispatch journal records an effect for that attempt.
    """
    from ..worker_manager import attempts, provider_context, workspaces
    from . import scheduler
    before = revision(store)
    stopped = execution_state(store)
    blockers, attempts_held = [], {}

    def held(blocker, attempt):
        # 0E5: a blocker that names an attempt is also kept by attempt (`held` below), so a refusal names its exit.
        blockers.append(blocker)
        attempts_held.setdefault(attempt, []).append(blocker)
    from pathlib import Path
    for owner_store in (store, control):
        if owner_store is not None and not Path(owner_store.database).is_file():
            blockers.append("durable owner storage is missing: " + str(owner_store.database))
    if stopped["open"] is None:
        blockers.append("no active execution stop fence")
    if control is None:
        blockers.append("runtime and context evidence unavailable")
        runtimes, live_offers, contexts = [], [], []
        runtime_before = None
    else:
        runtime_before = revision(control)
        runtimes = attempts.runtime_recovery_inventory(control)
        live_offers = _unsettled_offers(control, runtimes)
        contexts = provider_context.contexts(control)
        preparations = workspaces.outstanding_preparations(control)     # 0H9: read once for both uses below
        for item in preparations:
            held("outstanding host preparation: " + item["attempt_id"], item["attempt_id"])
    unsettled = pending_effects(store)
    if control is not None:
        inventory = {item["attempt_id"]: item for item in runtimes}
        offered_now = {item["runtime_attempt_id"] for item in live_offers}
        preparing_now = {item["attempt_id"] for item in preparations}
        unsettled = [item for item in unsettled if not _unstarted_admit(item, inventory, offered_now, preparing_now)]
    for item in unsettled:
        held("unsettled dispatch: " + item["operation_id"], item["attempt_id"])
    for item in live_offers:
        held("outstanding offer: " + item["offer_id"], item["runtime_attempt_id"])
    for item in runtimes:
        runtime, token = item["runtime"], item["token"]
        if _settled_unstarted(control, item):
            continue  # 0E5: a settled never-started attempt used nothing and holds nothing
        if runtime["execution_runtime"] not in ("quiescent", "destroyed") or runtime["cleanup"] not in ("complete", "retained"):
            held("live or uncertain runtime: " + item["attempt_id"], item["attempt_id"])
        if token is None or token.get("returned") is not True or token.get("activating", True):
            held("unsettled resource use: " + item["attempt_id"], item["attempt_id"])
    for item in contexts:
        if item["status"] not in ("ready", "retired"):
            # 0E5 (review r3 C-a): a context is its attempt's (`provider_context.context_use_of`), so a refusal names
            # that attempt's exit, or carries it with a records-only attempt; one with no admitted use is said alone.
            if item.get("attempt_id"):
                held("context retention incomplete: " + item["context_id"], item["attempt_id"])
            else:
                blockers.append("context retention incomplete: " + item["context_id"])
    known_attempts = {item["attempt_id"] for item in runtimes}
    offered = {item["runtime_attempt_id"] for item in live_offers}
    # An admit that ended (or is provably unstarted) leaves only a reservation,
    # which is exactly the held-unstarted case below; every other act keeps
    # counting, so a launched attempt is never mistaken for an unstarted one.
    effects = {item["attempt_id"] for item in _records(store._connection, EFFECT_KIND) if item.get("action") not in UNSTARTED_ACTS} | {item["attempt_id"] for item in unsettled}
    held_unstarted = []
    for row in scheduler.allocation_rows(store):
        if row["allocation_state"] == "released":
            continue
        attempt = row["assignment_id"]
        if row["allocation_state"] == "reserved" and attempt not in known_attempts | offered | effects and control is not None:
            held_unstarted.append(attempt)
        else:
            held("unsettled allocation: " + attempt, attempt)
    if before != revision(store) or (control is not None and runtime_before != revision(control)):
        blockers.append("owner evidence changed during observation")
    return dict(safe_to_stop=not blockers, blockers=blockers, stop=stopped,
                job_revision=before, runtime_revision=runtime_before, observed_at=store._now(),
                held_unstarted=held_unstarted, contexts=contexts, attempts=_held_attempts(store, attempts_held, control))


def _held_attempts(store, held, control=None):
    """0E5: each attempt `safety`'s blockers name, with its blockers and its Run, Job, stage and phase
    (`attempt_stage`; None when no phase reservation is recorded), so a deploy or upgrade refusal names it and its
    exit -- every blocker drain-status lists, never only the phases a status read shows unsettled. 0EC (Drift 0E4:
    views never hide information): and, with the control store, what classifies it (`facts`:
    `owner_settlement.held_facts`), which every status view prints for its Run whatever the Run's headline, and for an
    integration member with no reservation of its own the Run, phase and member phase it belongs to (`member_of`)."""
    from .integration_capacity import membership_of
    from .owner_settlement import held_facts
    found = []
    for attempt, blockers in held.items():
        stage = attempt_stage(store, attempt)
        # 0EC: an integration's preparation worker has no reservation of its own (it runs under its root's): the
        # views show it in its root's Run and phase (`member_of`), its own run/phase staying None for the exits.
        member = membership_of(store, attempt) if stage is None else None
        found.append(dict(attempt_id=attempt, blockers=blockers, **({key: None for key in ("run", "work_id", "stage_id", "phase")} if stage is None else
                          dict(run=stage["job_id"], work_id=stage["work_id"], stage_id=stage["stage_id"], phase=stage["kind"])),
                          **({} if member is None else {"member_of": dict(run=member[1]["job_id"], stage_id=member[1]["stage_id"], phase=member[0]["phase"])}),
                          **({} if control is None else {"facts": held_facts(control, attempt)})))
    return found


def revision(store):
    row = read_rows(store._connection, 'operations', columns=('rowid',), order=('-rowid',), limit=1).fetchone()
    return row[0] if row else 0


def worker_pool_facts(store, worker_id):
    """03T: the worker's configured capacity facts for the status document.

    The latest pool-generation row that names this worker supplies its lane,
    participant, profile and eligible kinds; the generation's own retained
    pool document supplies the optional provider the operator named there and
    the generation's activation instant. Viewers read these published facts;
    they never reach back into a store. A worker no generation names (which
    an allocation-integrity check would already refuse) publishes nothing.
    """
    row = read_rows(store._connection, "pool_workers", equal=(("worker_id", worker_id),),
                    order=("-generation",), limit=1).fetchone()
    if row is None:
        return None
    generation = read_rows(store._connection, "pool_generations",
                           equal=(("generation", row["generation"]),), limit=1).fetchone()
    named = {}
    if generation is not None:
        document = json.loads(generation["document"])
        named = next((one for one in document.get("workers", [])
                      if isinstance(one, dict) and one.get("worker_id") == worker_id), {})
    return dict(generation=row["generation"], lane=row["lane"], participant=row["participant"],
                profile_name=row["profile_name"], profile_digest=row["profile_digest"],
                eligible_kinds=None if row["eligible_kinds"] is None else json.loads(row["eligible_kinds"]),
                activated_at=generation["activated_at"] if generation is not None else None,
                **({"provider": named["provider"]} if "provider" in named else {}))


def worker_safety(store, control, worker_id, *, entries=None, locks=None, selector=None, settled=None, instance=None):
    """`settled` (`terminal_runs` of `bound_runs`), when given, is the one answer a caller asking about every
    worker read once (0G2 r3: `report` asked `run_states` once per worker, each a whole observation of the bound Runs).
    0GW: `instance` (`safety(store, control)`), when given, likewise: `report` read it once per worker and again for
    the switch check, fourteen whole-store reads of one snapshot on a twelve-worker pool."""
    from . import scheduler, worker_lock
    state = worker_state(store, worker_id)
    rows = scheduler.allocation_rows(store)
    allocations = [item for item in rows if item["worker_id"] == worker_id and item["allocation_state"] != "released"]
    if entries is not None:
        # 03T: the status read's bounded entry instants for each live
        # allocation's attempt (`attempts.execution_entry_instants`).
        allocations = [dict(item, **entries.get(item["assignment_id"],
                                                {"execution_runtime_since": None, "running_since": None, "exited_since": None}))
                       for item in allocations]
    # 03T: the last recorded release anchors "idle for" in read-only viewers;
    # absence stays absent rather than becoming a wall-clock guess.
    last_released = max((item["released_at"] for item in rows
                         if item["worker_id"] == worker_id and item["allocation_state"] == "released"
                         and item["released_at"]), default=None)
    bindings = outstanding_bindings(store, worker_id, settled=settled, operations=observer(control))
    instance = safety(store, control) if instance is None else instance
    # Until all attributed runtime/context evidence is settled, the broader
    # instance hold is conservative; another worker's activity cannot supply
    # a positive cessation fact for this one.
    idle = not allocations and not [item for item in instance["blockers"] if item != "no active execution stop fence"]
    reboot = idle and execution_state(store)["open"] is not None
    retire = reboot and state["closed"] and not bindings
    classification = "SAFE TO RETIRE" if retire else "SAFE TO REBOOT" if reboot else "ACTIVE" if allocations else "IDLE" if idle else "UNKNOWN"
    # 02Y: the locks that hold this worker out of new admissions, published
    # with reason, instant, actor and the unlock that releases each.
    held = worker_lock.published(worker_lock.locked(store, worker_id, locks),
                                 selector if selector is not None else worker_lock.selector_of(store))
    return dict(**state, locked=held, classification=classification, safe_to_reboot=reboot, safe_to_retire=retire,
                allocations=allocations, outstanding_bindings=bindings, blockers=instance["blockers"],
                job_revision=instance["job_revision"], runtime_revision=instance["runtime_revision"],
                pool=worker_pool_facts(store, worker_id), last_released_at=last_released)


def retire_worker(store, control, owner, *, operation_id, worker_id, ownership):
    actor = _owner(store, owner)
    operands = dict(action="retire", worker_id=worker_id, actor=actor, reason=None)
    signature = job_signature(WORKER_KIND, operands)
    found, result = store.replay(operation_id, signature, kind=WORKER_KIND)
    if found:
        return result
    with ownership.held():
        observed = worker_safety(store, control, worker_id)
        if not observed["safe_to_retire"]:
            bindings = ", ".join(row["job_id"] + "/" + row["role"] for row in observed["outstanding_bindings"])
            _refuse("worker is not safe to retire; wait or explicitly reassign settled bindings: " + bindings)
        if revision(control) != observed["runtime_revision"]:
            _refuse("runtime evidence changed before retirement")
        settled = terminal_runs(store, bound_runs(store, worker_id), observer(control))
        def perform(connection):
            if revision(store) != observed["job_revision"] or outstanding_bindings(store, worker_id, settled) or not worker_state(store, worker_id)["closed"]:
                _refuse("worker ownership changed before retirement")
            return dict(schema="baton.v12.worker-control/1", operation_id=operation_id, at=store._now(), **operands)
        return store.transact(operation_id, WORKER_KIND, signature, perform)


def switch_readiness(store, control, authority, instance_id, *, target=None, authority_store=None, settled=None, observed=None):
    """Evaluate an explicit same-instance target against retained owner facts.

    The target is a host-selected format/pool contract, not a transfer receipt.
    Cross-instance moves have no implementation and always remain blocked.
    """
    from . import schema, scheduler
    from ..authority import schema as authority_schema
    observed = safety(store, control) if observed is None else observed     # 0GW: `report` hands in its one read
    blockers = list(observed["blockers"])
    if target is None:
        blockers.append("no validated target selected")
    elif target.get("instance_id") != instance_id:
        blockers.append("cross-instance transfer is not supported; retain the original queue and stores")
    else:
        if target.get("job_schema") != schema.SCHEMA_VERSION or target.get("authority_schema") != authority_schema.SCHEMA_VERSION:
            blockers.append("target formats require explicit verified conversion")
        expected = dict(jobs=store.database, control=None if control is None else control.database, authority=authority_store)
        if authority_store is None or target.get("stores") != expected:
            blockers.append("target does not retain the original authoritative stores")
        try:
            validate_pool(store, target["pool"], target["principals"],
                          terminal_runs(store, bound_runs(store), observer(control)) if settled is None else settled)
        except (KeyError, ContractRefusal, TypeError, ValueError):
            blockers.append("target pool is missing or incompatible with retained bindings")
        from ..worker_manager import provider_context
        for context in observed["contexts"]:
            try:
                invocation = provider_context.context_invocation_of(control, context["attempt_id"])
                profile = invocation["profile_digest"]
                provider_context.context_profile_of(control, profile)
                if target.get("context_profiles", {}).get(context["context_id"]) != profile:
                    raise ValueError("target profile differs")
            except (ContractRefusal, KeyError, TypeError, ValueError):
                blockers.append("target adapter/context compatibility requires qualification evidence: " + context["context_id"])
    return dict(ready_to_switch=not blockers, blockers=blockers, target=target,
                observed_at=observed["observed_at"], job_revision=observed["job_revision"], runtime_revision=observed["runtime_revision"])


def report(store, control, authority, instance_id, *, target=None, authority_store=None, jobs=None, entries=None, settled=None):
    from . import scheduler, request_acceptance, creation_requests, recovery_admission
    from .projection import status
    from .delegation import Unobserved
    # 02T: a composed read that already derived this store's Job documents
    # hands them in rather than paying a second whole-store derivation; the
    # standalone report keeps deriving its own, unobserved as before. Nothing
    # reads the embedded copy -- the composed document's own `jobs` member is
    # the one every viewer consumes -- so the handed-in documents are not
    # duplicated into the report's serialization either.
    result = ({"jobs": jobs} if jobs is not None
              else status(store, Unobserved(), observed_at=store._now()))
    drain = drain_state(store)
    permits = authority.admission_permits(store.authority_uuid)    # rule B: this instance's identity (DB-9 item 6)
    pending = request_acceptance.pending(store)
    observations = {row["request_id"]: row for row in _records(store._connection, recovery_admission.HOLD)}
    recovery = [dict(row, status=observations.get(row["operation_id"])) for row in recovery_admission.pending(store)]
    # 0AP: the workers the pool has now -- the active generation's, and an older one's still holding a live
    # allocation -- never a worker a later generation removed.
    workers = sorted({row["worker_id"] for row in scheduler._required_workers(store)})
    from . import worker_lock
    locks = worker_lock.state(store)
    selector = worker_lock.selector_of(store) or _selector_in(instance_id)
    shown = {account: dict(record, unlock=worker_lock.published([record], selector)[0]["unlock"])
             for account, record in locks["accounts"].items()}
    # 05U: accounts paused for this instance, and the workers each pause holds.
    from . import account_pause
    pauses = account_pause.report(store, selector)
    logins = account_pause.login_report(store)  # owner ruling 2026-12-24: the workers that share one broker login
    # 0G2 r3: the bound Runs' terminality, read ONCE (`run_states` observes every bound Run) for every worker and
    # the switch check -- not once per worker. Outside any transaction, as `run_states` requires. 0H9: or handed in
    # (`settled`) by a warm whole read, which keeps each reused Run's answer (`reading.WarmReads.states`).
    if settled is None:
        settled = terminal_runs(store, bound_runs(store), observer(control))
    held = safety(store, control)       # 0GW: likewise read ONCE for the report, every worker and the switch check
    return dict(locks=dict(workers=locks["workers"], accounts=shown), paused_accounts=pauses["accounts"], instance_id=instance_id, observed_at=store._now(), drain=drain,
                stop=execution_state(store), pending_stops=pending_stops(store), safety=held,
                lossless_stop_history=_records(store._connection, LOSSLESS_KIND),
                pending_execution_resumes=pending_execution_resumes(store),
                execution_resume_answers=_records(store._connection, "instance.execution-resume-answer"),
                pending_lossless_stops=pending_lossless_stops(store), lossless_stop_answers=_records(store._connection, LOSSLESS_ANSWER),
                switch=switch_readiness(store, control, authority, instance_id, target=target, authority_store=authority_store,
                                        settled=settled, observed=held),
                requests=pending, creation_requests=creation_requests.pending(store), recovery_requests=recovery,
                permits=permits,
                **({} if jobs is not None else {"jobs": result["jobs"]}),
                workers=[dict(worker_safety(store, control, worker_id, entries=entries, locks=locks,
                                            selector=selector, settled=settled, instance=held), paused=pauses["workers"].get(worker_id, []),
                                 shared_login=logins.get(worker_id, []))
                         for worker_id in workers])


def _selector_in(instance_id):
    """The selector of the instance rooted at `instance_id`, if it is one (tools.instance.layout)."""
    candidate = os.path.join(str(instance_id), "instance.json")
    return candidate if os.path.isfile(candidate) else None


def summary(document, jobs_view=False):
    """Shared compact read-only presentation; no safety inference in viewers.

    0B2 (owner 2026-12-25): `jobs_view` -- the TUI header and the human Jobs list -- says NOTHING of pending creation
    requests (no line, no count): each is its Job's fact, on its row. The admission output counts and lists them."""
    held = document.get("admission_control")
    if held is None:
        return []
    if "unavailable" in held:
        return ["Admission control: unknown (owner evidence unavailable)"]
    drain = held["drain"]["open"]
    stop = held["stop"]["open"]
    creations = [] if jobs_view else held["creation_requests"]
    pending = len(held["requests"]) + len(creations) + len(held["recovery_requests"])
    lines = ["Admission: " + ("drained epoch " + str(drain["epoch"]) if drain else "open")
             + "; execution: " + ("stopped epoch " + str(stop["epoch"]) if stop else "open") + "; pending: " + str(pending),
             "Safe to stop: " + ("yes" if held["safety"]["safe_to_stop"] else "no/unknown")
             + "; ready to switch: " + ("yes" if held["switch"]["ready_to_switch"] else "no/unknown")]
    for worker in held["workers"]:
        lines.append(worker["worker_id"] + ": " + worker["classification"] + ("; closed" if worker["closed"] else "")
                     + "".join("; LOCKED " + ("(account " + one["target"] + ") " if one["scope"] == "account" else "")
                               + str(one["reason"]) + " (by " + str(one["actor"]) + " at " + str(one["at"])
                               + ("; unlock: " + one["unlock"] if one.get("unlock") else "") + ")"
                               for one in worker.get("locked") or ())
                     + "".join("; PAUSED (account " + str(one["account"]) + ")" for one in worker.get("paused") or ())
                     + "; outstanding bindings: " + str(len(worker["outstanding_bindings"])))
    for account, one in sorted(((held.get("locks") or {}).get("accounts") or {}).items()):
        lines.append("account " + account + ": LOCKED " + str(one["reason"]) + " (by "
                     + str((one.get("actor") or {}).get("participant")) + " at " + str(one["at"]) + ")"
                     + ("; unlock: " + one["unlock"] if one.get("unlock") else ""))
    for one in held.get("paused_accounts") or ():
        lines.append("account " + str(one["account"]) + ": PAUSED" + (" " + str(one["reason"]) if one.get("reason") else "")
                     + " (by " + str(one.get("actor")) + " at " + str(one["at"]) + ")"
                     + ("; resume: " + one["resume"] if one.get("resume") else ""))
    for request in held["requests"]:
        lines.append(request["request_id"] + ": " + request["state"])
    for request in creations:
        lines.append(request["request_id"] + ": " + ((request.get("hold") or {}).get("code") or request["state"]))
    for request in held["recovery_requests"]:
        lines.append(request["operation_id"] + ": " + ((request.get("status") or {}).get("state") or "accepted"))
    return lines
