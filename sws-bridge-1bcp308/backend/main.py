"""Local academic Civic Interoperability Bridge API. Run with one Uvicorn worker."""
from __future__ import annotations
from pathlib import Path  # Skip this if it's already imported
from fastapi.staticfiles import StaticFiles

import asyncio
import json
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Annotated, Any, Literal
from uuid import uuid4

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, Field, model_validator

import database as db
import saga_engine as saga
import translator


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    yield


app = FastAPI(title='Civic Interoperability Bridge (SWS-1BCP308)', lifespan=lifespan)
FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
app.mount("/ui", StaticFiles(directory=FRONTEND_DIR, html=True), name="ui")

app.add_middleware(CORSMiddleware, allow_origins=['*'], allow_credentials=False,
                   allow_methods=['*'], allow_headers=['*'])
# Serializes API mutations against demo reset within this single process.
mutation_lock = asyncio.Lock()
Dept = Literal['KSPCB', 'BESCOM', 'FACTORIES']
Risk = Literal['Green', 'Orange', 'Red']
Nonempty = Annotated[str, Field(min_length=1, pattern=r'\S')]
Number = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Canonical(StrictModel):
    enterprise_name: Nonempty
    manager_name: Nonempty
    power_kw: Number
    risk_category: Risk
    plot_area_sqm: Number


class ApplicationCreate(Canonical):
    ubid: Nonempty | None = None


class CanonicalPatch(StrictModel):
    enterprise_name: Nonempty | None = None
    manager_name: Nonempty | None = None
    power_kw: Number | None = None
    risk_category: Risk | None = None
    plot_area_sqm: Number | None = None

    @model_validator(mode='after')
    def nonempty_patch(self):
        if not self.model_fields_set or any(getattr(self, k) is None for k in self.model_fields_set):
            raise ValueError('Provide at least one non-null canonical field')
        return self


class Amendment(StrictModel):
    updated_fields: CanonicalPatch


class Webhook(StrictModel):
    ubid: Nonempty
    new_status: Literal['PENDING_REVIEW', 'AMENDMENT_PENDING', 'APPROVED', 'REJECTED']
    updated_legacy_fields: dict[str, Any] = Field(default_factory=dict)
    dept_version: int = Field(ge=1, strict=True)


class Resolution(StrictModel):
    resolution_choice: Literal['KEEP_SWS', 'ACCEPT_DEPT']
    nodal_notes: str = ''


class OfficerAction(StrictModel):
    action: Literal['APPROVE', 'REJECT', 'MODIFY_FIELDS']
    updated_fields: dict[str, Any] | None = None
    remarks: str | None = None


def require_master(ubid: str):
    row = db.get_master_application(ubid)
    if row is None:
        raise HTTPException(404, detail='Application not found')
    return row


def decoded(row: dict, fields: tuple[str, ...]) -> dict:
    result = dict(row)
    for key in fields:
        if result.get(key) is not None:
            result[key] = json.loads(result[key])
    return result


def rows_for(conn, table: str, ubid: str):
    # Table names are fixed internally, never supplied by an API caller.
    if table not in {'audit_ledger', 'idempotency_stickers'}:
        raise ValueError('Invalid table')
    order = 'id' if table == 'audit_ledger' else 'created_at, sticker_id'
    return [dict(r) for r in conn.execute(f'SELECT * FROM {table} WHERE ubid=? ORDER BY {order}', (ubid,))]


def timeline(ubid: str):
    with db.connection() as conn:
        return [decoded(r, ('details',)) for r in rows_for(conn, 'audit_ledger', ubid)]


def checked(result: dict):
    if result.get('ok') is False:
        raise HTTPException(409, detail=result)
    return result


async def invoke(fn, *args):
    try:
        return checked(await fn(*args))
    except KeyError as exc:
        raise HTTPException(404, detail='Application or department link not found') from exc
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409, detail='Database uniqueness or integrity conflict') from exc
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from exc


@app.get('/health')
async def health():
    return {'status': 'ok', 'service': 'sws-bridge', 'port': 8000}


@app.post('/api/sws/applications', status_code=201)
async def create_application(body: ApplicationCreate):
    ubid = body.ubid or f'UBID-{datetime.now(timezone.utc).year}-{uuid4().hex[:12].upper()}'
    async with mutation_lock:
        if db.get_master_application(ubid):
            raise HTTPException(409, detail='UBID already exists')
        return await invoke(saga.submit_new_application, ubid, body.model_dump(exclude={'ubid'}))


@app.get('/api/sws/applications')
async def list_applications():
    with db.connection() as conn:
        applications = []
        for row in db.list_master_applications(conn=conn):
            applications.append({'master': decoded(row, ('canonical_data', 'conflict_details')),
                                 'department_links': [decoded(x, ('last_response',)) for x in db.list_department_links(row['ubid'], conn=conn)]})
    return {'count': len(applications), 'applications': applications}


