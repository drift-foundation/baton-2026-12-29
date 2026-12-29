"""Installed owner controls and read-only drain status."""
from tools import command_errors
from pathlib import Path
import argparse
import json
import os
import sys
from contextlib import ExitStack

from baton_v12.authority import Authority, Refusal
from baton_v12.contracts import ContractRefusal
from baton_v12.job_manager import JobStore, admission_drain
from baton_v12.worker_manager import ControlStore
from tools import instance, project_catalog

COMMANDS = ("drain-admissions", "resume-admissions", "drain-status", "prepare-stop", "lossless-stop", "resume-execution", "close-worker", "reopen-worker", "retire-worker")
# 02Y: new verbs served only under `pool`; no `manager` spelling ever existed.
POOL_ONLY = ("lock", "unlock")
# 0H4: likewise, served only under `instance`.
INSTANCE_ONLY = ("release-unstarted",)


def main(argv, *, stream=None, clock=None, prog=None, command=None):
    """`command` fixes the verb when the CLI rename table serves it under a new
    noun (`instance prepare-stop`, `pool close-worker`, 01L S6a); otherwise
    the verb is the first operand (`manager drain-admissions`)."""
    from tools.job_manager import _utc_clock
    from tools.fresh_attempt_ports import InstanceOwnership, instance_identity, DeploymentBinding
    parser = command_errors.ArgumentParser(prog=prog or "manager")
    if command is None:
        parser.add_argument("command", choices=COMMANDS)
    else:
        if command not in COMMANDS + POOL_ONLY + INSTANCE_ONLY:
            raise ValueError("no admission control verb named " + repr(command))
        parser.set_defaults(command=command)
    if command is None or command in ("close-worker", "reopen-worker", "retire-worker", "lock", "unlock"):
        parser.add_argument("worker_id", nargs="?", metavar="W")
    else:
        parser.set_defaults(worker_id=None)
    if command in ("lock", "unlock"):
        # 02Y: one worker, or every worker of one account across this instance's teams.
        parser.add_argument("--account", metavar="ACCOUNT",
                            help="lock or unlock every worker that delivers this account, including ones added later")
        parser.usage = ("%(prog)s [W] [--account ACCOUNT] --instance I " + ("--reason TEXT " if command == "lock" else "")
                        + "--request-id ID")
        parser.description = ("Name one worker W, or --account ACCOUNT for every worker of this instance that delivers "
                              "it (all teams and projects, and workers added later). "
                              + ("A locked worker gets no new admissions; running attempts finish. No broker or "
                                 "credential is touched." if command == "lock" else
                                 "Unlocking an account leaves a worker's own lock in place; nothing is recomposed."))
    else:
        parser.set_defaults(account=None)
    if command == "release-unstarted":
        parser.description = ("Under an open stop epoch (instance prepare-stop), release every attempt reserved but "
                              "never started: each is fenced so it can no longer start, its allocation is released and "
                              "its phase stays queued for a new attempt after resume-execution. A running attempt is "
                              "never touched, so lossless-stop then waits only for what runs.")
    parser.add_argument("--instance", required=True)
    command_errors.request_id(parser, dest="operation_id")
    parser.add_argument("--reason")
    parser.add_argument("--epoch", type=int)
    parser.add_argument("--target-file", help="explicit same-instance target format, stores, pool and context profiles")
    args = parser.parse_args(argv)
    stream = stream or sys.stdout
    clock = clock or _utc_clock()
    try:
        selector = instance.read(args.instance)
        instance.verify(selector)
        root = selector["destination"]
        paths = instance.layout(root)
        readonly = args.command == "drain-status"
        if args.command in ("lock", "unlock"):
            _lock_preflight(args)
        if not readonly and not args.operation_id:
            raise ValueError("retain an operation ID before dispatch and supply --request-id")
        owner = None if readonly else project_catalog._authenticate(selector, args.instance)
        with ExitStack() as stack:
            authority = stack.enter_context((Authority.open_readonly if readonly else Authority.open)(paths["authority_store"], expected_authority_uuid=selector["authority_uuid"]))
            jobs = stack.enter_context((JobStore.open_readonly if readonly else JobStore.open)(paths["job_store"], authority_uuid=selector["authority_uuid"], incarnation="admission-control", clock=clock))
            control = stack.enter_context(ControlStore.open_readonly(paths["control_store"], incarnation="admission-control", clock=clock))
            # Rule B (DB-9 item 6, Job 0EI slice 6): a control names its instance by its Authority UUID.
            common = dict(operation_id=args.operation_id, instance_id=selector["authority_uuid"])
            if args.command in admission_drain.EPOCH_REQUESTS:
                args.epoch = _epoch(args, jobs, paths, stream)
            if args.command == "release-unstarted":
                # Review r1: only the open epoch, never one another act's request id recorded.
                args.epoch = _epoch(args, jobs, paths, stream, recorded=False)
            if args.command == "drain-status":
                result = admission_drain.report(jobs, control, authority, root, authority_store=paths["authority_store"],
                    target=json.loads(Path(args.target_file).read_text()) if args.target_file else None)
            elif args.command == "release-unstarted":
                # 0H4: the selection is journalled under the request id (a replay answers it); each release is
                # `run settle-attempt`'s own act, after these stores close.
                from baton_v12.job_manager import owner_settlement
                holds = owner_settlement.unstarted_holds(jobs, control)
                selected = admission_drain.release_selection(jobs, owner, epoch=args.epoch, attempts=[
                    {key: one[key] for key in ("job_id", "phase", "attempt_id")} for one in holds
                    if one["hold"] in owner_settlement.RELEASED], **common)
                chosen = {one["attempt_id"] for one in selected["attempts"]}
                others = [dict({key: one[key] for key in ("job_id", "phase", "attempt_id", "hold")},
                               why=LATER if one["hold"] in owner_settlement.RELEASED else owner_settlement.HOLD_SAID[one["hold"]],
                               exits=owner_settlement.ordinary_exits(jobs, one) if one["hold"] == owner_settlement.INTEGRATION else [])
                          for one in holds if one["attempt_id"] not in chosen]
            elif args.command == "drain-admissions":
                result = admission_drain.drain_admissions(jobs, owner, reason=args.reason, **common)
            elif args.command == "resume-admissions":
                result = admission_drain.resume_admissions(jobs, owner, epoch=args.epoch, **common)
            elif args.command == "prepare-stop":
                from baton_v12.worker_manager import workspaces
                accepted = admission_drain.request_stop(jobs, owner, reason=args.reason, **common)
                identity = instance_identity(root)
                deployment = DeploymentBinding(root, identity=identity)
                ownership = InstanceOwnership.of(control, deployment.configuration(), identity=identity)
                try:
                    if jobs.operation_record(args.operation_id) is not None:
                        result = admission_drain.prepare_stop(jobs, owner, reason=args.reason, **common)
                    else:
                        with ownership.held():
                            result = admission_drain.prepare_stop(jobs, owner, reason=args.reason, **common)
                except workspaces.ManagerActive:
                    result = accepted
                if result.get("state") == "accepted":
                    result = _answered_later(result, paths)
            elif args.command == "lossless-stop":
                from baton_v12.worker_manager import workspaces
                accepted = admission_drain.request_lossless_stop(jobs, owner, epoch=args.epoch, **common)
                identity = instance_identity(root)
                deployment = DeploymentBinding(root, identity=identity)
                ownership = InstanceOwnership.of(control, deployment.configuration(), identity=identity)
                try:
                    result = admission_drain.lossless_stop(jobs, control, owner, epoch=args.epoch, ownership=ownership, **common)
                except workspaces.ManagerActive:
                    result = accepted
                except ContractRefusal as refusal:
                    admission_drain.answer_lossless_refusal(jobs, accepted, refusal)
                    raise
            elif args.command == "resume-execution":
                from baton_v12.worker_manager import workspaces
                accepted = admission_drain.request_resume_execution(jobs, owner, epoch=args.epoch, **common)
                identity = instance_identity(root)
                deployment = DeploymentBinding(root, identity=identity)
                ownership = InstanceOwnership.of(control, deployment.configuration(), identity=identity)
                try:
                    if jobs.operation_record(args.operation_id) is not None:
                        result = admission_drain.resume_execution(jobs, owner, epoch=args.epoch, **common)
                    else:
                        # 0E5: a refusal naming pending dispatch effects ends with this command again, which
                        # reconciles each settled effect first.
                        again = _again("resume-execution", _fresh(), paths, args.epoch, RESUME_AGAIN)
                        with ownership.held():
                            admission_drain.reconcile_effects(jobs, control)
                            result = admission_drain.resume_execution(jobs, owner, epoch=args.epoch, again=again, **common)
                except workspaces.ManagerActive:
                    result = accepted
                except ContractRefusal as refusal:
                    admission_drain.answer_lossless_refusal(jobs, accepted, refusal, kind="instance.execution-resume-answer")
                    raise
            elif args.command == "close-worker":
                result = admission_drain.close_worker(jobs, owner, operation_id=args.operation_id, worker_id=args.worker_id, reason=args.reason)
            elif args.command in ("lock", "unlock"):
                from baton_v12.job_manager import worker_lock
                selector_text = os.path.abspath(args.instance)
                target = dict(worker_id=args.worker_id, account=args.account, selector=selector_text)
                try:
                    if args.command == "lock":
                        result = worker_lock.lock(jobs, owner, operation_id=args.operation_id, reason=args.reason, **target)
                    else:
                        result = worker_lock.unlock(jobs, owner, operation_id=args.operation_id, **target)
                except ContractRefusal as refusal:
                    if refusal.code != "operation-collision":
                        raise
                    # 02Y R2: a reused id with different operands is a DISTINCT act: the
                    # same requested command with a fresh id, never a replayed one.
                    import uuid
                    raise ValueError("request id " + repr(args.operation_id) + " already recorded a different act; this "
                                     + args.command + " needs its own: `" + _requested(args, str(uuid.uuid4())) + "`") from None
            elif args.command == "reopen-worker":
                result = admission_drain.reopen_worker(jobs, owner, operation_id=args.operation_id, worker_id=args.worker_id)
            else:
                identity = instance_identity(root)
                deployment = DeploymentBinding(root, identity=identity)
                ownership = InstanceOwnership.of(control, deployment.configuration(), identity=identity)
                result = admission_drain.retire_worker(jobs, control, owner, operation_id=args.operation_id, worker_id=args.worker_id, ownership=ownership)
        if args.command == "release-unstarted":
            result = _release_unstarted(args, selected, others, paths, clock, stream)
        print(json.dumps(result, sort_keys=True), file=stream)
        return 0
    except (Refusal, ContractRefusal, OSError, ValueError, instance.InstanceRefusal) as exc:
        command_errors.diagnostic("refused: " + str(exc), file=stream)
        command_errors.print_exits(exc, sys.stderr if command_errors.active() else stream)
        return 2


