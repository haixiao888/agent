#!/usr/bin/env python3
"""
策略赛马系统
============
5 组策略并行 → 周度排名 → 淘汰末位 → 冠军变异生成新组

策略: 游资超短 | 基本面反转 | 事件驱动 | 技术趋势 | 宏观周期
用法:
  python strategy_racing.py score <date>     # 全部策略打分
  python strategy_racing.py rank             # 周度排名
  python strategy_racing.py evolve           # 淘汰+变异
  python strategy_racing.py status           # 查看状态
"""
import json, random, math, copy
from datetime import datetime, date, timedelta
from pathlib import Path
from dataclasses import dataclass, field
from typing import List, Dict, Optional

STATE_FILE = Path("D:/agent/data/strategies.json")
STATE_FILE.parent.mkdir(parents=True, exist_ok=True)

# ═══════════════════════════════════════════════
#  策略定义
# ═══════════════════════════════════════════════

@dataclass
class Strategy:
    name: str
    id: str
    description: str
    params: dict              # 可调参数
    locked_params: list       # 锁定不可调
    weekly_picks: list = field(default_factory=list)   # [(code, weight)]
    weekly_pnl: float = 0.0
    cumulative_pnl: float = 0.0
    win_count: int = 0
    total_trades: int = 0
    active: bool = True
    generation: int = 1
    parent_id: str = ""
    consecutive_wins: int = 0  # 冠军连庄周数（防止垄断）

    @property
    def win_rate(self) -> float:
        return self.win_count / self.total_trades if self.total_trades > 0 else 0


DEFAULT_STRATEGIES = [
    Strategy(
        name="游资超短", id="hot_money",
        description="跟踪龙虎榜游资席位，2-3日超短线",
        params={"lhb_net_weight": 0.5, "volume_weight": 0.3, "momentum_weight": 0.2,
                "hold_days": 3, "stop_loss": -0.05, "take_profit": 0.08},
        locked_params=["stop_loss"],
    ),
    Strategy(
        name="基本面反转", id="fundamental_reversal",
        description="挖掘低估值+ROE改善+研报上调标的",
        params={"roe_weight": 0.35, "pe_weight": 0.25, "research_weight": 0.25, "debt_weight": 0.15,
                "hold_days": 20, "stop_loss": -0.08, "take_profit": 0.15},
        locked_params=["stop_loss"],
    ),
    Strategy(
        name="事件驱动", id="event_driven",
        description="公告/增减持/回购/业绩预告催化",
        params={"announcement_weight": 0.4, "insider_weight": 0.3, "sentiment_weight": 0.3,
                "hold_days": 7, "stop_loss": -0.06, "take_profit": 0.12},
        locked_params=["stop_loss"],
    ),
    Strategy(
        name="技术趋势", id="technical_trend",
        description="均线多头+MACD金叉+放量突破",
        params={"ma_weight": 0.3, "macd_weight": 0.3, "kdj_weight": 0.2, "volume_weight": 0.2,
                "hold_days": 10, "stop_loss": -0.07, "take_profit": 0.10},
        locked_params=["stop_loss"],
    ),
    Strategy(
        name="宏观周期", id="macro_cycle",
        description="PMI/社融/利率周期+行业轮动",
        params={"pmi_weight": 0.3, "credit_weight": 0.25, "sector_weight": 0.25, "rate_weight": 0.2,
                "hold_days": 30, "stop_loss": -0.10, "take_profit": 0.20},
        locked_params=["stop_loss"],
    ),
]


def load_strategies() -> List[Strategy]:
    if STATE_FILE.exists():
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return [Strategy(**s) for s in data]
    return DEFAULT_STRATEGIES


def save_strategies(strategies: List[Strategy]):
    STATE_FILE.write_text(json.dumps([{
        "name": s.name, "id": s.id, "description": s.description,
        "params": s.params, "locked_params": s.locked_params,
        "weekly_picks": s.weekly_picks, "weekly_pnl": s.weekly_pnl,
        "cumulative_pnl": s.cumulative_pnl, "win_count": s.win_count,
        "total_trades": s.total_trades, "active": s.active,
        "generation": s.generation, "parent_id": s.parent_id,
    } for s in strategies], ensure_ascii=False, indent=2), encoding="utf-8")


# ═══════════════════════════════════════════════
#  策略打分
# ═══════════════════════════════════════════════

