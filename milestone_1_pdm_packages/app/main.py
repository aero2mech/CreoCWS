import io
import json
import os
import zipfile
from typing import Dict, List, Optional
from fastapi import Depends, FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import or_
from sqlalchemy.orm import Session

from .models import BaseObject, CadPackage, ItemType, Material, PdmAttribute, SessionLocal, init_db

VAULT_ROOT = r"H:\UniversalCWS\vault_s3"
STATIC_DIR = r"H:\UniversalCWS\milestone_1_pdm_packages\app\static"

os.makedirs(VAULT_ROOT, exist_ok=True)
init_db()

app = FastAPI(title="Universal CWS - Milestone 1: Independent PDM & CAD Packages")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


class S3VaultService:
    @staticmethod
    def put_bytes(s3_key: str, data: bytes) -> str:
        full_path = os.path.join(VAULT_ROOT, s3_key.replace("/", os.sep))
        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        with open(full_path, "wb") as f:
            f.write(data)
        return s3_key

    @staticmethod
    def delete_key(s3_key: str) -> None:
        full_path = os.path.join(VAULT_ROOT, s3_key.replace("/", os.sep))
        if os.path.isfile(full_path):
            os.remove(full_path)

    @staticmethod
    def get_full_path(s3_key: str) -> str:
        return os.path.join(VAULT_ROOT, s3_key.replace("/", os.sep))


# --- Pydantic Schemas ---
class AttributeCreate(BaseModel):
    attr_name: str
    data_type: str = "FLOAT"
    default_value: str = ""
    min_value: Optional[str] = None
    max_value: Optional[str] = None
    allowed_values: List[str] = []
    required: bool = True


class BaseObjectCreate(BaseModel):
    item_number: str
    revision: str = "A"
    item_type: Optional[str] = "GEN"
    short_desc: Optional[str] = ""
    long_desc: Optional[str] = ""
    name: str
    description: str = ""
    lifecycle_state: str = "RELEASED"
    attributes: List[AttributeCreate] = []


class MaterialPayload(BaseModel):
    code: str
    name: str
    category: str = "METAL"
    density_kg_m3: Optional[float] = None
    notes: str = ""


class CadOptionsUpdate(BaseModel):
    export_pdf: bool = True
    export_dxf: bool = True
    export_bom_csv: bool = True
    export_step: bool = False
    export_iges: bool = False
    zip_all: bool = True
    output_prefix: str = ""
    target_pdm_state: str = "RELEASED"
    drawing_map: Dict[str, str] = {}


class CadPackageUpdate(BaseModel):
    package_name: Optional[str] = None
    top_model: Optional[str] = None
    drawing_map: Optional[Dict[str, str]] = None


def normalize_item_type(raw_type: Optional[str], item_number: str) -> str:
    if raw_type and raw_type.strip():
        return raw_type.strip().upper()
    prefix = ""
    for ch in item_number.strip():
        if ch.isalpha():
            prefix += ch.upper()
        else:
            break
    return prefix or "GEN"


def register_item_type(db: Session, code: str):
    if not db.query(ItemType).filter(ItemType.code == code).first():
        db.add(ItemType(code=code, name=code))
        db.flush()


def inspect_cad_zip(zip_bytes: bytes):
    discovered, warnings, prts, asms, drws = [], [], [], [], []
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            fname = os.path.basename(info.filename)
            if not fname:
                continue
            discovered.append(fname)
            if " " in fname:
                warnings.append(f"Filename contains spaces (Creo trail risk): '{fname}'")
            lower = fname.lower()
            base_lower = lower.rsplit(".", 1)[0] if lower.split(".")[-1].isdigit() else lower
            if base_lower.endswith(".asm"):
                asms.append(fname)
            elif base_lower.endswith(".prt"):
                prts.append(fname)
            elif base_lower.endswith(".drw"):
                drws.append(fname)

    top_model = asms[0] if asms else (prts[0] if prts else "")
    if not top_model:
        warnings.append("No .asm or .prt master model detected in package.")
    if not drws:
        warnings.append("No .drw drawing file detected; PDF/DXF export will require a drawing.")

    drawing_map = {}
    for model in asms + prts:
        stem = model.split(".")[0].lower()
        for drw in drws:
            if drw.split(".")[0].lower() == stem:
                drawing_map[model] = drw

    return top_model, discovered, drawing_map, warnings


