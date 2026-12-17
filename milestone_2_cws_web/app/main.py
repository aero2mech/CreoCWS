import json
import os
import random
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Any, Dict, List, Optional
from fastapi import Depends, FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from .models import BatchOrder, ConfigBatch, CwsSessionLocal, PdmSessionLocal, init_cws_db

VAULT_ROOT = r"H:\UniversalCWS\vault_s3"
STATIC_DIR = r"H:\UniversalCWS\milestone_2_cws_web\app\static"
OLLAMA_URL = "http://127.0.0.1:11434/api/generate"
OLLAMA_MODEL = "gemma4:e4b"

os.makedirs(VAULT_ROOT, exist_ok=True)
init_cws_db()

app = FastAPI(title="Universal CWS - Milestone 2: CWS Web Validation & Batch Matrix")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def get_cws_db():
    db = CwsSessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_pdm_db():
    db = PdmSessionLocal()
    try:
        yield db
    finally:
        db.close()


class S3VaultService:
    @staticmethod
    def put_text(s3_key: str, content: str) -> str:
        full_path = os.path.join(VAULT_ROOT, s3_key.replace("/", os.sep))
        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        with open(full_path, "w", encoding="utf-8") as f:
            f.write(content)
        return s3_key

    @staticmethod
    def read_text(s3_key: str) -> str:
        full_path = os.path.join(VAULT_ROOT, s3_key.replace("/", os.sep))
        if not os.path.exists(full_path):
            raise FileNotFoundError(f"S3 object not found: {s3_key}")
        with open(full_path, "r", encoding="utf-8") as f:
            return f.read()


# --- Helper: Query Milestone 1 PDM Base Objects & Rules ---
def fetch_pdm_object_details(pdm_db: Session, item_number: str, revision: str):
    row = pdm_db.execute(
        text("SELECT id, item_number, revision, name, description, lifecycle_state FROM base_objects WHERE item_number = :item AND revision = :rev"),
        {"item": item_number, "rev": revision},
    ).fetchone()
    if not row:
        return None

    attrs = pdm_db.execute(
        text("SELECT attr_name, data_type, default_value, min_value, max_value, allowed_values, required FROM pdm_attributes WHERE base_object_id = :oid ORDER BY id"),
        {"oid": row.id},
    ).fetchall()

    pkg = pdm_db.execute(
        text("SELECT id, package_name, s3_key, top_model, cad_options FROM cad_packages WHERE base_object_id = :oid ORDER BY id DESC LIMIT 1"),
        {"oid": row.id},
    ).fetchone()

    attr_list = []
    for a in attrs:
        allowed = json.loads(a.allowed_values) if isinstance(a.allowed_values, str) else (a.allowed_values or [])
        attr_list.append({
            "attr_name": a.attr_name,
            "data_type": a.data_type,
            "default_value": a.default_value,
            "min_value": a.min_value,
            "max_value": a.max_value,
            "allowed_values": allowed,
            "required": bool(a.required),
        })

    return {
        "id": row.id,
        "item_number": row.item_number,
        "revision": row.revision,
        "name": row.name,
        "description": row.description,
        "lifecycle_state": row.lifecycle_state,
        "attributes": attr_list,
        "package": {
            "id": pkg.id,
            "package_name": pkg.package_name,
            "s3_key": pkg.s3_key,
            "top_model": pkg.top_model,
            "cad_options": json.loads(pkg.cad_options) if isinstance(pkg.cad_options, str) else (pkg.cad_options or {}),
        } if pkg else None,
    }