def score_stocks(strategy: Strategy) -> List[tuple]:
    """用策略参数给全市场打分，返回 [(code, score), ...]"""
    try:
        from kb_engine import Collectors
        daily = Collectors.collect_sentiment_daily()
        lhb = Collectors.collect_sentiment_lhb()
    except Exception:
        return []

    if not daily: return []
    scores = {}

    for r in daily[:500]:  # Top 500 by some metric
        code = r.stock_code
        s = 0.0
        p = strategy.params

        # 通用因子
        pct = r.metadata.get("pct_chg", 0)
        amt = r.metadata.get("amount", 0)
        vol = r.metadata.get("volume", 0)

        # 策略特异因子
        if strategy.id == "hot_money":
            # 龙虎榜+动量+量
            if lhb:
                lhb_match = [x for x in lhb if x.stock_code == code]
                if lhb_match:
                    net = (lhb_match[0].metadata.get("lhb_net_amt") or 0) / 1e8
                    s += net * p["lhb_net_weight"] * 10
            s += (pct / 10) * p["momentum_weight"] * 10
            s += (math.log(amt + 1) / 20) * p["volume_weight"]

        elif strategy.id == "fundamental_reversal":
            s += (pct if pct < 0 else -pct/2) * p["pe_weight"]  # 逆向：跌多加分
            s += (math.log(amt + 1) / 20) * p["research_weight"]

        elif strategy.id == "event_driven":
            if lhb:
                lhb_match = [x for x in lhb if x.stock_code == code]
                if lhb_match:
                    s += p["sentiment_weight"] * 5
            s += abs(pct) / 5 * p["announcement_weight"]  # 波动大=事件可能

        elif strategy.id == "technical_trend":
            if pct > 2: s += p["ma_weight"] * 5
            s += (math.log(vol + 1) / 20) * p["volume_weight"]

        elif strategy.id == "macro_cycle":
            s += (pct / 10) * p["sector_weight"] * 5
            s += (math.log(amt + 1) / 20) * p["credit_weight"]

        scores[code] = round(max(0, s), 2)

    # 排序取 Top 5
    ranked = sorted(scores.items(), key=lambda x: -x[1])[:5]
    return [(code, round(score, 2)) for code, score in ranked]


# ═══════════════════════════════════════════════
#  周度排名
# ═══════════════════════════════════════════════

def weekly_rank() -> List[dict]:
    """计算周度排名"""
    strategies = load_strategies()
    ranked = sorted(strategies, key=lambda s: (
        s.weekly_pnl if s.total_trades > 0 else -999,
        s.win_rate,
    ), reverse=True)

    results = []
    for i, s in enumerate(ranked):
        results.append({
            "rank": i + 1,
            "name": s.name,
            "id": s.id,
            "win_rate": round(s.win_rate * 100, 1),
            "weekly_pnl": round(s.weekly_pnl, 2),
            "total_trades": s.total_trades,
            "generation": s.generation,
            "status": "🟢 活跃" if s.active else "🔴 淘汰",
        })
    return results


# ═══════════════════════════════════════════════
#  进化：淘汰 + 变异
# ═══════════════════════════════════════════════

