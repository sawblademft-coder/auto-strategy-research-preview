"""
統一資金流績效指標與時間區間切分模組
- 累積總報酬率 (ROI on Cost %) = (期末總資產 - 總投入本金) / 總投入本金 * 100
- 年化報酬率 (XIRR %)
- 最大回撤 (MDD %，以每日淨資產相對於歷史峰值之相對回撤計算，扣除當日新投入本金跳升干擾)
"""
from datetime import datetime
from typing import Any, Dict, List, Tuple


def calc_xirr(cashflows: List[Tuple[str, float]]) -> float:
    if len(cashflows) < 2:
        return 0.0
    d0 = datetime.strptime(cashflows[0][0], "%Y-%m-%d")
    cfs = [((datetime.strptime(dt, "%Y-%m-%d") - d0).days / 365.25, amt) for dt, amt in cashflows]
    if cfs[-1][0] <= 0:
        return 0.0

    def _npv(rate: float) -> float:
        total = 0.0
        for t, amt in cfs:
            base = 1.0 + rate
            if base <= 0:
                return 1e18
            total += amt / (base ** t)
        return total

    lo, hi = -0.95, 5.0
    if _npv(lo) * _npv(hi) > 0:
        return 0.0
    for _ in range(70):
        mid = (lo + hi) / 2.0
        if _npv(mid) > 0:
            lo = mid
        else:
            hi = mid
    return round(((lo + hi) / 2.0) * 100.0, 2)


def compute_dca_metrics(
    curve: List[Dict[str, Any]],
    cashflows: List[Tuple[str, float]],
    total_dividends: float = 0.0,
) -> Dict[str, Any]:
    """
    curve: [{"date": str, "equity": float, "contributed": float, "roi_pct": float}, ...]
    cashflows: [(date, -amount), ...] (最後一筆結束資產由本函式補上)
    """
    if not curve:
        return {
            "total_contributed": 0.0,
            "final_equity": 0.0,
            "net_profit": 0.0,
            "roi_on_cost_pct": 0.0,
            "xirr_pct": 0.0,
            "mdd_pct": 0.0,
            "total_dividends": 0.0,
        }

    final_eq = float(curve[-1]["equity"])
    total_contrib = float(curve[-1]["contributed"])
    net_profit = final_eq - total_contrib
    roi_pct = (net_profit / total_contrib * 100.0) if total_contrib > 0 else 0.0

    # Time-weighted / Modified Dietz style MDD using daily return adjusted for cash injection
    # 避免每週新投入 5,000 掩蓋真實回撤：以單位淨值 (NAV) 追蹤真實報酬回撤
    nav = 1.0
    peak_nav = 1.0
    mdd = 0.0
    for i in range(1, len(curve)):
        prev_eq = curve[i - 1]["equity"]
        prev_c = curve[i - 1]["contributed"]
        cur_eq = curve[i]["equity"]
        cur_c = curve[i]["contributed"]
        inj = cur_c - prev_c
        denom = prev_eq + inj
        if denom > 0:
            daily_ret = (cur_eq - denom) / denom
            nav *= (1.0 + daily_ret)
        if nav > peak_nav:
            peak_nav = nav
        dd = (nav - peak_nav) / peak_nav * 100.0 if peak_nav > 0 else 0.0
        if dd < mdd:
            mdd = dd

    full_cfs = list(cashflows) + [(curve[-1]["date"], final_eq)]
    xirr = calc_xirr(full_cfs)

    return {
        "total_contributed": round(total_contrib, 0),
        "final_equity": round(final_eq, 0),
        "net_profit": round(net_profit, 0),
        "roi_on_cost_pct": round(roi_pct, 2),
        "xirr_pct": xirr,
        "mdd_pct": round(mdd, 2),
        "total_dividends": round(total_dividends, 0),
    }


def add_months(dt_str: str, months: int) -> str:
    d = datetime.strptime(dt_str, "%Y-%m-%d")
    y = d.year + (d.month - 1 + months) // 12
    m = (d.month - 1 + months) % 12 + 1
    # 處理月底日期
    import calendar
    last_day = calendar.monthrange(y, m)[1]
    day = min(d.day, last_day)
    return f"{y:04d}-{m:02d}-{day:02d}"


def build_rolling_windows(all_dates: List[str], step_months: int) -> List[Dict[str, Any]]:
    """從 5 年起點開始，每 step_months (6 或 3) 重開一輪"""
    if not all_dates:
        return []
    start_dt = all_dates[0]
    end_dt = all_dates[-1]
    windows = []
    cur_start = start_dt
    idx = 1
    while cur_start < end_dt:
        cur_end = add_months(cur_start, step_months)
        sub_dates = [d for d in all_dates if cur_start <= d < cur_end]
        if len(sub_dates) >= 15:  # 至少 15 個交易日才構成有效一輪
            windows.append({
                "round_id": f"R{idx:02d}",
                "label": f"第{idx}輪 ({sub_dates[0]} ~ {sub_dates[-1]})",
                "start": sub_dates[0],
                "end": sub_dates[-1],
                "dates": sub_dates,
            })
            idx += 1
        if cur_end >= end_dt:
            break
        cur_start = cur_end
    return windows


def get_week_first_set(dates: List[str]) -> set:
    """回傳每個 ISO 週第一個交易日的集合"""
    seen_weeks = set()
    first_days = set()
    for d in dates:
        dt = datetime.strptime(d, "%Y-%m-%d")
        yw = dt.isocalendar()[:2]
        if yw not in seen_weeks:
            seen_weeks.add(yw)
            first_days.add(d)
    return first_days
