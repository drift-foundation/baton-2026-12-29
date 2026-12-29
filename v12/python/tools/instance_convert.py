"""THE CONVERTER: `instance convert --input DUMP --output NEW` (Job 0DY S3; DESIGN DEP-3a *Converter*).

The only flexible piece between the version-agnostic exporter and the exact-version importer: "it takes data verX ->
verY", by an iterative chain of registered single steps (`tools/convert_steps`). Every dump is read and written through
the one dump library (`tools.instance_dump`); nothing here parses a dump's files.

- An ACCEPTANCE TABLE is, per part name (or name pattern, `*` within one path component), the exact versions a
  release writes and reads and whether the part is required. A dump FITS a table when every present part's version is
  one its row accepts and every required part is present. This build's own table is `acceptance_table()`, computed
  from the store and document constants of this build; a step's tables are frozen literals in its own module.
- Each step names the release it comes from (`COMES_FROM`, the id of the step whose release precedes it; None for the
  first) and the release it belongs to (its `ID`): a release is named by the registry step it ends at, which the
  release tool records in the release's manifest, so no version number is written here. The registry is one unbroken
  chain (`check_registry`): each step comes from the previous step's release, its input table is that step's output
  table, the last output is this build's table, and each step module's source is the one frozen in the registry.
- `convert` applies the earliest registered step whose input table the dump fits and every later step in order,
  checking every intermediate result fits the next input; it writes a NEW dump with fresh digests and `converted`
  extended, and only reads its input. A store step runs on the part restored into a private scratch database and
  dumped again, so one step implementation could also serve an in-place path (DEP-3).
"""
import argparse
from collections import namedtuple
import contextlib
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile

from baton_v12 import instance_paths
from baton_v12.contracts import canonical
from tools import command_errors, instance_dump, source_identity

_PATTERN = re.compile(r"[A-Za-z0-9_*][A-Za-z0-9_.+@=*-]*(/[A-Za-z0-9_*][A-Za-z0-9_.+@=*-]*)*")
_ROW_MEMBERS = frozenset({"versions", "required"})
_DIGEST = re.compile(r"[0-9a-f]{64}")             # a frozen DDL digest (`ddl_digest`)
STEP_MEMBERS = ("ID", "COMES_FROM", "ACCEPTS", "PRODUCES", "STORES", "DOCUMENTS", "ACCEPTS_DDL")


class ConvertRefusal(command_errors.CommandRefusal):
    """A conversion refused before anything was written (or with everything written discarded)."""


# -- acceptance tables ------------------------------------------------------------------------------------------


def store_modules():
    """[(part name, schema module)] of this build's four stores, each module holding its store's constants
    (`STORE_KIND`, `SCHEMA_VERSION`, `SCHEMA`): the acceptance table's store rows and the dump check's owner DDL
    (`tools.dump_check.owner_stores`) are both read from them."""
    from baton_v12.authority import schema as authority
    from baton_v12.integration import schema as integration
    from baton_v12.job_manager import schema as jobs
    from baton_v12.worker_manager import schema as control
    from tools import instance
    places = instance.layout("")
    return [(places[key], module) for key, module in (("authority_store", authority), ("job_store", jobs),
                                                       ("control_store", control), ("integration_store", integration))]


def store_version(module):
    """The version a store of this schema module is at (its `meta` stamp, `instance_dump.store_version`)."""
    return module.STORE_KIND + "/" + str(module.SCHEMA_VERSION)


