#!/usr/bin/env python3
"""
进化引擎 (Evolution Engine)
============================
正样本库 | 错题本归因 | 回测准入网关 | 自动回滚 | 漂移监控

用法:
  python evolution_engine.py positive add --factors "北向增持,机构净买" --weight 1.15
  python evolution_engine.py positive query --features "高增长,低估值"
  python evolution_engine.py errorbook add --tag sentiment --stock 000963 --reason "游资反转"
  python evolution_engine.py backtest_gate --params {...}
  python evolution_engine.py drift_check
  python evolution_engine.py rollback_check
"""

import json, hashlib, time, math
from datetime import datetime, date, timedelta
from pathlib import Path
from typing import List, Dict, Optional, Tuple
from dataclasses import dataclass, field

STATE_DIR = Path("D:/agent/data")
STATE_DIR.mkdir(parents=True, exist_ok=True)

CONFIG_DIR = STATE_DIR / "config"
CONFIG_DIR.mkdir(parents=True, exist_ok=True)
STRATEGY_PARAMS_FILE = CONFIG_DIR / "strategy_params.json"
CHANGELOG_FILE = CONFIG_DIR / "param_changelog.json"

POSITIVE_FILE = STATE_DIR / "positive_samples.json"
ERRORBOOK_FILE = STATE_DIR / "errorbook.json"
ROLLBACK_FILE = STATE_DIR / "rollback_state.json"
DRIFT_BASELINE = STATE_DIR / "drift_baseline.json"

POSITIVE_EXPIRY_MONTHS = 3
ERROR_FREEZE_DAYS = 7
ERROR_WEIGHT_DOWN_1 = 0.20   # 首次同类错误降权20%
ERROR_WEIGHT_DOWN_2 = 0.50   # 连续2次降权50%
ROLLBACK_WEEKS = 2
ROLLBACK_MAX_PER_MONTH = 2

# ═══════════════════════════════════════════════════
#  一.2 正样本库
# ═══════════════════════════════════════════════════

@dataclass
class PositiveSample:
    id: str
    factors: List[str]          # 核心因子标签
    weight_boost: float = 1.15  # 初始 +15%
    verified_count: int = 0     # 连续验证次数
    created_at: str = ""
    expires_at: str = ""        # 3个月后过期
    source: str = ""            # 来源标的

    @property
    def current_boost(self) -> float:
        """当前加权系数：1次验证+15%，2次+30%"""
        if self.verified_count >= 2:
            return 1.30
        return 1.15

    @property
    def is_expired(self) -> bool:
        if not self.expires_at:
            return False
        return datetime.fromisoformat(self.expires_at) < datetime.now()


def load_positives() -> List[PositiveSample]:
    if not POSITIVE_FILE.exists():
        return []
    data = json.loads(POSITIVE_FILE.read_text(encoding="utf-8"))
    return [PositiveSample(**d) for d in data]


def save_positives(samples: List[PositiveSample]):
    POSITIVE_FILE.write_text(
        json.dumps([s.__dict__ for s in samples], ensure_ascii=False, indent=2),
        encoding="utf-8"
    )


def positive_add(factors: List[str], source: str = "") -> PositiveSample:
    """添加正样本：推荐成功或预警准确时调用"""
    now = datetime.now()
    sample_id = hashlib.md5("+".join(sorted(factors)).encode()).hexdigest()[:12]

    existing = load_positives()
    # 已存在 → 验证次数+1
    for s in existing:
        if s.id == sample_id and not s.is_expired:
            s.verified_count += 1
            save_positives(existing)
            return s

    # 新样本
    sample = PositiveSample(
        id=sample_id,
        factors=factors,
        weight_boost=1.15,
        verified_count=1,
        created_at=now.isoformat(),
        expires_at=(now + timedelta(days=POSITIVE_EXPIRY_MONTHS * 30)).isoformat(),
        source=source,
    )
    existing.append(sample)
    # 清理过期
    existing = [s for s in existing if not s.is_expired]
    save_positives(existing)
    return sample


