"""
自動操盤戰略研究 — 第二輪稽核測試 (對齊與無缺漏驗證)
驗證：
1. unified_results.json 與 source_manifest.json 存在且結構完整
2. 八大基準策略無 NaN/Inf、無重複日期，且共同日期軸完全一致
3. 五大檢視模式 (5y / 3y / 1y / rolling_6m / rolling_3m) 輪次 round_id / start / end 完全對齊
"""
import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from app.config import RESULTS_DIR


def test_unified_results_alignment_and_integrity() -> None:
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

    for mode in ("10y", "5y", "3y", "1y"):
        contribs = set()
        ref_dates = None
        for sid in expected_ids:
            m = strats[sid]["modes"][mode]["metrics"]
            for k, v in m.items():
                assert isinstance(v, (int, float)) and not math.isnan(v) and not math.isinf(v), f"{sid} {mode} {k} 異常: {v}"
            contribs.add(m["total_contributed"])
            assert m["roi_on_cost_pct"] != 0.0, f"{sid} {mode} 報酬率為 0"

            curve = strats[sid]["modes"][mode]["curve"]
            dates = [p["date"] for p in curve]
            assert len(dates) == len(set(dates)), f"{sid} {mode} 存在重複日期"
            for p in curve:
                assert p["equity"] is not None and not math.isnan(p["equity"])
                assert p["roi_pct"] is not None and not math.isnan(p["roi_pct"])
            if ref_dates is None:
                ref_dates = dates
            else:
                assert dates == ref_dates, f"{sid} {mode} 日期軸與基準不一致"
        assert len(contribs) == 1, f"{mode} 各策略總投入本金不一致: {contribs}"

    for rmode, min_rounds in (("rolling_6m", 19), ("rolling_3m", 38), ("rolling_1m", 115)):
        ref_keys = None
        for sid in expected_ids:
            rounds = strats[sid]["modes"][rmode]["rounds"]
            assert len(rounds) >= min_rounds, f"{sid} {rmode} 輪數不足: {len(rounds)}"
            keys = [(r["round_id"], r["start"], r["end"]) for r in rounds]
            if ref_keys is None:
                ref_keys = keys
            else:
                assert keys == ref_keys, f"{sid} {rmode} 輪次對齊不一致"

    # 驗證區段趨勢與冠亞軍統計
    tr = data.get("trend_ranking", {})
    for rmode in ("rolling_1m", "rolling_3m", "rolling_6m"):
        assert rmode in tr, f"缺少 trend_ranking: {rmode}"
        s_tr = tr[rmode]["summary_by_trend"]
        total_cnt = s_tr["ALL"]["rounds_count"]
        sum_cnt = s_tr["BULL"]["rounds_count"] + s_tr["SIDEWAYS"]["rounds_count"] + s_tr["BEAR"]["rounds_count"]
        assert sum_cnt == total_cnt and total_cnt > 0, f"{rmode} 趨勢分類輪數加總不符: {sum_cnt} vs {total_cnt}"

    # 驗證趨勢冠軍輪動策略 (1M / 3M / 6M)
    cr = data.get("champion_rotation", {})
    for cid in ("champ_1m", "champ_3m", "champ_6m"):
        assert cid in cr, f"缺少趨勢冠軍輪動策略: {cid}"
        for mode in ("10y", "5y", "3y", "1y"):
            m = cr[cid]["modes"][mode]["metrics"]
            assert not math.isnan(m["roi_on_cost_pct"]) and not math.isinf(m["roi_on_cost_pct"])

    # 驗證三版本 5 年 6 萬計畫 (含轉0050舊版與不轉0050純複利新版)
    tp = data.get("three_plans_5y", {}).get("items", {})
    for pid in ("plan_v1", "plan_v1_pure", "plan_v2", "plan_v2_pure", "plan_v3", "plan_v3_pure", "0050_60k", "twii_60k"):
        assert pid in tp, f"缺少 6 萬計畫項目: {pid}"
        m = tp[pid]["metrics"]
        assert not math.isnan(m["roi_on_cost_pct"]) and not math.isinf(m["roi_on_cost_pct"])

    # 驗證 S6_O2 新版回滾驗證 (含方案A與方案C與深度風險評估)
    v2_root = data.get("s6_o2_v2", {})
    v2 = v2_root.get("items", {})
    assert "s6_o2_crash" not in v2, "應已移除暴跌預警版本"
    for vid in ("s6_o2_stop15", "s6_o2_opt_a", "s6_o2_opt_c"):
        assert vid in v2, f"缺少 S6_O2 新版: {vid}"
        for mode in ("10y", "5y", "3y", "1y"):
            m = v2[vid]["modes"][mode]["metrics"]
            assert not math.isnan(m["roi_on_cost_pct"]) and not math.isinf(m["roi_on_cost_pct"])
    ra = v2_root.get("risk_assessment", [])
    assert len(ra) >= 4, f"深度風險評估列數不足: {len(ra)}"

    # 驗證高勝率篩選對照版 (移除賠率 > 50% 標的)
    hw_vars = data.get("high_win_variants", {})
    expected_hw = ["us_tw_swing_hw", "odd_lot_hw", "multi_top1_hw", "multi_top2_hw", "multi_top3_hw"]
    for hid in expected_hw:
        assert hid in hw_vars, f"缺少高勝率對照版: {hid}"
        h = hw_vars[hid]
        for rs in h["removed_symbols"]:
            assert rs["loss_rate_pct"] > 50.0, f"{hid} 移除標的 {rs['sym']} 虧損率未超過 50%: {rs['loss_rate_pct']}"
        for ks in h["kept_symbols"]:
            assert ks["loss_rate_pct"] <= 50.0, f"{hid} 保留標的 {ks['sym']} 虧損率超過 50%: {ks['loss_rate_pct']}"
        for mode in ("10y", "5y", "3y", "1y"):
            m = h["modes"][mode]["metrics"]
            assert not math.isnan(m["roi_on_cost_pct"]) and not math.isinf(m["roi_on_cost_pct"])
            dates = [p["date"] for p in h["modes"][mode]["curve"]]
            assert len(dates) == len(set(dates))


if __name__ == "__main__":
    test_unified_results_alignment_and_integrity()
    print("ALL ROUND-2 AUDIT CHECKS PASSED!")
