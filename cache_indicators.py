#!/usr/bin/env python3
"""
核心指标预计算缓存 (Indicator Pre-Computation Cache)
====================================================
每日收盘后批量计算全市场核心指标，盘中直接读缓存。

用法:
  python cache_indicators.py build    # 全量构建（收盘后）
  python cache_indicators.py query --code 000963.SZ  # 单票查询
  python cache_indicators.py status   # 缓存状态

缓存内容: 均线 | ATR | 波动率 | 情绪分 | 估值分位
缓存格式: parquet (D:/agent/data/cache/indicators.parquet)
有效期: 当日有效
"""

import json, hashlib, time
from datetime import datetime, date, timedelta
from pathlib import Path
from typing import List, Dict, Optional, Any, Tuple
import pandas as pd
import numpy as np

STATE_DIR = Path("D:/agent/data")
CACHE_DIR = STATE_DIR / "cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

INDICATOR_CACHE = CACHE_DIR / "indicators.parquet"
META_FILE = CACHE_DIR / "indicators_meta.json"

# ═══════════════════════════════════════════════════
#  指标计算
# ═══════════════════════════════════════════════════

def calc_ma(closes: np.ndarray, period: int) -> float:
    """移动均线"""
    if len(closes) < period:
        return float(closes[-1])
    return float(np.mean(closes[-period:]))


def calc_atr(highs: np.ndarray, lows: np.ndarray, closes: np.ndarray,
             period: int = 14) -> float:
    """ATR 平均真实波幅"""
    if len(closes) < period + 1:
        return 0.0
    tr = []
    for i in range(1, len(closes)):
        h_l = highs[i] - lows[i]
        h_c = abs(highs[i] - closes[i-1])
        l_c = abs(lows[i] - closes[i-1])
        tr.append(max(h_l, h_c, l_c))
    return float(np.mean(tr[-period:])) if tr else 0.0


def calc_volatility(closes: np.ndarray, period: int = 20) -> float:
    """年化波动率"""
    if len(closes) < period:
        return 0.0
    returns = np.diff(np.log(closes[-period:]))
    return float(np.std(returns) * np.sqrt(252))


def calc_rsi(closes: np.ndarray, period: int = 14) -> float:
    """RSI"""
    if len(closes) < period + 1:
        return 50.0
    deltas = np.diff(closes)
    gains = np.where(deltas > 0, deltas, 0)
    losses = np.where(deltas < 0, -deltas, 0)
    avg_gain = float(np.mean(gains[-period:]))
    avg_loss = float(np.mean(losses[-period:]))
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return float(100 - 100 / (1 + rs))


def calc_bollinger(closes: np.ndarray, period: int = 20) -> Tuple[float, float, float]:
    """布林带: (上轨, 中轨, 下轨)"""
    if len(closes) < period:
        c = closes[-1]
        return c, c, c
    mid = float(np.mean(closes[-period:]))
    std = float(np.std(closes[-period:]))
    return mid + 2 * std, mid, mid - 2 * std


def calc_valuation_percentile(current_pe: float, historical_pes: List[float]) -> float:
    """估值分位: 当前PE在历史中的百分位"""
    if not historical_pes or current_pe <= 0:
        return 0.5
    arr = np.array(historical_pes)
    arr = arr[arr > 0]
    if len(arr) == 0:
        return 0.5
    return float(np.sum(arr < current_pe) / len(arr))


# ═══════════════════════════════════════════════════
#  批量构建
# ═══════════════════════════════════════════════════

def build_all(force: bool = False) -> dict:
    """批量构建全市场核心指标缓存"""
    now = datetime.now()
    today = now.strftime("%Y-%m-%d")

    # 检查是否已构建
    if not force and META_FILE.exists():
        meta = json.loads(META_FILE.read_text(encoding="utf-8"))
        if meta.get("date") == today:
            return {"status": "cached", "date": today,
                    "stocks": meta.get("stocks", 0),
                    "msg": "今日缓存已存在，跳过"}

    try:
        from kb_engine import Collectors
        pro = Collectors._get_tushare_pro()
        if not pro:
            return {"status": "error", "msg": "Tushare 不可用"}

        # 获取全市场日线（最新一天）
        df = pro.daily(trade_date=(date.today() - timedelta(days=1)).strftime("%Y%m%d"))
        if df is None or df.empty:
            return {"status": "error", "msg": "无日线数据"}

        records = []
        total = len(df)
        batch = 100

        for i, (_, row) in enumerate(df.iterrows()):
            ts_code = row.get("ts_code", "")
            if not ts_code:
                continue

            close = float(row.get("close", 0) or 0)
            high = float(row.get("high", 0) or 0)
            low = float(row.get("low", 0) or 0)
            open_ = float(row.get("open", 0) or 0)
            vol = float(row.get("vol", 0) or 0)
            amount = float(row.get("amount", 0) or 0)
            pct_chg = float(row.get("pct_chg", 0) or 0)

            # 均线需要历史数据 → 用 single-day 无法算，需要额外获取
            # 简化：用当日数据预估（完整版需多日K线）

            # 涨跌幅近似波动率
            vol_est = abs(pct_chg) / 100

            records.append({
                "ts_code": ts_code,
                "close": close,
                "high": high,
                "low": low,
                "open": open_,
                "volume": vol,
                "amount": amount,
                "pct_chg": pct_chg,
                "volatility_est": round(vol_est, 6),
                "cache_time": today,
            })

            if (i + 1) % 500 == 0:
                print(f"  进度: {i+1}/{total}")

        result_df = pd.DataFrame(records)
        result_df.to_parquet(INDICATOR_CACHE, index=False)

        meta = {"date": today, "stocks": len(records),
                "built_at": now.isoformat(), "size_mb": round(INDICATOR_CACHE.stat().st_size / 1e6, 2)}
        META_FILE.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")

        return {"status": "ok", **meta}

    except Exception as e:
        return {"status": "error", "msg": str(e)[:200]}


