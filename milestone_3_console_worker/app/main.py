import json
import os
from datetime import datetime
from typing import Optional
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker
import zipfile
from fastapi.responses import FileResponse, PlainTextResponse, Response

VAULT_ROOT = r"H:\UniversalCWS\vault_s3"
STATIC_DIR = r"H:\UniversalCWS\milestone_3_console_worker\app\static"

PDM_ENGINE = create_engine(r"sqlite:///H:/UniversalCWS/milestone_1_pdm_packages/pdm_m1.db", connect_args={"check_same_thread": False})
CWS_ENGINE = create_engine(r"sqlite:///H:/UniversalCWS/milestone_2_cws_web/cws_m2.db", connect_args={"check_same_thread": False})

PdmSession = sessionmaker(autocommit=False, autoflush=False, bind=PDM_ENGINE)
CwsSession = sessionmaker(autocommit=False, autoflush=False, bind=CWS_ENGINE)

app = FastAPI(title="Universal CWS - Milestone 3: CWS Console & CAD Worker Orchestrator")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def get_cws_db():
    db = CwsSession()
    try:
        yield db
    finally:
        db.close()


def get_pdm_db():
    db = PdmSession()
    try:
        yield db
    finally:
        db.close()


# Ensure extra telemetry columns exist on batch_orders in cws_m2.db
with CWS_ENGINE.begin() as conn:
    cols = [r[1] for r in conn.execute(text("PRAGMA table_info(batch_orders)")).fetchall()]
    if "worker_id" not in cols:
        conn.execute(text("ALTER TABLE batch_orders ADD COLUMN worker_id VARCHAR(64) DEFAULT ''"))
    if "duration_sec" not in cols:
        conn.execute(text("ALTER TABLE batch_orders ADD COLUMN duration_sec FLOAT DEFAULT 0.0"))
    if "pdm_upload_status" not in cols:
        conn.execute(text("ALTER TABLE batch_orders ADD COLUMN pdm_upload_status VARCHAR(32) DEFAULT 'PENDING'"))


class ClaimRequest(BaseModel):
    worker_id: str = "LOCAL-CREO10-NODE-01"


class CompleteRequest(BaseModel):
    worker_id: str
    duration_sec: float
    output_zip_key: str
    worker_log: str


class FailRequest(BaseModel):
    worker_id: str
    duration_sec: float
    worker_log: str


@app.get("/")
def serve_console_ui():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/api/console/queue")
def get_console_queue(cws_db: Session = Depends(get_cws_db)):
    rows = cws_db.execute(
        text("""
            SELECT o.id, b.batch_code, b.base_item_number, b.base_revision, b.source,
                   o.order_seq, o.configured_object_id, o.parameters, o.pdm_status,
                   o.cad_status, o.sap_xml_key, o.creo_xml_key, o.output_zip_key,
                   o.worker_id, o.duration_sec, o.pdm_upload_status, o.worker_log, o.updated_at
            FROM batch_orders o
            JOIN config_batches b ON o.batch_id = b.id
            WHERE o.pdm_status = 'VALIDATED_PDM' AND o.cad_status != 'SKIPPED'
            ORDER BY o.id DESC
            LIMIT 50
        """)
    ).fetchall()

    items = []
    for r in rows:
        params = json.loads(r.parameters) if isinstance(r.parameters, str) else (r.parameters or {})
        items.append({
            "id": r.id,
            "batch_code": r.batch_code,
            "base_item": f"{r.base_item_number}/{r.base_revision}",
            "source": r.source,
            "order_seq": r.order_seq,
            "configured_object_id": r.configured_object_id,
            "parameters": params,
            "cad_status": r.cad_status,
            "sap_xml_key": r.sap_xml_key,
            "creo_xml_key": r.creo_xml_key,
            "output_zip_key": r.output_zip_key,
            "worker_id": r.worker_id or "—",
            "duration_sec": round(r.duration_sec or 0.0, 1),
            "pdm_upload_status": r.pdm_upload_status or "PENDING",
            "worker_log": r.worker_log or "",
            "updated_at": str(r.updated_at),
        })
    return items