def acceptance_table():
    """THIS build's acceptance table, computed from its own store and document constants (DEP-3a): per part, the
    versions this release writes and reads, and whether every instance has it. A part with no in-band stamp in this
    build accepts the one version the exporter gives it (`instance_dump.UNSTAMPED`; DEP-3a R8: never a release)."""
    from baton_v12 import mail, verification_context
    from baton_v12.job_manager import documents, model_catalog, role_capability, templates
    from baton_v12.worker_manager import temp_space, workspaces
    from tools import (account_command, authority_conversion, bootstrap, force_stop, installed_worker, instance, instance_export,
                       instance_maintenance, job_finish, mail_command,
                       job_store_conversion, pool_apply, pool_policy, runtime_upgrade, user_credentials,
                       worker_image_install, worker_image_upgrade)
    places = instance.layout("")
    tasks = sorted({role_capability.TASK_SCHEMA, verification_context.TASK_SCHEMA, verification_context.MANAGED_TASK_SCHEMA})
    label = [instance_dump.UNSTAMPED]
    statuses = [documents.STATUS_SCHEMA, documents.MANUAL_STATUS_SCHEMA]
    job_conversion = job_store_conversion.names(places["job_store"])
    authority_conversion_names = authority_conversion.names(places["authority_store"])
    # Part names and kinds are the exporter's inventory (`tools.instance_export.INVENTORY`): a directory it carries
    # whole is one tree part, versioned by its marker's stamp when it has one, else `instance_dump.UNSTAMPED`.
    rows = [
        # DEP-3a R8: the selector is not carried; its logical members are (`instance.IDENTITY_PART`).
        (instance.IDENTITY_PART, [instance.IDENTITY_SCHEMA], True),
        ("install-inputs.json", [bootstrap.SCHEMA], False),
        (os.path.basename(places["record"]), [bootstrap.RECORD_SCHEMA], True),
        ("authority-identity.json", [bootstrap.IDENTITY_SCHEMA], True),
        # Two current variants, by `bootstrap.variant`.
        (os.path.basename(places["deployment"]), [bootstrap.ONE_JOB_SCHEMA, bootstrap.MULTI_JOB_SCHEMA], True),
        # Job 0DY S4b: the integration store is created by the serving composition (`stage_execution`), not by the
        # installer, so an installed instance never started has none and is moved without it.
        *[(name, [store_version(module)], name != places["integration_store"]) for name, module in store_modules()],
        # Earlier conversions' records, the settled status they converted on, and the retired store copies (a
        # database: no in-band stamp) (`job_store_conversion.names`, `authority_conversion.names`).
        (job_conversion["record"], [job_store_conversion.RECORD_SCHEMA], False),
        (job_conversion["status"], statuses, False),
        (job_conversion["retired"], label, False),
        (authority_conversion_names["record"], [authority_conversion.RECORD_SCHEMA], False),
        (authority_conversion_names["retired"], label, False),
        # Job 0FE (DEP-3a first rule): an unfinished conversion's partial and converted copies travel as records (a
        # database: no in-band stamp), with SQLite's companions of each (an interrupted write's rollback journal, a
        # WAL and its index), as do the owners' unfinished intents below.
        *[(copy + companion, label, False) for copy in (job_conversion["partial"], job_conversion["converted"],
                                                        authority_conversion_names["partial"], authority_conversion_names["converted"])
          for companion in ("",) + job_store_conversion.SUFFIXES],
        (runtime_upgrade.INTENT, [runtime_upgrade.SCHEMA], False),
        # Job 0FE, J15A review r1 item 8: a pending intent an earlier release wrote unstamped is carried unchanged
        # (its digest covers its own members), finished by its owner in the importing instance.
        (worker_image_upgrade.INTENT, [worker_image_upgrade.INTENT_SCHEMA, instance_dump.UNSTAMPED], False),
        (pool_policy.INTENT, [pool_policy.INTENT_SCHEMA, instance_dump.UNSTAMPED], False),
        ("config/" + pool_apply.SETTINGS, [pool_apply.SETTINGS_SCHEMA], False),
        ("config/" + pool_apply.TASK, tasks, False),
        ("config/task-*.json", tasks, False),
        ("config/" + pool_apply.RECEIPTS, label, False),
        (pool_apply.RECORD_DIRECTORY, label, False),
        ("config/" + account_command.RECEIPTS, label, False),
        ("config/" + job_finish.CANDIDATE_RECEIPTS, label, False),
        ("config/" + account_command.REGISTRY, [user_credentials.SCHEMA], False),
        ("config/templates", label, False),
        (mail.CONFIG, [mail.CONFIG_SCHEMA], False),
        (model_catalog.OVERLAY, [model_catalog.SCHEMA], False),
        (temp_space.CONFIG, [temp_space.CONFIG_SCHEMA], False),
        (installed_worker.HOLDS, [installed_worker.HOLDS_SCHEMA], False),
        (installed_worker.BATON_IMAGES, [installed_worker.BATON_IMAGES_SCHEMA], False),
        # Its marker's stamp (`worker_image_upgrade.SWITCHES_MARKER`), or `UNSTAMPED` when it has none.
        (worker_image_upgrade.SWITCHES, [worker_image_upgrade.SWITCHES_SCHEMA, instance_dump.UNSTAMPED], False),
        ("accepted-bases", label, False),
        # Written with its stamp spelled inline (`job_finish.record_integration_repository`), no constant yet.
        ("state/integration-repository.json", ["baton.v12.integration-repository/1"], False),
        # Its marker's stamp, or `UNSTAMPED` when no workspace was ever made.
        ("state/workspaces", [workspaces.WORKSPACE_AUTHORITY_SCHEMA, instance_dump.UNSTAMPED], False),
        ("state/launch", label, False),
        ("state/job-work", label, False),
        ("deployment-state", label, False),
        # Job 0FE: an interrupted publication's staged files reach the importing release's publication recovery; a
        # force stop's saved logs of a container no attempt room holds are evidence.
        (bootstrap.PUBLICATION_STAGING, label, False),
        ("logs/" + force_stop.UNATTRIBUTED, label, False),
        (instance.REPOSITORY, label, False),
        ("workers", label, False),
        # Job 0FE: a journal whose lines span versions records no single stamp (`instance_dump.document_version`), so
        # it is at `instance_dump.UNSTAMPED` (DEP-3a R8: never a release label).
        (runtime_upgrade.HISTORY, [runtime_upgrade.SCHEMA, instance_dump.UNSTAMPED], False),
        # Read by the new runtime at its first start (`runtime_upgrade.carry`); unstamped.
        (runtime_upgrade.CARRIED_JOURNAL, label, False),
        (job_store_conversion.HISTORY, [job_store_conversion.RECORD_SCHEMA, instance_dump.UNSTAMPED], False),
        # Completed receipts (unstamped in this build) and an earlier forward upgrade's records
        # (`instance_maintenance`: its journal, superseded journals, settled status and worker selection).
        # Each receipt family's one current form: the /1 stamp (Job 0DY S2, `worker_image_upgrade.RECEIPT_SCHEMA`,
        # `pool_policy.RECEIPT_SCHEMA`; the join names those constants). A receipt an earlier release wrote unstamped
        # is stamped by the registered converter step (`convert_steps.control_21`; DEP-3a R8, review r2 #9).
        ("worker-image-*.json", ["baton.v12.worker-image-receipt/1"], False),
        ("pool-policy-*.json", ["baton.v12.pool-policy-receipt/1"], False),
        ("upgrade.json", [instance_maintenance.UPGRADE_SCHEMA], False),
        ("upgrade-superseded-*.json", [instance_maintenance.UPGRADE_SCHEMA], False),
        ("upgrade-settled-status.json", statuses, False),
        ("upgrade-worker-images.json", label, False),
        # Beside the instance (`tools.instance_export._beside`).
        # The installed runtime's record and the one `config/pool.json` names its workers added from (`_beside`).
        (instance_export.BESIDE + worker_image_install.RECORD, [worker_image_install.SCHEMA], False),
        (instance_export.BESIDE_POOL_IMAGES + worker_image_install.RECORD, [worker_image_install.SCHEMA], False),
        ("beside/creation-requests", label, False),
        # 0F8: the team's AWAY notice and registry entry, carried from the mail root (`mail_command.carried`).
        (instance_export.BESIDE + mail_command.CARRIED_AWAY, [mail.AWAY_SCHEMA], False),
        (instance_export.BESIDE + mail_command.CARRIED_REGISTRY, [mail.REGISTRY_SCHEMA], False),
    ]
    table = {}
    for name, versions, required in rows:
        if name in table:
            raise ConvertRefusal("this build's acceptance table names the part " + name + " twice")
        table[name] = {"versions": sorted(versions), "required": required}
    return check_table(table, "this build's acceptance table")