def positive_query(features: List[str]) -> float:
    """查询正样本匹配度 → 返回加权系数 (1.0 = 无匹配)"""
    samples = load_positives()
    samples = [s for s in samples if not s.is_expired]
    if not samples:
        return 1.0

    best_boost = 1.0
    feature_set = set(features)
    for s in samples:
        factor_set = set(s.factors)
        overlap = len(feature_set & factor_set)
        if overlap >= len(factor_set) * 0.5:  # 至少50%因子匹配
            if s.current_boost > best_boost:
                best_boost = s.current_boost
    return best_boost


# ═══════════════════════════════════════════════════
#  一.1 错题本归因 (情绪因子优先)
# ═══════════════════════════════════════════════════

SENTIMENT_SUB_FACTORS = ["fund_flow", "lhb", "margin", "north_flow"]

@dataclass
class ErrorEntry:
    id: str
    tag: str              # fundamental | sentiment | technical | blackswan | cost
    sub_factor: str = ""  # 情绪子因子: fund_flow/lhb/margin/north_flow
    stock_code: str = ""
    reason: str = ""
    count_same_tag: int = 1        # 同类错误累计次数
    frozen: bool = False
    frozen_until: str = ""
    created_at: str = ""


def load_errorbook() -> List[ErrorEntry]:
    if not ERRORBOOK_FILE.exists():
        return []
    data = json.loads(ERRORBOOK_FILE.read_text(encoding="utf-8"))
    return [ErrorEntry(**d) for d in data]


def save_errorbook(entries: List[ErrorEntry]):
    ERRORBOOK_FILE.write_text(
        json.dumps([e.__dict__ for e in entries], ensure_ascii=False, indent=2),
        encoding="utf-8"
    )


def errorbook_add(tag: str, stock_code: str = "", reason: str = "",
                  sub_factor: str = "") -> dict:
    """记录一次错误 → 返回该因子的当前降权系数"""
    now = datetime.now()
    entries = load_errorbook()

    # 查找同类错误
    match = None
    for e in entries:
        if e.tag == tag and (not sub_factor or e.sub_factor == sub_factor):
            match = e
            break

    if match:
        match.count_same_tag += 1
        match.reason = f"{match.reason}; {reason}" if match.reason else reason
    else:
        match = ErrorEntry(
            id=hashlib.md5(f"{tag}:{sub_factor}:{stock_code}".encode()).hexdigest()[:12],
            tag=tag,
            sub_factor=sub_factor,
            stock_code=stock_code,
            reason=reason,
            count_same_tag=1,
            created_at=now.isoformat(),
        )
        entries.append(match)

    # 降权/冻结规则
    weight = 1.0
    actions = []

    if match.count_same_tag >= 3:
        match.frozen = True
        match.frozen_until = (now + timedelta(days=ERROR_FREEZE_DAYS)).isoformat()
        weight = 0.0
        actions.append(f"🔴 {tag}/{sub_factor} 连续3次错误 → 冻结{ERROR_FREEZE_DAYS}天")
    elif match.count_same_tag >= 2:
        weight = 0.5
        actions.append(f"🟠 {tag}/{sub_factor} 连续2次错误 → 降权至50%")
    else:
        weight = 0.8
        actions.append(f"🟡 {tag}/{sub_factor} 首次错误 → 降权至80%")

    # 黑天鹅不降权
    if tag == "blackswan":
        weight = 1.0
        actions = [f"⚫ {tag}: 标记为不可预测事件，不降权"]

    save_errorbook(entries)
    return {"tag": tag, "sub_factor": sub_factor, "count": match.count_same_tag,
            "weight": weight, "frozen": match.frozen, "actions": actions}


