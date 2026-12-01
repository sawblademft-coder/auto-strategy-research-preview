"""
10 年期真實歷史資料擴充管線 (2015-01-01 ~ 2026-11-30)
1. Yahoo Finance (12y): 平行抓取 167 檔 (160 Parquet 標的 + 7 檔補齊標的) 含還原權息、現金股利與分割事件
2. FinMind (2015-01-01 ~ 2020-06-01): 分批快取抓取財報、資產負債、現金流、PER/PBR 與三大法人籌碼，並與既有 2020~2026 Parquet 合併
"""
import concurrent.futures
import json
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from app.config import ACTIVE_PARQUET_DIR, ANTIGRAVITY_DIR, DATA_STORE_DIR
from app.data_loader import EXTRA_SYMBOLS

PARQUET_10Y_DIR = DATA_STORE_DIR / "parquet_10y"
PARQUET_10Y_DIR.mkdir(parents=True, exist_ok=True)
FM_CACHE_DIR = DATA_STORE_DIR / "cache_finmind_10y"
FM_CACHE_DIR.mkdir(parents=True, exist_ok=True)

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}


def _fetch_yahoo_12y(sym: str, market: str) -> Dict[str, Any]:
    if sym == "^TWII":
        candidates = ["^TWII"]
    else:
        suffix = ".TWO" if market == "TPEX" else ".TW"
        candidates = [f"{sym}{suffix}", f"{sym}.TW" if suffix == ".TWO" else f"{sym}.TWO"]

    raw_bytes = b""
    for ysym in candidates:
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(ysym)}?range=12y&interval=1d&events=div,splits"
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw_bytes = resp.read()
            break
        except Exception:
            continue
    if not raw_bytes:
        return {"symbol": sym, "bars": [], "events": []}

    data = json.loads(raw_bytes.decode("utf-8"))
    res = data["chart"]["result"][0]
    ts_list = res.get("timestamp") or []
    quote = (res.get("indicators") or {}).get("quote", [{}])[0]
    adj_list = ((res.get("indicators") or {}).get("adjclose") or [{}])[0].get("adjclose") or quote.get("close", [])

    tpe = timezone(timedelta(hours=8))
    events_out = []
    ev_raw = res.get("events") or {}
    for ev in (ev_raw.get("dividends") or {}).values():
        dt_str = datetime.fromtimestamp(ev["date"], tpe).strftime("%Y-%m-%d")
        amt = float(ev.get("amount", 0.0) or 0.0)
        if amt > 0:
            events_out.append({"symbol": sym, "event_date": dt_str, "event_type": "CASH_DIVIDEND", "value": amt})
    for ev in (ev_raw.get("splits") or {}).values():
        dt_str = datetime.fromtimestamp(ev["date"], tpe).strftime("%Y-%m-%d")
        num = float(ev.get("numerator", 1.0))
        den = float(ev.get("denominator", 1.0))
        if den > 0 and num > 0:
            events_out.append({"symbol": sym, "event_date": dt_str, "event_type": "SPLIT", "value": num / den})

    bars = []
    seen = set()
    for i, ts in enumerate(ts_list):
        c = quote["close"][i] if i < len(quote.get("close", [])) else None
        o = quote["open"][i] if i < len(quote.get("open", [])) else None
        h = quote["high"][i] if i < len(quote.get("high", [])) else None
        l = quote["low"][i] if i < len(quote.get("low", [])) else None
        v = quote["volume"][i] if i < len(quote.get("volume", [])) else None
        adj = adj_list[i] if i < len(adj_list) and adj_list[i] is not None else c
        if c is None or o is None or h is None or l is None or v is None or c <= 0 or adj is None or adj <= 0:
            continue
        dt = datetime.fromtimestamp(ts, tpe).strftime("%Y-%m-%d")
        if dt in seen:
            continue
        seen.add(dt)
        ratio = float(adj) / float(c)
        bars.append({
            "date": dt,
            "symbol": sym,
            "open": float(o),
            "high": float(h),
            "low": float(l),
            "close": float(c),
            "adj_close": float(adj),
            "adj_open": float(o) * ratio,
            "adj_high": float(h) * ratio,
            "adj_low": float(l) * ratio,
            "volume": float(v),
        })
    return {"symbol": sym, "bars": bars, "events": events_out}


