"""
自動操盤戰略研究 — 全域設定與常數
統一資金模型：初始 NT$ 100,000 + 每週投入 NT$ 5,000
"""
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent.parent  # auto-strategy-research
ANTIGRAVITY_DIR = BASE_DIR.parent

DATA_STORE_DIR = BASE_DIR / "backend" / "data_store"
RESULTS_DIR = DATA_STORE_DIR / "results"
DATA_STORE_DIR.mkdir(parents=True, exist_ok=True)
RESULTS_DIR.mkdir(parents=True, exist_ok=True)

# 既有四大專案資料路徑
ACTIVE_PARQUET_DIR = ANTIGRAVITY_DIR / "tw-active-growth-platform" / "backend" / "data_store" / "parquet"
BACKTEST_PARQUET_DIR = ANTIGRAVITY_DIR / "tw-backtest-platform" / "backend" / "data_store" / "parquet"
ODD_LOT_SCRIPT = ANTIGRAVITY_DIR / "Stock" / "scraper" / "run_backtest_5y.py"
US_TW_SCRIPT = ANTIGRAVITY_DIR / "Stock" / "us-tw-political-swing" / "scraper" / "run_backtest_5y.py"

# 統一資金流參數
INITIAL_CAPITAL = 100_000.0
WEEKLY_INJECTION = 5_000.0

# 交易成本參數 (台股實戰)
FEE_RATE = 0.001425 * 0.28  # 28折電子下單手續費
ODD_LOT_FEE_RATE = 0.001425 * 0.60  # 零股6折手續費
TAX_STOCK = 0.003
TAX_ETF = 0.001
SLIPPAGE_RATE = 0.001

# 10 年統一回測區間
BACKTEST_START = "2016-11-30"
BACKTEST_END = "2026-11-30"

# 美台政商波段 14 檔供應鏈定義 (與原網站完全一致)
US_TW_UNIVERSE = [
    {"sym": "2330", "name": "台積電", "market": "TWSE", "mod": "M1", "theme": "AI 算力與先進封裝", "tier": "直接供應"},
    {"sym": "3711", "name": "日月光投控", "market": "TWSE", "mod": "M1", "theme": "AI 算力與先進封裝", "tier": "直接供應"},
    {"sym": "2382", "name": "廣達", "market": "TWSE", "mod": "M1", "theme": "AI 算力與先進封裝", "tier": "直接供應"},
    {"sym": "2059", "name": "川湖", "market": "TWSE", "mod": "M1", "theme": "AI 算力與先進封裝", "tier": "直接供應"},
    {"sym": "1519", "name": "華城", "market": "TWSE", "mod": "M2", "theme": "美國電網與 AI 供電", "tier": "直接供應"},
    {"sym": "1503", "name": "士電", "market": "TWSE", "mod": "M2", "theme": "美國電網與 AI 供電", "tier": "間接受惠"},
    {"sym": "1513", "name": "中興電", "market": "TWSE", "mod": "M2", "theme": "美國電網與 AI 供電", "tier": "間接受惠"},
    {"sym": "1514", "name": "亞力", "market": "TWSE", "mod": "M2", "theme": "美國電網與 AI 供電", "tier": "間接受惠"},
    {"sym": "2634", "name": "漢翔", "market": "TWSE", "mod": "M3", "theme": "國防航太與軍售", "tier": "直接供應"},
    {"sym": "6829", "name": "千附精密", "market": "TPEX", "mod": "M3", "theme": "國防航太與軍售", "tier": "直接供應"},
    {"sym": "8033", "name": "雷虎", "market": "TWSE", "mod": "M3", "theme": "國防航太與軍售", "tier": "間接受惠"},
    {"sym": "3680", "name": "家登", "market": "TPEX", "mod": "M4", "theme": "美國本土晶圓廠與設備", "tier": "直接供應"},
    {"sym": "2404", "name": "漢唐", "market": "TWSE", "mod": "M4", "theme": "美國本土晶圓廠與設備", "tier": "直接供應"},
    {"sym": "6196", "name": "帆宣", "market": "TWSE", "mod": "M4", "theme": "美國本土晶圓廠與設備", "tier": "直接供應"},
]