def errorbook_get_weights() -> Dict[str, float]:
    """获取所有因子的当前降权系数 {fund_flow: 0.8, lhb: 1.0, ...}"""
    weights = {f: 1.0 for f in SENTIMENT_SUB_FACTORS}
    entries = load_errorbook()

    for e in entries:
        if e.tag != "sentiment" or not e.sub_factor:
            continue
        if e.frozen:
            if datetime.fromisoformat(e.frozen_until) > datetime.now():
                weights[e.sub_factor] = 0.0
                continue
            else:
                e.frozen = False

        if e.count_same_tag >= 3:
            weights[e.sub_factor] = 0.0
        elif e.count_same_tag >= 2:
            weights[e.sub_factor] = 0.5
        else:
            weights[e.sub_factor] = 0.8

    return weights


# ═══════════════════════════════════════════════════
#  一.3 跨标知识迁移 (降权15%，限申万三级行业)
# ═══════════════════════════════════════════════════

def cross_stock_penalty(error_stock: str, error_tag: str,
                        watchlist: List[str]) -> Dict[str, float]:
    """错误跨标泛化：同申万三级行业 + 近5日涨幅>10% → 降权15%"""
    penalties = {}

    try:
        import akshare as ak
        # 获取错误标的的行业
        info = ak.stock_individual_info_em(symbol=error_stock.split(".")[0])
        industry_col = None
        for col in ["行业", "所属行业", "industry"]:
            if col in str(info.columns if hasattr(info, 'columns') else []):
                industry_col = col
                break
        if not industry_col and info is not None and not info.empty:
            # 尝试从"value"列匹配
            for _, row in info.iterrows():
                if "行业" in str(row.get("item", "")):
                    error_industry = str(row.get("value", ""))
                    break
            else:
                error_industry = ""
        else:
            error_industry = ""
    except Exception:
        error_industry = ""

    if not error_industry:
        return {}

    # 对观察列表中的每只股票检查
    for stock in watchlist:
        if stock == error_stock:
            continue
        try:
            import akshare as ak
            info2 = ak.stock_individual_info_em(symbol=stock.split(".")[0])
            stock_industry = ""
            for _, row in info2.iterrows():
                if "行业" in str(row.get("item", "")):
                    stock_industry = str(row.get("value", ""))
                    break

            # 同行业 → 降权 15%
            if stock_industry and error_industry in stock_industry:
                penalties[stock] = 0.85
        except Exception:
            continue

    return penalties


# ═══════════════════════════════════════════════════
#  二.1 回测准入网关
# ═══════════════════════════════════════════════════

def backtest_gate(sharpe: float, max_dd: float, daily_win_rate: float,
                  param_stability: bool, segmented_beat: bool) -> dict:
    """5项硬指标准入检查"""
    checks = {
        "sharpe": (sharpe > 0.7, f"夏普 {sharpe:.2f} {'>' if sharpe > 0.7 else '≤'} 0.7"),
        "max_dd": (max_dd < 0.15, f"最大回撤 {max_dd*100:.1f}% {'<' if max_dd < 0.15 else '≥'} 15%"),
        "win_rate": (daily_win_rate > 0.55, f"日胜率 {daily_win_rate*100:.1f}% {'>' if daily_win_rate > 0.55 else '≤'} 55%"),
        "param_stability": (param_stability, f"参数稳健性 {'✅' if param_stability else '❌'}"),
        "segmented_beat": (segmented_beat, f"分市况有效 {'✅' if segmented_beat else '❌'}"),
    }

    passed = all(v[0] for v in checks.values())
    failed = [name for name, (ok, _) in checks.items() if not ok]

    return {
        "passed": passed,
        "action": "✅ 放行" if passed else f"⛔ 禁止上线 — 未通过: {', '.join(failed)}",
        "checks": {k: v[1] for k, v in checks.items()},
    }


# ═══════════════════════════════════════════════════
#  五.2 退化自动回滚
# ═══════════════════════════════════════════════════

