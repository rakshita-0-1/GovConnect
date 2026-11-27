"""HTTP-only adapter for the Step 1 legacy portals."""
from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from typing import Any

import httpx
import database as db
import translator

_LOCKS: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)


def _record_failure(ubid, dept, kind, error, request, uncertain=False):
    with db.connection(write=True) as conn:
        db.update_department_link(ubid, dept, status='FAILED_RETRY',
                                  submission_type=kind,
                                  last_response={'pending_request': request, 'uncertain': uncertain,
                                                 'error': error}, conn=conn)
        db.log_audit_event(ubid, 'BRIDGE', 'DISPATCH_FAILED_RETRYABLE',
                           {'dept_code': dept, 'error': error, 'uncertain': uncertain}, conn=conn)
    return {'ok': False, 'retryable': True, 'error': error, 'uncertain': uncertain}


async def dispatch_to_department(ubid: str, dept_code: str, canonical_data: dict,
                                 version: int, submission_type: str = 'INITIAL',
                                 legacy_app_id: str | None = None) -> dict:
    dept_code = dept_code.strip().upper()
    sticker = db.make_sticker_id(ubid, dept_code, version)
    async with _LOCKS[sticker]:
        cached = db.get_sticker(sticker)
        if cached:
            db.log_audit_event(ubid, 'BRIDGE', 'IDEMPOTENCY_CACHE_HIT', {'sticker_id': sticker})
            return {'ok': True, 'cached': True, 'data': json.loads(cached['response_snapshot'])}
        if submission_type not in {'INITIAL', 'AMENDMENT'}:
            raise ValueError('Invalid submission_type')
        if submission_type == 'AMENDMENT' and not legacy_app_id:
            raise ValueError('AMENDMENT requires legacy_app_id')
        link = db.get_department_link(ubid, dept_code)
        if not link:
            raise KeyError((ubid, dept_code))
        request = {'ubid': ubid, 'submission_type': submission_type,
                   'legacy_app_id': legacy_app_id, 'sticker_id': sticker,
                   'payload': translator.to_legacy(dept_code, canonical_data)}
        previous = json.loads(link['last_response']) if link['last_response'] else {}
        pending = previous.get('pending_request') if isinstance(previous, dict) else None
        if pending:
            if pending != request:
                return {'ok': False, 'retryable': False, 'error': 'A different dispatch is unresolved'}
            if previous.get('uncertain'):
                return {'ok': False, 'retryable': False, 'uncertain': True,
                        'error': 'Outcome unknown; reconcile with department before retrying'}
        endpoint = translator.get_department_endpoint(dept_code)
        # Persist intent before network I/O. A crash after this point is ambiguous.
        with db.connection(write=True) as conn:
            db.update_department_link(ubid, dept_code, status='FAILED_RETRY',
                                      submission_type=submission_type,
                                      last_response={'pending_request': request, 'uncertain': True}, conn=conn)
            db.log_audit_event(ubid, 'BRIDGE', 'DISPATCH_STARTED', {'sticker_id': sticker}, conn=conn)
        try:
            async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
                response = await client.post(endpoint, json=request)
        except httpx.ConnectError as exc:
            return _record_failure(ubid, dept_code, submission_type, str(exc), request)
        except httpx.RequestError as exc:
            return _record_failure(ubid, dept_code, submission_type, str(exc), request, True)
        if response.status_code == 503:
            return _record_failure(ubid, dept_code, submission_type, 'HTTP 503: '+response.text, request)
        if response.status_code != 200:
            error = f'HTTP {response.status_code}: {response.text}'
            if response.status_code >= 500:
                return _record_failure(ubid, dept_code, submission_type, error, request, True)
            with db.connection(write=True) as conn:
                db.update_department_link(ubid, dept_code, status=link['status'],
                                          last_response={'error': error}, conn=conn)
                db.log_audit_event(ubid, 'BRIDGE', 'DISPATCH_REJECTED',
                                   {'sticker_id': sticker, 'error': error}, conn=conn)
            return {'ok': False, 'retryable': False, 'error': error}
        try:
            data: dict[str, Any] = response.json()
            if (not isinstance(data, dict) or data.get('dept_code') != dept_code
                    or data.get('submission_type') != submission_type
                    or not isinstance(data.get('legacy_app_id'), str)
                    or data.get('status') not in db.STATUSES
                    or type(data.get('dept_version')) is not int
                    or (legacy_app_id and data['legacy_app_id'] != legacy_app_id)):
                raise ValueError('Unexpected department response')
        except (ValueError, TypeError) as exc:
            return _record_failure(ubid, dept_code, submission_type, str(exc), request, True)
        with db.connection(write=True) as conn:
            db.save_sticker(ubid, dept_code, version, data, conn=conn)
            db.update_department_link(ubid, dept_code, legacy_app_id=data['legacy_app_id'],
                                      status=data['status'], submission_type=submission_type,
                                      last_synced_version=version,
                                      last_known_dept_version=data['dept_version'], last_response=data, conn=conn)
            db.log_audit_event(ubid, 'BRIDGE', 'AMENDMENT_DISPATCHED' if submission_type == 'AMENDMENT'
                               else 'DISPATCH_SUCCESS', {'sticker_id': sticker, 'response': data}, conn=conn)
        return {'ok': True, 'cached': False, 'data': data}
