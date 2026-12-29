"""Durable Job status reads, independent of a serving manager or publisher."""
import contextlib

from baton_v12.contracts import ContractRefusal
from baton_v12.contracts.errors import refuse_schema as refuse
from baton_v12.worker_manager import ControlStore
from .store import JobStore
from .delegation import ManagerOperations, Unobserved
from .projection import status
from . import review_verdicts


class WarmReads:
    """04B: what a WARM status reader keeps between reads of the same stores.

    PROOF OF VERSION. One long-lived read-only connection per store answers
    `PRAGMA data_version` (it moves only when another connection commits); a
    replaced file (another device or inode) is reopened and the generation
    bumps. The mark is read just before a read's detached snapshot is loaded
    and again just after: equal marks prove no commit landed in between, so
    the snapshot IS that committed version, and its memos (`records.WarmScope`)
    are keyed on it across reads. Unequal or unreadable marks bind nothing:
    that read derives everything fresh. A snapshot with a table read error,
    or of a scoped (`job_ids`) read, is never bound.

    WHAT IS KEPT is exactly what a long-lived serving store keeps (047b): the
    ended-runtime derivations keyed on the version AND every file identity
    they read, and whole-journal derivations of the store's own rows. Live
    runtimes are derived fresh on every read; refusals are never kept.

    0GW (owner 2026-12-27): A WHOLE READ IS INCREMENTAL. It also keeps the
    previous whole read's Runs and the store rows it was derived from. The
    next whole read compares its rows with those, row by row, and each changed
    row belongs to the Runs its ownership names (`run_scope.owners`, the one
    rule a scoped read filters by). Every Run that must be read again is read
    through the scoped read (`job status J`'s, which renders a Run exactly as
    the whole read does) and everything instance-wide (catalog, admission,
    mail) is read whole, as before; every other Run's previous entry is reused,
    re-derived at the new instant (`projection.at_instant`). A different
    deployment configuration or `<instance>/config/` (`context`), or no
    previous read, makes the read whole.

    0H9 (owner 2026-12-28): EACH RUN IS KEYED ON ITS OWN ROWS. A changed row no
    ownership names belongs to the Runs any identity of which it names at any
    depth (`run_scope.atoms`; an attempt's identities include its runtime id,
    which a resource token or memory observation names). A changed row no
    ownership column names (whatever Runs it names inside) is also shared.
    A Run is reused when no row of it changed, none of its related Runs'
    (`read_snapshot._scope`: dependencies, recovery ancestry, replacement
    lineage, MANUAL phases) nor (0H9 r2) of a Run holding the worker it waits
    for (`projection.bound_holders`) did, and its attempts' files did not move
    since before the read that derived it (`_files_of`: an ended runtime's log
    room and custody, `attempts._ended_memo`'s gate; a live one's the mark the
    publisher watches, `attempts.live_files_mark`) -- and, for an OPEN Run
    (not settled: MANUAL, host, not ended, or with a runtime still live), no
    shared row (unowned, or of a table a scoped read loads whole: capacity,
    temp space) its own derivation selected changed (0H9 r3: `deriving` records
    each pass's selections, `records.selected` matches them, the rule
    `WarmScope.forget` keeps memos by). A SETTLED Run (ended or archived,
    `job_archive.run_ended`) never reads those. A MANUAL Run's execution
    attempts are its own (`manual.executions_of`). A Run still shutting down or
    with an integration that can still change
    (`projection.INTEGRATION_UNFINISHED`) is always read again.
    0H9 r2: each kept ended-attempt derivation is keyed on the rows it selected
    (`records.WarmScope.forget`), so a change it never read keeps it.
    A liveness heartbeat (`attempts.observe_activity`'s two columns) is no
    change: each reused Run's heartbeat is read again from this read's control
    snapshot (`projection.reactivate`, the publisher's re-render's).
    0H9 r3: a read where neither store committed since the bound one loads
    neither snapshot (`rows_of`). THE ADMISSION REPORT'S TERMINALITY (`admission_drain.run_states`, asked
    for every bound Run) is kept per Run likewise: a reused Run keeps its
    answer, every other Run is asked again.

    0J1 (2026-12-28, PushCoin live: the reader at a core whenever Runs started or ended): A RECORD NAMING ITS RUN
    THROUGH ANOTHER IS THAT RUN'S: a token's later acts name only its acquisition's `owner`, a launch its runtime
    start's operation id, a manifest, attachment, verdict, submission or creation request its own identity
    (`_run_identities`, `ALIASES`). The Job store's kept Run derivations (`ending._pending_endings`) are keyed on
    their own rows like the control store's (`_versions`), and an ended attempt's provider home moving reads its Run
    again (`_files_of`).
    """

    def __init__(self):
        self._held = {}
        self._generation = 0
        self.scopes = {}
        self._rows = {}                 # 0H9 r3: each store's tables as its latest bound read loaded them (`rows_of`)
        self.context = None             # 0GW: the deployment's own inputs a read depends on (`job_status.read`)
        self._previous = None           # 0GW: the previous whole read (`keep`)
        self._related = {}              # 0GW: each Run's related Runs (`read_snapshot._scope`), until its rows change
        self._files = {}                # 0GW r2: this read's `_files_of` per Run, computed once (`reusable`, `keep`)
        self._states = self._prior = {}  # 0H9: this and the previous read's `admission_drain.run_states` per Run (`states`)
        self._epoch = 0                 # 0H9: the version kept derivations of each Run's attempts are keyed on (`_versions`)
        self._derived = {}              # 0H9 r3: this read's selections by store (`deriving`)
        self._passes, self._pass_of = {}, {}   # 0H9 r3: each deriving read's selection index, and the one of each Run
        self._runs, self._own = {}, {}  # 0H9 r4: this read's selections by Run (`records.attributed`); each Run's index
        self._derivations = 0
        self.reused = self.reread = 0   # 0GW: what the latest whole read reused and read again

    def mark(self, path):
        import os
        import sqlite3
        from urllib.parse import quote
        try:
            held = os.stat(path)
            identity = (held.st_dev, held.st_ino)
            found = self._held.get(path)
            if found is None or found[0] != identity:
                if found is not None:
                    found[1].close()
                    self.scopes.pop(path, None)
                connection = sqlite3.connect("file:" + quote(str(path)) + "?mode=ro", uri=True,
                                             isolation_level=None, check_same_thread=False)
                self._generation += 1
                found = self._held[path] = (identity, connection, self._generation)
            # `fetchall`: never leave a read transaction open on the held connection. 0GW: and the facts mark
            # (`records.facts_in`; None: unreadable), the version `Records.warm_quiet` names.
            from ..records import facts_in
            return (found[0], found[2], found[1].execute("PRAGMA data_version").fetchall()[0][0], facts_in(found[1]))
        except (OSError, sqlite3.Error):
            self._drop(path)
            return None

    def _drop(self, path):
        found = self._held.pop(path, None)
        if found is not None:
            found[1].close()
        self.scopes.pop(path, None)
        self._rows.pop(path, None)

    def bind(self, store, path, before):
        """Mark `store`'s detached rows as the version `before` names, if proven."""
        from ..records import Records, WarmScope
        records = getattr(store, "_connection", None)
        if before is None or not isinstance(records, Records) or records.errors:
            return
        if self.mark(path) != before:
            return
        records.warm = self.scopes.setdefault(path, WarmScope())
        records.warm_mark = before
        records.warm_quiet = (before[0], before[1], "facts", before[3]) if before[3] is not None else None
        self._rows[path] = (before, dict(records.tables))   # 0H9 r3: as loaded, before any derivation (`rows_of`)

    def rows_of(self, path, before):
        """0H9 r3 (review r1 item 4): the tables of the store at `path` as the previous bound read loaded them, when its
        version is still `before` (this read's mark, `mark`: no commit since); None: load them. The backstop's read
        (nothing committed) loads neither store."""
        held = self._rows.get(path)
        return held[1] if before is not None and held is not None and held[0] == before else None

    def sweep(self):
        for scope in self.scopes.values():
            scope.sweep()

    def close(self):
        for path in list(self._held):
            self._drop(path)

    def reusable(self, live_jobs, rows, runs, control=None, attempts_of=None, jobs=None):
        """0GW: `{Run: its previous entry}` for the Runs this whole read need not read again (see the class): `rows`
        are this read's (`_owned_rows`), `runs` its Run identities (`_run_identities`); {} when every Run is read.
        0H9 r2: every Run's attempts' file identities are taken here, before this read derives anything (`keep`).
        0J1 r3: `jobs`, this read's Job store snapshot, its kept Run derivations keyed likewise (`_versions`)."""
        from .. import run_scope
        from .projection import bound_holders
        from .read_snapshot import TABLES, _scope
        previous, self._previous = self._previous, None
        # 0H9: the previous read's terminality answers serve this read only (`states`); one it did not ask, none.
        self._prior, self._states = self._states, {}
        if previous is None or previous["context"] != self.context:
            self._related = {}
            self._versions(control, None, attempts_of, jobs)
            return {}
        known = {one: previous["runs"].get(one, set()) | runs.get(one, set()) for one in set(previous["runs"]) | set(runs)}
        touched, shared, changed = set(), [], {}
        for name, table, row in _changed(previous["rows"], rows):
            changed.setdefault(name, {}).setdefault(table, []).append(row)
            owned = [known[one] for one in run_scope.owners(table, row) if one in known]
            # 0H9: what no ownership names belongs to the Runs it names at any depth; 0H9 r3 (review r2 C-f): and,
            # like a row naming no Run and what a scoped read loads whole whatever it names (`read_snapshot.TABLES`
            # are filtered by Run; capacity and temp space are not), it is read by any Run's view that selected it
            # -- an account pause listing a running Job holds every ready Job of that account.
            touched.update(*(owned or [known[one] for one in run_scope.atoms(row) if one in known]))
            if not owned or (name == "jobs" and table not in TABLES):
                shared.append((name, table, row))
        self._versions(control, changed, attempts_of, jobs)
        again, candidates = set(), {}
        for job_id, job in previous["jobs"].items():
            files = self._files.get(job_id, [])
            kind = _reuse_kind(job, files)
            if job_id in touched or kind is None or (kind == "open" and self._selected(job_id, shared)) \
                    or files is None or files != previous["files"].get(job_id, []):
                self._related.pop(job_id, None)
                again.add(job_id)
                continue
            if job_id not in self._related:
                with live_jobs.read_snapshot():
                    self._related[job_id] = _scope(live_jobs._connection, {job_id})[0]
            # Its related Runs' (`read_snapshot._scope`) and, 0H9 r2, the Runs holding a worker it waits for.
            candidates[job_id] = self._related[job_id] | bound_holders(job)
        # 0H9 r3 (review r2 concern): a related Run read again for any reason -- its files moved, it is integrating --
        # reads this one again too (its gates read that Run's state), until none is left to add.
        again |= touched
        while True:
            more = {job_id for job_id, related in candidates.items() if related & again}
            if not more:
                break
            again |= more
            candidates = {job_id: related for job_id, related in candidates.items() if job_id not in more}
        return {job_id: previous["jobs"][job_id] for job_id in candidates}

    def _selected(self, job_id, shared):
        """0H9 r3 (review r2 item 3): whether the read that derived the Run `job_id` (`deriving`) selected any of the
        changed rows `shared` (`(store, table, row)`); a Run no tracked read derived, yes."""
        from ..records import selected
        index, own = self._passes.get(self._pass_of.get(job_id)), self._own.get(job_id, {})
        # r4: the selections its own part made (`records.attributed`) and the ones made for every Run read with it.
        return bool(shared) and (index is None or any(index.get(name) is None or selected(index[name], table, row)
                                                      or (name in own and selected(own[name], table, row))
                                                      for name, table, row in shared))

    @contextlib.contextmanager
    def deriving(self, jobs, control):
        """0H9 r3: every row the status derivation over the detached snapshots `jobs` and `control` selects while this
        is held (`records.selecting`, kept memos' included) counts for the Runs this read derives (`keep`)."""
        from ..records import Records, selecting
        from . import manual
        executions = manual.executions_of(jobs._connection)
        with contextlib.ExitStack() as held:
            for name, store in (("jobs", jobs), ("control", control)):
                records = getattr(store, "_connection", None)
                if isinstance(records, Records):
                    self._derived.setdefault(name, []).append(held.enter_context(selecting(records)))
                    records.runs = {}
                    held.callback(self._attribute, name, records, executions)
            yield

    def _attribute(self, name, records, executions):
        """0H9 r4: the selections the snapshot `records` (of the store `name`) attributed to each Run
        (`records.attributed`) for `keep`; a MANUAL phase's execution's are its MANUAL Run's (`_attempts_of`)."""
        for job_id, selections in (records.runs or {}).items():
            self._runs.setdefault(executions.get(job_id, job_id), {}).setdefault(name, set()).update(selections)
        records.runs = None

    def _versions(self, control, changed, attempts_of, jobs=None):
        """0H9: what each Run's attempts' kept derivations in the control snapshot `control` are keyed on
        (`watermark_memo(owner=...)`, r2: `Records.warm_rows`): the store's identity and an epoch, moved by every read
        not compared with its predecessor (`changed` None); every other read drops each kept derivation that selected
        a row it found changed (`WarmScope.forget`; `changed`: `{store: {table: [row, ...]}}`). Then every Run's
        attempts' file identities, taken before this read derives anything (`keep`), on that version. 0J1 r3: the Job
        store snapshot `jobs` likewise, for a Run's own derivations (`ending._pending_endings`)."""
        from ..records import Records
        stores = (("control", getattr(control, "_connection", None)), ("jobs", getattr(jobs, "_connection", None)))

        def bound(held):
            return isinstance(held, Records) and held.warm is not None and held.warm_mark is not None
        # An unbound read's changes reach no kept entry: none is used again. J15G (review r2 item 5): either store's --
        # a Job snapshot that missed its binding (a commit meanwhile) may hold a settlement no kept entry saw, and the
        # next read, comparing with this one's rows, would never find it changed.
        if changed is None or not all(bound(held) for name, held in stores if name == "control" or jobs is not None):
            self._epoch += 1
        for name, held in stores:
            if bound(held):
                if changed and changed.get(name):
                    held.warm.forget(changed[name])
                held.warm_rows = held.warm.rows_mark = (held.warm_mark[0], held.warm_mark[1], "rows", self._epoch)
        self._files = {} if control is None else {job_id: _files_of(control, held) for job_id, held in (attempts_of or {}).items()}

    def states(self, store, control, reuse):
        """0H9: `admission_drain.run_states` for every bound Run (`admission_drain.bound_runs`): a Run this read
        reused (`reuse`) keeps the previous read's answer, every other Run is asked again -- once, here."""
        from . import admission_drain
        bound = admission_drain.bound_runs(store)
        kept = {one: self._prior[one] for one in bound if one in reuse and one in self._prior}
        self._states = dict(kept, **admission_drain.run_states(store, [one for one in bound if one not in kept],
                                                               admission_drain.observer(control)))
        return self._states

    def keep(self, document, rows, runs, control=None, attempts_of=None, reuse=()):
        """0GW: this whole read's Runs as it derived them (a copy, before any later step annotates them), and the
        rows and Run identities they were derived from, for the next whole read (`reusable`); r2: and each Run's
        attempts' file identities (`_files_of`) as of this read, for a Run the next read may reuse."""
        import json
        jobs = json.loads(json.dumps(document.get("jobs") or []))
        # 0H9 r2: each Run's file identities as `reusable` took them BEFORE this read derived the Run, so a file a
        # worker writes meanwhile moves the next read's identity and that Run is read again.
        self._previous = {"jobs": {job["job_id"]: job for job in jobs if isinstance(job, dict) and isinstance(job.get("job_id"), str)},
                          "observed_at": document.get("observed_at"), "rows": rows, "runs": runs, "context": self.context,
                          "members": {key: document.get(key) for key in ("schema", "canonical")},
                          "files": self._files if control is not None else {}}
        self._files = {}
        # 0H9 r3: what this read's derivations selected (`deriving`) is each Run's it derived; a reused Run keeps its own.
        from ..records import selection_index
        derived, self._derived = self._derived, {}
        runs, self._runs = self._runs, {}
        # r4: what each Run's own part selected (`records.attributed`) is that Run's alone; one of no Run this read
        # lists counts for every Run read with it.
        for job_id in set(runs) - set(self._previous["jobs"]):
            for name, held in runs.pop(job_id).items():
                derived.setdefault(name, []).append(held)
        self._derivations += 1
        self._pass_of = {job_id: self._pass_of.get(job_id) if job_id in reuse else self._derivations for job_id in self._previous["jobs"]}
        if derived:
            self._passes[self._derivations] = {name: selection_index(set().union(*held)) for name, held in derived.items()}
        self._passes = {one: index for one, index in self._passes.items() if one in set(self._pass_of.values())}
        self._own = {job_id: self._own.get(job_id, {}) if job_id in reuse else
                     {name: selection_index(held) for name, held in runs.get(job_id, {}).items()} for job_id in self._previous["jobs"]}


