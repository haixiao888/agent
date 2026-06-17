#!/usr/bin/env python3
"""
100万模拟盘系统
================
- 真实佣金：万0.845 (不免5, 最低5元) + 印花税0.05% + 过户费0.001%
- 止损止盈：硬止损-8% + ATR跟踪 + 均线 + 时间止损
- 风控：单票≤20%, 最多5只, 单笔≥6万, 大盘20日线下仓位≤30%

用法:
  python paper_trader.py status               # 账户概览
  python paper_trader.py buy <code> <shares>   # 买入 (次日开盘价)
  python paper_trader.py sell <code> [shares]  # 卖出
  python paper_trader.py check                 # 止损检查
  python paper_trader.py history              # 交易记录
"""
import json, sys, time
from datetime import datetime, date, timedelta
from pathlib import Path
from dataclasses import dataclass, field
from typing import Optional, List, Dict

# ── 全局常量 ──────────────────────────────────
COMMISSION_RATE = 0.0000845    # 万0.845 = 0.00845%
MIN_COMMISSION = 5.0           # 不免5, 最低5元
STAMP_TAX_RATE = 0.0005        # 0.05% (卖出)
TRANSFER_FEE_RATE = 0.00001    # 0.001% (沪市双向)
INITIAL_CAPITAL = 1_000_000    # 100万
MIN_TRADE_AMOUNT = 60_000      # 单笔 ≥ 6万
MAX_POSITIONS = 5              # 最多5只
MAX_SINGLE_RATIO = 0.20        # 单票 ≤ 20%
HARD_STOP = -0.08              # -8% 硬止损底线
ATR_MULTIPLIER = 2.5           # ATR乘数
ATR_PERIOD = 14                # ATR周期
TIME_STOP_WARN = 5             # 5天横盘建议
TIME_STOP_FORCE = 10           # 10天强制重估
SLIPPAGE_BUY = 0.001           # 买入滑点 0.1%
SLIPPAGE_SELL = -0.001         # 卖出滑点 -0.1%

STATE_FILE = Path("D:/agent/data/paper_account.json")
HISTORY_FILE = Path("D:/agent/data/paper_history.json")
STATE_FILE.parent.mkdir(parents=True, exist_ok=True)

PORTFOLIO_MAP = {"000963.SZ": "华东医药", "600298.SH": "安琪酵母"}


# ── 数据模型 ──────────────────────────────────

@dataclass
class Position:
    code: str
    name: str
    shares: int
    cost: float          # 买入均价(含佣金)
    entry_date: str       # YYYY-MM-DD
    entry_price: float    # 买入价(不含佣金)
    highest_since_entry: float = 0  # ATR止盈用最高价
    last_check_date: str = ""

    def market_value(self, price: float) -> float:
        return self.shares * price

    def pnl(self, price: float) -> float:
        return (price - self.cost) * self.shares

    def pnl_pct(self, price: float) -> float:
        return (price / self.cost - 1) * 100 if self.cost > 0 else 0


@dataclass
class Account:
    cash: float = INITIAL_CAPITAL
    positions: Dict[str, Position] = field(default_factory=dict)
    total_commission: float = 0.0
    total_stamp_tax: float = 0.0
    total_transfer_fee: float = 0.0
    trade_count: int = 0
    created: str = field(default_factory=lambda: date.today().isoformat())
    updated: str = ""

    def total_value(self, prices: dict) -> float:
        pos_val = sum(p.market_value(prices.get(c, 0)) for c, p in self.positions.items())
        return self.cash + pos_val

    def total_pnl(self, prices: dict) -> float:
        return self.total_value(prices) - INITIAL_CAPITAL

    def total_pnl_pct(self, prices: dict) -> float:
        return (self.total_value(prices) / INITIAL_CAPITAL - 1) * 100


@dataclass
class Trade:
    type: str             # buy / sell
    code: str
    name: str
    shares: int
    price: float
    amount: float         # price * shares
    commission: float
    stamp_tax: float      # 仅卖出
    transfer_fee: float
    net_amount: float     # 实际收付
    date: str
    time: str


# ── 佣金计算 ──────────────────────────────────

def calc_commission(amount: float, is_sell: bool = False, is_sh: bool = False) -> dict:
    """计算佣金+印花税+过户费"""
    commission = max(amount * COMMISSION_RATE, MIN_COMMISSION)
    stamp_tax = amount * STAMP_TAX_RATE if is_sell else 0
    transfer_fee = amount * TRANSFER_FEE_RATE if is_sh else 0
    return {
        "commission": round(commission, 2),
        "stamp_tax": round(stamp_tax, 2),
        "transfer_fee": round(transfer_fee, 2),
        "total_fee": round(commission + stamp_tax + transfer_fee, 2),
    }


