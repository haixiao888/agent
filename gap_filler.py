#!/usr/bin/env python3
"""
技术指标 + 情绪因子清洗 + 策略熔断 + 验尸
==========================================
用法:
  python gap_filler.py indicators <code>     # KDJ/MACD
  python gap_filler.py sentiment <date>      # 情绪因子清洗
  python gap_filler.py circuit_breaker       # 策略熔断检查
  python gap_filler.py postmortem            # 验尸分析
"""
import json, sys, math
from datetime import datetime, date, timedelta
from pathlib import Path
from typing import Optional, List, Dict
from dataclasses import dataclass

STATE_DIR = Path("D:/agent/data")
STATE_DIR.mkdir(parents=True, exist_ok=True)

# ═══════════════════════════════════════════════
#  1. 技术指标 (KDJ + MACD)
# ═══════════════════════════════════════════════

def get_k_data(code: str, days: int = 60) -> list:
    """获取 K 线数据"""
    try:
        from kb_engine import Collectors
        pro = Collectors._get_tushare_pro()
        if not pro: return []
        df = pro.daily(ts_code=code, limit=days)
        if df is None or df.empty: return []
        df = df.sort_values("trade_date")
        return [{"date": str(r["trade_date"]), "open": float(r["open"]),
                 "high": float(r["high"]), "low": float(r["low"]),
                 "close": float(r["close"]), "volume": float(r["vol"])}
                for _, r in df.iterrows()]
    except Exception:
        return []


def calc_kdj(highs: list, lows: list, closes: list, n: int = 9) -> dict:
    """计算 KDJ 指标"""
    if len(closes) < n:
        return {"K": None, "D": None, "J": None, "signal": "数据不足"}

    # 初始值
    k, d = 50.0, 50.0
    k_values, d_values, j_values = [], [], []

    for i in range(n - 1, len(closes)):
        hh = max(highs[i - n + 1:i + 1])
        ll = min(lows[i - n + 1:i + 1])
        rsv = (closes[i] - ll) / (hh - ll) * 100 if hh != ll else 50
        k = 2/3 * k + 1/3 * rsv
        d = 2/3 * d + 1/3 * k
        j = 3 * k - 2 * d
        k_values.append(round(k, 2))
        d_values.append(round(d, 2))
        j_values.append(round(j, 2))

    if k_values:
        last_k, last_d, last_j = k_values[-1], d_values[-1], j_values[-1]
        # 信号判断
        if last_j < 0:
            signal = "🟢 超卖 (J<0) — 反弹概率高"
        elif last_j > 100:
            signal = "🔴 超买 (J>100) — 回调风险"
        elif last_k > last_d and k_values[-2] <= d_values[-2] if len(k_values) > 1 else False:
            signal = "🟢 金叉 (K上穿D) — 看多"
        elif last_k < last_d and k_values[-2] >= d_values[-2] if len(k_values) > 1 else False:
            signal = "🔴 死叉 (K下穿D) — 看空"
        else:
            signal = "⚪ 中性"
        return {"K": last_k, "D": last_d, "J": last_j, "signal": signal}
    return {"K": None, "D": None, "J": None, "signal": "计算失败"}


