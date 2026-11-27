"""Bridge-owned SQLite persistence. Never opens a department database."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Iterator

DB_PATH = Path(__file__).resolve().with_name('bridge.db')
GENESIS = 'GENESIS_0000'
DEPARTMENTS = ('KSPCB', 'BESCOM', 'FACTORIES')
STATUSES = ('NOT_STARTED', 'LOCKED_PREREQUISITE', 'PENDING_REVIEW',
            'AMENDMENT_PENDING', 'APPROVED', 'REJECTED', 'FAILED_RETRY', 'CONFLICT_HOLD')
ACTORS = ('CITIZEN', 'BRIDGE', 'KSPCB_OFFICER', 'BESCOM_OFFICER',
          'FACTORIES_OFFICER', 'KUM_NODAL')


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='microseconds')


def encode_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


@contextmanager
def connection(*, write: bool = False) -> Iterator[sqlite3.Connection]:
    """One transaction; closes on success or failure. Writers serialize early."""
    conn = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextmanager
def _use(conn: sqlite3.Connection | None, *, write: bool = False):
    if conn is not None:
        yield conn
    else:
        with connection(write=write) as owned:
            yield owned


def init_db() -> None:
    statements = [
        '''CREATE TABLE IF NOT EXISTS master_applications (
        ubid TEXT PRIMARY KEY, enterprise_name TEXT NOT NULL, canonical_data TEXT NOT NULL,
        version INTEGER NOT NULL DEFAULT 1 CHECK(version>=1),
        conflict_flag INTEGER NOT NULL DEFAULT 0 CHECK(conflict_flag IN (0,1)),
        conflict_details TEXT, created_at TEXT, updated_at TEXT)''',
        '''CREATE TABLE IF NOT EXISTS department_links (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ubid TEXT NOT NULL REFERENCES master_applications(ubid),
        dept_code TEXT NOT NULL CHECK(dept_code IN ('KSPCB','BESCOM','FACTORIES')),
        legacy_app_id TEXT, status TEXT NOT NULL CHECK(status IN
        ('NOT_STARTED','LOCKED_PREREQUISITE','PENDING_REVIEW','AMENDMENT_PENDING','APPROVED','REJECTED','FAILED_RETRY','CONFLICT_HOLD')),
        submission_type TEXT DEFAULT 'INITIAL' CHECK(submission_type IN ('INITIAL','AMENDMENT')),
        last_synced_version INTEGER DEFAULT 0 CHECK(last_synced_version>=0),
        last_known_dept_version INTEGER DEFAULT 0 CHECK(last_known_dept_version>=0),
        last_response TEXT, updated_at TEXT, UNIQUE(ubid,dept_code))''',
        '''CREATE TABLE IF NOT EXISTS idempotency_stickers (
        sticker_id TEXT PRIMARY KEY, ubid TEXT NOT NULL REFERENCES master_applications(ubid),
        dept_code TEXT NOT NULL CHECK(dept_code IN ('KSPCB','BESCOM','FACTORIES')),
        response_snapshot TEXT NOT NULL, created_at TEXT NOT NULL)''',
        '''CREATE TABLE IF NOT EXISTS audit_ledger (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ubid TEXT NOT NULL,
        actor TEXT NOT NULL CHECK(actor IN ('CITIZEN','BRIDGE','KSPCB_OFFICER','BESCOM_OFFICER','FACTORIES_OFFICER','KUM_NODAL')),
        action TEXT NOT NULL, details TEXT NOT NULL, prev_hash TEXT NOT NULL,
        entry_hash TEXT NOT NULL, timestamp TEXT NOT NULL)''',
        'CREATE INDEX IF NOT EXISTS audit_ubid_id ON audit_ledger(ubid,id)',
    ]
    with connection(write=True) as conn:
        for sql in statements:
            conn.execute(sql)


def _one(conn, sql, params):
    row = conn.execute(sql, params).fetchone()
    return dict(row) if row else None


def _hash(ubid, actor, action, details, prev_hash, timestamp):
    return hashlib.sha256('|'.join((ubid, actor, action, details, prev_hash, timestamp)).encode('utf-8')).hexdigest()


def log_audit_event(ubid: str, actor: str, action: str, details_dict: dict, *, conn=None) -> int:
    if actor not in ACTORS or not isinstance(details_dict, dict):
        raise ValueError('Invalid actor or audit details')
    details, timestamp = encode_json(details_dict), utc_now()
    with _use(conn, write=True) as c:
        row = c.execute('SELECT entry_hash FROM audit_ledger WHERE ubid=? ORDER BY id DESC LIMIT 1', (ubid,)).fetchone()
        prev = row['entry_hash'] if row else GENESIS
        cur = c.execute('INSERT INTO audit_ledger(ubid,actor,action,details,prev_hash,entry_hash,timestamp) VALUES(?,?,?,?,?,?,?)',
                        (ubid, actor, action, details, prev, _hash(ubid, actor, action, details, prev, timestamp), timestamp))
        return cur.lastrowid


def verify_ledger_integrity(ubid: str) -> dict:
    with connection() as c:
        rows = c.execute('SELECT * FROM audit_ledger WHERE ubid=? ORDER BY id', (ubid,)).fetchall()
    prev = GENESIS
    for r in rows:
        expected = _hash(r['ubid'], r['actor'], r['action'], r['details'], r['prev_hash'], r['timestamp'])
        if r['prev_hash'] != prev or r['entry_hash'] != expected:
            return {'valid': False, 'total_entries': len(rows), 'broken_at_id': r['id']}
        prev = r['entry_hash']
    return {'valid': True, 'total_entries': len(rows), 'broken_at_id': None}


def create_master_application(ubid: str, canonical_data: dict, *, conn=None) -> dict:
    now = utc_now()
    with _use(conn, write=True) as c:
        c.execute('INSERT INTO master_applications(ubid,enterprise_name,canonical_data,created_at,updated_at) VALUES(?,?,?,?,?)',
                  (ubid, canonical_data['enterprise_name'], encode_json(canonical_data), now, now))
        return get_master_application(ubid, conn=c)


def get_master_application(ubid: str, *, conn=None) -> dict | None:
    with _use(conn) as c:
        return _one(c, 'SELECT * FROM master_applications WHERE ubid=?', (ubid,))


def list_master_applications(*, conn=None) -> list[dict]:
    with _use(conn) as c:
        return [dict(r) for r in c.execute('SELECT * FROM master_applications ORDER BY ubid')]


def update_master_application(ubid: str, canonical_data: dict, expected_version: int, *, conn=None) -> dict:
    """Optimistic concurrency: update only a clean application at the expected version."""
    with _use(conn, write=True) as c:
        cur = c.execute('''UPDATE master_applications SET enterprise_name=?,canonical_data=?,version=version+1,updated_at=?
                           WHERE ubid=? AND version=? AND conflict_flag=0''',
                        (canonical_data['enterprise_name'], encode_json(canonical_data), utc_now(), ubid, expected_version))
        if cur.rowcount != 1:
            raise RuntimeError('Application missing, version collision, or CONFLICT_HOLD')
        return get_master_application(ubid, conn=c)


def set_master_conflict(ubid: str, details: dict | None, *, conn=None) -> None:
    if details is not None and not {'field','sws_value','dept_code','dept_value','detected_at'} <= details.keys():
        raise ValueError('Incomplete conflict details')
    with _use(conn, write=True) as c:
        cur = c.execute('UPDATE master_applications SET conflict_flag=?,conflict_details=?,updated_at=? WHERE ubid=?',
                        (int(details is not None), encode_json(details) if details is not None else None, utc_now(), ubid))
        if cur.rowcount != 1:
            raise KeyError(ubid)


def create_department_link(ubid: str, dept_code: str, status: str = 'NOT_STARTED', *, conn=None) -> dict:
    with _use(conn, write=True) as c:
        c.execute('INSERT INTO department_links(ubid,dept_code,status,updated_at) VALUES(?,?,?,?)', (ubid, dept_code, status, utc_now()))
        return get_department_link(ubid, dept_code, conn=c)


def get_department_link(ubid: str, dept_code: str, *, conn=None) -> dict | None:
    with _use(conn) as c:
        return _one(c, 'SELECT * FROM department_links WHERE ubid=? AND dept_code=?', (ubid, dept_code))


def list_department_links(ubid: str, *, conn=None) -> list[dict]:
    with _use(conn) as c:
        return [dict(r) for r in c.execute('SELECT * FROM department_links WHERE ubid=? ORDER BY id', (ubid,))]


def update_department_link(ubid: str, dept_code: str, *, conn=None, **changes) -> dict:
    allowed = {'legacy_app_id','status','submission_type','last_synced_version','last_known_dept_version','last_response'}
    if not changes or changes.keys() - allowed:
        raise ValueError('Empty or unsupported department-link update')
    if 'last_response' in changes and changes['last_response'] is not None:
        changes['last_response'] = encode_json(changes['last_response'])
    changes['updated_at'] = utc_now()
    with _use(conn, write=True) as c:
        cur = c.execute('UPDATE department_links SET '+','.join(f'{k}=?' for k in changes)+' WHERE ubid=? AND dept_code=?', (*changes.values(), ubid, dept_code))
        if cur.rowcount != 1:
            raise KeyError((ubid, dept_code))
        return get_department_link(ubid, dept_code, conn=c)


def make_sticker_id(ubid: str, dept_code: str, version: int) -> str:
    if dept_code not in DEPARTMENTS or type(version) is not int or version < 1:
        raise ValueError('Invalid sticker department or version')
    return f'{ubid}:{dept_code}:v{version}'


def get_sticker(sticker_id: str, *, conn=None) -> dict | None:
    with _use(conn) as c:
        return _one(c, 'SELECT * FROM idempotency_stickers WHERE sticker_id=?', (sticker_id,))


def save_sticker(ubid: str, dept_code: str, version: int, response_snapshot: dict, *, conn=None) -> dict:
    sticker = make_sticker_id(ubid, dept_code, version)
    snapshot = encode_json(response_snapshot)
    with _use(conn, write=True) as c:
        c.execute('INSERT INTO idempotency_stickers VALUES(?,?,?,?,?) ON CONFLICT(sticker_id) DO NOTHING',
                  (sticker, ubid, dept_code, snapshot, utc_now()))
        row = get_sticker(sticker, conn=c)
        if row['ubid'] != ubid or row['dept_code'] != dept_code or row['response_snapshot'] != snapshot:
            raise RuntimeError('Sticker already exists with a different response')
        return row


def delete_department_link(ubid: str, dept_code: str, *, conn=None) -> bool:
    with _use(conn, write=True) as c:
        return c.execute('DELETE FROM department_links WHERE ubid=? AND dept_code=?', (ubid,dept_code)).rowcount == 1


def delete_master_application(ubid: str, *, conn=None) -> bool:
    """Foreign keys prevent deleting a master with links or stickers; audit is retained."""
    with _use(conn, write=True) as c:
        return c.execute('DELETE FROM master_applications WHERE ubid=?', (ubid,)).rowcount == 1


if __name__ == '__main__':
    # Never add test applications to the real bridge.db.
    real_path = DB_PATH
    try:
        with TemporaryDirectory() as tmp:
            DB_PATH = Path(tmp) / 'bridge.db'
            init_db()
            with connection(write=True) as c:
                create_master_application('TEST-1', {'enterprise_name':'Demo'}, conn=c)
                create_department_link('TEST-1','KSPCB',conn=c)
                log_audit_event('TEST-1','BRIDGE','CREATED',{},conn=c)
                log_audit_event('TEST-1','CITIZEN','EDITED',{'field':'manager_name'},conn=c)
                save_sticker('TEST-1','KSPCB',1,{'ok':True},conn=c)
            assert verify_ledger_integrity('TEST-1') == {'valid':True,'total_entries':2,'broken_at_id':None}
            with connection(write=True) as c:
                c.execute("UPDATE audit_ledger SET action='TAMPERED' WHERE id=2")
            assert verify_ledger_integrity('TEST-1')['broken_at_id'] == 2
        DB_PATH = real_path
        init_db()
        print(f'database.py: PASS; initialized {DB_PATH}')
    finally:
        DB_PATH = real_path
