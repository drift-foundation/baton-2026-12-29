"""Owner record selection over a live connection or an operation-local snapshot.

The small relational surface keeps owner validation identical in both cases.
Snapshots contain rows, never a database connection or an executable query.
Only the materializer executes SQL; selecting a field from retained rows is a
Python lookup. Writes cannot use this surface.
"""
import contextlib
import fnmatch
import json


class Row(dict):
    """The keyed and positional read interface of sqlite3.Row."""
    def __getitem__(self, key):
        return tuple(self.values())[key] if isinstance(key, int) else super().__getitem__(key)


class Rows:
    def __init__(self, rows):
        self._rows = iter(rows)

    def __iter__(self):
        return self._rows

    def fetchone(self):
        return next(self._rows, None)

    def fetchall(self):
        return list(self._rows)

    def close(self):
        self._rows = iter(())


class Records:
    """Detached rows. Any accidental SQL or write in derivation fails closed."""
    in_transaction = False
    # 04B: a warm reader's memo for THIS store across reads (`WarmScope`), and
    # the committed store version these rows are proven to be
    # (`reading.WarmReads.bind`). None: memos live on this snapshot only.
    warm = None
    warm_mark = None
    # 0GW: the same version by the store's facts mark alone (`FACTS_KEY`), unmoved by a liveness heartbeat; None when
    # it cannot be read. Only a memo asking for it (`watermark_memo(quiet=True)`) is keyed on it.
    warm_quiet = None
    # 0H9 r2: the version a warm reader keys a memo on that it drops when a row the memo selected changes
    # (`reading.WarmReads._versions`, `WarmScope.forget`); only a memo asking for it (`watermark_memo(owner=...)`) is.
    warm_rows = None
    # 0H9 r4: while a warm reader derives (`reading.WarmReads.deriving`), the selections each Run's own part of the
    # derivation made, by Run (`attributed`); None: not attributed.
    runs = None

    def __init__(self, tables, *, errors=None):
        self.reading = []       # 0H9 r2: the selections each derivation in progress makes (`_tracked`), innermost last
        self.tables = _Tables(tables, self.reading)
        self.errors = errors or {}
        self.indexes = {}

    def execute(self, *args, **kwargs):
        raise RuntimeError('SQL is forbidden during snapshot derivation')

    def candidates(self, table, equal):
        if table in self.errors:
            raise self.errors[table]
        if self.reading:
            self.reading[-1].add(_selection(table, equal))
        rows = dict.__getitem__(self.tables, table)
        if not equal:
            return rows
        keys = tuple(key for key, value in equal)
        identity = (table, keys)
        if identity not in self.indexes:
            index = {}
            for row in rows:
                index.setdefault(tuple(_value(row, key) for key in keys), []).append(row)
            self.indexes[identity] = index
        return self.indexes[identity].get(tuple(value for key, value in equal), ())


class _Tables(dict):
    """0H9 r3: a snapshot's tables by name. A derivation in progress (`_tracked`, `selecting`) that takes a whole table
    directly rather than through `Records.candidates` (capacity, temp space, the status allocations) selected every
    row of it."""

    def __init__(self, tables, reading):
        super().__init__(tables)
        self.reading = reading

    def __getitem__(self, table):
        if self.reading:
            self.reading[-1].add((table, ()))
        return super().__getitem__(table)

    def get(self, table, default=None):
        if self.reading:
            self.reading[-1].add((table, ()))
        return super().get(table, default)


def _value(row, key):
    column, *path = key.split('.')
    value = row[column]
    if path:
        value = json.loads(value) if value is not None else None
        for member in path:
            value = value.get(member) if isinstance(value, dict) else None
    return value


def _identifier(value):
    if value == '1':
        return '1'
    if not value or not all(word.isidentifier() for word in value.split('.')):
        raise ValueError('invalid record column')
    words = value.split('.')
    if len(words) == 1:
        return '"' + value + '"'
    return 'json_extract("' + words[0] + '\", ' + "'$." + '.'.join(words[1:]) + "')"