def calc_macd(closes: list, fast: int = 12, slow: int = 26, signal: int = 9) -> dict:
    """计算 MACD"""
    if len(closes) < slow + signal:
        return {"DIF": None, "DEA": None, "MACD": None, "signal": "数据不足"}

    ema_fast = [closes[0]]
    ema_slow = [closes[0]]
    for i in range(1, len(closes)):
        ema_fast.append(ema_fast[-1] * (fast - 1) / (fast + 1) + closes[i] * 2 / (fast + 1))
        ema_slow.append(ema_slow[-1] * (slow - 1) / (slow + 1) + closes[i] * 2 / (slow + 1))

    dif = [ema_fast[i] - ema_slow[i] for i in range(len(closes))]
    dea = []
    dea_val = dif[0]
    for d in dif:
        dea_val = dea_val * (signal - 1) / (signal + 1) + d * 2 / (signal + 1)
        dea.append(dea_val)
    macd_hist = [2 * (dif[i] - dea[i]) for i in range(len(closes))]

    last_dif = round(dif[-1], 4)
    last_dea = round(dea[-1], 4)
    last_macd = round(macd_hist[-1], 4)

    if last_macd > 0 and len(macd_hist) > 1 and macd_hist[-2] <= 0:
        sig = "🟢 金叉 (红柱出现) — 看多"
    elif last_macd < 0 and len(macd_hist) > 1 and macd_hist[-2] >= 0:
        sig = "🔴 死叉 (绿柱出现) — 看空"
    elif last_dif > last_dea:
        sig = "🟢 多头排列"
    elif last_dif < last_dea:
        sig = "🔴 空头排列"
    else:
        sig = "⚪ 中性"

    return {"DIF": last_dif, "DEA": last_dea, "MACD": last_macd, "signal": sig}


# ═══════════════════════════════════════════════
#  2. 情绪因子清洗管道（加权公式 v2）
# ═══════════════════════════════════════════════

# 权重常量：主力净流入40% / 龙虎榜机构占比30% / 融资增速20% / 北向流向10%
# 情绪因子权重（优先读 evolution_engine 演化权重，fallback 默认值）
def _load_sentiment_weights():
    try:
        p = Path("D:/agent/data/config/strategy_params.json")
        if p.exists():
            params = json.loads(p.read_text(encoding="utf-8"))
            w = {
                "fund_flow": params.get("sentiment_weight_fund_flow", 0.40),
                "lhb": params.get("sentiment_weight_lhb", 0.30),
                "margin": params.get("sentiment_weight_margin", 0.20),
                "north_flow": params.get("sentiment_weight_north_flow", 0.10),
            }
            # 归一化
            total = sum(w.values())
            if total > 0:
                w = {k: v/total for k, v in w.items()}
            return w
    except: pass
    return {"fund_flow": 0.40, "lhb": 0.30, "margin": 0.20, "north_flow": 0.10}

SENTIMENT_WEIGHTS = _load_sentiment_weights()


