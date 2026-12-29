"""`instance export`: dump a stopped instance whole (Job 0DY S2; DESIGN DEP-3a).

THE EXPORTER "doesn't care, just dumps data": it reads an instance of any release, verifies no runtime and
consults no store schema. Every file under the instance directory `D` is classified by ONE table, `INVENTORY`,
whose rows are name patterns (`config/task-*.json`, never one file) each naming its owner and what the export
does with it: carry it as a store, document or tree part, or not carry it by a stated rule (the runtime, derived
process state, a credential place). A file no row classifies refuses the export, naming it, so "everything" cannot
silently shrink; a change that adds state adds its row here. The dump itself is written and read only by
`tools.instance_dump`.

PRECONDITIONS (DEP-3a first rule, owner invariant 2026-12-27): a stopped stack, read only from what the stack records
(`stack.serving`; otherwise prepare-stop and its confirmation, then stop, or `instance stop --force`), and no attempt
whose runtime may still run. Nothing else about Baton state refuses: held, unsettled, half-cleaned, INTERRUPTED (Job
0FB: `instance stop --force`) and pending records, unfinished intents and `publication-staging/` travel as they are,
and the importing release settles or offers their exits (Q2). The exporter runs nothing and writes nothing under the
instance. Credentials are never carried (Q1), by rule and never as a refusal: ONE predicate (`credential_relation`)
over the owners' own credential locations (`credential_places`) leaves out every path equal to, inside or containing
one, and a final scan of the written dump for every credential file's bytes refuses it; snapshots live beside the
instance and are not carried (Q9); every part is carried whole (Q4), its size printed first.

CONSISTENCY. The four stores and the files share no transaction and a stopped stack still accepts owner writes, so
the export records a content fingerprint of every carried place before reading and again after writing; any difference
refuses the dump as inconsistent and keeps nothing. Nothing under `D` is written: stores are opened `mode=ro` (a
clean stop's WAL read, never folded; SQLite's own sidecars are its coordination files, owner M128249).
"""
from collections import namedtuple
import contextlib
import datetime
import fnmatch
import hashlib
import json
import os
import socket
import sqlite3
import stat
import sys

from baton_v12 import command_line, exits, instance_paths
from baton_v12.worker_manager import workspaces
from tools import bootstrap, cli_renames, command_errors, force_stop, instance, instance_dump, source_identity
from tools import job_finish, worker_image_upgrade

# What a row does with what it matches. The three carried kinds are the dump's own part kinds.
STORE, DOCUMENT, TREE = instance_dump.STORE, instance_dump.DOCUMENT, instance_dump.TREE
CARRIED = (STORE, DOCUMENT, TREE)
CONTAINER = "container"      # a directory whose entries are classified one by one
COMPANION = "companion"      # SQLite's sidecar of a store: read with it, never a part
RUNTIME = "runtime"          # the importing release installs its own
DERIVED = "derived"          # process records, logs, locks, publications: rebuilt by the importing release
SECRET = "secret"            # a credential place: never carried, whatever it holds (Q1); a rule, never a refusal
# The role of a carried part (the importer's comparison set leaves out provenance; DEP-3a *Comparison*).
STATE, EVIDENCE, HISTORY, PROVENANCE = "state", "evidence", "history", "provenance"

# One inventory row. `pattern`: a `/`-separated name relative to `D`, each component an `fnmatch` pattern (a `*`
# never crosses a `/`). `marker`: for a tree, the file inside it whose in-band `schema` is the tree's layout stamp.
# `slots`: the patterns (relative to the place, "." itself) of the credential homes (`credentials.CredentialHome`) in
# it, whose attempt slots are credential places (`credential_places`), never carried. `secrets`: for a tree, the
# function naming the members never carried.
Row = namedtuple("Row", "pattern rule owner role marker slots secrets", defaults=(STATE, None, (), None))


def _credential_leaves(root):
    """The archive names, under the provider-home tree `root` (`state/job-work`), of every credential leaf: in each
    home `<job>/<home>/home/`, each provider realization's credential path (`provider_policy.REALIZATIONS`) and the
    path its owner's receipt and lifecycle record name (`provider_home`'s `credential.json`, the home's
    `.baton-credential.json`), and that lifecycle record itself: it only says the leaf is there, so without it the
    moved home reads `empty` and its credential is initialized afresh (DB-9 item 2, Job 0EI slice 4). Never carried
    (Q1): the owner re-adds each account after the import."""
    from baton_v12 import provider_policy
    from baton_v12.provider_policy.home import CREDENTIAL_STATE
    declared = {one["credentials"]["path"] for one in provider_policy.REALIZATIONS.values()
                if type(one.get("credentials")) is dict and type(one["credentials"].get("path")) is str}
    found = set()
    for job in _entries(root):
        for home in _entries(os.path.join(root, job)):
            place = os.path.join(root, job, home)
            if not os.path.isdir(os.path.join(place, "home")) or os.path.islink(os.path.join(place, "home")):
                continue
            named = set(declared)
            for record in (os.path.join(place, "credential.json"), os.path.join(place, "home", CREDENTIAL_STATE)):
                path = _json_member(record, "path")
                if type(path) is str and path and not path.startswith("/") and ".." not in path.split("/"):
                    named.add(path)
            # The marker itself, never what a link there points at (the exclusion is by real path).
            marker = os.path.join(place, "home", CREDENTIAL_STATE)
            if os.path.isfile(marker) and not os.path.islink(marker):
                found.add(job + "/" + home + "/home/" + CREDENTIAL_STATE)
            found |= {job + "/" + home + "/home/" + path for path in named
                      if os.path.lexists(os.path.join(place, "home", path))}
            # An interrupted seed (`provider_policy.home`'s `.seed-<hex>` beside the leaf) holds the credential too.
            for parent in {os.path.dirname(path) for path in named}:
                found |= {job + "/" + home + "/home/" + os.path.join(parent, one)
                          for one in _entries(os.path.join(place, "home", parent)) if one.startswith(".seed-")}
    return found