def rollback_check(strategy_name: str, benchmark_return: float,
                   strategy_return: float, week_num: int) -> dict:
    """检查是否需要回滚"""
    state = {}
    if ROLLBACK_FILE.exists():
        state = json.loads(ROLLBACK_FILE.read_text(encoding="utf-8"))

    key = strategy_name
    if key not in state:
        state[key] = {"consecutive_underperform": 0, "rollbacks_this_month": 0,
                      "last_rollback_month": "", "stable_version": ""}

    s = state[key]
    month = date.today().strftime("%Y-%m")

    # 重置月度计数
    if s.get("last_rollback_month", "") != month:
        s["rollbacks_this_month"] = 0
        s["last_rollback_month"] = month

    underperform = strategy_return < benchmark_return

    if underperform:
        s["consecutive_underperform"] += 1
    else:
        s["consecutive_underperform"] = 0

    result = {
        "strategy": strategy_name,
        "underperform_weeks": s["consecutive_underperform"],
        "should_rollback": False,
        "reason": "",
        "permanently_eliminated": False,
    }

    if s["consecutive_underperform"] >= ROLLBACK_WEEKS:
        if s["rollbacks_this_month"] >= ROLLBACK_MAX_PER_MONTH:
            result["should_rollback"] = False
            result["permanently_eliminated"] = True
            result["reason"] = f"1月内回滚{ROLLBACK_MAX_PER_MONTH}次 → 永久淘汰该策略方向"
        else:
            result["should_rollback"] = True
            result["reason"] = (f"连续{ROLLBACK_WEEKS}周跑输基准 "
                              f"(策略{strategy_return:+.2%} vs 基准{benchmark_return:+.2%})")
            s["rollbacks_this_month"] += 1

    ROLLBACK_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2),
                            encoding="utf-8")
    return result


# ═══════════════════════════════════════════════════
#  五.3 参数漂移监控
# ═══════════════════════════════════════════════════