def build_yahoo_10y() -> pd.DataFrame:
    inst = pd.read_parquet(ACTIVE_PARQUET_DIR / "instruments.parquet")
    extra_rows = [{"symbol": s, "name": n, "market": m, "is_etf": e} for s, n, m, e in EXTRA_SYMBOLS]
    all_inst = pd.concat([inst, pd.DataFrame(extra_rows)], ignore_index=True).drop_duplicates(subset=["symbol"])
    all_inst.to_parquet(PARQUET_10Y_DIR / "instruments.parquet", index=False)

    tasks = [(r.symbol, r.market) for r in all_inst.itertuples(index=False)]
    all_bars = []
    all_events = []
    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        for res in ex.map(lambda x: _fetch_yahoo_12y(x[0], x[1]), tasks):
            all_bars.extend(res["bars"])
            all_events.extend(res["events"])

    prices_df = pd.DataFrame(all_bars).sort_values(["symbol", "date"]).reset_index(drop=True)
    # 計算 is_limit_up / is_limit_down (與既有 Parquet 相容)
    prices_df["prev_raw_close"] = prices_df.groupby("symbol")["close"].shift(1)
    chg = (prices_df["close"] - prices_df["prev_raw_close"]) / prices_df["prev_raw_close"].replace(0, 1)
    locked = (prices_df["high"] == prices_df["low"]) & (chg.abs() >= 0.095)
    prices_df["is_limit_up"] = (locked & (chg > 0)).fillna(False)
    prices_df["is_limit_down"] = (locked & (chg < 0)).fillna(False)
    prices_df.drop(columns=["prev_raw_close"], inplace=True)

    events_df = pd.DataFrame(all_events).drop_duplicates(subset=["symbol", "event_date", "event_type"])
    prices_df.to_parquet(PARQUET_10Y_DIR / "daily_prices.parquet", index=False)
    events_df.to_parquet(PARQUET_10Y_DIR / "corporate_events.parquet", index=False)
    print(f"[Yahoo 12Y] Done in {time.time() - t0:.1f}s | symbols={prices_df['symbol'].nunique()} | rows={len(prices_df)} | min={prices_df['date'].min()} | max={prices_df['date'].max()}")
    return all_inst


def fetch_finmind_slice(dataset: str, sym: str, start_date: str = "2015-01-01", end_date: str = "2020-06-30") -> Tuple[pd.DataFrame, bool]:
    cache_file = FM_CACHE_DIR / f"{dataset}_{sym}_{start_date}_{end_date}.parquet"
    if cache_file.exists():
        return pd.read_parquet(cache_file), False

    url = (
        f"https://api.finmindtrade.com/api/v4/data"
        f"?dataset={urllib.parse.quote(dataset)}&data_id={urllib.parse.quote(sym)}"
        f"&start_date={start_date}&end_date={end_date}"
    )
    try:
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=18) as resp:
            js = json.loads(resp.read().decode("utf-8"))
        if js.get("status") == 402 or "limit" in str(js.get("msg", "")).lower():
            return pd.DataFrame(), True
        rows = js.get("data") or []
        df = pd.DataFrame(rows)
        if not df.empty:
            df.to_parquet(cache_file, index=False)
        else:
            pd.DataFrame({"_empty": [1]}).to_parquet(cache_file, index=False)
        return df, False
    except Exception as e:
        if "402" in str(e) or "429" in str(e):
            return pd.DataFrame(), True
        return pd.DataFrame(), False


