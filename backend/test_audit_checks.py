"""
自動操盤戰略研究 — 自動化數據稽核測試
驗證：
1. unified_results.json 與 source_manifest.json 存在且結構完整
2. 八大基準策略無 NaN/Inf，且同一時間窗之 total_contributed 完全一致
3. 五大檢視模式 (5y / 3y / 1y / rolling_6m / rolling_3m) 皆有真實數據與非零交易結果
4. 自訂條件模擬 (如排除美台 M3 國防航太) 能產出獨立且與原版不同的有效曲線
"""
import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from app.config import RESULTS_DIR
from app.engines.orchestrator import ENGINE


def run_audits() -> None:
    res_path = RESULTS_DIR / "unified_results.json"
    man_path = RESULTS_DIR / "source_manifest.json"
    assert res_path.exists(), "unified_results.json 不存在"
    assert man_path.exists(), "source_manifest.json 不存在"

    with open(res_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    strats = data["strategies"]
    expected_ids = ["twii", "0050", "odd_lot", "us_tw_swing", "multi_top1", "multi_top2", "multi_top3", "active_growth"]
    for sid in expected_ids:
        assert sid in strats, f"缺少策略: {sid}"

    for mode in ("5y", "3y", "1y"):
        contribs = set()
        for sid in expected_ids:
            m = strats[sid]["modes"][mode]["metrics"]
            for k, v in m.items():
                assert isinstance(v, (int, float)) and not math.isnan(v) and not math.isinf(v), f"{sid} {mode} {k} 數值異常: {v}"
            contribs.add(m["total_contributed"])
            assert m["roi_on_cost_pct"] != 0.0, f"{sid} {mode} 報酬率為 0 (疑未產生交易)"
        assert len(contribs) == 1, f"{mode} 各策略總投入本金不一致: {contribs}"

    for rmode, min_rounds in (("rolling_6m", 9), ("rolling_3m", 18)):
        for sid in expected_ids:
            rounds = strats[sid]["modes"][rmode]["rounds"]
            assert len(rounds) >= min_rounds, f"{sid} {rmode} 輪數不足: {len(rounds)}"

    # 測試自訂模擬：排除美台政商波段 M3 (國防航太)
    custom = ENGINE.run_all_modes_for_strategy("us_tw_swing", {"exclude_mods": ["M3"]}, None)
    orig_5y = strats["us_tw_swing"]["modes"]["5y"]["metrics"]["roi_on_cost_pct"]
    cust_5y = custom["5y"]["metrics"]["roi_on_cost_pct"]
    assert orig_5y != cust_5y, f"排除 M3 後曲線與原版完全相同 ({orig_5y}%)"

    print("ALL AUDIT CHECKS PASSED!")
    print(f"  5Y Benchmark ^TWII: {strats['twii']['modes']['5y']['metrics']['roi_on_cost_pct']}%")
    print(f"  5Y US-TW Orig:      {orig_5y}%")
    print(f"  5Y US-TW No-M3:     {cust_5y}%")


if __name__ == "__main__":
    run_audits()