# 0H4 (review r1): what a replayed release-unstarted says of an attempt its recorded selection does not hold.
LATER = ("not in this request's recorded selection (it was reserved after it): the same request id never releases "
         "it; run release-unstarted under a new request id")


def _release_unstarted(args, selected, left, places, clock, stream):
    """0H4: settle each attempt of SELECTED (`admission_drain.release_selection`) through `run settle-attempt`'s own
    act (`tools.owner_settlement.release_unstarted`). Each never-started hold it does not release (LEFT: an integration
    operation's, an unclaimed offer, one reserved after a replayed selection; `owner_settlement.HOLD_SAID`, `LATER`)
    and any attempt that could not be released refuse after the answer is printed, each with its exits, then this
    command again: under the same request id, or (review r2) a fresh one when a later reservation needs its own."""
    from baton_v12 import exits
    from tools import owner_settlement
    answer = owner_settlement.release_unstarted(instance.selector_path(args.instance), selected["attempts"],
                                                operation_id=args.operation_id, clock=clock)
    result = dict(answer, epoch=selected["epoch"], left=left)
    if not answer["refused"] and not left:
        return result
    print(json.dumps(result, sort_keys=True), file=stream)
    said = lambda one: "attempt " + one["attempt_id"] + " of Run " + one["job_id"] + ", phase " + one["phase"]
    named = ["could not release " + said(one) + ": " + one["message"] for one in answer["refused"]] + [
        said(one) + " is not released here: " + one["why"] for one in left]
    found = [one for held in answer["refused"] + left for one in held["exits"]]
    later = any(one["why"] == LATER for one in left)
    again = _again("release-unstarted", _fresh() if later else args.operation_id, places, selected["epoch"],
                   "then run it again under " + ("a new request id" if later else "the same request id"))
    raise exits.refusal("refused", "precondition", "; ".join(named), found + [again])