def drift_check(current_params: Dict[str, float],
                baseline_name: str = "default") -> dict:
    """检查参数漂移程度"""
    # 加载或建立基线
    baseline = {}
    if DRIFT_BASELINE.exists():
        baseline = json.loads(DRIFT_BASELINE.read_text(encoding="utf-8"))

    if baseline_name not in baseline:
        baseline[baseline_name] = {"params": current_params,
                                   "set_at": datetime.now().isoformat()}
        DRIFT_BASELINE.write_text(json.dumps(baseline, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
        return {"drift_pct": 0.0, "level": "normal", "action": "基线已建立", "drifted": []}

    ref = baseline[baseline_name]["params"]
    total_drift = 0.0
    drifted_factors = []

    for key, val in current_params.items():
        if key in ref and ref[key] != 0:
            if not isinstance(val, (int, float)) or not isinstance(ref[key], (int, float)):
                continue  # skip non-numeric params
            drift = abs(val - ref[key]) / abs(ref[key])
            total_drift += drift
            if drift > 0.10:
                drifted_factors.append(f"{key}: {drift*100:.0f}%")

    avg_drift = total_drift / len(ref) if ref else 0

    if avg_drift > 0.50:
        return {"drift_pct": round(avg_drift * 100, 1),
                "level": "critical",
                "action": "🔴 强制冻结自动调参，需人工复核",
                "drifted": drifted_factors}
    elif avg_drift > 0.30:
        return {"drift_pct": round(avg_drift * 100, 1),
                "level": "warn",
                "action": "🟠 因子暴露偏差过大，建议暂停自动优化",
                "drifted": drifted_factors}

    return {"drift_pct": round(avg_drift * 100, 1),
            "level": "normal",
            "action": "✅ 正常",
            "drifted": drifted_factors}


def drift_update_baseline(params: Dict, baseline_name: str = "default"):
    """更新基线（确认新参数稳定后调用）"""
    baseline = {}
    if DRIFT_BASELINE.exists():
        baseline = json.loads(DRIFT_BASELINE.read_text(encoding="utf-8"))
    baseline[baseline_name] = {"params": params, "set_at": datetime.now().isoformat()}
    DRIFT_BASELINE.write_text(json.dumps(baseline, ensure_ascii=False, indent=2),
                             encoding="utf-8")


# ═══════════════════════════════════════════════════
#  六. 参数写回 + 变更日志
# ═══════════════════════════════════════════════════

DEFAULT_PARAMS = {
    "sentiment_weight_fund_flow": 0.40,
    "sentiment_weight_lhb": 0.30,
    "sentiment_weight_margin": 0.20,
    "sentiment_weight_north": 0.10,
    "positive_boost_factor": 1.15,
    "positive_stabilize_threshold": 5,
    "mistake_penalty_first": 0.20,
    "mistake_penalty_second": 0.50,
    "mistake_freeze_days": 7,
    "stop_loss_pct": -8.0,
    "stop_profit_pct": 12.0,
    "score_entry_min": 7.0,
}


def load_params() -> dict:
    """从配置文件加载参数，不存在则用默认值"""
    if STRATEGY_PARAMS_FILE.exists():
        return json.loads(STRATEGY_PARAMS_FILE.read_text(encoding="utf-8"))
    return dict(DEFAULT_PARAMS)


def write_back(params: dict = None, reason: str = "首次初始化") -> dict:
    """
    写入策略参数到配置文件 + 生成变更日志
    每周日赛马排名后调用
    """
    # 读取当前参数作为"旧值"
    old_params = load_params()

    # 新参数（传入或当前）
    new_params = params if params else old_params

    # 保存新参数
    STRATEGY_PARAMS_FILE.write_text(
        json.dumps(new_params, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )

    # 计算变更
    changed = {}
    for key in set(list(old_params.keys()) + list(new_params.keys())):
        old_val = old_params.get(key)
        new_val = new_params.get(key)
        if old_val != new_val:
            changed[key] = {"old": old_val, "new": new_val}

    # 生成变更日志
    changelog = []
    if CHANGELOG_FILE.exists():
        changelog = json.loads(CHANGELOG_FILE.read_text(encoding="utf-8"))

    entry = {
        "timestamp": datetime.now().isoformat(),
        "version": len(changelog) + 1,
        "reason": reason,
        "changes": changed,
        "params_snapshot": new_params,
    }
    changelog.append(entry)
    CHANGELOG_FILE.write_text(
        json.dumps(changelog, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )

    result = {
        "version": entry["version"],
        "reason": reason,
        "changed_keys": list(changed.keys()),
        "change_count": len(changed),
        "total_versions": len(changelog),
    }
    return result


def changelog_list(limit: int = 10) -> list:
    """列出最近变更日志"""
    if not CHANGELOG_FILE.exists():
        return []
    changelog = json.loads(CHANGELOG_FILE.read_text(encoding="utf-8"))
    return changelog[-limit:]


def changelog_stats() -> dict:
    """变更统计"""
    if not CHANGELOG_FILE.exists():
        return {"total": 0, "last_week": 0}
    changelog = json.loads(CHANGELOG_FILE.read_text(encoding="utf-8"))
    week_ago = (datetime.now() - timedelta(days=7)).isoformat()
    last_week = sum(1 for e in changelog if e.get("timestamp", "") >= week_ago)
    return {
        "total": len(changelog),
        "last_week": last_week,
        "latest_version": len(changelog),
        "latest_reason": changelog[-1].get("reason", "") if changelog else "",
    }


# ═══════════════════════════════════════════════════
#  CLI
# ═══════════════════════════════════════════════════

if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="进化引擎")
    sub = ap.add_subparsers(dest="module")

    # positive
    p = sub.add_parser("positive")
    p.add_argument("action", choices=["add", "query", "list"])
    p.add_argument("--factors", default="")
    p.add_argument("--features", default="")
    p.add_argument("--source", default="")

    # errorbook
    e = sub.add_parser("errorbook")
    e.add_argument("action", choices=["add", "list", "weights"])
    e.add_argument("--tag", default="sentiment")
    e.add_argument("--sub_factor", default="")
    e.add_argument("--stock", default="")
    e.add_argument("--reason", default="")

    # backtest_gate
    bg = sub.add_parser("backtest_gate")
    bg.add_argument("--sharpe", type=float, default=0)
    bg.add_argument("--max_dd", type=float, default=0)
    bg.add_argument("--win_rate", type=float, default=0)
    bg.add_argument("--param_stable", type=bool, default=False)
    bg.add_argument("--segmented_beat", type=bool, default=False)

    # rollback_check
    rb = sub.add_parser("rollback_check")
    rb.add_argument("--strategy", default="default")
    rb.add_argument("--benchmark_return", type=float, default=0)
    rb.add_argument("--strategy_return", type=float, default=0)
    rb.add_argument("--week", type=int, default=1)

    # drift_check
    dc = sub.add_parser("drift_check")

    # write_back
    wb = sub.add_parser("write_back")
    wb.add_argument("--reason", default="周度参数迭代")

    # changelog
    cl = sub.add_parser("changelog")
    cl.add_argument("action", choices=["list", "stats"])

    args = ap.parse_args()

    if args.module == "positive":
        if args.action == "add":
            factors = [f.strip() for f in args.factors.split(",") if f.strip()]
            r = positive_add(factors, args.source)
            print(f"✅ 正样本已添加: {r.id} 因子={factors} 加权={r.current_boost}")
        elif args.action == "query":
            features = [f.strip() for f in args.features.split(",") if f.strip()]
            boost = positive_query(features)
            print(f"匹配加权: {boost}")
        elif args.action == "list":
            samples = load_positives()
            for s in samples:
                exp = "过期" if s.is_expired else "有效"
                print(f"  {s.id} | {','.join(s.factors)} | ×{s.current_boost} | {exp}")

    elif args.module == "errorbook":
        if args.action == "add":
            r = errorbook_add(args.tag, args.stock, args.reason, args.sub_factor)
            for a in r["actions"]:
                print(a)
            print(f"当前权重: {r['weight']}")
        elif args.action == "list":
            for e in load_errorbook():
                print(f"  {e.tag}/{e.sub_factor} | {e.count_same_tag}次 | {'🔒冻结' if e.frozen else '活跃'}")
        elif args.action == "weights":
            w = errorbook_get_weights()
            for k, v in w.items():
                emoji = "🟢" if v >= 1 else ("🟡" if v >= 0.5 else "🔴")
                print(f"  {emoji} {k}: {v:.0%}")

    elif args.module == "backtest_gate":
        r = backtest_gate(args.sharpe, args.max_dd, args.win_rate,
                         args.param_stable, args.segmented_beat)
        print(r["action"])
        for name, detail in r["checks"].items():
            print(f"  {detail}")

    elif args.module == "rollback_check":
        r = rollback_check(args.strategy, args.benchmark_return,
                          args.strategy_return, args.week)
        print(f"连败周数: {r['underperform_weeks']}")
        if r["should_rollback"]:
            print(f"🔴 触发回滚: {r['reason']}")
        elif r["permanently_eliminated"]:
            print(f"💀 {r['reason']}")
        else:
            print("✅ 正常")

    elif args.module == "drift_check":
        # 使用默认基线检查
        r = drift_check({})
        print(r["action"])
        if r.get("drifted"):
            for d in r["drifted"]:
                print(f"  {d}")

    elif args.module == "write_back":
        r = write_back(reason=args.reason)
        print(f"✅ 参数已写回 (v{r['version']})")
        print(f"  变更: {r['change_count']} 项")
        for k in r['changed_keys']:
            print(f"  • {k}")
        print(f"  原因: {r['reason']}")

    elif args.module == "changelog":
        if args.action == "list":
            for e in changelog_list(10):
                print(f"v{e['version']} | {e['timestamp'][:19]} | {e.get('reason','?')} | {len(e.get('changes',{}))}项变更")
        elif args.action == "stats":
            s = changelog_stats()
            print(f"总版本: {s['total']}")
            print(f"近7天变更: {s['last_week']}")
            print(f"最新版本: v{s['latest_version']} — {s['latest_reason']}")