def _owned_rows(jobs, control):
    """0GW: every row of a whole read's two snapshots by `(store, table)` and row id (the whole row when it has
    none), but each store's facts mark and the trusted-clock watermark (`records.FACTS_KEY`), which no view shows;
    0H9: and an attempt's liveness heartbeat (`store.ACTIVITY_COLUMNS`, which the facts mark ignores too), which a
    reused Run reads again (`projection.reactivate`)."""
    import json
    from ..records import FACTS_KEY
    from ..worker_manager.store import ACTIVITY_COLUMNS
    from .job_control import WATERMARK_KEY
    found = {}
    for name, store in (("jobs", jobs), ("control", control)):
        for table, held in store._connection.tables.items():
            place = found[(name, table)] = {}
            for row in held:
                if table == "meta" and row.get("key") in (FACTS_KEY, WATERMARK_KEY):
                    continue
                if name == "control" and table == "attempts":
                    row = {key: value for key, value in row.items() if key not in ACTIVITY_COLUMNS}
                key = row.get("rowid")
                place[key if key is not None else json.dumps(row, sort_keys=True, default=str)] = row
    return found


def _changed(before, after):
    """0GW: `(store, table, row)` of each row added, removed or changed between two `_owned_rows` (both forms of a
    changed one, so the Runs it belonged to and belongs to are both named)."""
    found = []
    for place in set(before) | set(after):
        old, new = before.get(place, {}), after.get(place, {})
        if old == new:
            continue
        found.extend(place + (row,) for key, row in new.items() if old.get(key) != row)
        found.extend(place + (row,) for key, row in old.items() if new.get(key) != row)
    return found


