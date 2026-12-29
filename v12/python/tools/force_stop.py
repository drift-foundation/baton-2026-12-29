"""0FB (DEP-3a first rule, Job 0EI slice 7): `instance stop --force --reason TEXT --request-id O`.

The forced stop, in DEP-3a's order:

1. it journals a force-stop record in the Job store under its request id and, with it, the instance's execution stop
   epoch (`admission_drain.prepare_stop`; an epoch already open is adopted). That epoch refuses EVERY dispatch from
   then on, the next episode of an underway Run included (`admission_drain.require_execution` in the reservation and
   in every dispatch effect);
2. it stops this boot's manager and publisher through the stack's one stop (`stack.stop`), whose ownership check
   (`stack.ownership`) acts only on a process whose recorded incarnation -- boot id and kernel start time -- is of
   this boot;
3. it lists the instance's containers by their Authority label through the engine port (`oci.state_vector`) and, for
   each by its inspected id, first saves what only Docker holds (`oci.logs_vector`, appended to that attempt's log
   room as `engine.log`), then removes it (`oci.destroy_vector`);
4. it asks Docker again until none is left, so a create that raced step 1 is found and removed too;
5. it records each attempt whose records show it running (or its start journalled), and each attempt whose container
   it removed while running, as interrupted (`worker_manager.interruption`) with the cause, the reason, the actor and its evidence.

A replay of the same request id continues from the first step not yet done and records nothing twice; once the
force stop is done (its done record, written last) a replay prints that outcome and repeats nothing, and a replay after
execution was resumed is refused (it would remove the new work; a new force stop takes a new request id). Nothing is
removed that the stop has not identified by its inspected id and Authority label, nor before its logs are saved in
full. The refusals: Docker not answering (exits: start the engine, then the same command again), a container it could
not identify, read or remove, and a stack process the stop could not identify or signal (exit: the same command again
once it is dealt with). `first_start` is the same fact read by any first start: an attempt shown running whose
container Docker does not have is recorded interrupted, so an instance stopped by an earlier release reaches the same
state.
"""
import json
import os
import stat
import sys
import time
from pathlib import Path

from baton_v12 import exits
from baton_v12.worker_manager import interruption

KIND = "instance.force-stop"
# Written last, once every step is done: a replay finding it repeats nothing.
DONE = "instance.force-stop-done"
SCHEMA = "baton.v12.force-stop/1"
ENGINE = "docker"
# How often Docker is asked again before the stop says which containers it could not remove (with its exits).
ROUNDS = 10
ENGINE_LOG = "engine.log"
# Where a container's logs go when no attempt log room is recorded for it (under the instance's logs).
UNATTRIBUTED = "force-stop"
# THE engine start every refusal that could not ask Docker offers (`_unreachable`, `bound_under`).
START_DOCKER = ["sudo", "systemctl", "start", "docker"]


class ForceStopRefusal(Exception):
    """An operator-facing refusal of the forced stop; carries its exits."""


def epoch_operation(request_id):
    """The execution-stop epoch operation a force stop opens under its request id."""
    return KIND + "-epoch:" + request_id


def argv(places, reason, request_id, identity=None):
    """THE force stop's command line on the instance at PLACES (in the spelling IDENTITY speaks; None: this build)."""
    from baton_v12.command_line import option
    from tools import instance
    return instance.own_argv(places, ["stop", "--force", *option("--reason", reason), *option("--request-id", request_id)],
                             identity)


def again(places, reason, request_id):
    """THE `Again` exit: this same force stop, replayed by its request id."""
    return exits.exit("Again", argv(places, reason, request_id),
                      "run the same force stop again: it continues from the first step not yet done")


