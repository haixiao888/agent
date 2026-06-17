#!/usr/bin/env python3
"""
交易日 + 大盘风控 + QMT守护
============================
用法:
  python sentinel.py is_trade_day             # 今天是否交易日
  python sentinel.py market_risk              # 大盘风控检查
  python sentinel.py qmt_guard                # QMT 进程守护
  python sentinel.py full                     # 全量检查
"""
import json, sys, subprocess, time, urllib.request, os
from datetime import datetime, date, timedelta
from pathlib import Path

STATE_FILE = Path("D:/agent/data/sentinel.json")
STATE_FILE.parent.mkdir(parents=True, exist_ok=True)

# ── 飞书告警配置 ──────────────────────────────────────
FEISHU_CHAT_ID = "oc_2a4eebb94289379209d1e78a7d0a4642"
ENV_PATH = os.path.expandvars(r"%LOCALAPPDATA%\hermes\.env")
ALERT_DEBOUNCE_MINUTES = 30  # 同一故障不重复告警


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"market_days": [], "qmt_restarts": 0, "last_check": ""}


def save_state(s: dict):
    s["last_check"] = datetime.now().isoformat()
    STATE_FILE.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")


# ═══════════════════════════════════════════════
#  飞书告警
# ═══════════════════════════════════════════════

def _get_feishu_token() -> str | None:
    """从 .env 读取凭据并获取 tenant_access_token"""
    app_id = None
    app_secret = None
    try:
        with open(ENV_PATH, "rb") as f:
            for line in f:
                l = line.decode("utf-8", errors="replace").strip()
                if "FEISHU_APP_ID" in l and "SECRET" not in l:
                    app_id = l.split("=", 1)[1].strip()
                if "FEISHU" in l and "SECRET" in l:
                    app_secret = l.split("=", 1)[1].strip()
    except Exception:
        return None

    if not app_id or not app_secret:
        return None

    try:
        body = json.dumps({"app_id": app_id, "app_secret": app_secret}).encode()
        req = urllib.request.Request(
            "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
            data=body,
            headers={"Content-Type": "application/json"},
        )
        res = json.loads(urllib.request.urlopen(req).read())
        if res.get("code") != 0:
            return None
        return res["tenant_access_token"]
    except Exception:
        return None


def send_feishu_alert(message: str) -> bool:
    """发送飞书文本消息到群聊。成功返回 True。"""
    token = _get_feishu_token()
    if not token:
        return False
    try:
        content = json.dumps({"text": message})
        body = json.dumps({
            "receive_id": FEISHU_CHAT_ID,
            "msg_type": "text",
            "content": content,
        }).encode()
        req = urllib.request.Request(
            "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=chat_id",
            data=body,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
        )
        res = json.loads(urllib.request.urlopen(req).read())
        return res.get("code") == 0
    except Exception:
        return False


def _should_debounce(s: dict) -> bool:
    """检查是否应该发送告警（避免频繁重复）"""
    last_alert = s.get("last_feishu_alert", "")
    if not last_alert:
        return True
    try:
        elapsed = (datetime.now() - datetime.fromisoformat(last_alert)).total_seconds() / 60
        return elapsed >= ALERT_DEBOUNCE_MINUTES
    except Exception:
        return True


# ═══════════════════════════════════════════════
#  ① 交易日判断 (Tushare trade_cal)
# ═══════════════════════════════════════════════

def is_trade_day(check_date: date = None) -> dict:
    """用 Tushare trade_cal 判断是否为交易日"""
    if check_date is None:
        check_date = date.today()

    try:
        from kb_engine import Collectors
        pro = Collectors._get_tushare_pro()
        if not pro:
            # 降级：Python 周几判断
            is_trade = check_date.weekday() < 5
            return {"is_trade_day": is_trade, "method": "weekday_fallback",
                    "date": check_date.isoformat()}

        df = pro.trade_cal(
            exchange="SSE",
            start_date=check_date.strftime("%Y%m%d"),
            end_date=check_date.strftime("%Y%m%d"),
        )
        if df is not None and not df.empty:
            is_open = int(df.iloc[0]["is_open"]) == 1
            return {"is_trade_day": is_open, "method": "tushare_trade_cal",
                    "date": check_date.isoformat()}

    except Exception:
        pass

    # 最终降级
    return {"is_trade_day": check_date.weekday() < 5, "method": "weekday_fallback",
            "date": check_date.isoformat()}


# ═══════════════════════════════════════════════
#  ② 大盘风控 (沪深300 连续下跌/单日暴跌 → 空仓)
# ═══════════════════════════════════════════════