def check_table(table, what):
    """`table` itself, refused unless it is {pattern: {versions: [sorted, non-empty strings], required}} with a
    required row naming one exact part (never a pattern)."""
    if type(table) is not dict or not table:
        raise ConvertRefusal(what + " is not a non-empty map of part names to rows")
    for name, row in table.items():
        if type(name) is not str or not _PATTERN.fullmatch(name) or any(one in (".", "..") for one in name.split("/")):
            raise ConvertRefusal(what + " has the row " + repr(name) + ", which is not a part name or name pattern")
        if type(row) is not dict or set(row) != _ROW_MEMBERS or type(row["required"]) is not bool \
                or type(row["versions"]) is not list or not row["versions"] \
                or any(type(one) is not str or not one for one in row["versions"]) or row["versions"] != sorted(set(row["versions"])):
            raise ConvertRefusal(what + "'s row " + name + " is not {versions: [sorted versions], required: true|false}")
        if row["required"] and "*" in name:
            raise ConvertRefusal(what + "'s row " + name + " is a pattern, so it cannot be required")
    return table


def _matches(pattern, name):
    """`name` is the part `pattern` names: equal, or `*` standing for any characters within one path component."""
    return re.fullmatch("[^/]*".join(map(re.escape, pattern.split("*"))), name) is not None