def main(taken, *, stream=sys.stdout):
    """`instance stop --force` as the stack parser hands it (`stack.main`)."""
    try:
        if not taken.force:
            raise ForceStopRefusal("--reason and --request-id belong to `instance stop --force`; a plain stop takes neither")
        if not taken.instance:
            raise ForceStopRefusal("a force stop journals into the instance's stores, so it needs --instance")
        if not (taken.reason or "").strip() or not taken.request_id:
            from baton_v12.command_line import fresh_request_id
            from tools import instance
            places = instance.layout(instance.read(taken.instance)["destination"])
            raise exits.attach(ForceStopRefusal("a force stop records why and replays by its request id; give both"),
                               [again(places, (taken.reason or "").strip() or "<reason>", taken.request_id or fresh_request_id())])
        return force_stop(taken.instance, reason=taken.reason, request_id=taken.request_id, stream=stream)
    except Exception as refusal:                             # noqa: BLE001 -- every refusal is printed with its exits
        from baton_v12.authority import Refusal
        from baton_v12.contracts import ContractRefusal
        from tools import instance, stack
        if not isinstance(refusal, (ForceStopRefusal, ContractRefusal, Refusal, instance.InstanceRefusal, OSError, ValueError)):
            raise
        stack._refused_with_exits(refusal, stream)
        return 2


def force_stop(selector_path, *, reason, request_id, stream=sys.stdout, engine_run=None, clock=None, stopper=None):
    """Steps 1-5 above on the installed instance SELECTOR_PATH names, through `stop_with`. `engine_run` is the engine
    capability (`tools.job_manager._engine_runner`), `stopper` the stack stop (`stack.stop`). Answers 0 once done."""
    from baton_v12.job_manager import JobStore
    from baton_v12.worker_manager import ControlStore
    from tools import instance, project_catalog
    from tools.job_manager import _utc_clock
    selector = instance.read(selector_path)
    instance.verify(selector)
    places = instance.layout(selector["destination"])
    owner = project_catalog._authenticate(selector, selector_path)
    clock = clock or _utc_clock()
    with JobStore.open(places["job_store"], authority_uuid=selector["authority_uuid"], incarnation="force-stop",
                       clock=clock) as jobs, \
            ControlStore.open(places["control_store"], incarnation="force-stop", clock=clock) as control:
        return stop_with(jobs, control, owner, places, reason=reason, request_id=request_id, stream=stream,
                         engine_run=engine_run, stopper=stopper)


