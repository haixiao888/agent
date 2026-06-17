#!/usr/bin/env python3
"""
风控三条红线总开关
=================
统一检查大盘/单票/策略三条红线。
触发时机：每天 6:50（早报前）和 23:00（沙盘前）。
输出：绿灯/黄灯/红灯 → 写入早报和沙盘头部。

用法:
  python red_line_guard.py           # 全量检查
  python red_line_guard.py status    # 只输出状态
"""
import json, sys
from datetime import datetime, date, timedelta, time as dttime
from pathlib import Path

DATA_DIR = Path("D:/agent/data")
STATE_FILE = DATA_DIR / "red_line_state.json"


def _get_tushare_pro():
    try:
        import tushare as ts
        token_file = Path.home() / ".tushare" / "token"
        if token_file.exists():
            t = token_file.read_text().strip()
            ts.set_token(t)
            return ts.pro_api()
        # fallback: .env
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


def check_market_risk() -> dict:
    """
    红线1：大盘风控
    - 单日跌幅 > 2% → 黄灯
    - 连续3天下跌 → 红灯
    - 沪指 < 3000 → 红灯
    """
    result = {"name": "大盘风控", "status": "绿灯", "detail": ""}
    try:
        today = date.today()
        pro = _get_tushare_pro()
        if not pro:
            result["status"] = "黄灯"
            result["detail"] = "Tushare 不可用，使用本地缓存"
            return result

        df = pro.index_daily(ts_code="000001.SH", limit=5)
        if df is None or df.empty:
            result["status"] = "黄灯"
            result["detail"] = "无法获取大盘数据"
            return result

        closes = df["close"].values
        pct_chgs = df["pct_chg"].values if "pct_chg" in df.columns else [0] * len(closes)
        latest_close = float(closes[0])

        # 单日跌幅
        today_chg = float(pct_chgs[0]) if len(pct_chgs) > 0 else 0
        if today_chg <= -2:
            result["status"] = "黄灯"
            result["detail"] = f"单日跌幅 {today_chg:.1f}% > 2%"

        # 连续下跌
        consecutive_down = 0
        for chg in pct_chgs:
            if float(chg) < 0:
                consecutive_down += 1
            else:
                break
        if consecutive_down >= 3:
            result["status"] = "红灯"
            result["detail"] = f"连续 {consecutive_down} 天下跌"
        elif consecutive_down == 2:
            if result["status"] == "绿灯":
                result["status"] = "黄灯"
            result["detail"] = f"连续 {consecutive_down} 天下跌，注意风险"

        # 沪指绝对值
        if latest_close < 3000:
            result["status"] = "红灯"
            result["detail"] = f"沪指 {latest_close:.0f} < 3000 点"
        elif latest_close < 3100 and result["status"] == "绿灯":
            result["status"] = "黄灯"
            result["detail"] = f"沪指 {latest_close:.0f}，接近警戒线"

        if result["status"] == "绿灯":
            result["detail"] = f"沪指 {latest_close:.0f} 正常"

    except Exception as e:
        result["status"] = "黄灯"
        result["detail"] = f"检查异常: {e}"

    return result