def _json_document(path):
    """The JSON document at `path` (no link followed), or None."""
    try:
        with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as held:
            return json.loads(held.read(1024 * 1024))
    except (OSError, ValueError):
        return None


def _json_member(path, member):
    """`member` of the JSON object at `path` (no link followed), or None."""
    value = _json_document(path)
    return value.get(member) if type(value) is dict else None


# -- THE INVENTORY (DEP-3a "What everything is"; first matching row wins) ---------------------------------------------

INVENTORY = (
    # Owner intents, finished or not (DEP-3a first rule: an unfinished intent is a record and travels as one; its owner
    # finishes or abandons it in the importing instance). First, so a receipt pattern below never takes them.
    Row("runtime-upgrade.json", DOCUMENT, "tools/runtime_upgrade.py"),
    Row("worker-image-upgrade.json", DOCUMENT, "tools/worker_image_upgrade.py"),
    Row("pool-policy-transition.json", DOCUMENT, "tools/pool_policy.py"),
    Row("upgrade.json", DOCUMENT, "tools/instance_maintenance.py", HISTORY),
    # The selector and the installation's own documents.
    # DEP-3a R8: the selector describes only this installation; its logical members travel as the part
    # `instance.IDENTITY_PART` (`export`), and the importing release writes its own selector.
    Row("instance.json", RUNTIME, "tools/instance.py"),
    Row("install-inputs.json", DOCUMENT, "tools/bootstrap.py"),
    Row("bootstrap.json", DOCUMENT, "tools/bootstrap.py"),
    Row("authority-identity.json", DOCUMENT, "tools/bootstrap.py"),
    Row("deployment.json", DOCUMENT, "tools/bootstrap.py, tools/pool_apply.py, tools/single_worker.py"),
    # The stores, by name: every `db/*.sqlite3` is a store part, whatever its schema.
    Row("db", CONTAINER, "tools/instance.py"),
    Row("db/*.sqlite3", STORE, "src/baton_v12/{authority,job_manager,worker_manager,integration}/schema.py"),
    Row("db/*.sqlite3-wal", COMPANION, "SQLite"),
    Row("db/*.sqlite3-shm", COMPANION, "SQLite"),
    Row("db/*.to-*.status.json", DOCUMENT, "tools/job_store_conversion.py", HISTORY),
    # A store conversion's record and copies, cut over or not (an unfinished one is continued by its own steps).
    Row("db/*.to-*.json", DOCUMENT, "tools/job_store_conversion.py, tools/authority_conversion.py", HISTORY),
    Row("db/*.schema-*", DOCUMENT, "tools/job_store_conversion.py, tools/authority_conversion.py", HISTORY),
    Row("db/*.partial", DOCUMENT, "tools/job_store_conversion.py, tools/authority_conversion.py"),
    Row("db/*.to-*", DOCUMENT, "tools/job_store_conversion.py, tools/authority_conversion.py"),
    # Configuration.
    Row("config", CONTAINER, "tools/pool_apply.py"),
    Row("config/pool.json", DOCUMENT, "tools/pool_apply.py"),
    Row("config/task.json", DOCUMENT, "tools/pool_apply.py"),
    Row("config/task-*.json", DOCUMENT, "tools/pool_apply.py (pool set-verification)"),
    Row("config/pool-requests", TREE, "tools/pool_apply.py"),
    Row("config/pool-record", TREE, "tools/pool_apply.py"),
    Row("config/account-requests", TREE, "tools/account_command.py"),
    # 0EW (J15C review r1 item 8): `job candidate`'s request receipts travel, so a replayed request id answers the same.
    Row("config/" + job_finish.CANDIDATE_RECEIPTS, TREE, "tools/job_finish.py"),
    Row("config/credential-sources.json", DOCUMENT, "tools/user_credentials.py (references only)"),
    Row("config/credential-sources.json.lock", DERIVED, "tools/user_credentials.py"),
    Row("config/templates", TREE, "tools/template_command.py, src/baton_v12/job_manager/templates.py"),
    Row("config/mail.json", DOCUMENT, "src/baton_v12/mail.py, tools/mail_command.py"),
    Row("config/model-catalog.json", DOCUMENT, "src/baton_v12/job_manager/model_catalog.py"),
    Row("config/worker-temp-space.json", DOCUMENT, "src/baton_v12/worker_manager/temp_space.py"),
    Row("config/image-holds.json", DOCUMENT, "tools/installed_worker.py"),
    Row("config/baton-images.json", DOCUMENT, "tools/installed_worker.py"),
    Row("config/image-switches", TREE, "tools/worker_image_upgrade.py", marker=worker_image_upgrade.SWITCHES_MARKER),
    Row("accepted-bases", TREE, "tools/accepted_base.py"),
    # Execution state, evidence and the provider homes.
    Row("state", CONTAINER, "tools/stack.py"),
    Row("state/integration-repository.json", DOCUMENT, "tools/job_finish.py"),
    Row("state/workspaces", TREE, "src/baton_v12/worker_manager/workspaces.py, review_cycles.py, tools/pool.py",
        marker=workspaces.WORKSPACE_AUTHORITY_MARKER, slots=("*",)),
    Row("state/launch", TREE, "src/baton_v12/worker_manager/launch.py, attempt_logs.py", EVIDENCE),
    Row("state/job-work", TREE, "src/baton_v12/worker_manager/provider_home.py, session_continuity.py, "
        "context_delivery.py, tools/next_run_bindings.py", secrets=_credential_leaves),
    Row("state/credentials", SECRET, "src/baton_v12/worker_manager/credentials.py", slots=(".",)),
    Row("state/manager.json", DERIVED, "tools/stack.py"),
    Row("state/publisher.json", DERIVED, "tools/stack.py"),
    Row("state/*.log", DERIVED, "tools/stack.py"),
    Row("state/*.lock", DERIVED, "tools/stack.py"),
    Row("state/status.json", DERIVED, "tools/stack.py"),
    Row("state/status-archive.json", DERIVED, "tools/stack.py"),
    Row("state/status-requests", DERIVED, "tools/stack.py"),
    Row("deployment-state", TREE, "tools/stage_execution.py, tools/integration_bundle.py", EVIDENCE),
    Row("repo", TREE, "tools/bootstrap.py repository_plan"),
    Row("workers", TREE, "tools/bootstrap.py repository_plan"),
    # An interrupted publication's staged files reach the importing release's publication recovery.
    Row(bootstrap.PUBLICATION_STAGING, TREE, "tools/bootstrap.py, tools/publication_worker.py"),
    Row("credential-state", SECRET, "src/baton_v12/worker_manager/credentials.py"),
    # The stack's logs are rebuilt; a force stop's saved logs of a container no attempt room holds are evidence its
    # interruption records name (Job 0FE).
    Row("logs", CONTAINER, "tools/stack.py"),
    Row("logs/" + force_stop.UNATTRIBUTED, TREE, "tools/force_stop.py", EVIDENCE),
    Row("logs/*", DERIVED, "tools/stack.py"),
    # The runtime: the importing release installs its own.
    Row("distro", RUNTIME, "tools/bootstrap.py"),
    Row("distro.retired-*", RUNTIME, "tools/runtime_upgrade.py"),
    Row("distro.upgrade-*", RUNTIME, "tools/runtime_upgrade.py"),
    Row("justfile", RUNTIME, "tools/bootstrap.py"),
    Row(".bootstrap.lock", DERIVED, "tools/bootstrap.py"),
    Row(".maintenance.lock", DERIVED, "tools/instance_maintenance.py"),
    Row(".fresh-attempt.publication", DERIVED, "tools/fresh_attempt_ports.py"),
    # History journals and completed receipts.
    Row("runtime-upgrades.jsonl", DOCUMENT, "tools/runtime_upgrade.py", HISTORY),
    Row("carried-attempts.jsonl", DOCUMENT, "tools/runtime_upgrade.py", HISTORY),
    Row("job-store-conversions.jsonl", DOCUMENT, "tools/job_store_conversion.py", HISTORY),
    Row("worker-image-*.json", DOCUMENT, "tools/worker_image_upgrade.py", HISTORY),
    Row("pool-policy-*.json", DOCUMENT, "tools/pool_policy.py", HISTORY),
    Row("upgrade-superseded-*.json", DOCUMENT, "tools/instance_maintenance.py", HISTORY),
    Row("upgrade-settled-status.json", DOCUMENT, "tools/instance_maintenance.py", HISTORY),
    Row("upgrade-worker-images.json", DOCUMENT, "tools/instance_maintenance.py", HISTORY),
    # Provenance of THIS installation (DEP-3a R7): never carried, so a moved instance exports as its dump did. The
    # attempts an import carried for this runtime's first start (`runtime_upgrade.IMPORT_JOURNAL`).
    Row("imports.jsonl", DERIVED, "tools/instance_import.py, tools/runtime_upgrade.py", PROVENANCE),
    # DB-9 item 2: the instance's import id, written once by the importer; a moved instance gets a new one.
    Row("import-id", DERIVED, "tools/instance_import.py, src/baton_v12/worker_manager/workspaces.py", PROVENANCE),
)