def _attempts_of(jobs):
    """0GW r2: `{Run: [attempt id, ...]}` from a whole read's Job store snapshot (its episodes, by stage)."""
    from . import manual
    tables = jobs._connection.tables
    stage_runs = {row["stage_id"]: row["job_id"] for row in tables.get("stages", ())}
    found = {}
    for row in tables.get("episodes", ()):
        if row.get("stage_id") in stage_runs and isinstance(row.get("attempt_id"), str):
            found.setdefault(stage_runs[row["stage_id"]], []).append(row["attempt_id"])
    # 0H9 r3 (review r2 item 5): a MANUAL phase's execution is rendered inside its MANUAL Run (`manual_status.combine`),
    # so its attempts are that Run's: their files and heartbeats are that Run's to check and read again.
    for execution, owner in manual.executions_of(jobs._connection).items():
        found.setdefault(owner, []).extend(found.get(execution, ()))
    return found


def _files_of(control, attempt_ids):
    """0GW r2: the identities an attempt's derivations read beside the store, per attempt, as of now; a reused Run
    whose identities moved is read again, exactly as a memo would derive again: an ended runtime's, the gate
    `attempts._ended_memo` keys on (`attempts._ended_identity`: its log room, custody and activity); 0H9: a runtime
    that has not ended (a Run can also end, exceptional, with its worker still running), the mark the publisher
    reads again on (`attempts.live_files_mark`: its exchange and its log room's shape, through the room's no-follow
    descriptor), which only a Run reused on a read where no row changed may stand on (`WarmReads.reusable`); 0J1 r3:
    an ended runtime's also its provider home's (`model_attribution.home_identity_of`). None
    when one cannot be taken (the memo's "derive fresh"): that Run is never reused."""
    from ..contracts import ContractRefusal
    from ..worker_manager import attempts, model_attribution
    found = []
    for attempt_id in sorted(set(attempt_ids)):
        try:
            axes = attempts.runtime_axes_of(control, attempt_id)
            if axes is None:
                held = ("no-attempt",)      # No attempt row: no runtime ever existed, so no file of it moves.
            elif axes["execution_runtime"] in attempts.ENDED_RUNTIMES:
                # 0J1 r3: and the provider home its attribution line shows (`model_attribution.home_identity_of`): a
                # moved holder reads the Run again.
                held = attempts._ended_identity(control, attempt_id)
                held = None if held is None else (held, model_attribution.home_identity_of(control, attempt_id))
            else:
                mark = attempts.live_files_mark(control, attempt_id)
                held = None if mark is None else ("live", mark)
        except (ContractRefusal, OSError, ValueError, TypeError, KeyError):
            return None
        if held is None:
            return None
        found.append((attempt_id, held))
    return found