def read_rows(connection, table, *, columns=None, equal=(), null=(), nonnull=(), within=(), glob=(), order=(), limit=None, distinct=False):
    """Select owner rows; live callers retain transaction-time revalidation."""
    if not isinstance(connection, Records):
        parameters = []
        clauses = []
        for column, value in equal:
            clauses.append(_identifier(column) + ' = ?')
            parameters.append(value)
        clauses.extend(_identifier(column) + ' IS NULL' for column in null)
        clauses.extend(_identifier(column) + ' IS NOT NULL' for column in nonnull)
        for column, values in within:
            clauses.append(_identifier(column) + ' IN (' + ','.join('?' for _ in values) + ')')
            parameters.extend(values)
        for column, pattern in glob:
            clauses.append(_identifier(column) + ' GLOB ?')
            parameters.append(pattern)
        sql = 'SELECT ' + ('DISTINCT ' if distinct else '') + (', '.join(_identifier(c) for c in columns) if columns else '*') + ' FROM ' + _identifier(table)
        if clauses:
            sql += ' WHERE ' + ' AND '.join(clauses)
        if order:
            sql += ' ORDER BY ' + ', '.join(_identifier(c.lstrip('-')) + (' DESC' if c.startswith('-') else '') for c in order)
        if limit is not None:
            sql += ' LIMIT ?'
            parameters.append(limit)
        return connection.execute(sql, parameters)
    if any(value is None for column, value in equal):
        return Rows(())
    rows = [row for row in connection.candidates(table, equal)
            if all(_value(row, c) is None for c in null)
            and all(_value(row, c) is not None for c in nonnull)
            and all(_value(row, c) is not None and _value(row, c) in values for c, values in within)
            and all(_value(row, c) is not None and fnmatch.fnmatchcase(_value(row, c), pattern) for c, pattern in glob)]
    for column in reversed(order):
        key = column.lstrip('-')
        rows.sort(key=lambda row: (_value(row, key) is not None, _value(row, key)), reverse=column.startswith('-'))
    result = []
    seen = set()
    for row in rows:
        value = Row((c, 1 if c == '1' else row[c]) for c in columns) if columns else Row((c, v) for c, v in row.items() if c != 'rowid')
        if distinct:
            identity = tuple(value.values())
            if identity in seen:
                continue
            seen.add(identity)
        result.append(value)
    return Rows(result if limit is None else result[:limit])


def read_documents(connection, table, **selection):
    """Authority readers historically expose fresh dictionaries, not SQL rows."""
    return Rows(dict(row) for row in read_rows(connection, table, **selection))


# 0E3 (0GW: shared by both stores): THE FACTS MARK, a store's one change mark (`facts_in`): a counter every row
# write through a writable store handle moves (`mark_facts`, TEMP triggers -- nothing in the store's schema), except
# the writes a status view never shows: the Job store's trusted-clock watermark row, and (0GW) the control store's
# liveness heartbeat (`attempts.observe_activity`, which writes only an attempt's `activity_bytes` and
# `activity_at`: the publisher re-reads that one row at each re-render instead). `PRAGMA data_version` moves for
# every commit, so the publisher and the caches that mark a store by this row stay quiet on those.
FACTS_KEY = "store.facts"


def facts_in(connection):
    """0E3: the facts mark of the store open on `connection` (0 before its first write in a store written before
    the facts mark existed), or `None` when it cannot be read: a detached `Records` snapshot, a closed or contended
    handle -- never a cache key."""
    import sqlite3
    try:
        row = connection.execute("SELECT value FROM meta WHERE key = ?", (FACTS_KEY,)).fetchall()
    except (sqlite3.Error, RuntimeError, AttributeError):
        return None
    return int(row[0][0]) if row else 0


def mark_facts(connection, *, quiet_keys=(), quiet_columns=None):
    """0E3: TEMP triggers (this connection only) moving `FACTS_KEY` on every row written to any table, except the
    mark itself, the `meta` rows `quiet_keys` names, and (0GW) an UPDATE that sets only columns `quiet_columns`
    (`{table: (column, ...)}`) names: its trigger fires only when the statement sets another column."""
    bump = ("INSERT INTO meta (key, value) VALUES ('%s', '1') ON CONFLICT(key) DO "
            "UPDATE SET value = CAST(value AS INTEGER) + 1;" % FACTS_KEY)
    quiet = ", ".join("'%s'" % one for one in (*quiet_keys, FACTS_KEY))
    tables = [row[0] for row in connection.execute(
        "SELECT name FROM main.sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'").fetchall()]
    for table in tables:
        for event, row in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD")):
            when = " WHEN %s.key NOT IN (%s)" % (row, quiet) if table == "meta" else ""
            what = event
            if event == "UPDATE" and table in (quiet_columns or {}):
                shown = [one[1] for one in connection.execute('PRAGMA main.table_info("%s")' % table).fetchall()
                         if one[1] not in quiet_columns[table]]
                what = "UPDATE OF " + ", ".join('"%s"' % one for one in shown)
            connection.execute('CREATE TEMP TRIGGER IF NOT EXISTS "facts_%s_%s" AFTER %s ON main."%s"%s BEGIN %s END'
                               % (table, event.lower(), what, table, when, bump))


