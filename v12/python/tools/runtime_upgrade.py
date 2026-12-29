"""Upgrade a STOPPED installed instance's runtime in place. W386447.

`bootstrap` prepares a destination once and `instance.verify` refuses a runtime
that is not the one the selector recorded, so before this module the only way
to run a different build was a NEW destination -- new stores, so a Job held
for an owner's answer could not cross. This is the one supported, owner-run
act that replaces the one-folder runtime under a destination and keeps
everything else there: stores, Works, Jobs, lines, custody, configuration and
logs.

WHO RUNS IT. The NEW runtime, from where it was built:
`<built distro>/baton-v12-stack instance upgrade-runtime --instance <instance.json>
--distro <built distro>`. The code that checks the stores and composes the
deployment is therefore the code that will serve them; a frozen command must
BE the distro it installs.

WHAT IT REFUSES, before any effect: a selector whose installed runtime is not
the recorded one; a stack whose manager or publisher is live or unresolved
(`stack.admission` is held throughout, so no start can interleave); a durable
read, made by this code, that cannot be completed or shows any phase that is,
or may be, executing (`unresolved`); and a source runtime that is not a
frozen, self-contained bundle.

CRASH-SAFE BY A DURABLE INTENT. The new runtime is copied and verified under
a staging name first; then `runtime-upgrade.json` names both digests and both
names, and only then is the old runtime renamed aside and the new one renamed
in, and the selector republished. A rerun with the intent present rechecks
the stopped stack and the durable read, under the same lock, then rolls the
same steps forward and nothing else. Each finished upgrade is appended ONCE
to `runtime-upgrades.jsonl`, keyed by the intent's `upgrade_id`, so a rerun
after an interruption between that append and the intent's removal reuses the
committed record. The retired runtime is KEPT beside the destination, so the
previous build is still there to read. The destination's justfile is
rewritten in the spelling the new runtime serves (01L S6e).
"""
from contextlib import ExitStack, nullcontext
import datetime
import hashlib
import json
import os
import tempfile
from pathlib import Path

from baton_v12 import command_line, instance_paths
from baton_v12.job_manager import scheduler
from tools import instance, stack

SCHEMA = "baton.v12.runtime-upgrade/1"
INTENT = "runtime-upgrade.json"
HISTORY = "runtime-upgrades.jsonl"
# These workflow states need no additional cessation proof. Other states may
# also have ended execution, but require the correlated evidence below.
SETTLED_STATES = ("blocked", "queued", "awaiting-answer", "answered",
                  "changes-requested", "completed", "exceptional", "cancelled")
# And only when its recorded runtime, if one was ever attached, is gone. The
# execution axis is the durable one (`integration.runtime`); `quiescent` still
# names a container the serving runtime would have to manage, so it is not
# settled here.
SETTLED_RUNTIMES = ("not-started", "destroyed")
# Work 037: a held phase whose runtime the Worker Manager proves inert
# (`attempts.execution_inert`) and whose only live reservation is its own.
HELD_STATES = ("answering",)
# The only axis values that proof may settle: a fenced never-started attempt
# (`cancel-requested`), a stopped container (`quiescent`) or a destroyed one.
# `start-requested`, `running`, `stopping` and `uncertain` never are.
PROVEN_RUNTIMES = ("cancel-requested", "quiescent", "destroyed")


class UpgradeRefusal(Exception):
    pass


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(
        timespec="milliseconds").replace("+00:00", "Z")


def _names(destination, old, new):
    root = Path(destination)
    return {"staging": str(root / ("distro.upgrade-" + new[:16])),
            "retired": str(root / ("distro.retired-" + old[:16]))}


def _stopped(root):
    """Both supervisors absent or provably gone; anything else refuses."""
    for name, held in stack.serving(root)[:1]:
        raise UpgradeRefusal(
            "the " + name + " of this instance is " + held + "; a runtime "
            "is replaced only under a stopped stack. Stop it first; "
            "nothing was changed.")


def unresolved(status, *, worker_id=None, inert=None, carried=None):
    """`blocking`'s findings: every phase of a durable status document that is, or may be, executing. 0E5 DEPLOY
    RULE: with CARRIED (`carried_reader`), a records-only attempt's findings are carried, not refused (`carried`)."""
    return blocking(status, worker_id=worker_id, inert=inert, carried=carried)[0]


def carried(status, *, carried, worker_id=None, inert=None):
    """0E5 DEPLOY RULE (owner 2026-12-26, DESIGN): [{job_id, stage_id, phase, attempt_id, said}] of each attempt the
    walk finds unsettled that holds only records (CARRIED, `carried_reader`: `owner_settlement.records_only`), once:
    it moves with the store, and the new runtime settles it at its first start (`settle_carried`)."""
    from tools import job_observation
    kept, found = [], []
    _unsettled(status, worker_id=worker_id, inert=inert, carried=carried, kept=kept)
    for job, stage, said, _hold in kept:
        if stage is None:
            # Review r5 C-a: a record no attempt names (a context with no admitted use) moves as it is; nothing
            # settles it at first start (`settle_carried` takes attempts only).
            found.append(dict(job_id=None, stage_id=None, phase=None, attempt_id=None, said=said))
        elif stage["attempt_id"] not in [one["attempt_id"] for one in found]:
            found.append(dict(job_id=job.get("job_id"), stage_id=stage.get("stage_id"), attempt_id=stage["attempt_id"],
                              phase=stage.get("kind") or job_observation.phase_name(stage, job)["name"], said=said))
    return found


def blocking(status, *, worker_id=None, inert=None, instance="<instance>", carried=None):
    """`(found, held)`: every phase of a durable status document that is, or may be, executing (`_unsettled`'s
    findings, said once per finding), and `held`, {stage_id: hold} of each such phase whose attempt is held for the
    owner's decision -- THE model answer (`job_observation.owner_holds`, its commands naming INSTANCE) that status and
    `job decisions` show, keyed by its raw stage id. A held phase this check settles (proved inert) is in neither."""
    found, held = [], {}
    for _job, _stage, said, hold in _unsettled(status, worker_id=worker_id, inert=inert, instance=instance, carried=carried):
        found.append(said)
        if hold is not None:
            held[_stage.get("stage_id")] = hold  # 0BO: keyed by the raw stage id; `phase` is its display only
    return found, held


def owner_exits(held, argv=command_line.argv):
    """0BB: the exits of HELD (`blocking`), in order, each the `job_words.word_exit` of its words through ARGV (by
    default the installed command's, `command_line.argv`; `settle_refusal`: the instance's own executable)."""
    from baton_v12.job_manager import job_words
    return [job_words.word_exit(label, words, text, argv) for hold in held.values() for label, words, text in hold["exits"]]


# 0BB: the words a refusal blocked by a held attempt adds, before its exits.
HELD_REMEDY = " A held phase is settled only by one of its owner's exits (the commands below), never by waiting."


