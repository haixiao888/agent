#!/usr/bin/env python3
"""
Tushare Pro 全市场数据批量同步脚本
- 日线行情：全A股每日OHLCV
- 基础财务：每股指标、成长能力、盈利能力、偿债能力
- 行业概念：申万行业分类 + 同花顺概念板块成分股
每日 21:30 由 cron 触发
"""

import os, sys, json, time, re
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import tushare as ts

# ── 配置 ──────────────────────────────────────────
DATA_DIR = Path("D:/agent/data/tushare")
STOCKS_FILE = DATA_DIR / "stock_basic.parquet"
DAILY_DIR = DATA_DIR / "daily"
FINANCIAL_DIR = DATA_DIR / "financial"
INDUSTRY_DIR = DATA_DIR / "industry"
CONCEPT_DIR = DATA_DIR / "concept"
LOG_FILE = DATA_DIR / "sync.log"

# 创建目录
for d in [DATA_DIR, DAILY_DIR, FINANCIAL_DIR, INDUSTRY_DIR, CONCEPT_DIR]:
    d.mkdir(parents=True, exist_ok=True)


def log(msg: str):
    ts_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts_str}] {msg}"
    print(line)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def get_token() -> str:
    """从环境变量或 .env 文件获取 token"""
    token = os.environ.get("TUSHARE_TOKEN", "")
    if token:
        return token.strip()
    # 尝试读取 .env（Hermes .env 优先——此 token 验证可用）
    env_files = [
        Path.home() / ".hermes" / ".env",
        Path("D:/agent/TradingAgents-CN/.env"),
    ]
    for env_file in env_files:
        if env_file.exists():
            with open(env_file, encoding="utf-8") as fh:
                for line in fh:
                    if "TUSHARE_TOKEN" in line and not line.strip().startswith("#"):
                        val = line.split("=", 1)[1].strip()
                        val = re.sub(r'[\s\"\'\u200b\u200c\u2060]+', '', val)
                        return val
    raise RuntimeError("TUSHARE_TOKEN 未找到，请在 .env 或环境变量中设置")


def init_pro() -> ts.pro_api:
    token = get_token()
    log(f"Tushare 连接中... (token: {token[:8]}...{token[-6:]})")
    pro = ts.pro_api(token=token)
    return pro


# ═══════════════════════════════════════════════════
#  模块1：全市场日线行情
# ═══════════════════════════════════════════════════

def sync_stock_basic(pro: ts.pro_api) -> pd.DataFrame:
    """同步股票基础信息（作为日线的索引）"""
    log("同步股票基础信息...")
    df = pro.stock_basic(
        exchange="",
        list_status="L",
        fields="ts_code,symbol,name,area,industry,market,list_date"
    )
    if df is None or df.empty:
        log("⚠ 股票基础信息为空")
        return pd.DataFrame()

    # 只保留 A 股（沪深北）
    df = df[df["ts_code"].str.contains(r"\.(SH|SZ|BJ)", regex=True)]
    df.to_parquet(STOCKS_FILE, index=False)
    log(f"✓ 股票基础信息：{len(df)} 只 (已保存)")
    return df


def sync_daily_bars(pro: ts.pro_api, trade_date: str = None):
    """
    同步全市场日线行情。
    trade_date: 交易日 (YYYYMMDD)，默认取最近交易日
    """
    if trade_date is None:
        # 默认昨天
        trade_date = (datetime.now() - timedelta(days=1)).strftime("%Y%m%d")

    out_path = DAILY_DIR / f"{trade_date}.parquet"
    if out_path.exists():
        log(f"日线 {trade_date} 已存在，跳过")
        return

    log(f"同步全市场日线：{trade_date}")

    # 一次性获取全市场日线（Tushare 支持不带 ts_code 的查询）
    df = pro.daily(trade_date=trade_date)
    if df is None or df.empty:
        log(f"⚠ 日线 {trade_date} 无数据（可能非交易日）")
        return

    df["trade_date"] = trade_date
    df.to_parquet(out_path, index=False)

    up = len(df[df["pct_chg"] > 0])
    down = len(df[df["pct_chg"] < 0])
    flat = len(df) - up - down
    log(f"✓ 日线 {trade_date}：{len(df)} 只 (涨:{up} 跌:{down} 平:{flat})")