@app.get("/")
def serve_ui():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/api/pdm/item-types")
def list_item_types(db: Session = Depends(get_db)):
    rows = db.query(ItemType).order_by(ItemType.code.asc()).all()
    return [{"code": r.code, "name": r.name, "created_at": r.created_at.isoformat()} for r in rows]


# --- Standalone Materials CRUD ---
@app.get("/api/pdm/materials")
def list_materials(q: str = Query(default=""), db: Session = Depends(get_db)):
    query = db.query(Material)
    if q.strip():
        like = f"%{q.strip()}%"
        query = query.filter(or_(Material.code.ilike(like), Material.name.ilike(like), Material.category.ilike(like)))
    rows = query.order_by(Material.code.asc()).all()
    return [
        {
            "id": m.id,
            "code": m.code,
            "name": m.name,
            "category": m.category,
            "density_kg_m3": m.density_kg_m3,
            "notes": m.notes,
        }
        for m in rows
    ]


@app.post("/api/pdm/materials")
def upsert_material(payload: MaterialPayload, db: Session = Depends(get_db)):
    code = payload.code.strip().upper()
    if not code:
        raise HTTPException(status_code=400, detail="Material code is required.")
    mat = db.query(Material).filter(Material.code == code).first()
    if mat:
        mat.name = payload.name.strip()
        mat.category = payload.category.strip().upper()
        mat.density_kg_m3 = payload.density_kg_m3
        mat.notes = payload.notes.strip()
        status = "updated"
    else:
        mat = Material(
            code=code,
            name=payload.name.strip(),
            category=payload.category.strip().upper(),
            density_kg_m3=payload.density_kg_m3,
            notes=payload.notes.strip(),
        )
        db.add(mat)
        status = "created"
    db.commit()
    db.refresh(mat)
    return {"status": status, "id": mat.id, "code": mat.code}


@app.put("/api/pdm/materials/{material_id}")
def update_material(material_id: int, payload: MaterialPayload, db: Session = Depends(get_db)):
    mat = db.query(Material).filter(Material.id == material_id).first()
    if not mat:
        raise HTTPException(status_code=404, detail="Material not found.")
    mat.code = payload.code.strip().upper()
    mat.name = payload.name.strip()
    mat.category = payload.category.strip().upper()
    mat.density_kg_m3 = payload.density_kg_m3
    mat.notes = payload.notes.strip()
    db.commit()
    return {"status": "updated", "id": mat.id}


@app.delete("/api/pdm/materials/{material_id}")
def delete_material(material_id: int, db: Session = Depends(get_db)):
    mat = db.query(Material).filter(Material.id == material_id).first()
    if not mat:
        raise HTTPException(status_code=404, detail="Material not found.")
    db.delete(mat)
    db.commit()
    return {"status": "deleted", "id": material_id}


# --- Base Objects (Search + Upsert) ---
@app.get("/api/pdm/objects")
def list_base_objects(q: str = Query(default=""), db: Session = Depends(get_db)):
    query = db.query(BaseObject)
    if q.strip():
        like = f"%{q.strip()}%"
        query = query.filter(
            or_(
                BaseObject.item_number.ilike(like),
                BaseObject.item_type.ilike(like),
                BaseObject.short_desc.ilike(like),
                BaseObject.long_desc.ilike(like),
                BaseObject.name.ilike(like),
            )
        )
    objs = query.order_by(BaseObject.id.desc()).all()
    return [
        {
            "id": o.id,
            "item_number": o.item_number,
            "revision": o.revision,
            "item_type": o.item_type or "GEN",
            "short_desc": o.short_desc or o.name,
            "long_desc": o.long_desc or o.description,
            "name": o.name,
            "description": o.description,
            "lifecycle_state": o.lifecycle_state,
            "attributes": [
                {
                    "id": a.id,
                    "attr_name": a.attr_name,
                    "data_type": a.data_type,
                    "default_value": a.default_value,
                    "min_value": a.min_value,
                    "max_value": a.max_value,
                    "allowed_values": a.allowed_values,
                    "required": a.required,
                }
                for a in o.attributes
            ],
            "packages": [
                {
                    "id": p.id,
                    "package_name": p.package_name,
                    "s3_key": p.s3_key,
                    "top_model": p.top_model,
                    "discovered_files": p.discovered_files,
                    "drawing_map": p.drawing_map,
                    "cad_options": p.cad_options,
                    "audit_warnings": p.audit_warnings,
                    "uploaded_at": p.uploaded_at.isoformat(),
                }
                for p in o.packages
            ],
        }
        for o in objs
    ]