def clean_sentiment_factors(trade_date: str = None) -> dict:
    """情绪因子清洗 → 四因子加权 0-10 分
    sentiment_score = fund_flow*0.4 + lhb*0.3 + margin*0.2 + north*0.1
    """
    from kb_engine import Collectors

    if trade_date is None:
        trade_date = (date.today() - timedelta(days=1)).strftime("%Y-%m-%d")
    trade_date_ts = trade_date.replace("-", "")  # Tushare 格式 YYYYMMDD

    result = {
        "date": trade_date,
        "sub_scores": {},         # 各因子 0-10 分
        "raw_data": {},           # 各因子原始数据
        "sentiment_score": 0.0,   # 加权总分 0-10
        "hot_sectors": [],
        "risk_flags": [],
        "data_quality": "full",   # full | partial | degrded
    }

    missing_factors = []

    # ── 因子1: 主力净流入 (权重40%) ──
    try:
        ff = Collectors.collect_sentiment_fund_flow(trade_date_ts)
        if "error" in ff:
            result["raw_data"]["fund_flow"] = ff
            missing_factors.append("fund_flow")
        else:
            score = ff.get("score_0_10", 5.0)
            result["sub_scores"]["fund_flow"] = score
            result["raw_data"]["fund_flow"] = {
                "net_amount_yi": ff["net_amount_yi"],
                "net_ratio": ff["net_ratio"],
                "score": score,
            }
    except Exception as e:
        result["raw_data"]["fund_flow"] = {"error": str(e)[:80]}
        missing_factors.append("fund_flow")

    # ── 因子2: 龙虎榜机构占比 (权重30%) ──
    try:
        lhb_records = Collectors.collect_sentiment_lhb()
        if lhb_records:
            # 计算机构参与度
            total = len(lhb_records)
            inst_count = sum(1 for r in lhb_records
                           if "机构" in str(r.metadata.get("explain", "")))
            lasha_count = sum(1 for r in lhb_records
                            if "拉萨" in str(r.metadata.get("explain", "")))

            # 机构占比 → 0-10 (机构占比超过50%得满分)
            inst_ratio = inst_count / total if total > 0 else 0
            score = min(10.0, inst_ratio * 20)  # 50%机构参与→10分

            # 拉萨帮风险标记
            if lasha_count > inst_count:
                result["risk_flags"].append(
                    f"拉萨帮({lasha_count})>机构({inst_count}) → 游资主导，波动加大")

            result["sub_scores"]["lhb"] = round(score, 2)
            result["raw_data"]["lhb"] = {
                "total_stocks": total,
                "institution_count": inst_count,
                "institution_ratio": round(inst_ratio, 3),
                "lasha_count": lasha_count,
                "score": round(score, 2),
            }
        else:
            result["raw_data"]["lhb"] = {"error": "无龙虎榜数据"}
            missing_factors.append("lhb")
    except Exception as e:
        result["raw_data"]["lhb"] = {"error": str(e)[:80]}
        missing_factors.append("lhb")

    # ── 因子3: 融资增速 (权重20%) ──
    try:
        mg = Collectors.collect_sentiment_margin(trade_date_ts)
        if "error" in mg:
            result["raw_data"]["margin"] = mg
            missing_factors.append("margin")
        else:
            score = mg.get("score_0_10", 5.0)
            result["sub_scores"]["margin"] = score
            result["raw_data"]["margin"] = {
                "balance_yi": mg["balance_yi"],
                "mom_pct": mg["mom_pct"],
                "score": score,
            }
            # 融资快速去杠杆 → 风险标记
            if mg["mom_pct"] < -1.5:
                result["risk_flags"].append(
                    f"融资余额日降{mg['mom_pct']:.1f}% → 杠杆资金恐慌出逃")
    except Exception as e:
        result["raw_data"]["margin"] = {"error": str(e)[:80]}
        missing_factors.append("margin")

    # ── 因子4: 北向流向 (权重10%) ──
    try:
        nf = Collectors.collect_sentiment_north_flow(trade_date_ts)
        if "error" in nf:
            result["raw_data"]["north_flow"] = nf
            missing_factors.append("north_flow")
        else:
            score = nf.get("score_0_10", 5.0)
            result["sub_scores"]["north_flow"] = score
            result["raw_data"]["north_flow"] = {
                "net_yi": nf["net_yi"],
                "score": score,
            }
    except Exception as e:
        result["raw_data"]["north_flow"] = {"error": str(e)[:80]}
        missing_factors.append("north_flow")

    # ── 加权合成（含错题本降权）──
    if len(missing_factors) == 4:
        result["sentiment_score"] = 5.0  # 全部缺失 → 中性
        result["data_quality"] = "degraded"
    else:
        # 加载错题本降权系数
        penalty_weights = {}
        try:
            from evolution_engine import errorbook_get_weights
            penalty_weights = errorbook_get_weights()
        except Exception:
            pass

        # 缺失因子权重按比例分配给剩余因子
        active_weights = {}
        total_active_weight = 0.0
        for factor, w in SENTIMENT_WEIGHTS.items():
            if factor not in missing_factors:
                active_weights[factor] = w
                total_active_weight += w

        raw_score = 0.0
        for factor, w in active_weights.items():
            adjusted_w = w / total_active_weight  # 权重再分配
            sub_score = result["sub_scores"].get(factor, 5.0)
            # 错题本降权
            penalty = penalty_weights.get(factor, 1.0)
            if penalty < 1.0:
                sub_score *= penalty
                if "_penalized" not in result:
                    result["_penalized"] = {}
                result["_penalized"][factor] = round(penalty, 2)
            raw_score += sub_score * adjusted_w

        result["sentiment_score"] = round(max(0, min(10, raw_score)), 2)
        if missing_factors:
            result["data_quality"] = "partial"
            result["_missing_factors"] = missing_factors

    # ── 情绪定性 (0-10分 → 标签) ──
    s = result["sentiment_score"]
    if s >= 8.0:
        result["sentiment_label"] = "🔥 极度亢奋"
    elif s >= 6.5:
        result["sentiment_label"] = "🟢 偏多"
    elif s >= 4.5:
        result["sentiment_label"] = "⚪ 中性"
    elif s >= 3.0:
        result["sentiment_label"] = "🟡 偏空"
    elif s >= 1.5:
        result["sentiment_label"] = "🔴 恐慌"
    else:
        result["sentiment_label"] = "💀 极度恐慌"

    return result


