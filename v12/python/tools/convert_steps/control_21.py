"""Converter step 0GB-control-21: the first registered step, this release's (Job 0GB; DESIGN DEP-3a *Converter*).

From the release before the registry (its store and document versions, `ACCEPTS`) to this release's: the control store
20 -> 21, where rule B (DB-9, Job 0EI slice 5) relaxed `review_lines`' source device and inode and split its device
CHECK. The table is rebuilt to its frozen definition below (`review_cycles.upgrade_lines`, the in-place path's one
implementation), every row, its rowid and every value kept; nothing else changes. A registered step is NEVER edited
(the registry freezes this file's sha256); a later release registers its own step after this one. It replaces the
identity step 0DY-identity, which no release carried: a release registers exactly one step.

The same release (Job 0EI slice 6; DESIGN DB-9 rule B) changes how the instance's own documents name places inside
it: an earlier release wrote each place absolutely, under the destination the dump declares (its manifest
`identity`); this release writes it relative to the instance directory (`baton_v12.instance_paths`, the members it
classifies) and joins it with the serving directory at load, so the instance imports at any destination. Each of
`deployment.json`, `install-inputs.json` and `bootstrap.json` is rewritten with its classified places inside that
destination made relative; a place outside it (an owner's repository, a container path) is kept as given, and a
document that names none is passed byte for byte. A record an earlier build wrote -- signed, digested, receipted or
replayable -- is never rewritten (DB-9 item 7): each store gets only a marker beside its records (`earlier_marker`,
`instance_paths.EARLIER_KEY` in its `meta`): the destination the dump declares, at which an earlier build wrote them.
Its readers read those records against the directory serving them through that one side mapping
(`instance_paths.earlier`, Job 0HC), wherever it is imported.

Job 0HC (owner ruling 2026-12-28; the registry pin was renewed for it before any release carried this step): a
provider worker's adapter is the realization of the build that composed it (its worker instructions, among others),
so `deployment.json` and `install-inputs.json` also get each provider worker's adapter composed by this build at its
own CLI build by deploy's one composition (`worker_image_upgrade.recomposed`; its image, runtime profile and input
manifest unchanged, so its pool is the same): an unmodified team copy of 12.14.13 converts, and its plain `status`
answers, with no further step.
"""

ID = "0GB-control-21"
# The first step: it comes from the releases before the registry existed.
COMES_FROM = None
# Its functions are given the dump's declared identity (`tools.instance_convert._apply`; Job 0EI slice 6).
WITH_IDENTITY = True

CONTROL = "db/control.sqlite3"
FROM, TO = "baton.v12.python.worker-manager/20", "baton.v12.python.worker-manager/21"