# ── 持久化 ────────────────────────────────────

def load_account() -> Account:
    if STATE_FILE.exists():
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        acc = Account(**{k: v for k, v in data.items() if k != "positions"})
        acc.positions = {c: Position(**p) for c, p in data.get("positions", {}).items()}
        return acc
    return Account()


def save_account(acc: Account):
    acc.updated = datetime.now().isoformat()
    data = {
        "cash": acc.cash, "total_commission": acc.total_commission,
        "total_stamp_tax": acc.total_stamp_tax, "total_transfer_fee": acc.total_transfer_fee,
        "trade_count": acc.trade_count, "created": acc.created, "updated": acc.updated,
        "positions": {c: {
            "code": p.code, "name": p.name, "shares": p.shares, "cost": p.cost,
            "entry_date": p.entry_date, "entry_price": p.entry_price,
            "highest_since_entry": p.highest_since_entry, "last_check_date": p.last_check_date,
        } for c, p in acc.positions.items()},
    }
    STATE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def load_history() -> List[Trade]:
    if HISTORY_FILE.exists():
        return [Trade(**t) for t in json.loads(HISTORY_FILE.read_text(encoding="utf-8"))]
    return []


def save_trade(trade: Trade):
    history = load_history()
    history.append(trade)
    HISTORY_FILE.write_text(json.dumps([{
        "type": t.type, "code": t.code, "name": t.name, "shares": t.shares,
        "price": t.price, "amount": t.amount, "commission": t.commission,
        "stamp_tax": t.stamp_tax, "transfer_fee": t.transfer_fee,
        "net_amount": t.net_amount, "date": t.date, "time": t.time,
    } for t in history], ensure_ascii=False, indent=2), encoding="utf-8")


# ── 行情获取 ──────────────────────────────────

CLOSE_CACHE_FILE = Path(r"D:\agent\data\close_cache.json")

def _load_close_cache() -> dict:
    """加载收盘价缓存（21:30 Tushare同步时更新）"""
    if CLOSE_CACHE_FILE.exists():
        try:
            return json.loads(CLOSE_CACHE_FILE.read_text(encoding="utf-8"))
        except:
            pass
    return {}

def get_price(code: str) -> Optional[float]:
    """获取最新价 (QMT > Tushare > 收盘缓存)"""
    # Try QMT first
    try:
        import sys; sys.path.append(r'C:\国金证券QMT交易端\bin.x64\Lib\site-packages')
        from xtquant import xtdata
        tick = xtdata.get_full_tick([code])
        if code in tick and tick[code].get('lastPrice', 0) > 0:
            return tick[code]['lastPrice']
    except Exception:
        pass

    # Fallback to Tushare
    try:
        from kb_engine import Collectors
        daily = Collectors.collect_sentiment_daily()
        if daily:
            for r in daily:
                if r.stock_code == code:
                    return r.metadata['close']
    except Exception:
        pass

    # Last resort: 收盘价缓存（盘前无实时行情时用）
    cache = _load_close_cache()
    if code in cache:
        return cache[code].get('close')

    return None


def get_atr(code: str, period: int = ATR_PERIOD) -> float:
    """计算 ATR (Average True Range)"""
    try:
        import tushare as ts
        from kb_engine import Collectors
        pro = Collectors._get_tushare_pro()
        if not pro: return 0
        # 取最近 period+1 天日线
        df = pro.daily(ts_code=code, limit=period + 5)
        if df is None or df.empty: return 0
        df = df.sort_values("trade_date").tail(period + 1)
        df['tr'] = df.apply(lambda r: max(
            r['high'] - r['low'],
            abs(r['high'] - r['pre_close']),
            abs(r['low'] - r['pre_close'])), axis=1)
        return float(df['tr'].tail(period).mean())
    except Exception:
        return 0


def get_ma(code: str, days: int = 20) -> float:
    """获取均线"""
    try:
        from kb_engine import Collectors
        pro = Collectors._get_tushare_pro()
        if not pro: return 0
        df = pro.daily(ts_code=code, limit=days + 5)
        if df is None or df.empty: return 0
        return float(df.sort_values("trade_date").tail(days)['close'].mean())
    except Exception:
        return 0


# ── 交易操作 ──────────────────────────────────