def sentiment_alert(trade_date: str = None) -> dict:
    """极端情绪阈值告警：≤2 恐慌 / ≥9 亢奋 → 标红高亮
    供早盘报告调用，返回告警结构（无异常返回 None 级别的空告警）
    """
    factors = clean_sentiment_factors(trade_date)
    score = factors["sentiment_score"]
    label = factors.get("sentiment_label", "?")
    sub = factors.get("sub_scores", {})

    alert = {
        "score": score,
        "label": label,
        "level": "normal",
        "flag": "",
        "message": "",
        "sub_scores": sub,
        "data_quality": factors.get("data_quality", "?"),
    }

    if score >= 9.0:
        alert["level"] = "extreme_high"
        alert["flag"] = "🔴🔴 极端亢奋"
        alert["message"] = (
            f"情绪分 {score}/10 ≥ 9.0 — 市场极度亢奋，追高风险极大。"
            f"建议：减仓/设紧止损/暂停新开仓。"
            f"主力净流入: {sub.get('fund_flow', '?')}/10 | "
            f"龙虎榜机构: {sub.get('lhb', '?')}/10 | "
            f"融资增速: {sub.get('margin', '?')}/10 | "
            f"北向: {sub.get('north_flow', '?')}/10"
        )
    elif score <= 2.0:
        alert["level"] = "extreme_low"
        alert["flag"] = "🔴🔴 极端恐慌"
        alert["message"] = (
            f"情绪分 {score}/10 ≤ 2.0 — 市场极度恐慌，可能超卖但不宜抄底。"
            f"建议：观望/仅保留必需仓位/设置条件单等待企稳信号。"
            f"主力净流入: {sub.get('fund_flow', '?')}/10 | "
            f"龙虎榜机构: {sub.get('lhb', '?')}/10 | "
            f"融资增速: {sub.get('margin', '?')}/10 | "
            f"北向: {sub.get('north_flow', '?')}/10"
        )

    return alert

@dataclass
class StrategyState:
    name: str
    win_rate_20d: float = 0.0
    max_drawdown: float = 0.0
    daily_pnl: list = None
    frozen: bool = False
    frozen_until: str = ""


def check_circuit_breaker() -> dict:
    """检查策略熔断条件"""
    # 读取模拟盘交易记录
    history_file = Path("D:/agent/data/paper_history.json")
    if not history_file.exists():
        return {"status": "no_data", "msg": "无交易记录"}

    trades = json.loads(history_file.read_text(encoding="utf-8")) if history_file.stat().st_size > 2 else []

    if len(trades) < 5:
        return {"status": "ok", "msg": "交易次数不足，不触发熔断"}

    # 计算 20 日胜率
    sell_trades = [t for t in trades if t["type"] == "sell"]
    if len(sell_trades) < 3:
        return {"status": "ok", "msg": "卖出记录不足"}

    recent = sell_trades[-20:]
    wins = sum(1 for t in recent if float(t.get("pnl", 0)) > 0)
    win_rate = wins / len(recent) if recent else 0

    # 计算最大回撤
    pnl_values = [float(t.get("pnl", 0)) for t in sell_trades]
    peak = pnl_values[0]
    max_dd = 0
    for v in pnl_values:
        if v > peak: peak = v
        dd = (peak - v) / abs(peak) if peak != 0 else 0
        if dd > max_dd: max_dd = dd

    alerts = []
    if win_rate < 0.50:
        alerts.append(f"🔴 20日胜率 {win_rate*100:.0f}% < 50% → 暂停3天")
    if max_dd > 0.10:
        alerts.append(f"🔴 最大回撤 {max_dd*100:.1f}% > 10% → 暂停3天, 10%仓位试跑")

    result = {
        "status": "breaker" if alerts else "ok",
        "win_rate_20d": round(win_rate * 100, 1),
        "max_drawdown": round(max_dd * 100, 1),
        "trade_count": len(sell_trades),
        "alerts": alerts,
    }
    # 持久化供 red_line_guard 读取
    cb_path = Path("D:/agent/data/circuit_breaker.json")
    cb_path.parent.mkdir(parents=True, exist_ok=True)
    cb_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


