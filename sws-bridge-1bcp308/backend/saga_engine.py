"""Prerequisite orchestration and conflict handling for the Civic Bridge."""
from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from functools import wraps
from uuid import uuid4

import adapter
import database as db
import translator

_LOCKS: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)


def serialized(fn):
    @wraps(fn)
    async def wrapped(ubid, *args, **kwargs):
        async with _LOCKS[ubid]:
            return await fn(ubid, *args, **kwargs)
    return wrapped


def master(ubid, conn=None):
    row = db.get_master_application(ubid, conn=conn)
    if not row:
        raise KeyError(ubid)
    return row, json.loads(row['canonical_data'])


def links(ubid, conn=None):
    return {r['dept_code']: r for r in db.list_department_links(ubid, conn=conn)}


def event(ubid, action, details, conn=None, actor='BRIDGE'):
    db.log_audit_event(ubid, actor, action, details, conn=conn)


def blocked(ubid):
    m, _ = master(ubid)
    if m['conflict_flag']:
        return 'CONFLICT_HOLD'
    if any(x['status'] == 'FAILED_RETRY' for x in links(ubid).values()):
        return 'Unresolved dispatch; retry or reconcile before changing the application'
    return None


def ready(dept, all_links):
    return all(all_links.get(p, {}).get('status') == 'APPROVED'
               for p in translator.get_prerequisites(dept))


async def unlock(ubid):
    result = {}
    m, data = master(ubid)
    if m['conflict_flag']:
        return result
    for dept, link in links(ubid).items():
        if link['status'] == 'LOCKED_PREREQUISITE' and ready(dept, links(ubid)):
            with db.connection(write=True) as conn:
                db.update_department_link(ubid, dept, status='NOT_STARTED', conn=conn)
                event(ubid, 'SAGA_PREREQUISITE_UNLOCKED', {'dept_code': dept}, conn)
            result[dept] = await adapter.dispatch_to_department(ubid, dept, data, m['version'])
    return result


@serialized
async def submit_new_application(ubid: str, canonical_data: dict) -> dict:
    db.init_db()
    if not ubid or not canonical_data.get('enterprise_name'):
        raise ValueError('ubid and enterprise_name are required')
    # Validate all mappings before creating any persistent state.
    for dept in db.DEPARTMENTS:
        translator.to_legacy(dept, canonical_data)
    with db.connection(write=True) as conn:
        db.create_master_application(ubid, canonical_data, conn=conn)
        event(ubid, 'SWS_APPLICATION_SUBMITTED', {'version': 1}, conn, 'CITIZEN')
        for dept in db.DEPARTMENTS:
            held = bool(translator.get_prerequisites(dept))
            db.create_department_link(ubid, dept, 'LOCKED_PREREQUISITE' if held else 'NOT_STARTED', conn=conn)
            if held:
                event(ubid, 'PREREQUISITE_HELD', {'dept_code': dept}, conn)
    dispatched = {}
    for dept in db.DEPARTMENTS:
        if not translator.get_prerequisites(dept):
            dispatched[dept] = await adapter.dispatch_to_department(ubid, dept, canonical_data, 1)
    return {'ok': True, 'ubid': ubid, 'version': 1, 'dispatches': dispatched,
            'department_links': list(links(ubid).values())}