# --- PDM Boundary Validation Engine ---
def validate_against_pdm(attributes: List[Dict[str, Any]], params: Dict[str, Any]) -> List[str]:
    errors = []
    for rule in attributes:
        name = rule["attr_name"]
        dtype = rule["data_type"].upper()
        raw_val = str(params.get(name, "")).strip()

        if rule["required"] and raw_val == "":
            errors.append(f"[{name}] Required attribute is missing.")
            continue
        if raw_val == "":
            continue

        if dtype in ("FLOAT", "INTEGER"):
            try:
                num_val = int(raw_val) if dtype == "INTEGER" else float(raw_val)
                if rule["min_value"] not in (None, "") and num_val < float(rule["min_value"]):
                    errors.append(f"[{name}] Value {num_val} is below PDM min limit ({rule['min_value']}).")
                if rule["max_value"] not in (None, "") and num_val > float(rule["max_value"]):
                    errors.append(f"[{name}] Value {num_val} exceeds PDM max limit ({rule['max_value']}).")
            except ValueError:
                errors.append(f"[{name}] Expected {dtype}, got '{raw_val}'.")

        if rule["allowed_values"]:
            if raw_val not in rule["allowed_values"]:
                errors.append(f"[{name}] '{raw_val}' not in allowed list {rule['allowed_values']}.")

    return errors


# --- Enterprise SAP/PDM XML & PTC Creo ParamXML Builders ---
def build_sap_cuvlm_xml(batch_code: str, order_seq: str, item_number: str, revision: str, params: Dict[str, Any]) -> str:
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        "<CWSOrderPayload>",
        f"  <BatchID>{batch_code}</BatchID>",
        f"  <OrderSeq>{order_seq}</OrderSeq>",
        f"  <BaseObject>{item_number}</BaseObject>",
        f"  <Revision>{revision}</Revision>",
    ]
    for k, v in params.items():
        lines.extend([
            "  <Z1CUVLM>",
            f"    <CHARC>{k}</CHARC>",
            f"    <VALUE>{v}</VALUE>",
            "  </Z1CUVLM>",
        ])
    lines.append("</CWSOrderPayload>")
    return "\n".join(lines)


def build_ptc_creo_param_xml(top_model: str, attributes: List[Dict[str, Any]], params: Dict[str, Any]) -> str:
    model_stem = top_model.split(".")[0].upper() if top_model else "MODEL"
    model_type = "ASSEMBLY" if ".asm" in top_model.lower() else "PART"
    type_map = {a["attr_name"]: a["data_type"].upper() for a in attributes}

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<ParamXML xmlns="http://www.ptc.com">',
        f'  <Model Name="{model_stem}" Type="{model_type}">',
    ]
    for k, v in params.items():
        dtype = type_map.get(k, "STRING")
        ptc_type = "REAL" if dtype == "FLOAT" else ("INTEGER" if dtype == "INTEGER" else "STRING")
        val_str = str(float(v)) if ptc_type == "REAL" else str(v)
        lines.extend([
            f'    <Parameter Name="{k}" Type="{ptc_type}">',
            f"      <Value>{val_str}</Value>",
            "    </Parameter>",
        ])
    lines.extend(["  </Model>", "</ParamXML>"])
    return "\n".join(lines)


# --- Pydantic Request Schemas ---
class OrderColumnInput(BaseModel):
    order_seq: str
    parameters: Dict[str, Any]


class BatchSubmitRequest(BaseModel):
    item_number: str
    revision: str = "A"
    execution_mode: str = "CAD"  # PDM_ONLY or CAD
    source: str = "CWS_WEB"
    orders: List[OrderColumnInput]


class AiGenerateRequest(BaseModel):
    item_number: str
    revision: str = "A"
    count: int = 4


# --- Endpoints ---
@app.get("/")
def serve_ui():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/api/cws/pdm-objects")
def get_available_pdm_objects(pdm_db: Session = Depends(get_pdm_db)):
    rows = pdm_db.execute(text("SELECT item_number, revision, name, lifecycle_state FROM base_objects ORDER BY id DESC")).fetchall()
    result = []
    for r in rows:
        details = fetch_pdm_object_details(pdm_db, r.item_number, r.revision)
        if details:
            result.append(details)
    return result


