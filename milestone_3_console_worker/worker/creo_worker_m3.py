import csv
import glob
import os
import shutil
import socket
import subprocess
import time
import xml.etree.ElementTree as ET
import zipfile
import requests

CONSOLE_URL = "http://127.0.0.1:8003"
VAULT_ROOT = r"H:\UniversalCWS\vault_s3"
SANDBOX_ROOT = r"H:\UniversalCWS\milestone_3_console_worker\sandboxes"
CREO_EXE = r"C:\Program Files\PTC\Creo 10.0.0.0\Parametric\bin\parametric.exe"
CREO_AGENT_DIR = r"C:\Program Files\PTC\Creo\Agent"
PROTK_DAT_SRC = r"H:\UniversalCWS\creo_toolkit_bridge\protk.dat"
WORKER_ID = f"CREO10-{socket.gethostname()}"

os.makedirs(SANDBOX_ROOT, exist_ok=True)


def parse_creo_param_xml(xml_full_path):
    """Extracts parameter name -> value mapping directly from PTC <ParamXML>."""
    tree = ET.parse(xml_full_path)
    root = tree.getroot()
    params = {}
    for elem in root.iter():
        if elem.tag.endswith("Parameter"):
            p_name = elem.attrib.get("Name", "").strip()
            val_text = ""
            for child in elem:
                if child.tag.endswith("Value") and child.text:
                    val_text = child.text.strip()
            if p_name:
                params[p_name] = val_text
    return params


def unpack_cad_package(package_s3_key, sandbox_dir):
    """Unpacks CAD Package ZIP from S3 Vault and normalizes Creo versioned extensions (.prt.3 -> .prt)."""
    zip_path = os.path.join(VAULT_ROOT, package_s3_key.replace("/", os.sep))
    if not os.path.exists(zip_path):
        raise FileNotFoundError(f"CAD Package ZIP missing in S3 Vault: {package_s3_key}")

    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            raw_name = os.path.basename(info.filename)
            if not raw_name:
                continue
            parts = raw_name.split(".")
            clean_name = ".".join(parts[:-1]) if (len(parts) > 2 and parts[-1].isdigit()) else raw_name
            dest_path = os.path.join(sandbox_dir, clean_name)
            with zf.open(info) as src, open(dest_path, "wb") as dst:
                shutil.copyfileobj(src, dst)


def run_creo_toolkit_headless(sandbox_dir, timeout_sec=180):
    """Launches Creo 10 using UniversalCWS_Bridge.dll (zero trail files)."""
    if not os.path.exists(PROTK_DAT_SRC):
        raise FileNotFoundError(f"protk.dat not found at {PROTK_DAT_SRC}")

    shutil.copy2(PROTK_DAT_SRC, os.path.join(sandbox_dir, "protk.dat"))

    env = os.environ.copy()
    env["CWS_WORKER_JOB_DIR"] = sandbox_dir
    if os.path.isdir(CREO_AGENT_DIR):
        env["PATH"] = CREO_AGENT_DIR + os.pathsep + env.get("PATH", "")

    # No -g:no_graphics so Creo 10 Platform Agent & saved DLL trust work reliably.
    # main.cpp calls ProEngineerEnd() immediately after ExecuteHeadlessWorkerJob() finishes.
    res = subprocess.run(
        [CREO_EXE],
        cwd=sandbox_dir,
        env=env,
        timeout=timeout_sec,
        check=False,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )

    log_path = os.path.join(sandbox_dir, "toolkit_worker.log")
    if not os.path.exists(log_path):
        raise RuntimeError(
            f"toolkit_worker.log not created (Creo return code {res.returncode}). "
            "Verify protk.dat exec_file points to build\\Release\\UniversalCWS_Bridge.dll "
            "and that the DLL is trusted in Creo."
        )

    with open(log_path, "r", encoding="utf-8", errors="replace") as lf:
        toolkit_log = lf.read().strip()

    if "REGEN_FAILED" in toolkit_log or "RETRIEVE_FAILED" in toolkit_log:
        raise RuntimeError(f"Creo Toolkit execution failed:\n{toolkit_log}")

    return res.returncode, toolkit_log