@app.post("/api/pdm/sync-from-creo")
def sync_base_object_from_creo(payload: BaseObjectCreate, db: Session = Depends(get_db)):
    item_num = payload.item_number.strip()
    rev = payload.revision.strip()
    item_type = normalize_item_type(payload.item_type, item_num)
    short_desc = (payload.short_desc or payload.name).strip().upper()
    long_desc = (payload.long_desc or payload.description).strip()
    register_item_type(db, item_type)

    obj = db.query(BaseObject).filter(BaseObject.item_number == item_num, BaseObject.revision == rev).first()
    if not obj:
        obj = BaseObject(
            item_number=item_num,
            revision=rev,
            item_type=item_type,
            short_desc=short_desc,
            long_desc=long_desc,
            name=payload.name.strip(),
            description=payload.description.strip(),
            lifecycle_state=payload.lifecycle_state,
        )
        for attr in payload.attributes:
            obj.attributes.append(PdmAttribute(**attr.model_dump()))
        db.add(obj)
        db.commit()
        db.refresh(obj)
        return {"status": "created", "id": obj.id, "item_number": obj.item_number, "item_type": obj.item_type}

    obj.item_type = item_type
    obj.short_desc = short_desc
    obj.long_desc = long_desc
    existing_map = {a.attr_name: a for a in obj.attributes}
    for incoming in payload.attributes:
        if incoming.attr_name in existing_map:
            existing_attr = existing_map[incoming.attr_name]
            existing_attr.data_type = incoming.data_type
            existing_attr.default_value = incoming.default_value
        else:
            obj.attributes.append(PdmAttribute(**incoming.model_dump()))
    db.commit()
    db.refresh(obj)
    return {"status": "updated", "id": obj.id, "item_number": obj.item_number, "item_type": obj.item_type}


@app.post("/api/pdm/objects")
def upsert_base_object(payload: BaseObjectCreate, db: Session = Depends(get_db)):
    item_num = payload.item_number.strip()
    rev = payload.revision.strip()
    item_type = normalize_item_type(payload.item_type, item_num)
    short_desc = (payload.short_desc or payload.name).strip().upper()
    long_desc = (payload.long_desc or payload.description).strip()
    register_item_type(db, item_type)

    obj = db.query(BaseObject).filter(BaseObject.item_number == item_num).first()
    if not obj:
        obj = BaseObject(
            item_number=item_num,
            revision=rev,
            item_type=item_type,
            short_desc=short_desc,
            long_desc=long_desc,
            name=payload.name.strip(),
            description=payload.description.strip(),
            lifecycle_state=payload.lifecycle_state,
        )
        for attr in payload.attributes:
            obj.attributes.append(PdmAttribute(**attr.model_dump()))
        db.add(obj)
        db.commit()
        db.refresh(obj)
        return {"status": "created", "id": obj.id, "item_number": obj.item_number, "item_type": obj.item_type}

    obj.revision = rev
    obj.item_type = item_type
    obj.short_desc = short_desc
    obj.long_desc = long_desc
    obj.name = payload.name.strip()
    obj.description = payload.description.strip()
    obj.lifecycle_state = payload.lifecycle_state

    existing_map = {a.attr_name: a for a in obj.attributes}
    for incoming in payload.attributes:
        if incoming.attr_name in existing_map:
            ea = existing_map[incoming.attr_name]
            ea.data_type = incoming.data_type
            ea.default_value = incoming.default_value
            ea.min_value = incoming.min_value
            ea.max_value = incoming.max_value
            ea.allowed_values = incoming.allowed_values
            ea.required = incoming.required
        else:
            obj.attributes.append(PdmAttribute(**incoming.model_dump()))

    db.commit()
    db.refresh(obj)
    return {"status": "updated", "id": obj.id, "item_number": obj.item_number, "item_type": obj.item_type}


