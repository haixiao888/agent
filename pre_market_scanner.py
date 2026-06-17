#!/usr/bin/env python3
"""
盘前公告/利空扫描器 (Pre-Market Risk Scanner)
=============================================
在早盘推荐生成后、开盘前，扫描候选标的突发负面公告。
若命中利空关键词，自动标记并建议剔除。

用法:
  python pre_market_scanner.py scan --stocks 000963,600298  # 指定股票
  python pre_market_scanner.py scan --portfolio              # 全持仓扫描
  python pre_market_scanner.py scan --portfolio --days 3     # 最近3天

数据源: AKShare stock_individual_notice_report (东方财富)
"""

import json, sys, time
from datetime import datetime, date, timedelta
from pathlib import Path
from typing import List, Dict, Optional

STATE_DIR = Path("D:/agent/data")
STATE_DIR.mkdir(parents=True, exist_ok=True)
SCAN_STATE_FILE = STATE_DIR / "pre_market_scan.json"

# ── 持仓 ──────────────────────────────────────
PORTFOLIO = {
    "000963.SZ": {"name": "华东医药", "cost": 28.66, "shares": 7900},
    "600298.SH": {"name": "安琪酵母", "cost": 34.90, "shares": 3400},
}

# ── 利空关键词库 ──────────────────────────────
# 🔴 强利空 (建议剔除) | 🟡 关注 (需人工判断)
NEGATIVE_KEYWORDS = {
    "🔴": [
        "立案调查", "收到处罚", "行政处罚", "责令改正", "通报批评",
        "退市风险", "*ST", "暂停上市", "终止上市",
        "业绩预亏", "大幅亏损", "净利润为负", "由盈转亏",
        "股东减持", "减持股份", "被动减持", "强制平仓",
        "重大诉讼", "资产冻结", "股权冻结", "破产重整",
        "债务违约", "未能偿还", "贷款逾期",
        "会计差错更正", "前期差错",
        "无法表示意见", "保留意见", "否定意见",
    ],
    "🟡": [
        "业绩下滑", "同比下降", "增速放缓",
        "补充质押", "延期质押",
        "监管函", "关注函", "问询函",
        "重组终止", "重组失败",
        "商誉减值", "计提减值",
        "限售股解禁",
        "高管辞职", "独立董事辞职",
    ],
}


def fetch_notices_akshare(security: str, begin_date: str, end_date: str) -> List[dict]:
    """AKShare stock_individual_notice_report → 结构化公告列表"""
    import akshare as ak

    try:
        df = ak.stock_individual_notice_report(
            security=security,
            symbol="全部",
            begin_date=begin_date,
            end_date=end_date,
        )
        if df is None or df.empty:
            return []

        records = []
        for _, row in df.iterrows():
            records.append({
                "title": str(row.get("公告标题", "")),
                "notice_type": str(row.get("公告类型", "")),
                "notice_date": str(row.get("公告日期", ""))[:10],
                "url": str(row.get("网址", "")),
            })
        return records
    except Exception as e:
        return [{"error": str(e)[:120]}]


def scan_negative_keywords(title: str) -> List[tuple]:
    """扫描标题中的利空关键词 → [(level, keyword), ...]"""
    hits = []
    for level, keywords in NEGATIVE_KEYWORDS.items():
        for kw in keywords:
            if kw in title:
                hits.append((level, kw))
    return hits


def scan_stock(security: str, name: str, days: int = 3) -> dict:
    """扫描单只股票最近N天的公告"""
    end = date.today()
    begin = end - timedelta(days=days)

    result = {
        "code": security,
        "name": name,
        "scan_period": f"{begin} ~ {end}",
        "total_notices": 0,
        "alerts": [],
        "action": "✅ 无负面",
    }

    notices = fetch_notices_akshare(
        security,
        begin.strftime("%Y-%m-%d"),
        end.strftime("%Y-%m-%d"),
    )

    if not notices or "error" in notices[0]:
        result["error"] = notices[0].get("error", "无数据") if notices else "无数据"
        return result

    result["total_notices"] = len(notices)

    for n in notices:
        title = n.get("title", "")
        hits = scan_negative_keywords(title)
        if hits:
            for level, kw in hits:
                result["alerts"].append({
                    "level": level,
                    "keyword": kw,
                    "title": title[:100],
                    "date": n.get("notice_date", ""),
                    "url": n.get("url", ""),
                })

    if result["alerts"]:
        reds = [a for a in result["alerts"] if a["level"] == "🔴"]
        if reds:
            kw_str = "、".join(dict.fromkeys(a["keyword"] for a in reds))
            result["action"] = f"🔴 建议剔除 — 命中: {kw_str}"
        else:
            kw_str = "、".join(dict.fromkeys(a["keyword"] for a in result["alerts"]))
            result["action"] = f"🟡 需关注 — 命中: {kw_str}"

    return result


def scan_portfolio(days: int = 3) -> dict:
    """全持仓扫描"""
    results = {
        "scan_time": datetime.now().isoformat(),
        "scan_days": days,
        "stocks": {},
        "summary": {"total": 0, "alert_red": 0, "alert_yellow": 0, "clean": 0},
    }

    for code_full, info in PORTFOLIO.items():
        code = code_full.split(".")[0]
        r = scan_stock(code, info["name"], days)
        results["stocks"][code_full] = r
        results["summary"]["total"] += 1
        if r["action"].startswith("🔴"):
            results["summary"]["alert_red"] += 1
        elif r["action"].startswith("🟡"):
            results["summary"]["alert_yellow"] += 1
        else:
            results["summary"]["clean"] += 1
        time.sleep(0.5)  # 东财频率限制

    # 持久化
    SCAN_STATE_FILE.write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return results


def print_scan_result(r: dict):
    """格式化输出扫描结果"""
    for code_full, stock in r.get("stocks", {}).items():
        name = stock["name"]
        action = stock["action"]
        notices = stock.get("total_notices", 0)
        print(f"\n{'─'*50}")
        print(f"  {name} ({code_full})")
        print(f"  近{r['scan_days']}天公告: {notices}条 | {action}")
        for alert in stock.get("alerts", []):
            print(f"    {alert['level']} [{alert['keyword']}]")
            print(f"    {alert['title'][:80]}")
            print(f"    {alert['date']}")


# ═══════════════════════════════════════════════

if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="盘前利空公告扫描器")
    ap.add_argument("action", choices=["scan"])
    ap.add_argument("--stocks", default="", help="股票代码，逗号分隔")
    ap.add_argument("--portfolio", action="store_true", help="全持仓扫描")
    ap.add_argument("--days", type=int, default=3, help="扫描最近N天 (默认3)")

    args = ap.parse_args()

    if args.portfolio:
        r = scan_portfolio(args.days)
        print(f"\n📋 盘前利空扫描 | {r['scan_time'][:19]}")
        print(f"  交易日: {date.today()} | 回溯{args.days}天")
        print_scan_result(r)
        s = r["summary"]
        print(f"\n{'─'*50}")
        print(f"  ✅{s['clean']}只无负面 | 🟡{s['alert_yellow']}只关注 | 🔴{s['alert_red']}只剔除")

    elif args.stocks:
        codes = [c.strip() for c in args.stocks.split(",")]
        for code in codes:
            r = scan_stock(code, code, args.days)
            print(f"\n{code}: {r['action']} ({r.get('total_notices', 0)}条公告)")
            for alert in r.get("alerts", []):
                print(f"  {alert['level']} [{alert['keyword']}] {alert['title'][:70]}")