@serialized
async def process_officer_webhook(ubid: str, dept_code: str, new_status: str,
                                  updated_legacy_fields: dict, dept_version: int) -> dict:
    dept = dept_code.strip().upper()
    if dept not in db.DEPARTMENTS or new_status not in {'PENDING_REVIEW','AMENDMENT_PENDING','APPROVED','REJECTED'}:
        raise ValueError('Invalid department or officer status')
    if type(dept_version) is not int or dept_version < 1:
        raise ValueError('Invalid department version')
    translated = translator.to_canonical(dept, updated_legacy_fields)
    with db.connection(write=True) as conn:
        m, data = master(ubid, conn)
        link = db.get_department_link(ubid, dept, conn=conn)
        if not link or not link['legacy_app_id']:
            return {'ok': False, 'error': 'Department has no submitted application'}
        if m['conflict_flag']:
            return {'ok': False, 'error': 'CONFLICT_HOLD'}
        if link['status'] == 'FAILED_RETRY':
            return {'ok': False, 'error': 'Reconcile pending dispatch first'}
        if dept_version < link['last_known_dept_version']:
            return {'ok': True, 'ignored': 'stale webhook'}
        changed = {k: v for k, v in translated.items() if data.get(k) != v}
        if dept_version == link['last_known_dept_version'] and changed:
            return {'ok': False, 'error': 'Field change without a newer department version'}
        if dept_version == link['last_known_dept_version'] and new_status == link['status']:
            return {'ok': True, 'ignored': 'duplicate webhook'}
        if dept_version == link['last_known_dept_version'] and new_status != link['status']:
            if link['status'] not in {'PENDING_REVIEW','AMENDMENT_PENDING'} or new_status not in {'APPROVED','REJECTED'}:
                return {'ok': False, 'error': 'Stale or invalid status transition'}
        if changed and m['version'] > link['last_synced_version']:
            field = next(iter(changed))
            details = {'field': field, 'sws_value': data.get(field), 'dept_code': dept,
                       'dept_value': changed[field], 'detected_at': db.utc_now(),
                       'changes': {k: {'sws_value': data.get(k), 'dept_value': v} for k,v in changed.items()},
                       'officer_status': new_status, 'dept_version': dept_version}
            db.set_master_conflict(ubid, details, conn=conn)
            db.update_department_link(ubid, dept, status='CONFLICT_HOLD',
                                      last_known_dept_version=dept_version, conn=conn)
            event(ubid, 'CONFLICT_DETECTED', details, conn)
            return {'ok': False, 'error': 'CONFLICT_HOLD', 'conflict_details': details}
        if changed:
            data.update(changed)
            m = db.update_master_application(ubid, data, m['version'], conn=conn)
        db.update_department_link(ubid, dept, status=new_status,
                                  last_known_dept_version=dept_version,
                                  last_synced_version=m['version'] if changed else link['last_synced_version'], conn=conn)
        event(ubid, 'OFFICER_UPDATE_APPLIED', {'dept_code': dept, 'status': new_status,
                                               'dept_version': dept_version, 'changed_fields': changed}, conn,
              f'{dept}_OFFICER')
    return {'ok': True, 'version': m['version'], 'unlocked': await unlock(ubid) if new_status == 'APPROVED' else {}}


@serialized
async def handle_sws_amendment(ubid: str, updated_fields: dict) -> dict:
    reason = blocked(ubid)
    if reason:
        return {'ok': False, 'error': reason}
    m, data = master(ubid)
    if set(updated_fields) - set(data):
        raise ValueError('Unknown canonical field')
    changed = {k:v for k,v in updated_fields.items() if data.get(k) != v}
    if not changed:
        return {'ok': True, 'version': m['version'], 'dispatches': {}}
    affected = translator.get_affected_departments(list(changed))
    with db.connection(write=True) as conn:
        data.update(changed)
        m = db.update_master_application(ubid, data, m['version'], conn=conn)
        event(ubid, 'SWS_AMENDMENT_INITIATED', {'version': m['version'], 'changed_fields': changed}, conn, 'CITIZEN')
    results = await notify(ubid, affected, changed, m, data)
    return {'ok': True, 'version': m['version'], 'dispatches': results}


async def notify(ubid, departments, changed, m, data):
    result = {}
    for dept in departments:
        link = db.get_department_link(ubid, dept)
        if link['status'] in {'LOCKED_PREREQUISITE','NOT_STARTED'}:
            event(ubid, 'STAGED_FOR_FUTURE_DISPATCH', {'dept_code': dept, 'version': m['version']})
        elif link['legacy_app_id']:
            result[dept] = await adapter.dispatch_to_department(ubid, dept, changed, m['version'],
                                                               'AMENDMENT', link['legacy_app_id'])
        else:
            result[dept] = {'ok': False, 'error': 'Missing legacy application ID'}
    return result


@serialized
async def retry_failed_departments(ubid: str) -> dict:
    m, _ = master(ubid)
    if m['conflict_flag']:
        return {'ok': False, 'error': 'CONFLICT_HOLD'}
    result = {}
    for dept, link in links(ubid).items():
        if link['status'] != 'FAILED_RETRY':
            continue
        snapshot = json.loads(link['last_response'] or '{}')
        req = snapshot.get('pending_request')
        if not req or req['sticker_id'] != db.make_sticker_id(ubid, dept, m['version']):
            result[dept] = {'ok': False, 'error': 'Pending request/version mismatch; manual reconciliation required'}
            continue
        if snapshot.get('uncertain'):
            result[dept] = {'ok': False, 'uncertain': True, 'error': 'Manual HTTP reconciliation required; no blind retry'}
            continue
        canonical = translator.to_canonical(dept, req['payload'])
        # Reverse conversion can be lossy; ensure the reconstructed request is identical.
        if translator.to_legacy(dept, canonical) != req['payload']:
            result[dept] = {'ok': False, 'error': 'Cannot reconstruct exact retry payload'}
            continue
        result[dept] = await adapter.dispatch_to_department(ubid, dept, canonical, m['version'],
                                                             req['submission_type'], req['legacy_app_id'])
    return {'ok': all(r.get('ok') for r in result.values()), 'dispatches': result}