def row_of(table, name):
    """(pattern, row) of the part `name` in `table`: its exact row, else the one pattern row that matches it;
    (None, None) when no row does. Two pattern rows matching one name refuse."""
    if name in table:
        return name, table[name]
    found = sorted(pattern for pattern in table if "*" in pattern and _matches(pattern, name))
    if len(found) > 1:
        raise ConvertRefusal("the part " + name + " matches the rows " + ", ".join(found) + " of one table; a part has one row")
    return (found[0], table[found[0]]) if found else (None, None)


def accepts(row, version):
    """`version` is one `row` accepts: one of its versions exactly (DEP-3a R8: schema versions and
    `instance_dump.UNSTAMPED` only, never a release)."""
    return version in row["versions"]


def misfits(table, versions):
    """[(part, its version or None when a required part is absent, the versions its row accepts or None)] of a dump
    with these `versions` against `table`, in part order; empty exactly when the dump fits the table."""
    found = []
    for name, version in sorted(versions.items()):
        _, row = row_of(table, name)
        if row is None or not accepts(row, version):
            found.append((name, version, None if row is None else row["versions"]))
    found += [(name, None, row["versions"]) for name, row in sorted(table.items())
              if row["required"] and name not in versions]
    return sorted(found, key=lambda one: one[0])


def fits(table, versions):
    return not misfits(table, versions)


def said_misfits(found):
    return "; ".join(name + (" is absent, and it is required" if version is None else " is at " + version + ", which "
                             + ("no row of the table names" if wanted is None else "the table does not accept (it accepts "
                                + ", ".join(wanted) + ")")) for name, version, wanted in found)


# -- the registry ---------------------------------------------------------------------------------------------------


Step = namedtuple("Step", "id comes_from accepts produces stores documents module digest accepts_ddl with_identity",
                  defaults=(None, None, None, False))


def step_of(module, digest):
    """The step a registered step module declares, with the digest the registry froze for it."""
    missing = [name for name in STEP_MEMBERS if not hasattr(module, name)]
    if missing:
        raise ConvertRefusal("the step module " + module.__name__ + " lacks " + ", ".join(missing))
    return Step(module.ID, module.COMES_FROM, module.ACCEPTS, module.PRODUCES, dict(module.STORES),
                dict(module.DOCUMENTS), module.__name__, digest, dict(module.ACCEPTS_DDL),
                getattr(module, "WITH_IDENTITY", False) is True)


def registered():
    """The registered steps, in registration order (`tools.convert_steps.REGISTRY`)."""
    from tools import convert_steps
    return [step_of(module, digest) for module, digest in convert_steps.REGISTRY]


def _release(step_id):
    return "the release of step " + step_id if step_id is not None else "the releases before the first step"


def check_frozen(step):
    """The step module's source is the one the registry froze (a registered step is never edited). A frozen build
    holds no source: every freeze ran this check from source first (`packaging/stack.spec`), and a release build
    again in its clone (`registry_main`, from `tools.release`)."""
    from tools import stack_command
    if step.module is None or stack_command.frozen():
        return
    origin = getattr(importlib.util.find_spec(step.module), "origin", None)
    held = source_identity.digest_file(origin) if origin and os.path.isfile(origin) else None
    if held != step.digest:
        raise ConvertRefusal("the registered step " + step.id + " (" + step.module + ") is not the source the registry "
                             "froze (sha256 " + str(step.digest) + ", its source " + str(held) + "): a registered step "
                             "is never edited; restore it and register any change as a new step")