@app.post("/api/cws/batches")
def submit_batch(payload: BatchSubmitRequest, cws_db: Session = Depends(get_cws_db), pdm_db: Session = Depends(get_pdm_db)):
    pdm_obj = fetch_pdm_object_details(pdm_db, payload.item_number, payload.revision)
    if not pdm_obj:
        raise HTTPException(status_code=404, detail=f"Base Object {payload.item_number}/{payload.revision} not found in PDM.")

    if payload.execution_mode == "CAD" and not pdm_obj["package"]:
        raise HTTPException(status_code=400, detail="No CAD Package uploaded for this Base Object in Milestone 1 PDM.")

    batch_code = f"CW{datetime.now().strftime('%H%M%S')}{random.randint(10, 99)}"
    batch = ConfigBatch(
        batch_code=batch_code,
        base_item_number=payload.item_number,
        base_revision=payload.revision,
        execution_mode=payload.execution_mode,
        source=payload.source,
    )
    cws_db.add(batch)
    cws_db.flush()

    top_model = pdm_obj["package"]["top_model"] if pdm_obj["package"] else ""
    summary = []

    for col in payload.orders:
        errors = validate_against_pdm(pdm_obj["attributes"], col.parameters)
        if errors:
            order_rec = BatchOrder(
                batch_id=batch.id,
                order_seq=col.order_seq,
                configured_object_id="",
                parameters=col.parameters,
                pdm_status="FAILED_PDM",
                validation_errors=errors,
                cad_status="SKIPPED",
                worker_log="Blocked at PDM boundary gate.",
            )
        else:
            cfg_id = f"Sim:{batch_code}-{col.order_seq}-{payload.item_number}/{payload.revision}"
            sap_xml = build_sap_cuvlm_xml(batch_code, col.order_seq, payload.item_number, payload.revision, col.parameters)
            creo_xml = build_ptc_creo_param_xml(top_model, pdm_obj["attributes"], col.parameters)

            sap_key = f"orders_xml/{batch_code}/{col.order_seq}_sap.xml"
            creo_key = f"orders_xml/{batch_code}/{col.order_seq}_creo_params.xml"
            S3VaultService.put_text(sap_key, sap_xml)
            S3VaultService.put_text(creo_key, creo_xml)

            cad_state = "QUEUED" if payload.execution_mode == "CAD" else "SKIPPED"
            log_msg = "Validated in PDM & queued for Creo CAD Worker." if payload.execution_mode == "CAD" else "Configured Object created in PDM only."

            order_rec = BatchOrder(
                batch_id=batch.id,
                order_seq=col.order_seq,
                configured_object_id=cfg_id,
                parameters=col.parameters,
                pdm_status="VALIDATED_PDM",
                validation_errors=[],
                cad_status=cad_state,
                sap_xml_key=sap_key,
                creo_xml_key=creo_key,
                worker_log=log_msg,
            )
        cws_db.add(order_rec)
        summary.append({"order_seq": col.order_seq, "pdm_status": order_rec.pdm_status, "configured_object_id": order_rec.configured_object_id})

    cws_db.commit()
    return {"status": "processed", "batch_code": batch_code, "orders": summary}


@app.post("/api/cws/ingest-xml")
async def ingest_sap_xml(
    execution_mode: str = "CAD",
    file: UploadFile = File(...),
    cws_db: Session = Depends(get_cws_db),
    pdm_db: Session = Depends(get_pdm_db),
):
    """Ingests external SAP/PDM <Z1CUVLM> order XML and dispatches through the exact same PDM validation gate."""
    raw = (await file.read()).decode("utf-8")
    root = ET.fromstring(raw)
    item_number = root.findtext("BaseObject", "").strip()
    revision = root.findtext("Revision", "A").strip()
    order_seq = root.findtext("OrderSeq", "1-010").strip()

    params = {}
    for seg in root.findall(".//Z1CUVLM"):
        charc = seg.findtext("CHARC", "").strip()
        val = seg.findtext("VALUE", "").strip()
        if charc:
            params[charc] = val

    req = BatchSubmitRequest(
        item_number=item_number,
        revision=revision,
        execution_mode=execution_mode,
        source="SAP_XML",
        orders=[OrderColumnInput(order_seq=order_seq, parameters=params)],
    )
    return submit_batch(req, cws_db=cws_db, pdm_db=pdm_db)