# ═══════════════════════════════════════════════════
#  模块2：基础财务数据
# ═══════════════════════════════════════════════════

def sync_financials(pro: ts.pro_api, force_full: bool = False):
    """
    同步基础财务指标。
    增量模式：只取最近一期报告（季报/年报后更新）
    force_full: 强制拉取全部历史
    """
    log("同步基础财务数据...")

    # 加载股票列表
    if not STOCKS_FILE.exists():
        log("⚠ 股票列表不存在，先同步")
        sync_stock_basic(pro)

    if not STOCKS_FILE.exists():
        log("✗ 无法获取股票列表，跳过财务同步")
        return

    stocks = pd.read_parquet(STOCKS_FILE)
    codes = stocks["ts_code"].tolist()

    today = datetime.now().strftime("%Y%m%d")

    # 财务指标：ROE、EPS、毛利率、净利率、资产负债率等
    all_fina = []
    batch_size = 100
    total = len(codes)

    for i in range(0, total, batch_size):
        batch = codes[i : i + batch_size]
        code_str = ",".join(batch)

        try:
            # 取最新一期
            df = pro.fina_indicator(
                ts_code=code_str,
                period=today if force_full else None,
                fields="ts_code,end_date,eps,roe,roa,grossprofit_margin,netprofit_margin,"
                       "debt_to_assets,current_ratio,quick_ratio,"
                       "or_yoy,profit_dedt,op_yoy,ebit_yoy,"
                       "ocf_yoy,bps,undist_profit_ps,"
                       "total_hldr_eqy_exc_min_int,total_assets,total_liab,"
                       "revenue_ps,extra_item"
            )
            if df is not None and not df.empty:
                all_fina.append(df)
            time.sleep(0.15)  # 限速：约 400 calls/min，远低于 2000 上限
        except Exception as e:
            log(f"⚠ 财务数据批次 {i//batch_size+1} 出错: {e}")
            time.sleep(1)

        if (i // batch_size + 1) % 10 == 0:
            log(f"  财务进度：{min(i+batch_size, total)}/{total}")

    if all_fina:
        df_all = pd.concat(all_fina, ignore_index=True)
        out_path = FINANCIAL_DIR / f"fina_indicator_{today}.parquet"
        df_all.to_parquet(out_path, index=False)
        log(f"✓ 基础财务：{len(df_all)} 条 (覆盖 {df_all['ts_code'].nunique()} 只)")
    else:
        log("⚠ 财务数据为空")


# ═══════════════════════════════════════════════════
#  模块3：行业概念数据
# ═══════════════════════════════════════════════════

def sync_industry_concepts(pro: ts.pro_api):
    """同步行业分类与概念板块"""
    today = datetime.now().strftime("%Y%m%d")

    # 3.1 申万行业分类
    log("同步行业分类 (申万)...")
    try:
        df_sw = pro.index_classify(level="L1", src="SW2021")
        if df_sw is not None and not df_sw.empty:
            df_sw.to_parquet(INDUSTRY_DIR / f"sw_industry_{today}.parquet", index=False)
            log(f"✓ 申万行业分类：{len(df_sw)} 个")
    except Exception as e:
        log(f"⚠ 申万行业分类出错: {e}")

    # 3.2 同花顺概念板块
    log("同步概念板块...")
    try:
        df_ths = pro.ths_index(exchange="A", type="N")
        if df_ths is not None and not df_ths.empty:
            df_ths.to_parquet(CONCEPT_DIR / f"ths_concept_{today}.parquet", index=False)
            log(f"✓ 同花顺概念板块：{len(df_ths)} 个")
    except Exception as e:
        log(f"⚠ 同花顺概念板块出错: {e}")

    # 3.3 概念板块成分股（取前 50 个热门板块）
    try:
        if df_ths is not None and not df_ths.empty:
            top_concepts = df_ths.head(50)["ts_code"].tolist()
            member_count = 0
            for code in top_concepts[:20]:  # 限速：只取前20个
                try:
                    df_member = pro.ths_member(ts_code=code)
                    if df_member is not None and not df_member.empty:
                        out_path = CONCEPT_DIR / f"member_{code}_{today}.parquet"
                        df_member.to_parquet(out_path, index=False)
                        member_count += len(df_member)
                    time.sleep(0.2)
                except Exception as e:
                    log(f"⚠ 板块成分 {code}: {e}")
            log(f"✓ 热门板块成分股：{member_count} 条")
    except Exception as e:
        log(f"⚠ 概念成分股出错: {e}")

    # 3.4 东财概念板块（含成分股）
    log("同步东财概念板块...")
    try:
        # 获取最近交易日概念板块行情
        trade_date = (datetime.now() - timedelta(days=1)).strftime("%Y%m%d")
        if datetime.now().weekday() == 0:
            trade_date = (datetime.now() - timedelta(days=3)).strftime("%Y%m%d")

        df_dc = pro.dc_index(trade_date=trade_date)
        if df_dc is not None and not df_dc.empty:
            df_dc.to_parquet(CONCEPT_DIR / f"dc_index_{today}.parquet", index=False)
            log(f"✓ 东财概念板块：{len(df_dc)} 个")

            # 成分股（热门概念前 20）
            hot = df_dc.sort_values("pct_change", ascending=False).head(20)
            member_total = 0
            for _, row in hot.iterrows():
                try:
                    df_m = pro.dc_member(ts_code=row["ts_code"])
                    if df_m is not None and not df_m.empty:
                        out = CONCEPT_DIR / f"dc_member_{row['ts_code']}_{today}.parquet"
                        df_m.to_parquet(out, index=False)
                        member_total += len(df_m)
                    time.sleep(0.15)
                except Exception as e:
                    pass
            log(f"✓ 热门概念成分股：{member_total} 条")
    except Exception as e:
        log(f"⚠ 东财概念板块出错: {e}")


# ═══════════════════════════════════════════════════
#  主流程
# ═══════════════════════════════════════════════════

def main():
    log("=" * 50)
    log("Tushare Pro 全市场数据批量同步开始")

    try:
        pro = init_pro()
    except Exception as e:
        log(f"✗ 连接失败: {e}")
        sys.exit(1)

    # 1. 全市场日线行情
    try:
        trade_date = (datetime.now() - timedelta(days=1)).strftime("%Y%m%d")
        # 如果是周一，取上周五
        if datetime.now().weekday() == 0:
            trade_date = (datetime.now() - timedelta(days=3)).strftime("%Y%m%d")
        sync_daily_bars(pro, trade_date)
    except Exception as e:
        log(f"✗ 日线同步失败: {e}")

    # 2. 基础财务（每周一三五跑，避免每天拉全量）
    weekday = datetime.now().weekday()
    if weekday in (0, 2, 4):  # Mon, Wed, Fri
        try:
            sync_financials(pro)
        except Exception as e:
            log(f"✗ 财务同步失败: {e}")
    else:
        log("财务数据：非同步日 (周一三五)，跳过")

    # 3. 行业概念（每周一跑）
    if weekday == 0:
        try:
            sync_industry_concepts(pro)
        except Exception as e:
            log(f"✗ 行业概念同步失败: {e}")
    else:
        log("行业概念：非同步日 (周一)，跳过")

    log("Tushare Pro 全市场数据批量同步完成")
    log("=" * 50)


if __name__ == "__main__":
    main()
