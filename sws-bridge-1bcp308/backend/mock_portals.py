"""
mock_portals.py - Mock legacy department portals for the Civic Interoperability Bridge.

Each department is an independent server process with its own SQLite file.
Select what this process hosts with the DEPT_MODE environment variable:

    DEPT_MODE=KSPCB      -> kspcb.db      (run on port 8001)
    DEPT_MODE=BESCOM     -> bescom.db     (run on port 8002)
    DEPT_MODE=FACTORIES  -> factories.db  (run on port 8003)
    DEPT_MODE=ALL        -> all three on one port (default, handy for quick tests)

These mocks speak ONLY each department's native (legacy) schema. They know nothing
about the Bridge's canonical fields or rules.json - that translation is the Bridge's job.

Run:  python -m uvicorn mock_portals:app --port 8001
"""
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Literal, Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

# --------------------------------------------------------------------------- #
# Department definitions (legacy-native schemas)
# --------------------------------------------------------------------------- #
DEPARTMENTS: Dict[str, Dict[str, Any]] = {
    "KSPCB": {
        "title": "Karnataka State Pollution Control Board",
        "db_file": "kspcb.db",
        "id_prefix": "PCB",
        "id_start": 401,
        "legacy_fields": ["unit_title", "occupier_name", "emission_grade", "site_area"],
    },
    "BESCOM": {
        "title": "Bangalore Electricity Supply Company",
        "db_file": "bescom.db",
        "id_prefix": "BES",
        "id_start": 9801,
        "legacy_fields": ["consumer_firm", "authorized_signatory", "sanctioned_load_kw"],
    },
    "FACTORIES": {
        "title": "Dept. of Factories, Boilers, Industrial Safety & Health (e-Surakshate)",
        "db_file": "factories.db",
        "id_prefix": "FAC",
        "id_start": 101,
        "legacy_fields": [
            "factory_name", "person_looking_over", "hazard_level",
            "floor_area_sqm", "installed_hp",
        ],
    },
}

EMISSION_GRADES = {"Green", "Orange", "Red"}

DEPT_MODE = os.getenv("DEPT_MODE", "ALL").strip().upper() or "ALL"
if DEPT_MODE == "ALL":
    ACTIVE_DEPTS = list(DEPARTMENTS)
elif DEPT_MODE in DEPARTMENTS:
    ACTIVE_DEPTS = [DEPT_MODE]
else:
    raise RuntimeError(
        f"Invalid DEPT_MODE '{DEPT_MODE}'. Use KSPCB, BESCOM, FACTORIES or ALL."
    )

DB_DIR = Path(os.getenv("MOCK_DB_DIR", Path(__file__).resolve().parent))
CHAOS: Dict[str, bool] = {d: False for d in ACTIVE_DEPTS}  # in-memory per process