# ═══════════════════════════════════════════════
#  4. 盘后验尸
# ═══════════════════════════════════════════════

def postmortem() -> dict:
    """验尸：检查推荐与实际表现偏差"""
    history_file = Path("D:/agent/data/paper_history.json")
    state_file = Path("D:/agent/data/paper_account.json")

    results = {"date": date.today().isoformat(), "checks": []}

    # 1. 检查模拟盘是否有止损触发
    if state_file.exists():
        acc_data = json.loads(state_file.read_text(encoding="utf-8"))
        for code, pos in acc_data.get("positions", {}).items():
            price = 0
            try:
                from kb_engine import Collectors
                daily = Collectors.collect_sentiment_daily()
                if daily:
                    for r in daily:
                        if r.stock_code == code:
                            price = r.metadata["close"]
                            break
            except Exception:
                pass

            if price > 0:
                pnl_pct = (price / pos["cost"] - 1) * 100
                check = {
                    "code": code, "name": pos["name"],
                    "cost": pos["cost"], "price": price,
                    "pnl_pct": round(pnl_pct, 2),
                    "days_held": (date.today() - datetime.strptime(pos["entry_date"], "%Y-%m-%d").date()).days,
                }
                if pnl_pct <= -8:
                    check["alert"] = "🔴 硬止损触发"
                elif pnl_pct <= -3:
                    check["alert"] = "🟡 浮亏预警"
                elif pnl_pct >= 5:
                    check["alert"] = "🟢 盈利运行"
                else:
                    check["alert"] = "⚪ 横盘"
                results["checks"].append(check)

    # 2. 情绪因子验证
    try:
        sentiment = clean_sentiment_factors()
        results["sentiment"] = {
            "label": sentiment.get("sentiment_label", "?"),
            "score": sentiment.get("sentiment_score", 0),
        }
    except Exception:
        pass

    # 3. 策略熔断状态
    try:
        cb = check_circuit_breaker()
        results["circuit_breaker"] = cb
    except Exception:
        pass

    # ── 4. 自动写入错题本/正样本库 ──
    auto_record(results)

    return results


def auto_record(checks: dict):
    """根据验尸结果自动写入错题本或正样本库"""
    import subprocess
    today = date.today().isoformat()
    # 判断是否交易日（大盘涨跌幅作为基准）
    try:
        from kb_engine import Collectors
        pro = Collectors._get_tushare_pro()
        if pro:
            df = pro.index_daily(ts_code="000001.SH", start_date=today.replace("-",""), end_date=today.replace("-",""))
            mkt_change = float(df.iloc[0]["pct_chg"]) if df is not None and not df.empty else 0
        else:
            mkt_change = 0
    except Exception:
        mkt_change = 0

    for c in checks.get("checks", []):
        code = c["code"]
        pnl = c["pnl_pct"]

        # 错题本：跌幅 > 2% 且跑输大盘
        if pnl <= -2 and pnl < mkt_change:
            loss_reason = "基本面误判"
            if pnl <= -8:
                loss_reason = "成本侵蚀"
            elif "止损" in c.get("alert", ""):
                loss_reason = "技术面破位"
            cmd = [
                "python", "D:/agent/mistake_book.py", "add",
                code, loss_reason,
                "--rec-price", str(c.get("cost", 0)),
                "--actual-price", str(c.get("price", 0)),
            ]
            subprocess.Popen(cmd, creationflags=0x00000008, close_fds=True)

        # 正样本库：涨幅 > 2% 且跑赢大盘
        elif pnl >= 2 and pnl > mkt_change:
            factors = _detect_success_factors(code)
            cmd = [
                "python", "D:/agent/positive_book.py", "add",
                code, "技术面突破+情绪配合",
                "--rec-price", str(c.get("cost", 0)),
                "--actual-price", str(c.get("price", 0)),
                "--factors", factors,
            ]
            subprocess.Popen(cmd, creationflags=0x00000008, close_fds=True)