def stop_with(jobs, control, owner, places, *, reason, request_id, stream=sys.stdout, engine_run=None, stopper=None):
    """Steps 1-5 above over the instance's open Job and control stores (JOBS, CONTROL), for the authenticated OWNER, at
    PLACES (`instance.layout`). Answers 0 once done (its `DONE` record written); otherwise refuses
    (`ForceStopRefusal`, with its exits)."""
    from baton_v12.command_line import fresh_request_id
    from baton_v12.job_manager import admission_drain
    from baton_v12.job_manager.store import job_signature
    from tools import stack
    from tools.job_manager import _engine_runner
    retry = again(places, reason, request_id)
    actor = admission_drain._owner(jobs, owner)
    journal = _journal(jobs, owner, actor, reason=reason, request_id=request_id,
                       signature=job_signature, drain=admission_drain)
    epoch = journal["record"]["epoch"]
    operands = dict(request_id=request_id, reason=reason, actor=actor)
    found, done = jobs.replay(DONE + ":" + request_id, job_signature(DONE, operands), kind=DONE)
    if found:
        print("already done: force stop " + request_id + " (epoch " + str(epoch) + ") recorded "
              + str(len(done["interrupted"])) + " attempt(s) interrupted, its last pass removed "
              + str(len(done["removed"])) + " container(s); nothing is repeated", file=stream)
        return 0
    opened = admission_drain.execution_state(jobs)["open"]
    if opened is None or opened["epoch"] != epoch:
        # Every unfinished request, a first run after a crash between its epoch and its journal included.
        raise exits.attach(ForceStopRefusal(
            "execution was resumed after force stop " + request_id + " (epoch " + str(epoch) + "); replaying it would "
            "remove the work started since; a new force stop takes a new request id"),
            [again(places, reason, fresh_request_id())])
    print(("replayed" if journal["replayed"] else "fenced  ") + " every dispatch: execution stop epoch " + str(epoch)
          + " (force stop " + request_id + ")", file=stream)
    unresolved = (stopper or stack.stop)(Path(places["state"]), stream=stream)
    interrupted = []

    def interrupt(attempt_id, saved=()):
        # Recorded at once (a container's right after its removal, with the place its logs were saved), so a retry
        # after a later failure keeps every locator: an attempt already recorded keeps its first record.
        if attempt_id is None or not _known(control, attempt_id):
            return
        held = interruption.of(control, attempt_id)
        recorded = interruption.record(control, attempt_id, why=interruption.FORCE_STOP, reason=reason, actor=actor,
                                       operation_id=request_id, evidence=evidence(control, places, attempt_id, saved))
        if recorded.get("request_id") == request_id and attempt_id not in interrupted:
            interrupted.append(attempt_id)
        print(("interrupted " if held is None else "already interrupted ") + attempt_id + " (" + recorded["cause"] + ")",
              file=stream)
    removed = remove_containers(control, places, jobs.authority_uuid, engine_run or _engine_runner,
                                request_id=request_id, retry=retry, stream=stream,
                                removed_one=lambda attempt_id, running, place: running and interrupt(attempt_id, [place]))
    for attempt_id in interruption.shown_running(control, started=True):
        interrupt(attempt_id)
    if unresolved:
        raise exits.attach(ForceStopRefusal(
            "the stack stop left a process it could not identify or signal (above); every container is removed and each "
            "attempt recorded interrupted, but this force stop is done only once that process is stopped"), [retry])
    jobs.transact(DONE + ":" + request_id, DONE, job_signature(DONE, operands),
                  lambda connection: dict(schema=SCHEMA, epoch=epoch, at=jobs._now(), removed=sorted(removed),
                                          interrupted=sorted(interrupted), **operands))
    print("stopped: no container of this instance is left; execution stays stopped (epoch " + str(epoch) + "); "
          "`status` shows each interrupted attempt with its exits (resume, replace, cancel)", file=stream)
    return 0


def _journal(jobs, owner, actor, *, reason, request_id, signature, drain):
    """Step 1: the force-stop record and its execution stop epoch, replayed by REQUEST_ID. The epoch names the
    instance by its Authority UUID (rule B, DB-9 item 6)."""
    operands = dict(request_id=request_id, reason=reason, actor=actor)
    found, record = jobs.replay(KIND + ":" + request_id, signature(KIND, operands), kind=KIND)
    if found:
        return dict(record=record, replayed=True)
    opened = drain.execution_state(jobs)["open"]
    if jobs.operation_record(epoch_operation(request_id)) is not None or opened is None:
        # The epoch's own operands are the existing stop epoch's (`prepare_stop`); its operation id replays it.
        epoch = drain.prepare_stop(jobs, owner, operation_id=epoch_operation(request_id), instance_id=jobs.authority_uuid,
                                   reason="force stop: " + reason)["epoch"]
    else:
        epoch = opened["epoch"]
    record = jobs.transact(KIND + ":" + request_id, KIND, signature(KIND, operands),
                           lambda connection: dict(schema=SCHEMA, epoch=epoch, at=jobs._now(), **operands))
    return dict(record=record, replayed=False)


def _engine(run, argv):
    """One engine call through the shared port (`oci.EnginePort`), answered by the reclaim's one rule for an engine
    that could not be asked (`job_manager._ReclaimAdapter._asked`: bounded, a fault is a status -1 answer)."""
    from baton_v12.contracts import ContractRefusal
    from baton_v12.worker_manager import oci
    from tools.job_manager import _ReclaimAdapter
    try:
        return _ReclaimAdapter(ENGINE, oci.EnginePort(run))._asked(argv)
    except ContractRefusal as refusal:                       # an answer the port refuses is no answer
        return {"status": -1, "stdout": "", "stderr": "the engine's answer was refused: " + str(refusal)}