# --------------------------------------------------------------------------- #
# SQLite helpers (one isolated DB file per department)
# --------------------------------------------------------------------------- #
SCHEMA = """
CREATE TABLE IF NOT EXISTS applications (
    seq              INTEGER PRIMARY KEY AUTOINCREMENT,
    legacy_app_id    TEXT UNIQUE,
    ubid             TEXT NOT NULL,
    sticker_id       TEXT,
    status           TEXT NOT NULL,
    dept_version     INTEGER NOT NULL DEFAULT 1,
    payload          TEXT NOT NULL,
    last_change      TEXT,
    change_history   TEXT NOT NULL DEFAULT '[]',
    officer_remarks  TEXT,
    last_modified_by TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS submission_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    sticker_id      TEXT,
    ubid            TEXT,
    submission_type TEXT,
    legacy_app_id   TEXT,
    received_at     TEXT
);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(dept: str) -> sqlite3.Connection:
    conn = sqlite3.connect(DB_DIR / DEPARTMENTS[dept]["db_file"], timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_dbs() -> None:
    for dept in ACTIVE_DEPTS:
        with closing(connect(dept)) as conn:
            conn.executescript(SCHEMA)
            conn.commit()


def row_to_record(dept: str, row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "dept_code": dept,
        "legacy_app_id": row["legacy_app_id"],
        "ubid": row["ubid"],
        "sticker_id": row["sticker_id"],
        "status": row["status"],
        "dept_version": row["dept_version"],
        "payload": json.loads(row["payload"]),
        "last_change": json.loads(row["last_change"]) if row["last_change"] else None,
        "change_history": json.loads(row["change_history"]),
        "officer_remarks": row["officer_remarks"],
        "last_modified_by": row["last_modified_by"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def resolve_dept(dept_code: str) -> str:
    dept = dept_code.strip().upper()
    if dept not in DEPARTMENTS:
        raise HTTPException(404, f"Unknown department '{dept_code}'.")
    if dept not in ACTIVE_DEPTS:
        raise HTTPException(
            404, f"{dept} is not hosted by this server (DEPT_MODE={DEPT_MODE})."
        )
    return dept


def validate_legacy_fields(dept: str, data: Dict[str, Any], require_all: bool) -> None:
    allowed = DEPARTMENTS[dept]["legacy_fields"]
    unknown = [k for k in data if k not in allowed]
    if unknown:
        raise HTTPException(
            422, {"error": "Unknown legacy fields", "unknown": unknown, "allowed": allowed}
        )
    if require_all:
        missing = [k for k in allowed if k not in data]
        if missing:
            raise HTTPException(422, {"error": "Missing legacy fields", "missing": missing})
    for key, value in data.items():
        if value is None or (isinstance(value, str) and not value.strip()):
            raise HTTPException(422, f"Field '{key}' must not be empty.")
    if dept == "KSPCB" and "emission_grade" in data:
        if data["emission_grade"] not in EMISSION_GRADES:
            raise HTTPException(
                422, f"emission_grade must be one of {sorted(EMISSION_GRADES)}."
            )


def apply_change(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    fields: Dict[str, Any],
    source: str,
    modified_by: str,
    new_status: str,
    sticker_id: Optional[str] = None,
    remarks: Optional[str] = None,
) -> None:
    """Merge `fields` into the stored payload, bump dept_version, snapshot previous vs current."""
    now = utcnow()
    current = json.loads(row["payload"])
    new_version = row["dept_version"] + 1
    snapshot = {
        "source": source,
        "sticker_id": sticker_id,
        "at": now,
        "dept_version_before": row["dept_version"],
        "dept_version_after": new_version,
        "previous_values": {k: current.get(k) for k in fields},
        "current_values": dict(fields),
        "changed_fields": [k for k, v in fields.items() if current.get(k) != v],
    }
    history = json.loads(row["change_history"])
    history.append(snapshot)
    conn.execute(
        """UPDATE applications
              SET payload=?, status=?, dept_version=?, last_change=?, change_history=?,
                  officer_remarks=COALESCE(?, officer_remarks),
                  last_modified_by=?, updated_at=?
            WHERE legacy_app_id=?""",
        (
            json.dumps({**current, **fields}), new_status, new_version,
            json.dumps(snapshot), json.dumps(history), remarks,
            modified_by, now, row["legacy_app_id"],
        ),
    )


def fetch_row(conn: sqlite3.Connection, legacy_app_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM applications WHERE legacy_app_id=?", (legacy_app_id,)
    ).fetchone()
    if row is None:
        raise HTTPException(404, f"Application '{legacy_app_id}' not found.")
    return row


# --------------------------------------------------------------------------- #
# Request models
# --------------------------------------------------------------------------- #
class SubmitRequest(BaseModel):
    ubid: str = Field(min_length=1)
    submission_type: Literal["INITIAL", "AMENDMENT"]
    legacy_app_id: Optional[str] = None
    sticker_id: str = Field(min_length=1)
    payload: Dict[str, Any]

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "ubid": "UBID-KA-0001",
                "submission_type": "INITIAL",
                "legacy_app_id": None,
                "sticker_id": "UBID-KA-0001:KSPCB:v1",
                "payload": {
                    "unit_title": "Sri Ganesh Castings",
                    "occupier_name": "Ravi Kumar",
                    "emission_grade": "Green",
                    "site_area": 1200,
                },
            }
        }
    )


class OfficerActionRequest(BaseModel):
    action: Literal["APPROVE", "REJECT", "MODIFY_FIELDS"]
    updated_fields: Optional[Dict[str, Any]] = None
    remarks: Optional[str] = None

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "action": "MODIFY_FIELDS",
                "updated_fields": {"emission_grade": "Orange"},
                "remarks": "Re-classified after site inspection.",
            }
        }
    )


class ChaosRequest(BaseModel):
    simulate_503: bool


# --------------------------------------------------------------------------- #
# App
# --------------------------------------------------------------------------- #
app = FastAPI(
    title=f"Mock Legacy Portal(s) - {', '.join(ACTIVE_DEPTS)}",
    description="Independent mock department servers for the Civic Interoperability Bridge.",
    version="1.0.0",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
init_dbs()


@app.get("/", tags=["meta"])
def root() -> Dict[str, Any]:
    return {
        "dept_mode": DEPT_MODE,
        "hosted_departments": ACTIVE_DEPTS,
        "databases": {d: DEPARTMENTS[d]["db_file"] for d in ACTIVE_DEPTS},
        "chaos": CHAOS,
        "docs": "/docs",
    }


@app.get("/health", tags=["meta"])
def health() -> Dict[str, Any]:
    return {"status": "ok", "hosted_departments": ACTIVE_DEPTS}


# NOTE: chaos routes are declared before the /mock/{dept_code}/... routes on purpose.
@app.post("/mock/chaos/{dept_code}", tags=["chaos"])
def set_chaos(dept_code: str, req: ChaosRequest) -> Dict[str, Any]:
    dept = resolve_dept(dept_code)
    CHAOS[dept] = req.simulate_503
    return {"dept_code": dept, "simulate_503": CHAOS[dept]}


@app.get("/mock/chaos/{dept_code}", tags=["chaos"])
def get_chaos(dept_code: str) -> Dict[str, Any]:
    dept = resolve_dept(dept_code)
    return {"dept_code": dept, "simulate_503": CHAOS[dept]}


@app.post("/mock/{dept_code}/submit", tags=["intake"])
def submit(dept_code: str, req: SubmitRequest):
    dept = resolve_dept(dept_code)

    if CHAOS[dept]:
        return JSONResponse(
            status_code=503,
            content={"detail": f"{dept} portal temporarily unavailable (chaos mode)."},
            headers={"Retry-After": "2"},
        )

    cfg = DEPARTMENTS[dept]
    now = utcnow()

    with closing(connect(dept)) as conn:
        with conn:  # one transaction: commits on success, rolls back on HTTPException
            if req.submission_type == "INITIAL":
                validate_legacy_fields(dept, req.payload, require_all=True)
                cur = conn.execute(
                    """INSERT INTO applications
                       (ubid, sticker_id, status, dept_version, payload,
                        last_modified_by, created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (req.ubid, req.sticker_id, "PENDING_REVIEW", 1,
                     json.dumps(req.payload), "BRIDGE_INITIAL", now, now),
                )
                legacy_id = f"{cfg['id_prefix']}-{cfg['id_start'] + cur.lastrowid - 1}"
                conn.execute(
                    "UPDATE applications SET legacy_app_id=? WHERE seq=?",
                    (legacy_id, cur.lastrowid),
                )
            else:  # AMENDMENT
                if not req.legacy_app_id:
                    raise HTTPException(422, "legacy_app_id is required for AMENDMENT.")
                if not req.payload:
                    raise HTTPException(422, "AMENDMENT payload must not be empty.")
                validate_legacy_fields(dept, req.payload, require_all=False)
                row = fetch_row(conn, req.legacy_app_id)
                if row["status"] == "REJECTED":
                    raise HTTPException(409, "Cannot amend a REJECTED application.")
                apply_change(
                    conn, row, req.payload, source="BRIDGE_AMENDMENT",
                    modified_by="BRIDGE_AMENDMENT", new_status="AMENDMENT_PENDING",
                    sticker_id=req.sticker_id,
                )
                legacy_id = req.legacy_app_id

            conn.execute(
                """INSERT INTO submission_log
                   (sticker_id, ubid, submission_type, legacy_app_id, received_at)
                   VALUES (?,?,?,?,?)""",
                (req.sticker_id, req.ubid, req.submission_type, legacy_id, now),
            )
            saved = fetch_row(conn, legacy_id)

    return {
        "dept_code": dept,
        "legacy_app_id": saved["legacy_app_id"],
        "status": saved["status"],
        "submission_type": req.submission_type,
        "dept_version": saved["dept_version"],
        "stored_payload": json.loads(saved["payload"]),
    }