def row_of(relative):
    """The first inventory row whose pattern matches the `D`-relative name `relative`, or None."""
    parts = relative.split("/")
    for row in INVENTORY:
        pattern = row.pattern.split("/")
        if len(pattern) == len(parts) and all(fnmatch.fnmatchcase(one, glob) for one, glob in zip(parts, pattern)):
            return row
    return None


def _entries(path):
    try:
        return sorted(os.listdir(path))
    except (FileNotFoundError, NotADirectoryError):
        return []


def classify(destination):
    """[(D-relative name, row or None)] of every entry under `destination`, descending only into containers; an
    entry no row matches (or a container that is no directory) has row None."""
    found, pending = [], [""]
    while pending:
        directory = pending.pop(0)
        for name in _entries(os.path.join(destination, directory)):
            relative = directory + "/" + name if directory else name
            row = row_of(relative)
            place = os.path.join(destination, relative)
            if row is not None and row.rule == CONTAINER:
                if os.path.isdir(place) and not os.path.islink(place):
                    pending.append(relative)
                    continue
                row = None
            found.append((relative, row))
    return found


# -- beside the instance (DEP-3a's last carried row) ------------------------------------------------------------------


BESIDE = "beside/"
# The one tree carried from beside `D`; every other part there is a worker image record (a document).
BESIDE_REQUESTS = BESIDE + "creation-requests"
# Where the worker image record `config/pool.json` names its workers added from is carried (`_beside`).
BESIDE_POOL_IMAGES = BESIDE + "pool-images/"