def _reuse_kind(job, files):
    """0H9: how a Run's previous entry may be reused (`WarmReads.reusable`), its attempts' file identities `files`
    (`_files_of`) taken: "settled" -- ended or archived (`job_archive.run_ended`), not MANUAL nor host, no runtime of
    it still live -- read again only for a change of its own or of a related Run's; "open" -- any other Run -- and
    also for a change every Run's view reads; None -- a cancellation still shutting down (its cleanup is judged from
    the Authority and the integration store, `projection.cleanup_readers`) or (0H9 r2) an integration whose
    observation can still change (`projection.INTEGRATION_UNFINISHED`: it moves through the coordinator and the
    Authority alone): read on every read."""
    from . import job_archive
    from .delegation import INTEGRATION_KIND
    from .projection import INTEGRATION_UNFINISHED
    shutdown = (job.get("cancellation") or {}).get("shutdown")
    stages = [stage for stage in job.get("stages") or () if isinstance(stage, dict)]
    if (job.get("cancellation") is not None and shutdown != "complete") or any(
            stage.get("state") == "integrating" or (stage.get("kind") == INTEGRATION_KIND and stage.get("state") in INTEGRATION_UNFINISHED)
            for stage in stages):
        return None
    if job.get("mode") != "MANUAL" and job.get("host") is None and (job.get("archived") or job_archive.run_ended(job)) \
            and not any(held[0] == "live" for _attempt, held in files or ()):
        return "settled"
    return "open"


def _run_identities(jobs, control):
    """0GW: `{identity: Runs}` for every Run identity the two snapshots know (`run_scope.OWNERSHIP`): a Run itself,
    its stages, attempts and offers, its Work (every Run of it) and that Work's review lines; 0H9: and its attempts'
    runtime ids."""
    runs = {}

    def add(identity, job):
        if isinstance(identity, str):
            runs.setdefault(identity, set()).add(job)
    tables = jobs._connection.tables
    for table in ("jobs", "manual_jobs"):
        for row in tables.get(table, ()):
            add(row["job_id"], row["job_id"])
    stage_runs = {}
    for row in tables.get("stages", ()):
        stage_runs[row["stage_id"]] = row["job_id"]
        add(row["stage_id"], row["job_id"])
        add(row["work_id"], row["job_id"])
    for row in tables.get("episodes", ()):
        if row.get("stage_id") in stage_runs:
            add(row.get("attempt_id"), stage_runs[row["stage_id"]])
            add(row.get("offer_id"), stage_runs[row["stage_id"]])
    for row in control._connection.tables.get("review_lines", ()):
        for job in list(runs.get(row.get("work_id"), ())):
            add(row.get("line_id"), job)
    # 0H9 r2: each host-only Run (`host_phases`: its records name it by `job_id`).
    from . import host_phases
    for job in host_phases.host_run_ids(jobs):
        add(job, job)
    # 0H9: and each attempt's runtime (its container), which the records of its runtime name instead of the attempt.
    for row in control._connection.tables.get("attempts", ()):
        for job in list(runs.get(row.get("runtime_attempt_id"), ())):
            add(row.get("runtime_id"), job)
    # 0J1: and every other identity a record names its Run THROUGH (`ALIASES`, `ALIASING_ACTS`): a token's later acts
    # name only the acquisition's `owner`, a launch the runtime start's operation id.
    held = {"jobs": tables, "control": control._connection.tables}
    for name, table, column, identity in ALIASES:
        for row in held[name].get(table, ()):
            for job in list(runs.get(row.get(identity), ())):
                add(row.get(column), job)
    from .delegation import _operands
    for row in held["control"].get("operations", ()):
        if row.get("kind") not in ALIASING_ACTS:
            continue
        reference, identity = ALIASING_ACTS[row["kind"]]
        try:
            operands = _operands(row, row.get("operation_id"))
        except ContractRefusal:
            continue        # unreadable: it names no Run, so a record naming its reference is shared
        for job in list(runs.get(operands.get(identity), ())):
            add(row.get("operation_id") if reference is None else operands.get(reference), job)
    return runs


# 0J1: where a reference resolves: `(store, table, column, identity column)` -- the record of `table` whose `column`
# holds the reference names the Run identity in its `identity column` (an attempt's runtime: `_run_identities`).
ALIASES = (("control", "attempts", "input_digest", "runtime_attempt_id"),
           ("control", "outputs", "manifest_digest", "runtime_attempt_id"), ("control", "intakes", "manifest_digest", "runtime_attempt_id"),
           ("control", "review_attachments", "attachment_id", "runtime_attempt_id"), ("control", "checkpoint_verdicts", "verdict_id", "line_id"),
           ("jobs", "jobs", "submission_id", "job_id"), ("jobs", "creation_requests", "request_id", "job_id"))
# 0J1: and the journalled acts that introduce one: `kind: (reference member, identity member)` of their operands
# (`None`: the act's own operation id).
ALIASING_ACTS = {"resource-token.acquired": ("owner", "attempt"), "runtime.start": (None, "attempt_id")}


def _incremental(reuse, previous, live_jobs, live_control, jobs, control, attempts_of, reader, instant, warm):
    """0GW: the whole status document with the Runs `reuse` names taken from the previous whole read (`previous`,
    re-derived at `instant`: `projection.at_instant`; 0H9: their attempts' heartbeats read again from this read's
    control snapshot `control`, `projection.reactivate`) and every other Run read through the scoped read, beside
    the members derived from the whole snapshot `jobs` (`projection.merged_status`)."""
    from .read_snapshot import load as load_jobs
    from ..worker_manager.read_snapshot import load as load_control
    from .projection import at_instant, merged_status, reactivate, read_with_holders, run_order
    order = run_order(jobs)
    again = [one for one in dict.fromkeys(list(previous["jobs"]) + order) if one not in reuse]

    def read(holders):
        held = load_jobs(live_jobs, again, holders)
        controls = load_control(live_control, held)
        with warm.deriving(held, controls):
            return status(held, reader(held, controls), observed_at=instant), held
    # 0H9: nothing to read again (the backstop's case): no scoped read, only the previous read's document members.
    scoped = read_with_holders(read, again) if again else dict(previous["members"], observed_at=instant, jobs=[])
    kept = at_instant({"jobs": list(reuse.values())}, live_jobs, previous["observed_at"], instant)["jobs"]
    reactivate({"jobs": kept}, control, sorted({one for job_id in reuse for one in attempts_of.get(job_id, ())}))
    found = dict({job["job_id"]: job for job in kept}, **{job["job_id"]: job for job in scoped["jobs"]})
    # 0H9 r3: in the whole read's order (`projection.run_order`), a new Run in its place.
    order = [one for one in order if one in found]
    order += [one for one in found if one not in set(order)]
    return merged_status(scoped, jobs, [found[one] for one in order])