def ddl_digest(ddl):
    """The sha256 of what a store of this DDL is compared by (`dump_check.ddl_shape`: each object's whole normalized
    definition), as a step's `ACCEPTS_DDL` freezes it."""
    from baton_v12.job_manager.store import JobStore
    from tools import dump_check
    return JobStore._shape_digest(dump_check.ddl_shape(ddl)[0])


def check_released_ddl(steps, stores=None):
    """Job 0GB: a store's DDL never changes under a released version. Each step freezes the DDL digest of every store
    version its input table accepts (`ACCEPTS_DDL`, the release it comes from); a store of this build (`stores`, {part:
    schema module}; `store_modules` by default) still at such a version must have exactly that DDL, else the change
    needs a new version and this release's step from it. A step's input table that accepts a version of one of these
    stores without freezing its digest refuses too, so no released DDL goes unpinned."""
    stores = dict(store_modules()) if stores is None else stores
    for step in steps:
        for name in sorted(stores):
            unpinned = [one for one in step.accepts.get(name, {}).get("versions", [])
                        if not _DIGEST.fullmatch(str((step.accepts_ddl or {}).get(one)))]
            if unpinned:
                raise ConvertRefusal("step " + step.id + "'s input table accepts the store " + name + " at "
                                     + ", ".join(unpinned) + ", whose DDL it does not freeze; give the step's ACCEPTS_DDL "
                                     "the digest (`ddl_digest`) of the DDL " + _release(step.comes_from) + " served it with")
        for name, module in sorted(stores.items()):
            frozen = (step.accepts_ddl or {}).get(store_version(module))
            if frozen is not None and ddl_digest(module.SCHEMA) != frozen:
                raise ConvertRefusal("the store " + name + " is at " + store_version(module) + ", whose DDL differs from "
                                     "the one " + _release(step.comes_from) + " released (frozen by step " + step.id
                                     + ", " + frozen + "; this build's " + ddl_digest(module.SCHEMA) + "): a changed DDL "
                                     "is a new version; raise " + module.__name__ + ".SCHEMA_VERSION and register this "
                                     "release's step to it in v12/python/tools/convert_steps")


def check_registry(steps, table):
    """The registry as one unbroken chain ending at `table` (this build's), or a refusal naming the two releases a
    missing step lies between -- an identity step included, so tables alone, which may match across a missing
    identity step, never decide it."""
    if not steps:
        raise ConvertRefusal("the converter registry has no step; every release registers one (an identity step when its "
                             "table is unchanged)")
    seen = set()
    for at, step in enumerate(steps):
        what = "step " + str(step.id)
        if type(step.id) is not str or not step.id or step.id in seen:
            raise ConvertRefusal("the converter registry names the step " + repr(step.id) + " twice or without an id")
        seen.add(step.id)
        check_table(step.accepts, what + "'s input table")
        check_table(step.produces, what + "'s output table")
        previous = steps[at - 1] if at else None
        if step.comes_from != (previous.id if previous else None):
            raise ConvertRefusal("the converter registry has no step between " + _release(previous.id if previous else None)
                                 + " and " + _release(step.comes_from) + ": step " + step.id + " comes from "
                                 + _release(step.comes_from) + ", which no registered step ends at; register the missing "
                                 "step (an identity step when the tables are equal)")
        if previous and step.accepts != previous.produces:
            raise ConvertRefusal("the converter registry is broken between " + _release(previous.id) + " and "
                                 + _release(step.id) + ": step " + step.id + "'s input table is not step " + previous.id
                                 + "'s output table")
        check_frozen(step)
    if steps[-1].produces != table:
        raise ConvertRefusal("the converter registry ends at " + _release(steps[-1].id) + ", whose output table is not "
                             "this build's acceptance table; register this release's step from it")
    check_released_ddl(steps)
    return steps


def registry_record(steps, table):
    """What the release tool records of a build's registry (`tools.release.check_conversion`): each step's id, origin
    and frozen digest, the last step (the release this build is), the first step's input table (what a release from
    before the registry must fit) and this build's table with its digest."""
    return {"steps": [{"id": one.id, "comes_from": one.comes_from, "sha256": one.digest} for one in steps],
            "last": steps[-1].id, "first_accepts": steps[0].accepts, "table": table,
            "table_sha256": canonical.digest(table)}


# -- converting -----------------------------------------------------------------------------------------------------