def _beside(destination, selector_path, authority_uuid=None):
    """[(part name, kind, absolute place)] of what is carried from beside `D`: the installation's worker image records
    (`installed_worker.image_records`: the installed runtime's, and the state `config/pool.json` names its workers
    added from), the retained creation requests (`tools/creation_ports.py`) and 0F8 the team's AWAY notice and
    registry entry (`mail_command.carried`), when present."""
    from pathlib import Path
    from tools import creation_ports, installed_worker, mail_command
    found, seen = [], set()
    for name, record in zip((BESIDE, BESIDE_POOL_IMAGES), installed_worker.image_records(destination)):
        if record.is_file() and not record.is_symlink() and os.path.realpath(record) not in seen:
            seen.add(os.path.realpath(record))
            found.append((name + record.name, DOCUMENT, str(record)))
    if type(authority_uuid) is str and authority_uuid:
        # Rule B (Job 0EI slice 6): read where `job` retains them (`creation_ports.request_directories`).
        keyed, earlier = creation_ports.request_directories(dict(instance=destination, authority_uuid=authority_uuid))
        requests = str(keyed if keyed.is_dir() or not earlier.is_dir() else earlier)
        if keyed != earlier and keyed.is_dir() and earlier.is_dir():
            _one_request_directory(keyed, earlier, selector_path)
    else:
        requests = str(Path(creation_ports.default_request_path("request", {"instance": selector_path})).parent)
    if os.path.basename(requests) != "creation-requests" and os.path.isdir(requests) and not os.path.islink(requests):
        found.append((BESIDE_REQUESTS, TREE, requests))
    # 0F8: the team's AWAY notice and its registry entry (when it last read its mail), in the shared mail root.
    found += [(BESIDE + name, DOCUMENT, place) for name, place in mail_command.carried(destination)]
    return found


def _one_request_directory(keyed, earlier, selector_path):
    """Job 0HC (0EIS6 review C-c): the export carries one request directory, the UUID-keyed one when both exist (a
    new request joins the earlier one while it is alone: `creation_ports.default_request_path`). A request only the
    earlier one holds -- alone, or under a name the keyed one holds with other contents (a retry reads the earlier one's,
    `creation_ports.default_request_path`; review r2 C-c) -- would be left behind, so the export refuses, naming each
    with the move that keeps the request a retry reads there -- and the other version beside it (`--backup=numbered`:
    `NAME.json.~1~`, which no reader takes for a request; review r3), so nothing is lost."""
    left = sorted(name for name in os.listdir(earlier) if name.endswith(".json") and not (
        os.path.isfile(keyed / name) and (keyed / name).read_bytes() == (earlier / name).read_bytes()))
    if left:
        raise _refusal("the retained creation requests " + ", ".join(left) + " lie only in " + str(earlier)
                       + " (or differ from those of the same names in " + str(keyed) + ", which this instance keeps its"
                       + " requests in), as an earlier build kept them; an export carries one of them.",
                       [exits.exit("1. Move", ["mv", "--backup=numbered", "--", *[str(earlier / name) for name in left], str(keyed)],
                                   "move them beside this instance's other requests", None)], again_argv(selector_path))


def _requests_source(destination, authority_uuid, place):
    """The place the retained creation requests part names: the directory keyed by the Authority UUID
    (`creation_ports.request_directories`, Rule B), whichever directory they were read from, so an import at another
    destination puts them where that instance looks; PLACE when the selector names no UUID."""
    from tools import creation_ports
    if type(authority_uuid) is not str or not authority_uuid:
        return place
    return str(creation_ports.request_directories(dict(instance=destination, authority_uuid=authority_uuid))[0])


def part_kind(name):
    """The dump kind (store, document or tree) this exporter gives the part (or part name pattern) `name`: its
    inventory row's, or beside `D` as `_beside` carries it; None for a name it never carries. The dump check compares
    each part's kind with this answer (`tools.dump_check`)."""
    if name.startswith(BESIDE):
        return TREE if name == BESIDE_REQUESTS else DOCUMENT
    if name == instance.IDENTITY_PART:
        return DOCUMENT
    row = row_of(name)
    return row.rule if row is not None and row.rule in CARRIED else None


# -- fingerprints: the consistency proof ------------------------------------------------------------------------------


def _fingerprint(carried):
    """{part name: digest} of every carried place by its FILE CONTENTS (DEP-3a): a store's database and WAL bytes, a
    document's bytes, a tree's every member's name, type, mode and modification time with each file's content digest
    and each link's target (so an edit that keeps the size and modification time still differs)."""
    found = {}
    for name, kind, place, _row in carried:
        if kind == TREE:
            listing = hashlib.sha256()
            for directory, subdirectories, files in os.walk(place):
                subdirectories.sort()
                for one in [directory] + [os.path.join(directory, file) for file in sorted(files)]:
                    held = os.lstat(one)
                    content = (source_identity.digest_file(one) if stat.S_ISREG(held.st_mode) else
                               os.readlink(one) if stat.S_ISLNK(held.st_mode) else None)
                    listing.update(json.dumps([os.path.relpath(one, place), stat.S_IFMT(held.st_mode), held.st_mode,
                                               held.st_mtime_ns, content]).encode() + b"\n")
            found[name] = listing.hexdigest()
        else:
            # An empty WAL is no WAL: a read-only open may create one (SQLite's coordination file, owner M128249).
            files = [place] + ([place + "-wal"] if kind == STORE and os.path.exists(place + "-wal")
                               and os.path.getsize(place + "-wal") else [])
            found[name] = [source_identity.digest_file(one) for one in files]
    return found


