"""
自動操盤戰略研究 — 統一回測主控與快取引擎
負責：
1. 一次性載入真實市場資料並預計算各網站選股訊號 (盤後零股 / 美台政商 / 台股多策略 Top1~3 / 台股積極成長)
2. 產出 5 大檢視模式 (5年 / 3年 / 1年 / 每6個月重開 / 每3個月重開) 完整數據
3. 支援「新增條件模擬線」即時重算並回傳獨立比較曲線
"""
import hashlib
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import pandas as pd

from app.config import (
    ANTIGRAVITY_DIR,
    BACKTEST_END,
    BACKTEST_START,
    INITIAL_CAPITAL,
    RESULTS_DIR,
    US_TW_UNIVERSE,
    WEEKLY_INJECTION,
)
from app.data_loader import load_unified_market_data
from app.engines.dca_strategies import (
    build_odd_lot_signals,
    sim_active_growth_dca,
    sim_benchmark_dca,
    sim_multi_strategy_dca,
    sim_odd_lot_dca,
    sim_regime_champion_dca,
    sim_us_tw_swing_dca,
)
from app.engines.plans_5y import sim_60k_benchmark, sim_plan_v1, sim_plan_v2, sim_plan_v3
from app.metrics import add_months, build_rolling_windows

BASELINE_SPECS = [
    {"id": "twii", "name": "股市大盤 (^TWII)", "group": "大盤基準", "color": "#94a3b8"},
    {"id": "0050", "name": "元大台灣50 (0050含息)", "group": "大盤基準", "color": "#ffffff"},
    {"id": "odd_lot", "name": "盤後零股", "group": "自有網站", "color": "#facc15"},
    {"id": "us_tw_swing", "name": "美台政商波段 (原版)", "group": "自有網站", "color": "#38bdf8"},
    {"id": "multi_top1", "name": "台股多策略 Top1 (S6_O2)", "group": "多策略排名", "color": "#ef4444"},
    {"id": "multi_top2", "name": "台股多策略 Top2 (S1_O1)", "group": "多策略排名", "color": "#a855f7"},
    {"id": "multi_top3", "name": "台股多策略 Top3 (S2_O3)", "group": "多策略排名", "color": "#fb923c"},
    {"id": "active_growth", "name": "台股積極成長 (雙引擎)", "group": "自有網站", "color": "#22c55e"},
]


