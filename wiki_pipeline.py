#!/usr/bin/env python3
"""
Hermes 金融数据 → Wiki 知识库 统一管道
=========================================
采集层: Tushare Pro + AKShare + 东方财富 REST API + 巨潮资讯
转换层: 结构化数据 → Obsidian Markdown (遵循 HERMES_SCHEMA.md)
注入层: 写入 D:\wiki\raw\ + D:\wiki\wiki\ + 更新 index.md

用法:
  python wiki_pipeline.py --source all          # 全量采集+写入
  python wiki_pipeline.py --source tushare      # 仅 Tushare
  python wiki_pipeline.py --source eastmoney    # 仅东方财富
  python wiki_pipeline.py --source akshare      # 仅 AKShare
  python wiki_pipeline.py --mode write          # 仅转换已采集数据
"""

import os, sys, json, re, time, argparse
from datetime import datetime, date, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Any
from collections import defaultdict

# ── 路径配置 ──────────────────────────────────────
AGENT_DIR = Path("D:/agent")
WIKI_ROOT = Path("D:/wiki")
RAW_DIR = WIKI_ROOT / "raw" / "05_Financial_Data"
WIKI_DIR = WIKI_ROOT / "wiki"
SUMMARY_DIR = WIKI_DIR / "01_来源摘要"
CONCEPT_DIR = WIKI_DIR / "02_核心概念"
COMPARISON_DIR = WIKI_DIR / "04_横向对比"
DATA_DIR = AGENT_DIR / "data" / "pipeline"
INDEX_MD = WIKI_DIR / "index.md"
LOG_MD = WIKI_DIR / "log.md"
HERMES_ENV = Path(os.environ.get("HERMES_HOME", "")) / ".env"

# 用户持仓
PORTFOLIO = {
    "000963.SZ": {"name": "华东医药", "shares": 7900, "cost": 28.66},
    "600298.SH": {"name": "安琪酵母", "shares": 3400, "cost": 34.90},
}

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://data.eastmoney.com/",
}

# ── 工具函数 ──────────────────────────────────────

def log(msg: str):
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] {msg}")

def get_tushare_token() -> str:
    """从 Hermes .env 读取 Tushare token"""
    if HERMES_ENV.exists():
        with open(HERMES_ENV, encoding="utf-8") as f:
            for line in f:
                if "TUSHARE_TOKEN" in line and not line.strip().startswith("#"):
                    tok = line.split("=", 1)[1].strip().strip('"').strip("'")
                    return re.sub(r'[\s"\'\u200b\u200c\u2060]+', '', tok)
    raise RuntimeError("TUSHARE_TOKEN 未找到")

def safe_call(fn, name: str, retries: int = 2):
    """带重试的安全调用"""
    for attempt in range(retries + 1):
        try:
            result = fn()
            if result is not None and (not hasattr(result, '__len__') or len(result) > 0):
                return result
            if attempt < retries:
                time.sleep(1)
        except Exception as e:
            if attempt == retries:
                log(f"  ⚠ {name}: {e}")
                return None
            time.sleep(2)
    return None

def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

def today_str() -> str:
    return date.today().strftime("%Y-%m-%d")

def trade_date_str() -> str:
    """最近交易日 (YYYYMMDD)"""
    d = date.today()
    if d.weekday() == 0:
        d -= timedelta(days=3)
    elif d.weekday() >= 5:
        d -= timedelta(days=d.weekday() - 4)
    else:
        d -= timedelta(days=1)
    return d.strftime("%Y%m%d")


# ═══════════════════════════════════════════════════
#  采集层: Tushare Pro
# ═══════════════════════════════════════════════════