def _chain(steps, versions):
    """The steps to apply to a dump at `versions`: from the earliest whose input table it fits, to the last;
    otherwise a refusal naming the gap (a dump enters the chain only through a registered step's input, DEP-3a)."""
    for at, step in enumerate(steps):
        if fits(step.accepts, versions):
            return steps[at:]
    candidates = [(len(misfits(one.accepts, versions)), at, one) for at, one in enumerate(steps)]
    _, _, nearest = min(candidates, key=lambda one: one[:2])
    raise ConvertRefusal("the dump fits no registered step's input table: against the nearest, step " + nearest.id
                         + "'s, " + said_misfits(misfits(nearest.accepts, versions)) + ". A step from the release that "
                         "exported it to " + _release(nearest.comes_from) + " would bridge them, and this build "
                         "registers none (a dump of a later release than this one is never converted back); nothing "
                         "was written")


class _Working:
    """The parts a chain changed so far, in a private scratch directory: a store restored into a scratch database,
    a document's bytes; every other part is copied unchanged from the input when the new dump is written."""

    def __init__(self, dump, scratch):
        self.dump, self.scratch = dump, scratch
        self.versions = dump.versions
        self.stores, self.documents = {}, {}

    def store(self, name):
        if name not in self.stores:
            path = os.path.join(self.scratch, "store-" + str(len(self.stores)) + ".sqlite3")
            connection = sqlite3.connect(path, isolation_level=None)
            self.dump.restore_store(name, connection)
            self.stores[name] = connection
        return self.stores[name]

    def document(self, name):
        if name not in self.documents:
            self.documents[name] = self.dump.read_document(name)
        return self.documents[name]

    def close(self):
        for connection in self.stores.values():
            connection.close()


def _functions_of(step, name):
    """(row, store function, document function) of the part NAME in `step`: its functions are the ones keyed by the
    row `row_of` picks in the step's input table (its exact row before any pattern), each None when absent."""
    pattern, row = row_of(step.accepts, name)
    return row, step.stores.get(pattern), step.documents.get(pattern)


def store_at_this_build(name, connection, steps=None):
    """The registered steps' store functions alone, for a reader that needs ONE store part NAME at this build's schema
    (`instance export` naming the running attempts of an earlier release's control store, J15A review r1 item 2):
    each step whose input table accepts the store's version runs its function for NAME, if any, on CONNECTION -- a
    private scratch copy, never the instance's store. Returns the store's version afterwards. Version knowledge stays
    in `tools/convert_steps/` (DEP-3a, Q7)."""
    for step in registered() if steps is None else steps:
        version = instance_dump.store_version(connection)
        row, store, _document = _functions_of(step, name)
        if row is not None and accepts(row, version) and store is not None:
            # A step given the dump's identity (`WITH_IDENTITY`) is given none here: no dump is being converted.
            store(connection, version, *(({},) if step.with_identity else ()))
    return instance_dump.store_version(connection)


def _apply(step, working, next_table, next_what):
    """Apply `step` to the working parts, then refuse unless the result fits `next_table`."""
    # A step declaring `WITH_IDENTITY` is also given the dump's declared identity (its `destination`: Job 0EI slice 6).
    extra = (working.dump.identity,) if step.with_identity else ()
    for name, part in sorted(working.dump.parts.items()):
        version = working.versions[name]
        _row, store, document = _functions_of(step, name)
        if store is not None and part["kind"] == instance_dump.STORE:
            connection = working.store(name)
            store(connection, version, *extra)
            working.versions[name] = instance_dump.store_version(connection)
        elif document is not None and part["kind"] == instance_dump.DOCUMENT:
            working.documents[name], working.versions[name] = _document_step(step, document, name, working.document(name),
                                                                             version, extra)
        elif store is not None or document is not None:
            raise ConvertRefusal("step " + step.id + " changes the part " + name + " as a "
                                 + ("store" if store else "document") + ", but the dump holds it as a " + part["kind"])
        if type(working.versions[name]) is not str or not working.versions[name]:
            raise ConvertRefusal("step " + step.id + " left the part " + name + " without a version; nothing was written")
    found = misfits(next_table, working.versions)
    if found:
        raise ConvertRefusal("step " + step.id + "'s result does not fit " + next_what + ": " + said_misfits(found)
                             + "; nothing was written")