def generate_bom_csv(sandbox_dir, job, xml_params, file_stem):
    """Generates manufacturing BOM & parameter specification CSV when requested by CADRobot_Options."""
    csv_path = os.path.join(sandbox_dir, f"{file_stem}_BOM.csv")
    with open(csv_path, "w", newline="", encoding="utf-8") as cf:
        writer = csv.writer(cf)
        writer.writerow(["ConfiguredObjectID", "BatchCode", "OrderSeq", "BaseItem", "TopModel", "Attribute", "Value"])
        for k, v in xml_params.items():
            writer.writerow([
                job["configured_object_id"],
                job["batch_code"],
                job["order_seq"],
                f"{job['base_item_number']}/{job['base_revision']}",
                job["top_model"],
                k,
                v,
            ])
    return csv_path


def execute_job(job):
    job_id = job["id"]
    batch_code = job["batch_code"]
    order_seq = job["order_seq"]
    cad_opts = job.get("cad_options") or {}
    prefix = cad_opts.get("output_prefix") or job["base_item_number"]
    file_stem = f"{prefix}_{batch_code}_{order_seq}"

    sandbox_dir = os.path.join(SANDBOX_ROOT, f"{batch_code}_{order_seq}")
    if os.path.exists(sandbox_dir):
        shutil.rmtree(sandbox_dir, ignore_errors=True)
    os.makedirs(sandbox_dir, exist_ok=True)

    start_ts = time.time()
    logs = [f"[{WORKER_ID}] Starting job {job['configured_object_id']}"]

    try:
        # 1. Unpack CAD Package ZIP from S3 Vault
        unpack_cad_package(job["package_s3_key"], sandbox_dir)
        logs.append(f"Unpacked CAD Package: {job['package_s3_key']}")

        # 2. Read PTC <ParamXML> from S3 Vault & copy to sandbox for HeadlessExecutor.cpp
        xml_full_path = os.path.join(VAULT_ROOT, job["creo_xml_key"].replace("/", os.sep))
        shutil.copy2(xml_full_path, os.path.join(sandbox_dir, "order_params.xml"))

        # Write job_manifest.txt so HeadlessExecutor.cpp works for any part/asm/drw
        top_model_raw = os.path.basename(job["top_model"])
        parts = top_model_raw.split(".")
        top_model_clean = ".".join(parts[:-1]) if (len(parts) > 2 and parts[-1].isdigit()) else top_model_raw

        drws = glob.glob(os.path.join(sandbox_dir, "*.drw"))
        mapped_drw = os.path.basename(drws[0]) if drws else ""

        with open(os.path.join(sandbox_dir, "job_manifest.txt"), "w", encoding="utf-8") as mf:
            mf.write(f"top_model={top_model_clean}\n")
            mf.write(f"mapped_drawing={mapped_drw}\n")
            mf.write(f"output_stem={file_stem}\n")
            mf.write(f"export_pdf={1 if cad_opts.get('export_pdf', True) else 0}\n")
            mf.write(f"export_dxf={1 if cad_opts.get('export_dxf', True) else 0}\n")
            mf.write(f"export_step={1 if cad_opts.get('export_step', False) else 0}\n")
            mf.write(f"export_iges={1 if cad_opts.get('export_iges', False) else 0}\n")
            mf.write(f"export_bom_csv={1 if cad_opts.get('export_bom_csv', True) else 0}\n")

        xml_params = parse_creo_param_xml(xml_full_path)
        logs.append(f"Parsed Creo ParamXML: {xml_params}")

        # 3. Write minimal config.pro (no trail file needed)
        with open(os.path.join(sandbox_dir, "config.pro"), "w", encoding="utf-8") as cf:
            cf.write("web_browser_homepage about:blank\n")
            cf.write("enable_resource_center no\n")
            cf.write("override_store_back yes\n")
            cf.write("file_open_default_folder working_directory\n")

        # 4. Execute Creo 10 via UniversalCWS_Bridge.dll
        print(f"[{batch_code}/{order_seq}] Running Creo 10 Toolkit worker with XML params: {xml_params}...")
        rc, toolkit_log = run_creo_toolkit_headless(sandbox_dir, timeout_sec=180)
        logs.append(f"Creo 10 Toolkit exited with return code {rc}")
        logs.append(f"--- toolkit_worker.log ---\n{toolkit_log}")

        # 5. Collect deliverables per CADRobot_Options.json
        deliverables = []
        if cad_opts.get("export_pdf", True):
            pdfs = glob.glob(os.path.join(sandbox_dir, "*.pdf"))
            if not pdfs:
                raise RuntimeError("CADOptions requested PDF, but no PDF was generated by Creo Toolkit.")
            deliverables.append(pdfs[0])

        for flag, ext, label in [
            ("export_dxf", "*.dxf", "DXF"),
            ("export_step", "*.stp", "STEP"),
            ("export_iges", "*.igs", "IGES"),
        ]:
            if cad_opts.get(flag, False):
                matches = glob.glob(os.path.join(sandbox_dir, ext))
                if matches:
                    deliverables.append(matches[0])
                else:
                    logs.append(f"NOTE: {label} requested, but no {ext} file was produced.")

        if cad_opts.get("export_bom_csv", True):
            comp_bom = os.path.join(sandbox_dir, "component_bom.csv")
            if os.path.exists(comp_bom):
                deliverables.append(comp_bom)
            bom_csv = generate_bom_csv(sandbox_dir, job, xml_params, file_stem)
            deliverables.append(bom_csv)

        deliverables.append(os.path.join(sandbox_dir, "order_params.xml"))

        # 6. Package consolidated ZIP and upload to S3 Vault outputs/
        zip_s3_key = f"outputs/{batch_code}/{file_stem}.zip"
        zip_full_path = os.path.join(VAULT_ROOT, zip_s3_key.replace("/", os.sep))
        os.makedirs(os.path.dirname(zip_full_path), exist_ok=True)

        with zipfile.ZipFile(zip_full_path, "w", zipfile.ZIP_DEFLATED) as zout:
            for item_path in deliverables:
                zout.write(item_path, arcname=os.path.basename(item_path))

        duration = time.time() - start_ts
        logs.append(f"Published consolidated ZIP to S3 Vault: {zip_s3_key} ({len(deliverables)} files) in {duration:.1f}s")

        requests.post(
            f"{CONSOLE_URL}/api/console/jobs/{job_id}/complete",
            json={
                "worker_id": WORKER_ID,
                "duration_sec": duration,
                "output_zip_key": zip_s3_key,
                "worker_log": "\n".join(logs),
            },
            timeout=10,
        ).raise_for_status()

        print(f"[{batch_code}/{order_seq}] COMPLETED in {duration:.1f}s -> {zip_s3_key}\n")
        shutil.rmtree(sandbox_dir, ignore_errors=True)

    except Exception as e:
        duration = time.time() - start_ts
        log_path = os.path.join(sandbox_dir, "toolkit_worker.log")
        if os.path.exists(log_path):
            with open(log_path, "r", encoding="utf-8", errors="ignore") as lf:
                logs.append("--- toolkit_worker.log ---\n" + lf.read())
        logs.append(f"ERROR: {e}")

        print(f"[{batch_code}/{order_seq}] FAILED: {e}\n")
        requests.post(
            f"{CONSOLE_URL}/api/console/jobs/{job_id}/fail",
            json={
                "worker_id": WORKER_ID,
                "duration_sec": duration,
                "worker_log": "\n".join(logs),
            },
            timeout=10,
        )


def poll_loop():
    print(f"Universal CWS Creo 10 Toolkit Worker [{WORKER_ID}] polling {CONSOLE_URL}...")
    while True:
        try:
            res = requests.post(f"{CONSOLE_URL}/api/console/claim", json={"worker_id": WORKER_ID}, timeout=5)
            job = res.json().get("job")
            if job:
                execute_job(job)
            else:
                time.sleep(2)
        except Exception as e:
            print(f"Waiting for CWS Console ({e})...")
            time.sleep(3)


if __name__ == "__main__":
    poll_loop()