@serialized
async def resolve_conflict(ubid: str, resolution_choice: str, nodal_notes: str = '') -> dict:
    if resolution_choice not in {'KEEP_SWS','ACCEPT_DEPT'}:
        raise ValueError('Expected KEEP_SWS or ACCEPT_DEPT')
    with db.connection(write=True) as conn:
        m, data = master(ubid, conn)
        if not m['conflict_flag']:
            return {'ok': False, 'error': 'No active conflict'}
        details = json.loads(m['conflict_details'])
        changes = details.get('changes') or {details['field']: {'sws_value': details['sws_value'], 'dept_value': details['dept_value']}}
        chosen = {k: v['sws_value' if resolution_choice == 'KEEP_SWS' else 'dept_value'] for k,v in changes.items()}
        data.update(chosen)
        db.set_master_conflict(ubid, None, conn=conn)
        m = db.update_master_application(ubid, data, m['version'], conn=conn)
        held = [x['dept_code'] for x in db.list_department_links(ubid, conn=conn) if x['status'] == 'CONFLICT_HOLD']
        for dept in held:
            db.update_department_link(ubid, dept, status=details.get('officer_status','PENDING_REVIEW'), conn=conn)
        event(ubid, 'KUM_CONFLICT_RESOLVED', {'choice': resolution_choice, 'notes': nodal_notes,
                                              'version': m['version'], 'chosen': chosen}, conn, 'KUM_NODAL')
    affected = list(dict.fromkeys(held + translator.get_affected_departments(list(chosen))))
    results = {}
    for dept in affected:
        link = db.get_department_link(ubid, dept)
        if not link['legacy_app_id']:
            if ready(dept, links(ubid)):
                results[dept] = await adapter.dispatch_to_department(ubid, dept, data, m['version'])
            else:
                event(ubid, 'STAGED_FOR_FUTURE_DISPATCH', {'dept_code': dept, 'version': m['version']})
        else:
            relevant = {k:v for k,v in chosen.items() if dept in translator.get_affected_departments([k])}
            if relevant:
                results[dept] = await adapter.dispatch_to_department(ubid, dept, relevant, m['version'], 'AMENDMENT', link['legacy_app_id'])
    return {'ok': True, 'version': m['version'], 'dispatches': results}


async def _self_test():
    ubid = 'UBID-TEST-' + uuid4().hex[:12].upper()
    data = {'enterprise_name': 'Bridge Demo Unit', 'manager_name': 'Demo Manager',
            'power_kw': 10, 'risk_category': 'Green', 'plot_area_sqm': 1200}
    result = await submit_new_application(ubid, data)
    print(json.dumps(result, indent=2))
    assert result['dispatches']['KSPCB']['ok'], 'KSPCB dispatch failed; check port 8001'
    current = links(ubid)
    assert current['BESCOM']['status'] == current['FACTORIES']['status'] == 'LOCKED_PREREQUISITE'
    assert db.verify_ledger_integrity(ubid)['valid']
    import httpx
    endpoint = translator.get_department_endpoint('KSPCB').rsplit('/', 1)[0]
    async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
        response = await client.post(f"{endpoint}/officer-action/{current['KSPCB']['legacy_app_id']}",
                                     json={'action': 'APPROVE', 'remarks': 'Step 3 self-test'})
        response.raise_for_status()
        record = response.json()
    released = await process_officer_webhook(ubid, 'KSPCB', record['status'], {}, record['dept_version'])
    assert all(released['unlocked'][d]['ok'] for d in ('BESCOM','FACTORIES')), released
    assert db.verify_ledger_integrity(ubid)['valid']
    print('PASS: all three departments submitted; prerequisite release and ledger verified. UBID:', ubid)


if __name__ == '__main__':
    asyncio.run(_self_test())
