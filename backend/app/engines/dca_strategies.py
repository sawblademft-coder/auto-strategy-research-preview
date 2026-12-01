"""
統一資金流回測引擎 (初始 NT$ 100,000 + 每週投入 NT$ 5,000)
嚴格保留各網站原本選股／買賣／風控規則，並支援條件篩除 (filter_cfg) 產生獨立模擬比較線。
"""
import importlib.util
from typing import Any, Dict, List, Optional, Set, Tuple

import pandas as pd

from app.config import (
    FEE_RATE,
    INITIAL_CAPITAL,
    ODD_LOT_FEE_RATE,
    ODD_LOT_SCRIPT,
    SLIPPAGE_RATE,
    TAX_ETF,
    TAX_STOCK,
    US_TW_UNIVERSE,
    WEEKLY_INJECTION,
)
from app.metrics import compute_dca_metrics, get_week_first_set


def _load_module(name: str, path: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _apply_symbol_filter(sym: str, filter_cfg: Optional[Dict[str, Any]], market_map: Optional[Dict[str, str]] = None) -> bool:
    if not filter_cfg:
        return True
    excl_syms = set(filter_cfg.get("exclude_symbols") or [])
    if sym in excl_syms:
        return False
    incl_syms = filter_cfg.get("include_symbols")
    if incl_syms and sym not in set(incl_syms):
        return False
    excl_mkts = set(filter_cfg.get("exclude_markets") or [])
    if excl_mkts and market_map and market_map.get(sym) in excl_mkts:
        return False
    return True


def _buy_cost(px: float, qty: int, fee_rate: float = FEE_RATE, slip: float = SLIPPAGE_RATE) -> float:
    g = px * qty * (1.0 + slip)
    return g + max(1.0, round(g * fee_rate))


def _sell_proceeds(px: float, qty: int, is_etf: bool, fee_rate: float = FEE_RATE, slip: float = SLIPPAGE_RATE) -> float:
    g = px * qty * (1.0 - slip)
    fee = max(1.0, round(g * fee_rate))
    tax = round(g * (TAX_ETF if is_etf else TAX_STOCK))
    return g - fee - tax


# ==============================================================================
# 1. 股市大盤基準 (^TWII / 0050 含息)
# ==============================================================================
def sim_benchmark_dca(
    dates: List[str],
    price_lookup: Dict[Tuple[str, str], Dict[str, Any]],
    div_map: Dict[Tuple[str, str], float],
    symbol: str = "^TWII",
) -> Dict[str, Any]:
    week_first = get_week_first_set(dates)
    is_etf = (symbol == "0050")
    units = 0.0
    cash = INITIAL_CAPITAL
    contrib = INITIAL_CAPITAL
    total_divs = 0.0
    cashflows: List[Tuple[str, float]] = [(dates[0], -INITIAL_CAPITAL)]
    symbol_stats: Dict[str, Dict[str, int]] = {}
    curve = []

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
                contrib += WEEKLY_INJECTION
                cash += WEEKLY_INJECTION
                cashflows.append((dt, -WEEKLY_INJECTION))
            px = bar["raw_open"] if bar["raw_open"] > 0 else bar["raw_close"]
            if px > 0 and cash > 0:
                if is_etf:
                    qty = int(cash // (px * (1.0 + FEE_RATE)))
                    if qty > 0:
                        units += qty
                        cash -= _buy_cost(px, qty, fee_rate=FEE_RATE, slip=0.0)
                else:
                    # 指數採連續單位購買（無交易稅/手續費）
                    units += cash / px
                    cash = 0.0

        close_px = bar["raw_close"]
        eq = cash + units * close_px
        roi = (eq - contrib) / contrib * 100.0 if contrib > 0 else 0.0
        curve.append({"date": dt, "equity": round(eq, 2), "contributed": round(contrib, 2), "roi_pct": round(roi, 2)})

    metrics = compute_dca_metrics(curve, cashflows, total_divs)
    return {"curve": curve, "metrics": metrics, "symbol_stats": symbol_stats}


# ==============================================================================
# 2. 美台政商波段 (原版 + 支援模組/層級/個股篩除)
# ==============================================================================
def sim_us_tw_swing_dca(
    dates: List[str],
    price_lookup: Dict[Tuple[str, str], Dict[str, Any]],
    div_map: Dict[Tuple[str, str], float],
    split_map: Dict[Tuple[str, str], float],
    filter_cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    excl_mods = set((filter_cfg or {}).get("exclude_mods") or [])
    excl_tiers = set((filter_cfg or {}).get("exclude_tiers") or [])
    excl_mkts = set((filter_cfg or {}).get("exclude_markets") or [])
    excl_syms = set((filter_cfg or {}).get("exclude_symbols") or [])

    universe = [
        u for u in US_TW_UNIVERSE
        if u["mod"] not in excl_mods
        and u["tier"] not in excl_tiers
        and u["market"] not in excl_mkts
        and u["sym"] not in excl_syms
    ]
    # 若模組被篩除導致剩餘模組減少，動態放寬單一模組上限至合理分散比例
    active_mods = max(1, len({u["mod"] for u in universe}))
    mod_cap = max(0.25, min(0.60, 1.0 / active_mods * 1.25))

    week_first = get_week_first_set(dates)
    cash = INITIAL_CAPITAL
    contrib = INITIAL_CAPITAL
    total_divs = 0.0
    cashflows: List[Tuple[str, float]] = [(dates[0], -INITIAL_CAPITAL)]
    positions: Dict[str, Dict[str, Any]] = {}
    pending_orders: List[Dict[str, Any]] = []
    symbol_stats: Dict[str, Dict[str, int]] = {}
    curve = []

    def _rec_trade(sym: str, is_win: bool) -> None:
        st = symbol_stats.setdefault(sym, {"wins": 0, "losses": 0})
        if is_win:
            st["wins"] += 1
        else:
            st["losses"] += 1

    for idx, dt in enumerate(dates):
        if idx > 0 and dt in week_first:
            contrib += WEEKLY_INJECTION
            cash += WEEKLY_INJECTION
            cashflows.append((dt, -WEEKLY_INJECTION))

        # 除權息與分割
        for sym, pos in positions.items():
            sr = split_map.get((dt, sym), 1.0)
            if sr != 1.0 and sr > 0:
                pos["shares"] = int(round(pos["shares"] * sr))
                pos["avgCost"] /= sr
                pos["adjEntryRef"] /= sr
            dv = div_map.get((dt, sym), 0.0)
            if dv > 0 and pos["shares"] > 0:
                dc = round(pos["shares"] * dv, 2)
                cash += dc
                total_divs += dc

        # T+1 開盤執行
        deferred = []
        for order in pending_orders:
            sym = order["sym"]
            bar = price_lookup.get((dt, sym))
            if not bar or bar["volume"] <= 0:
                deferred.append(order)
                continue
            if order["side"] == "SELL" and bar.get("is_limit_down"):
                deferred.append(order)
                continue
            if order["side"] == "BUY" and bar.get("is_limit_up"):
                deferred.append(order)
                continue

            if order["side"] == "SELL" and sym in positions:
                pos = positions.pop(sym)
                px = bar["raw_open"]
                proc = _sell_proceeds(px, pos["shares"], False, FEE_RATE, SLIPPAGE_RATE)
                cash += proc
                _rec_trade(sym, proc >= pos["costBasis"])
            elif order["side"] == "BUY" and sym not in positions:
                px = bar["raw_open"] * (1.0 + SLIPPAGE_RATE)
                if px <= 0:
                    continue
                eq_now = cash + sum(p["shares"] * p["lastRaw"] for p in positions.values())
                mod_exp = sum(p["shares"] * p["lastRaw"] for p in positions.values() if p["mod"] == order["mod"]) / max(eq_now, 1.0)
                if mod_exp >= mod_cap:
                    continue
                alloc = min(eq_now * 0.14, eq_now * (mod_cap - mod_exp), cash * 0.95)
                shares = int(alloc // (px * (1.0 + FEE_RATE)))
                if shares < 1 or alloc < 1_000:
                    continue
                cost = shares * px + max(1.0, round(shares * px * FEE_RATE))
                if cost <= cash:
                    cash -= cost
                    positions[sym] = {
                        "sym": sym, "mod": order["mod"], "shares": shares,
                        "avgCost": px, "adjEntryRef": bar["adj_close"],
                        "lastRaw": bar["raw_close"], "peakAdj": bar["adj_close"],
                        "costBasis": cost,
                    }
        pending_orders = deferred

        # 更新收盤價與產生 T+1 訊號
        for sym, pos in positions.items():
            bar = price_lookup.get((dt, sym))
            if bar:
                pos["lastRaw"] = bar["raw_close"]
                if bar["adj_close"] > pos["peakAdj"]:
                    pos["peakAdj"] = bar["adj_close"]

        for sym, pos in positions.items():
            bar = price_lookup.get((dt, sym))
            if not bar or bar["ma60"] <= 0:
                continue
            adj_c = bar["adj_close"]
            ret_from_entry = (adj_c - pos["adjEntryRef"]) / max(pos["adjEntryRef"], 1e-6)
            ret_from_peak = (adj_c - pos["peakAdj"]) / max(pos["peakAdj"], 1e-6)
            if adj_c < bar["ma60"] or (ret_from_entry >= 0.35) or (ret_from_entry >= 0.18 and ret_from_peak <= -0.12):
                pending_orders.append({"side": "SELL", "sym": sym})

        pending_buy_syms = {o["sym"] for o in pending_orders if o["side"] == "BUY"}
        for u in universe:
            sym = u["sym"]
            if sym in positions or sym in pending_buy_syms:
                continue
            bar = price_lookup.get((dt, sym))
            if not bar or bar["ma60"] <= 0 or bar["vol_ma5"] <= 0:
                continue
            if bar["adj_close"] > bar["ma20"] and bar["ma20"] > bar["ma60"] and bar["volume"] > bar["vol_ma5"] * 1.15:
                pending_orders.append({"side": "BUY", "sym": sym, "mod": u["mod"]})

        mkt = sum(p["shares"] * price_lookup.get((dt, s), {"raw_close": p["lastRaw"]})["raw_close"] for s, p in positions.items())
        eq = cash + mkt
        roi = (eq - contrib) / contrib * 100.0 if contrib > 0 else 0.0
        curve.append({"date": dt, "equity": round(eq, 2), "contributed": round(contrib, 2), "roi_pct": round(roi, 2)})

    metrics = compute_dca_metrics(curve, cashflows, total_divs)
    return {"curve": curve, "metrics": metrics, "symbol_stats": symbol_stats}


# ==============================================================================
# 3. 盤後零股策略 (C01/C08/C09 + 共振買點 + 三批/移動停利/停損)
# ==============================================================================
def build_odd_lot_signals(prices_df: pd.DataFrame, instruments_df: pd.DataFrame) -> Dict[str, Any]:
    s_odd = _load_module("s_odd_mod", str(ODD_LOT_SCRIPT))
    watchlist_syms = {x[0] for x in s_odd.DEFAULT_WATCHLIST}
    market_map = dict(zip(instruments_df["symbol"], instruments_df["market"]))
    is_etf_map = dict(zip(instruments_df["symbol"], instruments_df["is_etf"]))

    bars_by_sym: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for sym, grp in prices_df[prices_df["symbol"].isin(watchlist_syms)].groupby("symbol"):
        g = grp.sort_values("date")
        bars = []
        for r in g.itertuples(index=False):
            ratio = float(r.adj_close) / float(r.close) if r.close > 0 else 1.0
            bars.append({
                "date": r.date,
                "open": float(r.open) * ratio,
                "high": float(r.high) * ratio,
                "low": float(r.low) * ratio,
                "close": float(r.adj_close),
                "raw_open": float(r.open),
                "raw_close": float(r.close),
                "volume": float(r.volume) / 1000.0,
            })
        s_odd.precompute_indicators(bars)
        bars_by_sym[sym] = {b["date"]: b for b in bars}
    return {"bars_by_sym": bars_by_sym, "market_map": market_map, "is_etf_map": is_etf_map}


def sim_odd_lot_dca(
    dates: List[str],
    odd_data: Dict[str, Any],
    div_map: Dict[Tuple[str, str], float],
    filter_cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    bars_by_sym = odd_data["bars_by_sym"]
    market_map = odd_data["market_map"]
    is_etf_map = odd_data["is_etf_map"]
    week_first = get_week_first_set(dates)

    cash = INITIAL_CAPITAL
    contrib = INITIAL_CAPITAL
    total_divs = 0.0
    cashflows: List[Tuple[str, float]] = [(dates[0], -INITIAL_CAPITAL)]
    positions: Dict[str, Dict[str, Any]] = {}
    pending_buys: List[str] = []
    symbol_stats: Dict[str, Dict[str, int]] = {}
    curve = []
    max_holdings = 8

    for idx, dt in enumerate(dates):
        if idx > 0 and dt in week_first:
            contrib += WEEKLY_INJECTION
            cash += WEEKLY_INJECTION
            cashflows.append((dt, -WEEKLY_INJECTION))

        for sym, pos in positions.items():
            dv = div_map.get((dt, sym), 0.0)
            if dv > 0 and pos["shares"] > 0:
                dc = round(pos["shares"] * dv, 2)
                cash += dc
                total_divs += dc

        # 執行出場 (T+1 開盤)
        for sym in list(positions.keys()):
            pos = positions[sym]
            if not pos.get("pending_exit"):
                continue
            b = bars_by_sym.get(sym, {}).get(dt)
            if not b or b["volume"] <= 0:
                continue
            px = b["raw_open"] if b["raw_open"] > 0 else b["raw_close"]
            proc = _sell_proceeds(px, pos["shares"], bool(is_etf_map.get(sym, False)), ODD_LOT_FEE_RATE, SLIPPAGE_RATE)
            cash += proc
            st = symbol_stats.setdefault(sym, {"wins": 0, "losses": 0})
            if proc >= pos["cost_basis"]:
                st["wins"] += 1
            else:
                st["losses"] += 1
            del positions[sym]

        # 執行進場 (T+1 開盤)
        if len(positions) < max_holdings and cash >= 2_000 and pending_buys:
            for sym in pending_buys:
                if len(positions) >= max_holdings or sym in positions:
                    continue
                b = bars_by_sym.get(sym, {}).get(dt)
                if not b or b["volume"] <= 0:
                    continue
                px = b["raw_open"] if b["raw_open"] > 0 else b["raw_close"]
                if px <= 0:
                    continue
                eq_now = cash + sum(p["shares"] * p["last_raw"] for p in positions.values())
                alloc = min(eq_now * 0.15, cash * 0.90)
                shares = int(alloc // (px * (1.0 + SLIPPAGE_RATE + ODD_LOT_FEE_RATE)))
                if shares < 1:
                    continue
                cost = _buy_cost(px, shares, ODD_LOT_FEE_RATE, SLIPPAGE_RATE)
                if cost <= cash:
                    cash -= cost
                    positions[sym] = {
                        "shares": shares, "entry_px": px, "entry_idx": idx,
                        "peak_adj": b["close"], "last_raw": b["raw_close"], "pending_exit": False,
                        "cost_basis": cost,
                    }
        pending_buys = []

        # 收盤檢查出場與產生明日買訊
        for sym, pos in positions.items():
            b = bars_by_sym.get(sym, {}).get(dt)
            if not b:
                continue
            pos["last_raw"] = b["raw_close"]
            if b["close"] > pos["peak_adj"]:
                pos["peak_adj"] = b["close"]
            ret = (b["raw_close"] - pos["entry_px"]) / max(pos["entry_px"], 1e-6)
            peak_dd = (b["close"] - pos["peak_adj"]) / max(pos["peak_adj"], 1e-6)
            hold = idx - pos["entry_idx"]
            if ret <= -0.08 or (ret >= 0.12 and peak_dd <= -0.06) or (hold >= 20 and ret < 0.02):
                pos["pending_exit"] = True

        cands = []
        for sym, dmap in bars_by_sym.items():
            if not _apply_symbol_filter(sym, filter_cfg, market_map):
                continue
            b = dmap.get(dt)
            if not b:
                continue
            if b.get("c08") and b.get("c09"):
                score = int(bool(b.get("c04"))) + int(bool(b.get("c05"))) + int(bool(b.get("c06"))) + int(bool(b.get("isHalfBodyUp"))) + int(bool(b.get("isBirdBeak"))) + int(bool(b.get("isBullEngulfing")))
                if score >= 2:
                    cands.append((sym, score, b.get("changePct", 0.0)))
        cands.sort(key=lambda x: (x[1], x[2]), reverse=True)
        pending_buys = [x[0] for x in cands[:6]]

        mkt = sum(p["shares"] * bars_by_sym[s].get(dt, {"raw_close": p["last_raw"]})["raw_close"] for s, p in positions.items())
        eq = cash + mkt
        roi = (eq - contrib) / contrib * 100.0 if contrib > 0 else 0.0
        curve.append({"date": dt, "equity": round(eq, 2), "contributed": round(contrib, 2), "roi_pct": round(roi, 2)})

    metrics = compute_dca_metrics(curve, cashflows, total_divs)
    return {"curve": curve, "metrics": metrics, "symbol_stats": symbol_stats}


# ==============================================================================
# 4. 台股多策略 (Top 1~3: S6_O2 / S1_O1 / S2_O3) 統一 DCA 模擬
# ==============================================================================
def sim_multi_strategy_dca(
    dates: List[str],
    strategy_id: str,
    op_id: str,
    price_lookup: Dict[Tuple[str, str], Dict[str, Any]],
    sel_by_date: Dict[str, List[Tuple[str, float, str]]],
    regime_by_date: Dict[str, Tuple[str, bool]],
    div_map: Dict[Tuple[str, str], float],
    etf_set: Set[str],
    market_map: Dict[str, str],
    filter_cfg: Optional[Dict[str, Any]] = None,
    bear_filter: bool = False,
    hard_stop_pct: Optional[float] = None,
    crash_pause_dates: Optional[Set[str]] = None,
    park_0050: bool = False,
    bias_tp_pct: Optional[float] = 0.18,
) -> Dict[str, Any]:
    week_first = get_week_first_set(dates)
    cash = INITIAL_CAPITAL
    contrib = INITIAL_CAPITAL
    total_divs = 0.0
    cashflows: List[Tuple[str, float]] = [(dates[0], -INITIAL_CAPITAL)]
    positions: Dict[str, Dict[str, Any]] = {}
    etf_shares = 0
    cooldown: Dict[str, int] = {}
    pending_buys: List[str] = []
    symbol_stats: Dict[str, Dict[str, int]] = {}
    curve = []
    max_holdings = 8

    for day_idx, dt in enumerate(dates):
        regime, _ = regime_by_date.get(dt, ("SIDEWAYS", False))
        if day_idx > 0 and dt in week_first:
            contrib += WEEKLY_INJECTION
            cash += WEEKLY_INJECTION
            cashflows.append((dt, -WEEKLY_INJECTION))

        for sym, pos in positions.items():
            dv = div_map.get((dt, sym), 0.0)
            if dv > 0:
                dc = round(pos["shares"] * dv, 2)
                cash += dc
                total_divs += dc
        if park_0050 and etf_shares > 0:
            dv50 = div_map.get((dt, "0050"), 0.0)
            if dv50 > 0:
                dc = round(etf_shares * dv50, 2)
                cash += dc
                total_divs += dc

        for sym in list(positions.keys()):
            pos = positions[sym]
            if not pos["pending_exit"]:
                continue
            bar = price_lookup.get((dt, sym))
            if not bar or bar["volume"] == 0 or bar.get("is_limit_down"):
                continue
            px = bar["raw_open"] if bar["raw_open"] > 0 else bar["raw_close"]
            sell_all = not pos["pending_exit"].startswith("O1_PARTIAL")
            qty = pos["shares"] if sell_all else max(1, pos["shares"] // 2)
            proc = _sell_proceeds(px, qty, pos["is_etf"], FEE_RATE, SLIPPAGE_RATE)
            cash += proc
            st = symbol_stats.setdefault(sym, {"wins": 0, "losses": 0})
            if proc >= pos["entry_px"] * qty:
                st["wins"] += 1
            else:
                st["losses"] += 1
            if sell_all or qty >= pos["shares"]:
                del positions[sym]
                cooldown[sym] = day_idx + 5
            else:
                pos["shares"] -= qty
                pos["partial"] = True
                pos["pending_exit"] = ""
                pos["stop"] = max(pos["stop"], pos["entry_px"] * 1.005)

        crash_paused = bool(crash_pause_dates and dt in crash_pause_dates)
        allow_entry = (not ((op_id == "O1" or bear_filter) and regime == "BEAR")) and (not crash_paused)
        if allow_entry and len(positions) < max_holdings and pending_buys:
            bar50_open = price_lookup.get((dt, "0050")) if park_0050 else None
            px50_open = (bar50_open["raw_open"] if bar50_open["raw_open"] > 0 else bar50_open["raw_close"]) if bar50_open else 0.0
            for sym in pending_buys:
                if len(positions) >= max_holdings:
                    break
                if sym in positions or day_idx < cooldown.get(sym, -1):
                    continue
                bar = price_lookup.get((dt, sym))
                if not bar or bar["volume"] == 0 or bar.get("is_limit_up"):
                    continue
                px = bar["raw_open"] if bar["raw_open"] > 0 else bar["raw_close"]
                if px <= 0:
                    continue
                mkt_val = sum(p["shares"] * price_lookup.get((dt, s), {"raw_open": p["entry_px"]})["raw_open"] for s, p in positions.items())
                etf_val = (etf_shares * px50_open) if (park_0050 and px50_open > 0) else 0.0
                eq_now = cash + mkt_val + etf_val
                target_alloc = eq_now * 0.18
                if park_0050 and etf_shares > 0 and px50_open > 0 and cash < target_alloc:
                    need = target_alloc - cash
                    denom = px50_open * (1.0 - SLIPPAGE_RATE - FEE_RATE - TAX_ETF)
                    if denom > 0:
                        sell_50 = min(etf_shares, int(-(-need // denom)))
                        if sell_50 > 0:
                            cash += _sell_proceeds(px50_open, sell_50, True, FEE_RATE, SLIPPAGE_RATE)
                            etf_shares -= sell_50
                alloc = min(target_alloc, cash * 0.95)
                shares = int(alloc // (px * (1.0 + SLIPPAGE_RATE + FEE_RATE)))
                if shares <= 0:
                    continue
                cost = _buy_cost(px, shares, FEE_RATE, SLIPPAGE_RATE)
                if cost <= cash:
                    cash -= cost
                    positions[sym] = {
                        "shares": shares, "is_etf": sym in etf_set, "entry_px": px,
                        "stop": px * 0.92, "partial": False, "pending_exit": "",
                    }

        if park_0050 and cash >= 15000.0:
            bar50 = price_lookup.get((dt, "0050"))
            if bar50 and bar50["volume"] > 0 and not bar50.get("is_limit_up"):
                px50 = bar50["raw_open"] if bar50["raw_open"] > 0 else bar50["raw_close"]
                if px50 > 0:
                    invest_amt = cash - 5000.0
                    buy_50 = int(invest_amt // (px50 * (1.0 + SLIPPAGE_RATE + FEE_RATE)))
                    if buy_50 > 0:
                        cost50 = _buy_cost(px50, buy_50, FEE_RATE, SLIPPAGE_RATE)
                        if cost50 <= cash:
                            cash -= cost50
                            etf_shares += buy_50

        for sym, pos in positions.items():
            if pos["pending_exit"]:
                continue
            bar = price_lookup.get((dt, sym))
            if not bar:
                continue
            adj_c, raw_c = bar["adj_close"], bar["raw_close"]
            if hard_stop_pct is not None and raw_c <= pos["entry_px"] * (1.0 - hard_stop_pct):
                pos["pending_exit"] = "HARD_STOP_15"
                continue
            if op_id == "O1":
                if raw_c <= pos["stop"] and adj_c <= pos["stop"]:
                    pos["pending_exit"] = "O1_STOP"
                elif not pos["partial"] and adj_c >= pos["entry_px"] * 1.15:
                    pos["pending_exit"] = "O1_PARTIAL"
            elif op_id == "O2":
                if adj_c < bar["ma20"] and bar["ma20"] < bar["ma60"]:
                    pos["pending_exit"] = "O2_MA_EXIT"
                elif bias_tp_pct is not None and bar["bias20"] >= bias_tp_pct:
                    pos["pending_exit"] = "O2_BIAS_TP"
            elif op_id == "O3":
                if bar.get("trust_consec_sell", 0) >= 3:
                    pos["pending_exit"] = "O3_TRUST_EXIT"
                elif raw_c <= pos["stop"] and adj_c <= pos["stop"]:
                    pos["pending_exit"] = "O3_STOP"

        next_buys = []
        for sym, _, _ in sel_by_date.get(dt, []):
            if not _apply_symbol_filter(sym, filter_cfg, market_map):
                continue
            bar = price_lookup.get((dt, sym))
            if not bar or bar["adj_close"] <= 0:
                continue
            c = bar["adj_close"]
            ok = False
            if op_id == "O1":
                ok = True if strategy_id in {"S2", "S4"} else (c > bar["ma20"] and bar["vol_ratio"] >= 1.1)
            elif op_id == "O2":
                br = (c > bar["ma20"]) and (bar.get("prev_close", c) <= bar.get("prev_ma20", c))
                pb = (bar["ma20"] > bar["ma60"]) and (0 <= (c - bar["ma20"]) / max(bar["ma20"], 1e-6) <= 0.02)
                rb = bar["bias20"] <= -0.06
                ok = br or pb or rb
            elif op_id == "O3":
                ok = True if strategy_id == "S6" else (bar.get("trust_consec_buy", 0) >= 2)
            if ok:
                next_buys.append(sym)
        pending_buys = next_buys

        mkt = sum(p["shares"] * price_lookup.get((dt, s), {"raw_close": p["entry_px"]})["raw_close"] for s, p in positions.items())
        if park_0050 and etf_shares > 0:
            bar50_c = price_lookup.get((dt, "0050"))
            if bar50_c:
                mkt += etf_shares * bar50_c["raw_close"]
        eq = cash + mkt
        roi = (eq - contrib) / contrib * 100.0 if contrib > 0 else 0.0
        curve.append({"date": dt, "equity": round(eq, 2), "contributed": round(contrib, 2), "roi_pct": round(roi, 2)})

    metrics = compute_dca_metrics(curve, cashflows, total_divs)
    return {"curve": curve, "metrics": metrics, "symbol_stats": symbol_stats}


# ==============================================================================
# 5. 台股積極成長 (大盤 0050 + 自有網站資料庫雙引擎)
# ==============================================================================
def sim_active_growth_dca(
    dates: List[str],
    price_lookup: Dict[Tuple[str, str], Dict[str, Any]],
    div_map: Dict[Tuple[str, str], float],
    bear_map: Dict[str, bool],
    rank_map: Dict[str, List[str]],
    market_map: Dict[str, str],
    filter_cfg: Optional[Dict[str, Any]] = None,
    etf_ratio: float = 0.5,
) -> Dict[str, Any]:
    week_first = get_week_first_set(dates)
    etf_sh = 0
    cash = INITIAL_CAPITAL
    contrib = INITIAL_CAPITAL
    total_divs = 0.0
    cashflows: List[Tuple[str, float]] = [(dates[0], -INITIAL_CAPITAL)]
    pos: Dict[str, Dict[str, Any]] = {}
    cooldown: Dict[str, int] = {}
    pending_buys: List[str] = []
    symbol_stats: Dict[str, Dict[str, int]] = {}
    curve = []
    max_holdings = 4

    for idx, dt in enumerate(dates):
        if etf_sh > 0:
            ediv = div_map.get((dt, "0050"), 0.0)
            if ediv > 0:
                dc = round(etf_sh * ediv, 2)
                cash += dc
                total_divs += dc
        for sym, p in pos.items():
            sdiv = div_map.get((dt, sym), 0.0)
            if sdiv > 0:
                dc = round(p["shares"] * sdiv, 2)
                cash += dc
                total_divs += dc

        if idx > 0 and dt in week_first:
            contrib += WEEKLY_INJECTION
            cashflows.append((dt, -WEEKLY_INJECTION))
            etf_part = WEEKLY_INJECTION * etf_ratio
            cash += (WEEKLY_INJECTION - etf_part)
            if etf_part > 0:
                epx = price_lookup[(dt, "0050")]["raw_open"]
                q = int(etf_part // (epx * (1.0 + FEE_RATE)))
                if q > 0:
                    etf_sh += q
                    cash += (etf_part - _buy_cost(epx, q, FEE_RATE, 0.0))

        for sym in list(pos.keys()):
            p = pos[sym]
            if not p["pending_exit"]:
                continue
            bar = price_lookup.get((dt, sym))
            if not bar or bar["volume"] == 0 or bar.get("is_limit_down"):
                continue
            px = bar["raw_open"] if bar["raw_open"] > 0 else bar["raw_close"]
            cash += _sell_proceeds(px, p["shares"], False, FEE_RATE, SLIPPAGE_RATE)
            del pos[sym]
            cooldown[sym] = idx + 3

        is_bear = bool(bear_map.get(dt, False))
        if not is_bear and len(pos) < max_holdings and cash >= 15_000 and pending_buys:
            for sym in pending_buys:
                if len(pos) >= max_holdings or sym in pos or idx < cooldown.get(sym, -1):
                    continue
                bar = price_lookup.get((dt, sym))
                if not bar or bar["volume"] == 0 or bar.get("is_limit_up"):
                    continue
                px = bar["raw_open"] if bar["raw_open"] > 0 else bar["raw_close"]
                if px <= 0:
                    continue
                mkt = sum(x["shares"] * price_lookup.get((dt, s), {"raw_open": x["entry_px"]})["raw_open"] for s, x in pos.items())
                alloc = min((cash + mkt) * 0.30, cash * 0.95)
                qty = int(alloc // (px * (1.0 + SLIPPAGE_RATE + FEE_RATE)))
                if qty > 0:
                    cost = _buy_cost(px, qty, FEE_RATE, SLIPPAGE_RATE)
                    if cost <= cash:
                        cash -= cost
                        pos[sym] = {
                            "shares": qty, "entry_px": px, "stop": px * 0.92,
                            "peak_adj": bar["adj_close"], "breakeven": False, "pending_exit": False,
                        }

        for sym, p in pos.items():
            if p["pending_exit"]:
                continue
            bar = price_lookup.get((dt, sym))
            if not bar:
                continue
            adj_c, raw_c = bar["adj_close"], bar["raw_close"]
            if adj_c > p["peak_adj"]:
                p["peak_adj"] = adj_c
            if not p["breakeven"] and adj_c >= p["entry_px"] * 1.12:
                p["breakeven"] = True
                p["stop"] = max(p["stop"], p["entry_px"] * 1.005)
            if p["breakeven"] and adj_c < p["peak_adj"] * 0.90:
                p["pending_exit"] = True
            elif raw_c <= p["stop"] and adj_c <= p["stop"]:
                p["pending_exit"] = True
            elif is_bear and adj_c < bar["ma20"]:
                p["pending_exit"] = True

        pending_buys = [s for s in rank_map.get(dt, []) if _apply_symbol_filter(s, filter_cfg, market_map)]

        etf_val = etf_sh * price_lookup[(dt, "0050")]["raw_close"]
        stk_val = sum(p["shares"] * price_lookup.get((dt, s), {"raw_close": p["entry_px"]})["raw_close"] for s, p in pos.items())
        eq = cash + etf_val + stk_val
        roi = (eq - contrib) / contrib * 100.0 if contrib > 0 else 0.0
        curve.append({"date": dt, "equity": round(eq, 2), "contributed": round(contrib, 2), "roi_pct": round(roi, 2)})

    metrics = compute_dca_metrics(curve, cashflows, total_divs)
    return {"curve": curve, "metrics": metrics, "symbol_stats": symbol_stats}


# ==============================================================================
# 6. 趨勢冠軍輪動策略 (無未來函數：依前一日收盤趨勢自動切換對應冠軍)
# ==============================================================================
def sim_regime_champion_dca(
    dates: List[str],
    switch_months: int,
    champion_map: Dict[str, str],  # {"BULL": "0050"|"multi_top1"|..., "SIDEWAYS": ..., "BEAR": ...}
    price_lookup: Dict[Tuple[str, str], Dict[str, Any]],
    multi_signals: Dict[str, Dict[str, List[Tuple[str, float, str]]]],
    regime_by_date: Dict[str, Tuple[str, bool]],
    div_map: Dict[Tuple[str, str], float],
    etf_set: Set[str],
    initial_regime_dt: Optional[str] = None,
) -> Dict[str, Any]:
    from app.metrics import add_months

    strat_op_map = {
        "multi_top1": ("S6", "O2"),
        "multi_top2": ("S1", "O1"),
        "multi_top3": ("S2", "O3"),
    }

    week_first = get_week_first_set(dates)
    cash = INITIAL_CAPITAL
    contrib = INITIAL_CAPITAL
    total_divs = 0.0
    cashflows: List[Tuple[str, float]] = [(dates[0], -INITIAL_CAPITAL)]

    etf_sh = 0
    positions: Dict[str, Dict[str, Any]] = {}
    cooldown: Dict[str, int] = {}
    pending_buys: List[str] = []
    curve = []
    max_holdings = 8

    # 預先計算切換日期 (每 switch_months 個月的第一個交易日)
    switch_dates = set()
    cur_start = dates[0]
    end_dt = dates[-1]
    while cur_start <= end_dt:
        later = [d for d in dates if d >= cur_start]
        if not later:
            break
        switch_dates.add(later[0])
        cur_start = add_months(cur_start, switch_months)

    ref_reg_dt = initial_regime_dt or dates[0]
    init_reg = regime_by_date.get(ref_reg_dt, ("SIDEWAYS", False))[0]
    active_champ = champion_map.get(init_reg, "0050")
    initial_champ = active_champ
    switch_count = 0

    for day_idx, dt in enumerate(dates):
        if day_idx > 0 and dt in week_first:
            contrib += WEEKLY_INJECTION
            cash += WEEKLY_INJECTION
            cashflows.append((dt, -WEEKLY_INJECTION))

        # 股利入帳
        if etf_sh > 0:
            ediv = div_map.get((dt, "0050"), 0.0)
            if ediv > 0:
                dc = round(etf_sh * ediv, 2)
                cash += dc
                total_divs += dc
        for sym, pos in positions.items():
            dv = div_map.get((dt, sym), 0.0)
            if dv > 0:
                dc = round(pos["shares"] * dv, 2)
                cash += dc
                total_divs += dc

        # 週期切換檢查 (嚴格使用前一日收盤之已知大盤趨勢，無未來函數)
        if day_idx > 0 and dt in switch_dates:
            prev_dt = dates[day_idx - 1]
            prev_reg = regime_by_date.get(prev_dt, ("SIDEWAYS", False))[0]
            next_champ = champion_map.get(prev_reg, "0050")
            if next_champ != active_champ:
                switch_count += 1
                # 結清舊策略持股 (以當日開盤真實價成交)
                if etf_sh > 0:
                    epx = price_lookup.get((dt, "0050"), {}).get("raw_open", 0.0)
                    if epx > 0:
                        cash += _sell_proceeds(epx, etf_sh, True, FEE_RATE, 0.0)
                        etf_sh = 0
                for sym in list(positions.keys()):
                    bar = price_lookup.get((dt, sym))
                    if not bar or bar["volume"] == 0:
                        continue
                    px = bar["raw_open"] if bar["raw_open"] > 0 else bar["raw_close"]
                    cash += _sell_proceeds(px, positions[sym]["shares"], positions[sym]["is_etf"], FEE_RATE, SLIPPAGE_RATE)
                    del positions[sym]
                pending_buys = []
                active_champ = next_champ

        # 執行當前冠軍策略
        if active_champ == "0050":
            if cash > 0:
                epx = price_lookup.get((dt, "0050"), {}).get("raw_open", 0.0)
                if epx > 0:
                    q = int(cash // (epx * (1.0 + FEE_RATE)))
                    if q > 0:
                        etf_sh += q
                        cash -= _buy_cost(epx, q, FEE_RATE, 0.0)
        else:
            strategy_id, op_id = strat_op_map[active_champ]
            regime, _ = regime_by_date.get(dt, ("SIDEWAYS", False))

            for sym in list(positions.keys()):
                pos = positions[sym]
                if not pos["pending_exit"]:
                    continue
                bar = price_lookup.get((dt, sym))
                if not bar or bar["volume"] == 0 or bar.get("is_limit_down"):
                    continue
                px = bar["raw_open"] if bar["raw_open"] > 0 else bar["raw_close"]
                sell_all = not pos["pending_exit"].startswith("O1_PARTIAL")
                qty = pos["shares"] if sell_all else max(1, pos["shares"] // 2)
                cash += _sell_proceeds(px, qty, pos["is_etf"], FEE_RATE, SLIPPAGE_RATE)
                if sell_all or qty >= pos["shares"]:
                    del positions[sym]
                    cooldown[sym] = day_idx + 5
                else:
                    pos["shares"] -= qty
                    pos["partial"] = True
                    pos["pending_exit"] = ""
                    pos["stop"] = max(pos["stop"], pos["entry_px"] * 1.005)

            allow_entry = not (op_id == "O1" and regime == "BEAR")
            if allow_entry and len(positions) < max_holdings and pending_buys:
                for sym in pending_buys:
                    if len(positions) >= max_holdings:
                        break
                    if sym in positions or day_idx < cooldown.get(sym, -1):
                        continue
                    bar = price_lookup.get((dt, sym))
                    if not bar or bar["volume"] == 0 or bar.get("is_limit_up"):
                        continue
                    px = bar["raw_open"] if bar["raw_open"] > 0 else bar["raw_close"]
                    if px <= 0:
                        continue
                    mkt_val = sum(p["shares"] * price_lookup.get((dt, s), {"raw_open": p["entry_px"]})["raw_open"] for s, p in positions.items())
                    eq_now = cash + mkt_val
                    alloc = min(eq_now * 0.18, cash * 0.95)
                    shares = int(alloc // (px * (1.0 + SLIPPAGE_RATE + FEE_RATE)))
                    if shares <= 0:
                        continue
                    cost = _buy_cost(px, shares, FEE_RATE, SLIPPAGE_RATE)
                    if cost <= cash:
                        cash -= cost
                        positions[sym] = {
                            "shares": shares, "is_etf": sym in etf_set, "entry_px": px,
                            "stop": px * 0.92, "partial": False, "pending_exit": "",
                        }

            for sym, pos in positions.items():
                if pos["pending_exit"]:
                    continue
                bar = price_lookup.get((dt, sym))
                if not bar:
                    continue
                adj_c, raw_c = bar["adj_close"], bar["raw_close"]
                if op_id == "O1":
                    if raw_c <= pos["stop"] and adj_c <= pos["stop"]:
                        pos["pending_exit"] = "O1_STOP"
                    elif not pos["partial"] and adj_c >= pos["entry_px"] * 1.15:
                        pos["pending_exit"] = "O1_PARTIAL"
                elif op_id == "O2":
                    if adj_c < bar["ma20"] and bar["ma20"] < bar["ma60"]:
                        pos["pending_exit"] = "O2_MA_EXIT"
                    elif bar["bias20"] >= 0.18:
                        pos["pending_exit"] = "O2_BIAS_TP"
                elif op_id == "O3":
                    if bar.get("trust_consec_sell", 0) >= 3:
                        pos["pending_exit"] = "O3_TRUST_EXIT"
                    elif raw_c <= pos["stop"] and adj_c <= pos["stop"]:
                        pos["pending_exit"] = "O3_STOP"

            next_buys = []
            for sym, _, _ in multi_signals.get(strategy_id, {}).get(dt, []):
                bar = price_lookup.get((dt, sym))
                if not bar or bar["adj_close"] <= 0:
                    continue
                c = bar["adj_close"]
                ok = False
                if op_id == "O1":
                    ok = True if strategy_id in {"S2", "S4"} else (c > bar["ma20"] and bar["vol_ratio"] >= 1.1)
                elif op_id == "O2":
                    br = (c > bar["ma20"]) and (bar.get("prev_close", c) <= bar.get("prev_ma20", c))
                    pb = (bar["ma20"] > bar["ma60"]) and (0 <= (c - bar["ma20"]) / max(bar["ma20"], 1e-6) <= 0.02)
                    rb = bar["bias20"] <= -0.06
                    ok = br or pb or rb
                elif op_id == "O3":
                    ok = True if strategy_id == "S6" else (bar.get("trust_consec_buy", 0) >= 2)
                if ok:
                    next_buys.append(sym)
            pending_buys = next_buys

        etf_val = etf_sh * price_lookup.get((dt, "0050"), {}).get("raw_close", 0.0)
        stk_val = sum(p["shares"] * price_lookup.get((dt, s), {"raw_close": p["entry_px"]})["raw_close"] for s, p in positions.items())
        eq = cash + etf_val + stk_val
        roi = (eq - contrib) / contrib * 100.0 if contrib > 0 else 0.0
        curve.append({"date": dt, "equity": round(eq, 2), "contributed": round(contrib, 2), "roi_pct": round(roi, 2)})

    metrics = compute_dca_metrics(curve, cashflows, total_divs)
    metrics["switch_count"] = switch_count
    metrics["initial_champ"] = initial_champ
    metrics["initial_regime"] = init_reg
    return {"curve": curve, "metrics": metrics}