def _vanished(answer, runtime_id):
    """Docker's own exact answer that RUNTIME_ID does not exist, the whole stderr and nothing looser: the daemon's
    `oci._vanished_after_listing` sentence, or the `Error: No such object: <id>` form some versions give an
    `inspect --type container` (`oci._ABSENT_FORMS`)."""
    from baton_v12.worker_manager import oci
    return oci._vanished_after_listing(ENGINE, answer, runtime_id) or (
        answer["status"] != 0 and answer.get("stderr") in ("Error: No such object: " + runtime_id,
                                                          "Error: No such object: " + runtime_id + "\n"))


def _unreachable(answer, retry, removed):
    return exits.attach(ForceStopRefusal(
        "Docker cannot be asked which containers this instance has (" + (answer["stderr"].strip()[:400] or "no answer")
        + "); dispatch is fenced (the stack stop's own lines above say what it stopped), "
        + ("nothing was removed yet" if not removed else "removed so far: " + ", ".join(sorted(removed)))),
        [exits.exit("Start Docker", START_DOCKER, "start the engine"), retry])


def listed(run, authority_uuid, retry, removed=()):
    """The inspected ids of this instance's containers (`oci.state_vector`, its Authority label), or the refusal."""
    found, answer = _listing(run, authority_uuid)
    if found is None:
        raise _unreachable(answer, retry, removed)
    return found


def _listing(run, authority_uuid):
    """(ids, answer) of `oci.state_vector`'s answer for this instance's Authority label; ids None when Docker could
    not be asked."""
    from baton_v12.worker_manager import oci
    answer = _engine(run, oci.state_vector(ENGINE, authority_uuid=authority_uuid))
    if answer["status"] != 0:
        return None, answer
    return [line.split()[0] for line in answer["stdout"].splitlines() if line.strip()], answer


def bound_under(run, authority_uuid, root):
    """Job 0JR: Docker's answer to whether any RUNNING container of this instance binds a place at or under ROOT (a
    worker's verifier-layout storage): (bound, unknown) -- the ids of those that do, and `id: why` of each one whose
    state or binds Docker does not settle (`identified`; a container Docker reports not running, `quiescent`, holds
    nothing live) -- or, when Docker cannot be asked, the sentence saying so with its plain action first."""
    from baton_v12 import instance_paths
    from tools import command_errors
    found, answer = _listing(run, authority_uuid)
    if found is None:
        return ("start Docker with " + command_errors.named(START_DOCKER) + " and start the instance again: Docker "
                "cannot be asked which containers this instance has (" + (answer["stderr"].strip()[:200] or "no answer")
                + ")")
    bound, unknown = [], []
    for runtime_id in found:
        container, why = identified(run, runtime_id, authority_uuid)
        if container is None:
            if why:
                unknown.append(runtime_id + ": " + why[:200])
        elif container["state"] == "quiescent":
            continue
        elif container["mounts"] is None:
            unknown.append(runtime_id + ": Docker did not report its binds")
        elif any(instance_paths.inside(root, one["source"]) for one in container["mounts"]):
            (bound if container["state"] == "running" else unknown).append(
                runtime_id if container["state"] == "running" else runtime_id + ": " + container["why"])
    return bound, unknown


def identified(run, runtime_id, authority_uuid):
    """(container, why) of one listed RUNTIME_ID: container is `{"attempt_id", "running", "state", "why", "mounts"}` only when its inspection
    names exactly this id (`oci._named_runtime`) and this instance's Authority label -- the attempt id from its
    `runtime_attempt_id` label or None, running, its state and why from its own `State.Running`
    (`oci._observed_runtime`), its binds as Docker reports them
    (`oci._observed_mounts`, None when unreadable); (None, None) when Docker says it is gone
    (`_vanished`); (None, why) when it could not be identified, so it is not removed."""
    from baton_v12.worker_manager import oci
    answer = _engine(run, oci.inspect_vector(ENGINE, runtime_id=runtime_id))
    if _vanished(answer, runtime_id):
        return None, None
    if answer["status"] != 0:
        return None, "its inspection failed (" + (answer["stderr"].strip()[:200] or "no answer") + ")"
    try:
        document = json.loads(answer["stdout"])
    except ValueError:
        document = None
    document = document[0] if type(document) is list and len(document) == 1 else document
    if type(document) is not dict or oci._named_runtime(document) != runtime_id:
        return None, "its inspection does not name exactly this container"
    labels = (document.get("Config") or {}).get("Labels") if type(document.get("Config")) is dict else None
    labels = labels if type(labels) is dict else {}
    if labels.get(oci.LABEL_PREFIX + "authority_uuid") != authority_uuid:
        return None, "its inspection does not carry this instance's Authority label"
    found = labels.get(oci.LABEL_PREFIX + "runtime_attempt_id")
    observed = oci._observed_runtime(document) or {"state": "uncertain", "why": "no state"}
    return dict(attempt_id=found if type(found) is str and found else None, running=observed["state"] == "running",
                state=observed["state"], why=observed["why"], mounts=oci._observed_mounts(document)), None