MEMO_ATTRIBUTE = "_journal_memo"


def connection_watermark(connection):
    """`(data_version, total_changes)` of one live connection, or `None`.

    `None` is the honest answer for anything that is not an open SQLite
    connection -- a detached `Records` snapshot, a closed handle -- and every
    caller treats `None` as "do not cache".
    """
    import sqlite3
    execute = getattr(connection, "execute", None)
    if execute is None:
        return None
    try:
        row = execute("PRAGMA data_version").fetchone()
    except (sqlite3.Error, RuntimeError):
        # `Records.execute` raises RuntimeError by contract; a closed or
        # contended handle answers its own error. Neither is a cache key.
        return None
    if row is None:
        return None
    return (row[0], connection.total_changes)


def fold_wal(connection, *, wait_ms=1000):
    """02L D-ai: THE ONE WAL FOLD a writable connection makes before it leaves (Job and Authority stores):
    checkpoint and truncate its WAL; never raises. 0EE: ONLY WHEN THE WAL HOLDS FRAMES. A TRUNCATE checkpoint
    of an empty WAL still resets it, which moves every other connection's `PRAGMA data_version` and the
    `-wal` mtime although nothing was written, so each writable open that changed nothing (a `mail receive`,
    the manager's mail intake) made the publisher read the whole instance again. A PASSIVE checkpoint
    answering no frames moves nothing."""
    import sqlite3
    try:
        if connection.in_transaction:
            return None
        connection.execute(f"PRAGMA busy_timeout = {int(wait_ms)}")
        passive = tuple(connection.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone())
        if passive[1] <= 0:          # (busy, frames in the WAL, frames checkpointed): -1 not WAL, 0 empty
            return passive
        return tuple(connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone())
    except sqlite3.Error:
        return None


def facts_mark(store):
    """0E3 (0HI: shared by the Job store's `change_mark` and the serving loop's control-store mark): the facts mark
    (`facts_in`) of the store open on `store._connection`, read again only once the connection's `(data_version,
    total_changes)` moved -- the mark cannot move otherwise -- so an unchanged store costs the pragma alone; None
    when unreadable (a store keeping no `meta` table included)."""
    moved = connection_watermark(getattr(store, "_connection", None))
    if moved is None:
        return None
    held = store.__dict__.get("_facts_seen")
    if held is None or held[0] != moved:
        held = store._facts_seen = (moved, facts_in(store._connection))
    return held[1]


def store_watermark(store):
    """One store's change watermark: a Job store's facts mark
    (`JobStore.change_mark`, unmoved by the trusted-clock advance), any other
    store's `connection_watermark`; `None` when unreadable."""
    mark = getattr(store, "change_mark", None)
    if mark is not None:
        return mark()
    return connection_watermark(getattr(store, "_connection", None))