def buy_stock(code: str, shares: int, price: float = None) -> dict:
    """买入股票 (次日开盘价)"""
    acc = load_account()

    # 风控检查
    if len(acc.positions) >= MAX_POSITIONS:
        return {"error": f"已达最大持仓数 {MAX_POSITIONS} 只"}

    if price is None:
        price = get_price(code)
    if not price or price <= 0:
        return {"error": f"无法获取 {code} 价格"}

    amount = price * shares
    if amount < MIN_TRADE_AMOUNT:
        return {"error": f"单笔 {amount:.0f}元 < {MIN_TRADE_AMOUNT/10000:.0f}万 最低限额"}

    if amount > acc.cash:
        return {"error": f"资金不足: 需要 {amount:.0f}元, 可用 {acc.cash:.0f}元"}

    # 单票上限检查
    current_prices = {c: price for c in acc.positions}  # 简化：用当前价
    total_val = acc.total_value(current_prices) + amount
    if amount / total_val > MAX_SINGLE_RATIO:
        return {"error": f"单票 {amount/total_val*100:.1f}% > {MAX_SINGLE_RATIO*100:.0f}% 上限"}

    # ATR自适应仓位: 高波动减仓, 低波动加仓
    atr = get_atr(code)
    if atr > 0 and price > 0:
        vol_ratio = atr / price  # 波动率
        if vol_ratio > 0.04:     # >4%日波动 → 仓位打7折
            shares = int(shares * 0.7)
        elif vol_ratio > 0.03:   # >3% → 打8折
            shares = int(shares * 0.8)
        elif vol_ratio < 0.015:  # <1.5% → 加10%
            shares = int(shares * 1.1)
        if shares <= 0:
            return {"error": f"ATR自适应后股数为0 (波动率{vol_ratio:.1%})"}
        amount = price * shares  # 重新计算金额
        # 重新检查单票上限
        if amount / total_val > MAX_SINGLE_RATIO:
            return {"error": f"单票 {amount/total_val*100:.1f}% > {MAX_SINGLE_RATIO*100:.0f}% 上限"}

    # 大盘风控 (20日均线下方 → 仓位≤30%)
    # 简化：获取沪深300
    try:
        ma20_market = get_ma("000300.SH", 20)
        if ma20_market > 0 and price < ma20_market:
            pos_after = sum(p.market_value(price) for p in acc.positions.values()) + amount
            if pos_after / (acc.cash + pos_after) > 0.30:
                return {"error": "大盘20日线下, 总仓位不能超过30%"}
    except Exception:
        pass

    # 计算佣金（含滑点）
    is_sh = code.endswith(".SH")
    slippage = amount * SLIPPAGE_BUY  # 买入滑点: 实际成交价略高
    fees = calc_commission(amount, is_sell=False, is_sh=is_sh)
    total_cost = amount + slippage + fees["total_fee"]

    if total_cost > acc.cash:
        return {"error": f"资金不足(含佣金): 需要 {total_cost:.0f}元"}

    # 执行买入
    acc.cash -= total_cost
    name = PORTFOLIO_MAP.get(code, code)

    if code in acc.positions:
        # 加仓：重新计算成本
        p = acc.positions[code]
        total_shares = p.shares + shares
        total_cost_basis = p.shares * p.cost + total_cost
        p.shares = total_shares
        p.cost = total_cost_basis / total_shares
    else:
        acc.positions[code] = Position(
            code=code, name=name, shares=shares,
            cost=total_cost / shares,  # 含佣金均价
            entry_date=date.today().isoformat(),
            entry_price=price,
            highest_since_entry=price,
        )

    acc.total_commission += fees["commission"]
    acc.total_transfer_fee += fees["transfer_fee"]
    acc.trade_count += 1

    trade = Trade(
        type="buy", code=code, name=name, shares=shares, price=price,
        amount=amount, commission=fees["commission"], stamp_tax=0,
        transfer_fee=fees["transfer_fee"], net_amount=-total_cost,
        date=date.today().isoformat(), time=datetime.now().strftime("%H:%M:%S"),
    )

    save_account(acc)
    save_trade(trade)

    return {
        "success": True,
        "code": code, "name": name, "shares": shares, "price": price,
        "amount": amount, "fees": fees["total_fee"],
        "cash_remaining": acc.cash,
        "position_pct": f"{amount / acc.total_value({code: price}) * 100:.1f}%",
    }