class TushareCollector:
    def __init__(self):
        self.pro = self._connect()

    def _connect(self):
        import tushare as ts
        return ts.pro_api(token=get_tushare_token())

    def daily_bars(self, trade_date: str = None) -> Optional["pd.DataFrame"]:
        """全市场日线行情"""
        import pandas as pd
        td = trade_date or trade_date_str()
        return safe_call(
            lambda: self.pro.daily(trade_date=td),
            f"Tushare daily({td})"
        )

    def stock_basic(self) -> Optional["pd.DataFrame"]:
        return safe_call(
            lambda: self.pro.stock_basic(
                exchange="", list_status="L",
                fields="ts_code,symbol,name,area,industry,market,list_date"
            ),
            "Tushare stock_basic"
        )

    def financials(self, ts_codes: List[str]) -> Optional["pd.DataFrame"]:
        """批量财务指标"""
        import pandas as pd
        all_data = []
        for i in range(0, len(ts_codes), 100):
            batch = ",".join(ts_codes[i:i+100])
            df = safe_call(
                lambda: self.pro.fina_indicator(
                    ts_code=batch,
                    fields="ts_code,end_date,eps,roe,roa,grossprofit_margin,"
                           "netprofit_margin,debt_to_assets,current_ratio,"
                           "or_yoy,profit_dedt,op_yoy"
                ),
                f"Tushare fina({i//100+1})"
            )
            if df is not None and not df.empty:
                all_data.append(df)
            time.sleep(0.15)
        if all_data:
            return pd.concat(all_data, ignore_index=True)
        return None

    def shareholder_changes(self, ts_codes: List[str]) -> dict:
        """持仓股十大流通股东变动"""
        import pandas as pd
        result = {}
        for code in ts_codes:
            df = safe_call(
                lambda c=code: self.pro.top10_floatholders(ts_code=c),
                f"Tushare top10_floatholders({code})"
            )
            if df is not None and not df.empty:
                # Only keep entries with non-zero hold_change
                recent = df[df['hold_change'] != 0].head(10)
                result[code] = recent
            else:
                result[code] = pd.DataFrame()
            time.sleep(0.15)
        return result

    def holder_count(self, ts_codes: List[str]) -> dict:
        """股东户数变化趋势"""
        import pandas as pd
        result = {}
        for code in ts_codes:
            df = safe_call(
                lambda c=code: self.pro.stk_holdernumber(ts_code=c),
                f"Tushare holdernumber({code})"
            )
            result[code] = df if df is not None else pd.DataFrame()
            time.sleep(0.15)
        return result

    def portfolio_snapshot(self) -> dict:
        result = {}
        td = trade_date_str()
        df = self.daily_bars(td)
        if df is None:
            return result
        for code, info in PORTFOLIO.items():
            row = df[df["ts_code"] == code]
            if len(row):
                r = row.iloc[0]
                close = float(r["close"])
                pnl = (close - info["cost"]) * info["shares"]
                pnl_pct = (close / info["cost"] - 1) * 100
                result[code] = {
                    "name": info["name"],
                    "shares": info["shares"],
                    "cost": info["cost"],
                    "close": close,
                    "open": float(r["open"]),
                    "high": float(r["high"]),
                    "low": float(r["low"]),
                    "change_pct": float(r["pct_chg"]),
                    "volume": float(r["vol"]),
                    "amount": float(r["amount"]),
                    "pnl": round(pnl, 2),
                    "pnl_pct": round(pnl_pct, 2),
                    "market_value": round(close * info["shares"], 2),
                }
        return result


# ═══════════════════════════════════════════════════
#  采集层: 东方财富 REST API
# ═══════════════════════════════════════════════════