def watermark_memo(store, key, compute, *, copy=True, also=None, quiet=False, owner=None):
    """047/047b: one derivation per store CHANGE, not per call.

    Keyed on the live connection's `(data_version, total_changes)` -- a Job
    store's on its facts mark (`change_mark`, 0E3) -- read BEFORE the
    derivation, so a commit landing meanwhile can only over-invalidate. Any
    write by this connection or a commit by another moves the key. A detached
    `Records` snapshot cannot change, so its answer is kept on the snapshot.
    INSIDE A TRANSACTION the mark counts uncommitted writes a rollback can
    remove, so nothing is read from or kept in the memo. A store without a
    readable watermark is never memoized; a refusal is never kept. Callers
    receive a deep copy unless `copy=False`, where they copy what they hand on.

    ONLY FOR DERIVATIONS OF THIS STORE'S ROWS (and files the rows pin by
    digest): anything read from a file that moves without a store write must
    not be keyed here UNLESS its identity is in `also`, a hashable value the
    caller read BEFORE calling (so a file moving mid-derivation can only
    over-invalidate). `also=None` from a caller means "no identity needed".
    A Records snapshot with `also` is not memoized: files move under it.

    0GW: `quiet=True` keys a WARM reader's entry on the store's facts mark (`Records.warm_quiet`) instead of its
    whole version, so a liveness heartbeat (`attempts.observe_activity`, the only write the facts mark ignores) does
    not discard it -- ONLY for a derivation whose `also` carries every activity value it reads. 0HI r3: and a LIVE
    store's (`facts_mark`, its watermark when unreadable): the serving scheduler's control store, whose every
    heartbeat re-derived each ended attempt at its next sweep (most of a backstop sweep's cost on PushCoin's store).

    0H9: `owner` (an attempt id, with `quiet`) keys a WARM reader's entry on its own rows instead (r2: on
    `Records.warm_rows`, which moves only for a read the reader did not compare with its predecessor): the reader
    drops it when a row its derivation selected changed (`WarmScope.forget`), so a change of a row it never read --
    another Run's, the instance's -- does not discard it.
    """
    import copy as copying
    connection = getattr(store, "_connection", None)
    if isinstance(connection, Records):
        if connection.warm is not None:
            # 04B: rows PROVEN to be one committed store version are keyed on
            # that version (and the caller's file identities) across reads.
            mark = connection.warm_quiet if quiet and connection.warm_quiet is not None else connection.warm_mark
            if quiet and owner is not None and connection.warm_rows is not None:
                mark = connection.warm_rows
            return connection.warm.memo(key, (mark, also), compute, store, copy=copy)
        if also is not None:
            return compute(store)
        held = connection.indexes.get(("journal", key))
        if held is None:
            held = connection.indexes[("journal", key)] = _tracked(connection, compute, store)
        else:
            _noted(connection, held[1])
        return copying.deepcopy(held[0]) if copy else held[0]
    if connection is None or getattr(connection, "in_transaction", False) or not hasattr(store, "__dict__"):
        return compute(store)
    quieted = facts_mark(store) if quiet else None
    changed = store_watermark(store) if quieted is None else ("facts", quieted)
    if changed is None:
        return compute(store)
    mark = (changed, also)
    memo = store.__dict__.setdefault(MEMO_ATTRIBUTE, {})
    held = memo.get(key)
    if held is None or held[0] != mark:
        held = memo[key] = (mark, compute(store))
    return copying.deepcopy(held[1]) if copy else held[1]


class WarmScope:
    """04B: one store's memo in a WARM status reader, kept across reads.

    An entry is `key -> (mark, value)`; the mark is the store version the
    detached rows were proven to be plus the caller's file identities, so
    the entry is used only for the same version and the same files. A
    refusal raises and is never kept. BOUNDED: `sweep` after each complete
    read drops every entry that read did not use, so the memo never holds
    more than one read's derivations (044: a long-lived reader must not grow).
    """

    def __init__(self):
        self.entries = {}
        self.used = set()
        self.derived = 0
        self._deriving = []     # 0J1 r3: the keys each derivation in progress used (`memo`)
        self.rows_mark = None   # J15G: the store's current `Records.warm_rows` version (`reading.WarmReads._versions`)

    def memo(self, key, mark, compute, store, *, copy=True):
        """0H9 r2: each entry also keeps the selections its derivation made (`_tracked`), for `forget`. 0J1 r3: and
        the keys its derivation used (a memo inside a memo: `ending._pending_endings` inside `pending_endings`'s), and
        using it uses them, so `sweep` never drops what a later miss of it would ask for."""
        import copy as copying
        self.used.add(key)
        if self._deriving:
            self._deriving[-1].add(key)
        held = self.entries.get(key)
        if held is None or held[0] != mark:
            self.derived += 1
            self._deriving.append(set())
            try:
                value, read = _tracked(store._connection, compute, store)
            finally:
                inner = frozenset(self._deriving.pop())
            held = self.entries[key] = (mark, value, read, inner)
            if self._deriving:
                self._deriving[-1].update(inner)
        else:
            _noted(store._connection, held[2])
            self.used.update(held[3])
            if self._deriving:
                self._deriving[-1].update(held[3])
        return copying.deepcopy(held[1]) if copy else held[1]

    def forget(self, changed):
        """0H9 r2: drop every entry whose derivation selected a row of `changed` (`{table: [row, ...]}`, each row
        added, removed or changed since the version its entries were derived on, `reading.WarmReads`), so an entry
        keyed on a Run's version (`watermark_memo(owner=...)`) is derived again exactly when a row it read changed."""
        self.entries = {key: held for key, held in self.entries.items()
                        if not any(selected(index, table, row) for index in [selection_index(held[2])] for table, rows in changed.items() for row in rows)}

    def sweep(self):
        """Drop every entry the read did not use -- J15G (0J1 r3 beside 0H9): but one keyed on the store's current
        rows version (`rows_mark`, `watermark_memo(owner=...)`): a read that reused every Run asks none of a Run's
        own derivations (`ending._pending_endings`), yet each stays exact until a row it read changes (`forget`)
        or the version moves (a read not compared with its predecessor); bounded by the store's rows."""
        self.entries = {key: held for key, held in self.entries.items()
                        if key in self.used or (self.rows_mark is not None and held[0][0] == self.rows_mark)}
        self.used = set()


