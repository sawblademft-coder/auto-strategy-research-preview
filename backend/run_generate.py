"""離線預先生成 unified_results.json 與 source_manifest.json"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from app.engines.orchestrator import ENGINE

if __name__ == "__main__":
    res = ENGINE.generate_all_baselines()
    print("Generated unified_results.json in", res["elapsed_sec"], "s")
    for sid, s in res["strategies"].items():
        m5 = s["modes"]["5y"]["metrics"]
        print(f"  {sid:14s} | 5Y ROI: {m5['roi_on_cost_pct']:7.2f}% | XIRR: {m5['xirr_pct']:6.2f}% | MDD: {m5['mdd_pct']:6.2f}% | Final: {m5['final_equity']:,.0f}")