def _unsettled(status, *, worker_id=None, inert=None, instance="<instance>", carried=None, kept=None):
    """THE ONE WALK of `blocking`/`unresolved`/`settle_refusal`: (job, stage, what is said, hold) per finding, job and
    stage None for the document's own.

    Read from what the document actually publishes for each stage: its
    `state` and its recorded runtime's `execution_runtime`. A held phase
    (`awaiting-answer`, `answered`) whose runtime was destroyed is settled; a
    different phase label requires positive, coherent cessation and token-return
    evidence for its current attempt. A runtime still attached or a document
    that does not describe every Job is not settled. Shared by the
    upgrade and by the field launcher's guard before it stops anything.

    Work 037: `inert(stage)`, when given, is the Worker Manager's positive
    answer that the stage's current attempt is not executing and cannot start
    to while no manager serves (`attempts.execution_inert`). It settles a
    fenced never-started attempt's `cancel-requested` axis, and a held
    `answering` phase whose quiescent or destroyed runtime's only live
    reservation is its own attempt's. Without it nothing new is settled.

    0BB: `hold` is the phase's `job_observation.owner_hold` answer (its commands naming INSTANCE) when its attempt is
    held for the owner's decision or, 0BO, an open owner question asks about it (Preview first when its runtime is
    uncertain, then Answer), else None. Such a phase is never waited out: its state finding says "held for the
    owner's decision (<reason>)" and a refusal carries the hold's own exits.

    0E5 DEPLOY RULE (owner 2026-12-26, DESIGN): `carried(stage)`, when given (`carried_reader`), is the runtime
    owner's answer that the finding's attempt holds only records (`owner_settlement.records_only`); such a finding is
    not answered but appended to KEPT (when given): the move carries it and the new runtime settles it.
    """
    if type(status) is not dict or status.get("canonical") is not True \
            or type(status.get("jobs")) is not list:
        return [(None, None, "the status read does not describe every Job", None)]
    from tools import job_observation
    found, ended = [], set()
    for job in status["jobs"]:
        stages = job.get("stages") if type(job) is dict else None
        if type(stages) is not list:
            found.append((None, None, "a Job whose phases are not described", None))
            continue
        for stage in stages:
            stage = stage if type(stage) is dict else {}
            name = str(stage.get("stage_id") or "an unnamed phase")
            hold = job_observation.owner_hold(status, job, stage, instance=instance) if stage else None
            if worker_id is not None:
                allocations = stage.get("allocations")
                if not isinstance(allocations, list):
                    found.append((job, stage, name + " has no allocation history", hold))
                else:
                    for row in allocations:
                        if row["worker_id"] == worker_id and row["allocation_state"] in scheduler.LIVE_STATES:
                            found.append((job, stage, f"stage {name}, attempt {row['assignment_id']} has a {row['allocation_state']} allocation on {worker_id}", hold))
            state = stage.get("state")
            proven = inert is not None and _inert(stage, inert)
            said = name + " is " + job_observation.HELD_FOR_OWNER + " (" + str(hold["reason"]) + ")" if hold else None
            if proven or _execution_ended(stage):
                ended.add(stage.get("attempt_id"))
            if state not in SETTLED_STATES and not _execution_ended(stage) and not _never_started_settled(stage) \
                    and not (state in HELD_STATES and proven):
                found.append((job, stage, said or name + " is " + str(state), hold))
                continue
            runtime = stage.get("runtime")
            if runtime is None:
                continue
            axis = runtime.get("execution_runtime") if type(runtime) is dict \
                else None
            if axis not in SETTLED_RUNTIMES and not proven:
                found.append((job, stage, said or name + " (" + str(state) + ") has a runtime " + str(axis), hold))
    found = _safety_findings(status, found, ended)
    if carried is None:
        return found
    moved = [one for one in found if (one[1] and type(one[1].get("attempt_id")) is str and carried(one[1]))
             or (one[1] is None and str(one[2]).startswith(CONTEXT_RETENTION))]
    if kept is not None:
        kept += moved
    return [one for one in found if not any(one is other for other in moved)]


# 0E5: what a safety blocker's attempt with no phase reservation is said with (`_safety_findings`).
NO_PHASE = " (no phase reservation is recorded for it)"


# 0E5 DEPLOY RULE: a provider context is a control-store record; one no attempt's use names moves with the store.
CONTEXT_RETENTION = "context retention incomplete: "


# 0E5: the one safety blocker a refusal of unsettled work does not name: its own step 1 (prepare-stop) opens the fence.
NO_STOP_FENCE = "no active execution stop fence"


def _safety_findings(status, found, ended):
    """0E5 (Drift 2026-12-26, 01B; review r2 C-a): FOUND with every blocker `scheduler drain-status` lists (the status
    read's `admission_control.safety`, `_published_attempts`), none suppressed. An attempt FOUND already names keeps
    its finding and exits, its blockers said with it (a hold's reason too); any other attempt is its own finding under
    its Run and phase, settled by its `run settle-attempt` like any ended phase, or with no phase recorded said as it
    is; any other blocker said as it is (`settle_refusal` gives each such its generic exit). An attempt whose
    execution its phase proves ended (ENDED: `_execution_ended`, or proved inert) never refuses by itself -- its
    reservations are the hold the walk accepts (Work 037) -- but is named whenever anything else refuses."""
    safety = (status.get("admission_control") or {}).get("safety") if type(status.get("admission_control")) is dict else None
    if type(safety) is not dict:
        return found
    found, extra, quiet = list(found), [], []
    named = {}
    for index, (_job, stage, _said, _hold) in enumerate(found):
        if stage:
            # Review r3 EDGE: the FIRST finding of an attempt (a worker upgrade may name its stage twice), the one
            # `settle_refusal` renders.
            named.setdefault(stage.get("attempt_id"), index)
    jobs = {job.get("job_id"): job for job in status["jobs"] if type(job) is dict}
    attempts = _published_attempts(status, safety)
    for one in attempts:
        still = "still holds: " + "; ".join(one["blockers"])
        if one["attempt_id"] in named:
            job, stage, said, hold = found[named[one["attempt_id"]]]
            found[named[one["attempt_id"]]] = (job, stage, said + "; " + still,
                                               hold and dict(hold, reason=str(hold["reason"]) + "; " + still))
            continue
        said = "attempt " + one["attempt_id"] + " " + still
        if one["run"] is None:
            entry = (None, None, said + NO_PHASE, None)
        else:
            stage = dict(stage_id=one["stage_id"], kind=one["phase"], attempt_id=one["attempt_id"], work_id=one["work_id"],
                         blockers=one["blockers"])
            entry = (jobs.get(one["run"], {"job_id": one["run"], "stages": [stage]}), stage, said, None)
        (quiet if one["attempt_id"] in ended else extra).append(entry)
    held = {blocker for one in attempts for blocker in one["blockers"]}
    extra += [(None, None, blocker, None) for blocker in safety.get("blockers") or ()
              if blocker not in held and blocker != NO_STOP_FENCE]
    return found + extra + (quiet if found or extra else [])


# 0E5 (review r2 C-d): the attempt-bound safety blockers an installed runtime from before this change publishes only as
# sentences (`admission_drain.safety`), each with the attempt its identity names.
ATTEMPT_BLOCKERS = ("outstanding host preparation", "live or uncertain runtime", "unsettled resource use",
                    "unsettled allocation")


def _published_attempts(status, safety):
    """0E5: SAFETY's attempts as `admission_drain._held_attempts` gives them (attempt_id, blockers, run, work_id,
    stage_id, phase). A read from this change on publishes them; an installed runtime from before it publishes only its
    blocker sentences, so each is mapped by the identity it names: an attempt (`ATTEMPT_BLOCKERS`), a dispatch intent
    `instance.dispatch-intent:ACTION:ATTEMPT[:N]`, an offer `offer-ID` of attempt `attempt-ID` (`episodes`), and
    placed under the phase of STATUS that records that attempt (current or in its allocations)."""
    if type(safety.get("attempts")) is list:
        return safety["attempts"]
    held = {}
    # 0E5 (review r3 C-a): a context's attempt is the one its published use names (`safety.contexts`).
    uses = {one.get("context_id"): one.get("attempt_id") for one in safety.get("contexts") or () if type(one) is dict}
    for blocker in safety.get("blockers") or ():
        what, _, named = str(blocker).partition(": ")
        parts = named.split(":")
        attempt = (named if what in ATTEMPT_BLOCKERS else
                   uses.get(named) if what + ": " == CONTEXT_RETENTION else
                   "attempt-" + named[len("offer-"):] if what == "outstanding offer" and named.startswith("offer-") else
                   parts[2] if what == "unsettled dispatch" and len(parts) > 2 and parts[0] == "instance.dispatch-intent"
                   else None)
        if attempt:
            held.setdefault(attempt, []).append(blocker)
    places = {}
    for job in status["jobs"]:
        for stage in (job.get("stages") or ()) if type(job) is dict else ():
            if type(stage) is not dict:
                continue
            for attempt in [stage.get("attempt_id")] + [row.get("assignment_id") for row in stage.get("allocations") or ()
                                                        if type(row) is dict]:
                places.setdefault(attempt, dict(run=job.get("job_id"), work_id=stage.get("work_id"),
                                                stage_id=stage.get("stage_id"), phase=stage.get("kind")))
    nowhere = dict.fromkeys(("run", "work_id", "stage_id", "phase"))
    return [dict(attempt_id=attempt, blockers=blockers, **places.get(attempt, nowhere)) for attempt, blockers in held.items()]