def _status_exit(places, text):
    """0CT: the human status read whose `Admission: ...; execution: stopped epoch N` line shows both epochs."""
    from baton_v12 import exits
    return exits.exit("Check", instance.own_argv(places, ["status"]), text)


def _answered_later(result, places):
    """0CT (2): a prepare-stop the serving manager answers later says so, and where its stop epoch shows."""
    said = ("accepted: the serving manager opens the stop epoch at its next pass; `status` then shows "
            "'execution: stopped epoch N', and lossless-stop / resume-execution take that epoch without --epoch")
    return dict(result, answer=said, exits=[_status_exit(places, "shows 'execution: stopped epoch N'")])


def _again(verb, request, places, epoch, text):
    """0CT, 0E5: THE `Again` exit of a control command: VERB under REQUEST (its request id) and EPOCH. 0E5 (review r2
    #2): a resume-execution refused over pending dispatch effects is retried under a FRESH id (`RESUME_AGAIN`), the
    CLI's and the serving manager's alike -- the refused one is answered, so the serving manager never takes it up."""
    from baton_v12 import exits
    retry = [*_named(verb), *command_errors.option("--operation-id", request), "--epoch", str(epoch)]
    return exits.exit("Again", instance.own_argv(places, retry), text)


# 0E5: what the fresh-id retry of a refused resume-execution says (`_again`).
RESUME_AGAIN = "then run it again under its own new request id: it reconciles each settled effect, then resumes"


