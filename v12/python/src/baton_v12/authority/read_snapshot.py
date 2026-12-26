"""Detached Authority facts for the read-only Job/Work catalog."""
from ..records import Records

TABLES = ('work', 'work_label', 'fenced_generation', 'work_creation',
          'authorization_decision', 'work_display', 'work_short_id',
          'work_capture', 'work_objective_revision', 'work_job_selection', 'work_prerequisite',
          'work_run_history', 'work_run_state', 'work_project',
          'catalog_team', 'catalog_project', 'admission_permits', 'proposal', 'receipt', 'operation', 'assignment_event')
# 092 M4: one character past a mail record's byte cap (`mail.MAX_RECORD_BYTES`), so a longer line still reads as no record.
MAIL_LINE = 1025
# 0C1: the record, its newline and the header (`mail.MAX_HEADER_BYTES`): the head of each mail post, so a reply owed
# names its subject (`mail.summary`); never the body.
MAIL_HEAD = MAIL_LINE + 1 + 512


def load(authority):
    store = authority._core._store
    if isinstance(store._db, Records):
        return authority
    def read():
        tables = {'sqlite_master': [dict(row) for row in store._db.execute('SELECT rowid AS rowid, * FROM sqlite_master ORDER BY rowid')]}
        present = {row['name'] for row in tables['sqlite_master'] if row['type'] == 'table'}
        for table in TABLES:
            tables[table] = [dict(row) for row in store._db.execute('SELECT rowid AS rowid, * FROM ' + table + ' ORDER BY rowid')] if table in present else []
        if 'work_progress' in present:
            # 05N: the snapshot needs each Job's CURRENT status only; the history
            # stays in the store (`job status J`). One indexed query.
            tables['work_progress'] = [dict(row) for row in store._db.execute(
                'SELECT rowid AS rowid, * FROM work_progress WHERE seq IN '
                '(SELECT MAX(seq) FROM work_progress GROUP BY work_id) ORDER BY rowid')]
        # 092 M4: of the discussion, only the posts of `mail-*` threads and of each only its record and (0C1) header,
        # up to the blank line before the body (at most MAIL_HEAD characters; a record line over MAIL_LINE is no
        # record), so every Job's mail count and each reply owed is read here.
        tables['work_discussion'] = [dict(row) for row in store._db.execute(
            "SELECT rowid AS rowid, seq, work_id, thread, substr(body, 1, min(instr(body || char(10) || char(10), char(10) || char(10)) - 1, ?)) AS body "
            "FROM work_discussion WHERE thread GLOB 'mail-*' ORDER BY seq", (MAIL_HEAD,))] if 'work_discussion' in present else []
        return tables
    tables = store.read_snapshot(read)
    detached = type(store)(Records(tables), store._path, store.authority_uuid, readonly=True)
    return type(authority)(detached, clock=authority._core._clock, new_uuid=authority._core._new_uuid)