def _open(status, control):
    """(known, open record) of admission control `control` (`stop`, `drain`) as the status read publishes it: known
    False when the read does not say, open None when none is open."""
    held = status.get("admission_control") if type(status) is dict else None
    if type(held) is not dict or type(held.get(control)) is not dict:
        return False, None
    return True, held[control].get("open")


def resume_exits(places, identity, *, stop_epoch, drain_epoch, selector=None):
    """0BN: THE ONE builder of the after-deploy resume steps, in order: `instance resume-execution` (when `stop_epoch`
    is given) then `scheduler resume` (when `drain_epoch` is given) -- an epoch, or a `<placeholder>` when it is only
    known later. Each carries its OWN request-id placeholder, so pasting both never makes one operation of two. The
    instance's own executable (`places`) in the spelling `identity` speaks (None: this build), naming the instance by
    `selector` (default: its layout's instance.json)."""
    from baton_v12 import exits
    found = []
    for wanted, verb, request, what in ((stop_epoch, "resume-execution", "<execution request-id>", "resume execution"),
                                        (drain_epoch, "resume-admissions", "<admissions request-id>", "resume admissions")):
        if wanted is None:
            continue
        argv = instance.own_argv(places, ["manager", verb, "--operation-id", request, "--epoch", str(wanted)], identity,
                                 selector)
        found.append(exits.exit("4. " + what.capitalize(), argv, "after it: " + what + (
            " under the epoch `scheduler drain-status` shows" + (", only if it shows one open" if verb ==
                                                                   "resume-admissions" else "")
            if command_line.placeholder(str(wanted)) else " under epoch " + str(wanted)), command_line.fill_of(argv)))
    return found


def prepare_stop_exit(places, identity=None, label="1. Prepare stop"):
    """0CT: THE ONE `instance prepare-stop` exit (a template: request id and reason are the owner's), on the instance
    at `places` in the spelling `identity` speaks (None: this build)."""
    from baton_v12.job_manager import admission_drain
    return admission_drain.prepare_stop_exit(instance.own_argv(
        places, ["manager", "prepare-stop", "--operation-id", "<request-id>", "--reason", "<reason>"], identity), label)


def wait_exit(places, identity, label, worker):
    """0BN step 2 for a running attempt LABEL (`settle_refusal`; Job 0DY S2 `instance export`): wait for it to end, or
    move it off its WORKER (`pool lock`, None: wait only), on the instance at `places` in the spelling `identity` speaks."""
    from baton_v12 import exits
    if not worker:
        return exits.exit("2. " + label, None, "wait for " + label + " to end")
    argv = instance.own_argv(places, ["pool", "lock", worker, "--reason", "<reason>", "--operation-id", "<request-id>"],
                             identity)
    return exits.exit("2. " + label, argv, "wait for " + label + " on worker " + worker + " to end, or move it off: when "
                      "it can be moved this lock's receipt prints its `run settle-attempt`; `pool unlock` the worker "
                      "after the step below", command_line.fill_of(argv))


def settle_exit(places, identity, label, job_id, phase, attempt):
    """0BN step 2 for an ended attempt LABEL (`settle_refusal`; Job 0DY S2 `instance export`): its `run settle-attempt`
    through its original owners (no attempt: wait for it to settle)."""
    from baton_v12 import exits
    from tools import owner_settlement
    if not (type(attempt) is str and attempt):
        return exits.exit("2. Settle " + label, None, "wait for " + label + " to settle")
    argv = instance.own_argv(places, owner_settlement.settle_words(job_id, phase, attempt, "<settle request-id>"), identity)
    return exits.exit("2. Settle " + label, argv, "settle " + label + "'s ended attempt through its original owners",
                      command_line.fill_of(argv))


def stop_head(places, identity=None):
    """0BN step 1, THE ONE pair (`settle_refusal`; Job 0DY S2 `instance export`): `instance prepare-stop` and its
    confirmation `manager drain-status`, on the instance at `places` in the spelling `identity` speaks."""
    from baton_v12 import exits
    argv = instance.own_argv(places, ["manager", "drain-status"], identity)
    return [prepare_stop_exit(places, identity),
            exits.exit("1. Confirm the stop", argv, "its stop epoch is open (a serving manager may answer prepare-stop "
                       "only `accepted`)", command_line.fill_of(argv))]


# 0E5: what a refusal says of a held phase it settles now and starts after the move (`_after_move`).
SETTLE_NOW = "settle now, start after the move"


def _after_move(hold):
    """0E5: HOLD's exits as (now, after the move): a hold offering `Settle` beside `Start` (`job_observation.act_exits`)
    keeps every exit but its Start for now, and starts after the move; any other hold keeps all of them now, so a
    Start that is its only settlement is never deferred past the move it blocks."""
    steps = [one[0] for one in hold["exits"]]
    if "Settle" not in steps or "Start" not in steps:
        return hold["exits"], []
    return [one for one in hold["exits"] if one[0] != "Start"], [one for one in hold["exits"] if one[0] == "Start"]


def settle_refusal(status, places, *, why, again=None, identity=None, after_identity=None, worker_id=None, inert=None,
                   carried=None):
    """0BN (field report 2026-12-25): THE ONE WORKING ORDER of a refusal for unsettled or running work -- deploy,
    `instance upgrade-runtime`, the forward `upgrade`, a worker image or adapter upgrade, a store conversion -- as
    (prose, exits).

    A drain is not a stop fence (docs/ADMISSION-DRAIN.md): admitted Runs still reserve workers for their next
    phases, so advice naming only `scheduler drain` can loop forever. The order is (1) `instance prepare-stop`, which
    fences every new stage reservation, internal continuations included, and cancels nothing, then `scheduler
    drain-status` to see its epoch (a serving manager may answer only `accepted`); (2) each attempt
    `job_observation.confirmed_running` says is running is "still running": wait for it, or move it off with `pool
    lock <worker>`; 0BB: a phase whose attempt is held for the owner's decision (`blocking`'s `held`) is never waited
    out: it is named apart "held for the owner's decision" with exactly its hold's owner exits (`owner_exits`, the
    commands status and `job decisions` show); every other unsettled phase (quiescent, ended) is named apart "to
    settle", with its `run settle-attempt` (the settlement checks are `unresolved`'s, unchanged); (3) `again`, the refused command as (argv,
    text) pairs (None: said in prose); (4) after it, `resume_exits`; (5) 0E5: the Start of each held phase settled
    now (`_after_move`: "settle now, start after the move"), on the runtime that serves after it. Every command is the instance's own executable
    (`places`, an `instance.layout`): steps 1-2 in the spelling the installed runtime speaks (`identity`), the resumes
    and step 5 in the spelling of the runtime that serves after `again` (`after_identity`; None: this build). `why` ends the
    prose: what the refused command needs. 0E5 DEPLOY RULE: with CARRIED (`carried_reader`), an attempt that holds
    only records is named apart, `CARRIED`, with no exit: the move carries it."""
    from baton_v12 import exits
    from tools import job_observation
    order, running, held, settling, later = [], [], [], [], []
    seen, unmapped = [], []
    kept = []
    for job, stage, text, hold in _unsettled(status, worker_id=worker_id, inert=inert, instance=str(places["instance"]),
                                             carried=carried, kept=kept):
        if stage is None:
            settling.append(text)
            unmapped.append(text)
            continue
        if any(stage is one for one in seen):
            continue
        seen.append(stage)
        label = ("Job " + str(job_observation.job_display(status, job) or job.get("job_id")) + " "
                 + str(job_observation.phase_name(stage, job)["name"])
                 # 0E5: a safety blocker's attempt (`_safety_findings`) need not be its phase's current one.
                 + (" attempt " + str(stage["attempt_id"]) if "blockers" in stage else ""))
        worker = next((one.get("worker_id") for one in stage.get("allocations") or () if type(one) is dict
                       and one.get("allocation_state") in scheduler.LIVE_STATES and one.get("worker_id")), None)
        said = label + (" on worker " + worker if worker else "") + " (" + text + ")"
        if hold is not None:
            # 0E5: a hold offering settle-attempt beside Start is settled now and started after the move: the stop
            # fences every Start's reservation until resume, and a Start belongs on the runtime that serves after it.
            now, moved = _after_move(hold)
            held.append(label + " (" + str(hold["reason"]) + ("; " + SETTLE_NOW if moved else "") + ")")
            order += [dict(one, label="2. " + one["label"] + " " + label) for one in owner_exits(
                {hold["phase"]: dict(hold, exits=now)}, lambda words: instance.spoken_argv(places, words, identity))]
            later += [dict(one, label="5. " + one["label"] + " " + label, text="after the move: " + one["text"])
                      for one in owner_exits({hold["phase"]: dict(hold, exits=moved)},
                                             lambda words: instance.spoken_argv(places, words, after_identity))]
            continue
        if job_observation.confirmed_running(stage):
            running.append(said)
            order.append(wait_exit(places, identity, label, worker))
            continue
        settling.append(said)
        attempt = stage.get("attempt_id")
        if type(attempt) is str and attempt and getattr(carried, "runtime_unprepared", lambda _: False)(stage):
            # 0EB: no settle that would refuse "requires recorded completed host preparation" is offered.
            from baton_v12.job_manager.owner_settlement import NO_SETTLEMENT_YET
            order.append(exits.exit("2. Settle " + label, None, NO_SETTLEMENT_YET))
            continue
        order.append(settle_exit(places, identity, label, job.get("job_id"),
                                 stage.get("kind") or job_observation.phase_name(stage, job)["name"], attempt))
    for text in unmapped:
        # 0E5 (review r3 C-a): what names no phase gets the command that resolves it (`_unmapped_exit`).
        order.append(_unmapped_exit(text, again))
    head = []
    if not (stop := _open(status, "stop")[1]):
        head = stop_head(places, identity)
    order = head + order
    for argv, text in again or [(None, "then run the refused command again")]:
        order.append(exits.exit("3. Again", argv, text, command_line.fill_of(argv or ())))
    known, drain = _open(status, "drain")
    order += resume_exits(places, after_identity, stop_epoch=stop["epoch"] if stop else "<stop epoch>",
                          drain_epoch=drain["epoch"] if drain else (None if known else "<drain epoch>"))
    order += later
    named = "; ".join(([("still running: " + "; ".join(running))] if running else [])
                      + ([(job_observation.HELD_FOR_OWNER + ": " + "; ".join(held))] if held else [])
                      + ([("to settle: " + "; ".join(settling))] if settling else [])
                      # 0E5 DEPLOY RULE: what holds only records is named, and moves with the store.
                      + ([(CARRIED + ": " + "; ".join(text for _job, _stage, text, _hold in kept))] if kept else []))
    why += HELD_REMEDY if held else ""
    if stop:
        prose = ("execution stop epoch " + str(stop["epoch"]) + " is open (prepare-stop); " + named + ". " + why
                 + " Wait for each running attempt, or move it off, settle the rest, then run it again (the commands "
                 "below)" + (", resume, then start each phase marked \"" + SETTLE_NOW + "\"." if later else "."))
    else:
        prose = ("not settled: " + named + ". " + why + " A drain alone does not settle it: admitted Runs still start "
                 "their next phases. In this order (the commands below): prepare-stop, wait for or move off each "
                 "running attempt and settle the rest, run it again, then resume"
                 + (", then start each phase marked \"" + SETTLE_NOW + "\"." if later else "."))
    return prose, order