@app.get('/api/sws/applications/{ubid}')
async def application_detail(ubid: str):
    with db.connection() as conn:
        master = db.get_master_application(ubid, conn=conn)
        if master is None:
            raise HTTPException(404, detail='Application not found')
        return {'master': decoded(master, ('canonical_data', 'conflict_details')),
                'department_links': [decoded(x, ('last_response',)) for x in db.list_department_links(ubid, conn=conn)],
                'idempotency_stickers': [decoded(x, ('response_snapshot',)) for x in rows_for(conn, 'idempotency_stickers', ubid)],
                'audit_ledger': [decoded(x, ('details',)) for x in rows_for(conn, 'audit_ledger', ubid)]}


@app.patch('/api/sws/applications/{ubid}')
async def amend_application(ubid: str, body: Amendment):
    async with mutation_lock:
        require_master(ubid)
        return await invoke(saga.handle_sws_amendment, ubid, body.updated_fields.model_dump(exclude_unset=True))


@app.post('/api/sws/applications/{ubid}/retry')
async def retry_application(ubid: str):
    async with mutation_lock:
        require_master(ubid)
        return await invoke(saga.retry_failed_departments, ubid)


@app.post('/api/webhooks/department/{dept_code}')
async def department_webhook(dept_code: Dept, body: Webhook):
    async with mutation_lock:
        require_master(body.ubid)
        return await invoke(saga.process_officer_webhook, body.ubid, dept_code, body.new_status,
                            body.updated_legacy_fields, body.dept_version)


@app.post('/api/kum/conflicts/{ubid}/resolve')
async def resolve(ubid: str, body: Resolution):
    async with mutation_lock:
        require_master(ubid)
        return await invoke(saga.resolve_conflict, ubid, body.resolution_choice, body.nodal_notes)


@app.get('/api/audit/{ubid}')
async def audit(ubid: str):
    require_master(ubid)
    return {'ubid': ubid, 'audit_ledger': timeline(ubid), 'integrity': db.verify_ledger_integrity(ubid)}


@app.post('/api/demo/officer-action/{dept_code}/{legacy_app_id}')
async def officer_proxy(dept_code: Dept, legacy_app_id: str, body: OfficerAction):
    """Demo UI alternative to calling the mock directly; forwards the resulting event."""
    async with mutation_lock:
        endpoint = translator.get_department_endpoint(dept_code).removesuffix('/submit')
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.post(f'{endpoint}/officer-action/{legacy_app_id}', json=body.model_dump(exclude_none=True))
        except httpx.RequestError as exc:
            raise HTTPException(502, detail='Officer action outcome uncertain; inspect the mock before retrying') from exc
        if response.status_code != 200:
            raise HTTPException(response.status_code, detail=response.text)
        record = response.json()
        fields = body.updated_fields or {} if body.action == 'MODIFY_FIELDS' else {}
        result = await invoke(saga.process_officer_webhook, record['ubid'], dept_code,
                              record['status'], fields, record['dept_version'])
        return {'officer_result': record, 'bridge_result': result}


@app.post('/api/demo/reset')
async def reset_demo(confirm: bool = False):
    if not confirm:
        raise HTTPException(400, detail='Destructive operation: pass ?confirm=true')
    async with mutation_lock:
        outcomes = {}
        async with httpx.AsyncClient(timeout=5.0) as client:
            for dept in db.DEPARTMENTS:
                url = translator.get_department_endpoint(dept).removesuffix('/submit') + '/reset'
                try:
                    response = await client.post(url)
                    outcomes[dept] = {'ok': response.status_code == 200, 'status_code': response.status_code}
                except httpx.RequestError as exc:
                    outcomes[dept] = {'ok': False, 'error': str(exc)}
        if not all(x['ok'] for x in outcomes.values()):
            raise HTTPException(502, detail={'error': 'Partial reset; Bridge data retained. Retry reset after restoring mocks.', 'departments': outcomes})
        try:
            with db.connection(write=True) as conn:
                for table in ('idempotency_stickers', 'department_links', 'audit_ledger', 'master_applications'):
                    conn.execute(f'DELETE FROM {table}')
                conn.execute("DELETE FROM sqlite_sequence WHERE name IN ('department_links','audit_ledger')")
        except sqlite3.Error as exc:
            raise HTTPException(500, detail='Mocks reset but Bridge reset failed; retry reset') from exc
        return {'ok': True, 'bridge_reset': True, 'departments': outcomes}


if __name__ == '__main__':
    import uvicorn
    uvicorn.run(app, host='127.0.0.1', port=8000, workers=1)