def _fresh():
    import uuid
    return str(uuid.uuid4())


def _named(verb):
    """The words naming control VERB in a printed retry: its `manager` spelling (`instance.own_argv` speaks it in the
    runtime's), or (0H4, review r1) a verb with no old spelling under its own noun."""
    return ["instance", verb] if verb in INSTANCE_ONLY else ["manager", verb]


def _epoch(args, jobs, places, stream, *, recorded=True):
    """0CT (owner 2026-12-25, no dead ends): the epoch lossless-stop, resume-execution or resume-admissions acts on.

    A request id that already recorded one replays under it; an omitted --epoch takes the open one (stop epoch;
    drain epoch for resume-admissions) and says so. When none is open, or --epoch names another, the refusal says
    why and carries the commands that show the epoch and retry, as data."""
    from baton_v12 import exits
    # 0H4 (review r1): RECORDED False -- a command whose request id records no epoch of its own -- takes only the open one.
    recorded = admission_drain.recorded_epoch(jobs, args.command, args.operation_id) if recorded else None
    if recorded is not None:
        return recorded if args.epoch is None else args.epoch
    stop = args.command != "resume-admissions"
    opened = (admission_drain.execution_state if stop else admission_drain.drain_state)(jobs)["open"]
    what = "execution stop epoch" if stop else "admission drain epoch"
    if opened is not None and args.epoch in (None, opened["epoch"]):
        if args.epoch is None:
            command_errors.diagnostic("using the open " + what + " " + str(opened["epoch"]),
                                      file=sys.stderr)
        return opened["epoch"]
    retry = [*_named(args.command), *command_errors.option("--operation-id", args.operation_id)]
    if opened is not None:
        again = _again(args.command, args.operation_id, places, opened["epoch"], "run it under the open " + what)
        raise exits.refusal("refused", "precondition", what + " " + str(args.epoch) + " is not open; the open one is "
                            + str(opened["epoch"]), [again])
    shown = _status_exit(places, "shows 'execution: stopped epoch N'" if stop else "shows 'Admission: drained epoch N'")
    again = exits.exit("Again", instance.own_argv(places, retry), "then run it again; without --epoch it takes the open one")
    named = "" if args.epoch is None else " (" + str(args.epoch) + " is not open)"
    pending = admission_drain.pending_stops(jobs) if stop else []
    if pending:
        raise exits.refusal("refused", "precondition", "no " + what + " is open yet" + named + ": prepare-stop request "
                            + pending[0]["operation_id"] + " is accepted and the serving manager opens its epoch at "
                            "its next pass", [shown, again])
    if args.command in ("lossless-stop", "release-unstarted"):
        from tools.runtime_upgrade import prepare_stop_exit
        raise exits.refusal("refused", "precondition", "no " + what + " is open" + named + ": prepare a stop first",
                            [prepare_stop_exit(places, label="Prepare stop"), shown, again])
    raise exits.refusal("refused", "precondition", "no " + what + " is open" + named + ": "
                        + ("execution" if stop else "admission") + " is not held, so there is nothing to resume", [shown])