# 0E5 DEPLOY RULE (owner 2026-12-26): what a refusal and the upgrade say of a records-only attempt.
CARRIED = "carried, settled by the new runtime at first start"


def _unmapped_exit(text, again):
    """0E5 (review r3 C-a): THE exit of a blocker that names no phase (`settle_refusal` step 2): an observation that
    changed or a read that did not describe everything is resolved by running the refused command again (`again`,
    its first command); a missing or unreadable owner store by restoring it, which no command here does -- said so,
    with the store it needs."""
    from baton_v12 import exits
    from baton_v12.job_manager import admission_drain
    if text.endswith(NO_PHASE):
        return exits.exit("2. Settle", None, text + ": " + admission_drain.NO_RESERVATION)
    if text.startswith(("durable owner storage is missing", "runtime and context evidence unavailable")):
        return exits.exit("2. Restore", None, text + ": no command here recreates an owner store; restore it "
                          "from the instance's snapshot beside it, then run this again")
    argv = (again or [(None, None)])[0][0]
    return exits.exit("2. Again", argv, text + ": run this again; it reads every owner's evidence anew",
                      command_line.fill_of(argv or ()))


def _inert(stage, inert):
    """The Worker Manager's inertness proof for this stage's current attempt,
    and no live reservation held by any other attempt."""
    attempt = stage.get("attempt_id")
    allocations = stage.get("allocations")
    runtime = stage.get("runtime")
    if not isinstance(attempt, str) or not attempt or type(allocations) is not list:
        return False
    if type(runtime) is not dict or runtime.get("execution_runtime") not in PROVEN_RUNTIMES:
        return False
    # A workspace token still activating is a launch in progress.
    token = ((stage.get("attempt_diagnostics") or {}).get("token") or {}) if type(stage.get("attempt_diagnostics")) is dict else {}
    activating = token.get("activating") if type(token) is dict else None
    if type(activating) is dict and activating.get("known") is True and activating.get("value") is True:
        return False
    for row in allocations:
        if type(row) is not dict or (row.get("allocation_state") in scheduler.LIVE_STATES and row.get("assignment_id") != attempt):
            return False
    return inert(stage) is True


def _never_started_settled(stage):
    """0E5: the stage's current attempt positively never started and is settled (`owner_settlement.never_started`'s
    settlement: no runtime id, its never-started axis terminal, cleanup complete, its own allocation released and no
    live one beside it). Nothing of it can execute; the phase concludes once execution resumes."""
    def mapping(value):
        return value if type(value) is dict else {}
    attempt, runtime, allocation = stage.get("attempt_id"), mapping(stage.get("runtime")), mapping(stage.get("allocation"))
    return (isinstance(attempt, str) and bool(attempt) and "runtime_id" in runtime and runtime["runtime_id"] is None
            and runtime.get("execution_runtime") in SETTLED_RUNTIMES and runtime.get("cleanup") == "complete"
            and allocation.get("assignment_id") == attempt and allocation.get("allocation_state") == "released"
            and all(type(row) is dict and row.get("allocation_state") not in scheduler.LIVE_STATES for row in stage.get("allocations") or ()))


def _execution_ended(stage):
    """Upgrade permission only; never release a reservation or admit a Start.

    A worker answer (including unable), missing report, or destroyed axis alone
    cannot establish this. Read the host's attempt-bound cessation and completion
    facts, and reject a stale observation paired with another allocation.
    """
    def mapping(value):
        return value if type(value) is dict else {}

    def known(row, key):
        fact = mapping(row.get(key))
        return fact.get("value") if fact.get("known") is True else None

    attempt = stage.get("attempt_id")
    runtime = mapping(stage.get("runtime"))
    diagnostic = mapping(stage.get("attempt_diagnostics"))
    execution = mapping(diagnostic.get("execution"))
    cause = mapping(diagnostic.get("cause"))
    runtime_id = runtime.get("runtime_id")
    if not isinstance(attempt, str) or not attempt or not isinstance(runtime_id, str) or not runtime_id:
        return False
    if diagnostic.get("attempt_id") != attempt or ("attempt_id" in runtime and runtime["attempt_id"] != attempt):
        return False
    if diagnostic.get("schema") != "baton.v12.attempt-failure-cause/1":
        return False
    if runtime.get("execution_runtime") != "destroyed" or known(execution, "execution_runtime") != "destroyed":
        return False
    if known(execution, "runtime_id") != runtime_id:
        return False
    if known(diagnostic, "completion") is not True:
        return False
    token = mapping(diagnostic.get("token"))
    if known(token, "returned") is False or known(token, "activating") is True:
        return False
    for bound in (known(execution, "token_bound_runtime_id"), known(token, "container"), known(diagnostic, "revoked_container")):
        if bound is not None and bound != runtime_id:
            return False
    allocation = mapping(stage.get("allocation"))
    allocations = stage.get("allocations")
    if allocation.get("assignment_id") != attempt or allocation.get("episode") != stage.get("episode"):
        return False
    if type(allocations) is not list or allocation not in allocations:
        return False
    for row in allocations:
        if type(row) is not dict or (row.get("allocation_state") in scheduler.LIVE_STATES and row.get("assignment_id") != attempt):
            return False
    if (known(cause, "runtime_id") == runtime_id and known(cause, "outcome") == "ceased-absent"
            and known(cause, "cessation") == "absent"):
        return True

    # Settlement proves absence and writer exclusion without changing the phase ending.
    proof = mapping(stage.get("settlement"))
    return (proof.get("runtime_id") == runtime_id
            and all(stage.get(key) is not None and proof.get(key) == stage[key]
                    for key in ("job_id", "work_id", "stage_id", "episode", "attempt_id"))
            and allocation.get("allocation_state") == "released"
            and allocation.get("worker_id") == proof.get("worker_id")
            and known(execution, "cleanup") == "retained"
            and known(token, "returned") is True and known(token, "activating") is False
            and known(token, "container") == runtime_id
            and proof.get("domain") is not None and proof["domain"] == known(diagnostic, "domain")
            and proof.get("generation") is not None and proof["generation"] == known(diagnostic, "generation")
            and all(row.get("allocation_state") == "released" for row in allocations))


