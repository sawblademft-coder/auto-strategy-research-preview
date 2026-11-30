"""
自動操盤戰略研究 — FastAPI 本機後端伺服器
"""
import json
from typing import Any, Dict

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.config import BASE_DIR, RESULTS_DIR
from app.engines.orchestrator import ENGINE

FRONTEND_DIR = BASE_DIR / "frontend"

app = FastAPI(title="自動操盤戰略研究", version="1.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

if (FRONTEND_DIR / "vendor").exists():
    app.mount("/vendor", StaticFiles(directory=str(FRONTEND_DIR / "vendor")), name="vendor")


def _load_cached_results() -> Dict[str, Any]:
    res_path = RESULTS_DIR / "unified_results.json"
    if not res_path.exists():
        return ENGINE.generate_all_baselines()
    with open(res_path, "r", encoding="utf-8") as f:
        return json.load(f)


@app.get("/")
def serve_dashboard():
    return FileResponse(str(FRONTEND_DIR / "dashboard.html"))


@app.get("/api/health")
def health():
    return {"status": "ok", "project": "自動操盤戰略研究"}


@app.get("/api/results")
def get_results():
    return _load_cached_results()


@app.post("/api/refresh")
def refresh_baselines():
    return ENGINE.generate_all_baselines()