def _lock_preflight(args):
    """02Y: refusals before any store opens, each naming the pasteable command
    with the operator's own values (shell-quoted) and a fresh request id."""
    import shlex
    import uuid
    from baton_v12.job_manager import worker_lock
    from tools.account_command import NAME
    verb = args.command
    if not args.operation_id and (args.worker_id is None) == (args.account is None):
        raise ValueError("a " + verb + " is replayed by its request id: supply --request-id, and name exactly one "
                         "worker W or one --account ACCOUNT; the forms are in `"
                         + shlex.join([worker_lock.executable(), "pool", verb, "--help"]) + "`")
    if (args.worker_id is None) == (args.account is None):
        raise ValueError("name exactly one worker W or one --account ACCOUNT; the forms are in `"
                         + shlex.join([worker_lock.executable(), "pool", verb, "--help"]) + "`")
    if args.account is not None and not NAME.fullmatch(args.account):
        raise ValueError(repr(args.account) + " is not an account name (claude-NAME or codex-NAME); this instance's are "
                         "listed by `" + shlex.join([worker_lock.executable(), "account", "list", "--instance",
                                                     os.path.abspath(args.instance)]) + "`")
    target = [args.worker_id] if args.worker_id is not None else ["--account", args.account]
    if verb == "unlock" and args.reason is not None:
        raise ValueError("an unlock takes no --reason: `" + shlex.join(
            [worker_lock.executable(), "pool", "unlock", *target, "--instance", os.path.abspath(args.instance),
             "--request-id", args.operation_id or str(uuid.uuid4())]) + "`")
    if verb == "lock" and not (args.reason or "").strip():
        raise ValueError("a lock records why; give the reason as free text, e.g. `" + shlex.join(
            [worker_lock.executable(), "pool", "lock", *target, "--instance", os.path.abspath(args.instance),
             "--reason", "subscription exhausted", "--request-id", args.operation_id or str(uuid.uuid4())]) + "`")
    if not args.operation_id:
        raise ValueError("a " + verb + " is replayed by its request id; supply --request-id: rerun as `"
                         + _requested(args, str(uuid.uuid4())) + "`")