def _control_reader(document, answer):
    """THE read-only question to the runtime owner of `document`'s instance: `answer(control, attempt_id)` over a
    read-only open of its control store, per stage. Fails closed: a read this build cannot make proves nothing."""
    from baton_v12.worker_manager import ControlStore

    def ask(stage):
        try:
            with ControlStore.open_readonly(instance.settings(document)["BATON_V12_CONTROL_STORE"],
                                            incarnation="runtime-upgrade-check", clock=_now) as control:
                return answer(control, stage["attempt_id"]) is True
        except Exception:                                    # noqa: BLE001
            return False
    return ask


def _inert_reader(document):
    """`attempts.execution_inert` over a read-only open of the control store."""
    from baton_v12.worker_manager import attempts
    return _control_reader(document, attempts.execution_inert)


def carried_reader(document):
    """0E5 DEPLOY RULE (owner 2026-12-26): `owner_settlement.records_only` -- the one classifier -- over a read-only
    open of the control store: whether a finding's attempt holds only records, so the move carries it. THIS code
    reads the stores (their schema is the same for an installed runtime from before this change), whatever runtime is installed."""
    from baton_v12.job_manager import owner_settlement
    reader = _control_reader(document, owner_settlement.records_only)
    # 0EB: and, asked by `settle_refusal`, whether a finding's attempt has a runtime but no completed preparation.
    reader.runtime_unprepared = _control_reader(document, owner_settlement.runtime_unprepared)
    return reader


def _quiet(document, reader, *, worker_id=None, again=None):
    """The durable read, by THIS code, completes and shows nothing executing.

    It opens the stores read-only and composes the deployment exactly as the
    status reader does, so a store or a configuration this build cannot read
    refuses here rather than at the first start. 0BN: a refusal names the
    working order (`settle_refusal`; `again`, the refused command as (argv, text) pairs). 0E5 DEPLOY RULE (review
    r5: every upgrade and replacement): an attempt that holds only records is carried, never refused; the
    replacement records it for the new runtime's first start (`carry`) only once it has succeeded (review r6).
    """
    try:
        status = reader(instance.settings(document))
    except Exception as failure:                             # noqa: BLE001
        raise UpgradeRefusal(
            "this runtime cannot read the instance's stores and configuration ("
            + type(failure).__name__ + ": " + str(failure)[:400]
            + "); nothing was changed.") from failure
    moved = carried_reader(document)
    if unresolved(status, worker_id=worker_id, inert=(inert := _inert_reader(document)), carried=moved):
        from baton_v12 import exits
        prose, order = settle_refusal(status, instance.layout(document["destination"]), worker_id=worker_id,
                                      inert=inert, again=again, identity=document.get("identity"), carried=moved,
                                      why="A runtime is replaced only when nothing is, or may be, executing. "
                                          "Nothing was changed.")
        raise exits.attach(UpgradeRefusal(prose), order)
    return status


# 0E5 DEPLOY RULE: THE journal of attempts a replacement carried, beside the instance (`carry`, `settle_carried`).
CARRIED_JOURNAL = "carried-attempts.jsonl"
# Job 0DY S4b: the attempts `instance import` carried, in the same lines. It describes this installation only, so it
# is never exported (DEP-3a R7) and a moved instance exports exactly as its dump did.
IMPORT_JOURNAL = "imports.jsonl"


def carried_journals(destination):
    """The journals the first start settles from (`settle_carried`), in order: a replacement's, then an import's."""
    return [Path(destination) / CARRIED_JOURNAL, Path(destination) / IMPORT_JOURNAL]


def journal(path, moved, *, by):
    """Append each attempt of MOVED ({job_id, stage_id, phase, attempt_id}) not yet in the journal at PATH, once, BY
    the replacement or import that carried it, and sync it."""
    known = {one.get("attempt_id") for one in _history(Path(path))}
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC, 0o644), "a") as appending:
        for one in moved:
            if one["attempt_id"] is not None and one["attempt_id"] not in known:
                known.add(one["attempt_id"])
                appending.write(json.dumps(dict({key: one[key] for key in ("job_id", "stage_id", "phase", "attempt_id")},
                                                by=by, recorded_at=_now()), sort_keys=True) + "\n")
        appending.flush()
        os.fsync(appending.fileno())


def records_only_attempts(document):
    """[{job_id, stage_id, phase, attempt_id}] of each attempt of the instance DOCUMENT names that still holds a
    worker allocation and holds only records (`owner_settlement.records_only`, THE classifier), and of each ended
    attempt whose cancellation cleanup owes only its workspace token (`token_owed`), read from its stores
    alone -- no configuration is composed and the host is not asked, so a moved instance answers on any host."""
    from baton_v12.job_manager import JobStore, owner_settlement
    from baton_v12.worker_manager import ControlStore
    places = instance.layout(document["destination"])
    with JobStore.open_readonly(places["job_store"], authority_uuid=document["authority_uuid"], incarnation="carry",
                                clock=_now) as jobs, \
            ControlStore.open_readonly(places["control_store"], incarnation="carry", clock=_now) as control:
        found = owner_settlement.unstarted_attempts(jobs, control)
        held = {one["attempt_id"] for one in found}
        found += [one for attempt, one in token_owed(jobs, control).items() if attempt not in held]
    return found


def token_owed(jobs, control):
    """{attempt_id: {job_id, stage_id, phase, attempt_id}} of each ended attempt of a cancelled Run whose cleanup
    still owes only its workspace token (`cancellation.cleanup_outstanding`, THE guard's report: its only hold
    `token`). Records alone: the workspace is a part of the instance tree, so the move carries it and the first
    start settles it through the owner's settlement, the act the guard's `run settle-attempt` exit runs."""
    from baton_v12.job_manager import cancellation
    found = {}
    for job_id in sorted(cancellation.fences_of(jobs)):
        report = cancellation.cleanup_outstanding(jobs, job_id, control) or {}
        for item in (report.get("cleanup") or {}).get("leftovers") or ():
            if item["holds"] == ["token"]:
                found[item["attempt_id"]] = dict(job_id=job_id, stage_id=item["stage_id"], phase=item["phase"],
                                                 attempt_id=item["attempt_id"])
    return found


def carry(document, status, *, by, worker_ids=(None,), reader=None, stream=None):
    """0E5 DEPLOY RULE (owner 2026-12-26; review r5: THE one step and printer of every replacement -- deploy's
    upgrade-runtime with its worker image and adapter upgrades, the forward upgrade through it, `pool upgrade-image`;
    review r6: taken only once the stack was found stopped and the replacement SUCCEEDED, so a refused or failed one
    schedules nothing): each attempt of STATUS that holds only records (`carried`, through
    `owner_settlement.records_only`, for each of WORKER_IDS) is appended once to `CARRIED_JOURNAL` (BY the
    replacement), so the new runtime settles it at its first start, and said once on STREAM. Answers what it
    carried."""
    reader, inert, moved, seen = reader or carried_reader(document), _inert_reader(document), [], set()
    for worker_id in worker_ids:
        for one in carried(status, carried=reader, worker_id=worker_id, inert=inert):
            if (one["attempt_id"] or one["said"]) not in seen:
                seen.add(one["attempt_id"] or one["said"])
                moved.append(one)
    journal(Path(document["destination"]) / CARRIED_JOURNAL, moved, by=by)
    for one in moved if stream is not None else ():
        print("carried    " + ("attempt " + one["attempt_id"] + " of Run " + str(one["job_id"]) + ", phase " + str(one["phase"])
                               + " (" + one["said"] + ")" if one["attempt_id"] else one["said"]) + ": "
              + (CARRIED if one["attempt_id"] else "records only, moved with the store as they are"), file=stream)
    return moved


