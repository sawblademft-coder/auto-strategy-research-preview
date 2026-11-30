"""
自動操盤戰略研究 — FastAPI 後端伺服器
"""
import json
import time
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.config import BASE_DIR, RESULTS_DIR
from app.engines.orchestrator import ENGINE

FRONTEND_DIR = BASE_DIR / "frontend"

app = FastAPI(title="自動操盤戰略研究", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

if (FRONTEND_DIR / "vendor").exists():
    app.mount("/vendor", StaticFiles(directory=str(FRONTEND_DIR / "vendor")), name="vendor")


class FilterConfig(BaseModel):
    exclude_mods: List[str] = []
    exclude_tiers: List[str] = []
    exclude_markets: List[str] = []
    exclude_symbols: List[str] = []


class SimulateRequest(BaseModel):
    base_strategy: str = "us_tw_swing"
    label: str = "自訂模擬線"
    color: str = "#f43f5e"
    filter: FilterConfig = FilterConfig()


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


@app.post("/api/simulate")
def simulate_custom_line(req: SimulateRequest):
    valid_bases = {"odd_lot", "us_tw_swing", "multi_top1", "multi_top2", "multi_top3", "active_growth"}
    if req.base_strategy not in valid_bases:
        raise HTTPException(status_code=400, detail=f"不支援的基礎策略: {req.base_strategy}")

    cached = _load_cached_results()
    twii_modes = cached["strategies"]["twii"]["modes"]
    twii_refs = {
        "rolling_6m": twii_modes["rolling_6m"]["rounds"],
        "rolling_3m": twii_modes["rolling_3m"]["rounds"],
    }

    t0 = time.time()
    filter_dict = req.filter.model_dump()
    modes = ENGINE.run_all_modes_for_strategy(req.base_strategy, filter_dict, twii_refs)
    custom_id = f"custom_{int(time.time() * 1000)}"
    return {
        "id": custom_id,
        "name": req.label.strip() or f"自訂模擬 ({req.base_strategy})",
        "group": "自訂模擬",
        "base_strategy": req.base_strategy,
        "color": req.color,
        "filter": filter_dict,
        "elapsed_sec": round(time.time() - t0, 2),
        "modes": modes,
    }