# The tables of Job 0DY S3, corrected by S4a (the image-switches marker stamp and the second beside worker image
# record) and S4b (the integration store is not required; DEP-3a R8, the selector `instance.json` is not carried: its
# logical members are, as `instance-identity.json`) before any release carried them.
ACCEPTS = {
    "accepted-bases": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "authority-identity.json": {"versions": ["baton.v12.instance-identity/1"], "required": True},
    "beside/creation-requests": {"versions": ["baton.v12.unstamped/1"], "required": False},
    # Job 0F8: the team's AWAY notice and registry entry, carried from the shared mail root by this release's exporter,
    # which also exports an instance of the release before (the upgrade's own export); passed unchanged.
    "beside/mail-away.json": {"versions": ["baton.mail-away/1"], "required": False},
    "beside/mail-registry.json": {"versions": ["baton.mail-registry/1"], "required": False},
    "beside/pool-images/worker-images.json": {"versions": ["baton.v12.worker-images/1"], "required": False},
    "beside/worker-images.json": {"versions": ["baton.v12.worker-images/1"], "required": False},
    "bootstrap.json": {"versions": ["baton.v12.stack-bootstrap-record/1"], "required": True},
    "carried-attempts.jsonl": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "config/account-requests": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "config/baton-images.json": {"versions": ["baton.v12.baton-images/1"], "required": False},
    "config/credential-sources.json": {"versions": ["baton.user-credential-sources/1"], "required": False},
    "config/image-holds.json": {"versions": ["baton.v12.image-holds/1"], "required": False},
    "config/image-switches": {"versions": ["baton.v12.image-switches/1", "baton.v12.unstamped/1"], "required": False},
    "config/mail.json": {"versions": ["baton.mail-config/1"], "required": False},
    "config/model-catalog.json": {"versions": ["baton.v12.model-catalog/1"], "required": False},
    "config/pool-record": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "config/pool-requests": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "config/pool.json": {"versions": ["baton.v12.pool-settings/1"], "required": False},
    "config/task-*.json": {"versions": ["baton.dogfood-task/2", "baton.dogfood-task/3", "baton.dogfood-task/4"], "required": False},
    "config/task.json": {"versions": ["baton.dogfood-task/2", "baton.dogfood-task/3", "baton.dogfood-task/4"], "required": False},
    "config/templates": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "config/worker-temp-space.json": {"versions": ["baton.v12.worker-temp-space/1"], "required": False},
    "db/authority.sqlite3": {"versions": ["baton.v12.python.authority/12"], "required": True},
    "db/authority.sqlite3.schema-9": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "db/authority.sqlite3.to-10": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "db/authority.sqlite3.to-10-journal": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "db/authority.sqlite3.to-10-shm": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "db/authority.sqlite3.to-10-wal": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "db/authority.sqlite3.to-10.json": {"versions": ["baton.v12.authority-conversion/1"], "required": False},
    "db/authority.sqlite3.to-10.partial": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "db/authority.sqlite3.to-10.partial-journal": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "db/authority.sqlite3.to-10.partial-shm": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "db/authority.sqlite3.to-10.partial-wal": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "db/control.sqlite3": {"versions": ["baton.v12.python.worker-manager/20"], "required": True},
    "db/integration.sqlite3": {"versions": ["baton.v12.python.integration-coordinator/6"], "required": False},
    "db/jobs.sqlite3": {"versions": ["baton.v12.python.job-manager/20"], "required": True},
    "db/jobs.sqlite3.schema-18": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "db/jobs.sqlite3.to-19": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "db/jobs.sqlite3.to-19-journal": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "db/jobs.sqlite3.to-19-shm": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "db/jobs.sqlite3.to-19-wal": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "db/jobs.sqlite3.to-19.json": {"versions": ["baton.v12.job-store-conversion/1"], "required": False},
    "db/jobs.sqlite3.to-19.partial": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "db/jobs.sqlite3.to-19.partial-journal": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "db/jobs.sqlite3.to-19.partial-shm": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "db/jobs.sqlite3.to-19.partial-wal": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "db/jobs.sqlite3.to-19.status.json": {"versions": ["baton.v12.job-status/10", "baton.v12.job-status/9"], "required": False},
    "deployment-state": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "deployment.json": {"versions": ["baton.v12.stage-execution-deployment/1", "baton.v12.stage-execution-deployment/2"], "required": True},
    "install-inputs.json": {"versions": ["baton.v12.stack-bootstrap/1"], "required": False},
    "instance-identity.json": {"versions": ["baton.v12.instance-logical-identity/1"], "required": True},
    "job-store-conversions.jsonl": {"versions": ["baton.v12.job-store-conversion/1", "baton.v12.unstamped/1"], "required": False},
    "logs/force-stop": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "pool-policy-*.json": {"versions": ["baton.v12.pool-policy-receipt/1", "baton.v12.unstamped/1"], "required": False},
    "pool-policy-transition.json": {"versions": ["baton.v12.pool-policy-transition/1", "baton.v12.unstamped/1"], "required": False},
    "publication-staging": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "repo": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "runtime-upgrade.json": {"versions": ["baton.v12.runtime-upgrade/1"], "required": False},
    "runtime-upgrades.jsonl": {"versions": ["baton.v12.runtime-upgrade/1", "baton.v12.unstamped/1"], "required": False},
    "state/integration-repository.json": {"versions": ["baton.v12.integration-repository/1"], "required": False},
    "state/job-work": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "state/launch": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "state/workspaces": {"versions": ["baton.v12.unstamped/1", "baton.workspace-authority/1"], "required": False},
    "upgrade-settled-status.json": {"versions": ["baton.v12.job-status/10", "baton.v12.job-status/9"], "required": False},
    "upgrade-superseded-*.json": {"versions": ["baton.v12.instance-upgrade/1"], "required": False},
    "upgrade-worker-images.json": {"versions": ["baton.v12.unstamped/1"], "required": False},
    "upgrade.json": {"versions": ["baton.v12.instance-upgrade/1"], "required": False},
    "worker-image-*.json": {"versions": ["baton.v12.unstamped/1", "baton.v12.worker-image-receipt/1"], "required": False},
    "worker-image-upgrade.json": {"versions": ["baton.v12.unstamped/1", "baton.v12.worker-image-upgrade-intent/1"], "required": False},
    "workers": {"versions": ["baton.v12.unstamped/1"], "required": False},
}
# Job 0DY S5 r2-r4, carried here by the 14.15 join (J15A; the step that held it, 0DY-identity, is replaced by this
# one): a completed worker-image or pool-policy receipt written before its stamp is stamped (DEP-3a R8, review r2 #9),
# so the output table accepts each receipt family's /1 stamp only and no later reader meets an unstamped receipt.
# Job 0FE likewise: unfinished intents, an unfinished store conversion's copies with their SQLite companions and
# `publication-staging` travel as records, a history journal whose lines span versions is unstamped, and a force
# stop's unattributed container logs are evidence; a pending pool-policy or worker-image intent 12.14.13 wrote
# unstamped passes unchanged, so its digest over its own members still holds (review r1 item 8).
STAMPED = {"pool-policy-*.json": "baton.v12.pool-policy-receipt/1", "worker-image-*.json": "baton.v12.worker-image-receipt/1"}
# Job 0EW, carried by the 14.15 join (J15C review r1 item 8): `job candidate`'s request receipts are new in this
# release; they travel as one unstamped tree, so a replayed request id answers the same after a move.
PRODUCES = dict(ACCEPTS, **{CONTROL: {"versions": [TO], "required": True}},
                **{name: dict(ACCEPTS[name], versions=[stamp]) for name, stamp in STAMPED.items()},
                **{"config/candidate-requests": {"versions": ["baton.v12.unstamped/1"], "required": False}})
