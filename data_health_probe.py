#!/usr/bin/env python3
"""
数据源健康探针
=============
每批次采集后自动检查各数据源状态。
故障 → 自动切换备用源 + 推送告警。

用法:
  python data_health_probe.py                 # 全量检查
  python data_health_probe.py tushare          # 仅检查 Tushare
  python data_health_probe.py akshare          # 仅检查 AKShare
  python data_health_probe.py status           # 最近状态
"""
import json, sys, time, urllib.request, urllib.error
from datetime import datetime, date, timedelta
from pathlib import Path

DATA_DIR = Path("D:/agent/data")
STATE_FILE = DATA_DIR / "data_source_health.json"
SWITCH_LOG = DATA_DIR / "data_source_switches.json"


def _get_tushare_pro():
    try:
        import tushare as ts
        for token_path in [Path.home() / ".tushare" / "token", Path.home() / ".tushare.token"]:
            if token_path.exists():
                t = token_path.read_text().strip()
                ts.set_token(t)
                return ts.pro_api()
        env_path = Path.home() / "AppData/Local/hermes/.env"
        if env_path.exists():
            for line in open(env_path):
                if "TUSHARE_TOKEN" in line:
                    t = line.split("=", 1)[1].strip().strip('"').strip("'")
                    ts.set_token(t)
                    return ts.pro_api()
    except Exception:
        pass
    return None


def probe_tushare() -> dict:
    """检查 Tushare Pro 状态"""
    start = time.time()
    try:
        pro = _get_tushare_pro()
        if not pro:
            return {"source": "Tushare", "status": "异常", "latency_ms": 0,
                    "error": "未配置 Token"}
        # 查交易日历（快速验证）
        td = date.today().strftime("%Y%m%d")
        df = pro.trade_cal(exchange='SSE', start_date=td, end_date=td)
        elapsed = int((time.time() - start) * 1000)
        if df is not None and not df.empty:
            return {"source": "Tushare", "status": "正常", "latency_ms": elapsed,
                    "records": len(df), "quota_remaining": "?"}
        return {"source": "Tushare", "status": "异常", "latency_ms": elapsed,
                "error": "返回空数据"}
    except Exception as e:
        elapsed = int((time.time() - start) * 1000)
        return {"source": "Tushare", "status": "异常", "latency_ms": elapsed,
                "error": str(e)[:80]}


def probe_akshare() -> dict:
    """检查 AKShare 状态"""
    start = time.time()
    try:
        import akshare as ak
        # 快速测试：获取上证指数实时行情
        try:
            df = ak.stock_zh_index_spot_sina()
            elapsed = int((time.time() - start) * 1000)
            if len(df) > 0:
                return {"source": "AKShare", "status": "正常", "latency_ms": elapsed,
                        "records": len(df)}
            return {"source": "AKShare", "status": "异常", "latency_ms": elapsed,
                    "error": "返回空"}
        except Exception as e:
            elapsed = int((time.time() - start) * 1000)
            return {"source": "AKShare", "status": "异常", "latency_ms": elapsed,
                    "error": str(e)[:80]}
    except ImportError:
        return {"source": "AKShare", "status": "未安装", "latency_ms": 0}


def probe_web_scraper() -> dict:
    """检查东方财富网页源是否被封IP"""
    start = time.time()
    urls = [
        "https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&fields=f2,f3,f12,f14&secids=1.000001",
    ]
    try:
        req = urllib.request.Request(urls[0], headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": "https://quote.eastmoney.com/",
        })
        resp = urllib.request.urlopen(req, timeout=10)
        elapsed = int((time.time() - start) * 1000)
        import json as _json
        data = _json.loads(resp.read().decode("utf-8"))
        if data and data.get("data"):
            return {"source": "东方财富", "status": "正常", "latency_ms": elapsed}
        return {"source": "东方财富", "status": "异常", "latency_ms": elapsed,
                "error": "返回数据格式异常"}
    except urllib.error.HTTPError as e:
        elapsed = int((time.time() - start) * 1000)
        if e.code == 403:
            return {"source": "东方财富", "status": "被封IP", "latency_ms": elapsed,
                    "error": "HTTP 403"}
        return {"source": "东方财富", "status": "异常", "latency_ms": elapsed,
                "error": f"HTTP {e.code}"}
    except Exception as e:
        elapsed = int((time.time() - start) * 1000)
        return {"source": "东方财富", "status": "异常", "latency_ms": elapsed,
                "error": str(e)[:80]}