def _upgrade_id(intent):
    """The completion key: the intent's own operands, not when it finished."""
    operands = {key: intent[key] for key in
                ("schema", "recorded_at", "destination", "from", "to",
                 "staging", "retired") if key in intent}
    return "runtime-upgrade:" + hashlib.sha256(json.dumps(
        operands, sort_keys=True).encode("utf-8")).hexdigest()


def _history(journal):
    """THE reader of the upgrade history JOURNAL: each committed record in order ([] when there is none)."""
    try:
        lines = journal.read_text().splitlines()
    except FileNotFoundError:
        return []
    found = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue       # a torn final line is not a completion record
        if type(record) is dict:
            found.append(record)
    return found


def _completed(journal, upgrade_id):
    """The committed history record for this upgrade, if one was appended."""
    return next((record for record in _history(journal) if record.get("upgrade_id") == upgrade_id), None)


def _running_is(distro):
    from tools import stack_command

    if stack_command.frozen():
        running = os.path.realpath(stack_command.executable())
        named = os.path.realpath(os.path.join(distro, "baton-v12-stack"))
        if running != named:
            raise UpgradeRefusal(
                "this command is " + running + " and the runtime to install is "
                + named + "; the new runtime installs itself, so the code that "
                "checks the stores is the code that will serve them.")


def _held_digest(place):
    try:
        return instance.manifest(place)["digest"]
    except instance.InstanceRefusal:
        return None


def _current_images(document, place, distro, read, deployment=None, wanted=None, held=()):
    """0AD: EVERY WORKER IMAGE THE UPGRADE LEAVES CONFIGURED CARRIES THE TARGET RUNTIME'S WORKER CODE: its pins
    (`installed_worker.runtime_pins`), or the worker-context unpacked beside `distro`. Without replacement images
    that is the current deployment's; with them (`deployment`, the prepared one) it is the images they select, so a
    plan whose own source is an older release is refused too. Any stale image refuses, before anything changes,
    carrying the steps that replace it in this upgrade as exits.

    0AS (owner ruling 2026-12-24): BUT A TEAM IMAGE IS HELD, NEVER REFUSED OR MOVED. A worker the upgrade keeps on
    its image (no `wanted` selection, or a row selecting its own image) whose stale image Baton did not build
    (`installed_worker.images_of`, the one classification) is returned as a hold on the target's rebuild reference:
    the upgrade goes on and the worker is NOT READY. `held` (worker ids) are not judged again in the prepared
    deployment."""
    from baton_v12 import exits
    from tools import installed_worker, pool, worker_image_install, worker_image_upgrade
    context = Path(distro).parent / "worker-context"
    images = installed_worker.images_of(document["destination"], distro,
                                        installed_worker.builds_of(wanted["source"] if wanted else None))
    if wanted is not None and deployment is None and os.path.isfile(document["deployment"]):
        # Rule 2: NO SELECTION MOVES A TEAM IMAGE ONTO ONE OF BATON'S -- it would lose the team's toolchain.
        lost = images.lost(pool.read_configuration(document["deployment"]), wanted["workers"])
        if lost:
            raise UpgradeRefusal(
                "the selection (--worker-images) moves " + ", ".join(row["worker"] + " from its team image "
                                                                    + row["from_image"] + " to Baton's image "
                                                                    + row["image"] for row in lost)
                + ", which lacks the team's toolchain; nothing was changed. Select each such worker at its own image "
                "(image = from_image: held NOT READY until its team image is rebuilt) or at its team image rebuilt "
                "on the release's reference")
    try:
        source = installed_worker.runtime_pins(distro)
    except worker_image_install.InstallRefusal as refusal:
        raise UpgradeRefusal(str(refusal) + "; nothing was changed. Rebuild that runtime.") from refusal
    if source is None and (context / "CONTEXT.json").is_file():
        source = context
    if source is None or (deployment is None and not os.path.isfile(document["deployment"])):
        return []
    current = pool.read_configuration(document["deployment"]) if deployment is None else deployment
    judged = current
    if deployment is None and wanted is not None:
        kept = {row["worker"] for row in wanted["workers"] if row["image"] == row["from_image"]}
        judged = dict(current, workers=[one for one in current["workers"] if one["worker_id"] in kept])
    elif held:
        judged = dict(current, workers=[one for one in current["workers"] if one["worker_id"] not in held])
    try:
        rows = installed_worker.stale(judged, source, read=read)
    except installed_worker.Unreadable as failure:
        raise UpgradeRefusal("a worker image cannot be read to compare its worker code with this runtime's ("
                             + str(failure)[:300] + "); nothing was changed. Restore the image, or replace it in "
                             "this upgrade with --worker-images") from failure
    holds = []
    if deployment is None:
        team = [row for row in rows if images.team(row["provider"], row["image"])]
        try:
            holds = [images.hold(row, wanted["source"] if wanted else None) for row in team]
        except installed_worker.Unreadable as failure:
            raise UpgradeRefusal(str(failure) + "; nothing was changed.") from failure
        rows = [row for row in rows if row not in team]
    if rows:
        raise exits.attach(UpgradeRefusal(
            ("the selected replacement images" if deployment is not None else "stale worker images") + ": "
            + worker_image_upgrade.stale_named(rows) + " -- each image's worker code is not this runtime's"
            + (", whatever source the selection names" if deployment is not None else
               ", and the selection (--worker-images) keeps them" if wanted is not None else
               ", and this upgrade selects no replacement images (--worker-images)")
            + " (an image Baton built moves; a team image alone is kept, NOT READY until rebuilt)"
            + "; nothing was changed. Replace them in this upgrade (the commands below)."),
            worker_image_upgrade.stale_exits(place, current, rows, distro=distro,
                                             installed=pool.read_configuration(document["deployment"])
                                             if deployment is not None else None))
    return holds