def read_status(job_store, *, authority_uuid, incarnation, clock, control_store=None, observation_factory=None, authority_store=None, instance_id=None, job_ids=None, warm=None,
                mailbox=None):
    """Load each owner's records once, release its boundary, then derive views.

    04B: `warm` (`WarmReads`) keeps proven-version memos across reads.
    092 M4: `mailbox`, a callable answering this instance's mailbox (`tools/mail_command.mailbox_state`), or None.
    """
    document = _read(job_store, authority_uuid=authority_uuid, incarnation=incarnation, clock=clock, control_store=control_store,
                     observation_factory=observation_factory, authority_store=authority_store, instance_id=instance_id, job_ids=job_ids, warm=warm)
    if job_ids is None:
        # 092 M4: THE instance `mail` member, composed ONCE here over every Job before any filter; every surface
        # (status text and JSON, the TUI, a replayed snapshot) reads it and none computes mail counts itself. A read
        # scoped to some Runs (`job_ids`) is no instance status, so it carries none.
        from .work_views import mail_member
        if (member := mail_member(document, mailbox() if mailbox is not None else None)) is not None:
            document['mail'] = member
    if warm is not None:
        # Only after a COMPLETE read: what it did not use is dropped (bounded).
        warm.sweep()
    return document


def _read(job_store, *, authority_uuid, incarnation, clock, control_store, observation_factory, authority_store, instance_id, job_ids, warm):
    from contextlib import ExitStack
    from . import project_views, admission_drain
    from .read_snapshot import load as load_jobs
    from ..worker_manager.read_snapshot import load as load_control
    from ..authority.read_snapshot import load as load_authority
    from ..authority import Authority, Refusal
    if observation_factory is not None and control_store is None:
        raise ValueError('an observation factory requires a control store')
    with ExitStack() as stack:
        jobs = stack.enter_context(JobStore.open_readonly(job_store, authority_uuid=authority_uuid, incarnation=incarnation, clock=clock))
        live_jobs = jobs
        before = warm.mark(job_store) if warm is not None and job_ids is None else None
        jobs = load_jobs(jobs, job_ids, rows=warm.rows_of(job_store, before) if before is not None else None)
        if before is not None:
            warm.bind(jobs, job_store, before)
        control = live_control = None
        if control_store is not None:
            control = stack.enter_context(ControlStore.open_readonly(control_store, incarnation=incarnation, clock=clock))
            live_control = control
            before = warm.mark(control_store) if warm is not None and job_ids is None else None
            control = load_control(control, jobs, all_records=job_ids is None, rows=warm.rows_of(control_store, before) if before is not None else None)
            if before is not None:
                warm.bind(control, control_store, before)
        # 0GC: this read's Authority snapshot is loaded BEFORE the status read, so a cancelled Run's cleanup is judged
        # with the attempt's live assignment counted (`projection.assignment_reader`), never shown complete while the
        # Authority still holds it.
        authority = None
        if authority_store is not None:
            try:
                authority = stack.enter_context(Authority.open_readonly(authority_store, expected_authority_uuid=authority_uuid, clock=jobs._now))
                authority = load_authority(authority)
            except (OSError, Refusal, ContractRefusal):
                authority = None  # The catalog reports the unavailable owner's evidence.

        def reader(jobs, control):
            observed = observation_factory(jobs, control) if observation_factory is not None else None
            if observed is not None and getattr(observed, 'close', None) is not None:
                stack.callback(observed.close)
            if control is None:
                return Unobserved()
            return _Observing(control, observed, authority=authority) if observed is not None else _ReadOnly(control, authority=authority)
        instant = clock()

        def read(holders):
            # 095: the first read uses the stores loaded above; a retry loads the holding Runs beside the selected
            # ones (`projection.read_with_holders`), and the rest of this read uses those stores.
            nonlocal jobs, control
            if holders:
                jobs = load_jobs(live_jobs, job_ids, holders)
                control = load_control(live_control, jobs) if live_control is not None else None
            with warm.deriving(jobs, control) if rows is not None else contextlib.nullcontext():
                return status(jobs, reader(jobs, control), observed_at=instant), jobs
        from .projection import read_with_holders
        rows = reuse = None
        if warm is not None and job_ids is None and live_control is not None:
            # 0GW: a whole warm read reads again only the Runs whose rows changed or that have not ended.
            rows, runs, attempts_of = _owned_rows(jobs, control), _run_identities(jobs, control), _attempts_of(jobs)
            previous = warm._previous
            reuse = warm.reusable(live_jobs, rows, runs, control, attempts_of, jobs)
        if reuse:
            document = _incremental(reuse, previous, live_jobs, live_control, jobs, control, attempts_of, reader, instant, warm)
        else:
            document = read_with_holders(read, job_ids)
        if rows is not None:
            warm.reused, warm.reread = len(reuse), len(document.get("jobs") or ()) - len(reuse)
            warm.keep(document, rows, runs, control, attempts_of, reuse)
        if authority_store is None:
            return document
        # 05S round 4 (T1): the cancel and re-run pair of a verifier-directory
        # refusal is printed only where `job replace-run` would accept the Run,
        # asked NOW, of the store itself and this read's Authority; never kept.
        from .projection import temp_space_exits_now
        document = temp_space_exits_now(document, live_jobs, authority)
        # 092 M3 (rule D): a mail hold's `job replace-run` exit only where that command would admit the Run now.
        from .mail_delivery import exits_now
        document = exits_now(document, live_jobs, control, authority)
        recovery = _recovery_evidence(document, control)
        document = project_views.catalog(document, authority_store, authority_uuid, jobs, control, authority, recovery)
        if instance_id is not None:
            try:
                if authority is None:
                    raise Refusal('Authority snapshot unavailable')
                # 03T: entry instants for the live allocations only, read
                # through a bounded indexed window (never the whole history).
                entries = None
                if live_control is not None:
                    from ..worker_manager.attempts import execution_entry_instants
                    live = sorted({row['assignment_id'] for row in jobs._connection.tables['stage_allocations']
                                   if row['allocation_state'] != 'released'})
                    with live_control.snapshot():
                        entries = {one: found for one in live
                                   if (found := execution_entry_instants(live_control, one)) is not None}
                # 0H9: a warm whole read keeps each reused Run's terminality (`WarmReads.states`).
                settled = None if rows is None else admission_drain.terminal_of(warm.states(jobs, control, reuse or {}))
                document['admission_control'] = admission_drain.report(jobs, control, authority, instance_id, authority_store=authority_store, jobs=document['jobs'], entries=entries,
                                                                       settled=settled)
                # Job 0ET: each worker that lacks its credential says so, with its exits (`account_pause.unavailable`).
                from . import account_pause
                account_pause.publish_unavailable(document['admission_control'], jobs)
            except (OSError, Refusal, ContractRefusal) as exc:
                document['admission_control'] = dict(instance_id=instance_id, unavailable=str(exc))
        return document