def build_finmind_10y(all_inst: pd.DataFrame, batch_limit: int = 999) -> bool:
    """分批抓取 2015~2020 FinMind 資料並與既有 2020~2026 Parquet 合併"""
    bt_fetcher_dir = str(ANTIGRAVITY_DIR / "tw-backtest-platform" / "backend")
    if bt_fetcher_dir not in sys.path:
        sys.path.insert(0, bt_fetcher_dir)

    stocks = all_inst[(~all_inst["is_etf"]) & (all_inst["symbol"] != "^TWII")]["symbol"].tolist()
    datasets = [
        "TaiwanStockFinancialStatements",
        "TaiwanStockBalanceSheet",
        "TaiwanStockCashFlowsStatement",
        "TaiwanStockPER",
        "TaiwanStockInstitutionalInvestorsBuySell",
    ]
    fetched_calls = 0
    rate_limited = False
    for sym in stocks:
        for ds in datasets:
            cache_file = FM_CACHE_DIR / f"{ds}_{sym}_2015-01-01_2020-06-30.parquet"
            if cache_file.exists():
                continue
            if fetched_calls >= batch_limit:
                print(f"[FinMind] Reached batch_limit={batch_limit}, pausing.")
                rate_limited = True
                break
            _, rl = fetch_finmind_slice(ds, sym, "2015-01-01", "2020-06-30")
            fetched_calls += 1
            if rl:
                print(f"[FinMind] Hit rate limit after {fetched_calls} calls at {sym} {ds}.")
                rate_limited = True
                break
            time.sleep(0.05)
        if rate_limited:
            break

    # 合併既有 2020~2026 Parquet 與快取中的 2015~2020 資料
    def _load_cache_df(ds: str, sym: str) -> pd.DataFrame:
        p = FM_CACHE_DIR / f"{ds}_{sym}_2015-01-01_2020-06-30.parquet"
        if not p.exists():
            return pd.DataFrame()
        df = pd.read_parquet(p)
        return pd.DataFrame() if "_empty" in df.columns else df

    # 1. daily_valuation (PER / PBR)
    old_val = pd.read_parquet(ACTIVE_PARQUET_DIR / "daily_valuation.parquet")
    val_frames = [old_val]
    for sym in stocks:
        d = _load_cache_df("TaiwanStockPER", sym)
        if not d.empty and "date" in d.columns:
            sub = pd.DataFrame({
                "date": d["date"].astype(str),
                "symbol": sym,
                "pe": pd.to_numeric(d.get("PER"), errors="coerce"),
                "pb": pd.to_numeric(d.get("PBR"), errors="coerce"),
            })
            val_frames.append(sub)
    val_10y = pd.concat(val_frames, ignore_index=True).drop_duplicates(subset=["date", "symbol"]).sort_values(["symbol", "date"])
    val_10y.to_parquet(PARQUET_10Y_DIR / "daily_valuation.parquet", index=False)

    # 2. institutional_flows (外資 / 投信 / 自營)
    old_inst = pd.read_parquet(ACTIVE_PARQUET_DIR / "institutional_flows.parquet")
    inst_frames = [old_inst]
    for sym in stocks:
        d = _load_cache_df("TaiwanStockInstitutionalInvestorsBuySell", sym)
        if not d.empty and "date" in d.columns:
            d["net"] = pd.to_numeric(d["buy"], errors="coerce").fillna(0) - pd.to_numeric(d["sell"], errors="coerce").fillna(0)
            piv = d.pivot_table(index="date", columns="name", values="net", aggfunc="sum").reset_index()
            sub = pd.DataFrame({
                "date": piv["date"].astype(str),
                "symbol": sym,
                "foreign_net_shares": piv.get("Foreign_Investor", 0.0),
                "trust_net_shares": piv.get("Investment_Trust", 0.0),
                "dealer_net_shares": piv.get("Dealer_self", 0.0),
            })
            inst_frames.append(sub)
    inst_10y = pd.concat(inst_frames, ignore_index=True).drop_duplicates(subset=["date", "symbol"]).sort_values(["symbol", "date"])
    inst_10y.to_parquet(PARQUET_10Y_DIR / "institutional_flows.parquet", index=False)

    # 3. financial_reports (EPS, op_margin, roe, debt_ratio, current_ratio, ocf, announce_date)
    old_fin = pd.read_parquet(ACTIVE_PARQUET_DIR / "financial_reports.parquet")
    fin_frames = [old_fin]
    for sym in stocks:
        is_df = _load_cache_df("TaiwanStockFinancialStatements", sym)
        bs_df = _load_cache_df("TaiwanStockBalanceSheet", sym)
        cf_df = _load_cache_df("TaiwanStockCashFlowsStatement", sym)
        if is_df.empty:
            continue
        for dt_str, grp in is_df.groupby("date"):
            kv = dict(zip(grp["type"], pd.to_numeric(grp["value"], errors="coerce")))
            eps = kv.get("EPS")
            rev = kv.get("Revenue")
            op_inc = kv.get("OperatingIncome")
            ni = kv.get("IncomeAfterTaxes")
            op_margin = (op_inc / rev * 100.0) if (rev and rev > 0 and op_inc is not None) else None

            roe = debt_ratio = current_ratio = ocf = None
            if not bs_df.empty:
                bg = bs_df[bs_df["date"] == dt_str]
                if not bg.empty:
                    bkv = dict(zip(bg["type"], pd.to_numeric(bg["value"], errors="coerce")))
                    eq = bkv.get("Equity") or bkv.get("TotalEquity")
                    liab = bkv.get("Liabilities")
                    assets = bkv.get("TotalAssets")
                    ca = bkv.get("CurrentAssets")
                    cl = bkv.get("CurrentLiabilities")
                    if ni is not None and eq and eq > 0:
                        roe = ni / eq * 100.0
                    if liab is not None and assets and assets > 0:
                        debt_ratio = liab / assets * 100.0
                    if ca is not None and cl and cl > 0:
                        current_ratio = ca / cl * 100.0
            if not cf_df.empty:
                cg = cf_df[cf_df["date"] == dt_str]
                if not cg.empty:
                    ckv = dict(zip(cg["type"], pd.to_numeric(cg["value"], errors="coerce")))
                    ocf = ckv.get("CashFlowsFromOperatingActivities")

            # 保守 Point-in-Time 公告日：季底後 45 天 (年報 90 天)
            d_obj = datetime.strptime(str(dt_str), "%Y-%m-%d")
            lag = 90 if d_obj.month == 12 else 45
            ann_dt = (d_obj + timedelta(days=lag)).strftime("%Y-%m-%d")
            fin_frames.append(pd.DataFrame([{
                "symbol": sym,
                "period_end": str(dt_str),
                "disclosure_date": ann_dt,
                "eps": eps,
                "op_margin": op_margin,
                "roe": roe,
                "debt_ratio": debt_ratio,
                "current_ratio": current_ratio,
                "ocf": ocf,
            }]))
    fin_10y = pd.concat(fin_frames, ignore_index=True).drop_duplicates(subset=["symbol", "period_end"]).sort_values(["symbol", "period_end"])
    fin_10y.to_parquet(PARQUET_10Y_DIR / "financial_reports.parquet", index=False)
    print(f"[FinMind 10Y] calls={fetched_calls}, rate_limited={rate_limited} | val={len(val_10y)}, inst={len(inst_10y)}, fin={len(fin_10y)}")
    return not rate_limited


if __name__ == "__main__":
    inst_df = build_yahoo_10y()
    done = build_finmind_10y(inst_df)
    print("ALL 10Y DATA COMPLETE:", done)