class EastMoneyCollector:
    """复用 data_scraper.py 的 API 层，增加重试和错误处理"""

    @staticmethod
    def _api(report_name: str, columns: str = "ALL", raw_filter: str = "", **filters) -> list:
        import urllib.request, urllib.parse
        params = {
            "reportName": report_name,
            "columns": columns,
            "pageSize": "100", "pageNumber": "1",
            "sortColumns": "TRADE_DATE", "sortTypes": "-1",
            "source": "WEB", "client": "WEB",
        }
        if raw_filter:
            params["filter"] = raw_filter
        elif filters:
            filter_parts = []
            for k, v in filters.items():
                if isinstance(v, tuple):
                    op, val = v
                    filter_parts.append(f"({k}{op}{val})")
                else:
                    filter_parts.append(f"({k}={v})")
            params["filter"] = "".join(filter_parts)

        url = "https://datacenter-web.eastmoney.com/api/data/v1/get?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers=HEADERS)
        try:
            resp = json.loads(urllib.request.urlopen(req, timeout=30).read())
            if resp.get("success") and resp.get("result"):
                return resp["result"].get("data", [])
        except Exception:
            pass
        return []

    def lhb(self, start: str = None, end: str = None) -> list:
        """龙虎榜详情"""
        s = start or (date.today() - timedelta(days=3)).strftime("%Y-%m-%d")
        e = end or date.today().strftime("%Y-%m-%d")
        raw_f = f"(TRADE_DATE<='{e}')(TRADE_DATE>='{s}')"
        return safe_call(
            lambda: self._api(
                "RPT_DAILYBILLBOARD_DETAILSNEW",
                "ALL",
                raw_filter=raw_f,
            ),
            "东财龙虎榜"
        ) or []

    def buyback(self) -> list:
        return safe_call(
            lambda: self._api(
                "RPT_SHARE_PROMISE_BUYBACK",
                "ALL",
            ),
            "东财回购"
        ) or []

    def research(self, stock_code: str = "", days: int = 90) -> list:
        """研报"""
        import urllib.request, urllib.parse
        def _fetch():
            url = "https://reportapi.eastmoney.com/report/list"
            params = {
                "industryCode": "*", "industry": "*",
                "rating": "*", "ratingChange": "*",
                "beginTime": "2020-01-01",
                "endTime": f"{date.today().year+1}-01-01",
                "pageSize": "50", "pageNo": "1",
                "qType": "0", "orgCode": "",
                "code": stock_code, "rcode": "",
            }
            full_url = url + "?" + urllib.parse.urlencode(params)
            req = urllib.request.Request(full_url, headers={
                **HEADERS, "Referer": "https://data.eastmoney.com/report/"
            })
            resp = json.loads(urllib.request.urlopen(req, timeout=30).read())
            data = resp.get("data", [])
            cutoff = (date.today() - timedelta(days=days)).strftime("%Y-%m-%d")
            return [d for d in data if d.get("publishDate", "") >= cutoff]

        return safe_call(_fetch, f"东财研报({stock_code})") or []

    def fund_flow(self, stock_code: str, market: str = "sz") -> list:
        """个股资金流向 (通过东财API)"""
        # 东财有资金流向API，但更稳定的是直接调AKShare
        # 这里留空，由 AKShareCollector 处理
        return []


# ═══════════════════════════════════════════════════
#  采集层: AKShare
# ═══════════════════════════════════════════════════

class AKShareCollector:
    @staticmethod
    def _retry(fn, name: str, max_retries: int = 3):
        for attempt in range(max_retries + 1):
            try:
                import akshare as ak
                result = fn(ak)
                if result is not None and len(result) > 0:
                    return result
            except Exception as e:
                if attempt == max_retries:
                    log(f"  ⚠ AKShare {name}: {e}")
                    return None
                time.sleep(3)
        return None

    def fund_flow(self, stock_code: str, market: str = "sz") -> Optional["pd.DataFrame"]:
        return self._retry(
            lambda ak: ak.stock_individual_fund_flow(stock=stock_code, market=market),
            f"fund_flow({stock_code})"
        )

    def north_flow(self) -> Optional["pd.DataFrame"]:
        """北向资金历史"""
        return self._retry(
            lambda ak: ak.stock_hsgt_hist_em(symbol="沪股通"),
            "north_flow"
        )

    def lhb(self, start: str, end: str) -> Optional["pd.DataFrame"]:
        return self._retry(
            lambda ak: ak.stock_lhb_detail_em(start_date=start, end_date=end),
            "lhb_ak"
        )

    def margin_sse(self, trade_date: str) -> Optional["pd.DataFrame"]:
        """沪市融资融券"""
        return self._retry(
            lambda ak: ak.stock_margin_detail_sse(date=trade_date),
            f"margin_sse({trade_date})"
        )

    def block_trade(self, start: str, end: str) -> Optional["pd.DataFrame"]:
        """大宗交易"""
        return self._retry(
            lambda ak: ak.stock_dzjy_mrmx(start_date=start, end_date=end),
            f"block_trade({start})"
        )