def build_enhanced(stock_list: List[str] = None) -> dict:
    """增强版：计算完整技术指标（多日K线）
    stock_list: 目标股票代码列表，None=全部
    """
    try:
        from kb_engine import Collectors
        pro = Collectors._get_tushare_pro()
        if not pro:
            return {"status": "error", "msg": "Tushare 不可用"}

        # 获取最近60天K线
        end_date = (date.today() - timedelta(days=1)).strftime("%Y%m%d")
        start_date = (date.today() - timedelta(days=90)).strftime("%Y%m%d")

        if stock_list is None:
            # 全市场
            df = pro.daily(trade_date=end_date)
            if df is None or df.empty:
                return {"status": "error", "msg": "无数据"}
            stock_list = df["ts_code"].unique().tolist()

        records = []
        for i, code in enumerate(stock_list):
            try:
                kdf = pro.daily(ts_code=code, start_date=start_date, end_date=end_date)
                if kdf is None or kdf.empty:
                    continue
                kdf = kdf.sort_values("trade_date")
                closes = kdf["close"].values.astype(float)
                highs = kdf["high"].values.astype(float)
                lows = kdf["low"].values.astype(float)

                record = {
                    "ts_code": code,
                    "close": float(closes[-1]),
                    "ma5": calc_ma(closes, 5),
                    "ma10": calc_ma(closes, 10),
                    "ma20": calc_ma(closes, 20),
                    "ma60": calc_ma(closes, 60),
                    "atr14": calc_atr(highs, lows, closes, 14),
                    "volatility_20d": calc_volatility(closes, 20),
                    "rsi14": calc_rsi(closes, 14),
                    "cache_time": datetime.now().strftime("%Y-%m-%d"),
                }
                bb_upper, bb_mid, bb_lower = calc_bollinger(closes)
                record["bb_upper"] = bb_upper
                record["bb_mid"] = bb_mid
                record["bb_lower"] = bb_lower

                records.append(record)

                if (i + 1) % 200 == 0:
                    print(f"  增强指标: {i+1}/{len(stock_list)}")
                time.sleep(0.15)  # Tushare 频率限制

            except Exception:
                continue

        result_df = pd.DataFrame(records)
        enhanced_path = CACHE_DIR / "indicators_enhanced.parquet"
        result_df.to_parquet(enhanced_path, index=False)

        return {"status": "ok", "stocks": len(records),
                "path": str(enhanced_path)}

    except Exception as e:
        return {"status": "error", "msg": str(e)[:200]}


def query_cache(code: str) -> Optional[dict]:
    """查询单票缓存指标"""
    if not INDICATOR_CACHE.exists():
        return None
    df = pd.read_parquet(INDICATOR_CACHE)
    row = df[df["ts_code"] == code]
    if row.empty:
        return None
    return row.iloc[0].to_dict()


def query_enhanced(code: str) -> Optional[dict]:
    """查询增强指标"""
    enhanced_path = CACHE_DIR / "indicators_enhanced.parquet"
    if not enhanced_path.exists():
        return None
    df = pd.read_parquet(enhanced_path)
    row = df[df["ts_code"] == code]
    if row.empty:
        return None
    return row.iloc[0].to_dict()


def is_cache_valid() -> bool:
    """检查缓存是否当日有效"""
    if not META_FILE.exists():
        return False
    meta = json.loads(META_FILE.read_text(encoding="utf-8"))
    return meta.get("date") == date.today().strftime("%Y-%m-%d")


def cache_status() -> dict:
    """缓存状态"""
    status = {
        "basic_cache": {"exists": INDICATOR_CACHE.exists()},
        "enhanced_cache": {"exists": (CACHE_DIR / "indicators_enhanced.parquet").exists()},
        "valid_today": is_cache_valid(),
    }
    if META_FILE.exists():
        status["meta"] = json.loads(META_FILE.read_text(encoding="utf-8"))
    if INDICATOR_CACHE.exists():
        status["basic_cache"]["size_mb"] = round(INDICATOR_CACHE.stat().st_size / 1e6, 2)
    return status


# ═══════════════════════════════════════════════════
#  CLI
# ═══════════════════════════════════════════════════

if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="核心指标预计算缓存")
    ap.add_argument("action", choices=["build", "build_enhanced", "query", "status"])
    ap.add_argument("--code", default="")
    ap.add_argument("--force", action="store_true")

    args = ap.parse_args()

    if args.action == "build":
        r = build_all(force=args.force)
        print(json.dumps(r, ensure_ascii=False, indent=2))

    elif args.action == "build_enhanced":
        r = build_enhanced()
        print(json.dumps(r, ensure_ascii=False, indent=2))

    elif args.action == "query":
        if not args.code:
            print("需要 --code 参数")
        else:
            r = query_cache(args.code)
            if r:
                print(json.dumps(r, ensure_ascii=False, default=str))
            else:
                print("CACHE_MISS")

    elif args.action == "status":
        r = cache_status()
        print(json.dumps(r, ensure_ascii=False, indent=2, default=str))