def remove_containers(control, places, authority_uuid, run, *, request_id, retry, stream, removed_one=None):
    """Steps 3 and 4: every container of this instance, identified, its logs saved in full first, removed; asked again
    until none; REMOVED_ONE(attempt id or None, was running, its log place relative to the instance) is called after
    each removal. Answers {container id: (attempt id or None, was running)} of the containers removed."""
    from baton_v12.worker_manager import oci
    removed, held = {}, {}
    for _ in range(ROUNDS):
        found = listed(run, authority_uuid, retry, removed)
        if not found:
            return removed
        for runtime_id in found:
            container, why = identified(run, runtime_id, authority_uuid)
            if container is None:
                if why:
                    held[runtime_id] = why
                continue
            attempt_id = container["attempt_id"]
            logs = _engine(run, oci.logs_vector(ENGINE, runtime_id=runtime_id))
            if _vanished(logs, runtime_id):
                continue
            if logs["status"] != 0:
                held[runtime_id] = "its logs could not be read (" + (logs["stderr"].strip()[:200] or "no answer") + ")"
                continue
            try:
                place = save_logs(control, places, attempt_id, runtime_id, logs, request_id=request_id)
            except OSError as failure:
                held[runtime_id] = "its logs could not be saved (" + (failure.strerror or str(failure)) + ")"
                continue
            gone = _engine(run, oci.destroy_vector(ENGINE, runtime_id=runtime_id))
            if gone["status"] != 0 and not _vanished(gone, runtime_id):
                held[runtime_id] = "Docker did not remove it (" + (gone["stderr"].strip()[:200] or "no answer") + ")"
                continue
            held.pop(runtime_id, None)
            removed[runtime_id] = (attempt_id, container["running"])
            print("removed container " + runtime_id + (" of attempt " + attempt_id if attempt_id else "")
                  + "; its logs saved to " + place, file=stream)
            if removed_one is not None:
                removed_one(attempt_id, container["running"], place)
    left = listed(run, authority_uuid, retry, removed)
    if not left:
        return removed
    raise exits.attach(ForceStopRefusal("Docker still shows " + str(len(left)) + " container(s) of this instance after "
                                        + str(ROUNDS) + " rounds, none removed unidentified or before its logs were "
                                        "saved: " + "; ".join(one + ": " + held.get(one, "not removed yet") for one in left)),
                       [retry])


def room(control, places, attempt_id):
    """ATTEMPT_ID's log room (`attempt_logs.AttemptLogs`, from its recorded provider selection) when it exists, else
    None."""
    from baton_v12.worker_manager import attempt_logs, model_attribution
    if attempt_id is None or not _known(control, attempt_id):
        return None
    selected = model_attribution.selection_of(control, attempt_id)
    logs_root = selected.get("logs_root") if isinstance(selected, dict) else None
    if not isinstance(logs_root, str):
        return None
    found = attempt_logs.AttemptLogs(root=logs_root, attempt_id=attempt_id).log_root
    return found if os.path.isdir(found) and not os.path.islink(found) else None


