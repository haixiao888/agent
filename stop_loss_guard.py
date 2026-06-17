#!/usr/bin/env python3
"""
自动止损守卫 (Auto Stop-Loss Guard)
===================================
门将A决策层：量化止损规则，不依赖情绪判断。

三级止损体系：
  Level 1 (软止损): 连续5日低于20日线 → 减半仓
  Level 2 (技术止损): 跌破近期低点 → 减半仓 + 飞书告警
  Level 3 (硬止损): 跌破成本22% → 全仓清出 + 飞书强告警

用法:
  python stop_loss_guard.py check          # 检查所有持仓
  python stop_loss_guard.py check --code 000963.SZ  # 单票
  python stop_loss_guard.py status         # 止损状态面板
"""

import json, sys
from datetime import datetime, date, timedelta
from pathlib import Path
import numpy as np

STATE_DIR = Path("D:/agent/data")
STATE_DIR.mkdir(parents=True, exist_ok=True)
POSITION_FILE = STATE_DIR / "position_store.json"
STOP_STATE_FILE = STATE_DIR / "stop_loss_state.json"

# ── 止损阈值 ──────────────────────────────────
HARD_STOP_PCT = -0.22        # 硬止损：跌22%全出
SOFT_BELOW_MA_DAYS = 5       # 连续N日低于20日线
RECENT_LOW_BREAK = -0.01     # 跌破近期低点1%

def load_stop_rules() -> dict:
    """从 triggers.json 和持仓数据动态构建止损规则（唯一止损源）"""
    rules = {}
    triggers_path = STATE_DIR / "triggers.json"
    positions_path = STATE_DIR / "current_positions.json"
    
    if triggers_path.exists():
        triggers = json.loads(triggers_path.read_text(encoding="utf-8"))
        for code, cfg in triggers.items():
            if code.startswith("_"):
                continue
            rules[code] = {
                "reduce_at": cfg.get("stop_loss"),
                "clear_at": round(cfg.get("stop_loss", 0) * 0.97, 2) if cfg.get("stop_loss") else None,
                "source": "triggers.json (dynamic)",
            }
    
    if positions_path.exists():
        positions = json.loads(positions_path.read_text(encoding="utf-8"))
        for p in positions:
            code = p.get("full_code", p.get("code", ""))
            if code and code not in rules:
                rules[code] = {
                    "reduce_at": round(p["cost"] * 0.95, 2),
                    "clear_at": round(p["cost"] * (1 + HARD_STOP_PCT), 2),
                    "source": "default (cost-derived)",
                }
    
    return rules if rules else {
        "000963.SZ": {"reduce_at": 27.18, "clear_at": 27.00, "source": "fallback"},
        "600298.SH": {"reduce_at": 33.50, "clear_at": 30.70, "source": "fallback"},
    }


def load_positions() -> dict:
    """动态读持仓，优先 QMT，fallback JSON"""
    positions_path = STATE_DIR / "current_positions.json"
    if positions_path.exists():
        ps = json.loads(positions_path.read_text(encoding="utf-8"))
        return {p.get("full_code", p.get("code", "")): {
            "name": p.get("name", p.get("code", "")),
            "cost": p.get("cost", 0),
            "shares": p.get("shares", 0),
        } for p in ps}
    # Fallback
    if POSITION_FILE.exists():
        data = json.loads(POSITION_FILE.read_text(encoding="utf-8"))
        return data.get("holdings", {})
    return {}


def load_stop_state() -> dict:
    if STOP_STATE_FILE.exists():
        return json.loads(STOP_STATE_FILE.read_text(encoding="utf-8"))
    return {}


def save_stop_state(state: dict):
    STOP_STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2),
                              encoding="utf-8")


def get_kline(code: str, days: int = 60):
    """获取K线数据"""
    try:
        from kb_engine import Collectors
        pro = Collectors._get_tushare_pro()
        if not pro:
            return None
        df = pro.daily(ts_code=code, limit=days)
        if df is None or df.empty:
            return None
        df = df.sort_values("trade_date")
        return {
            "closes": df["close"].values.astype(float),
            "dates": df["trade_date"].values,
        }
    except Exception:
        return None