def _recovery_evidence(document, control):
    """Compose bounded provider-home metadata from the detached selection."""
    from ..worker_manager import model_attribution, provider_home, workspaces
    evidence = {}
    for run in document.get('jobs', []):
        for stage in run.get('stages', []):
            attempt = stage.get('attempt_id')
            if attempt is None:
                continue
            value = dict(availability='unavailable', reason='provider selection unavailable')
            try:
                selection = model_attribution.selection_of(control, attempt) if control is not None else None
                if selection is not None:
                    delivery = selection['delivery']
                    value = provider_home.recovery_evidence_of(selection['home_root'], delivery['home_identity'],
                                                              delivery['contract']['adapter']['credential']['path'],
                                                              import_id=workspaces.import_id(control))
            except (ContractRefusal, OSError, ValueError, TypeError, KeyError):
                pass
            evidence[attempt] = value
    return evidence


def _read_status(job_store, **kwargs):
    return read_status(job_store, **kwargs)


class _Observing:
    """`_ReadOnly` plus ONE durable-file read, and still no act.

    W85500. THE ONE THING IT ADDS is the exchange observation, which is a read
    of files a worker wrote and this manager's launch delivery named. It
    remains read-only in the sense that matters: it issues no offer, takes no
    claim, applies no canonical ending, and -- the one this Work had to be
    careful about -- performs NO RUNTIME REFRESH.

    WHY THE RUNTIME AXIS IS DELIBERATELY LEFT STALE HERE. Refreshing it means
    `reconcile_runtime`, which RECORDS what it saw; a status command that did
    that would be a read that mutates the control store. So the runtime axis
    in a status document is exactly as fresh as the serving loop that last
    advanced the store, and a store nobody is advancing reports what nobody
    advanced. That is the honest answer, and it is why this class inherits
    `refresh_runtime` answering `None` rather than being given a capability.
    """

    canonical = True

    def __init__(self, control, observed, *, authority=None):
        self._control = control
        self._observed = observed
        self.authority = authority  # 0GC: a READ-ONLY Authority snapshot, or None (`projection.assignment_reader`)
        self._operations = ManagerOperations(
            control, None, mint_bearer=_refuses, deliver_bearer=_refuses,
            observe_exchange=_exchange_read(observed),
            # W126558: AND THE OTHER READ, BY NAME AND ONLY IF IT IS THERE.
            # An observation factory composed before this member existed is
            # still a complete one -- an integration read it does not have is
            # a deployment with no integration to observe, which is exactly
            # what `None` says. Taken by name for `_exchange_read`'s reason:
            # passing the object would hand this composition whatever else it
            # happened to carry.
            observe_integration=_integration_read(observed))

    @property
    def temp_space(self):
        """05J: the INSTALLED worker temp-space policy (storage, and the
        setting and its complete command resolved at each use), so read-only
        status projects the real policy; None when this observation carries
        none. A read: it reserves and writes nothing."""
        try:
            return getattr(self._observed, 'temp_space', None)
        except ContractRefusal:
            return None

    @property
    def deployment(self):
        """06A: the two read-only stores a cancelled Run's leftovers are read
        from (`projection.facts_reader`, `projection.integration_reader`):
        this read's control store and the observation's coordinator snapshot,
        when it holds one. By name, for `_exchange_read`'s reason: nothing
        else of the observation is passed through."""
        return _deployment(self._control, getattr(self._observed, 'integration', None))

    @property
    def temp_space_unassessed(self):
        """05J: True when this reader holds no installed temp-space policy,
        so status says the temp-space assessment is unavailable to it rather
        than show a ready stage as an ordinary queue."""
        return self.temp_space is None

    def for_snapshot(self, snapshot):
        from copy import copy
        from ..worker_manager.read_snapshot import load
        result = copy(self)
        result._control = load(self._control, snapshot['store'], all_records=getattr(snapshot['store'], '_status_all_jobs', True))
        result._operations = copy(self._operations)
        result._operations.control = result._control
        prepare = getattr(self._observed, 'for_snapshot', None)
        if prepare is not None:
            result._observed = prepare(snapshot['store'], result._control)
            result._operations._observe_exchange = _exchange_read(result._observed)
            result._operations._observe_integration = _integration_read(result._observed)
        return result

    def canonical_operation(self, act, offer_id):
        return self._operations.canonical_operation(act, offer_id)

    def receipt_of(self, operation_id):
        return self._operations.receipt_of(operation_id)

    def observe(self, stage):
        return self._operations.observe(stage)

    def refresh_runtime(self, stage):
        """Never. See the class docstring: this one would WRITE."""
        return None

    def verifier_diagnostics(self, stage):
        from ..worker_manager.verifier_diagnostics import reports
        return reports(self._control, stage)

    def attempt_cause_history(self, stage):
        """W102482 (00A): each non-current attempt's retained cause records."""
        return self._operations.attempt_cause_history(stage)

    def provider_sessions(self, stage):
        """Job 05K: each attempt's resumed-or-fresh label."""
        from ..worker_manager.session_continuity import labels_of
        return labels_of(self._control, stage)

    def review_rounds(self, store, job_id, stages, *, gathered=None):
        from .run_progress import review_rounds
        return review_rounds(store, self._control, job_id, stages, gathered=gathered)

    def superseded_attempts(self, store, job_id, stages):
        """Job 055: why each superseded implementation attempt ended."""
        from .run_progress import superseded_attempts
        return superseded_attempts(store, self._control, job_id, stages)

    def review_verdict(self, *, attempt_id, generation):
        """W385263: the verdict bound to this review attempt and its candidate."""
        return review_verdicts.matching(self._control, attempt_id=attempt_id, generation=generation)

    def review_holders(self, *, authority_uuid, work_id, line_id):
        """0H7 (review r1 9, r2): who holds an active review attachment on the Run's own LINE_ID (`review_cycles.holders`)."""
        from ..worker_manager.review_cycles import holders
        return holders(self._control, authority_uuid=authority_uuid, work_id=work_id, line_id=line_id)

    def mail_unhandled(self, store, job_id):
        """092 M3: the cross-team messages this Run never handled (`mail_delivery.unhandled`)."""
        from .mail_delivery import unhandled
        return unhandled(store, self._control, job_id)


