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

from baton_v12 import command_line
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


def unresolved(status, *, worker_id=None, inert=None):
    """`blocking`'s findings: every phase of a durable status document that is, or may be, executing."""
    return blocking(status, worker_id=worker_id, inert=inert)[0]


def blocking(status, *, worker_id=None, inert=None, instance="<instance>"):
    """`(found, held)`: every phase of a durable status document that is, or may be, executing (`_unsettled`'s
    findings, said once per finding), and `held`, {stage_id: hold} of each such phase whose attempt is held for the
    owner's decision -- THE model answer (`job_observation.owner_holds`, its commands naming INSTANCE) that status and
    `job decisions` show, keyed by its raw stage id. A held phase this check settles (proved inert) is in neither."""
    found, held = [], {}
    for _job, _stage, said, hold in _unsettled(status, worker_id=worker_id, inert=inert, instance=instance):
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


def _unsettled(status, *, worker_id=None, inert=None, instance="<instance>"):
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
    """
    if type(status) is not dict or status.get("canonical") is not True \
            or type(status.get("jobs")) is not list:
        return [(None, None, "the status read does not describe every Job", None)]
    from tools import job_observation
    found = []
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
            if state not in SETTLED_STATES and not _execution_ended(stage) \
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
    return found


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
    from baton_v12 import exits
    argv = instance.own_argv(places, ["manager", "prepare-stop", "--operation-id", "<request-id>", "--reason", "<reason>"],
                             identity)
    return exits.exit(label, argv, "first fence every new stage reservation, the next phases of underway Runs included "
                      "(a drain holds only first dispatch); nothing running is cancelled", command_line.fill_of(argv))


def settle_refusal(status, places, *, why, again=None, identity=None, after_identity=None, worker_id=None, inert=None):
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
    text) pairs (None: said in prose); (4) after it, `resume_exits`. Every command is the instance's own executable
    (`places`, an `instance.layout`): steps 1-2 in the spelling the installed runtime speaks (`identity`), the resumes
    in the spelling of the runtime that serves after `again` (`after_identity`; None: this build). `why` ends the
    prose: what the refused command needs."""
    from baton_v12 import exits
    from tools import job_observation, owner_settlement
    order, running, held, settling = [], [], [], []

    def own(label, words, text):
        argv = instance.own_argv(places, words, identity)
        return exits.exit(label, argv, text, command_line.fill_of(argv))
    seen = []
    for job, stage, text, hold in _unsettled(status, worker_id=worker_id, inert=inert, instance=str(places["instance"])):
        if stage is None:
            settling.append(text)
            continue
        if any(stage is one for one in seen):
            continue
        seen.append(stage)
        label = ("Job " + str(job_observation.job_display(status, job) or job.get("job_id")) + " "
                 + str(job_observation.phase_name(stage, job)["name"]))
        worker = next((one.get("worker_id") for one in stage.get("allocations") or () if type(one) is dict
                       and one.get("allocation_state") in scheduler.LIVE_STATES and one.get("worker_id")), None)
        said = label + (" on worker " + worker if worker else "") + " (" + text + ")"
        if hold is not None:
            held.append(label + " (" + str(hold["reason"]) + ")")
            order += [dict(one, label="2. " + one["label"] + " " + label) for one in owner_exits(
                {hold["phase"]: hold}, lambda words: instance.spoken_argv(places, words, identity))]
            continue
        if job_observation.confirmed_running(stage):
            running.append(said)
            order.append(own("2. " + label, ["pool", "lock", worker, "--reason", "<reason>", "--operation-id",
                                             "<request-id>"],
                             "wait for " + label + " on worker " + worker + " to end, or move it off: when it can be "
                             "moved this lock's receipt prints its `run settle-attempt`; `pool unlock` the worker "
                             "after the step below") if worker else
                         exits.exit("2. " + label, None, "wait for " + label + " to end"))
            continue
        settling.append(said)
        attempt = stage.get("attempt_id")
        order.append(own("2. Settle " + label, owner_settlement.settle_words(
            job.get("job_id"), stage.get("kind") or job_observation.phase_name(stage, job)["name"], attempt,
            "<settle request-id>"), "settle " + label + "'s ended attempt through its original owners")
                     if type(attempt) is str and attempt else
                     exits.exit("2. Settle " + label, None, "wait for " + label + " to settle"))
    head = []
    if not (stop := _open(status, "stop")[1]):
        head = [prepare_stop_exit(places, identity),
                own("1. Confirm the stop", ["manager", "drain-status"],
                    "its stop epoch is open (a serving manager may answer prepare-stop only `accepted`)")]
    order = head + order
    for argv, text in again or [(None, "then run the refused command again")]:
        order.append(exits.exit("3. Again", argv, text, command_line.fill_of(argv or ())))
    known, drain = _open(status, "drain")
    order += resume_exits(places, after_identity, stop_epoch=stop["epoch"] if stop else "<stop epoch>",
                          drain_epoch=drain["epoch"] if drain else (None if known else "<drain epoch>"))
    named = "; ".join(([("still running: " + "; ".join(running))] if running else [])
                      + ([(job_observation.HELD_FOR_OWNER + ": " + "; ".join(held))] if held else [])
                      + ([("to settle: " + "; ".join(settling))] if settling else []))
    why += HELD_REMEDY if held else ""
    if stop:
        prose = ("execution stop epoch " + str(stop["epoch"]) + " is open (prepare-stop); " + named + ". " + why
                 + " Wait for each running attempt, or move it off, settle the rest, then run it again (the commands "
                 "below).")
    else:
        prose = ("not settled: " + named + ". " + why + " A drain alone does not settle it: admitted Runs still start "
                 "their next phases. In this order (the commands below): prepare-stop, wait for or move off each "
                 "running attempt and settle the rest, run it again, then resume.")
    return prose, order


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