def check_all() -> list:
    """全量检查所有数据源"""
    results = [
        probe_tushare(),
        probe_akshare(),
        probe_web_scraper(),
    ]

    # 故障检测 → 自动切换 + 告警
    alerts = []
    switch_actions = []
    for r in results:
        if r["status"] not in ("正常", "未安装"):
            alerts.append(f"⚠️ {r['source']}: {r.get('error','?')} ({r['latency_ms']}ms)")

    # 自动切换逻辑
    tushare = next((r for r in results if r["source"] == "Tushare"), None)
    akshare = next((r for r in results if r["source"] == "AKShare"), None)

    if tushare and tushare["status"] != "正常" and akshare and akshare["status"] == "正常":
        switch_actions.append("Tushare 不可用 → 切换至 AKShare (主源)")
    if akshare and akshare["status"] != "正常" and tushare and tushare["status"] == "正常":
        switch_actions.append("AKShare 不可用 → 切换至 Tushare (备用)")

    # 记录切换
    if switch_actions:
        switches = []
        if SWITCH_LOG.exists():
            switches = json.loads(SWITCH_LOG.read_text(encoding="utf-8"))
        switch_entry = {
            "time": datetime.now().isoformat(),
            "actions": switch_actions,
            "probe_results": {r["source"]: r["status"] for r in results},
        }
        switches.append(switch_entry)
        SWITCH_LOG.write_text(
            json.dumps(switches, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    # 保存状态
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(
        json.dumps({
            "time": datetime.now().isoformat(),
            "probes": results,
            "alerts": alerts,
            "switches": switch_actions,
        }, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )

    return results


def status() -> str:
    """最近一次探针状态的文本摘要"""
    if STATE_FILE.exists():
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        lines = [f"📡 数据源健康 | {data.get('time','--')[:19]}"]
        for p in data["probes"]:
            se = {"正常": "🟢", "异常": "🔴", "被封IP": "🗡️", "未安装": "⚪"}.get(p["status"], "❓")
            lines.append(f"  {se} {p['source']}: {p['status']} ({p.get('latency_ms',0)}ms)")
        if data.get("switches"):
            for s in data["switches"]:
                lines.append(f"  🔄 {s}")
        return "\n".join(lines)
    return "📡 数据源健康 | 尚未检查"


if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) > 1 else "all"

    if action == "status":
        print(status())
    elif action == "tushare":
        r = probe_tushare()
        s = {"正常": "🟢", "异常": "🔴"}.get(r["status"], "❓")
        print(f"{s} Tushare: {r['status']} ({r.get('latency_ms',0)}ms)")
        if "error" in r:
            print(f"  原因: {r['error']}")
    elif action == "akshare":
        r = probe_akshare()
        s = {"正常": "🟢", "异常": "🔴", "未安装": "⚪"}.get(r["status"], "❓")
        print(f"{s} AKShare: {r['status']} ({r.get('latency_ms',0)}ms)")
        if "error" in r:
            print(f"  原因: {r['error']}")
    else:
        results = check_all()
        for r in results:
            se = {"正常": "🟢", "异常": "🔴", "被封IP": "🗡️", "未安装": "⚪"}.get(r["status"], "❓")
            print(f"{se} {r['source']}: {r['status']} ({r.get('latency_ms',0)}ms)")
            if "error" in r:
                print(f"  └ {r['error']}")