def _exchange_read(observed):
    """The one member an observation factory is allowed to contribute.

    Taken by NAME from the object rather than accepting the object itself as a
    capability: a factory that also carried a dispatch or an ending would hand
    those to `ManagerOperations` if the whole object were passed through, and
    the point of this composition is that it cannot.
    """
    read = getattr(observed, "observe_exchange", None)
    if read is None:
        raise SystemExit(
            "--observe names a factory whose object has no observe_exchange; "
            "an observation surface that cannot read the exchange is the "
            "default this operand exists to replace")
    return read


def _integration_read(observed):
    """The optional second member an observation factory may contribute.

    OPTIONAL WHERE THE EXCHANGE READ IS REQUIRED, and the difference is the
    whole compatibility rule: `--observe` exists to read the exchange, so a
    factory that cannot is the default this operand replaces; an integration
    read is a later capability, and a factory composed without one keeps its
    exact previous behaviour rather than becoming invalid.

    IT GAINS NOTHING ELSE. This surface still performs no refresh and no
    serving act; what it adds is one more read of what a deployment already
    knows.
    """
    return getattr(observed, "observe_integration", None)


def _deployment(control, integration):
    """06A/I141: the read-only stores a reader's `deployment` names, by name and nothing else."""
    from types import SimpleNamespace
    return SimpleNamespace(control=control, integration=integration)


class _ReadOnly:
    """The manager's public READS, with every act refused.

    `status` is a read-only surface and this is what makes that a mechanism
    rather than a promise: the object it is handed cannot issue an offer, take
    a claim, or apply a canonical ending, because it has no method that does.

    WHAT THAT COSTS, STATED RATHER THAN HIDDEN. A status run reports the
    pipeline as this store has RECORDED it, plus the canonical observation of
    each stage's current episode. An offer that ended after the last sweep is
    canonically over and not yet recorded here, so the stage still reads
    `offered` until a serving reconciler attaches and applies it. A serving
    deployment is therefore at most one tick behind; a store nobody is
    advancing is exactly as behind as "nobody looked", which is the honest
    answer for a read-only view of it.
    """

    canonical = True

    # 05S (review r5 finding 6): THIS BARE READER HOLDS NO INSTALLED TEMP-SPACE
    # POLICY AND SAYS SO. It was the one `_Observing` reader that answered
    # `temp_space_unassessed`; a status read with a control store and no
    # observation factory showed a ready stage as an ordinary queue it had
    # never assessed. Class constants: nothing here can ever resolve a policy.
    temp_space = None
    temp_space_unassessed = True

    def __init__(self, control, *, authority=None):
        self._control = control
        # 0GC: a READ-ONLY Authority snapshot, or None: only its reads are used (`projection.assignment_reader`).
        self.authority = authority
        # NO PORT, because none of the three members below reaches one: the
        # authority is spoken to by acts, and this object has none. Handing it
        # a real session would put a capability inside a read-only surface for
        # nothing to use.
        self._operations = ManagerOperations(
            control, None, mint_bearer=_refuses, deliver_bearer=_refuses)

    @property
    def deployment(self):
        """I141: this read's control store, as `_Observing.deployment` gives it, so a
        cancelled Run's leftovers (its workspace token included) are judged from the same
        facts on every reader (`projection.cleanup_readers`). No coordinator: it holds none."""
        return _deployment(self._control, None)

    def for_snapshot(self, snapshot):
        from copy import copy
        from ..worker_manager.read_snapshot import load
        result = copy(self)
        result._control = load(self._control, snapshot['store'], all_records=getattr(snapshot['store'], '_status_all_jobs', True))
        result._operations = copy(self._operations)
        result._operations.control = result._control
        return result

    def canonical_operation(self, act, offer_id):
        return self._operations.canonical_operation(act, offer_id)

    def receipt_of(self, operation_id):
        return self._operations.receipt_of(operation_id)

    def observe(self, stage):
        return self._operations.observe(stage)

    def verifier_diagnostics(self, stage):
        from ..worker_manager.verifier_diagnostics import reports
        return reports(self._control, stage)

    def attempt_cause_history(self, stage):
        """W102482 (00A): each non-current attempt's retained cause records."""
        return self._operations.attempt_cause_history(stage)

    def provider_sessions(self, stage):
        """Job 05K: each attempt's resumed-or-fresh label."""
        from ..worker_manager.session_continuity import labels_of
        return labels_of(self._control, stage)

    def review_rounds(self, store, job_id, stages, *, gathered=None):
        from .run_progress import review_rounds
        return review_rounds(store, self._control, job_id, stages, gathered=gathered)

    def superseded_attempts(self, store, job_id, stages):
        """Job 055: why each superseded implementation attempt ended."""
        from .run_progress import superseded_attempts
        return superseded_attempts(store, self._control, job_id, stages)

    def review_verdict(self, *, attempt_id, generation):
        """W385263: the verdict bound to this review attempt and its candidate."""
        return review_verdicts.matching(self._control, attempt_id=attempt_id, generation=generation)

    def review_holders(self, *, authority_uuid, work_id, line_id):
        """0H7 (review r1 9, r2): who holds an active review attachment on the Run's own LINE_ID (`review_cycles.holders`)."""
        from ..worker_manager.review_cycles import holders
        return holders(self._control, authority_uuid=authority_uuid, work_id=work_id, line_id=line_id)

    def mail_unhandled(self, store, job_id):
        """092 M3: the cross-team messages this Run never handled (`mail_delivery.unhandled`)."""
        from .mail_delivery import unhandled
        return unhandled(store, self._control, job_id)

    # NO `attach` AND NO `drain`, and review [P2, 2026-09-03] is why the
    # earlier draft's were removed rather than wired up. Attaching asks the
    # manager to republish canonical state; APPLYING what comes back ends an
    # episode, which is a durable act. A read-only surface performs none, so a
    # status run that attached would either write -- and stop being read-only
    # -- or drain assertions into a handler that ignored them, which is an
    # operator being told a fact was consumed when it was discarded. This
    # object has exactly the members `status` calls, and the serving
    # reconciler is the one consumer that attaches.


def _refuses(*ignored):
    raise ContractRefusal(
        "refused", "capability",
        "the status surface holds no authority capability; reading a status "
        "never mints, delivers or spends one")