def _document_step(step, document, name, data, version, extra):
    """(bytes, version) of the document part NAME (DATA at VERSION) after STEP's function DOCUMENT for it."""
    try:
        data, said = document(data, version, *extra)
    except ConvertRefusal as refused:      # a step's own refusal, named with the part it refuses
        raise ConvertRefusal("step " + step.id + " refuses the part " + name + ": " + str(refused)
                             + "; nothing was written") from refused
    check_stamp(name, data, said, "step " + step.id + " says")
    return data, said


def as_converted(chain, dump):
    """THE INPUT CHECK'S READING (Job 0HC, owner ruling 2026-12-28): a function (part name, bytes) -> bytes giving a
    document of DUMP as CHAIN's steps convert it, so this build's owner validators judge what the conversion makes of
    it -- an earlier build's realization (its provider adapters) is never judged as this build's -- and a document no
    step changes as dumped."""
    def read(name, data):
        version = dump.parts[name]["version"]
        for step in chain:
            _row, _store, document = _functions_of(step, name)
            if document is not None:
                data, version = _document_step(step, document, name, data, version,
                                               (dump.identity,) if step.with_identity else ())
        return data
    return read


def check_stamp(name, data, version, who):
    """THE ONE RULE for a document's version: the version said for it (by the dump's manifest, or by a step) is its
    ACTUAL in-band stamp (`instance_dump.document_version` of its bytes); only an unstamped document is said to be at
    `instance_dump.UNSTAMPED`. Whether that version fits is then the table's answer alone, so an undeclared stamp
    (`/999`) or an unstamped document of a family that declares no unstamped form refuses there, naming the document."""
    said = stamp_contradiction(name, data, version)
    if said:
        raise ConvertRefusal(who + " " + said + "; nothing was written")


def stamp_contradiction(name, data, version):
    """`check_stamp`'s rule as a finding: None when the document's bytes agree with `version`, else what disagrees
    ("the part N is at V, but its bytes are stamped S"; `instance check-dump` names it too)."""
    stamp = instance_dump.document_version(data, name)
    if stamp != version and not (stamp is None and version == instance_dump.UNSTAMPED):
        return "the part " + name + " is at " + str(version) + ", but its bytes are stamped " + str(stamp)
    return None


def _again(path):
    return command_errors.installed_argv(["instance", "convert", "--input", path, "--output", "FILE"])


def team_exits():
    """DEP-3a R5: THE two team exits of a failed convert or import, which changed neither the dump nor the old
    instance: start the old instance again on its old release, or retry the move with a later release."""
    from baton_v12 import command_line, exits
    start = ["<old-release-executable>", "instance", "start", "--instance", "<old-instance.json>"]
    return [exits.exit("1. Start", start, "start the old instance again with the release that exported it (the export "
                       "left it unchanged)", command_line.fill_of(start)),
            exits.exit("2. Retry", None, "retry the move with a later release, mailing the maintainers this refusal's "
                       "output")]


def with_team_exits(refusal):
    """REFUSAL carrying its own exits, then ALWAYS the team's two (`team_exits`; review r2 item 9): every convert and
    import refusal, one that names another exit included. Answers REFUSAL."""
    from baton_v12 import exits
    team = team_exits()
    labels = {one["label"] for one in team}
    return exits.attach(refusal, [one for one in exits.exits_of(refusal) if one["label"] not in labels] + team)


def convert(source, output, *, steps=None, table=None, stores=None):
    """`_convert`, every refusal carrying its own exits and the team's (`with_team_exits`)."""
    try:
        return _convert(source, output, steps=steps, table=table, stores=stores)
    except command_errors.CommandRefusal as refusal:       # a step's, the dump format's (`DumpRefusal`), the check's
        with_team_exits(refusal)
        raise