@app.post("/api/cws/ai-generate-orders")
def ai_generate_test_matrix(req: AiGenerateRequest, pdm_db: Session = Depends(get_pdm_db)):
    """Agentic AI Test Matrix Generator: creates nominal, boundary min/max, and stress-test order columns."""
    pdm_obj = fetch_pdm_object_details(pdm_db, req.item_number, req.revision)
    if not pdm_obj:
        raise HTTPException(status_code=404, detail="Base Object not found.")

    attrs = pdm_obj["attributes"]

    # Try local Ollama first for intelligent engineering combinations
    prompt = (
        f"You are a CAD QA Automation Agent. Generate {req.count} test order configurations as a JSON array of objects "
        f"for part {req.item_number} with attributes: {json.dumps(attrs)}. "
        f"Include: 1 nominal order, 1 at exact minimum limits, 1 at exact maximum limits, and 1 intentionally out-of-bounds order "
        f"to test PDM rule rejection. Return ONLY a valid JSON array where each element has keys matching attr_name."
    )
    try:
        body = json.dumps({"model": OLLAMA_MODEL, "prompt": prompt, "stream": False, "format": "json"}).encode("utf-8")
        http_req = urllib.request.Request(OLLAMA_URL, data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(http_req, timeout=8) as resp:
            raw_json = json.loads(resp.read().decode("utf-8")).get("response", "[]")
            parsed = json.loads(raw_json)
            if isinstance(parsed, dict) and "orders" in parsed:
                parsed = parsed["orders"]
            if isinstance(parsed, list) and len(parsed) > 0:
                orders = [{"order_seq": f"{i+1}-010", "parameters": {k: str(v) for k, v in row.items()}} for i, row in enumerate(parsed)]
                return {"agent": f"Ollama ({OLLAMA_MODEL})", "orders": orders}
    except Exception:
        pass

    # Deterministic Boundary-Matrix Fallback if Ollama is offline
    nominal, low_edge, high_edge, out_of_bounds = {}, {}, {}, {}
    for idx, a in enumerate(attrs):
        name = a["attr_name"]
        nominal[name] = a["default_value"]
        if a["data_type"] in ("FLOAT", "INTEGER"):
            low_edge[name] = a["min_value"] or a["default_value"]
            high_edge[name] = a["max_value"] or a["default_value"]
            # Make first numeric attribute intentionally exceed max_value to verify PDM rejection
            if idx == 0 and a["max_value"]:
                out_of_bounds[name] = str(float(a["max_value"]) + 150)
            else:
                out_of_bounds[name] = a["default_value"]
        elif a["allowed_values"]:
            low_edge[name] = a["allowed_values"][0]
            high_edge[name] = a["allowed_values"][-1]
            out_of_bounds[name] = a["allowed_values"][0]
        else:
            low_edge[name] = high_edge[name] = out_of_bounds[name] = a["default_value"]

    orders = [
        {"order_seq": "1-010", "parameters": nominal},
        {"order_seq": "2-010", "parameters": low_edge},
        {"order_seq": "3-010", "parameters": high_edge},
        {"order_seq": "4-010", "parameters": out_of_bounds},
    ][: req.count]
    return {"agent": "Deterministic Boundary Engine", "orders": orders}


@app.get("/api/cws/batches")
def list_batches(cws_db: Session = Depends(get_cws_db)):
    batches = cws_db.query(ConfigBatch).order_by(ConfigBatch.id.desc()).limit(20).all()
    out = []
    for b in batches:
        out.append({
            "id": b.id,
            "batch_code": b.batch_code,
            "base_item_number": b.base_item_number,
            "base_revision": b.base_revision,
            "execution_mode": b.execution_mode,
            "source": b.source,
            "created_at": b.created_at.strftime("%Y-%m-%d %H:%M:%S"),
            "orders": [
                {
                    "id": o.id,
                    "order_seq": o.order_seq,
                    "configured_object_id": o.configured_object_id,
                    "parameters": o.parameters,
                    "pdm_status": o.pdm_status,
                    "validation_errors": o.validation_errors,
                    "cad_status": o.cad_status,
                    "sap_xml_key": o.sap_xml_key,
                    "creo_xml_key": o.creo_xml_key,
                    "worker_log": o.worker_log,
                }
                for o in b.orders
            ],
        })
    return out


@app.get("/api/cws/xml-preview")
def preview_xml_file(s3_key: str):
    try:
        return PlainTextResponse(S3VaultService.read_text(s3_key))
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))