def market_risk() -> dict:
    """大盘风控检查"""
    result = {"alerts": [], "action": "正常", "position_cap": 1.0}

    try:
        from kb_engine import Collectors
        pro = Collectors._get_tushare_pro()
        if not pro:
            return {"error": "Tushare 不可用"}

        # 取沪深300最近10天（指数用 index_daily，非 daily）
        df = pro.index_daily(ts_code="000300.SH", limit=15)
        if df is None or df.empty:
            return {"error": "无沪深300数据"}

        df = df.sort_values("trade_date")
        closes = df["close"].values
        pct_chg = df["pct_chg"].values

        if len(closes) < 5:
            return {"error": "数据不足"}

        latest = closes[-1]
        today_pct = pct_chg[-1]
        result["latest"] = round(float(latest), 2)
        result["today_pct"] = round(float(today_pct), 2)

        # 单日跌 > 2%
        if today_pct < -2:
            result["alerts"].append(f"🔴 沪深300单日跌{abs(today_pct):.1f}% > 2% → 强制空仓建议")
            result["action"] = "强制空仓"
            result["position_cap"] = 0.0

        # 连续3天下跌
        if len(pct_chg) >= 3:
            last3 = pct_chg[-3:]
            if all(x < 0 for x in last3):
                result["alerts"].append(f"🔴 沪深300连续3天下跌 → 强制空仓建议")
                result["action"] = "强制空仓"
                result["position_cap"] = 0.0

        # 20日均线下方 → 仓位上限30%
        ma20 = float(closes[-20:].mean()) if len(closes) >= 20 else 0
        if ma20 > 0 and latest < ma20:
            result["alerts"].append(f"🟡 沪深300在20日线下({latest:.0f}<{ma20:.0f}) → 仓位上限30%")
            if result["position_cap"] > 0.3:
                result["position_cap"] = 0.3
            result["ma20"] = round(ma20, 2)

        if not result["alerts"]:
            result["alerts"].append("🟢 大盘正常")

    except Exception as e:
        result["error"] = str(e)[:100]

    return result


# ═══════════════════════════════════════════════
#  ③ QMT 进程守护
# ═══════════════════════════════════════════════

def qmt_guard() -> dict:
    """检查 QMT 进程是否存活，未运行则重启，连续3次失败飞书告警"""
    s = load_state()
    restart_count = s.get("qmt_restarts", 0)
    result = {"qmt_running": False, "action": "无", "restart_count": restart_count}

    try:
        # 检查 QMT 进程
        output = subprocess.run(
            ['tasklist', '/fi', 'IMAGENAME eq XtMiniQmt.exe'],
            capture_output=True, text=True, timeout=10, encoding='gbk'
        )
        if 'XtMiniQmt.exe' in output.stdout:
            result["qmt_running"] = True
            # QMT 在运行 → 重置计数器
            if restart_count > 0:
                s["qmt_restarts"] = 0
                result["action"] = f"正常 (计数器已从{restart_count}重置)"
            else:
                result["action"] = "正常"
            save_state(s)
            return result
        else:
            result["qmt_running"] = False
            s["qmt_restarts"] = restart_count + 1
            result["restart_count"] = s["qmt_restarts"]
            result["action"] = f"QMT 未运行 (第{s['qmt_restarts']}次)"

            # 尝试重启
            qmt_path = r"C:\国金证券QMT交易端\bin.x64\XtMiniQmt.exe"
            restart_ok = False
            if Path(qmt_path).exists():
                try:
                    subprocess.Popen([qmt_path], shell=True)
                    result["action"] += " → 已尝试重启"
                    restart_ok = True
                except Exception as e:
                    result["action"] += f" → 重启失败: {e}"
            else:
                result["action"] += " → QMT路径不存在"

            # 连续3次失败 → 飞书告警
            if s["qmt_restarts"] >= 3 and _should_debounce(s):
                now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                alert_msg = (
                    f"🚨 QMT 进程守护告警\n"
                    f"时间：{now_str}\n"
                    f"事件：XtMiniQmt.exe 连续{s['qmt_restarts']}次检测不到\n"
                    f"重启结果：{'已尝试自动重启' if restart_ok else '重启失败'}\n"
                    f"建议：请检查 QMT 交易端，必要时手动启动"
                )
                success = send_feishu_alert(alert_msg)
                if success:
                    s["last_feishu_alert"] = datetime.now().isoformat()
                    result["action"] += " | 飞书告警已发送"
                else:
                    result["action"] += " | 飞书告警失败"

    except Exception as e:
        result["action"] = f"检查失败: {e}"

    save_state(s)
    return result


# ═══════════════════════════════════════════════

if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["is_trade_day", "market_risk", "qmt_guard", "full"])
    args = ap.parse_args()

    if args.action == "is_trade_day":
        r = is_trade_day()
        print(f"{'✅' if r['is_trade_day'] else '❌'} 交易日: {r['is_trade_day']} ({r['method']})")
        sys.exit(0 if r["is_trade_day"] else 1)

    elif args.action == "market_risk":
        r = market_risk()
        print(json.dumps(r, ensure_ascii=False, indent=2, default=str))

    elif args.action == "qmt_guard":
        r = qmt_guard()
        print(json.dumps(r, ensure_ascii=False, indent=2))

    elif args.action == "full":
        print("=== 交易日 ===")
        t = is_trade_day()
        print(f"  {'✅' if t['is_trade_day'] else '❌'} {t['date']} ({t['method']})")

        if t["is_trade_day"]:
            print("\n=== 大盘风控 ===")
            m = market_risk()
            for a in m.get("alerts", []):
                print(f"  {a}")
            print(f"  仓位上限: {m.get('position_cap', 1.0)*100:.0f}%")

        print("\n=== QMT 守护 ===")
        q = qmt_guard()
        print(f"  QMT: {q['action']}")