def _size(carried):
    total = 0
    for _name, kind, place, _row in carried:
        if kind == TREE:
            total += sum(os.lstat(os.path.join(directory, file)).st_size
                         for directory, _, files in os.walk(place) for file in files)
        else:
            total += os.lstat(place).st_size + (os.lstat(place + "-wal").st_size
                                                if kind == STORE and os.path.exists(place + "-wal") else 0)
    return total


# -- refusals ---------------------------------------------------------------------------------------------------------


class ExportRefusal(command_errors.CommandRefusal):
    """A refused export; its commands are carried as `exits`."""


def again_argv(selector):
    """This export's retry: a template, its dump directory the owner's (a NEW one)."""
    return command_errors.installed_argv(["instance", "export", "--instance", selector, "--output", "<new-dump-dir>"])


def _refusal(said, exits_, again):
    return exits.attach(ExportRefusal(said + " Nothing was written."),
                        exits_ + [exits.exit("3. Again", again, "then run this export again (a new dump directory)",
                                             command_line.fill_of(again))])


def _attempt_disposition(control, item):
    """THE one shape of an admitted attempt as the export carries it (owner 2026-12-27), in order: `carry` when it holds
    only records (`owner_settlement.records_only`; settled by the destination's first start); `held` when its runtime
    ended (`attempts.ENDED_RUNTIMES`) or it is recorded interrupted (`worker_manager.interruption`: a force stop
    removed its container, or a first start found it gone); else `running`: its records show it running. Every one is
    carried as recorded (DEP-3a first rule; DEP-3b step 3: the read-only copy IS the stop); a running one is held with
    its exits (resume, replace, cancel) once the destination's first start finds no container for it
    (`force_stop.first_start`), as after a force stop."""
    from baton_v12.job_manager import owner_settlement
    from baton_v12.worker_manager import attempts
    if owner_settlement.records_only(control, item["attempt_id"]):
        return "carry"
    runtime = item["runtime"] or {}
    return "held" if runtime.get("execution_runtime") in attempts.ENDED_RUNTIMES or runtime.get("interrupted") else "running"


@contextlib.contextmanager
def _control_at_this_build(place):
    """The control store at PLACE as this build reads it, read only: PLACE itself when it is at this build's schema
    (read generically, `instance_dump.store_version`); otherwise a private scratch copy brought to this build's schema
    by the registered converter steps (`instance_convert.store_at_this_build`; DEP-3a, Q7: this build's reader never
    opens another schema, and the instance's store is never written). Review r2 #7 (0DYS5) and J15A review r1 item 2
    (0FE): a 12.14.13 control store is carried as its records AND its running attempts are named."""
    import tempfile
    from baton_v12.worker_manager import schema
    from tools import instance_convert, instance_maintenance
    with contextlib.closing(instance_maintenance._readonly(place)) as reader:
        held = instance_dump.store_version(reader)
        if held in (None, instance_convert.store_version(schema)):
            yield place
            return
        with tempfile.TemporaryDirectory(prefix="v12-export-control-") as scratch:
            # Laid out as an instance's store (`D/db/`), so a place its records name relative to `D` (rule B, Job
            # 0EI slice 6) reads as such; one an earlier release named absolutely reads as recorded.
            copy = os.path.join(scratch, "db", "control.sqlite3")
            os.mkdir(os.path.dirname(copy), 0o700)
            instance_maintenance._backup(reader, copy)
            with contextlib.closing(sqlite3.connect(copy, isolation_level=None)) as connection:
                instance_convert.store_at_this_build(instance.layout("")["control_store"], connection)
            yield copy


def recorded_running(context):
    """(attempts, unreadable): the attempts the instance's records show RUNNING (`_attempt_disposition`), each
    `attempt A (runtime R)`, read only, whichever schema its control store is at (`_control_at_this_build`); and None,
    or, when the control store could not be read to list them, no attempts and the sentence saying so (never printed
    as a carried attempt). Never a refusal: they are carried as recorded and named so the owner knows what the
    destination's first start will hold."""
    from baton_v12.worker_manager import ControlStore, attempts
    from tools import job_manager
    place = context["places"]["control_store"]
    if not os.path.isfile(place):
        return [], None
    try:
        with _control_at_this_build(place) as readable, \
                ControlStore.open_readonly(readable, incarnation="instance-export", clock=job_manager._utc_clock()) as control:
            return ["attempt " + item["attempt_id"] + " (runtime " + str(item["runtime"].get("execution_runtime")) + ")"
                    for item in attempts.runtime_recovery_inventory(control)
                    if _attempt_disposition(control, item) == "running"], None
    except Exception as failure:                             # noqa: BLE001 -- the listing only; the store is carried whole
        return [], ("this release cannot read " + place + " to list the attempts its records show running ("
                    + type(failure).__name__ + "); the control store is carried whole, as recorded")