def _convert(source, output, *, steps=None, table=None, stores=None):
    """Convert the dump at `source` to the NEW dump `output` through the registered chain (DEP-3a). Returns
    (the new manifest, the ids of the steps applied). The input is validated first by THE dump check
    (`tools.dump_check.check`, exactly as `instance check-dump` validates) against the first applied step's input
    table and its stores' owners: any violation refuses, naming each. `steps`, `table` and `stores` default to the
    registry, this build's table and this build's store owners (`dump_check.owner_stores`); tests pass their own."""
    from tools import dump_check
    table = acceptance_table() if table is None else check_table(table, "the acceptance table")
    steps = check_registry(registered() if steps is None else list(steps), table)
    source = os.path.abspath(source)
    given = instance_dump.Dump.read(source)
    chain = _chain(steps, given.versions)
    with instance_paths.as_declared(given.identity.get("destination")):
        found, dump, _ = dump_check.check(source, table=chain[0].accepts, stores=stores, frozen=chain[0].accepts_ddl,
                                          read_as=lambda held: as_converted(chain, held))
    if found:
        raise ConvertRefusal("the dump does not pass the dump check for step " + chain[0].id + "'s input ("
                             + str(len(found)) + " violation(s)): " + "; ".join(map(dump_check.said, found))
                             + "; nothing was written")
    parent = os.path.realpath(os.path.dirname(os.path.abspath(output)))
    scratch = tempfile.mkdtemp(prefix="." + os.path.basename(output) + ".convert-", dir=parent if os.path.isdir(parent) else None)
    working = _Working(dump, scratch)
    # The dump's places are read against the destination it declares, never an installation now there.
    declared = contextlib.ExitStack()
    try:
        declared.enter_context(instance_paths.as_declared(dump.identity.get("destination")))
        for at, step in enumerate(chain):
            later = chain[at + 1] if at + 1 < len(chain) else None
            _apply(step, working, later.accepts if later else table,
                   "step " + later.id + "'s input table" if later else "this build's acceptance table")
        # Rule B (DB-9, Job 0EI slice 6): each part names its place relative to the instance it was exported from;
        # a dump of an earlier release named it absolutely, under the destination it declares.
        origin = dump.identity.get("destination")
        with instance_dump.DumpWriter.create(output, outside=source, again=_again(source)) as writer:
            for name, part in sorted(dump.parts.items()):
                place = instance_paths.relative(origin, part["source"]) if type(origin) is str else part["source"]
                if name in working.stores:
                    writer.add_store(name, working.stores[name], source=place)
                elif name in working.documents:
                    held = os.path.join(scratch, "document")
                    with open(held, "wb") as out:
                        out.write(working.documents[name])
                    writer.add_document(name, held, source=place, version=working.versions[name])
                    os.unlink(held)
                else:
                    writer.copy_part(dump, name, source=place)
            manifest = writer.finish(identity=dump.identity, converted=dump.converted + [one.id for one in chain],
                                     exporter=dump.manifest["exporter"])
    finally:
        declared.close()
        working.close()
        shutil.rmtree(scratch, ignore_errors=True)
    return manifest, [one.id for one in chain]


# -- commands ---------------------------------------------------------------------------------------------------


def _parser(prog):
    parser = command_errors.ArgumentParser(prog=prog, description=(
        "Convert an instance dump (`instance export`) to this release's versions: a NEW dump, written by the registered "
        "converter steps from the dump's release to this one; the input is only read."))
    parser.add_argument("--input", required=True, metavar="DUMP", help="the dump to convert (read only)")
    parser.add_argument("--output", required=True, metavar="NEW", help="the new dump directory to write (must not exist)")
    return parser


def main(argv, *, prog=None, stream=None):
    """The installed entry: `instance convert --input DUMP --output NEW`."""
    from tools import cli_renames
    stream = stream or sys.stdout
    args = _parser(prog or cli_renames.spelled(["instance", "convert"])).parse_args(argv)
    manifest, applied = convert(args.input, args.output)
    print("converted " + os.path.abspath(args.input) + " to " + os.path.abspath(args.output) + " ("
          + str(len(applied)) + " step(s): " + ", ".join(applied) + "; " + str(len(manifest["parts"])) + " parts, digest "
          + manifest["digest"]
          + ")", file=stream)
    return 0


def registry_main(argv=None, *, stream=None):
    """`python -m tools.instance_convert registry`: the release tool's build check, run in the built commit's own
    clone. Prints the registry record (`registry_record`) as one JSON document, or refuses (exit 1) when the registry
    is not one unbroken chain of frozen steps ending at this build's table."""
    parser = argparse.ArgumentParser(prog="python -m tools.instance_convert", allow_abbrev=False)
    parser.add_argument("verb", choices=["registry"])
    parser.parse_args(argv)
    try:
        table = acceptance_table()
        record = registry_record(check_registry(registered(), table), table)
    except ConvertRefusal as refusal:
        return command_errors.refused(str(refusal), code=1)
    print(json.dumps(record, sort_keys=True), file=stream or sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(registry_main())