def sell_stock(code: str, shares: int = None, price: float = None) -> dict:
    """卖出股票"""
    acc = load_account()
    if code not in acc.positions:
        return {"error": f"未持有 {code}"}

    p = acc.positions[code]
    if shares is None:
        shares = p.shares
    if shares > p.shares:
        return {"error": f"持仓不足: 持有 {p.shares}股, 试图卖 {shares}股"}

    if price is None:
        price = get_price(code)
    if not price or price <= 0:
        return {"error": f"无法获取 {code} 价格"}

    amount = price * shares
    is_sh = code.endswith(".SH")
    slippage = amount * SLIPPAGE_SELL  # 卖出滑点: 实际成交价略低
    fees = calc_commission(amount, is_sell=True, is_sh=is_sh)
    net_receive = amount + slippage - fees["total_fee"]
    acc.cash += net_receive
    acc.total_commission += fees["commission"]
    acc.total_stamp_tax += fees["stamp_tax"]
    acc.total_transfer_fee += fees["transfer_fee"]
    acc.trade_count += 1

    # 部分卖出
    sell_pnl = (price - p.cost) * shares
    if shares == p.shares:
        del acc.positions[code]
    else:
        p.shares -= shares

    trade = Trade(
        type="sell", code=code, name=p.name, shares=shares, price=price,
        amount=amount, commission=fees["commission"], stamp_tax=fees["stamp_tax"],
        transfer_fee=fees["transfer_fee"], net_amount=net_receive,
        date=date.today().isoformat(), time=datetime.now().strftime("%H:%M:%S"),
    )

    save_account(acc)
    save_trade(trade)

    return {
        "success": True,
        "code": code, "name": p.name, "shares": shares, "price": price,
        "amount": amount, "fees": fees["total_fee"],
        "net_receive": net_receive, "pnl": round(sell_pnl, 2),
        "pnl_pct": f"{(price/p.cost - 1)*100:+.2f}%",
        "cash_remaining": acc.cash,
    }


# ── 止损检查 ──────────────────────────────────

def check_stops() -> List[dict]:
    """检查所有持仓的止损/止盈信号"""
    acc = load_account()
    alerts = []

    for code, p in acc.positions.items():
        price = get_price(code)
        if not price or price <= 0:
            continue

        pnl_pct = p.pnl_pct(price)
        name = p.name

        # 1. ATR动态止损: 硬止损-8%为底线, 高波动收紧至-5%
        atr_val = get_atr(code)
        effective_stop = HARD_STOP
        vol_ratio = 0
        if atr_val > 0 and price > 0:
            vol_ratio = atr_val / price
            if vol_ratio > 0.04:
                effective_stop = -0.05
            elif vol_ratio > 0.03:
                effective_stop = -0.06
        if pnl_pct <= effective_stop * 100:
            alerts.append({
                "level": "🔴 atr_stop", "code": code, "name": name,
                "price": price, "pnl_pct": pnl_pct, "pnl": p.pnl(price),
                "action": f"ATR动态止损触发 {effective_stop*100:.0f}% (波动率{vol_ratio if atr_val>0 else 0:.1%})",
            })

        # 2. ATR 跟踪止盈 + 固定止盈
        if pnl_pct > 0:
            # 固定止盈: 盈利>12% → 建议减仓50%
            if pnl_pct >= 12:
                alerts.append({
                    "level": "🟢 take_profit", "code": code, "name": name,
                    "price": price, "pnl_pct": pnl_pct,
                    "action": f"固定止盈触发 {pnl_pct:.1f}% → 建议减仓50%",
                })
            atr = get_atr(code)
            if atr > 0:
                trailing_stop = p.highest_since_entry - ATR_MULTIPLIER * atr
                if price <= trailing_stop and pnl_pct > 3:
                    alerts.append({
                        "level": "🟡 atr_trail", "code": code, "name": name,
                        "price": price, "trailing_stop": trailing_stop,
                        "atr": atr, "action": f"ATR跟踪止盈触发 {trailing_stop:.2f} (已锁定{((price-p.cost)/p.cost*100):.1f}%)",
                    })

        # 3. 均线跟踪
        for ma_days, action in [(10, "预警"), (20, "收紧止损"), (60, "减仓50%")]:
            ma = get_ma(code, ma_days)
            if ma > 0 and price < ma:
                alerts.append({
                    "level": "🟡" if ma_days == 10 else "🟠",
                    "code": code, "name": name, "price": price, "ma": ma,
                    "ma_days": ma_days, "action": f"跌破{ma_days}日均线 → {action}",
                })

        # 4. 时间止损
        try:
            entry = datetime.strptime(p.entry_date, "%Y-%m-%d")
            days_held = (datetime.now() - entry).days
            if days_held >= TIME_STOP_FORCE:
                alerts.append({
                    "level": "🟠 time_stop", "code": code, "name": name,
                    "days": days_held, "action": f"持仓{days_held}天 → 强制重估",
                })
            elif days_held >= TIME_STOP_WARN:
                # 检查是否横盘 (涨跌幅 < 3%)
                if abs(pnl_pct) < 3:
                    alerts.append({
                        "level": "🟡 time_warn", "code": code, "name": name,
                        "days": days_held, "action": f"持仓{days_held}天横盘 → 建议换股",
                    })
        except Exception:
            pass

        # 更新最高价
        if price > p.highest_since_entry:
            p.highest_since_entry = price
        p.last_check_date = date.today().isoformat()

    save_account(acc)
    return alerts