# What the export says of each attempt its records show running.
CARRIED_RUNNING = ("carried as recorded; the destination's first start holds it with its exits (resume, replace, "
                   "cancel) when no container of it is left")


def _force_stop_exit(places, identity):
    """THE way out that always works (DEP-3a first rule): `instance stop --force` stops the stack, ends every runtime
    of the instance and records each attempt it ended interrupted, which the export then carries."""
    from tools import force_stop
    argv = force_stop.argv(places, "<reason>", "<request-id>", identity)
    return exits.exit("2. Force stop", argv, "or stop it now, ending every runtime of the instance: its containers' "
                      "logs are saved and each attempt it ends is carried interrupted, with its exits (resume, replace, "
                      "cancel) after the import", command_line.fill_of(argv))


def _serving(context, serving):
    """(said, exits) when the stack's own records show it serving (`stack.serving`, read only), else None: a live
    process is the one thing an export refuses, never a record (DEP-3a first rule). Its steps, numbered: 1. prepare
    and confirm the stop (`runtime_upgrade.stop_head`), 2. stop the instance -- or force stop it (`_force_stop_exit`)
    -- then 3. the export again (`_refusal`). Nothing is run and nothing written."""
    from tools import runtime_upgrade
    if not serving:
        return None
    document, places, identity = context["document"], context["places"], context["identity"]
    found = runtime_upgrade.stop_head(places, identity) + [
        exits.exit("2. Stop", instance.lifecycle_argv(places, "stop", instance.channel(document), identity),
                   "then stop the instance (a stop it refuses names its own next step)"),
        _force_stop_exit(places, identity)]
    return ("the instance is not stopped (" + ", ".join(name + " " + one for name, one in serving) + "). An export "
            "reads one consistent cut only of a stopped instance.", found)


def _homes(root, patterns):
    """The credential homes under `root` its slot PATTERNS name ("." is `root` itself), each a real directory."""
    found = []
    for glob in patterns:
        level = [root]
        for part in ([] if glob == "." else glob.split("/")):
            level = [os.path.join(one, name) for one in level for name in _entries(one)
                     if fnmatch.fnmatchcase(name, part) and os.path.isdir(os.path.join(one, name))
                     and not os.path.islink(os.path.join(one, name))]
        found += level
    return found


def preconditions(context, entries):
    """[(said, exits)] of every reason this instance cannot be exported now (empty: none): a serving stack (`_serving`,
    first), and an unclassified file. No record refuses (DEP-3a first rule): an attempt its records show running is
    carried as recorded (`recorded_running`)."""
    from tools import stack
    destination, problems = context["destination"], []
    execution = _serving(context, stack.serving(context["document"]["state"]))
    if execution:
        problems.append(execution)
    unknown = [relative for relative, row in entries if row is None]
    if unknown:
        problems.append(("this export's inventory does not classify " + ", ".join(os.path.join(destination, one)
                                                                                  for one in unknown)
                         + "; nothing unclassified is left behind. Export with the release that wrote it (its own "
                         "`instance export`), or move it outside the instance if it is not instance state.", []))
    return problems


# -- secrets: ONE predicate over the owners' own credential locations (Q1) --------------------------------------------


def slot_places(context, entries):
    """The real paths of each credential home's attempt slot and lifecycle record directories
    (`credentials.CredentialHome.volatile_root` / `state_path`), for every home the deployment names
    (`credential_sweep.configured_homes`) and every home a row's `slots` name. Never carried; inside a carried tree
    each is carried as an EMPTY directory (Job 0FE): an attempt's prepared roots name it, so a carried attempt is
    revalidated and observed after the import, and its slot is recreated at its next launch."""
    from baton_v12.worker_manager import credentials
    from tools import credential_sweep
    deployment = context["document"].get("deployment") or ""
    held = _json_document(deployment)                   # Rule B (Job 0EI slice 6): joined with the instance's `D`
    homes = set(credential_sweep.configured_homes(instance_paths.loaded(held, os.path.dirname(os.path.abspath(deployment)))
                                                  if type(held) is dict else held))
    for relative, row in entries:
        place = os.path.join(context["destination"], relative)
        if row is not None and row.slots and os.path.isdir(place):
            homes.update(_homes(place, row.slots))
    found = set()
    for home in homes:
        held = credentials.CredentialHome(os.path.abspath(home))
        found.update(os.path.dirname(one) for one in (held.volatile_root("attempt"), held.state_path("attempt")))
    return {os.path.realpath(str(one)) for one in found}


def credential_places(context, entries):
    """The real paths of every credential location of the instance, each from its owner's own location function:
    the broker root and every source the credential registry registers (`account_command.Context`; Baton's default
    broker root, `provider_checks.broker_root`, when the registry cannot be read); each provider home's credential
    leaf and interrupted seed (a tree row's `secrets`, `_credential_leaves`); and each credential home's attempt slots
    and lifecycle records (`slot_places`)."""
    from tools import account_command, provider_checks
    try:
        held = account_command.Context(context["selector"], staged=context["read"] if context["read"] != context["selector"] else None)
        found = {held.root} | {one["path"] for one in (held.document or {}).get("sources", ())
                               if type(one) is dict and type(one.get("path")) is str}
    except Exception:                                        # noqa: BLE001
        found = {provider_checks.broker_root()}
    for relative, row in entries:
        place = os.path.join(context["destination"], relative)
        if row is not None and row.secrets and os.path.isdir(place):
            found.update(os.path.join(place, one) for one in row.secrets(place))
    return {os.path.realpath(str(one)) for one in found} | slot_places(context, entries)


