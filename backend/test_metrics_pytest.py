"""
XIRR 與 MDD 後端計算公式人工可驗算 Pytest 測試
"""
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from app.metrics import calc_xirr, compute_dca_metrics


def test_xirr_single_year_exact_10pct():
    """人工驗算：2022-01-01 投入 100,000，一年後 2023-01-01 拿回 110,000 -> XIRR = 10.00%"""
    cfs = [("2022-01-01", -100_000.0), ("2023-01-01", 110_000.0)]
    xirr = calc_xirr(cfs)
    assert xirr == pytest.approx(10.0, abs=0.05)


def test_xirr_weekly_dca_known_rate():
    """人工驗算：初始 100,000 + 每週投入 5,000 共 52 週，若每筆現金流都以年化 20% 複利至第 364 天，XIRR 必須等於 20.00%"""
    start = datetime(2022, 1, 3)
    end = start + timedelta(days=52 * 7)
    end_str = end.strftime("%Y-%m-%d")
    target_rate = 0.20

    cashflows = [(start.strftime("%Y-%m-%d"), -100_000.0)]
    for w in range(1, 52):
        dt_str = (start + timedelta(days=w * 7)).strftime("%Y-%m-%d")
        cashflows.append((dt_str, -5_000.0))

    # 依實際天數 / 365.25 反推理論期末總資產
    final_val = 0.0
    for dt_str, amt in cashflows:
        t = (end - datetime.strptime(dt_str, "%Y-%m-%d")).days / 365.25
        final_val += (-amt) * ((1.0 + target_rate) ** t)

    xirr = calc_xirr(cashflows + [(end_str, final_val)])
    assert xirr == pytest.approx(20.0, abs=0.05)


def test_xirr_empty_or_invalid_cashflows():
    """邊界檢查：無有效現金流時安全回傳 0.0"""
    assert calc_xirr([]) == 0.0
    assert calc_xirr([("2022-01-01", -100_000.0)]) == 0.0
    assert calc_xirr([("2022-01-01", -100_000.0), ("2022-01-01", 100_000.0)]) == 0.0


def test_mdd_pure_drawdown_no_injection():
    """人工驗算：無追加投入時，從 100,000 漲到 120,000 再跌到 90,000 -> MDD = (90000-120000)/120000 = -25.00%"""
    curve = [
        {"date": "2022-01-03", "equity": 100_000.0, "contributed": 100_000.0, "roi_pct": 0.0},
        {"date": "2022-01-04", "equity": 120_000.0, "contributed": 100_000.0, "roi_pct": 20.0},
        {"date": "2022-01-05", "equity": 90_000.0, "contributed": 100_000.0, "roi_pct": -10.0},
        {"date": "2022-01-06", "equity": 110_000.0, "contributed": 100_000.0, "roi_pct": 10.0},
    ]
    m = compute_dca_metrics(curve, [("2022-01-03", -100_000.0)])
    assert m["mdd_pct"] == pytest.approx(-25.0, abs=0.01)


def test_mdd_prevents_cash_injection_masking():
    """
    關鍵防呆驗算：避免「每週新增投入本金掩蓋下跌」！
    第1天：資產 100,000 (本金 100,000)
    第2天：盤中實際虧損 -20% (原本 100,000 跌成 80,000)，但同日追加投入 25,000，使帳面總資產變成 105,000 (> 100,000)。
    若用未調整總資產計算會誤判 MDD = 0%；經現金流調整後 (denom = 100,000 + 25,000 = 125,000 -> 100,000/125,000 - 1 = -20%)，
    正確 MDD 必須為 -20.00%！
    """
    curve = [
        {"date": "2022-01-03", "equity": 100_000.0, "contributed": 100_000.0, "roi_pct": 0.0},
        {"date": "2022-01-10", "equity": 100_000.0, "contributed": 125_000.0, "roi_pct": -20.0},
    ]
    cfs = [("2022-01-03", -100_000.0), ("2022-01-10", -25_000.0)]
    m = compute_dca_metrics(curve, cfs)
    assert m["mdd_pct"] == pytest.approx(-20.0, abs=0.01)


def test_mdd_flat_curve():
    curve = [
        {"date": "2022-01-03", "equity": 100_000.0, "contributed": 100_000.0, "roi_pct": 0.0},
        {"date": "2022-01-10", "equity": 105_000.0, "contributed": 105_000.0, "roi_pct": 0.0},
    ]
    m = compute_dca_metrics(curve, [("2022-01-03", -100_000.0), ("2022-01-10", -5_000.0)])
    assert m["mdd_pct"] == 0.0