# The DDL each input store version was released with (`instance_convert.ddl_digest` of 12.14.13's `SCHEMA`s).
ACCEPTS_DDL = {
    "baton.v12.python.authority/12": "29c46b04c4aad1f06cd725a58fabd6ae9fd72acfdb7e9fe38a9eb51d705c3b90",
    "baton.v12.python.integration-coordinator/6": "c886d151f7087940a05e1e2dc34ff2b818acb9cb681aed8a61d9b97e1f7bfd52",
    "baton.v12.python.job-manager/20": "27b4ba0f750741f82b26c634d8e4273ab66b46e2cdb4d457596028ff3e38c097",
    FROM: "bef814a0474e6b598b87d53bc2e79218ad5c9899337a20d85b5675b7f7d95850",
}

LINES = """CREATE TABLE review_lines (
    line_id             TEXT PRIMARY KEY,
    authority_uuid      TEXT NOT NULL,
    work_id             TEXT NOT NULL,
    profile_name        TEXT NOT NULL,
    declared_base       TEXT NOT NULL,
    source_path         TEXT NOT NULL,
    source_device       INTEGER CHECK (source_device >= 0),
    source_inode        INTEGER CHECK (source_inode >= 0),
    line_path           TEXT NOT NULL UNIQUE,
    line_device         INTEGER CHECK (line_device >= 0),
    line_inode          INTEGER CHECK (line_inode >= 0),
    state               TEXT NOT NULL CHECK (state IN
        ('materializing', 'idle', 'writing', 'freezing', 'review-ready', 'reviewing',
         'correction-ready', 'accepted', 'rejected')),
    revision            INTEGER NOT NULL CHECK (revision >= 0),
    current_checkpoint_id TEXT,
    created_at          TEXT NOT NULL,
    run_id              TEXT,
    UNIQUE (authority_uuid, work_id, run_id),
    CHECK ((revision = 0 AND current_checkpoint_id IS NULL)
        OR (revision > 0 AND current_checkpoint_id IS NOT NULL)),
    CHECK (state != 'materializing' OR (line_device IS NULL AND line_inode IS NULL)),
    CHECK ((line_device IS NULL) = (line_inode IS NULL)),
    CHECK ((source_device IS NULL) = (source_inode IS NULL))
) STRICT;"""
LINE_RUN = "CREATE UNIQUE INDEX review_line_run ON review_lines(authority_uuid,work_id,coalesce(run_id,''))"