def upgrade(place, distro, *, stream, reader=None, identity_of=None, now=_now, worker_images=None, prior_reader=None,
            image_reader=None):
    """Replace the runtime under `place`'s destination with `distro`. `image_reader` reads one worker image's
    Baton files (`installed_worker.installed` from the engine by default)."""
    from tools import bootstrap, job_status

    reader = reader or job_status.read
    identity_of = identity_of or bootstrap._identity_of
    document = instance.read(place)
    places = instance.layout(document["destination"])
    intent_place = Path(places["destination"]) / INTENT
    from tools import adapter_policy_upgrade as policy
    from tools.fresh_attempt_ports import DeploymentBinding

    wanted = policy.selection(worker_images) if worker_images is not None else None
    # 0BN: the refused command, step 3 of a not-settled refusal's working order.
    again = [([str(Path(distro) / "baton-v12-stack"), "instance", "upgrade-runtime", "--instance", str(place), "--distro",
               str(distro), *(["--worker-images", str(worker_images)] if worker_images is not None else [])],
              "then run this upgrade again")]
    with stack.admission(Path(document["state"])), ExitStack() as guards:
        def publishing():
            guards.enter_context(DeploymentBinding(Path(places["destination"]))._publishing(runtime_upgrade=True))
        if wanted:
            publishing()
        if intent_place.exists():
            intent = json.loads(intent_place.read_text())
            if intent.get("schema") != SCHEMA \
                    or document["runtime"]["digest"] not in (
                        intent["from"]["runtime"]["digest"],
                        intent["to"]["runtime"]["digest"]):
                raise UpgradeRefusal(
                    str(intent_place) + " does not describe an upgrade of this "
                    "selector's runtime; it was left as it is.")
            # REVALIDATED, NOT INHERITED (review 2026-11-27 [1]): an interrupted
            # upgrade is finished only by the runtime it installs, under a
            # stack that is stopped NOW and stores that are settled NOW.
            if _held_digest(distro) != intent["to"]["runtime"]["digest"]:
                raise UpgradeRefusal(
                    str(intent_place) + " records an upgrade to runtime "
                    + intent["to"]["runtime"]["digest"][:16] + ", and "
                    + str(distro) + " is not that runtime; it was left as it "
                    "is.")
            _running_is(distro)
            _stopped(Path(document["state"]))
            batch = intent.get("workers")
            if intent.get("kept_all") and wanted is None:
                wanted = batch["request"]
                publishing()
            if (batch or {}).get("request") != wanted:
                raise UpgradeRefusal("retry the pending runtime upgrade with the original worker image selection")
            if batch:
                if policy.file_identity(batch) != intent.get("workers_digest"):
                    raise UpgradeRefusal("pending worker configuration digest differs")
                status = policy.validate(document, batch, reader, again=again)
            else:
                status = _quiet(document, reader, again=again)
            holds = intent.get("holds") or []
            print("resuming   the recorded upgrade "
                  + intent["from"]["runtime"]["digest"][:16] + " -> "
                  + intent["to"]["runtime"]["digest"][:16], file=stream)
        else:
            _running_is(distro)
            installed = _held_digest(places["distro"])
            if installed != document["runtime"]["digest"]:
                raise UpgradeRefusal(
                    "the runtime at " + places["distro"] + " is not the one "
                    "this instance records; nothing here upgrades a runtime it "
                    "cannot identify. Nothing was changed.")
            source = instance.manifest(distro)
            if source["digest"] == installed:
                if wanted:
                    policy.verify_completed(document, wanted, source["digest"])
                # 05O, 08X: AN UNCHANGED RUNTIME STILL GRANTS THE OWNER ITS
                # MISSING OWNER GRANTS, so a refusal can name this command as
                # its fix on an instance already running this runtime. A
                # missing grant is one Authority write, safe while it serves.
                bootstrap.grant_owner(places, document["authority_uuid"], stream=stream)
                print("unchanged  the instance already runs runtime "
                      + installed[:16], file=stream)
                return 0
            try:
                said = identity_of(Path(distro) / "baton-v12-stack", source,
                                   str(distro))
            except bootstrap.BootstrapRefusal as refusal:
                raise UpgradeRefusal(str(refusal)) from refusal
            _stopped(Path(document["state"]))
            # 0AS: a kept team image whose worker code is stale is held (NOT READY), never refused or moved.
            holds = _current_images(document, place, distro, image_reader, wanted=wanted)
            held = sorted(one["worker"] for one in holds)
            batch = policy.prepare(document, place, wanted, prior_reader=prior_reader, held=held, again=again) if wanted else None
            if batch:
                _current_images(document, place, distro, image_reader, deployment=policy.prepared(document, batch)[1], held=held)
            kept_all = False
            if batch:
                status = policy.validate(document, batch, reader, again=again)
            else:
                try:
                    # 0E5 DEPLOY RULE: what holds only records moves with the store (`carry`, once this succeeded).
                    status = _quiet(document, reader, again=again)
                except UpgradeRefusal as refusal:
                    # 0AS round 3 rule 3: A HOLD NEVER MAKES THE MOVE REFUSE. Changed instructions refuse a stored
                    # adapter; with a held worker and no --worker-images, every worker is kept at its image and its
                    # adapter recomposed (the held one unqualified), else the original refusal stands.
                    if not holds or wanted is not None:
                        raise
                    from tools import installed_worker, pool as configured
                    kept = policy.kept(configured.read_configuration(document["deployment"]),
                                       installed_worker.images_of(document["destination"], distro).context())
                    try:
                        batch = policy.prepare(document, place, kept, prior_reader=prior_reader, held=held, again=again)
                        status = policy.validate(document, batch, reader, again=again)
                    except UpgradeRefusal:
                        raise refusal from None
                    wanted, kept_all = kept, True
                    publishing()
            names = _names(places["destination"], installed, source["digest"])
            if os.path.lexists(names["retired"]):
                raise UpgradeRefusal(
                    "a retired runtime is already at " + names["retired"]
                    + "; it is left as it is and nothing was changed.")
            if os.path.lexists(names["staging"]):
                if _held_digest(names["staging"]) != source["digest"]:
                    raise UpgradeRefusal(
                        names["staging"] + " is there and is not this runtime; "
                        "it is left as it is and nothing was changed.")
            else:
                # For a batch, publish the fixed staging name only after a
                # complete copy. A killed copy cannot strand the next retry.
                copying = tempfile.TemporaryDirectory(prefix=".worker-upgrade-", dir=places["destination"]) if batch else nullcontext()
                with copying as temporary:
                    target = os.path.join(temporary, "distro") if temporary else names["staging"]
                    try:
                        bootstrap.copy_runtime(str(distro), target, made={})
                    except bootstrap.BootstrapRefusal as refusal:
                        raise UpgradeRefusal(str(refusal)) from refusal
                    if temporary:
                        if _held_digest(target) != source["digest"]:
                            raise UpgradeRefusal("staged runtime does not match the named build")
                        os.rename(target, names["staging"])
                if _held_digest(names["staging"]) != source["digest"]:
                    raise UpgradeRefusal(
                        "the runtime copied to " + names["staging"] + " does not "
                        "digest as " + str(distro) + "; nothing was replaced.")
            # 0EI S6 (C13): the intent names its places relative to the instance; a resume joins them with the
            # serving destination (an intent an earlier build wrote names them absolutely and is read as written).
            intent = {"schema": SCHEMA, "recorded_at": now(),
                      "from": {"identity": document["identity"],
                               "runtime": dict(document["runtime"])},
                      "to": {"identity": said,
                             "runtime": {"files": source["files"],
                                         "digest": source["digest"]}},
                      **{key: instance_paths.relative(places["destination"], one) for key, one in names.items()}}
            if batch:
                intent["workers"] = batch
                intent["workers_digest"] = policy.file_identity(batch)
            if holds:
                intent["holds"] = holds
            if kept_all:
                intent["kept_all"] = True
            intent["upgrade_id"] = _upgrade_id(intent)
            instance.publish(intent_place, intent)
            print("intent     " + str(intent_place), file=stream)
        old = intent["from"]["runtime"]["digest"]
        new = intent["to"]["runtime"]["digest"]
        staging = instance_paths.joined(places["destination"], intent["staging"])
        retired = instance_paths.joined(places["destination"], intent["retired"])
        # Job 0DY S5 (DEP-3a, Q7): no store is stepped in place; a runtime change that crosses a schema is a move.
        # ROLL FORWARD, each step only when the names say it has not happened.
        if _held_digest(places["distro"]) == old \
                and not os.path.lexists(retired):
            os.rename(places["distro"], retired)
        if not os.path.lexists(places["distro"]) \
                and _held_digest(staging) == new:
            os.rename(staging, places["distro"])
        if _held_digest(places["distro"]) != new:
            raise UpgradeRefusal(
                "the runtime at " + places["distro"] + " is not the recorded "
                "upgrade target after rolling forward; " + str(intent_place)
                + " is kept for the next attempt.")
        if batch:
            policy.publish(document, batch)
        # 0AS: THE HOLDS, recorded before the pool generation is re-derived below, so the generation the next start
        # activates carries them (`stage_execution._pool_with`) and no stage is bound to a held worker.
        from tools import installed_worker, worker_image_upgrade
        # 0AS round 3: Baton's images are recorded, so the next upgrade classifies them as this one did.
        installed_worker.images_of(places["destination"], places["distro"],
                                   installed_worker.builds_of(wanted["source"] if wanted else None)).remember()
        installed_worker.keep_holds(places["destination"], holds)
        for one in holds:
            print(worker_image_upgrade.hold_finding(place, one, places["command"]), file=stream)
        # 05C review R1: THE POOL GENERATION IS RE-DERIVED BY THE RUNTIME NOW
        # INSTALLED (this one): a worker's identity and cost tier are frozen
        # in its pool generation from the model catalog, so a new runtime may
        # mint a new pool document, and start refuses a configuration naming
        # the old generation. Idempotent: a rerun re-derives nothing.
        # A configuration this runtime cannot re-derive does not stop the
        # upgrade: start would name the same fault, and the fix is said here.
        from tools import pool as pools
        from tools.fresh_attempt_ports import DeploymentBinding as _Binding
        from baton_v12.contracts import ContractRefusal as _Refused
        from baton_v12.job_manager.model_catalog import CatalogRefusal as _Uncatalogued
        try:
            with (nullcontext() if wanted else _Binding(Path(places["destination"]))._publishing(runtime_upgrade=True)):
                pools.rederive(places["destination"], stream=stream)
        except (_Refused, _Uncatalogued, pools.PoolRefusal, ValueError, OSError) as refusal:
            print("pool      generation not re-derived (" + (getattr(refusal, "message", None) or str(refusal))
                  + "); after correcting it run `"
                  + command_line.own(["pool", "refresh", "--instance", places["instance"]], places["command"])
                  + "` before starting", file=stream)
            from tools import command_errors
            command_errors.print_exits(refusal, stream)
        # 05O, 08X: THE CONFIGURED OWNER GAINS each missing `OWNER_GRANTS`
        # capability -- the deployment scope and every existing Work's own --
        # and no other participant gains anything. Idempotent: a rerun finds
        # them held and writes nothing.
        bootstrap.grant_owner(places, document["authority_uuid"], stream=stream)
        current = instance.read(place)
        if current["runtime"]["digest"] != new:
            instance.publish(place, dict(current, identity=intent["to"]["identity"],
                                         runtime=dict(intent["to"]["runtime"])))
        # 01L S6e: THE DEPLOYED JUSTFILE IS REWRITTEN FOR THE RUNTIME NOW
        # INSTALLED, so `just start` and the rest keep working across the
        # command rename. Idempotent: a rerun rewrites nothing.
        bootstrap.rewrite_justfile(places, intent["to"]["identity"], stream)
        # 0E5 DEPLOY RULE (review r6): THE CARRIED ATTEMPTS ARE RECORDED NOW -- the stack found stopped and the
        # runtime (and the selected workers) replaced -- from the settled read above, before the completion record,
        # so an interruption here is finished by rerunning this upgrade; a refused upgrade recorded nothing.
        carry(document, status, by="upgrade-runtime", stream=stream,
              worker_ids=[None, *(row["worker"] for row in (wanted or {}).get("workers") or ())])
        # ONCE PER INTENT (review 2026-11-27 [2]): a record already committed
        # for this intent is the completion; only the intent's removal remains.
        journal = Path(places["destination"]) / HISTORY
        upgrade_id = intent.get("upgrade_id") or _upgrade_id(intent)
        if _completed(journal, upgrade_id) is None:
            torn = journal.exists() and journal.stat().st_size \
                and not journal.read_bytes().endswith(b"\n")
            receipt = dict(intent)
            if batch:
                receipt["workers"] = policy.receipt(batch)
            # Job 04F: an explicit 0644, not the umask's answer.
            with os.fdopen(os.open(journal, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC, 0o644), "a") as appending:
                appending.write(("\n" if torn else "") + json.dumps(
                    dict(receipt, upgrade_id=upgrade_id, completed_at=now()),
                    sort_keys=True) + "\n")
                appending.flush()
                os.fsync(appending.fileno())
        os.unlink(intent_place)
        print("upgraded   runtime " + old[:16] + " -> " + new[:16]
              + "; retired runtime kept at " + retired, file=stream)
        held = ", ".join(one["worker"] for one in holds) + " held on " + (
            "its team image" if len(holds) == 1 else "their team images") + " (NOT READY, above)"
        if intent.get("kept_all"):
            print("upgraded   every worker's policy, every image kept, " + held + "; start the stack with the new "
                  "runtime", file=stream)
        elif batch and holds:
            # Review r1: never "all upgraded" while a worker waits on its team image.
            print("upgraded   the selected worker policies and images, " + held + "; start the stack with the new "
                  "runtime", file=stream)
        elif holds:
            print("stores, Jobs and Runs unchanged, " + held + "; start the stack to serve them with the new runtime",
                  file=stream)
        elif batch:
            print("upgraded   all selected worker policies and images; start the stack with the new runtime", file=stream)
        else:
            print("stores, Jobs, Runs and configuration unchanged; start the stack "
                  "to serve them with the new runtime", file=stream)
        return 0