@app.post("/mock/{dept_code}/officer-action/{legacy_app_id}", tags=["officer"])
def officer_action(dept_code: str, legacy_app_id: str, req: OfficerActionRequest):
    """
    APPROVE / REJECT change status only (dept_version is NOT bumped).
    MODIFY_FIELDS edits legacy fields directly and bumps dept_version, which is the
    signal the Bridge uses to detect officer-side edits and version collisions.
    """
    dept = resolve_dept(dept_code)

    with closing(connect(dept)) as conn:
        with conn:
            row = fetch_row(conn, legacy_app_id)

            if req.action in ("APPROVE", "REJECT"):
                if row["status"] not in ("PENDING_REVIEW", "AMENDMENT_PENDING"):
                    raise HTTPException(
                        409, f"Nothing pending to {req.action.lower()} (status={row['status']})."
                    )
                new_status = "APPROVED" if req.action == "APPROVE" else "REJECTED"
                conn.execute(
                    """UPDATE applications
                          SET status=?, officer_remarks=COALESCE(?, officer_remarks),
                              last_modified_by=?, updated_at=?
                        WHERE legacy_app_id=?""",
                    (new_status, req.remarks, "OFFICER", utcnow(), legacy_app_id),
                )
            else:  # MODIFY_FIELDS
                if not req.updated_fields:
                    raise HTTPException(422, "updated_fields is required for MODIFY_FIELDS.")
                if row["status"] == "REJECTED":
                    raise HTTPException(409, "Cannot modify a REJECTED application.")
                validate_legacy_fields(dept, req.updated_fields, require_all=False)
                apply_change(
                    conn, row, req.updated_fields, source="OFFICER_MODIFY",
                    modified_by="OFFICER", new_status=row["status"], remarks=req.remarks,
                )

            saved = fetch_row(conn, legacy_app_id)

    result = row_to_record(dept, saved)
    result["action_applied"] = req.action
    return result