@app.post("/api/console/claim")
def claim_next_job(req: ClaimRequest, cws_db: Session = Depends(get_cws_db), pdm_db: Session = Depends(get_pdm_db)):
    row = cws_db.execute(
        text("""
            SELECT o.id, b.batch_code, b.base_item_number, b.base_revision,
                   o.order_seq, o.configured_object_id, o.parameters, o.creo_xml_key
            FROM batch_orders o
            JOIN config_batches b ON o.batch_id = b.id
            WHERE o.pdm_status = 'VALIDATED_PDM' AND o.cad_status = 'QUEUED'
            ORDER BY o.id ASC
            LIMIT 1
        """)
    ).fetchone()

    if not row:
        return {"job": None}

    # Fetch CAD Package + CADRobot_Options from Milestone 1 PDM
    pkg = pdm_db.execute(
        text("""
            SELECT p.s3_key, p.top_model, p.drawing_map, p.cad_options
            FROM cad_packages p
            JOIN base_objects bo ON p.base_object_id = bo.id
            WHERE bo.item_number = :item AND bo.revision = :rev
            ORDER BY p.id DESC
            LIMIT 1
        """),
        {"item": row.base_item_number, "rev": row.base_revision},
    ).fetchone()

    if not pkg:
        cws_db.execute(
            text("UPDATE batch_orders SET cad_status='FAILED', worker_log='No CAD Package found in PDM' WHERE id=:id"),
            {"id": row.id},
        )
        cws_db.commit()
        return {"job": None}

    cws_db.execute(
        text("""
            UPDATE batch_orders
            SET cad_status = 'PROCESSING', worker_id = :wid, updated_at = :ts
            WHERE id = :id
        """),
        {"wid": req.worker_id, "ts": datetime.utcnow(), "id": row.id},
    )
    cws_db.commit()

    params = json.loads(row.parameters) if isinstance(row.parameters, str) else (row.parameters or {})
    drawing_map = json.loads(pkg.drawing_map) if isinstance(pkg.drawing_map, str) else (pkg.drawing_map or {})
    cad_options = json.loads(pkg.cad_options) if isinstance(pkg.cad_options, str) else (pkg.cad_options or {})

    return {
        "job": {
            "id": row.id,
            "batch_code": row.batch_code,
            "base_item_number": row.base_item_number,
            "base_revision": row.base_revision,
            "order_seq": row.order_seq,
            "configured_object_id": row.configured_object_id,
            "parameters": params,
            "creo_xml_key": row.creo_xml_key,
            "package_s3_key": pkg.s3_key,
            "top_model": pkg.top_model,
            "drawing_map": drawing_map,
            "cad_options": cad_options,
        }
    }


@app.post("/api/console/jobs/{job_id}/complete")
def mark_job_complete(job_id: int, req: CompleteRequest, cws_db: Session = Depends(get_cws_db)):
    cws_db.execute(
        text("""
            UPDATE batch_orders
            SET cad_status = 'COMPLETED',
                worker_id = :wid,
                duration_sec = :dur,
                output_zip_key = :zip_key,
                pdm_upload_status = 'PUBLISHED_PDM',
                worker_log = :log,
                updated_at = :ts
            WHERE id = :id
        """),
        {
            "wid": req.worker_id,
            "dur": req.duration_sec,
            "zip_key": req.output_zip_key,
            "log": req.worker_log,
            "ts": datetime.utcnow(),
            "id": job_id,
        },
    )
    cws_db.commit()
    return {"status": "completed"}


@app.post("/api/console/jobs/{job_id}/fail")
def mark_job_failed(job_id: int, req: FailRequest, cws_db: Session = Depends(get_cws_db)):
    cws_db.execute(
        text("""
            UPDATE batch_orders
            SET cad_status = 'FAILED',
                worker_id = :wid,
                duration_sec = :dur,
                pdm_upload_status = 'FAILED',
                worker_log = :log,
                updated_at = :ts
            WHERE id = :id
        """),
        {
            "wid": req.worker_id,
            "dur": req.duration_sec,
            "log": req.worker_log,
            "ts": datetime.utcnow(),
            "id": job_id,
        },
    )
    cws_db.commit()
    return {"status": "failed"}


@app.post("/api/console/jobs/{job_id}/requeue")
def requeue_job(job_id: int, cws_db: Session = Depends(get_cws_db)):
    cws_db.execute(
        text("UPDATE batch_orders SET cad_status='QUEUED', pdm_upload_status='PENDING', worker_log='Re-queued from Console' WHERE id=:id"),
        {"id": job_id},
    )
    cws_db.commit()
    return {"status": "requeued"}


@app.get("/api/console/download/{job_id}")
def download_deliverable_zip(job_id: int, cws_db: Session = Depends(get_cws_db)):
    row = cws_db.execute(text("SELECT output_zip_key FROM batch_orders WHERE id=:id"), {"id": job_id}).fetchone()
    if not row or not row.output_zip_key:
        raise HTTPException(status_code=404, detail="Deliverable ZIP not available yet.")
    full_path = os.path.join(VAULT_ROOT, row.output_zip_key.replace("/", os.sep))
    if not os.path.exists(full_path):
        raise HTTPException(status_code=404, detail="ZIP file missing from S3 Vault.")
    return FileResponse(full_path, filename=os.path.basename(full_path), media_type="application/zip")

@app.get("/api/console/preview-pdf/{job_id}")
def preview_deliverable_pdf(job_id: int, cws_db: Session = Depends(get_cws_db)):
    row = cws_db.execute(text("SELECT output_zip_key FROM batch_orders WHERE id=:id"), {"id": job_id}).fetchone()
    if not row or not row.output_zip_key:
        raise HTTPException(status_code=404, detail="Deliverable ZIP not available yet.")
    full_path = os.path.join(VAULT_ROOT, row.output_zip_key.replace("/", os.sep))
    if not os.path.exists(full_path):
        raise HTTPException(status_code=404, detail="ZIP file missing from S3 Vault.")
    with zipfile.ZipFile(full_path, "r") as zf:
        pdf_names = [n for n in zf.namelist() if n.lower().endswith(".pdf")]
        if not pdf_names:
            raise HTTPException(status_code=404, detail="No PDF found inside deliverable ZIP.")
        pdf_bytes = zf.read(pdf_names[0])
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{os.path.basename(pdf_names[0])}"'},
    )

@app.get("/api/console/xml")
def get_vault_xml(s3_key: str):
    full_path = os.path.join(VAULT_ROOT, s3_key.replace("/", os.sep))
    if not os.path.exists(full_path):
        raise HTTPException(status_code=404, detail="XML file not found.")
    with open(full_path, "r", encoding="utf-8") as f:
        return PlainTextResponse(f.read())