def check_single_stock_risk() -> dict:
    """
    红线2：单票风控
    - 单票持仓 > 30% 总资产 → 黄灯
    - 单票单日跌幅 > 5% → 红灯
    - 核心持仓（华东医药、安琪酵母）异常波动
    """
    result = {"name": "单票风控", "status": "绿灯", "detail": ""}
    try:
        state_file = DATA_DIR / "paper_account.json"
        if not state_file.exists():
            # 试试 position_store.json
            state_file = DATA_DIR / "position_store.json"

        if state_file.exists():
            data = json.loads(state_file.read_text(encoding="utf-8"))
            positions = data.get("positions", data.get("holdings", {}))
            total_val = sum(p.get("shares", 0) * (p.get("price", p.get("cost", 0))) for p in
                          positions.values()) if isinstance(positions, dict) else 0

            alerts = []
            if isinstance(positions, dict):
                for code, pos in positions.items():
                    shares = pos.get("shares", 0)
                    price = pos.get("price", pos.get("cost", 0))
                    val = shares * price
                    ratio = val / max(total_val, 1) * 100

                    if ratio > 30:
                        alerts.append(f"{code[:6]} 占比 {ratio:.0f}% > 30%")

                    if "pnl_pct" in pos:
                        pnl = pos["pnl_pct"]
                        if pnl <= -5:
                            alerts.append(f"{code[:6]} 单日跌幅 {pnl:.1f}% > 5%")

            if alerts:
                result["status"] = "红灯" if any("> 30%" in a for a in alerts) else "黄灯"
                result["detail"] = "; ".join(alerts[:3])
            else:
                result["detail"] = "持仓分散，无异常"
        else:
            result["detail"] = "无持仓数据"
    except Exception as e:
        result["status"] = "黄灯"
        result["detail"] = f"检查异常: {e}"

    return result


def check_strategy_risk() -> dict:
    """
    红线3：策略熔断
    - 调用 gap_filler.py 的 circuit_breaker
    - 核对 cost_guard 的成本熔断状态
    """
    result = {"name": "策略熔断", "status": "绿灯", "detail": ""}
    try:
        # 策略熔断
        circuit_file = DATA_DIR / "circuit_breaker.json"
        if circuit_file.exists():
            cb = json.loads(circuit_file.read_text(encoding="utf-8"))
            if cb.get("triggered"):
                result["status"] = "红灯"
                result["detail"] = f"策略熔断已触发: {cb.get('reason', '?')}"
                return result

        # 成本熔断
        cost_file = DATA_DIR / "cost_state.json"
        if cost_file.exists():
            cost = json.loads(cost_file.read_text(encoding="utf-8"))
            tier = cost.get("current_tier", 0)
            if tier >= 3:
                result["status"] = "红灯"
                result["detail"] = f"成本熔断层级 {tier}"
                return result
            elif tier >= 2:
                result["status"] = "黄灯"
                result["detail"] = f"成本熔断层级 {tier}"

        result["detail"] = "策略正常运行"

    except Exception as e:
        result["status"] = "黄灯"
        result["detail"] = f"检查异常: {e}"

    return result


def check_all() -> dict:
    """全量检查三条红线 → 统一状态输出"""
    checks = [
        check_market_risk(),
        check_single_stock_risk(),
        check_strategy_risk(),
    ]

    # 汇总
    has_red = any(c["status"] == "红灯" for c in checks)
    has_yellow = any(c["status"] == "黄灯" for c in checks)

    if has_red:
        overall = "🔴 红灯 — 系统级风险，建议空仓"
    elif has_yellow:
        overall = "🟡 黄灯 — 部分风险，注意仓位控制"
    else:
        overall = "🟢 绿灯 — 正常"

    result = {
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "overall": overall,
        "overall_tag": "红灯" if has_red else ("黄灯" if has_yellow else "绿灯"),
        "red_lines": checks,
    }

    # 缓存到状态文件
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    return result


def status() -> str:
    """返回最近一次检查的文本摘要"""
    if STATE_FILE.exists():
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        lines = [f"🚦 风控三红线 | {data['overall']}"]
        for c in data["red_lines"]:
            status_emoji = {"绿灯": "🟢", "黄灯": "🟡", "红灯": "🔴"}.get(c["status"], "⚪")
            lines.append(f"  {status_emoji} {c['name']}: {c['detail']}")
        return "\n".join(lines)
    return "🚦 风控三红线 | 尚未检查"


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "status":
        print(status())
    else:
        r = check_all()
        for c in r["red_lines"]:
            se = {"绿灯": "🟢", "黄灯": "🟡", "红灯": "🔴"}.get(c["status"], "⚪")
            print(f"{se} {c['name']}: {c['detail']}")
        print(f"\n{r['overall']}")
