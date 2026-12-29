"""Installed owner catalog commands (no services or Jobs are started).

baton-v12-stack catalog register-team --instance I --team UUID --name NAME --request-id OP
baton-v12-stack catalog register-project --instance I --project UUID --name NAME --team UUID --source PATH --request-id OP
baton-v12-stack catalog rename-project --instance I --project UUID --name NAME --request-id OP
baton-v12-stack catalog list-projects|list-teams --instance I
baton-v12-stack catalog show-project --instance I --project UUID

Retain a client-generated UUIDv4 and operation ID before dispatch; retry with
identical operands after a lost reply. Sources are exact absolute nominated_source
paths in the owner-controlled installed deployment, never arbitrary caller paths:
the deployment's own integration target, which every worker's source is cloned
from and which an instance with no worker also has (DESIGN DEP-0 item 5, Job 0ET),
or a configured worker's nominated_source. Any other source is refused with the
allowed ones as exits.
"""
from baton_v12 import instance_paths
from tools import command_errors
import argparse
import json
import os
from pathlib import Path
import stat
import sys

from baton_v12.authority import Authority, Refusal, catalog
from baton_v12.authority.catalog import _Owner
from baton_v12.contracts import ContractRefusal
from tools import instance
from tools.manual_job import _owner_actor


READS = ("list-projects", "list-teams", "show-project")
WRITES = ("register-team", "register-project", "rename-project")


HELP = {
    "list-projects": "List registered projects.",
    "list-teams": "List registered teams.",
    "show-project": "Show one registered project.",
    "register-team": "Register an owner-selected team.",
    "register-project": "Register a project and its nominated source.",
    "rename-project": "Rename a registered project.",
}


def _authenticate(selector, selector_path):
    actor = _owner_actor(selector, selector_path)
    places = instance.layout(selector["destination"])
    # The deployment supplies the allowed sources. Check its custody as well
    # as the selector/install-inputs custody checked by the shared owner gate.
    path = Path(places["deployment"])
    info = path.lstat()
    private_root = not Path(places["destination"]).stat().st_mode & 0o011
    if not stat.S_ISREG(info.st_mode) or info.st_uid != actor["uid"]:
        raise Refusal("catalog requires an owner-controlled installed deployment: " + str(path) + " must be a regular file "
                      "owned by this account; restore the installed deployment.json there, or install a new destination")
    if not private_root and info.st_mode & 0o022:
        raise Refusal("catalog requires an owner-controlled installed deployment: " + str(path) + " is writable by group "
                      "or others; fix it with `chmod go-w " + str(path) + "` and retry")
    document = instance_paths.load(path)
    if type(document) is not dict or type(document.get("workers")) is not list:
        raise Refusal("catalog requires installed worker source configuration")
    sources = set()
    named = [document.get("integration_target")]   # Job 0ET (DEP-0 item 5): workers come later
    for worker in document["workers"]:
        deployment = worker.get("deployment", {}) if type(worker) is dict else {}
        named.append(deployment.get("nominated_source") if type(deployment) is dict else None)
    for source in named:
        if type(source) is str and Path(source).is_absolute() and os.path.normpath(source) == source and Path(source).is_dir():
            sources.add(source)
    return _Owner(**actor, sources=tuple(sorted(sources)))


def main(argv=None, *, stream=None):
    parser = command_errors.ArgumentParser(prog="catalog", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for verb in READS + WRITES:
        sub = commands.add_parser(verb, help=HELP[verb])
        sub.add_argument("--instance", required=True)
        if verb in WRITES:
            command_errors.request_id(sub, dest="operation_id", required=True)
            sub.add_argument("--name", required=True)
        if verb in ("show-project", "register-project", "rename-project"):
            sub.add_argument("--project", required=True)
        if verb in ("register-team", "register-project"):
            sub.add_argument("--team", required=True)
        if verb == "register-project":
            sub.add_argument("--source", required=True)
    args = parser.parse_args(argv)
    owner = None
    try:
        selector = instance.read(args.instance)
        instance.verify(selector)
        writable = args.command in WRITES
        owner = _authenticate(selector, args.instance) if writable else None
        opener = Authority.open if writable else Authority.open_readonly
        with opener(instance.layout(selector["destination"])["authority_store"], expected_authority_uuid=selector["authority_uuid"]) as authority:
            if args.command == "register-team":
                result = authority.register_team(owner, args.team, args.name, operation_id=args.operation_id)
            elif args.command == "register-project":
                result = authority.register_project(owner, args.project, args.name, args.team, args.source, operation_id=args.operation_id)
            elif args.command == "rename-project":
                result = authority.rename_project(owner, args.project, args.name, operation_id=args.operation_id)
            elif args.command == "show-project":
                result = authority.catalog_project(args.project)
            elif args.command == "list-teams":
                result = authority.catalog_teams()
            else:
                result = authority.catalog_projects()
        print(json.dumps(result, sort_keys=True), file=stream or sys.stdout)
        return 0
    except (Refusal, ContractRefusal, instance.InstanceRefusal, OSError, ValueError) as exc:
        command_errors.diagnostic("refused: " + str(exc), file=stream or sys.stderr)
        if args.command == "register-project" and owner is not None and str(exc) == catalog.source_refusal(owner.sources, args.source):
            command_errors.print_exits(_source_exits(args, owner.sources), stream)
        return 2


def _source_exits(args, sources):
    """0EQ, 0ET (owner ruling 2026-12-28): the exits of a registration whose --source this instance did not install:
    register against each allowed source (the integration target first exists with no worker); with none, restore
    the deployment's integration_target (no command restores it)."""
    from baton_v12.exits import exit as _exit
    from baton_v12.job_manager.job_words import word_exit
    from tools import job_capture_command
    again = dict(instance=args.instance, project=args.project, name=args.name, team=args.team)
    if sources:
        return [word_exit("register", job_capture_command.words("register", source=one, **again),
                          "register the project against the installed source " + one) for one in sources]
    return [_exit("restore", None, "restore the deployment's integration_target (the instance's own repository, from "
                                   "the instance's snapshot or its export), then register the project against it")]


if __name__ == "__main__":
    raise SystemExit(main())