def carried_operation(attempt_id):
    """0E5: THE request id of the first-start settlement of one carried attempt, one per attempt: a restart, or a
    second replacement that carried it again, replays the same settlement and never settles twice."""
    return "first-start-" + hashlib.sha256(str(attempt_id).encode()).hexdigest()[:32]


def first_start(configuration, store, control, *, clock, stream):
    """0E5 DEPLOY RULE (review r6): THE serving manager's first-start pass, AFTER its acknowledgement and before its
    serving loop admits anything (the stop epoch still open): `settle_carried` through the normal lifecycle lock,
    which `instance start` has released by then, then `stack.FIRST_START_SETTLED`, the line `instance start` waits
    for before repeating the pass's lines on its own output (`stack.first_start`)."""
    done = settle_carried(configuration, store, control, clock=clock, stream=stream)
    print(stack.FIRST_START_SETTLED + (", ".join(attempt + " " + how for attempt, how in done) or "nothing carried"),
          file=stream, flush=True)
    return done


def settle_carried(configuration, store, control, *, clock, stream):
    """0E5 DEPLOY RULE (owner 2026-12-26, DESIGN): at the serving manager's start (`first_start`: after its
    acknowledgement, before it serves -- the stop epoch still open, execution not resumed) THIS runtime settles each attempt a
    replacement carried (`CARRIED_JOURNAL`, `carry`) with its own code: the owner never-started settlement
    (`tools.owner_settlement._perform`, the act `run settle-attempt` performs) under `carried_operation`'s request
    id, so a restart replays and settles each once, resuming from what an interrupted one committed
    (`owner_settlement.resuming`); an ended attempt of a cancelled Run whose cleanup owes only its workspace token
    (`token_owed`) is settled by the same act. An attempt that no longer holds only records (an owner settled it, or it launched)
    and no interrupted settlement of it is left to its owners. Each line starts with
    `stack.FIRST_START`, so `instance start` repeats it on its own output: one per attempt settled now; one it
    cannot settle with its refusal's exits -- it stays a held attempt status shows with them, never dropped.
    Answers [(attempt_id, "settled" | "replayed" | "refused" | "left")]."""
    import io
    from baton_v12.contracts import ContractRefusal
    from baton_v12.job_manager import owner_settlement as owner
    from tools import command_errors, owner_settlement
    if "state_root" not in configuration:
        return []
    places = instance.layout(Path(configuration["state_root"]).parent)
    done, seen = [], set()

    def say(text):
        for line in text.splitlines():
            print(stack.FIRST_START + line, file=stream, flush=True)
    owed = token_owed(store, control)
    for one in [line for path in carried_journals(places["destination"]) for line in _history(path)]:
        if one.get("attempt_id") in seen or not one.get("attempt_id"):
            continue
        seen.add(one["attempt_id"])
        operands = dict(job_id=one["job_id"], phase=one["phase"], attempt_id=one["attempt_id"],
                        operation_id=carried_operation(one["attempt_id"]))
        said = "carried attempt " + one["attempt_id"] + " of Run " + one["job_id"] + ", phase " + one["phase"]
        if store.operation_record(owner.identity(operands)) is not None:
            done.append((one["attempt_id"], "replayed"))
            continue
        if not (owner.records_only(control, one["attempt_id"]) or owner.resuming(store, operands) or one["attempt_id"] in owed):
            done.append((one["attempt_id"], "left"))
            continue
        try:
            owner_settlement._perform(places["instance"], operands, clock=clock)
        except Exception as failure:                         # noqa: BLE001 -- one attempt never stops the manager
            from baton_v12 import exits
            refused = failure if isinstance(failure, ContractRefusal) else exits.attach(
                RuntimeError(), [owner_settlement._retry_exit(operands, places["instance"])])
            shown = io.StringIO()
            command_errors.print_exits(refused, shown)
            say("not settled " + said + ": " + ("" if isinstance(failure, ContractRefusal) else type(failure).__name__ + ": ")
                + str(failure)[:400] + "\n" + shown.getvalue())
            done.append((one["attempt_id"], "refused"))
            continue
        say("settled    " + said + (" (ended; its cleanup owed only the workspace token)" if one["attempt_id"] in owed
                                         else " (never started)") + ", at this runtime's first start")
        done.append((one["attempt_id"], "settled"))
    return done
