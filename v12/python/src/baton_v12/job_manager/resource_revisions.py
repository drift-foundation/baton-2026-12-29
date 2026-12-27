"""0DM (owner 2026-12-26, DESIGN HOST-4a): an owner's revision of a Job's per-phase CPU and memory caps.

A Run's revision is one journalled, attributed operation (`KIND`, keyed by the Run) naming, for each phase it
changes, the whole caps that phase's NEXT attempts launch with and the ceiling they were checked against, and every
attempt of the Run, of any phase, reserved or launched before it (`before`): those keep the launch they were
composed with, exactly -- no container is resized, and a launch recomposed for an attempt (a restart, an
observation) is the launch it sealed. An attempt's caps are its Run's admitted request with every revision recorded
before it was reserved laid over it, in order (`overlaid`). The admitted request, and the submission and receipt it
came from, are never rewritten: exact replay returns them.

A Job with no Run gets its caps from `job schedule --cpus/--memory` only (owner 2026-12-26).
"""
from ..contracts import ContractRefusal

KIND = "job.set-resources"
# An attempt in one of these execution states is running (or may be): its phase is not revised under it.
EXECUTING = ("start-requested", "running", "cancel-requested", "stopping", "uncertain")
# An attempt in one of these has not started: reserved, it is being launched; unreserved, it is WAITING.
UNLAUNCHED = (None, "not-started")


def revisions(store, job_id):
    """Every committed revision of Run `job_id`, oldest first (the one per-Job journal reader)."""
    from .main_thread import _records
    return _records(store, KIND, job_id)


def _applying(store, job_id, attempt_id):
    return [one for one in revisions(store, job_id) if attempt_id is None or attempt_id not in one["before"]]


def overlaid(store, job_id, limits, attempt_id=None):
    """`limits` (a Run's admitted execution limits, `submission.admitted_execution_limits_of`) with its revisions laid
    over its per-phase caps: every revision for a status read and a next attempt (`attempt_id` None), else only those
    recorded before attempt `attempt_id` was reserved. `limits` itself when nothing applies."""
    held = _applying(store, job_id, attempt_id)
    if not held:
        return limits
    requested = dict(limits["requested"] or {})
    phases = dict(requested.get("worker_resources") or {})
    for one in held:
        phases.update(one["caps"])
    requested["worker_resources"] = phases
    return dict(limits, requested=requested)


def bound(store, job_id, kind, attempt_id, admitted):
    """The ceiling attempt `attempt_id` of phase `kind` launches under: that of the last revision of the phase
    recorded before it was reserved, else `admitted` (its stage's)."""
    for one in reversed(_applying(store, job_id, attempt_id)):
        if kind in one["caps"]:
            return one["bounds"][kind]
    return admitted


def _named(held, said):
    """A revision names at least one cap: one naming none is refused with its exit (it never clears recorded caps)."""
    if not held:
        from .. import exits
        from . import job_words
        raise exits.refusal("refused", "precondition", "`job set-resources` changes the caps it names and names none "
                            "here: give --cpus [PHASE=]N, --memory [PHASE=]SIZE or both",
                            [job_words.word_exit("name", job_words.set_resources(said["job"], said["selector"],
                             cpus=["<cpus>"], memory=["<size>"], run=said.get("run")), "name the caps to change")])


def _lower(said):
    from . import job_words
    return lambda kind: job_words.set_resources(said["job"], said["selector"], cpus=[kind + "=<cpus>"],
                                                memory=[kind + "=<size>"], run=said.get("run"))


def record(store, *, operation_id, job_id, held, actor, runtimes, eligible, said):
    """Record one owner revision of Run `job_id`'s caps, or replay the one already recorded under `operation_id`.

    `held` is the owner's caps (`worker_resources.asked`), resolved over the Run's stage keys and MERGED member by
    member over each phase's current caps: a revision changes only what it names. `runtimes` `{attempt_id:
    execution_runtime}` of the Run's attempts as the Worker Manager records them (absent: none); `eligible`
    `{phase: [caps]}`, the own caps of each worker eligible for the phase under the Run's bindings, judged by the one
    cap check (`creation.fit_one_worker`); `said` the command as typed (`job`, `selector`, `run`, `cpus`, `memory`),
    for the exits. Decided inside the Job store's write transaction, where a live reservation
    (`scheduler.LIVE_STATES`) precedes its launch: refused, naming its exits, while an attempt of a named phase runs,
    may run or is being launched."""
    from .. import command_line, exits
    from . import creation, job_words, scheduler, submission, worker_resources
    from .episodes import episodes_of
    from .job_archive import STEPS
    from .store import job_signature
    _named(held, said)
    operands = dict(job_id=job_id, held=held, actor=actor)
    selector = said["selector"]

    def perform(connection):
        limits = submission.execution_limits_of(store, job_id)
        if limits["compatibility_generation"] < 3:
            raise ContractRefusal("refused", "precondition", "this Run was admitted before per-phase caps were "
                                  "recorded (generation " + str(limits["compatibility_generation"]) + "); its caps "
                                  "cannot be revised: schedule a new Run with --cpus/--memory")
        stages = submission.stages_of(store, job_id)
        requests = worker_resources.resolved(held, [stage["kind"] for stage in stages])
        before = []
        for stage in stages:
            for episode in episodes_of(store, stage["stage_id"]):
                attempt, runtime = episode["attempt_id"], runtimes.get(episode["attempt_id"])
                allocation = scheduler.allocation_of(store, attempt)
                reserved = allocation is not None and allocation["allocation_state"] in scheduler.LIVE_STATES
                live = episode["ended_state"] is None
                if live and stage["kind"] in requests and (runtime in EXECUTING or reserved and runtime in UNLAUNCHED):
                    doing = runtime if runtime in EXECUTING else "being launched"
                    again = job_words.set_resources(said["job"], selector, cpus=said.get("cpus"), memory=said.get("memory"),
                                                    run=said.get("run"), request=operation_id)
                    raise exits.refusal("refused", "precondition", f"attempt {attempt} of phase {stage['kind']} is "
                                        f"{doing}; caps change only between attempts, never under a running "
                                        f"container: let it end (or stop it), then run this command again",
                                        [job_words.word_exit("status", command_line.filled(STEPS["view"], job=said["job"], instance=selector),
                                                             "watch the attempt end"),
                                         job_words.word_exit("retry", again, "then revise the caps for its next attempt")])
                if not live or allocation is not None or runtime not in UNLAUNCHED:
                    before.append(attempt)
        caps = {kind: worker_resources.caps(dict(worker_resources.admitted(limits, kind), **request))
                for kind, request in sorted(requests.items())}
        creation.fit_one_worker({kind: eligible.get(kind, []) for kind in caps}, caps, lower=_lower(said), selector=selector)
        # The ceiling these caps were checked against, as admission records a stage's (`resource_bounds`): the next
        # attempts' launches carry it, and each worker still holds them to its own caps when reserved.
        bounds = {kind: worker_resources.lane_ceiling(eligible[kind]) for kind in caps}
        return dict(job_id=job_id, caps=caps, bounds=bounds, before=before, actor=actor, recorded_at=store._now())

    return store.transact(operation_id, KIND, job_signature(KIND, operands), perform)
