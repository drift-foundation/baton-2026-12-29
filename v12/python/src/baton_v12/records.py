"""Owner record selection over a live connection or an operation-local snapshot.

The small relational surface keeps owner validation identical in both cases.
Snapshots contain rows, never a database connection or an executable query.
Only the materializer executes SQL; selecting a field from retained rows is a
Python lookup. Writes cannot use this surface.
"""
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

    def __init__(self, tables, *, errors=None):
        self.tables = tables
        self.errors = errors or {}
        self.indexes = {}

    def execute(self, *args, **kwargs):
        raise RuntimeError('SQL is forbidden during snapshot derivation')

    def candidates(self, table, equal):
        if table in self.errors:
            raise self.errors[table]
        rows = self.tables[table]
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


def store_watermark(store):
    """One store's change watermark: a Job store's facts mark
    (`JobStore.change_mark`, unmoved by the trusted-clock advance), any other
    store's `connection_watermark`; `None` when unreadable."""
    mark = getattr(store, "change_mark", None)
    if mark is not None:
        return mark()
    return connection_watermark(getattr(store, "_connection", None))


def watermark_memo(store, key, compute, *, copy=True, also=None, quiet=False):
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
    not discard it -- ONLY for a derivation whose `also` carries every activity value it reads.
    """
    import copy as copying
    connection = getattr(store, "_connection", None)
    if isinstance(connection, Records):
        if connection.warm is not None:
            # 04B: rows PROVEN to be one committed store version are keyed on
            # that version (and the caller's file identities) across reads.
            mark = connection.warm_quiet if quiet and connection.warm_quiet is not None else connection.warm_mark
            return connection.warm.memo(key, (mark, also), compute, store, copy=copy)
        if also is not None:
            return compute(store)
        held = connection.indexes.get(("journal", key))
        if held is None:
            held = connection.indexes[("journal", key)] = compute(store)
        return copying.deepcopy(held) if copy else held
    if connection is None or getattr(connection, "in_transaction", False) or not hasattr(store, "__dict__"):
        return compute(store)
    changed = store_watermark(store)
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

    def memo(self, key, mark, compute, store, *, copy=True):
        import copy as copying
        self.used.add(key)
        held = self.entries.get(key)
        if held is None or held[0] != mark:
            self.derived += 1
            held = self.entries[key] = (mark, compute(store))
        return copying.deepcopy(held[1]) if copy else held[1]

    def sweep(self):
        self.entries = {key: held for key, held in self.entries.items() if key in self.used}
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
        held = compute(store)
        connection.indexes[("memo", key)] = held
    return copy.deepcopy(held)