def _detect_success_factors(code: str) -> str:
    """识别成功推荐的核心因子（简化版）"""
    factors = []
    try:
        from kb_engine import Collectors
        pro = Collectors._get_tushare_pro()
        if not pro:
            return ""
        df = pro.daily(ts_code=code, limit=3)
        if df is not None and not df.empty:
            vol_ratio = float(df.iloc[0]["vol"]) / max(float(df.iloc[1]["vol"]), 1)
            if vol_ratio > 1.5:
                factors.append("放量上涨")
        df2 = pro.moneyflow(ts_code=code, start_date=(date.today()-timedelta(days=5)).strftime("%Y%m%d"))
        if df2 is not None and not df2.empty:
            net = float(df2.iloc[0].get("buy_sm_vol", 0)) - float(df2.iloc[0].get("sell_sm_vol", 0))
            if net > 0:
                factors.append("主力净流入")
    except Exception:
        pass
    if not factors:
        factors.append("技术面突破")
    return "+".join(factors)


def postmortem_stock(code: str, entry_price: float, current_price: float,
                     reason: str = "") -> dict:
    """针对单只股票的即时验尸（盘中异动触发）

    参数:
        code: 股票代码
        entry_price: 入场价
        current_price: 当前价
        reason: 推荐原因/逻辑

    返回:
        {
            "code": 代码,
            "entry_price": 入场价,
            "current_price": 当前价,
            "change_pct": 变动百分比,
            "logic_valid": 逻辑是否仍然有效,
            "color": 红/黄/绿,
            "analysis": 分析文本
        }
    """
    if entry_price <= 0 or current_price <= 0: return {"error": "价格数据不可用", "code": code}
    change = round((current_price / entry_price - 1) * 100, 2)
    is_down = current_price < entry_price

    # 技术指标快速分析
    kdata = get_k_data(code, 60)
    tech_analysis = ""
    color = "🟢"
    logic_valid = True

    if kdata:
        highs = [k["high"] for k in kdata]
        lows = [k["low"] for k in kdata]
        closes = [k["close"] for k in kdata]
        kdj = calc_kdj(highs, lows, closes)
        macd = calc_macd(closes)

        # 判断逻辑是否失效
        kdj_dead = "死叉" in kdj.get("signal", "")
        macd_dead = "死叉" in macd.get("signal", "")
        volume_current = kdata[-1]["volume"] if kdata else 0
        volume_avg_5 = sum(k["volume"] for k in kdata[-6:-1]) / 5 if len(kdata) >= 6 else volume_current
        volume_ratio = volume_current / max(volume_avg_5, 1)

        lines = []
        lines.append(f"  变动: {change:+.1f}%")

        if kdj.get("J") is not None:
            lines.append(f"  KDJ: K={kdj['K']:.1f} D={kdj['D']:.1f} J={kdj['J']:.1f} {kdj['signal']}")
        if macd.get("DIF") is not None:
            lines.append(f"  MACD: DIF={macd['DIF']:.4f} DEA={macd['DEA']:.4f} {macd['signal']}")
        lines.append(f"  量比: {volume_ratio:.1f}x")

        # 颜色判定
        if is_down:
            if kdj_dead or macd_dead:
                color = "🔴"
                logic_valid = False
                lines.append("  ⚠ 技术形态恶化，推荐逻辑失效")
            elif change <= -5:
                color = "🔴"
                logic_valid = False
                lines.append("  ⚠ 深度回撤，推荐逻辑失效")
            elif change <= -3:
                color = "🟡"
                lines.append("  ⚡ 注意：短期回调")
            else:
                color = "🟢"
                lines.append("  ✓ 正常波动")
        else:
            logic_valid = True
            color = "🟢"
            lines.append("  ✓ 推荐逻辑有效运行")

        tech_analysis = "\n".join(lines)

    result = {
        "code": code,
        "entry_price": entry_price,
        "current_price": current_price,
        "change_pct": change,
        "logic_valid": logic_valid,
        "color": color,
        "analysis": tech_analysis,
        "recommend_reason": reason,
    }

    # 如果逻辑失效 → 写入错题本
    if not logic_valid and is_down:
        import subprocess as sp
        tag = "技术面破位" if change <= -5 else "情绪因子失效"
        sp.Popen([
            "python", "D:/agent/mistake_book.py", "add", code, tag,
            "--rec-price", str(entry_price),
            "--actual-price", str(current_price),
        ], creationflags=0x00000008, close_fds=True)

    return result


