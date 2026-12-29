"""0FB (DEP-3a first rule, Job 0EI slice 7): an attempt INTERRUPTED because its runtime ended outside Baton.

Two acts end a runtime that way: `instance stop --force` (it removes every container of the instance, after saving
what only Docker holds), and any stop whose containers are gone at the next first start (a stop by an earlier release,
or the owner removing a container by hand). Either way the attempt's records show it running while Docker has no
container for it. This owner records that fact ONCE per attempt, in the control store, so every view offers the
owner's exits for it (`tools.job_observation.held_for_owner`: resume its session, replace the Run, cancel it).

A RECORD, NOT A SETTLEMENT. Nothing here changes an attempt axis, releases an allocation or returns a token: the
serving manager's own reconciliation observes the absent runtime (`attempts.OBSERVED_RUNTIME`) and the owner's exit
decides what comes next. Rule B (DB-9): the record holds no device, inode or absolute path -- evidence locators are
relative to the instance directory.
"""
from ..contracts.errors import refuse as _refuse
from . import attempts
from .store import manager_signature

KIND = "attempt.interrupted"
SCHEMA = "baton.v12.attempt-interrupted/1"
# The two causes, as status says them.
FORCE_STOP = "operator force stop"
ABSENT_AT_START = "runtime absent at first start"
CAUSES = (FORCE_STOP, ABSENT_AT_START)


def operation(attempt_id):
    """THE journal identity of ATTEMPT_ID's interruption: one per attempt, whichever act recorded it first."""
    return KIND + ":" + attempt_id


def record(store, attempt_id, *, why, reason=None, actor=None, operation_id=None, evidence=None):
    """Record ATTEMPT_ID interrupted, WHY being its cause (`CAUSES`), with the owner's REASON, ACTOR and request id
    (OPERATION_ID) of a force stop and its EVIDENCE (`{name: locator relative to the instance}`). Idempotent per
    attempt: an attempt already recorded keeps its first record (a replayed force stop, or a first start after one),
    which is answered."""
    if why not in CAUSES:
        _refuse("an interruption cause is one of " + ", ".join(CAUSES))
    held = of(store, attempt_id)
    if held is not None:
        return held
    operands = {"attempt_id": attempt_id}  # the attempt alone: a second act on it replays the first record

    def perform(connection):
        return dict(schema=SCHEMA, attempt_id=attempt_id, cause=why, at=store._now(),
                    **({"reason": reason} if reason else {}), **({"actor": actor} if actor else {}),
                    **({"request_id": operation_id} if operation_id else {}), evidence=dict(evidence or {}))
    return store.transact(operation(attempt_id), KIND, manager_signature(KIND, operands), perform)


def of(store, attempt_id):
    """ATTEMPT_ID's interruption record, or None."""
    found, value = store.replay(operation(attempt_id), manager_signature(KIND, {"attempt_id": attempt_id}), kind=KIND)
    return value if found else None


def shown_running(store, *, started=False):
    """The attempts whose records show a started runtime not ended (`attempts.inbox_readable_attempts`), sorted; with
    STARTED also each attempt whose start is journalled (`start-requested`, or Job 0FE `uncertain`: its reply lost)
    and has no runtime id yet -- after a force stop removed every container, it can have none."""
    found = set(attempts.inbox_readable_attempts(store))
    if started:
        found |= {row["runtime_attempt_id"] for row in attempts._attempts(
            store, "WHERE runtime_id IS NULL AND execution_runtime IN (?, ?)", ("start-requested", "uncertain"))}
    return sorted(found)