# --- CAD Packages (Upload / Replace / Edit / Delete) ---
@app.post("/api/pdm/objects/{object_id}/packages")
async def upload_cad_package(object_id: int, file: UploadFile = File(...), db: Session = Depends(get_db)):
    obj = db.query(BaseObject).filter(BaseObject.id == object_id).first()
    if not obj:
        raise HTTPException(status_code=404, detail="Base Object not found.")
    if not file.filename.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="Upload a .zip CAD Package containing .prt/.asm/.drw files.")

    raw_bytes = await file.read()
    top_model, discovered, drawing_map, warnings = inspect_cad_zip(raw_bytes)
    s3_key = f"packages/{obj.item_number}/{obj.revision}/{file.filename}"
    S3VaultService.put_bytes(s3_key, raw_bytes)

    default_options = {
        "export_pdf": True,
        "export_dxf": True,
        "export_bom_csv": True,
        "export_step": False,
        "export_iges": False,
        "zip_all": True,
        "output_prefix": obj.item_number,
        "target_pdm_state": "RELEASED",
    }

    pkg = db.query(CadPackage).filter(CadPackage.base_object_id == obj.id).order_by(CadPackage.id.desc()).first()
    if pkg:
        pkg.package_name = file.filename
        pkg.s3_key = s3_key
        pkg.top_model = top_model
        pkg.discovered_files = discovered
        pkg.drawing_map = drawing_map
        pkg.audit_warnings = warnings
    else:
        pkg = CadPackage(
            base_object_id=obj.id,
            package_name=file.filename,
            s3_key=s3_key,
            top_model=top_model,
            discovered_files=discovered,
            drawing_map=drawing_map,
            cad_options=default_options,
            audit_warnings=warnings,
        )
        db.add(pkg)

    db.commit()
    db.refresh(pkg)

    options_key = f"packages/{obj.item_number}/{obj.revision}/CADRobot_Options.json"
    sidecar = {"drawing_map": pkg.drawing_map, **pkg.cad_options}
    S3VaultService.put_bytes(options_key, json.dumps(sidecar, indent=2).encode("utf-8"))
    return {"status": "uploaded", "package_id": pkg.id, "s3_key": s3_key, "warnings": warnings}


@app.put("/api/pdm/packages/{package_id}")
def update_cad_package_meta(package_id: int, payload: CadPackageUpdate, db: Session = Depends(get_db)):
    pkg = db.query(CadPackage).filter(CadPackage.id == package_id).first()
    if not pkg:
        raise HTTPException(status_code=404, detail="CAD Package not found.")
    if payload.package_name is not None:
        pkg.package_name = payload.package_name.strip()
    if payload.top_model is not None:
        pkg.top_model = payload.top_model.strip()
    if payload.drawing_map is not None:
        pkg.drawing_map = payload.drawing_map
    db.commit()
    obj = pkg.base_object
    options_key = f"packages/{obj.item_number}/{obj.revision}/CADRobot_Options.json"
    S3VaultService.put_bytes(options_key, json.dumps({"drawing_map": pkg.drawing_map, **pkg.cad_options}, indent=2).encode("utf-8"))
    return {"status": "updated", "package_id": pkg.id}


@app.put("/api/pdm/packages/{package_id}/options")
def update_cad_options(package_id: int, opts: CadOptionsUpdate, db: Session = Depends(get_db)):
    pkg = db.query(CadPackage).filter(CadPackage.id == package_id).first()
    if not pkg:
        raise HTTPException(status_code=404, detail="CAD Package not found.")
    opts_dict = opts.model_dump()
    drawing_map = opts_dict.pop("drawing_map")
    pkg.cad_options = opts_dict
    if drawing_map:
        pkg.drawing_map = drawing_map
    db.commit()
    obj = pkg.base_object
    options_key = f"packages/{obj.item_number}/{obj.revision}/CADRobot_Options.json"
    S3VaultService.put_bytes(options_key, json.dumps({"drawing_map": pkg.drawing_map, **pkg.cad_options}, indent=2).encode("utf-8"))
    return {"status": "updated", "cad_options": pkg.cad_options}


@app.delete("/api/pdm/packages/{package_id}")
def delete_cad_package(package_id: int, db: Session = Depends(get_db)):
    pkg = db.query(CadPackage).filter(CadPackage.id == package_id).first()
    if not pkg:
        raise HTTPException(status_code=404, detail="CAD Package not found.")
    obj = pkg.base_object
    S3VaultService.delete_key(pkg.s3_key)
    S3VaultService.delete_key(f"packages/{obj.item_number}/{obj.revision}/CADRobot_Options.json")
    db.delete(pkg)
    db.commit()
    return {"status": "deleted", "package_id": package_id}