# ═══════════════════════════════════════════════
#  CLI
# ═══════════════════════════════════════════════

if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["indicators", "sentiment", "sentiment_alert", "circuit_breaker", "postmortem", "postmortem_stock"])
    ap.add_argument("--code", default="000963.SZ")
    ap.add_argument("--date", default="")
    ap.add_argument("--rec_price", type=float, default=0)
    ap.add_argument("--actual_price", type=float, default=0)
    args = ap.parse_args()

    if args.action == "indicators":
        kdata = get_k_data(args.code, 60)
        if not kdata:
            print(f"无 {args.code} K线数据")
            sys.exit(1)
        highs = [k["high"] for k in kdata]
        lows = [k["low"] for k in kdata]
        closes = [k["close"] for k in kdata]
        kdj = calc_kdj(highs, lows, closes)
        macd = calc_macd(closes)
        print(f"{args.code} 最新价: {closes[-1]:.2f}")
        print(f"KDJ: K={kdj['K']} D={kdj['D']} J={kdj['J']} → {kdj['signal']}")
        print(f"MACD: DIF={macd['DIF']} DEA={macd['DEA']} MACD={macd['MACD']} → {macd['signal']}")

    elif args.action == "sentiment":
        date_str = args.date or None
        result = clean_sentiment_factors(date_str)
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))

    elif args.action == "sentiment_alert":
        date_str = args.date or None
        result = sentiment_alert(date_str)
        if result["level"] != "normal":
            print(f"⚠️  {result['flag']}")
            print(result["message"])
        else:
            print(f"✅ 情绪正常 ({result['score']}/10 {result['label']})")
            print(f"   数据质量: {result['data_quality']}")

    elif args.action == "circuit_breaker":
        result = check_circuit_breaker()
        print(json.dumps(result, ensure_ascii=False, indent=2))

    elif args.action == "postmortem":
        result = postmortem()
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))

    elif args.action == "postmortem_stock":
        # auto-fetch prices if not provided
        if args.rec_price <= 0 or args.actual_price <= 0:
            import sys; sys.path.insert(0, r"C:/国金证券QMT交易端/bin.x64/Lib/site-packages")
            try:
                from xtquant import xtdata
                tick = xtdata.get_full_tick([args.code])
                if args.code in tick:
                    args.actual_price = tick[args.code].get("lastPrice", 0)
                    args.rec_price = tick[args.code].get("lastClose", args.actual_price)
            except: pass
        result = postmortem_stock(args.code, args.rec_price, args.actual_price)
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