def control_21(connection, version, identity):
    """The control store 20 -> 21 on the restored part: the line table's one upgrade (`review_cycles.upgrade_lines`),
    then its marker (`earlier_marker`)."""
    from baton_v12.worker_manager import review_cycles
    assert version == FROM, version
    review_cycles.upgrade_lines(connection, (LINES, LINE_RUN), stamp=21)
    earlier_marker(connection, version, identity)


def earlier_marker(connection, version, identity):
    """DB-9 item 7 on one restored store: the marker (`instance_paths.EARLIER_KEY` in its `meta`) naming the destination
    the dump declares, at which an earlier build wrote its records. Nothing else in the store changes; with no declared
    absolute destination, nothing does."""
    import os
    from baton_v12 import instance_paths
    destination = identity.get("destination") if type(identity) is dict else None
    if type(destination) is not str or not os.path.isabs(destination):
        return
    connection.execute("INSERT INTO meta (key, value) VALUES (?, ?)",
                       (instance_paths.EARLIER_KEY, os.path.normpath(destination)))


def _stamped(stamp):
    import json

    def stamp_receipt(data, version, identity):
        """A stamped receipt passes unchanged. Only a JSON object with no `schema` member is the earlier form and
        gets the stamp (Job 0DY S5 review r3): anything else said unstamped -- another `schema` value, a list, null,
        bytes that are not JSON -- is refused (the converter names the part and its exits), never rewritten."""
        from tools.instance_convert import ConvertRefusal
        if version != "baton.v12.unstamped/1":
            return data, version
        try:
            held = json.loads(data)
        except ValueError:
            held = None
        if type(held) is not dict or "schema" in held:
            raise ConvertRefusal("it is not a receipt written before its stamp (a JSON object with no schema member), so "
                                 "it is not stamped " + stamp)
        return (json.dumps(dict(held, schema=stamp), indent=2, sort_keys=True) + "\n").encode(), stamp
    return stamp_receipt


def _places(document, identity):
    """DOCUMENT with its classified places inside the dump's declared destination relative to it
    (`instance_paths.stored`); DOCUMENT itself when the dump declares no absolute destination."""
    import os
    from baton_v12 import instance_paths
    destination = identity.get("destination") if type(identity) is dict else None
    if type(destination) is not str or not os.path.isabs(destination):
        return document
    return instance_paths.stored(document, destination)


def _adapters(document, identity):
    """DOCUMENT with each provider worker's adapter as this build composes it at the worker's own CLI build
    (`worker_image_upgrade.recomposed`); a document it cannot compose is refused, naming why."""
    from baton_v12 import provider_policy
    from tools import worker_image_upgrade
    from tools.instance_convert import ConvertRefusal
    try:
        return worker_image_upgrade.recomposed(document)
    except (provider_policy.PolicyRefusal, KeyError, TypeError) as refusal:
        raise ConvertRefusal("its provider adapters cannot be composed by this build: " + str(refusal)) from None


def _one_pass(*transforms):
    """THE one rewrite of a JSON document part: decoded once, given to each of TRANSFORMS (document, identity) ->
    document in turn, serialized once -- and DATA itself, byte for byte, when together they change nothing."""
    def rewrite(data, version, identity):
        import json
        document = json.loads(data)
        written = document
        for transform in transforms:
            written = transform(written, identity)
        if written == document:
            return data, version
        return (json.dumps(written, indent=2, sort_keys=True) + "\n").encode("utf-8"), version
    return rewrite


# The place documents: their places relative (`_places`); the worker configuration's provider adapters this build's
# too (`_adapters`), in the same pass.
relative_places = _one_pass(_places)
configuration = _one_pass(_places, _adapters)


STORES = {CONTROL: control_21, "db/jobs.sqlite3": earlier_marker, "db/authority.sqlite3": earlier_marker}
DOCUMENTS = dict({name: _stamped(stamp) for name, stamp in STAMPED.items()}, **{"bootstrap.json": relative_places},
                 **{name: configuration for name in ("deployment.json", "install-inputs.json")})