def save_logs(control, places, attempt_id, runtime_id, answer, *, request_id):
    """Append what Docker holds of RUNTIME_ID (its `docker logs` ANSWER) to its attempt's room (`ENGINE_LOG`), or,
    with no room, to the instance's `UNATTRIBUTED` place; answers the place relative to the instance. Only a regular
    file with no other link is written (a FIFO or device there refuses at once, never blocks; a hard link to another
    file is never written through), and in full (`attempt_log_format.write_all`), or OSError."""
    from baton_v12.attempt_log_format import write_all
    held = room(control, places, attempt_id)
    if held is None:
        held = os.path.join(places["logs"], UNATTRIBUTED)
        os.makedirs(held, mode=0o700, exist_ok=True)
        place = os.path.join(held, runtime_id + ".log")
    else:
        place = os.path.join(held, ENGINE_LOG)
    header = ("== docker logs of container %s, saved by force stop %s at %s (exit %d) ==\n"
              % (runtime_id, request_id, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), answer["status"]))
    body = header + answer["stdout"] + ("" if answer["stdout"].endswith("\n") or not answer["stdout"] else "\n") \
        + (("-- stderr --\n" + answer["stderr"] + ("" if answer["stderr"].endswith("\n") else "\n")) if answer["stderr"] else "")
    handle = os.open(place, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, 0o640)
    try:
        held = os.fstat(handle)
        if not stat.S_ISREG(held.st_mode) or held.st_nlink != 1:
            raise OSError("not a regular file with one link: " + relative(places, place))
        data = body.encode("utf-8", "replace")
        if write_all(handle, data) != len(data):
            raise OSError("a short write: " + relative(places, place))
    finally:
        os.close(handle)
    return relative(places, place)


def relative(places, place):
    """PLACE relative to the instance directory (rule B, DB-9: nothing stored names an absolute path); a place outside
    it is named by its file name only."""
    found = os.path.relpath(place, places["destination"])
    return os.path.basename(place) if found.startswith("..") else found


def evidence(control, places, attempt_id, saved=()):
    """The evidence an interrupted attempt points at, relative to the instance: its log room, and every place this
    force stop SAVED a container's logs of it (its room's `ENGINE_LOG`, or the `UNATTRIBUTED` place when it has
    none)."""
    held = room(control, places, attempt_id)
    found = {"attempt_log_room": relative(places, held)} if held is not None else {}
    if saved:
        found["engine_logs"] = sorted(set(saved))
    return found


def _known(control, attempt_id):
    from baton_v12.worker_manager import attempts
    try:
        return attempts.runtime_axes_of(control, attempt_id) is not None
    except Exception:                                        # noqa: BLE001 -- a label that names no attempt id
        return False


def first_start(control, *, run, places=None, stream=sys.stderr):
    """0FB (DEP-3a first rule): ANY first start, before its serving loop admits anything: each attempt whose records
    show it running (`interruption.shown_running`) and not yet recorded interrupted, whose runtime Docker answers it
    does not have -- its exact absence sentence (`_vanished`), nothing looser -- is recorded
    interrupted (`ABSENT_AT_START`). Covers a stop by an earlier release and a container removed by hand. Each line
    starts with `stack.FIRST_START`. Answers the attempt ids recorded."""
    from baton_v12.worker_manager import attempts, oci
    from tools import stack
    done = []
    for attempt_id in interruption.shown_running(control):
        if interruption.of(control, attempt_id) is not None:
            continue
        runtime_id = (attempts.runtime_axes_of(control, attempt_id) or {}).get("runtime_id")
        if not runtime_id:
            continue
        if not _vanished(_engine(run, oci.inspect_vector(ENGINE, runtime_id=runtime_id)), runtime_id):
            continue
        interruption.record(control, attempt_id, why=interruption.ABSENT_AT_START,
                            evidence=evidence(control, places, attempt_id) if places else {})
        print(stack.FIRST_START + "interrupted attempt " + attempt_id + ": its records show it running and Docker has no "
              "container " + runtime_id + "; `status` shows its exits (resume, replace, cancel)", file=stream, flush=True)
        done.append(attempt_id)
    return done