# ═══════════════════════════════════════════════════
#  采集层: 巨潮资讯
# ═══════════════════════════════════════════════════

class CninfoCollector:
    @staticmethod
    def announcements(stock_code: str, page_size: int = 30) -> list:
        import urllib.request, urllib.parse
        def _fetch():
            data = urllib.parse.urlencode({
                "pageNum": "1", "pageSize": str(page_size),
                "column": "szse", "tabName": "fulltext",
                "plate": "", "stock": stock_code,
                "searchkey": "", "secid": "",
                "category": "", "trade": "",
                "seDate": "", "sortName": "", "sortType": "",
                "isHLtitle": "true",
            }).encode()
            req = urllib.request.Request(
                "http://www.cninfo.com.cn/new/hisAnnouncement/query",
                data=data,
                headers={
                    "User-Agent": "Mozilla/5.0",
                    "X-Requested-With": "XMLHttpRequest",
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Referer": "http://www.cninfo.com.cn/new/disclosure/stock",
                }
            )
            resp = json.loads(urllib.request.urlopen(req, timeout=20).read())
            return resp.get("announcements", [])
        return safe_call(_fetch, f"巨潮公告({stock_code})") or []


# ═══════════════════════════════════════════════════
#  转换层: Wiki 写入器
# ═══════════════════════════════════════════════════

