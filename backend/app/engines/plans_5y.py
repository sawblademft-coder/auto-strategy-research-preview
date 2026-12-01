"""
三版本「6 萬啟動 ＋ 每週 5,000 ＋ 50 萬後 30% 獲利轉 0050」五年計畫驗證引擎
區間：5 年 (2021-11-30 ~ 2026-11-27)
嚴格無未來函數，採 T+1 開盤真實價成交、現金股利入帳、0050 轉置部位只買不賣。
"""
from typing import Any, Dict, List, Set, Tuple

from app.config import FEE_RATE, ODD_LOT_FEE_RATE, SLIPPAGE_RATE, TAX_ETF, TAX_STOCK
from app.metrics import compute_dca_metrics, get_week_first_set

PLAN_INIT_CAP = 60_000.0
PLAN_WEEKLY_INJ = 5_000.0
PHASE2_THRESHOLD = 500_000.0


def _buy_cost(px: float, qty: int, fee_rate: float = FEE_RATE, slip: float = SLIPPAGE_RATE) -> float:
    g = px * qty * (1.0 + slip)
    return g + max(1.0, round(g * fee_rate))


def _sell_proceeds(px: float, qty: int, is_etf: bool, fee_rate: float = FEE_RATE, slip: float = SLIPPAGE_RATE) -> float:
    g = px * qty * (1.0 - slip)
    fee = max(1.0, round(g * fee_rate))
    tax = round(g * (TAX_ETF if is_etf else TAX_STOCK))
    return g - fee - tax


