"""Raise or lower the CPU and memory caps of the Job's phases for their next attempts.

`job set-resources J --cpus [PHASE=]N --memory [PHASE=]SIZE --request-id ID` (Job 0DM, owner 2026-12-26). On the
Job's current Run (or --run R): its phases' NEXT attempts -- a held FAILED phase's `run start-phase` restart
included -- recorded durably and attributed to the authenticated owner (`resource_revisions.record`); refused while
an attempt of a named phase runs or is being launched, and above the caps of every worker eligible for the phase,
each refusal naming its exits. A Job with no Run is refused: its caps
are chosen by `job schedule --cpus/--memory`. An exact retry (same
request id and operands) replays its receipt.
"""
import argparse
import json
import sys

from baton_v12.job_manager import JobStore, resource_revisions, submission, worker_resources
from baton_v12.worker_manager import ControlStore, attempts
from tools import command_errors, instance, pool, stage_execution, stopped_settlement
from tools.manual_job import _owner_actor


def set_resources(selector_path, *, said, run, operation_id, clock):
    """Revise Run `run`'s caps; `said` is the command as typed (its exits')."""
    selected = instance.read(selector_path)
    instance.verify(selected)
    actor = _owner_actor(selected, selector_path)
    held = worker_resources.asked(said["cpus"], said["memory"])
    given = stage_execution.held_configuration(stopped_settlement._document(selected["deployment"]))
    if given["authority_uuid"] != selected["authority_uuid"]:
        raise command_errors.CommandRefusal("the instance's deployment belongs to another Authority")
    options = dict(authority_uuid=selected["authority_uuid"], incarnation="owner-set-resources", clock=clock)
    with JobStore.open(selected["job_store"], **options) as jobs:
        stages = submission.stages_of(jobs, run)
        named = worker_resources.resolved(held, [stage["kind"] for stage in stages])
        # Each phase's lane: the workers THE ONE ELIGIBILITY admits for it under the Run's bindings, whatever caps.
        eligible = {stage["kind"]: [worker_resources.lane_entry(one) for one in stage_execution.phase_workers(given, jobs, stage)]
                    for stage in stages if stage["kind"] in named}
        from baton_v12.job_manager.episodes import episodes_of
        runtimes = {}
        with ControlStore.open_readonly(selected["control_store"], incarnation="owner-set-resources", clock=clock) as control:
            for stage in stages:
                for episode in episodes_of(jobs, stage["stage_id"]):
                    found = attempts.attempt_runtime_of(control, episode["attempt_id"])
                    runtimes[episode["attempt_id"]] = None if found is None else found["execution_runtime"]
        receipt = resource_revisions.record(jobs, operation_id=operation_id, job_id=run, held=held, actor=actor,
                                            runtimes=runtimes, eligible=eligible, said=said)
        now = submission.execution_limits_of(jobs, run)
        return dict(receipt, next_attempt={kind: worker_resources.text(worker_resources.admitted(now, kind))
                                           for kind in receipt["caps"]})


def main(argv, *, clock=None, stream=None, job=None):
    from tools.job_manager import _utc_clock
    parser = command_errors.ArgumentParser(prog="baton-v12-stack job set-resources", description=__doc__.split("\n\n")[0])
    parser.add_argument("--instance", required=True)
    parser.add_argument("--job", required=True, metavar="R", help=argparse.SUPPRESS)
    pool.resources_arguments(parser, "the phase's next attempts' ", repeatable=True)
    command_errors.request_id(parser, dest="operation", required=True)
    args = parser.parse_args(argv)
    path = instance.selector_path(args.instance)
    said = dict(job=job or args.job, selector=path, run=args.job, cpus=args.cpus, memory=args.memory)
    receipt = set_resources(path, said=said, run=args.job, operation_id=args.operation,
                            clock=clock or _utc_clock())
    for kind, caps in sorted(receipt.get("next_attempt", {}).items()):
        print("resources " + kind + " " + caps + " for its next attempt", file=sys.stderr)
    print(json.dumps(receipt, sort_keys=True), file=stream or sys.stdout)
    return 0