def legacy_run_lineage(connection):
    """Read proved associations from original records, never stage/name guesses.

    Used by the offline converter and for Runs created since conversion. A
    missing binding is explicitly unbound. Incomplete recovery admissions hold
    conversion rather than being confused with completed recovery selections.
    """
    import json
    from . import creation, fresh_attempt, publication_recovery
    operations = [dict(row) for row in connection.execute("SELECT rowid,* FROM operations WHERE state='committed' ORDER BY rowid")]
    identities = {row[0] for row in connection.execute('SELECT job_id FROM jobs')} | {row[0] for row in connection.execute('SELECT job_id FROM manual_jobs')}
    rows = {job: dict(job_id=job, work_id=None, predecessor=None, receipt_operation=None, receipt=None) for job in sorted(identities)}
    for op in operations:
        if op['kind'] != creation.PROJECT_BIND_KIND:
            continue
        value = json.loads(op['result'])
        job = value['job_id']
        if job not in rows:
            refuse('incomplete project binding for Run ' + job)
        if rows[job]['work_id'] not in (None, value['work_id']):
            refuse('ambiguous Run association for ' + job)
        rows[job].update(work_id=value['work_id'], receipt_operation=op['operation_id'], receipt=op['result'])
    completed = {}
    for op in operations:
        if op['kind'] not in (fresh_attempt.ADMIT_KIND, publication_recovery.ADMITTED_KIND):
            continue
        value = json.loads(op['result'])
        job, prior = value['job_id'], value['prior_job_id']
        if job not in rows or prior not in rows or job in completed:
            refuse('ambiguous recovery identity or completion for ' + job)
        work = value.get('work_id') or value.get('work', {}).get('work_id')
        if not work or rows[job]['work_id'] not in (None, work):
            refuse('recovery Work association differs for ' + job)
        # The completion receipt is the owning admission's proof of its
        # barrier. Require its positive evidence as well as its kind.
        evidence = value.get('exclusion')
        if not isinstance(evidence, dict) or not evidence:
            refuse('recovery acting ownership has no exclusion evidence for ' + job)
        for proof in evidence.values():
            if not isinstance(proof, dict):
                refuse('malformed recovery exclusion for ' + job)
            if op['kind'] == publication_recovery.ADMITTED_KIND:
                if proof.get('ceased') is not True:
                    refuse('recovery acting ownership is ambiguous for ' + job)
            elif not ((proof.get('runtime') in fresh_attempt.CEASED_RUNTIME
                       and proof.get('cleanup') in fresh_attempt.SETTLED_CLEANUP
                       and proof.get('resource') in ('returned', 'never acquired: this attempt was never launched'))
                      or (proof.get('runtime') is None and str(proof.get('basis', '')).startswith('no attempt was ever recorded'))):
                refuse('recovery acting ownership is ambiguous for ' + job)
        rows[job].update(work_id=work, predecessor=prior, receipt_operation=op['operation_id'], receipt=op['result'])
        completed[job] = op['rowid']
    for op in operations:
        if op['kind'] in (fresh_attempt.INTENT_KIND, publication_recovery.INTENT_KIND):
            value = json.loads(op['result'])
            if value['job_id'] not in completed:
                refuse('pending recovery admission holds conversion: ' + op['operation_id'])
    for job, row in rows.items():
        works = {one[0] for one in connection.execute('SELECT DISTINCT work_id FROM stages WHERE job_id=?', (job,))}
        if row['work_id'] is not None and works and works != {row['work_id']}:
            refuse('Run binding differs from its admitted Work stages: ' + job)
    successors = {}
    for job, row in rows.items():
        prior = row['predecessor']
        if prior is None:
            continue
        if rows[prior]['work_id'] != row['work_id']:
            # A historical fresh attempt can explicitly target a different
            # Work. Preserve the lineage; never merge those item identities.
            continue
        if prior in successors:
            refuse('ambiguous recovery order after ' + prior)
        successors[prior] = job
        if prior in completed and completed[prior] >= completed[job]:
            refuse('recovery receipts contradict predecessor order')
    for job in rows:
        seen = set()
        current = job
        while current is not None:
            if current in seen:
                refuse('cyclic recovery order')
            seen.add(current)
            current = rows[current]['predecessor']
    return list(rows.values())


def read_run_history(job_store, *, authority_uuid, incarnation, clock, authority_store, work_id):
    """Owner read composition; no runtime calls and no cross-store transaction."""
    from ..authority import Authority
    with Authority.open_readonly(authority_store, expected_authority_uuid=authority_uuid) as authority:
        history = authority.job_runs(work_id)
    with JobStore.open_readonly(job_store, authority_uuid=authority_uuid, incarnation=incarnation, clock=clock) as jobs:
        lineage = {row['job_id']: row for row in jobs.run_lineage()}
    return dict(history, runs=[dict(selection=entry, lineage=lineage.get(entry['job_id'])) for entry in history['history']])


def replacement_run_lineage(connection, legacy):
    """Compose new inert reservations without reinterpreting legacy receipts."""
    import json
    from ..contracts import digest
    from . import run_replacement
    from .store import job_signature
    rows = {row['job_id']: row for row in legacy}
    reservations = {}
    for op in connection.execute("SELECT * FROM operations WHERE kind=? AND state='committed' ORDER BY rowid", (run_replacement.RESERVE,)):
        value = json.loads(op['result'])
        job = value['job_id']
        if job in rows or job in reservations or op['operation_id'] != run_replacement.RESERVE + ':' + value['operation_id']:
            refuse('replacement identity collides with existing Run')
        operands = {key: item for key, item in value.items() if key not in ('original_review_base', 'request_digest', 'at')}
        if op['signature'] != job_signature(run_replacement.RESERVE, operands) or value['request_digest'] != digest(operands):
            refuse('replacement reservation differs from its original operands')
        reservations[job] = value
        rows[job] = dict(job_id=job, work_id=None, predecessor=None, receipt_operation=op['operation_id'], receipt=op['result'])
    for op in connection.execute("SELECT * FROM operations WHERE kind=? AND state='committed' ORDER BY rowid", (run_replacement.BIND,)):
        value = json.loads(op['result'])
        job = value['job_id']
        reserved = reservations.get(job)
        if reserved is None:
            refuse('replacement binding has no reservation')
        selection = value['selection']
        if op['signature'] != job_signature(run_replacement.BIND, dict(reservation=reserved, selection=selection)):
            refuse('replacement binding differs from its original operands')
        if (value['reservation_digest'] != digest(reserved) or selection['reservation_digest'] != digest(reserved)
                or op['operation_id'] != run_replacement.BIND + ':' + reserved['operation_id']
                or selection['reservation_operation'] != reserved['operation_id']
                or selection['authority_uuid'] != reserved['authority_uuid']
                or selection['revision'] != reserved['expect_revision'] + 1
                or value['original_review_base'] != reserved['original_review_base'] or value['retained'] != reserved['retained']
                or any(value[key] != reserved[key] or selection[key] != reserved[key] for key in ('job_id', 'work_id', 'predecessor'))):
            refuse('replacement binding differs from its reserved contract')
        if run_replacement.withdrawn_in(connection, reserved['operation_id']) is not None:
            # 03F: an owner-withdrawn, never-admitted successor confers no
            # lineage; the predecessor may be replaced again.
            continue
        prior = rows.get(value['predecessor'])
        if prior is None or prior['work_id'] != value['work_id']:
            refuse('replacement predecessor belongs to another Job')
        if any(row['predecessor'] == value['predecessor'] and row['work_id'] == value['work_id'] for row in rows.values()):
            refuse('replacement predecessor already has a successor')
        rows[job] = dict(job_id=job, work_id=value['work_id'], predecessor=value['predecessor'],
                         receipt_operation=op['operation_id'], receipt=op['result'])
    return list(rows.values())