def evolve() -> dict:
    """淘汰末位，变异生成新策略（含平滑过渡防垄断）
    
    规则:
    1. 每周淘汰末位
    2. 冠军变异填坑（默认）
    3. ⭐ 冠军连庄 ≥ 2 周 → 变异源切换为亚军/季军（保护多样性）
    4. 冠军连庄 ≥ 3 周 → 亚军+季军各保留一席，仅淘汰第5名
    5. 冠军连庄断档 → 连庄计数重置
    """
    MAX_STREAK_BEFORE_DIVERSIFY = 2   # 连庄 N 周后启用多样性保护
    MAX_ACTIVE = 5

    strategies = load_strategies()
    active = [s for s in strategies if s.active]

    # ── 复活逻辑 ──
    if len(active) < MAX_ACTIVE:
        inactive = [s for s in strategies if not s.active]
        if inactive:
            # 优先复活非冠军直系的策略（多样性优先）
            champ_lineage = set()
            for a in active:
                if a.consecutive_wins > 0:
                    champ_lineage.add(a.parent_id)
                    champ_lineage.add(a.id)
            diverse_inactive = [s for s in inactive if s.id not in champ_lineage and s.parent_id not in champ_lineage]
            revive_pool = diverse_inactive or inactive
            revived = revive_pool[0]
            revived.active = True
            revived.weekly_pnl = 0
            revived.total_trades = 0
            revived.win_count = 0
            revived.consecutive_wins = 0
            revived.generation += 1
            save_strategies(strategies)
            return {"action": "revive", "name": revived.name}

    # ── 排名 ──
    ranked = sorted(active, key=lambda s: s.weekly_pnl if s.total_trades > 0 else -999, reverse=True)
    champion = ranked[0]
    runner_up = ranked[1] if len(ranked) > 1 else None
    third = ranked[2] if len(ranked) > 2 else None
    loser = ranked[-1]

    # ── 连庄追踪 ──
    # 判断冠军是否连庄：本周期冠军的 id 或 parent_id 与上周冠军一致
    prev_champ_id = None
    for s in strategies:
        if s.consecutive_wins > 0:
            prev_champ_id = s.id
            break

    is_same_lineage = (
        champion.id == prev_champ_id or 
        champion.parent_id == prev_champ_id or
        (prev_champ_id and champion.id.startswith(prev_champ_id.split("_gen")[0]))
    )

    if is_same_lineage:
        champion.consecutive_wins = (champion.consecutive_wins or 1) + 1
    else:
        # 新王登基 → 全部重置
        for s in strategies:
            s.consecutive_wins = 0
        champion.consecutive_wins = 1

    streak = champion.consecutive_wins

    # ── 淘汰 ──
    loser.active = False
    loser.consecutive_wins = 0

    # ── 变异源选择（防垄断核心逻辑）──
    if streak >= MAX_STREAK_BEFORE_DIVERSIFY:
        # 冠军连庄过久 → 变异源从亚军/季军中随机选
        diverse_pool = []
        if runner_up and runner_up.id != champion.id:
            diverse_pool.append(runner_up)
        if third and third.id != champion.id:
            diverse_pool.append(third)
        # 排除冠军系
        diverse_pool = [s for s in diverse_pool 
                       if not s.id.startswith(champion.id.split("_gen")[0])]
        
        if diverse_pool:
            donor = random.choice(diverse_pool)
            diversity_note = f"冠军已连庄{streak}周，变异源切换为 {donor.name}(#{ranked.index(donor)+1}) 以保护策略多样性"
        else:
            donor = champion
            diversity_note = f"冠军连庄{streak}周但无合适多样性候选，继续冠军变异"
    else:
        donor = champion
        diversity_note = ""

    # ── 变异生成 ──
    mutant = copy.deepcopy(donor)
    mutant.id = f"{donor.id}_gen{donor.generation + 1}"
    mutant.name = f"{donor.name}·变体" if donor == champion else f"{donor.name}·多样变体"
    mutant.parent_id = donor.id
    mutant.generation = donor.generation + 1
    mutant.weekly_pnl = 0
    mutant.total_trades = 0
    mutant.win_count = 0
    mutant.consecutive_wins = 0

    # 随机微调非锁定参数 (±15%，多样性模式加大扰动)
    perturbation = 0.20 if donor != champion else 0.15
    for key, val in mutant.params.items():
        if key in mutant.locked_params:
            continue
        if isinstance(val, (int, float)):
            delta = val * random.uniform(-perturbation, perturbation)
            mutant.params[key] = round(val + delta, 4)

    strategies.append(mutant)
    save_strategies(strategies)

    return {
        "action": "evolve",
        "champion_streak": streak,
        "eliminated": loser.name,
        "champion": champion.name,
        "mutant_donor": donor.name,
        "mutant": mutant.name,
        "diversity_note": diversity_note,
        "generation": mutant.generation,
    }


# ═══════════════════════════════════════════════
#  CLI
# ═══════════════════════════════════════════════

if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="策略赛马系统")
    ap.add_argument("action", choices=["score", "rank", "evolve", "status", "reset"])
    ap.add_argument("--date", default="")
    args = ap.parse_args()

    if args.action == "reset":
        save_strategies(DEFAULT_STRATEGIES)
        print("✅ 策略已重置为 5 组初始策略")

    elif args.action == "score":
        strategies = load_strategies()
        for s in strategies:
            if not s.active: continue
            picks = score_stocks(s)
            s.weekly_picks = picks
            print(f"\n{s.name} ({s.id}) Gen{s.generation}:")
            for code, score in picks:
                print(f"  {code}: {score}")

    elif args.action == "rank":
        results = weekly_rank()
        print("🏇 策略周度排名")
        print("━━━━━━━━━━━━━━━━━━━━━━")
        for r in results:
            print(f"  {r['rank']}. {r['status']} {r['name']}: 胜率{r['win_rate']}% 周盈亏{r['weekly_pnl']:+.2f} Gen{r['generation']}")

    elif args.action == "evolve":
        result = evolve()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        print("\n赛后:")
        results = weekly_rank()
        for r in results:
            print(f"  {r['rank']}. {r['status']} {r['name']} Gen{r['generation']}")

    elif args.action == "status":
        strategies = load_strategies()
        for s in strategies:
            status = "🟢" if s.active else "🔴"
            print(f"{status} {s.name} ({s.id}) Gen{s.generation} | "
                  f"胜率{s.win_rate*100:.0f}% | 累计盈亏{s.cumulative_pnl:+.2f} | "
                  f"参数: hold={s.params.get('hold_days','?')}d stop={s.params.get('stop_loss','?')}")