class WikiWriter:
    """将结构化数据转换为 Obsidian Markdown 并写入 Wiki 知识库"""

    def __init__(self):
        self.run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.generated_pages = []
        self.stats = defaultdict(int)

    def _ensure_dirs(self):
        for d in [RAW_DIR, SUMMARY_DIR, CONCEPT_DIR, COMPARISON_DIR]:
            d.mkdir(parents=True, exist_ok=True)

    def _write_page(self, subdir: Path, filename: str, content: str, frontmatter: dict):
        """写入 Obsidian 页面"""
        path = subdir / filename
        fm = "\n".join([f"{k}: {v}" for k, v in frontmatter.items()])
        full = f"---\n{fm}\n---\n\n{content}"
        path.write_text(full, encoding="utf-8")
        self.generated_pages.append(str(path.relative_to(WIKI_ROOT)))
        return path

    # ── 市场日报 ──────────────────────────────

    def write_daily_market(self, tushare_data: dict, em_data: dict, ak_data: dict):
        """生成每日市场概览页"""
        self._ensure_dirs()
        td = trade_date_str()
        ts = today_str()

        lines = [f"# 📈 市场日报 — {ts}", ""]

        # 全市场统计
        daily = tushare_data.get("daily")
        if daily is not None:
            import pandas as pd
            df = daily
            up_cnt = len(df[df["pct_chg"] > 0])
            down_cnt = len(df[df["pct_chg"] < 0])
            flat_cnt = len(df) - up_cnt - down_cnt
            avg_chg = df["pct_chg"].mean()
            total_amt = df["amount"].sum() / 1e5  # Tushare 千元 → 亿元

            lines.append("## 📊 全市场概览")
            lines.append("")
            lines.append(f"- **交易日期**: {td}")
            lines.append(f"- **股票数**: {len(df)} 只")
            lines.append(f"- **上涨**: {up_cnt} | **下跌**: {down_cnt} | **平盘**: {flat_cnt}")
            lines.append(f"- **平均涨跌**: {avg_chg:+.2f}%")
            lines.append(f"- **总成交额**: {total_amt:.0f} 亿元")
            lines.append("")

        # 持仓快照
        pf = tushare_data.get("portfolio", {})
        if pf:
            lines.append("## 💼 持仓快照")
            lines.append("")
            lines.append("| 代码 | 名称 | 现价 | 涨跌 | 市值 | 盈亏 |")
            lines.append("|------|------|------|------|------|------|")
            for code, info in pf.items():
                lines.append(
                    f"| {code} | {info['name']} | {info['close']:.2f} | "
                    f"{info['change_pct']:+.2f}% | {info['market_value']:,.0f} | "
                    f"{info['pnl']:+,.0f} ({info['pnl_pct']:+.1f}%) |"
                )
            lines.append("")

        # 龙虎榜
        lhb = em_data.get("lhb", [])
        if lhb:
            lines.append("## 🐉 龙虎榜 TOP10")
            lines.append("")
            lines.append("| 代码 | 名称 | 净买额(亿) | 涨跌幅 | 上榜原因 |")
            lines.append("|------|------|-----------|--------|----------|")
            for row in lhb[:10]:
                net = row.get("BILLBOARD_NET_AMT", 0) or 0
                lines.append(
                    f"| {row.get('SECURITY_CODE','?')} | {row.get('SECURITY_NAME_ABBR','?')} | "
                    f"{net/1e8:+.2f} | {row.get('CHANGE_RATE',0) or 0:+.2f}% | "
                    f"{row.get('EXPLAIN','')[:20]} |"
                )
            lines.append("")

        # 北向资金
        north = ak_data.get("north_flow")
        if north is not None:
            # Filter to recent rows with actual data
            fin_cols = ['当日成交净买额', '买入成交额']
            has_data = north[fin_cols].notna().any(axis=1) if all(c in north.columns for c in fin_cols) else pd.Series([False]*len(north))
            recent = north.tail(10)
            lines.append("## 🌏 北向资金（近10日）")
            lines.append("")
            has_any_data = False
            for _, row in recent.iterrows():
                net = row.get('当日成交净买额', None)
                if pd.notna(net):
                    lines.append(f"- {row.get('日期','?')}: 净买额 {net:+.2f} 亿")
                    has_any_data = True
                else:
                    lines.append(f"- {row.get('日期','?')}: 数据待更新")
            if not has_any_data:
                lines.append("> ⚠️ 近期北向资金明细数据待 AKShare 更新（数据源变更，2024-09-27 之后暂无财务数据）")
            lines.append("")

        content = "\n".join(lines)
        filename = f"市场日报_{ts}.md"
        self._write_page(
            SUMMARY_DIR, filename, content,
            {"type": "source", "source": "Tushare+EastMoney+AKShare",
             "tags": ["市场日报", "daily"], "created": ts, "updated": ts}
        )
        log(f"  ✓ 市场日报: {filename}")

    # ── 个股研报摘要 ──────────────────────────

    def write_research_summary(self, stock_code: str, reports: list):
        """研报摘要页"""
        self._ensure_dirs()
        ts = today_str()
        if not reports:
            return

        stock_name = reports[0].get("stockName", stock_code) if reports else stock_code
        lines = [
            f"# 📋 研报摘要 — {stock_name} ({stock_code})",
            "",
            f"> 数据来源: 东方财富研报 API | 更新时间: {ts}",
            f"> 相关: [[市场日报_{ts}]]",
            "",
            "## 最新研报",
            "",
            "| 日期 | 机构 | 分析师 | 评级 | 目标价 |",
            "|------|------|--------|------|--------|",
        ]
        for r in reports[:20]:
            lines.append(
                f"| {r.get('publishDate','?')} | {r.get('orgName','?')} | "
                f"{r.get('researcher','?')} | {r.get('rating','?')} | {r.get('targetPrice','?')} |"
            )

        content = "\n".join(lines)
        filename = f"研报_{stock_code}_{ts}.md"
        self._write_page(
            SUMMARY_DIR, filename, content,
            {"type": "source", "source": "EastMoney Research API",
             "tags": ["研报", stock_code], "created": ts, "updated": ts}
        )
        log(f"  ✓ 研报摘要: {filename}")

    # ── 股东变动追踪 ──────────────────────────

    def write_shareholder_changes(self, shareholders: dict):
        """持仓股十大流通股东变动"""
        import pandas as pd
        self._ensure_dirs()
        ts = today_str()

        has_data = False
        lines = [
            f"# 🔍 股东变动追踪 — {ts}",
            "",
            f"> 数据来源: Tushare top10_floatholders",
            f"> 关注范围: 华东医药(000963) + 安琪酵母(600298)",
            "",
        ]

        for code, df in shareholders.items():
            if df is None or (hasattr(df, 'empty') and df.empty):
                continue
            name = PORTFOLIO.get(code, {}).get("name", code)
            lines.append(f"## {name} ({code})")
            lines.append("")
            lines.append("| 截止日期 | 股东名称 | 持股数(万) | 变动(万) | 持股比例 | 股东类型 |")
            lines.append("|----------|----------|-----------|---------|---------|---------|")
            for _, row in df.iterrows():
                holder = str(row.get('holder_name', '?'))[:20]
                hold = row.get('hold_amount', 0) / 10000
                change_raw = row.get('hold_change', 0)
                change = (change_raw / 10000) if pd.notna(change_raw) else 0
                ratio = row.get('hold_ratio', 0)
                htype = str(row.get('holder_type', ''))[:10]
                lines.append(
                    f"| {row.get('end_date','?')} | {holder} | {hold:.0f} | "
                    f"{change:+.0f} | {ratio:.2f}% | {htype} |"
                )
            lines.append("")
            has_data = True

        if not has_data:
            lines.append("> 无近期股东变动数据")
            lines.append("")

        content = "\n".join(lines)
        filename = f"股东变动_{ts}.md"
        self._write_page(
            SUMMARY_DIR, filename, content,
            {"type": "source", "source": "Tushare top10_floatholders",
             "tags": ["股东变动", "portfolio"], "created": ts, "updated": ts}
        )
        log(f"  ✓ 股东变动: {filename}")

    # ── 更新 index.md ──────────────────────────

    def update_index(self):
        """更新全局知识资产索引"""
        self._ensure_dirs()

        # 统计各目录
        summary_count = len(list(SUMMARY_DIR.glob("*.md"))) if SUMMARY_DIR.exists() else 0
        concept_count = len(list(CONCEPT_DIR.glob("*.md"))) if CONCEPT_DIR.exists() else 0
        comparison_count = len(list(COMPARISON_DIR.glob("*.md"))) if COMPARISON_DIR.exists() else 0
        raw_count = len(list(RAW_DIR.rglob("*"))) if RAW_DIR.exists() else 0

        ts = today_str()
        content = f"""# 🧠 全局知识资产索引

> 所有 wiki 页面的动态拓扑目录。每次 Ingest/Query 后自动更新。
> 最后更新: {ts} | 总页面数: {summary_count + concept_count + comparison_count} | 来源数: {raw_count}

---

## 📊 知识库仪表盘

| 指标 | 数值 |
|------|------|
| 总页面数 | {summary_count + concept_count + comparison_count} |
| 来源摘要 | {summary_count} |
| 核心概念 | {concept_count} |
| 横向对比 | {comparison_count} |
| 金融数据源 | {raw_count} |

---

## 🆕 最新摄取

| 日期 | 来源 | 摘要链接 | 涉及概念 |
|------|------|---------|---------|
"""

        # 最新 10 个摘要页
        if SUMMARY_DIR.exists():
            recent = sorted(SUMMARY_DIR.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
            for p in recent[:10]:
                name = p.stem
                content += f"| {ts} | 数据管道 | [[01_来源摘要/{p.name}]] | — |\n"

        content += f"""
---

## 🎯 核心概念

<!-- 自动维护，按字母/拼音排序 -->

"""

        if CONCEPT_DIR.exists():
            for p in sorted(CONCEPT_DIR.glob("*.md")):
                content += f"- [[02_核心概念/{p.name}]]\n"

        content += f"""
---

## 🔗 实体网络

<!-- 自动维护，按字母/拼音排序 -->

---

## ⚖️ 横向对比

"""

        if COMPARISON_DIR.exists():
            for p in sorted(COMPARISON_DIR.glob("*.md")):
                content += f"- [[04_横向对比/{p.name}]]\n"

        content += """
---

## ⚠️ 待处理

- [ ] 悬空链接检查
- [ ] 孤儿页面检查
- [ ] 知识冲突检查
"""

        INDEX_MD.write_text(content, encoding="utf-8")
        log(f"  ✓ index.md 已更新 (总页面: {summary_count + concept_count + comparison_count})")

    # ── 追加日志 ──────────────────────────────

    def append_log(self, action: str, details: str):
        entry = f"## [{now_str()}] {action}\n\n{details}\n\n"
        with open(LOG_MD, "a", encoding="utf-8") as f:
            f.write(entry)


# ═══════════════════════════════════════════════════
#  主流水线
# ═══════════════════════════════════════════════════

class WikiPipeline:
    def __init__(self):
        self.writer = WikiWriter()
        self.collected = {}

    def collect_tushare(self) -> dict:
        log("=" * 50)
        log("📡 Phase 1A: Tushare Pro 采集")
        collector = TushareCollector()
        result = {}
        td = trade_date_str()

        # 日线
        result["daily"] = collector.daily_bars(td)
        if result["daily"] is not None:
            log(f"  ✓ 日线 {td}: {len(result['daily'])} 只")

        # 持仓快照
        result["portfolio"] = collector.portfolio_snapshot()
        log(f"  ✓ 持仓快照: {len(result['portfolio'])} 只")

        # 股东变动
        pf_codes = list(PORTFOLIO.keys())
        result["shareholders"] = collector.shareholder_changes(pf_codes)
        total_changes = sum(len(df) for df in result["shareholders"].values())
        log(f"  ✓ 股东变动: {total_changes} 条 (2只)")

        # 股东户数
        result["holder_count"] = collector.holder_count(pf_codes)
        total_hc = sum(len(df) for df in result["holder_count"].values())
        log(f"  ✓ 股东户数趋势: {total_hc} 条")

        return result

    def collect_eastmoney(self) -> dict:
        log("=" * 50)
        log("📡 Phase 1B: 东方财富 采集")
        collector = EastMoneyCollector()
        result = {}

        result["lhb"] = collector.lhb()
        log(f"  ✓ 龙虎榜: {len(result['lhb'])} 条")

        result["buyback"] = collector.buyback()
        log(f"  ✓ 回购: {len(result['buyback'])} 条")

        # 持仓股研报
        result["research"] = {}
        for code in PORTFOLIO:
            short_code = code.split(".")[0]
            reports = collector.research(stock_code=short_code)
            result["research"][code] = reports
            log(f"  ✓ 研报({short_code}): {len(reports)} 篇")

        return result

    def collect_akshare(self) -> dict:
        log("=" * 50)
        log("📡 Phase 1C: AKShare 采集")
        collector = AKShareCollector()
        result = {}

        # 北向资金
        result["north_flow"] = collector.north_flow()
        if result["north_flow"] is not None:
            log(f"  ✓ 北向资金: {len(result['north_flow'])} 条")

        # 持仓股资金流向
        result["fund_flow"] = {}
        for code in PORTFOLIO:
            short = code.split(".")[0]
            mkt = "sh" if code.endswith("SH") else "sz"
            ff = collector.fund_flow(short, mkt)
            result["fund_flow"][code] = ff
            status = f"{len(ff)}条" if ff is not None else "FAIL"
            log(f"  {'✓' if ff is not None else '⚠'} 资金流向({short}): {status}")

        # 龙虎榜(对比校验)
        s = (date.today() - timedelta(days=3)).strftime("%Y%m%d")
        e = date.today().strftime("%Y%m%d")
        result["lhb_ak"] = collector.lhb(s, e)
        if result["lhb_ak"] is not None:
            log(f"  ✓ 龙虎榜(AK): {len(result['lhb_ak'])} 条")

        return result

    def collect_cninfo(self) -> dict:
        log("=" * 50)
        log("📡 Phase 1D: 巨潮资讯 采集")
        collector = CninfoCollector()
        result = {}

        for code in PORTFOLIO:
            short = code.split(".")[0]
            ann = collector.announcements(short)
            result[code] = ann
            log(f"  ✓ 公告({short}): {len(ann)} 条")

        return result

    def transform_and_write(self, tushare: dict, eastmoney: dict, akshare: dict, cninfo: dict):
        log("=" * 50)
        log("📝 Phase 2: 转换 → Wiki")

        writer = self.writer

        # 2a. 市场日报
        writer.write_daily_market(tushare, eastmoney, akshare)

        # 2b. 研报摘要
        for code, reports in eastmoney.get("research", {}).items():
            if reports:
                writer.write_research_summary(code.split(".")[0], reports)

        # 2c. 股东变动
        writer.write_shareholder_changes(tushare.get("shareholders", {}))

        # 2d. 更新索引
        writer.update_index()

        # 2e. 日志
        total_pages = len(writer.generated_pages)
        writer.append_log(
            "pipeline",
            f"数据管道运行完成\n"
            f"- 生成页面: {total_pages} 个\n"
            f"- 来源: Tushare + EastMoney + AKShare + Cninfo\n"
            f"- 页面: {', '.join(writer.generated_pages[:10])}"
        )

        log(f"  ✓ 共生成 {total_pages} 个 Wiki 页面")

    def run(self, sources: List[str], mode: str = "all"):
        """运行完整管道"""
        log("🚀 Wiki Pipeline 启动")
        log(f"   模式: {mode} | 源: {sources} | 时间: {now_str()}")

        self.writer._ensure_dirs()

        tushare_data = {}
        em_data = {}
        ak_data = {}
        cninfo_data = {}

        if mode in ("collect", "all"):
            if "all" in sources or "tushare" in sources:
                tushare_data = self.collect_tushare()
            if "all" in sources or "eastmoney" in sources:
                em_data = self.collect_eastmoney()
            if "all" in sources or "akshare" in sources:
                ak_data = self.collect_akshare()
            if "all" in sources or "cninfo" in sources:
                cninfo_data = self.collect_cninfo()

        if mode in ("write", "all"):
            self.transform_and_write(tushare_data, em_data, ak_data, cninfo_data)

        log("=" * 50)
        log("✅ Wiki Pipeline 完成")
        log(f"   生成页面: {len(self.writer.generated_pages)}")
        for p in self.writer.generated_pages:
            log(f"     → {p}")


# ═══════════════════════════════════════════════════
#  CLI
# ═══════════════════════════════════════════════════

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Hermes 金融数据 → Wiki 管道")
    ap.add_argument("--source", default="all",
                    choices=["all", "tushare", "eastmoney", "akshare", "cninfo"])
    ap.add_argument("--mode", default="all",
                    choices=["collect", "write", "all"])
    args = ap.parse_args()

    pipeline = WikiPipeline()
    pipeline.run(sources=[args.source], mode=args.mode)