# ── 状态展示 ──────────────────────────────────

def status_report() -> str:
    acc = load_account()
    history = load_history()

    prices = {}
    for code in acc.positions:
        p = get_price(code)
        if p: prices[code] = p

    total_val = acc.total_value(prices)
    total_pnl = total_val - INITIAL_CAPITAL
    total_pnl_pct = (total_val / INITIAL_CAPITAL - 1) * 100

    lines = [
        "💰 模拟盘账户",
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"总资产: ¥{total_val:,.2f} | 现金: ¥{acc.cash:,.2f}",
        f"总收益: ¥{total_pnl:+,.2f} ({total_pnl_pct:+.2f}%)",
        f"累计佣金: ¥{acc.total_commission:.2f} | 印花税: ¥{acc.total_stamp_tax:.2f}",
        f"交易次数: {acc.trade_count} | 持仓: {len(acc.positions)}/{MAX_POSITIONS}只",
        "",
    ]

    if acc.positions:
        lines.append("📊 持仓明细")
        for code, p in acc.positions.items():
            price = prices.get(code, 0)
            pnl = p.pnl(price) if price > 0 else 0
            pnl_pct = p.pnl_pct(price) if price > 0 else 0
            lines.append(
                f"  {p.name}({code}) {p.shares}股 @成本{p.cost:.2f} "
                f"现价{price:.2f} 盈亏{pnl:+,.0f}元 ({pnl_pct:+.2f}%)"
            )
        lines.append("")

    if history:
        lines.append("📋 最近交易")
        for t in history[-5:]:
            emoji = "🟢" if t.type == "buy" else "🔴"
            lines.append(f"  {emoji} {t.date} {t.type.upper()} {t.name} {t.shares}股@{t.price:.2f} ¥{t.amount:,.0f}")

    # 止损检查
    alerts = check_stops()
    if alerts:
        lines.append("")
        lines.append("🚨 止损/止盈信号")
        for a in alerts[:5]:
            lines.append(f"  {a['level']} {a['name']}({a['code']}): {a['action']}")

    return "\n".join(lines)


# ═══════════════════════════════════════════════════
#  CLI
# ═══════════════════════════════════════════════════

if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="100万模拟盘系统")
    ap.add_argument("action", choices=["status", "buy", "sell", "check", "history", "reset"])
    ap.add_argument("--code", default="", help="股票代码 (如 000963.SZ)")
    ap.add_argument("--shares", type=int, default=0, help="股数")
    ap.add_argument("--price", type=float, default=0, help="价格 (默认取最新价)")
    args = ap.parse_args()

    if args.action == "status":
        print(status_report())

    elif args.action == "buy":
        price = args.price if args.price > 0 else None
        result = buy_stock(args.code, args.shares, price)
        print(json.dumps(result, ensure_ascii=False, indent=2))

    elif args.action == "sell":
        price = args.price if args.price > 0 else None
        shares = args.shares if args.shares > 0 else None
        result = sell_stock(args.code, shares, price)
        print(json.dumps(result, ensure_ascii=False, indent=2))

    elif args.action == "check":
        alerts = check_stops()
        if alerts:
            for a in alerts:
                print(f"{a['level']} {a['name']}({a['code']}) → {a['action']}")
        else:
            print("✅ 所有持仓正常，无止损信号")

    elif args.action == "history":
        history = load_history()
        for t in history:
            emoji = "🟢" if t.type == "buy" else "🔴"
            print(f"{emoji} {t.date} {t.type.upper()} {t.name} {t.shares}股@{t.price:.2f} ¥{t.net_amount:+,.2f}")

    elif args.action == "reset":
        acc = Account()
        save_account(acc)
        # Clear history
        HISTORY_FILE.write_text("[]")
        print("✅ 模拟盘已重置为 100万")