class UnifiedResearchEngine:
    def __init__(self):
        self._ready = False
        self.dates_10y: List[str] = []
        self.dates_5y: List[str] = []
        self.dates_3y: List[str] = []
        self.dates_1y: List[str] = []
        self.rolling_6m_windows: List[Dict[str, Any]] = []
        self.rolling_3m_windows: List[Dict[str, Any]] = []
        self.rolling_1m_windows: List[Dict[str, Any]] = []
        self.price_lookup: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.div_map: Dict[Tuple[str, str], float] = {}
        self.split_map: Dict[Tuple[str, str], float] = {}
        self.etf_set: Set[str] = set()
        self.market_map: Dict[str, str] = {}
        self.odd_data: Dict[str, Any] = {}
        self.multi_signals: Dict[str, Dict[str, List[Tuple[str, float, str]]]] = {}
        self.regime_by_date: Dict[str, Tuple[str, bool]] = {}
        self.active_bear_map: Dict[str, bool] = {}
        self.active_rank_map: Dict[str, List[str]] = {}
        self.extra_meta: Dict[str, Any] = {}

    def initialize(self) -> None:
        if self._ready:
            return
        t0 = time.time()
        data = load_unified_market_data()
        instruments = data["instruments"]
        prices_raw = data["prices"]
        events_df = data["events"]
        fin_df = data["financials"]
        inst_df = data["inst_flows"]
        val_df = data["valuation"]
        self.extra_meta = data["extra_meta"]

        self.etf_set = set(instruments[instruments["is_etf"]]["symbol"].tolist())
        self.market_map = dict(zip(instruments["symbol"], instruments["market"]))
        self.name_map = dict(zip(instruments["symbol"], instruments["name"]))
        for u in US_TW_UNIVERSE:
            self.name_map.setdefault(u["sym"], u["name"])

        # 載入 tw-backtest-platform 指標與訊號模組 (避免與本專案 app.config 衝突)
        import importlib.util
        import app.config as local_cfg

        bt_backend = Path(ANTIGRAVITY_DIR) / "tw-backtest-platform" / "backend"
        spec_cfg = importlib.util.spec_from_file_location("bt_config", str(bt_backend / "app" / "config.py"))
        bt_cfg = importlib.util.module_from_spec(spec_cfg)
        spec_cfg.loader.exec_module(bt_cfg)
        local_cfg.StrategyParams = bt_cfg.StrategyParams

        spec_ind = importlib.util.spec_from_file_location("bt_indicators", str(bt_backend / "app" / "engines" / "indicators.py"))
        bt_ind = importlib.util.module_from_spec(spec_ind)
        spec_ind.loader.exec_module(bt_ind)

        spec_sel = importlib.util.spec_from_file_location("bt_selection", str(bt_backend / "app" / "engines" / "selection.py"))
        bt_sel = importlib.util.module_from_spec(spec_sel)
        spec_sel.loader.exec_module(bt_sel)

        StrategyParams = bt_cfg.StrategyParams
        compute_market_regime = bt_ind.compute_market_regime
        compute_symbol_indicators = bt_ind.compute_symbol_indicators
        build_selection_signals = bt_sel.build_selection_signals

        if "adj_open" not in prices_raw.columns:
            ratio = prices_raw["adj_close"].astype(float) / prices_raw["close"].replace(0, 1).astype(float)
            prices_raw["adj_open"] = prices_raw["open"].astype(float) * ratio
            prices_raw["adj_high"] = prices_raw["high"].astype(float) * ratio
            prices_raw["adj_low"] = prices_raw["low"].astype(float) * ratio
        else:
            mask_na = prices_raw["adj_open"].isna()
            if mask_na.any():
                ratio = prices_raw.loc[mask_na, "adj_close"].astype(float) / prices_raw.loc[mask_na, "close"].replace(0, 1).astype(float)
                prices_raw.loc[mask_na, "adj_open"] = prices_raw.loc[mask_na, "open"].astype(float) * ratio
                prices_raw.loc[mask_na, "adj_high"] = prices_raw.loc[mask_na, "high"].astype(float) * ratio
                prices_raw.loc[mask_na, "adj_low"] = prices_raw.loc[mask_na, "low"].astype(float) * ratio

        s_params = StrategyParams()
        ind_frames = []
        for _, grp in prices_raw.groupby("symbol"):
            d = compute_symbol_indicators(grp, s_params)
            d["prev_close"] = d["adj_close"].shift(1)
            d["prev_ma20"] = d["ma20"].shift(1)
            d["vol_ma5"] = d["volume"].rolling(5, min_periods=1).mean()
            ind_frames.append(d)
        prices_ind = pd.concat(ind_frames, ignore_index=True)

        twii_df = prices_ind[prices_ind["symbol"] == "^TWII"]
        regime_df = compute_market_regime(twii_df, s_params)
        self.regime_by_date = {
            r["date"]: (r["regime"], bool(r["is_high_vol"]))
            for _, r in regime_df.iterrows()
        }

        bt_prices = prices_ind[(prices_ind["date"] >= BACKTEST_START) & (prices_ind["date"] <= BACKTEST_END)].copy()
        all_dates = sorted(bt_prices[bt_prices["symbol"] == "^TWII"]["date"].unique().tolist())
        self.dates_10y = all_dates
        end_dt = all_dates[-1]
        start_5y = add_months(end_dt, -60)
        start_3y = add_months(end_dt, -36)
        start_1y = add_months(end_dt, -12)
        self.dates_5y = [d for d in all_dates if d >= start_5y]
        self.dates_3y = [d for d in all_dates if d >= start_3y]
        self.dates_1y = [d for d in all_dates if d >= start_1y]
        self.rolling_6m_windows = build_rolling_windows(all_dates, 6)
        self.rolling_3m_windows = build_rolling_windows(all_dates, 3)
        self.rolling_1m_windows = build_rolling_windows(all_dates, 1)

        # 建立 S6, S1, S2 訊號並轉成 sel_by_date
        all_sigs = build_selection_signals(bt_prices, instruments, fin_df, inst_df, s_params, daily_val=val_df)
        self.multi_signals = {}
        for k in ("S6", "S1", "S2"):
            sig_df = all_sigs.get(k, pd.DataFrame())
            sel_by_date: Dict[str, List[Tuple[str, float, str]]] = {}
            if not sig_df.empty:
                sig_sorted = sig_df.sort_values(["date", "score"], ascending=[True, False])
                for dt, grp in sig_sorted.groupby("date"):
                    sel_by_date[dt] = list(zip(grp["symbol"], grp["score"], grp["reason"]))
            self.multi_signals[k] = sel_by_date

        # 合併投信連賣天數供 O3 使用
        if not inst_df.empty:
            fl = inst_df.sort_values(["symbol", "date"]).copy()
            fl["trust_neg"] = (fl["trust_net_shares"] < 0).astype(int)
            fl["trust_consec_sell"] = fl.groupby("symbol")["trust_neg"].transform(
                lambda s: s.groupby((s != s.shift()).cumsum()).cumsum() * s
            )
            fl["trust_pos"] = (fl["trust_net_shares"] > 0).astype(int)
            fl["trust_consec_buy"] = fl.groupby("symbol")["trust_pos"].transform(
                lambda s: s.groupby((s != s.shift()).cumsum()).cumsum() * s
            )
            bt_prices = bt_prices.merge(
                fl[["symbol", "date", "trust_consec_buy", "trust_consec_sell"]],
                on=["symbol", "date"],
                how="left",
            )
        else:
            bt_prices["trust_consec_buy"] = 0
            bt_prices["trust_consec_sell"] = 0
        bt_prices["trust_consec_buy"] = bt_prices["trust_consec_buy"].fillna(0)
        bt_prices["trust_consec_sell"] = bt_prices["trust_consec_sell"].fillna(0)

        for row in bt_prices.itertuples(index=False):
            self.price_lookup[(row.date, row.symbol)] = {
                "raw_open": float(row.open),
                "raw_close": float(row.close),
                "adj_close": float(row.adj_close),
                "volume": float(row.volume),
                "prev_close": float(row.prev_close) if pd.notna(row.prev_close) else float(row.adj_close),
                "ma20": float(row.ma20) if pd.notna(row.ma20) else 0.0,
                "prev_ma20": float(row.prev_ma20) if pd.notna(row.prev_ma20) else 0.0,
                "ma60": float(row.ma60) if pd.notna(row.ma60) else 0.0,
                "vol_ma5": float(row.vol_ma5) if pd.notna(row.vol_ma5) else 0.0,
                "vol_ratio": float(row.vol_ratio) if pd.notna(row.vol_ratio) else 0.0,
                "bias20": float(row.bias20) if pd.notna(row.bias20) else 0.0,
                "is_limit_up": bool(getattr(row, "is_limit_up", False)),
                "is_limit_down": bool(getattr(row, "is_limit_down", False)),
                "trust_consec_buy": int(row.trust_consec_buy),
                "trust_consec_sell": int(row.trust_consec_sell),
            }

        if not events_df.empty:
            for row in events_df.itertuples(index=False):
                # Parquet corporate_events 格式: event_date, event_type, value, symbol
                ev_type = getattr(row, "event_type", None)
                if ev_type == "CASH_DIVIDEND":
                    val = float(getattr(row, "value", 0.0) or 0.0)
                    if val > 0:
                        k = (str(row.event_date), str(row.symbol))
                        self.div_map[k] = self.div_map.get(k, 0.0) + val
                elif ev_type == "SPLIT":
                    val = float(getattr(row, "value", 1.0) or 1.0)
                    if val > 0 and val != 1.0:
                        self.split_map[(str(row.event_date), str(row.symbol))] = val
                else:
                    # Yahoo extra 格式: date, cash_dividend, split_ratio, symbol
                    cd = float(getattr(row, "cash_dividend", 0.0) or 0.0)
                    sr = float(getattr(row, "split_ratio", 1.0) or 1.0)
                    dt_v = getattr(row, "date", None)
                    if dt_v and cd > 0:
                        k = (str(dt_v), str(row.symbol))
                        self.div_map[k] = self.div_map.get(k, 0.0) + cd
                    if dt_v and sr > 0 and sr != 1.0:
                        self.split_map[(str(dt_v), str(row.symbol))] = sr

        # 建立盤後零股訊號
        self.odd_data = build_odd_lot_signals(prices_raw, instruments)

        # 建立台股積極成長訊號 (大盤熊市濾網 + 每日動能排序)
        twii_sorted = twii_df.sort_values("date").copy()
        twii_sorted["ma120"] = twii_sorted["adj_close"].rolling(120, min_periods=60).mean()
        self.active_bear_map = {
            r["date"]: bool(r["adj_close"] < r["ma120"]) if pd.notna(r["ma120"]) else False
            for _, r in twii_sorted.iterrows()
        }
        # 依積極成長條件：非ETF、站上20MA、量比>=1.1、20日動能排序前6名
        non_etf_bt = bt_prices[~bt_prices["symbol"].isin(self.etf_set | {"^TWII"})].copy()
        non_etf_bt["ret20"] = non_etf_bt.groupby("symbol")["adj_close"].pct_change(20)
        cand_df = non_etf_bt[
            (non_etf_bt["adj_close"] > non_etf_bt["ma20"])
            & (non_etf_bt["ma20"] > non_etf_bt["ma60"])
            & (non_etf_bt["vol_ratio"] >= 1.1)
            & (non_etf_bt["bias20"] <= 0.15)
        ].sort_values(["date", "ret20"], ascending=[True, False])
        for dt, grp in cand_df.groupby("date"):
            self.active_rank_map[dt] = grp["symbol"].head(6).tolist()

        self._ready = True
        print(f"[Engine] Initialized in {time.time() - t0:.2f}s (dates={len(all_dates)}, {all_dates[0]}~{all_dates[-1]})")

    def run_single_strategy(
        self,
        strategy_id: str,
        dates: List[str],
        filter_cfg: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        self.initialize()
        if strategy_id == "twii":
            return sim_benchmark_dca(dates, self.price_lookup, self.div_map, "^TWII")
        if strategy_id == "0050":
            return sim_benchmark_dca(dates, self.price_lookup, self.div_map, "0050")
        if strategy_id == "odd_lot":
            return sim_odd_lot_dca(dates, self.odd_data, self.div_map, filter_cfg)
        if strategy_id == "us_tw_swing":
            return sim_us_tw_swing_dca(dates, self.price_lookup, self.div_map, self.split_map, filter_cfg)
        if strategy_id == "multi_top1":
            return sim_multi_strategy_dca(
                dates, "S6", "O2", self.price_lookup, self.multi_signals["S6"],
                self.regime_by_date, self.div_map, self.etf_set, self.market_map, filter_cfg
            )
        if strategy_id == "multi_top2":
            return sim_multi_strategy_dca(
                dates, "S1", "O1", self.price_lookup, self.multi_signals["S1"],
                self.regime_by_date, self.div_map, self.etf_set, self.market_map, filter_cfg
            )
        if strategy_id == "multi_top3":
            return sim_multi_strategy_dca(
                dates, "S2", "O3", self.price_lookup, self.multi_signals["S2"],
                self.regime_by_date, self.div_map, self.etf_set, self.market_map, filter_cfg
            )
        if strategy_id == "active_growth":
            return sim_active_growth_dca(
                dates, self.price_lookup, self.div_map, self.active_bear_map,
                self.active_rank_map, self.market_map, filter_cfg, etf_ratio=0.5
            )
        raise ValueError(f"Unknown strategy_id: {strategy_id}")

    def _classify_window_trend(self, dates: List[str], threshold_pct: float) -> Tuple[float, str]:
        p0 = self.price_lookup.get((dates[0], "^TWII"), {}).get("raw_close", 0.0)
        p1 = self.price_lookup.get((dates[-1], "^TWII"), {}).get("raw_close", 0.0)
        ret_pct = ((p1 - p0) / p0 * 100.0) if p0 > 0 else 0.0
        if ret_pct > threshold_pct:
            return round(ret_pct, 2), "BULL"
        if ret_pct < -threshold_pct:
            return round(ret_pct, 2), "BEAR"
        return round(ret_pct, 2), "SIDEWAYS"

    def run_all_modes_for_strategy(
        self,
        strategy_id: str,
        filter_cfg: Optional[Dict[str, Any]] = None,
        twii_refs: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        self.initialize()
        res_10y = self.run_single_strategy(strategy_id, self.dates_10y, filter_cfg)
        res_5y = self.run_single_strategy(strategy_id, self.dates_5y, filter_cfg)
        res_3y = self.run_single_strategy(strategy_id, self.dates_3y, filter_cfg)
        res_1y = self.run_single_strategy(strategy_id, self.dates_1y, filter_cfg)

        def _run_rolling(windows: List[Dict[str, Any]], mode_key: str, threshold_pct: float) -> List[Dict[str, Any]]:
            rounds_out = []
            for idx, w in enumerate(windows):
                r = self.run_single_strategy(strategy_id, w["dates"], filter_cfg)
                m = r["metrics"]
                twii_ret, trend = self._classify_window_trend(w["dates"], threshold_pct)
                bm_roi = twii_refs[mode_key][idx]["roi_on_cost_pct"] if twii_refs else m["roi_on_cost_pct"]
                rounds_out.append({
                    "round_id": w["round_id"],
                    "label": w["label"],
                    "start": w["start"],
                    "end": w["end"],
                    "twii_ret_pct": twii_ret,
                    "trend": trend,
                    **m,
                    "beat_twii": m["roi_on_cost_pct"] > bm_roi,
                })
            return rounds_out

        r6_rounds = _run_rolling(self.rolling_6m_windows, "rolling_6m", 3.0)
        r3_rounds = _run_rolling(self.rolling_3m_windows, "rolling_3m", 3.0)
        r1_rounds = _run_rolling(self.rolling_1m_windows, "rolling_1m", 2.0)

        def _summarize_rounds(rounds: List[Dict[str, Any]]) -> Dict[str, Any]:
            if not rounds:
                return {"rounds_count": 0, "avg_roi_pct": 0.0, "positive_rate_pct": 0.0, "beat_twii_rate_pct": 0.0, "best_roi_pct": 0.0, "worst_roi_pct": 0.0, "avg_mdd_pct": 0.0}
            rois = [x["roi_on_cost_pct"] for x in rounds]
            mdds = [x["mdd_pct"] for x in rounds]
            beats = sum(1 for x in rounds if x["beat_twii"])
            return {
                "rounds_count": len(rounds),
                "avg_roi_pct": round(sum(rois) / len(rois), 2),
                "positive_rate_pct": round(sum(1 for r in rois if r > 0) / len(rois) * 100.0, 1),
                "beat_twii_rate_pct": round(beats / len(rounds) * 100.0, 1),
                "best_roi_pct": round(max(rois), 2),
                "worst_roi_pct": round(min(rois), 2),
                "avg_mdd_pct": round(sum(mdds) / len(mdds), 2),
            }

        return {
            "10y": res_10y,
            "5y": res_5y,
            "3y": res_3y,
            "1y": res_1y,
            "rolling_6m": {"summary": _summarize_rounds(r6_rounds), "rounds": r6_rounds},
            "rolling_3m": {"summary": _summarize_rounds(r3_rounds), "rounds": r3_rounds},
            "rolling_1m": {"summary": _summarize_rounds(r1_rounds), "rounds": r1_rounds},
        }

    def generate_all_baselines(self) -> Dict[str, Any]:
        self.initialize()
        t0 = time.time()
        # 先跑大盤作為各輪勝率比對基準
        twii_full = self.run_all_modes_for_strategy("twii", None, None)
        twii_refs = {
            "rolling_6m": twii_full["rolling_6m"]["rounds"],
            "rolling_3m": twii_full["rolling_3m"]["rounds"],
            "rolling_1m": twii_full["rolling_1m"]["rounds"],
        }

        strategies_out: Dict[str, Any] = {}
        for spec in BASELINE_SPECS:
            sid = spec["id"]
            if sid == "twii":
                data = twii_full
            else:
                data = self.run_all_modes_for_strategy(sid, None, twii_refs)
            strategies_out[sid] = {
                **spec,
                "modes": data,
            }

        # 依 5 年期全期交易紀錄，移除「賠率（虧損率）> 50%」的標的，僅做剩餘高勝率標的重測
        hw_specs = [
            {"id": "us_tw_swing_hw", "base_id": "us_tw_swing", "name": "美台政商 (高勝率版)", "color": "#06b6d4"},
            {"id": "odd_lot_hw", "base_id": "odd_lot", "name": "盤後零股 (高勝率版)", "color": "#fde047"},
            {"id": "multi_top1_hw", "base_id": "multi_top1", "name": "多策略 Top1 (高勝率版)", "color": "#fb7185"},
            {"id": "multi_top2_hw", "base_id": "multi_top2", "name": "多策略 Top2 (高勝率版)", "color": "#e879f9"},
            {"id": "multi_top3_hw", "base_id": "multi_top3", "name": "多策略 Top3 (高勝率版)", "color": "#fdba74"},
        ]
        high_win_variants: Dict[str, Any] = {}
        for hspec in hw_specs:
            base_id = hspec["base_id"]
            sym_stats = strategies_out[base_id]["modes"]["5y"].get("symbol_stats", {})
            removed = []
            kept = []
            for sym, st in sorted(sym_stats.items()):
                tot = st["wins"] + st["losses"]
                if tot == 0:
                    continue
                loss_rate = st["losses"] / tot * 100.0
                win_rate = st["wins"] / tot * 100.0
                entry = {
                    "sym": sym,
                    "name": self.name_map.get(sym, sym),
                    "wins": st["wins"],
                    "losses": st["losses"],
                    "total": tot,
                    "win_rate_pct": round(win_rate, 1),
                    "loss_rate_pct": round(loss_rate, 1),
                }
                if loss_rate > 50.0:
                    removed.append(entry)
                else:
                    kept.append(entry)

            excl_syms = [x["sym"] for x in removed]
            hw_modes = self.run_all_modes_for_strategy(base_id, {"exclude_symbols": excl_syms}, twii_refs)
            # 清理暫存 symbol_stats 避免 JSON 膨脹
            for m_key in ("10y", "5y", "3y", "1y"):
                hw_modes[m_key].pop("symbol_stats", None)
            high_win_variants[hspec["id"]] = {
                **hspec,
                "group": "高勝率篩選實驗",
                "removed_count": len(removed),
                "kept_count": len(kept),
                "removed_symbols": sorted(removed, key=lambda x: (-x["loss_rate_pct"], -x["total"])),
                "kept_symbols": sorted(kept, key=lambda x: (-x["win_rate_pct"], -x["total"])),
                "modes": hw_modes,
            }

        for sid in strategies_out:
            for m_key in ("10y", "5y", "3y", "1y"):
                strategies_out[sid]["modes"][m_key].pop("symbol_stats", None)

        # 區段趨勢與第1/2名統計 (參與對象：0050 / 盤後零股 / 多策略 Top1~3)
        rank_candidates = ["0050", "odd_lot", "multi_top1", "multi_top2", "multi_top3"]
        trend_ranking: Dict[str, Any] = {}
        for rmode in ("rolling_1m", "rolling_3m", "rolling_6m"):
            ref_rounds = strategies_out["twii"]["modes"][rmode]["rounds"]
            per_round = []
            agg = {
                t: {
                    "rounds_count": 0,
                    "stats": {
                        sid: {
                            "id": sid,
                            "name": strategies_out[sid]["name"],
                            "color": strategies_out[sid]["color"],
                            "first_count": 0,
                            "second_count": 0,
                            "top2_count": 0,
                            "rois": [],
                        }
                        for sid in rank_candidates
                    },
                }
                for t in ("BULL", "SIDEWAYS", "BEAR", "ALL")
            }
            for idx, ref in enumerate(ref_rounds):
                trend = ref["trend"]
                scores = []
                for sid in rank_candidates:
                    rr = strategies_out[sid]["modes"][rmode]["rounds"][idx]
                    scores.append((sid, rr["roi_on_cost_pct"], rr["mdd_pct"]))
                scores.sort(key=lambda x: x[1], reverse=True)
                first_id, first_roi, _ = scores[0]
                second_id, second_roi, _ = scores[1]
                per_round.append({
                    "round_id": ref["round_id"],
                    "start": ref["start"],
                    "end": ref["end"],
                    "twii_ret_pct": ref["twii_ret_pct"],
                    "trend": trend,
                    "first_id": first_id,
                    "first_name": strategies_out[first_id]["name"],
                    "first_roi_pct": first_roi,
                    "second_id": second_id,
                    "second_name": strategies_out[second_id]["name"],
                    "second_roi_pct": second_roi,
                    "scores": {sid: r for sid, r, _ in scores},
                })
                for bucket in (trend, "ALL"):
                    agg[bucket]["rounds_count"] += 1
                    agg[bucket]["stats"][first_id]["first_count"] += 1
                    agg[bucket]["stats"][first_id]["top2_count"] += 1
                    agg[bucket]["stats"][second_id]["second_count"] += 1
                    agg[bucket]["stats"][second_id]["top2_count"] += 1
                    for sid, r, _ in scores:
                        agg[bucket]["stats"][sid]["rois"].append(r)

            summary_by_trend = {}
            for t, b in agg.items():
                rows = []
                for sid, st in b["stats"].items():
                    cnt = len(st["rois"])
                    rows.append({
                        "id": sid,
                        "name": st["name"],
                        "color": st["color"],
                        "first_count": st["first_count"],
                        "second_count": st["second_count"],
                        "top2_count": st["top2_count"],
                        "avg_roi_pct": round(sum(st["rois"]) / cnt, 2) if cnt else 0.0,
                    })
                rows.sort(key=lambda x: (-x["first_count"], -x["top2_count"], -x["avg_roi_pct"]))
                summary_by_trend[t] = {"rounds_count": b["rounds_count"], "ranking": rows}

            trend_ranking[rmode] = {
                "candidates": rank_candidates,
                "summary_by_trend": summary_by_trend,
                "rounds": per_round,
            }

        # 趨勢冠軍輪動策略 (1M / 3M / 6M 切換週期，無未來函數)
        champ_specs = [
            {"id": "champ_1m", "rmode": "rolling_1m", "switch_months": 1, "name": "趨勢冠軍輪動 (1M切換)", "color": "#f43f5e"},
            {"id": "champ_3m", "rmode": "rolling_3m", "switch_months": 3, "name": "趨勢冠軍輪動 (3M切換)", "color": "#38bdf8"},
            {"id": "champ_6m", "rmode": "rolling_6m", "switch_months": 6, "name": "趨勢冠軍輪動 (6M切換)", "color": "#facc15"},
        ]
        champion_rotation: Dict[str, Any] = {}
        for cspec in champ_specs:
            tr_sum = trend_ranking[cspec["rmode"]]["summary_by_trend"]
            cmap = {
                t: tr_sum[t]["ranking"][0]["id"]
                for t in ("BULL", "SIDEWAYS", "BEAR")
            }
            sw_m = cspec["switch_months"]

            def _run_c(dates_list: List[str], init_reg_dt: Optional[str] = None) -> Dict[str, Any]:
                return sim_regime_champion_dca(
                    dates_list, sw_m, cmap, self.price_lookup, self.multi_signals,
                    self.regime_by_date, self.div_map, self.etf_set, initial_regime_dt=init_reg_dt
                )

            date_idx_map = {d: i for i, d in enumerate(self.dates_10y)}

            def _run_c_roll(windows: List[Dict[str, Any]], mkey: str, thr: float) -> Dict[str, Any]:
                rds = []
                for idx, w in enumerate(windows):
                    d0_idx = date_idx_map.get(w["dates"][0], 0)
                    prev_dt = self.dates_10y[d0_idx - 1] if d0_idx > 0 else w["dates"][0]
                    r = _run_c(w["dates"], init_reg_dt=prev_dt)
                    m = r["metrics"]
                    tw_ret, trd = self._classify_window_trend(w["dates"], thr)
                    bm_roi = twii_refs[mkey][idx]["roi_on_cost_pct"]
                    rds.append({
                        "round_id": w["round_id"], "label": w["label"],
                        "start": w["start"], "end": w["end"],
                        "twii_ret_pct": tw_ret, "trend": trd, **m,
                        "picked_name": strategies_out[m["initial_champ"]]["name"] if m.get("initial_champ") in strategies_out else "-",
                        "beat_twii": m["roi_on_cost_pct"] > bm_roi,
                    })
                rois = [x["roi_on_cost_pct"] for x in rds]
                mdds = [x["mdd_pct"] for x in rds]
                beats = sum(1 for x in rds if x["beat_twii"])
                sm = {
                    "rounds_count": len(rds),
                    "avg_roi_pct": round(sum(rois) / len(rois), 2) if rds else 0.0,
                    "positive_rate_pct": round(sum(1 for r in rois if r > 0) / len(rois) * 100.0, 1) if rds else 0.0,
                    "beat_twii_rate_pct": round(beats / len(rds) * 100.0, 1) if rds else 0.0,
                    "best_roi_pct": round(max(rois), 2) if rds else 0.0,
                    "worst_roi_pct": round(min(rois), 2) if rds else 0.0,
                    "avg_mdd_pct": round(sum(mdds) / len(mdds), 2) if rds else 0.0,
                }
                return {"summary": sm, "rounds": rds}

            champion_rotation[cspec["id"]] = {
                **cspec,
                "group": "趨勢冠軍輪動",
                "champion_map": cmap,
                "champion_names": {t: strategies_out[sid]["name"] for t, sid in cmap.items()},
                "modes": {
                    "10y": _run_c(self.dates_10y),
                    "5y": _run_c(self.dates_5y),
                    "3y": _run_c(self.dates_3y),
                    "1y": _run_c(self.dates_1y),
                    "rolling_6m": _run_c_roll(self.rolling_6m_windows, "rolling_6m", 3.0),
                    "rolling_3m": _run_c_roll(self.rolling_3m_windows, "rolling_3m", 3.0),
                    "rolling_1m": _run_c_roll(self.rolling_1m_windows, "rolling_1m", 2.0),
                },
            }

        payload = {
            "project": "自動操盤戰略研究",
            "generated_at": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
            "elapsed_sec": round(time.time() - t0, 2),
            "capital_rule": {
                "initial_capital": INITIAL_CAPITAL,
                "weekly_injection": WEEKLY_INJECTION,
            },
            "windows": {
                "10y": {"start": self.dates_10y[0], "end": self.dates_10y[-1], "days": len(self.dates_10y)},
                "5y": {"start": self.dates_5y[0], "end": self.dates_5y[-1], "days": len(self.dates_5y)},
                "3y": {"start": self.dates_3y[0], "end": self.dates_3y[-1], "days": len(self.dates_3y)},
                "1y": {"start": self.dates_1y[0], "end": self.dates_1y[-1], "days": len(self.dates_1y)},
                "rolling_6m_count": len(self.rolling_6m_windows),
                "rolling_3m_count": len(self.rolling_3m_windows),
                "rolling_1m_count": len(self.rolling_1m_windows),
            },
            "strategies": strategies_out,
            "high_win_variants": high_win_variants,
            "trend_ranking": trend_ranking,
            "champion_rotation": champion_rotation,
            "three_plans_5y": self._build_three_plans_5y(),
            "s6_o2_v2": self._build_s6_o2_v2(twii_refs),
        }

        out_path = RESULTS_DIR / "unified_results.json"
        raw_json = json.dumps(payload, ensure_ascii=False)
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(raw_json)

        manifest = {
            "generated_at": payload["generated_at"],
            "result_sha256": hashlib.sha256(raw_json.encode("utf-8")).hexdigest(),
            "parquet_source": str(ANTIGRAVITY_DIR / "tw-active-growth-platform" / "backend" / "data_store" / "parquet"),
            "yahoo_extra": self.extra_meta,
        }
        with open(RESULTS_DIR / "source_manifest.json", "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)

        return payload

    def _build_three_plans_5y(self) -> Dict[str, Any]:
        d5 = self.dates_5y
        p_twii = sim_60k_benchmark(d5, self.price_lookup, self.div_map, "^TWII")
        p_0050 = sim_60k_benchmark(d5, self.price_lookup, self.div_map, "0050")
        p_v1 = sim_plan_v1(d5, self.price_lookup, self.div_map, self.active_rank_map, self.etf_set, transfer_to_0050=True)
        p_v2 = sim_plan_v2(d5, self.price_lookup, self.multi_signals["S6"], self.div_map, self.etf_set, transfer_to_0050=True)
        p_v3 = sim_plan_v3(d5, self.odd_data, self.price_lookup, self.div_map, transfer_to_0050=True)
        p_v1_pure = sim_plan_v1(d5, self.price_lookup, self.div_map, self.active_rank_map, self.etf_set, transfer_to_0050=False)
        p_v2_pure = sim_plan_v2(d5, self.price_lookup, self.multi_signals["S6"], self.div_map, self.etf_set, transfer_to_0050=False)
        p_v3_pure = sim_plan_v3(d5, self.odd_data, self.price_lookup, self.div_map, transfer_to_0050=False)
        return {
            "window": {"start": d5[0], "end": d5[-1], "days": len(d5)},
            "capital_rule": {"initial_capital": 60_000, "weekly_injection": 5_000, "phase2_threshold": 500_000, "profit_transfer_pct": 30},
            "items": {
                "plan_v1": {"id": "plan_v1", "base_plan": "plan_v1", "mode_tag": "30%轉0050 (舊)", "name": "版本一 (轉0050)", "desc": "強多突破/拉回/箱型/現金防守 + 已實現淨利30%轉0050", "color": "#38bdf8", "group": "6萬計畫版(轉0050)", **p_v1},
                "plan_v1_pure": {"id": "plan_v1_pure", "base_plan": "plan_v1", "mode_tag": "純策略複利 (新)", "name": "版本一 (不轉0050)", "desc": "四態自動決策＋三段煞車，獲利全數留存原策略複利", "color": "#0284c7", "group": "6萬計畫版(不轉0050)", **p_v1_pure},
                "plan_v2": {"id": "plan_v2", "base_plan": "plan_v2", "mode_tag": "30%轉0050 (舊)", "name": "版本二 (轉0050)", "desc": "多頭S6_O2/盤整減碼/空頭買0050 + 50萬後月淨增額30%轉0050", "color": "#f43f5e", "group": "6萬計畫版(轉0050)", **p_v2},
                "plan_v2_pure": {"id": "plan_v2_pure", "base_plan": "plan_v2", "mode_tag": "純策略複利 (新)", "name": "版本二 (不轉0050)", "desc": "S6_O2主力＋空頭防禦，獲利全數留存原策略複利", "color": "#e11d48", "group": "6萬計畫版(不轉0050)", **p_v2_pure},
                "plan_v3": {"id": "plan_v3", "base_plan": "plan_v3", "mode_tag": "30%轉0050 (舊)", "name": "版本三 (轉0050)", "desc": "盤後零股動能 + MDD-15%轉0050 + 50萬後月淨獲利30%轉0050", "color": "#facc15", "group": "6萬計畫版(轉0050)", **p_v3},
                "plan_v3_pure": {"id": "plan_v3_pure", "base_plan": "plan_v3", "mode_tag": "純策略複利 (新)", "name": "版本三 (不轉0050)", "desc": "盤後零股動能＋MDD-15%防禦，獲利全數留存原策略複利", "color": "#22c55e", "group": "6萬計畫版(不轉0050)", **p_v3_pure},
                "0050_60k": {"id": "0050_60k", "mode_tag": "大盤基準", "name": "台灣50 (0050含息・6萬起)", "desc": "初始6萬＋每週5千全數買入0050含息再投入對照", "color": "#ffffff", "group": "6萬基準", **p_0050},
                "twii_60k": {"id": "twii_60k", "mode_tag": "大盤基準", "name": "股市大盤 (^TWII・6萬起)", "desc": "初始6萬＋每週5千買入加權指數對照", "color": "#94a3b8", "group": "6萬基準", **p_twii},
            },
        }

    def _compute_deep_risk(
        self,
        item_id: str,
        name: str,
        color: str,
        curve_10y: List[Dict[str, Any]],
        roll_6m_sm: Optional[Dict[str, Any]] = None,
        roll_3m_sm: Optional[Dict[str, Any]] = None,
        roll_1m_sm: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        dates = [c["date"] for c in curve_10y]
        eq = [float(c["equity"]) for c in curve_10y]
        contrib = [float(c["contributed"]) for c in curve_10y]
        roi = [(e - cb) / cb * 100.0 if cb > 0 else 0.0 for e, cb in zip(eq, contrib)]

        nav = [1.0]
        for i in range(1, len(eq)):
            inj = contrib[i] - contrib[i - 1]
            r = (eq[i] - inj - eq[i - 1]) / eq[i - 1] if eq[i - 1] > 0 else 0.0
            nav.append(nav[-1] * (1.0 + r))

        peak_val = nav[0]
        peak_i = 0
        mdd_val = 0.0
        mdd_peak_i = 0
        mdd_trough_i = 0
        dd_list = []
        uw = 0
        max_uw = 0
        for i, nv in enumerate(nav):
            if nv >= peak_val:
                peak_val = nv
                peak_i = i
            dd = (nv / peak_val - 1.0) * 100.0 if peak_val > 0 else 0.0
            dd_list.append(dd)
            if dd < mdd_val:
                mdd_val = dd
                mdd_peak_i = peak_i
                mdd_trough_i = i
            if dd < -0.01:
                uw += 1
                if uw > max_uw:
                    max_uw = uw
            else:
                uw = 0

        rec_date = "尚未創新高"
        rec_days = -1
        target_peak = nav[mdd_peak_i]
        for j in range(mdd_trough_i + 1, len(nav)):
            if nav[j] >= target_peak:
                rec_date = dates[j]
                rec_days = j - mdd_peak_i
                break

        below_cost_pct = round(sum(1 for e, cb in zip(eq, contrib) if e < cb) / max(len(eq), 1) * 100.0, 1)
        worst_roi_i = min(range(len(roi)), key=lambda i: roi[i]) if roi else 0
        dd20_pct = round(sum(1 for d in dd_list if d <= -20.0) / max(len(dd_list), 1) * 100.0, 1)
        dd30_pct = round(sum(1 for d in dd_list if d <= -30.0) / max(len(dd_list), 1) * 100.0, 1)

        yr_twr: Dict[str, float] = {}
        for y in sorted(set(d[:4] for d in dates)):
            idxs = [i for i, d in enumerate(dates) if d[:4] == y]
            if len(idxs) >= 2 and nav[idxs[0]] > 0:
                yr_twr[y] = round((nav[idxs[-1]] / nav[idxs[0]] - 1.0) * 100.0, 1)

        return {
            "id": item_id,
            "name": name,
            "color": color,
            "final_equity": round(eq[-1], 0) if eq else 0.0,
            "contributed": round(contrib[-1], 0) if contrib else 0.0,
            "roi_10y_pct": round(roi[-1], 2) if roi else 0.0,
            "mdd_pct": round(mdd_val, 2),
            "mdd_peak_date": dates[mdd_peak_i] if dates else "",
            "mdd_trough_date": dates[mdd_trough_i] if dates else "",
            "mdd_rec_date": rec_date,
            "mdd_rec_days": rec_days,
            "max_underwater_days": max_uw,
            "max_underwater_months": round(max_uw / 21.0, 1),
            "below_cost_days_pct": below_cost_pct,
            "worst_roi_on_cost_pct": round(roi[worst_roi_i], 2) if roi else 0.0,
            "worst_roi_date": dates[worst_roi_i] if dates else "",
            "dd_le_20_pct": dd20_pct,
            "dd_le_30_pct": dd30_pct,
            "annual_twr": yr_twr,
            "roll_6m_avg_roi": roll_6m_sm["avg_roi_pct"] if roll_6m_sm else None,
            "roll_6m_pos_rate": roll_6m_sm["positive_rate_pct"] if roll_6m_sm else None,
            "roll_6m_worst_roi": roll_6m_sm["worst_roi_pct"] if roll_6m_sm else None,
            "roll_6m_avg_mdd": roll_6m_sm["avg_mdd_pct"] if roll_6m_sm else None,
            "roll_3m_avg_roi": roll_3m_sm["avg_roi_pct"] if roll_3m_sm else None,
            "roll_3m_worst_roi": roll_3m_sm["worst_roi_pct"] if roll_3m_sm else None,
            "roll_1m_avg_roi": roll_1m_sm["avg_roi_pct"] if roll_1m_sm else None,
            "roll_1m_pos_rate": roll_1m_sm["positive_rate_pct"] if roll_1m_sm else None,
        }

    def _build_s6_o2_v2(self, twii_refs: Dict[str, Any]) -> Dict[str, Any]:
        specs = [
            {
                "id": "s6_o2_stop15",
                "name": "S6_O2 新版 (-15%收盤停損)",
                "color": "#22c55e",
                "hard_stop": 0.15,
                "park_0050": False,
                "bias_tp_pct": 0.18,
            },
            {
                "id": "s6_o2_opt_a",
                "name": "S6_O2 方案A (停泊0050・穩健)",
                "color": "#38bdf8",
                "hard_stop": 0.15,
                "park_0050": True,
                "bias_tp_pct": 0.18,
            },
            {
                "id": "s6_o2_opt_c",
                "name": "S6_O2 方案C (停泊0050+取消乖離停利・翻倍)",
                "color": "#f59e0b",
                "hard_stop": 0.15,
                "park_0050": True,
                "bias_tp_pct": None,
            },
        ]
        out_items: Dict[str, Any] = {}
        risk_assessment: List[Dict[str, Any]] = []

        # 0050 10Y benchmark for deep risk table
        bm_0050_10y = sim_benchmark_dca(self.dates_10y, self.price_lookup, self.div_map, "0050")
        risk_assessment.append(
            self._compute_deep_risk("0050", "台灣50 (0050含息)", "#ffffff", bm_0050_10y["curve"])
        )

        for sp in specs:
            def _run(
                dlist: List[str],
                hs=sp["hard_stop"],
                p50=sp["park_0050"],
                btp=sp["bias_tp_pct"],
            ) -> Dict[str, Any]:
                r = sim_multi_strategy_dca(
                    dlist, "S6", "O2", self.price_lookup, self.multi_signals["S6"],
                    self.regime_by_date, self.div_map, self.etf_set, self.market_map,
                    None, bear_filter=False, hard_stop_pct=hs, crash_pause_dates=None,
                    park_0050=p50, bias_tp_pct=btp,
                )
                r.pop("symbol_stats", None)
                return r

            def _run_roll(windows: List[Dict[str, Any]], mkey: str, thr: float) -> Dict[str, Any]:
                rds = []
                for idx, w in enumerate(windows):
                    r = _run(w["dates"])
                    m = r["metrics"]
                    tw_ret, trd = self._classify_window_trend(w["dates"], thr)
                    bm_roi = twii_refs[mkey][idx]["roi_on_cost_pct"]
                    rds.append({
                        "round_id": w["round_id"], "label": w["label"],
                        "start": w["start"], "end": w["end"],
                        "twii_ret_pct": tw_ret, "trend": trd, **m,
                        "beat_twii": m["roi_on_cost_pct"] > bm_roi,
                    })
                rois = [x["roi_on_cost_pct"] for x in rds]
                mdds = [x["mdd_pct"] for x in rds]
                beats = sum(1 for x in rds if x["beat_twii"])
                sm = {
                    "rounds_count": len(rds),
                    "avg_roi_pct": round(sum(rois) / len(rois), 2) if rds else 0.0,
                    "positive_rate_pct": round(sum(1 for r in rois if r > 0) / len(rois) * 100.0, 1) if rds else 0.0,
                    "beat_twii_rate_pct": round(beats / len(rds) * 100.0, 1) if rds else 0.0,
                    "best_roi_pct": round(max(rois), 2) if rds else 0.0,
                    "worst_roi_pct": round(min(rois), 2) if rds else 0.0,
                    "avg_mdd_pct": round(sum(mdds) / len(mdds), 2) if rds else 0.0,
                }
                return {"summary": sm, "rounds": rds}

            r_10y = _run(self.dates_10y)
            r_6m = _run_roll(self.rolling_6m_windows, "rolling_6m", 3.0)
            r_3m = _run_roll(self.rolling_3m_windows, "rolling_3m", 3.0)
            r_1m = _run_roll(self.rolling_1m_windows, "rolling_1m", 2.0)

            out_items[sp["id"]] = {
                "id": sp["id"],
                "name": sp["name"],
                "group": "S6_O2 優化新版",
                "color": sp["color"],
                "modes": {
                    "10y": r_10y,
                    "5y": _run(self.dates_5y),
                    "3y": _run(self.dates_3y),
                    "1y": _run(self.dates_1y),
                    "rolling_6m": r_6m,
                    "rolling_3m": r_3m,
                    "rolling_1m": r_1m,
                },
            }
            risk_assessment.append(
                self._compute_deep_risk(
                    sp["id"], sp["name"], sp["color"], r_10y["curve"],
                    r_6m["summary"], r_3m["summary"], r_1m["summary"],
                )
            )
        return {"items": out_items, "risk_assessment": risk_assessment}

        return payload


ENGINE = UnifiedResearchEngine()