def snapshot_memo(store, key, compute):
    """One derivation per detached snapshot, or a fresh one on a live store.

    Work 020 (2026-12-11). A status read asks some whole-store questions once
    per stage or worker; a detached `Records` snapshot cannot change, so the
    first complete answer is kept on it and every caller receives a copy. A
    refusal is never kept: it raises again on every call. A live store is
    never memoized.
    """
    import copy
    connection = getattr(store, "_connection", None)
    if not isinstance(connection, Records):
        return compute(store)
    held = connection.indexes.get(("memo", key))
    if held is None:
        held = connection.indexes[("memo", key)] = _tracked(connection, compute, store)
    else:
        _noted(connection, held[1])
    return copy.deepcopy(held[0])


def _tracked(connection, compute, store):
    """0H9 r2: `(compute(store), the selections it made)` over the detached snapshot `connection`: each `(table,
    equal)` it selected rows by (`Records.candidates`, before any other condition: a superset) and each a memo it
    used made, kept with that memo (`_noted`), so an enclosing derivation knows every row it depends on, whether its
    parts were derived or kept."""
    connection.reading.append(set())
    try:
        value = compute(store)
    finally:
        read = frozenset(connection.reading.pop())
        _noted(connection, read)
    return value, read


def tracked(store, compute):
    """0H9 r4: `(compute(store), the selections it made)` for a value one status derivation computes once and hands
    every Run's part (`used`), so each Run that uses it depends on the rows it was computed from
    (`attributed`); over a live store, `(compute(store), ())`."""
    connection = getattr(store, "_connection", None)
    return _tracked(connection, compute, store) if isinstance(connection, Records) else (compute(store), ())


def used(store, held):
    """0H9 r4: the value of `tracked`'s `held`, its selections counted for the derivation in progress."""
    connection = getattr(store, "_connection", None)
    if isinstance(connection, Records):
        _noted(connection, held[1])
    return held[0]


def _noted(connection, read):
    """0H9 r2: the selections a kept memo's derivation made, counted for the derivation in progress (`_tracked`)."""
    if connection.reading:
        connection.reading[-1].update(read)


@contextlib.contextmanager
def selecting(records):
    """0H9 r3: every selection (`(table, equal)`, as `_tracked`'s) the derivations over the detached snapshot `records`
    make while this is held, kept memos' included, into the set it yields -- for a warm reader, which rows a status
    read of some Runs depended on (`reading.WarmReads`)."""
    held = set()
    records.reading.append(held)
    try:
        yield held
    finally:
        _drop(records.reading, held)


def attributed(store, items, key):
    """0H9 r4: `items` (of a status derivation over the snapshot `store`), the selections made while each is the
    current one counted for `key(item)` alone (`Records.runs`), not for the derivation that holds it (`selecting`), so
    a warm reader keys each Run on the rows its own part selected. Unattributed (`runs` None): `items` as they are."""
    records = getattr(store, "_connection", None)
    if not isinstance(records, Records) or records.runs is None:
        yield from items
        return
    for item in items:
        with selecting(records) as held:
            try:
                yield item
            finally:
                records.runs.setdefault(key(item), set()).update(held)


def _drop(reading, held):
    """0H9 r4: a derivation's selections `held` leave the stack `reading`, with any left above it (one an
    interrupted inner derivation never removed: innermost last)."""
    position = next((index for index, one in enumerate(reading) if one is held), None)
    if position is not None:
        del reading[position:]


def selection_index(selections):
    """0H9 r3: `{table: {keys: {values}}}` of selections (`selecting`), for `selected`."""
    index = {}
    for table, equal in selections:
        index.setdefault(table, {}).setdefault(tuple(key for key, _value in equal), set()).add(tuple(value for _key, value in equal))
    return index


def selected(index, table, row):
    """0H9 r3: whether any selection of `index` (`selection_index`) selects `row` of `table`; when that cannot be told,
    it does."""
    for keys, values in index.get(table, {}).items():
        try:
            if tuple(_value(row, key) for key in keys) in values:
                return True
        except (KeyError, TypeError, ValueError):
            return True
    return False


def _selection(table, equal):
    """0H9 r2: `(table, equal)`, hashable; a selection whose values are not is the whole table's."""
    try:
        hash(equal)
    except TypeError:
        return table, ()
    return table, tuple(equal)