def credential_relation(path, places):
    """THE predicate: how `path` (by its real path) stands to the credential locations PLACES -- `inside` when it is
    equal to or inside one (never carried), `contains` when one lies inside it (a tree is carried without them), else
    None."""
    real = os.path.realpath(path)
    if any(real == one or real.startswith(one.rstrip(os.sep) + os.sep) for one in places):
        return "inside"
    return "contains" if any(one.startswith(real.rstrip(os.sep) + os.sep) for one in places) else None


def _excluded(place, places):
    """The archive names, under the carried tree `place`, of every credential location inside it (never carried)."""
    real = os.path.realpath(place)
    return {os.path.relpath(one, real) for one in places if one.startswith(real.rstrip(os.sep) + os.sep)}


def _credential_bytes(places):
    """The BACKSTOP's needles: the bytes of every credential file at PLACES (a file, or each regular file under a
    directory; at least 16 bytes, at most 1 MiB each; nothing followed through a link)."""
    found = set()
    for place in places:
        for directory, _subdirectories, files in os.walk(place) if os.path.isdir(place) else [
                (os.path.dirname(place), [], [os.path.basename(place)])]:
            for name in files:
                try:
                    with open(os.open(os.path.join(directory, name), os.O_RDONLY | os.O_NOFOLLOW), "rb") as held:
                        data = held.read(1024 * 1024 + 1)
                except OSError:
                    continue
                if 16 <= len(data) <= 1024 * 1024:
                    found.add(data)
    return found


def _leaked(root, needles):
    """The files under the written dump `root` holding any needle's bytes (read in overlapping chunks)."""
    if not needles:
        return []
    found, overlap = [], max(len(one) for one in needles) - 1
    for directory, _subdirectories, files in os.walk(root):
        for name in sorted(files):
            with open(os.path.join(directory, name), "rb") as held:
                tail = b""
                while chunk := held.read(4 * 1024 * 1024):
                    window, tail = tail + chunk, (tail + chunk)[-overlap:] if overlap else b""
                    if any(one in window for one in needles):
                        found.append(os.path.join(directory, name))
                        break
    return found


# -- the export -------------------------------------------------------------------------------------------------------


def _carried(context, entries, places):
    """[(part name, kind, absolute place, row)] of every carried place: the inventory's, then what lies beside; none
    equal to or inside a credential location (`credential_relation`, PLACES)."""
    carried = [(relative, row.rule, os.path.join(context["destination"], relative), row)
               for relative, row in entries if row is not None and row.rule in CARRIED]
    carried += [(name, kind, place, None) for name, kind, place in _beside(context["destination"], context["selector"],
                                                                              context["document"].get("authority_uuid"))]
    return [one for one in carried if credential_relation(one[2], places) != "inside"]


def _listing(entries):
    """The entries whose appearance or disappearance changes what is carried or refused: all but SQLite's sidecars
    (a read-only open may create them) and derived process state."""
    return [relative for relative, row in entries if row is None or row.rule not in (COMPANION, DERIVED)]


def _version(kind, place, row, fallback):
    if kind == DOCUMENT:
        with open(os.open(place, os.O_RDONLY | os.O_NOFOLLOW), "rb") as held:
            return instance_dump.document_version(held.read(), place) or fallback
    if kind == TREE and row is not None and row.marker:
        stamp = _json_member(os.path.join(place, row.marker), "schema")
        return stamp if type(stamp) is str and stamp else fallback
    return fallback


def identity_of(context):
    """DEP-3a's declared identity values (the exporter rewrites nothing and reads no schema): the destination, the
    instances root and project name its place implies, the team name, the Authority UUID, the host, every absolute
    root the selector names, the digest of the runtime it is installed with (`runtime`, Job 0JL: which runtime the
    records inside it, such as its worker-images record, are of; `instance_import.runtime_own`) and the instant of the
    export."""
    from tools import instance_name
    document, destination = context["document"], context["destination"]
    folder, project = instance_name.beside(destination) if os.path.basename(destination) == instance_name.HOME \
        else (None, None)
    roots = {key: value for key, value in sorted(document.items()) if type(value) is str and os.path.isabs(value)}
    runtime = document.get("runtime")
    return {"destination": destination, "instances_root": folder, "project": project, "team": document.get("team"),
            "authority_uuid": document.get("authority_uuid"), "host": socket.gethostname(), "roots": roots,
            "runtime": runtime.get("digest") if type(runtime) is dict else None,
            "exported_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")}


def context_of(selector_path, staged=None):
    """What every step reads of the instance at `selector_path`: its selector (read, never verified: an instance of
    any release), destination, layout and the CLI spelling its runtime speaks. STAGED (Job 0DY S4b): the selector is
    read from that file instead, as if it were published at `selector_path` -- the importer's round trip, which
    publishes nothing before it passes."""
    selector_path = os.path.abspath(selector_path)
    read = os.path.abspath(staged) if staged else selector_path
    try:
        document = instance.read(read, published=selector_path)
    except instance.InstanceRefusal as refusal:
        raise ExportRefusal(str(refusal)) from refusal
    return dict(document=document, destination=document["destination"], selector=selector_path, read=read,
                places=instance.layout(document["destination"]), identity=document.get("identity"))


