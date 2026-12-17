import os
import urllib.request
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import create_engine, text

STATIC_DIR = r"H:\UniversalCWS\unified_dome\app\static"
PDM_ENGINE = create_engine(r"sqlite:///H:/UniversalCWS/milestone_1_pdm_packages/pdm_m1.db", connect_args={"check_same_thread": False})
CWS_ENGINE = create_engine(r"sqlite:///H:/UniversalCWS/milestone_2_cws_web/cws_m2.db", connect_args={"check_same_thread": False})

app = FastAPI(title="Universal CWS — Unified Enterprise Dome")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def check_port(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=0.6) as resp:
            return resp.status == 200
    except Exception:
        return False


@app.get("/")
def serve_dome():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/api/dome/summary")
def get_dome_summary():
    pdm_objects, cad_packages = 0, 0
    total_batches, queued, processing, completed, failed_pdm, failed_cad = 0, 0, 0, 0, 0, 0

    try:
        with PDM_ENGINE.connect() as conn:
            pdm_objects = conn.execute(text("SELECT COUNT(*) FROM base_objects")).scalar() or 0
            cad_packages = conn.execute(text("SELECT COUNT(*) FROM cad_packages")).scalar() or 0
    except Exception:
        pass

    try:
        with CWS_ENGINE.connect() as conn:
            total_batches = conn.execute(text("SELECT COUNT(*) FROM config_batches")).scalar() or 0
            queued = conn.execute(text("SELECT COUNT(*) FROM batch_orders WHERE cad_status='QUEUED'")).scalar() or 0
            processing = conn.execute(text("SELECT COUNT(*) FROM batch_orders WHERE cad_status='PROCESSING'")).scalar() or 0
            completed = conn.execute(text("SELECT COUNT(*) FROM batch_orders WHERE cad_status='COMPLETED'")).scalar() or 0
            failed_pdm = conn.execute(text("SELECT COUNT(*) FROM batch_orders WHERE pdm_status='FAILED_PDM'")).scalar() or 0
            failed_cad = conn.execute(text("SELECT COUNT(*) FROM batch_orders WHERE cad_status='FAILED'")).scalar() or 0
    except Exception:
        pass

    return {
        "metrics": {
            "pdm_objects": pdm_objects,
            "cad_packages": cad_packages,
            "total_batches": total_batches,
            "queued": queued,
            "processing": processing,
            "completed": completed,
            "failed_pdm": failed_pdm,
            "failed_cad": failed_cad,
        },
        "services": {
            "m1_pdm": {"port": 8001, "url": "http://127.0.0.1:8001", "online": check_port("http://127.0.0.1:8001/api/pdm/objects")},
            "m2_cws_web": {"port": 8002, "url": "http://127.0.0.1:8002", "online": check_port("http://127.0.0.1:8002/api/cws/batches")},
            "m3_console": {"port": 8003, "url": "http://127.0.0.1:8003", "online": check_port("http://127.0.0.1:8003/api/console/queue")},
        },
    }