def _requested(args, request_id):
    """The operator's own lock/unlock, shell-quoted, under `request_id`."""
    import shlex
    from baton_v12.job_manager import worker_lock
    target = [args.worker_id] if args.worker_id is not None else ["--account", args.account]
    return shlex.join([worker_lock.executable(), "pool", args.command, *target, "--instance", os.path.abspath(args.instance),
                       *(["--reason", args.reason] if args.command == "lock" else []), "--request-id", request_id])


def _serving(jobs):
    """The instance directory of the serving manager's Job store (rule B, DB-9 item 6, Job 0EI slice 6): a pending
    request is answered against the instance that holds it, never at a place the request names."""
    from baton_v12 import instance_paths
    root = instance_paths.instance_of(jobs)
    if root is None:
        raise ContractRefusal("refused", "precondition", "the serving Job store " + str(jobs.database) + " is not an "
                              "instance's (<instance>/db/), so the requests it holds name no instance to answer for")
    return root


def answer_stop_requests(jobs, control):
    from tools.fresh_attempt_ports import InstanceOwnership, instance_identity, DeploymentBinding
    for held in admission_drain.pending_stops(jobs):
        root = _serving(jobs)
        path = instance.layout(root)["instance"]
        selector = instance.read(path)
        instance.verify(selector)
        owner = project_catalog._authenticate(selector, path)
        identity = instance_identity(root)
        if (str(jobs.database) != identity["job_store"] or str(control.database) != identity["control_store"]):
            raise ContractRefusal("refused", "precondition", "stop request belongs to another instance")
        deployment = DeploymentBinding(identity["root"], identity=identity)
        ownership = InstanceOwnership.of(control, deployment.configuration(), identity=identity)
        with ownership.held():
            admission_drain.prepare_stop(jobs, owner, operation_id=held["operation_id"],
                instance_id=jobs.authority_uuid, reason=held["reason"])


def answer_lossless_requests(jobs, control, *, resume=False):
    """Called by the serving owner between sweeps; success ends its loop."""
    from tools.fresh_attempt_ports import InstanceOwnership, instance_identity, DeploymentBinding
    for request in (admission_drain.pending_execution_resumes(jobs) if resume else admission_drain.pending_lossless_stops(jobs)):
        root = _serving(jobs)
        path = instance.layout(root)["instance"]
        selector = instance.read(path)
        instance.verify(selector)
        owner = project_catalog._authenticate(selector, path)
        identity = instance_identity(root)
        if str(jobs.database) != identity["job_store"] or str(control.database) != identity["control_store"]:
            raise ContractRefusal("refused", "precondition", "lossless stop request belongs to another instance")
        deployment = DeploymentBinding(identity["root"], identity=identity)
        ownership = InstanceOwnership.of(control, deployment.configuration(), identity=identity)
        try:
            if resume:
                with ownership.held():
                    admission_drain.reconcile_effects(jobs, control)
                    admission_drain.resume_execution(jobs, owner, operation_id=request["operation_id"],
                        instance_id=jobs.authority_uuid, epoch=request["epoch"],
                        again=_again("resume-execution", _fresh(), instance.layout(root), request["epoch"], RESUME_AGAIN))
            else:
                admission_drain.lossless_stop(jobs, control, owner, operation_id=request["operation_id"],
                    instance_id=jobs.authority_uuid, epoch=request["epoch"], ownership=ownership)
        except ContractRefusal as refusal:
            admission_drain.answer_lossless_refusal(jobs, request, refusal,
                kind="instance.execution-resume-answer" if resume else admission_drain.LOSSLESS_ANSWER)
        else:
            if not resume:
                return True
    return False