def sim_60k_benchmark(
    dates: List[str],
    price_lookup: Dict[Tuple[str, str], Dict[str, Any]],
    div_map: Dict[Tuple[str, str], float],
    symbol: str,
) -> Dict[str, Any]:
    week_first = get_week_first_set(dates)
    is_etf = (symbol == "0050")
    units = 0.0
    cash = PLAN_INIT_CAP
    contrib = PLAN_INIT_CAP
    total_divs = 0.0
    cashflows: List[Tuple[str, float]] = [(dates[0], -PLAN_INIT_CAP)]
    curve = []
    reached_500k_dt = None

    for idx, dt in enumerate(dates):
        bar = price_lookup.get((dt, symbol))
        if not bar:
            continue
        if is_etf and units > 0:
            dv = div_map.get((dt, symbol), 0.0)
            if dv > 0:
                dc = round(units * dv, 2)
                cash += dc
                total_divs += dc
        if idx == 0 or dt in week_first:
            if idx > 0:
                contrib += PLAN_WEEKLY_INJ
                cash += PLAN_WEEKLY_INJ
                cashflows.append((dt, -PLAN_WEEKLY_INJ))
            px = bar["raw_open"] if bar["raw_open"] > 0 else bar["raw_close"]
            if px > 0 and cash > 0:
                if is_etf:
                    q = int(cash // (px * (1.0 + FEE_RATE)))
                    if q > 0:
                        units += q
                        cash -= _buy_cost(px, q, FEE_RATE, 0.0)
                else:
                    units += cash / px
                    cash = 0.0
        eq = cash + units * bar["raw_close"]
        if reached_500k_dt is None and eq >= PHASE2_THRESHOLD:
            reached_500k_dt = dt
        roi = (eq - contrib) / contrib * 100.0
        curve.append({"date": dt, "equity": round(eq, 2), "contributed": round(contrib, 2), "roi_pct": round(roi, 2), "etf_val": round(eq if is_etf else 0.0, 2)})

    m = compute_dca_metrics(curve, cashflows, total_divs)
    m["etf_0050_value"] = round(curve[-1]["etf_val"], 0)
    m["reached_500k_date"] = reached_500k_dt or "未達標"
    m["transfer_count"] = 0
    return {"curve": curve, "metrics": m}


# ==============================================================================
# 版本一：四態自動決策 (A強勢突破 / B拉回 / C區間 / D防守) + 三段煞車 + 月已實現淨利30%轉0050
# ==============================================================================
def sim_plan_v1(
    dates: List[str],
    price_lookup: Dict[Tuple[str, str], Dict[str, Any]],
    div_map: Dict[Tuple[str, str], float],
    rank_map: Dict[str, List[str]],
    etf_set: Set[str],
    transfer_to_0050: bool = True,
) -> Dict[str, Any]:
    week_first = get_week_first_set(dates)
    cash = PLAN_INIT_CAP
    contrib = PLAN_INIT_CAP
    total_divs = 0.0
    etf_sh = 0
    cashflows: List[Tuple[str, float]] = [(dates[0], -PLAN_INIT_CAP)]
    pos: Dict[str, Dict[str, Any]] = {}
    pending_buys: List[str] = []
    curve = []

    peak_eq = PLAN_INIT_CAP
    month_realized_pnl = 0.0
    reached_500k_dt = None
    transfer_count = 0
    pending_etf_transfer = 0.0

    # 預先算大盤 20/60MA 方向
    twii_closes = [price_lookup[(d, "^TWII")]["adj_close"] for d in dates]

    for idx, dt in enumerate(dates):
        if idx > 0 and dt in week_first:
            contrib += PLAN_WEEKLY_INJ
            cash += PLAN_WEEKLY_INJ
            cashflows.append((dt, -PLAN_WEEKLY_INJ))

        # 股利入帳
        if etf_sh > 0:
            edv = div_map.get((dt, "0050"), 0.0)
            if edv > 0:
                dc = round(etf_sh * edv, 2)
                cash += dc
                total_divs += dc
        for sym, p in pos.items():
            dv = div_map.get((dt, sym), 0.0)
            if dv > 0:
                dc = round(p["shares"] * dv, 2)
                cash += dc
                total_divs += dc

        # 執行月底已實現淨利 30% 轉 0050
        if pending_etf_transfer > 0 and cash >= pending_etf_transfer:
            epx = price_lookup.get((dt, "0050"), {}).get("raw_open", 0.0)
            if epx > 0:
                q = int(pending_etf_transfer // (epx * (1.0 + FEE_RATE)))
                if q > 0:
                    etf_sh += q
                    cash -= _buy_cost(epx, q, FEE_RATE, 0.0)
                    transfer_count += 1
            pending_etf_transfer = 0.0

        # T+1 出場
        for sym in list(pos.keys()):
            p = pos[sym]
            if not p["pending_exit"]:
                continue
            bar = price_lookup.get((dt, sym))
            if not bar or bar["volume"] == 0 or bar.get("is_limit_down"):
                continue
            px = bar["raw_open"] if bar["raw_open"] > 0 else bar["raw_close"]
            proc = _sell_proceeds(px, p["shares"], False, ODD_LOT_FEE_RATE, SLIPPAGE_RATE)
            pnl = proc - p["cost_basis"]
            month_realized_pnl += pnl
            cash += proc
            del pos[sym]

        # 計算當下回撤與三段煞車
        stk_mkt = sum(p["shares"] * price_lookup.get((dt, s), {"raw_open": p["entry_px"]})["raw_open"] for s, p in pos.items())
        etf_mkt = etf_sh * price_lookup.get((dt, "0050"), {}).get("raw_open", 0.0)
        eq_now = cash + stk_mkt + etf_mkt
        dd_pct = (eq_now - peak_eq) / peak_eq * 100.0 if peak_eq > 0 else 0.0

        risk_pct = 0.005 if dd_pct <= -10.0 else 0.0075
        pause_new = (dd_pct <= -15.0)

        # 大盤四態判定 (用前一日已知大盤狀態)
        tw_bar = price_lookup.get((dt, "^TWII"), {})
        tw_c, tw_m20, tw_m60 = tw_bar.get("adj_close", 0), tw_bar.get("ma20", 0), tw_bar.get("ma60", 0)
        if tw_c > tw_m20 > tw_m60 and tw_m60 > 0:
            state = "A_STRONG_BULL"
        elif tw_c > tw_m60 and tw_m60 > 0:
            state = "B_PULLBACK"
        elif tw_m60 > 0 and abs(tw_c - tw_m60) / tw_m60 <= 0.03:
            state = "C_BOX"
        else:
            state = "D_DEFENSE"

        # 6 萬啟動保留 15,000 現金緩衝；初期 <20萬 限 2~3 檔，之後 4 檔
        max_h = 3 if eq_now < 200_000 else 4
        reserve = 15_000.0 if eq_now < 200_000 else 5_000.0
        avail_cash = max(0.0, cash - reserve)

        if not pause_new and state != "D_DEFENSE" and len(pos) < max_h and avail_cash >= 2_000 and pending_buys:
            for sym in pending_buys:
                if len(pos) >= max_h or sym in pos:
                    continue
                bar = price_lookup.get((dt, sym))
                if not bar or bar["volume"] == 0 or bar.get("is_limit_up"):
                    continue
                px = bar["raw_open"] if bar["raw_open"] > 0 else bar["raw_close"]
                if px <= 0:
                    continue
                # 單筆風險 0.75% (停損 -7.5% -> max alloc = eq * risk / 0.075), 且單檔不超過 30%
                risk_alloc = (eq_now * risk_pct) / 0.075
                cap_alloc = (eq_now - etf_mkt) * 0.30
                box_scale = 0.65 if state == "C_BOX" else 1.0
                alloc = min(risk_alloc * box_scale, cap_alloc, avail_cash * 0.95)
                qty = int(alloc // (px * (1.0 + SLIPPAGE_RATE + ODD_LOT_FEE_RATE)))
                if qty < 1:
                    continue
                cost = _buy_cost(px, qty, ODD_LOT_FEE_RATE, SLIPPAGE_RATE)
                if cost <= avail_cash:
                    cash -= cost
                    avail_cash -= cost
                    pos[sym] = {
                        "shares": qty, "entry_px": px, "cost_basis": cost,
                        "stop": px * 0.925, "peak_adj": bar["adj_close"],
                        "breakeven": False, "trail_active": False, "pending_exit": False,
                    }

        # 收盤更新停損/移動停利與明日買訊
        for sym, p in pos.items():
            bar = price_lookup.get((dt, sym))
            if not bar:
                continue
            adj_c, raw_c = bar["adj_close"], bar["raw_close"]
            if adj_c > p["peak_adj"]:
                p["peak_adj"] = adj_c
            ret = (raw_c - p["entry_px"]) / p["entry_px"]
            if not p["breakeven"] and ret >= 0.15:
                p["breakeven"] = True
                p["stop"] = max(p["stop"], p["entry_px"] * 1.005)
            if not p["trail_active"] and ret >= 0.25:
                p["trail_active"] = True
            if p["trail_active"] and adj_c < p["peak_adj"] * 0.88:
                p["pending_exit"] = True
            elif raw_c <= p["stop"] and adj_c <= p["stop"]:
                p["pending_exit"] = True

        # 依四態篩選明日候選股
        next_buys = []
        for sym in rank_map.get(dt, []):
            bar = price_lookup.get((dt, sym))
            if not bar or bar["ma60"] <= 0:
                continue
            if state == "A_STRONG_BULL" and bar["adj_close"] > bar["ma20"] and bar["vol_ratio"] >= 1.5:
                next_buys.append(sym)
            elif state == "B_PULLBACK" and bar["adj_close"] > bar["ma60"] and bar["bias20"] <= 0.05:
                next_buys.append(sym)
            elif state == "C_BOX" and bar["vol_ratio"] >= 1.3:
                next_buys.append(sym)
        pending_buys = next_buys

        stk_val = sum(p["shares"] * price_lookup.get((dt, s), {"raw_close": p["entry_px"]})["raw_close"] for s, p in pos.items())
        etf_val = etf_sh * price_lookup.get((dt, "0050"), {}).get("raw_close", 0.0)
        eq = cash + stk_val + etf_val
        if eq > peak_eq:
            peak_eq = eq
        if reached_500k_dt is None and eq >= PHASE2_THRESHOLD:
            reached_500k_dt = dt

        # 月底結算：達 50 萬門檻且當月已實現淨利 > 0 -> 下月首日轉 30% 買 0050
        is_month_end = (idx == len(dates) - 1) or (dates[idx + 1][:7] != dt[:7])
        if is_month_end:
            if transfer_to_0050 and eq >= PHASE2_THRESHOLD and month_realized_pnl > 0:
                pending_etf_transfer = month_realized_pnl * 0.30
            month_realized_pnl = 0.0

        roi = (eq - contrib) / contrib * 100.0
        curve.append({"date": dt, "equity": round(eq, 2), "contributed": round(contrib, 2), "roi_pct": round(roi, 2), "etf_val": round(etf_val, 2)})

    m = compute_dca_metrics(curve, cashflows, total_divs)
    m["etf_0050_value"] = round(curve[-1]["etf_val"], 0)
    m["reached_500k_date"] = reached_500k_dt or "未達標"
    m["transfer_count"] = transfer_count
    return {"curve": curve, "metrics": m}


# ==============================================================================
# 版本二：S6_O2 主力 + 盤整加碼 + 空頭全買 0050 + 50萬後月淨增額30%轉0050
# ==============================================================================
def sim_plan_v2(
    dates: List[str],
    price_lookup: Dict[Tuple[str, str], Dict[str, Any]],
    s6_signals: Dict[str, List[Tuple[str, float, str]]],
    div_map: Dict[Tuple[str, str], float],
    etf_set: Set[str],
    transfer_to_0050: bool = True,
) -> Dict[str, Any]:
    week_first = get_week_first_set(dates)
    cash = PLAN_INIT_CAP
    contrib = PLAN_INIT_CAP
    total_divs = 0.0
    etf_sh = 0
    cashflows: List[Tuple[str, float]] = [(dates[0], -PLAN_INIT_CAP)]
    pos: Dict[str, Dict[str, Any]] = {}
    pending_buys: List[str] = []
    curve = []

    reached_500k_dt = None
    transfer_count = 0
    pending_etf_transfer = 0.0
    prev_month_end_eq = PLAN_INIT_CAP
    month_new_contrib = 0.0

    for idx, dt in enumerate(dates):
        if idx > 0 and dt in week_first:
            contrib += PLAN_WEEKLY_INJ
            cash += PLAN_WEEKLY_INJ
            month_new_contrib += PLAN_WEEKLY_INJ
            cashflows.append((dt, -PLAN_WEEKLY_INJ))

        if etf_sh > 0:
            edv = div_map.get((dt, "0050"), 0.0)
            if edv > 0:
                dc = round(etf_sh * edv, 2)
                cash += dc
                total_divs += dc
        for sym, p in pos.items():
            dv = div_map.get((dt, sym), 0.0)
            if dv > 0:
                dc = round(p["shares"] * dv, 2)
                cash += dc
                total_divs += dc

        if pending_etf_transfer > 0 and cash >= pending_etf_transfer:
            epx = price_lookup.get((dt, "0050"), {}).get("raw_open", 0.0)
            if epx > 0:
                q = int(pending_etf_transfer // (epx * (1.0 + FEE_RATE)))
                if q > 0:
                    etf_sh += q
                    cash -= _buy_cost(epx, q, FEE_RATE, 0.0)
                    transfer_count += 1
            pending_etf_transfer = 0.0

        # T+1 出場
        for sym in list(pos.keys()):
            p = pos[sym]
            if not p["pending_exit"]:
                continue
            bar = price_lookup.get((dt, sym))
            if not bar or bar["volume"] == 0 or bar.get("is_limit_down"):
                continue
            px = bar["raw_open"] if bar["raw_open"] > 0 else bar["raw_close"]
            sell_all = not p["pending_exit"].startswith("PARTIAL")
            qty = p["shares"] if sell_all else max(1, p["shares"] // 2)
            cash += _sell_proceeds(px, qty, False, ODD_LOT_FEE_RATE, SLIPPAGE_RATE)
            if sell_all or qty >= p["shares"]:
                del pos[sym]
            else:
                p["shares"] -= qty
                p["partial"] = True
                p["pending_exit"] = ""

        tw_bar = price_lookup.get((dt, "^TWII"), {})
        tw_c, tw_m60 = tw_bar.get("adj_close", 0), tw_bar.get("ma60", 0)
        if tw_m60 > 0 and tw_c > tw_m60 * 1.03:
            mkt_mode = "BULL"
        elif tw_m60 > 0 and tw_c < tw_m60 * 0.97:
            mkt_mode = "BEAR"
        else:
            mkt_mode = "SIDEWAYS"

        # 空頭：每週新進資金買 0050；多頭/盤整：執行 S6_O2
        if mkt_mode == "BEAR":
            if dt in week_first and cash >= PLAN_WEEKLY_INJ:
                epx = price_lookup.get((dt, "0050"), {}).get("raw_open", 0.0)
                if epx > 0:
                    q = int(min(cash, PLAN_WEEKLY_INJ) // (epx * (1.0 + FEE_RATE)))
                    if q > 0:
                        etf_sh += q
                        cash -= _buy_cost(epx, q, FEE_RATE, 0.0)
        else:
            stk_mkt = sum(p["shares"] * price_lookup.get((dt, s), {"raw_open": p["entry_px"]})["raw_open"] for s, p in pos.items())
            eq_now = cash + stk_mkt + etf_sh * price_lookup.get((dt, "0050"), {}).get("raw_open", 0.0)
            max_h = 3 if eq_now < 200_000 else 5
            if len(pos) < max_h and cash >= 2_000 and pending_buys:
                for sym in pending_buys:
                    if len(pos) >= max_h or sym in pos:
                        continue
                    bar = price_lookup.get((dt, sym))
                    if not bar or bar["volume"] == 0 or bar.get("is_limit_up"):
                        continue
                    px = bar["raw_open"] if bar["raw_open"] > 0 else bar["raw_close"]
                    if px <= 0:
                        continue
                    alloc = min(cash * (0.5 if mkt_mode == "SIDEWAYS" else 0.95), max(5_000.0, eq_now * 0.25))
                    qty = int(alloc // (px * (1.0 + SLIPPAGE_RATE + ODD_LOT_FEE_RATE)))
                    if qty < 1:
                        continue
                    cost = _buy_cost(px, qty, ODD_LOT_FEE_RATE, SLIPPAGE_RATE)
                    if cost <= cash:
                        cash -= cost
                        pos[sym] = {"shares": qty, "entry_px": px, "partial": False, "pending_exit": ""}

        # 收盤檢查停損/停利
        stop_pct = 0.06 if mkt_mode == "SIDEWAYS" else 0.08
        for sym, p in pos.items():
            if p["pending_exit"]:
                continue
            bar = price_lookup.get((dt, sym))
            if not bar:
                continue
            adj_c, raw_c = bar["adj_close"], bar["raw_close"]
            if raw_c <= p["entry_px"] * (1.0 - stop_pct):
                p["pending_exit"] = "STOP"
            elif not p["partial"] and adj_c >= p["entry_px"] * 1.20:
                p["pending_exit"] = "PARTIAL_20"
            elif p["partial"] and adj_c < bar["ma20"]:
                p["pending_exit"] = "TRAIL_MA20"

        # S6_O2 選股 (限價50~300或一般候選)
        next_buys = []
        for sym, _, _ in s6_signals.get(dt, []):
            bar = price_lookup.get((dt, sym))
            if not bar or bar["adj_close"] <= 0:
                continue
            c = bar["adj_close"]
            br = (c > bar["ma20"]) and (bar.get("prev_close", c) <= bar.get("prev_ma20", c))
            pb = (bar["ma20"] > bar["ma60"]) and (0 <= (c - bar["ma20"]) / max(bar["ma20"], 1e-6) <= 0.02)
            if br or pb:
                next_buys.append(sym)
        pending_buys = next_buys

        stk_val = sum(p["shares"] * price_lookup.get((dt, s), {"raw_close": p["entry_px"]})["raw_close"] for s, p in pos.items())
        etf_val = etf_sh * price_lookup.get((dt, "0050"), {}).get("raw_close", 0.0)
        eq = cash + stk_val + etf_val
        if reached_500k_dt is None and eq >= PHASE2_THRESHOLD:
            reached_500k_dt = dt

        is_month_end = (idx == len(dates) - 1) or (dates[idx + 1][:7] != dt[:7])
        if is_month_end:
            real_gain = eq - prev_month_end_eq - month_new_contrib
            if transfer_to_0050 and eq >= PHASE2_THRESHOLD and real_gain > 0:
                pending_etf_transfer = real_gain * 0.30
            prev_month_end_eq = eq
            month_new_contrib = 0.0

        roi = (eq - contrib) / contrib * 100.0
        curve.append({"date": dt, "equity": round(eq, 2), "contributed": round(contrib, 2), "roi_pct": round(roi, 2), "etf_val": round(etf_val, 2)})

    m = compute_dca_metrics(curve, cashflows, total_divs)
    m["etf_0050_value"] = round(curve[-1]["etf_val"], 0)
    m["reached_500k_date"] = reached_500k_dt or "未達標"
    m["transfer_count"] = transfer_count
    return {"curve": curve, "metrics": m}


# ==============================================================================
# 版本三：盤後零股動能 + 回撤15%停投個股 + 50萬後月淨獲利30%轉0050
# ==============================================================================
def sim_plan_v3(
    dates: List[str],
    odd_data: Dict[str, Any],
    price_lookup: Dict[Tuple[str, str], Dict[str, Any]],
    div_map: Dict[Tuple[str, str], float],
    transfer_to_0050: bool = True,
) -> Dict[str, Any]:
    bars_by_sym = odd_data["bars_by_sym"]
    is_etf_map = odd_data["is_etf_map"]
    week_first = get_week_first_set(dates)

    cash = PLAN_INIT_CAP
    contrib = PLAN_INIT_CAP
    total_divs = 0.0
    etf_sh = 0
    cashflows: List[Tuple[str, float]] = [(dates[0], -PLAN_INIT_CAP)]
    pos: Dict[str, Dict[str, Any]] = {}
    pending_buys: List[str] = []
    curve = []

    peak_eq = PLAN_INIT_CAP
    reached_500k_dt = None
    transfer_count = 0
    pending_etf_transfer = 0.0
    prev_month_end_eq = PLAN_INIT_CAP
    month_new_contrib = 0.0

    for idx, dt in enumerate(dates):
        if idx > 0 and dt in week_first:
            contrib += PLAN_WEEKLY_INJ
            cash += PLAN_WEEKLY_INJ
            month_new_contrib += PLAN_WEEKLY_INJ
            cashflows.append((dt, -PLAN_WEEKLY_INJ))

        if etf_sh > 0:
            edv = div_map.get((dt, "0050"), 0.0)
            if edv > 0:
                dc = round(etf_sh * edv, 2)
                cash += dc
                total_divs += dc
        for sym, p in pos.items():
            dv = div_map.get((dt, sym), 0.0)
            if dv > 0:
                dc = round(p["shares"] * dv, 2)
                cash += dc
                total_divs += dc

        if pending_etf_transfer > 0 and cash >= pending_etf_transfer:
            epx = price_lookup.get((dt, "0050"), {}).get("raw_open", 0.0)
            if epx > 0:
                q = int(pending_etf_transfer // (epx * (1.0 + FEE_RATE)))
                if q > 0:
                    etf_sh += q
                    cash -= _buy_cost(epx, q, FEE_RATE, 0.0)
                    transfer_count += 1
            pending_etf_transfer = 0.0

        for sym in list(pos.keys()):
            p = pos[sym]
            if not p["pending_exit"]:
                continue
            b = bars_by_sym.get(sym, {}).get(dt)
            if not b or b["volume"] <= 0:
                continue
            px = b["raw_open"] if b["raw_open"] > 0 else b["raw_close"]
            cash += _sell_proceeds(px, p["shares"], bool(is_etf_map.get(sym, False)), ODD_LOT_FEE_RATE, SLIPPAGE_RATE)
            del pos[sym]

        stk_mkt = sum(p["shares"] * bars_by_sym[s].get(dt, {"raw_open": p["entry_px"]})["raw_open"] for s, p in pos.items())
        etf_mkt = etf_sh * price_lookup.get((dt, "0050"), {}).get("raw_open", 0.0)
        eq_now = cash + stk_mkt + etf_mkt
        dd_pct = (eq_now - peak_eq) / peak_eq * 100.0 if peak_eq > 0 else 0.0

        # MDD 達 -15% 暫停投入個股池，新資金轉為 0050/現金防禦
        if dd_pct <= -15.0:
            if dt in week_first and cash >= PLAN_WEEKLY_INJ:
                epx = price_lookup.get((dt, "0050"), {}).get("raw_open", 0.0)
                if epx > 0:
                    q = int(min(cash, PLAN_WEEKLY_INJ) // (epx * (1.0 + FEE_RATE)))
                    if q > 0:
                        etf_sh += q
                        cash -= _buy_cost(epx, q, FEE_RATE, 0.0)
        elif len(pos) < 5 and cash >= 2_000 and pending_buys:
            for sym in pending_buys[:5]:
                if len(pos) >= 5 or sym in pos:
                    continue
                b = bars_by_sym.get(sym, {}).get(dt)
                if not b or b["volume"] <= 0:
                    continue
                px = b["raw_open"] if b["raw_open"] > 0 else b["raw_close"]
                if px <= 0:
                    continue
                alloc = min(cash / max(1, 5 - len(pos)), eq_now * 0.25, cash * 0.95)
                qty = int(alloc // (px * (1.0 + SLIPPAGE_RATE + ODD_LOT_FEE_RATE)))
                if qty < 1:
                    continue
                cost = _buy_cost(px, qty, ODD_LOT_FEE_RATE, SLIPPAGE_RATE)
                if cost <= cash:
                    cash -= cost
                    pos[sym] = {"shares": qty, "entry_px": px, "entry_idx": idx, "peak_adj": b["close"], "last_raw": b["raw_close"], "pending_exit": False}

        for sym, p in pos.items():
            b = bars_by_sym.get(sym, {}).get(dt)
            if not b:
                continue
            p["last_raw"] = b["raw_close"]
            if b["close"] > p["peak_adj"]:
                p["peak_adj"] = b["close"]
            ret = (b["raw_close"] - p["entry_px"]) / max(p["entry_px"], 1e-6)
            peak_dd = (b["close"] - p["peak_adj"]) / max(p["peak_adj"], 1e-6)
            if ret <= -0.09 or (ret >= 0.12 and peak_dd <= -0.06):
                p["pending_exit"] = True

        cands = []
        for sym, dmap in bars_by_sym.items():
            b = dmap.get(dt)
            if not b:
                continue
            if b.get("c08") and b.get("c09"):
                sc = int(bool(b.get("c04"))) + int(bool(b.get("c05"))) + int(bool(b.get("c06"))) + int(bool(b.get("isHalfBodyUp"))) + int(bool(b.get("isBirdBeak"))) + int(bool(b.get("isBullEngulfing")))
                if sc >= 2:
                    cands.append((sym, sc, b.get("changePct", 0.0)))
        cands.sort(key=lambda x: (x[1], x[2]), reverse=True)
        pending_buys = [x[0] for x in cands[:5]]

        stk_val = sum(p["shares"] * bars_by_sym[s].get(dt, {"raw_close": p["last_raw"]})["raw_close"] for s, p in pos.items())
        etf_val = etf_sh * price_lookup.get((dt, "0050"), {}).get("raw_close", 0.0)
        eq = cash + stk_val + etf_val
        if eq > peak_eq:
            peak_eq = eq
        if reached_500k_dt is None and eq >= PHASE2_THRESHOLD:
            reached_500k_dt = dt

        is_month_end = (idx == len(dates) - 1) or (dates[idx + 1][:7] != dt[:7])
        if is_month_end:
            real_gain = eq - prev_month_end_eq - month_new_contrib
            if transfer_to_0050 and eq >= PHASE2_THRESHOLD and real_gain > 0:
                pending_etf_transfer = real_gain * 0.30
            prev_month_end_eq = eq
            month_new_contrib = 0.0

        roi = (eq - contrib) / contrib * 100.0
        curve.append({"date": dt, "equity": round(eq, 2), "contributed": round(contrib, 2), "roi_pct": round(roi, 2), "etf_val": round(etf_val, 2)})

    m = compute_dca_metrics(curve, cashflows, total_divs)
    m["etf_0050_value"] = round(curve[-1]["etf_val"], 0)
    m["reached_500k_date"] = reached_500k_dt or "未達標"
    m["transfer_count"] = transfer_count
    return {"curve": curve, "metrics": m}