def export(selector_path, output, *, stream, staged=None, omit=frozenset()):
    """Export the stopped instance at `selector_path` into the NEW dump directory `output`; answers the manifest.
    Nothing is run and nothing under the instance is written: whether it serves is read from its stack's own records.
    STAGED: the selector's file, unpublished (`context_of`). The selector itself is not carried (R8): its logical
    members are, as the part `instance.IDENTITY_PART`. OMIT: part names not carried (0F8: the import's round trip of a
    dump that did not carry the team's mail-root documents, which are this host's own)."""
    from tools import instance_maintenance, stack
    context = context_of(selector_path, staged)
    document, destination, selector_path = context["document"], context["destination"], context["selector"]
    again = again_argv(selector_path)
    # The lifecycle lock keeps a start out meanwhile; an installation that never took it has none, and the export
    # creates nothing under `D`: a start meanwhile is then caught by the serving check after the dump.
    locked = os.path.exists(stack.lock_path(document["state"]))
    with stack.admission(document["state"]) if locked else contextlib.nullcontext():
        entries = classify(destination)
        problems = preconditions(context, entries)
        if problems:
            raise _refusal(" ".join(said for said, _ in problems), [one for _, exits_ in problems for one in exits_],
                           again)
        running, unreadable = recorded_running(context)
        for one in running:
            print("carried    " + one + ": " + CARRIED_RUNNING, file=stream)
        if unreadable:
            print("unlisted   " + unreadable, file=stream)
        places, slots = credential_places(context, entries), slot_places(context, entries)
        carried = [one for one in _carried(context, entries, places) if one[0] not in omit]
        fallback = instance_dump.UNSTAMPED              # DEP-3a R8: never a release
        print("exporting " + str(len(carried) + 1) + " parts of " + destination + ", " + str(_size(carried))
              + " bytes, every part whole; credential locations are never carried", file=stream)
        before = _fingerprint(carried), _listing(entries)
        from tools import mail_command
        with instance_dump.DumpWriter.create(output, outside=destination, again=again) as writer:
            # Rule B (DB-9, Job 0EI slice 6): a part names its place relative to `D` (`instance_paths.relative`); one
            # beside `D` keeps the path it has there.
            writer.add_bytes(instance.IDENTITY_PART, instance.logical_identity(document),
                             source=instance_paths.relative(destination, selector_path),
                             version=instance.IDENTITY_SCHEMA)
            for name, kind, place, row in carried:
                if kind == STORE:
                    connection = instance_maintenance._readonly(place)
                    try:
                        writer.add_store(name, connection, source=instance_paths.relative(destination, place),
                                         fallback=fallback)
                    finally:
                        connection.close()
                elif kind == DOCUMENT:
                    # Job 0K3: the registry entry as this release writes it (a last read is never carried).
                    data = mail_command.carried_registry(place) if name == BESIDE + mail_command.CARRIED_REGISTRY else None
                    if data is None:
                        writer.add_document(name, place, source=instance_paths.relative(destination, place),
                                            version=_version(kind, place, row, fallback))
                    else:
                        writer.add_bytes(name, data, source=instance_paths.relative(destination, place),
                                         version=_version(kind, place, row, fallback))
                else:
                    writer.add_tree(name, place, source=_requests_source(destination, document.get("authority_uuid"), place)
                                    if name == BESIDE_REQUESTS else instance_paths.relative(destination, place),
                                    version=_version(kind, place, row, fallback),
                                    exclude=_excluded(place, places - slots), emptied=_excluded(place, slots))
            after = _fingerprint(carried), _listing(classify(destination))
            started = stack.serving(document["state"])
            if after != before or started:
                changed = sorted({name for name in set(before[0]) | set(after[0])
                                  if before[0].get(name) != after[0].get(name)}) or ["the instance's entries"]
                changed += [name + " started" for name, _held in started]
                raise _refusal("the instance changed while it was exported (" + ", ".join(changed) + "): an owner "
                               "command ran meanwhile, so the dump would not be one consistent cut and was removed. "
                               "Run no command on the instance during the export.", [], again)
            # THE BACKSTOP: no written file holds the bytes of any credential file.
            leaked = _leaked(writer.path, _credential_bytes(places))
            if leaked:
                raise _refusal("a credential's bytes were found in the dump (" + ", ".join(leaked) + "), so it was "
                               "removed. Move the credential file to its owner's location (an account's under the "
                               "broker root), or out of the instance.", [], again)
            manifest = writer.finish(identity=identity_of(context))
            target = writer.path
    print("exported   " + str(len(manifest["parts"])) + " parts to " + target + " (manifest digest "
          + manifest["digest"] + ")", file=stream)
    return manifest


def _parser(prog):
    parser = command_errors.ArgumentParser(
        prog=prog, description="Dump a STOPPED instance whole (stores, configuration, workspaces, evidence and "
        "history) into a new directory, read-only; an instance of any release. Credentials are never carried.")
    parser.add_argument("--instance", required=True, help="the instance.json of the stopped instance to read; nothing "
                        "in it is started, stopped or written")
    parser.add_argument("--output", required=True, metavar="DIR",
                        help="a NEW directory outside the instance (mode 0700; an existing one is refused)")
    return parser


def main(argv, *, prog=None, stream=None):
    """The installed entry: `instance export`."""
    stream = stream or sys.stdout
    args = _parser(prog or cli_renames.spelled(["instance", "export"])).parse_args(argv)
    export(args.instance, args.output, stream=stream)
    return 0
