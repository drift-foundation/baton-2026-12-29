"""0G8: one owner request a serving manager performs between two sweeps, journalled in its Job store.

A command whose act belongs to the process serving the instance records what was asked under KIND + '.request';
the manager performs each unanswered one at its next pass (`queued`) and journals the outcome under the request's
own id + ':answer' (`answer`); the command reads it (`answer_of`). One request per `request_id`: the same request
again finds its row, other operands under that id are refused by the journal's signature. A request answered with a
refusal (an answer holding "refusal") is asked again under ':retry:N', so an exact repeat after a fix is performed.

`owner_settlement` and `tools.pool_apply` (0G8) journal through it. `owner_phase_start` journals the same shape with a
fence of its own inside each queue transaction (not folded in here).
"""
import json

from .. import instance_paths
from ..records import read_rows
from .store import job_signature

__all__ = ["answer", "answer_of", "enqueue", "queued"]


def enqueue(store, kind, request, *, answered=None):
    """REQUEST (a dict with its `request_id` and the `instance` selector it names) journalled under KIND, or the one
    already journalled; after a refusal, the next retry. Answers the request to wait on. ANSWERED reads a journalled
    answer as its owner does (default `answer_of`)."""
    queue = kind + ".request"
    read = answered or (lambda held: answer_of(store, held))
    request = instance_paths.journalled_request(store, request)
    original = store.transact(request["request_id"], queue, job_signature(queue, request), lambda _: request)
    held, retry = original, 0
    while (said := read(held)) is not None and "refusal" in said:
        retry += 1
        again = dict(original, request_id=original["request_id"] + ":retry:" + str(retry))
        held = store.transact(again["request_id"], queue, job_signature(queue, again), lambda _, again=again: again)
    return held


def answer_of(store, request):
    """The journalled answer of REQUEST, or None while the serving manager has not answered it."""
    record = store.operation_record(request["request_id"] + ":answer")
    return None if record is None else json.loads(record["result"])


def queued(store, kind):
    """Every unanswered request of KIND, oldest first; derived once per store change (`journal_memo`)."""
    from .projection_cache import journal_memo

    def derived(store):
        rows = read_rows(store._connection, "operations", columns=("result",),
                         equal=(("kind", kind + ".request"), ("state", "committed")), order=("rowid",))
        return [held for row in rows for held in [json.loads(row["result"])] if answer_of(store, held) is None]
    return journal_memo(store, "served_requests.queued:" + kind, derived)


def answer(store, kind, request, said):
    """Journal SAID as REQUEST's answer (once; an exact repeat replays)."""
    return store.transact(request["request_id"] + ":answer", kind + ".answer", job_signature(kind + ".answer", request),
                          lambda _: said)