def _inert_reader(document):
    """`attempts.execution_inert` over a read-only open of the control store."""
    from baton_v12.worker_manager import ControlStore, attempts

    def inert(stage):
        # Fails closed: a read this build cannot make proves nothing.
        try:
            with ControlStore.open_readonly(instance.settings(document)["BATON_V12_CONTROL_STORE"],
                                            incarnation="runtime-upgrade-check", clock=_now) as control:
                return attempts.execution_inert(control, stage["attempt_id"])
        except Exception:                                    # noqa: BLE001
            return False
    return inert


def _quiet(document, reader, *, worker_id=None, again=None):
    """The durable read, by THIS code, completes and shows nothing executing.

    It opens the stores read-only and composes the deployment exactly as the
    status reader does, so a store or a configuration this build cannot read
    refuses here rather than at the first start. 0BN: a refusal names the
    working order (`settle_refusal`; `again`, the refused command as (argv, text) pairs).
    """
    try:
        status = reader(instance.settings(document))
    except Exception as failure:                             # noqa: BLE001
        raise UpgradeRefusal(
            "this runtime cannot read the instance's stores and configuration ("
            + type(failure).__name__ + ": " + str(failure)[:400]
            + "); nothing was changed.") from failure
    if unresolved(status, worker_id=worker_id, inert=(inert := _inert_reader(document))):
        from baton_v12 import exits
        prose, order = settle_refusal(status, instance.layout(document["destination"]), worker_id=worker_id,
                                      inert=inert, again=again, identity=document.get("identity"),
                                      why="A runtime is replaced only when nothing is, or may be, executing. "
                                          "Nothing was changed.")
        raise exits.attach(UpgradeRefusal(prose), order)
    return status


def _upgrade_id(intent):
    """The completion key: the intent's own operands, not when it finished."""
    operands = {key: intent[key] for key in
                ("schema", "recorded_at", "destination", "from", "to",
                 "staging", "retired")}
    return "runtime-upgrade:" + hashlib.sha256(json.dumps(
        operands, sort_keys=True).encode("utf-8")).hexdigest()


def _completed(journal, upgrade_id):
    """The committed history record for this upgrade, if one was appended."""
    try:
        lines = journal.read_text().splitlines()
    except FileNotFoundError:
        return None
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue       # a torn final line is not a completion record
        if type(record) is dict and record.get("upgrade_id") == upgrade_id:
            return record
    return None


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
                policy.validate(document, batch, reader, again=again)
            else:
                _quiet(document, reader, again=again)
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
                _current_images(document, place, distro, image_reader, deployment=batch["after"][1], held=held)
            kept_all = False
            if batch:
                policy.validate(document, batch, reader, again=again)
            else:
                try:
                    _quiet(document, reader, again=again)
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
                        policy.validate(document, batch, reader, again=again)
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
            intent = {"schema": SCHEMA, "recorded_at": now(),
                      "destination": places["destination"],
                      "from": {"identity": document["identity"],
                               "runtime": dict(document["runtime"])},
                      "to": {"identity": said,
                             "runtime": {"files": source["files"],
                                         "digest": source["digest"]}},
                      **names}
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
        # Job 015: THE AUTHORITY STORE'S IN-PLACE STEP (10 -> 11), after the
        # stopped-and-settled checks and the durable intent, before the swap.
        # One transaction; a rerun finds it current and does nothing. From here
        # a runtime older than this one refuses the store, so an interruption
        # is finished by rerunning this upgrade, as for the swap below.
        # (A destination without an Authority store has nothing to step; the
        # durable read above is what refuses an instance missing its stores.)
        from baton_v12.authority import Authority
        stepped = Authority.upgrade_store_in_place(places["authority_store"],
                                                   expected_authority_uuid=document["authority_uuid"]) \
            if os.path.lexists(places["authority_store"]) else None
        if stepped:
            print("migrated   authority store schema %d -> %d in place" % stepped, file=stream)
        # ROLL FORWARD, each step only when the names say it has not happened.
        if _held_digest(places["distro"]) == old \
                and not os.path.lexists(intent["retired"]):
            os.rename(places["distro"], intent["retired"])
        if not os.path.lexists(places["distro"]) \
                and _held_digest(intent["staging"]) == new:
            os.rename(intent["staging"], places["distro"])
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
              + "; retired runtime kept at " + intent["retired"], file=stream)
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
