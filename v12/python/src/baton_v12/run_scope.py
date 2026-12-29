"""07F (R2): ONE snapshot loader for a status read, whole or scoped to some Runs.

The whole read and a scoped read (`job status J`) load every table with the same query. A scoped read adds one
filter, by Run identity: a record is left out only when it names another Run's identity and none of the selected
Runs'. A record that names no Run -- the deployment's own configuration acts, profiles, pauses, locks, capacity --
always comes along, so no reader keeps a list of the records a Run needs. `scope` is `(selected, others)`: the
selected Runs' identities and every other Run's, both sets of strings.

07F round 5 (R2): ONLY A RECORD THAT BELONGS TO A RUN IS FILTERED. A row belongs to the Runs its own
ownership columns name; a journalled act belongs to the Runs its SUBJECT names: a top-level ownership member of
its operands or of its result. 07Q: an OWNERSHIP FIELD is one named for a Run identity (`OWNERSHIP`: a Run's
job, stage, attempt, offer, Work or review line, qualified or not -- `prior_job_id`, `runtime_attempt_id`).
What the operator chooses -- a lock's or pause's `reason`, a `--request-id` (`operation_id`) -- never binds a
Run, whatever it spells. A deployment-wide act (a worker lock, an account pause) that LISTS live Runs inside its
result -- `live_stages`, `running` -- belongs to no Run and is always kept, so a scoped read sees every lock
and pause the whole read sees.
"""
import json

OWNERSHIP = ("job_id", "run_id", "stage_id", "attempt_id", "offer_id", "work_id", "line_id")
_NAMES = "IFNULL({column} IN (SELECT value FROM json_each(?)), 0)"
_ATOMS = ("EXISTS (SELECT 1 FROM json_each({column}{path}) WHERE (" + " OR ".join("key GLOB '*" + one + "'" for one in OWNERSHIP)
          + ") AND atom IN (SELECT value FROM json_each(?)))")


def owns(name):
    """Whether a column or member named `name` names a Run identity (`OWNERSHIP`, qualified or not)."""
    return isinstance(name, str) and name.endswith(OWNERSHIP)


def owners(table, row):
    """0GW: the Run identities a record of `table` (a row as a dict) belongs to, by the rule `where` filters by: its
    ownership columns' strings; for a journalled act (`operations`), the ownership members of its signed operands
    and of its result, top-level only. An empty set: the record names no Run."""
    if table != "operations":
        return {value for name, value in row.items() if owns(name) and isinstance(value, str)}
    found = set()
    for column, member in (("signature", "operands"), ("result", None)):
        try:
            held = json.loads(row.get(column) or "null")
        except (TypeError, ValueError):
            continue
        if member is not None and isinstance(held, dict):
            held = held.get(member)
        if isinstance(held, dict):
            found.update(value for name, value in held.items() if owns(name) and isinstance(value, str))
    return found


def atoms(row):
    """0H9: every string a record (a row as a dict) names at any depth -- a member of JSON text parsed, nested
    members included -- for a record no ownership names (`owners`): the warm whole read (`reading.WarmReads`)
    attributes a change of it to the Runs whose identities it names. Owner ruling 2026-12-28 (J15G item 3; 0J1's
    rule): never inside a list -- a deployment-wide act that LISTS Runs (a lock's `live_stages` and `running`, a
    pause) names none of them; it is read again only by the Runs whose view selected it (`WarmReads._selected`)."""
    found, pending = set(), list(row.values())
    while pending:
        one = pending.pop()
        if isinstance(one, str):
            found.add(one)
            if one[:1] == "{":
                try:
                    pending.append(json.loads(one))
                except ValueError:
                    pass
        elif isinstance(one, dict):
            pending.extend(one.values())
    return found


def where(connection, table, scope):
    """`(clause, operands)` that filters `table` by `scope`; `('', ())` for the whole table."""
    if scope is None:
        return "", ()
    selected, others = (json.dumps(sorted(one)) for one in scope)
    if table == "operations":
        # A journal binds its subject in its signed operands or its result: their top-level ownership members, never a list nested in them.
        names = [_ATOMS.format(column="signature", path=", '$.operands'"), _ATOMS.format(column="result", path="")]
    else:
        names = [_NAMES.format(column=row[1]) for row in connection.execute("PRAGMA table_info(" + table + ")")
                 if owns(row[1])]
    if not names:
        return "", ()
    any_of = "(" + " OR ".join(names) + ")"
    return " WHERE " + any_of + " OR NOT " + any_of, (selected,) * len(names) + (others,) * len(names)


def identities(connection, queries, *operands):
    """Every non-null string the `queries` (SQL selecting one column, each taking `operands`) answer."""
    found = set()
    for query in queries:
        found.update(row[0] for row in connection.execute(query, operands) if isinstance(row[0], str))
    return found