@app.get("/mock/{dept_code}/applications", tags=["records"])
def list_applications(dept_code: str):
    dept = resolve_dept(dept_code)
    with closing(connect(dept)) as conn:
        rows = conn.execute("SELECT * FROM applications ORDER BY seq").fetchall()
    records = [row_to_record(dept, r) for r in rows]
    return {"dept_code": dept, "count": len(records), "applications": records}


@app.get("/mock/{dept_code}/application/{legacy_app_id}", tags=["records"])
def get_application(dept_code: str, legacy_app_id: str):
    dept = resolve_dept(dept_code)
    with closing(connect(dept)) as conn:
        row = fetch_row(conn, legacy_app_id)
    return row_to_record(dept, row)


@app.get("/mock/{dept_code}/submissions", tags=["records"])
def submission_log(dept_code: str):
    """Raw intake log (every request this portal accepted, with its STICKER id).
    Handy later to prove the Bridge never produced duplicate filings."""
    dept = resolve_dept(dept_code)
    with closing(connect(dept)) as conn:
        rows = conn.execute("SELECT * FROM submission_log ORDER BY id").fetchall()
    return {"dept_code": dept, "count": len(rows), "submissions": [dict(r) for r in rows]}


@app.post("/mock/{dept_code}/reset", tags=["meta"])
def reset_department(dept_code: str):
    """Wipe this department's DB and restart native IDs (PCB-401 / BES-9801 / FAC-101). Demo helper."""
    dept = resolve_dept(dept_code)
    with closing(connect(dept)) as conn:
        with conn:
            conn.execute("DELETE FROM applications")
            conn.execute("DELETE FROM submission_log")
            conn.execute("DELETE FROM sqlite_sequence")
    CHAOS[dept] = False
    return {"dept_code": dept, "reset": True}