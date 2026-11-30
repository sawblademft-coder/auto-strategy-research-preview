"""
統一真實歷史資料載入器
- 讀取本地 Parquet 真實歷史資料庫 (160 檔台股 + ^TWII + 0050)
- 自動補齊盤後零股與美台政商波段中未在 Parquet 的 7 檔真實 Yahoo Finance 歷史日K與除權息事件，並快取於 data_store/yahoo_extra.json
- 嚴禁任何假資料或 Mock Data
"""
import hashlib
import json
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from app.config import ACTIVE_PARQUET_DIR, DATA_STORE_DIR

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}

EXTRA_SYMBOLS = [
    ("00631L", "元大台灣50正2", "TWSE", True),
    ("1760", "寶齡富錦", "TWSE", False),
    ("4743", "合一", "TPEX", False),
    ("6269", "台郡", "TWSE", False),
    ("2634", "漢翔", "TWSE", False),
    ("6829", "千附精密", "TPEX", False),
    ("8033", "雷虎", "TWSE", False),
]


def _fetch_yahoo_one(sym: str, market: str) -> Dict[str, Any]:
    suffix = ".TWO" if market == "TPEX" else ".TW"
    candidates = [f"{sym}{suffix}", f"{sym}.TW" if suffix == ".TWO" else f"{sym}.TWO"]
    raw_bytes = b""
    used_ticker = ""
    for ysym in candidates:
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ysym}?range=7y&interval=1d&events=div,splits"
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw_bytes = resp.read()
            used_ticker = ysym
            break
        except Exception:
            continue
    if not raw_bytes:
        raise RuntimeError(f"無法從 Yahoo Finance 取得 {sym} 真實歷史資料")

    data = json.loads(raw_bytes.decode("utf-8"))
    res = data["chart"]["result"][0]
    ts_list = res["timestamp"]
    quote = res["indicators"]["quote"][0]
    adj_list = (res["indicators"].get("adjclose") or [{}])[0].get("adjclose") or quote["close"]

    events = res.get("events") or {}
    div_by_date: Dict[str, float] = {}
    for ev in (events.get("dividends") or {}).values():
        dt_str = datetime.fromtimestamp(ev["date"], timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
        div_by_date[dt_str] = div_by_date.get(dt_str, 0.0) + float(ev.get("amount", 0.0))

    split_by_date: Dict[str, float] = {}
    for ev in (events.get("splits") or {}).values():
        dt_str = datetime.fromtimestamp(ev["date"], timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
        num = float(ev.get("numerator", 1.0))
        den = float(ev.get("denominator", 1.0))
        if den > 0 and num > 0:
            split_by_date[dt_str] = split_by_date.get(dt_str, 1.0) * (num / den)

    tpe = timezone(timedelta(hours=8))
    bars = []
    seen = set()
    for i, ts in enumerate(ts_list):
        c = quote["close"][i]
        o = quote["open"][i]
        h = quote["high"][i]
        l = quote["low"][i]
        v = quote["volume"][i]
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
            "cash_dividend": div_by_date.get(dt, 0.0),
            "split_ratio": split_by_date.get(dt, 1.0),
        })

    return {
        "symbol": sym,
        "yahoo_ticker": used_ticker,
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "bars": bars,
    }


def ensure_extra_yahoo_cache(force: bool = False) -> Dict[str, Any]:
    cache_path = DATA_STORE_DIR / "yahoo_extra.json"
    if cache_path.exists() and not force:
        with open(cache_path, "r", encoding="utf-8") as f:
            return json.load(f)

    out: Dict[str, Any] = {
        "fetched_at": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
        "symbols": {},
    }
    for sym, name, market, is_etf in EXTRA_SYMBOLS:
        item = _fetch_yahoo_one(sym, market)
        item["name"] = name
        item["market"] = market
        item["is_etf"] = is_etf
        out["symbols"][sym] = item

    with open(cache_path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)
    return out


def load_unified_market_data() -> Dict[str, Any]:
    """載入完整真實市場資料 (Parquet 160檔 + Yahoo 補齊 7 檔)"""
    instruments = pd.read_parquet(ACTIVE_PARQUET_DIR / "instruments.parquet")
    prices_df = pd.read_parquet(ACTIVE_PARQUET_DIR / "daily_prices.parquet")
    events_df = pd.read_parquet(ACTIVE_PARQUET_DIR / "corporate_events.parquet")
    fin_df = pd.read_parquet(ACTIVE_PARQUET_DIR / "financial_reports.parquet")
    inst_df = pd.read_parquet(ACTIVE_PARQUET_DIR / "institutional_flows.parquet")
    val_path = ACTIVE_PARQUET_DIR / "daily_valuation.parquet"
    val_df = pd.read_parquet(val_path) if val_path.exists() else pd.DataFrame()

    extra = ensure_extra_yahoo_cache(force=False)
    extra_rows = []
    extra_events = []
    extra_inst = []
    for sym, info in extra["symbols"].items():
        if sym in set(prices_df["symbol"].unique()):
            continue
        extra_inst.append({
            "symbol": sym,
            "name": info["name"],
            "market": info["market"],
            "is_etf": info["is_etf"],
        })
        for b in info["bars"]:
            extra_rows.append({
                "date": b["date"],
                "symbol": sym,
                "open": b["open"],
                "high": b["high"],
                "low": b["low"],
                "close": b["close"],
                "adj_close": b["adj_close"],
                "volume": b["volume"],
            })
            if b["cash_dividend"] > 0 or b["split_ratio"] != 1.0:
                extra_events.append({
                    "date": b["date"],
                    "symbol": sym,
                    "cash_dividend": b["cash_dividend"],
                    "split_ratio": b["split_ratio"],
                })

    if extra_rows:
        prices_df = pd.concat([prices_df, pd.DataFrame(extra_rows)], ignore_index=True)
    if extra_events:
        events_df = pd.concat([events_df, pd.DataFrame(extra_events)], ignore_index=True)
    if extra_inst:
        instruments = pd.concat([instruments, pd.DataFrame(extra_inst)], ignore_index=True)

    return {
        "instruments": instruments,
        "prices": prices_df,
        "events": events_df,
        "financials": fin_df,
        "inst_flows": inst_df,
        "valuation": val_df,
        "extra_meta": {
            sym: {"yahoo_ticker": info["yahoo_ticker"], "sha256": info["sha256"], "bars": len(info["bars"])}
            for sym, info in extra["symbols"].items()
        },
    }
