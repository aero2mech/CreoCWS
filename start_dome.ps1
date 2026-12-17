Set-Location "H:\UniversalCWS"
$Py = "H:\UniversalCWS\venv\Scripts\python.exe"
$Uvi = "H:\UniversalCWS\venv\Scripts\uvicorn.exe"

Start-Process powershell -ArgumentList "-NoExit", "-Command", "cd H:\UniversalCWS; & '$Uvi' milestone_1_pdm_packages.app.main:app --port 8001"
Start-Process powershell -ArgumentList "-NoExit", "-Command", "cd H:\UniversalCWS; & '$Uvi' milestone_2_cws_web.app.main:app --port 8002"
Start-Process powershell -ArgumentList "-NoExit", "-Command", "cd H:\UniversalCWS; & '$Uvi' milestone_3_console_worker.app.main:app --port 8003"
Start-Process powershell -ArgumentList "-NoExit", "-Command", "cd H:\UniversalCWS; & '$Uvi' unified_dome.app.main:app --port 8000"
Start-Process powershell -ArgumentList "-NoExit", "-Command", "cd H:\UniversalCWS; & '$Py' milestone_3_console_worker\worker\creo_worker_m3.py"

Start-Sleep -Seconds 2
Start-Process "http://127.0.0.1:8000"