def check_stock(code: str, name: str, cost: float, shares: float) -> dict:
    """检查单只股票的止损状态"""
    kline = get_kline(code, 60)
    if not kline:
        return {"code": code, "name": name, "status": "error", "msg": "无K线数据"}

    closes = kline["closes"]
    current = closes[-1]
    pnl_pct = (current / cost - 1) * 100
    pnl_amt = (current - cost) * shares

    result = {
        "code": code, "name": name,
        "cost": cost, "shares": shares,
        "current": round(float(current), 2),
        "pnl_pct": round(pnl_pct, 2),
        "pnl_amt": round(pnl_amt, 0),
        "alerts": [],
        "actions": [],
        "level": "normal",
    }

    # ── 动态止损规则（从 triggers.json 或持仓成本推导）──
    rules = load_stop_rules()
    rule = rules.get(code, {})
    if rule:
        clear_price = rule.get("clear_at")
        reduce_price = rule.get("reduce_at")

        # 无条件清仓线
        if clear_price and current <= clear_price:
            result["alerts"].append(
                f"🔴🔴 清仓线触发: {current:.2f} ≤ {clear_price:.2f}")
            result["actions"].append("⛔ 无条件清仓")
            result["level"] = "hard_stop"
            result["rule"] = rule
            return result

        # 分批减仓线
        if reduce_price and current <= reduce_price:
            result["alerts"].append(
                f"🟠 TradingAgents减仓线触发: {current:.2f} ≤ {reduce_price:.2f}")
            result["actions"].append("分批减仓 — TradingAgents建议")
            result["level"] = "soft_stop"

        result["rule"] = rule

    # ── Level 3: 通用硬止损（兜底）──
    hard_stop_price = round(cost * (1 + HARD_STOP_PCT), 2)
    if current <= hard_stop_price:
        result["alerts"].append(
            f"🔴🔴 硬止损触发: {current:.2f} ≤ {hard_stop_price:.2f} (成本{cost:.2f}的78%)")
        result["actions"].append("⛔ 全仓清出 — 立即执行")
        result["level"] = "hard_stop"
        return result

    # ── Level 1: 连续低于20日线 ──
    ma20 = float(np.mean(closes[-20:]))
    below_ma_count = 0
    for c in closes[-SOFT_BELOW_MA_DAYS:]:
        if c < ma20:
            below_ma_count += 1

    if below_ma_count >= SOFT_BELOW_MA_DAYS:
        result["alerts"].append(
            f"🟠 连续{SOFT_BELOW_MA_DAYS}日低于20日线 ({ma20:.2f})")
        result["actions"].append("减半仓")
        result["level"] = "soft_stop"

    # ── Level 2: 跌破近期低点 ──
    recent_low = float(min(closes[-20:]))
    if current <= recent_low * (1 + RECENT_LOW_BREAK):
        result["alerts"].append(
            f"🟠 跌破20日低点: {current:.2f} ≤ {recent_low:.2f}")
        if "减半仓" not in result["actions"]:
            result["actions"].append("减半仓")
        result["level"] = "soft_stop"

    # ── 附加信息 ──
    result["ma20"] = round(ma20, 2)
    result["ma60"] = round(float(np.mean(closes[-60:])), 2) if len(closes) >= 60 else None
    result["hard_stop_price"] = hard_stop_price
    result["recent_low"] = round(recent_low, 2)
    result["days_below_ma20"] = below_ma_count

    # 距止损距离
    result["dist_to_hard_stop"] = round((current / hard_stop_price - 1) * 100, 1)
    result["dist_to_ma20"] = round((current / ma20 - 1) * 100, 1)

    return result


def check_all() -> dict:
    """检查所有持仓"""
    positions = load_positions()
    # 无持仓数据时用 triggers 推导
    if not positions:
        rules = load_stop_rules()
        positions = {code: {"name": code, "cost": 0, "shares": 0} for code in rules}

    results = {
        "checked_at": datetime.now().isoformat(),
        "stocks": {},
        "summary": {"total": 0, "hard_stop": 0, "soft_stop": 0, "normal": 0},
    }

    for code, pos in positions.items():
        name = pos.get("name", code)
        cost = pos.get("cost", 0)
        shares = pos.get("shares", 0)
        r = check_stock(code, name, cost, shares)
        results["stocks"][code] = r
        results["summary"]["total"] += 1
        if r["level"] == "hard_stop":
            results["summary"]["hard_stop"] += 1
        elif r["level"] == "soft_stop":
            results["summary"]["soft_stop"] += 1
        else:
            results["summary"]["normal"] += 1

    # 持久化
    save_stop_state(results)
    return results


def print_report(results: dict):
    """格式化输出"""
    s = results["summary"]
    print(f"\n🛡️ 止损守卫 | {results['checked_at'][:19]}")
    print(f"   {'='*40}")
    print(f"   🔴硬止损: {s['hard_stop']} | 🟠软止损: {s['soft_stop']} | 🟢正常: {s['normal']}")

    for code, r in results["stocks"].items():
        print(f"\n  {r['name']} ({code})")
        print(f"  现价 {r['current']:.2f} | 成本 {r['cost']:.2f} | 浮亏 {r['pnl_pct']:+.2f}%")
        print(f"  20日线: {r['ma20']:.2f} | 距线 {r['dist_to_ma20']:+.1f}% | 低于{r['days_below_ma20']}天")
        print(f"  硬止损: {r['hard_stop_price']:.2f} | 距触发 {r['dist_to_hard_stop']:+.1f}%")
        for alert in r["alerts"]:
            print(f"  {alert}")
        for action in r["actions"]:
            print(f"  → {action}")


# ═══════════════════════════════════════════════════

if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="自动止损守卫")
    ap.add_argument("action", choices=["check", "status"])
    ap.add_argument("--code", default="")

    args = ap.parse_args()

    if args.action == "check":
        if args.code:
            positions = load_positions()
            pos = positions.get(args.code, {"name": args.code, "cost": 0, "shares": 0})
            r = check_stock(args.code, pos["name"], pos["cost"], pos["shares"])
            results = {"stocks": {args.code: r}, "summary": {}}
        else:
            results = check_all()
        print_report(results)

    elif args.action == "status":
        state = load_stop_state()
        if state:
            print_report(state)
        else:
            print("无止损状态记录，请先运行 check")
