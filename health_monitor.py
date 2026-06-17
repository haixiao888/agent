#!/usr/bin/env python3
"""
系统健康监控
============
- Tushare 积分监控 (< 1000 报警, < 500 暂停)
- API 失败计数器 (连续 2 天失败 → 启动模块 B)
- DeepSeek 429/503 故障兜底 (连续 2 次 → 切本地模板)
- Embedding 模型完整性校验

用法:
  python health_monitor.py check    # 全量检查
  python health_monitor.py api_fail <source>  # 记录一次 API 失败
  python health_monitor.py api_ok <source>    # 重置失败计数
"""
import json, sys, time, hashlib
from datetime import datetime, date, timedelta
from pathlib import Path

STATE_FILE = Path("D:/agent/data/health_state.json")
STATE_FILE.parent.mkdir(parents=True, exist_ok=True)

# 阈值
TUSHARE_CREDIT_WARN = 1000
TUSHARE_CREDIT_STOP = 500
API_FAIL_DAYS_THRESHOLD = 2    # 连续 N 天失败 → 启动模块 B
DEEPSEEK_FAIL_COUNT = 2        # 连续 N 次 429/503 → 切本地


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return _default_state()


def _default_state() -> dict:
    return {
        "api_failures": {},        # {source: {"count": N, "last_fail": "date"}}
        "deepseek_errors": 0,      # 连续 429/503 计数
        "deepseek_degraded": False, # 是否已降级到本地模板
        "tushare_credits": 0,      # 上次查到的积分
        "tushare_checked": "",
        "last_check": "",
    }


def save_state(s: dict):
    s["last_check"] = datetime.now().isoformat()
    STATE_FILE.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")


def check_tushare_credits() -> dict:
    """检查 Tushare 积分并返回详细信息"""
    s = load_state()
    result = {"status": "unknown", "credits": None, "msg": "", "tier": "normal"}

    try:
        from kb_engine import Collectors
        pro = Collectors._get_tushare_pro()
        if not pro:
            result.update(status="error", msg="Tushare 连接失败")
            return result

        # 通过 Tushare HTTP API 查询积分
        import urllib.request
        token_env = None
        env_path = Path("C:/Users/小皮/AppData/Local/hermes/.env")
        if env_path.exists():
            with open(env_path, encoding="utf-8") as f:
                for line in f:
                    if "TUSHARE_TOKEN" in line and not line.strip().startswith("#"):
                        token_env = line.split("=", 1)[1].strip().strip('"').strip("'")
                        break

        if not token_env:
            # 尝试从 tradingagents .env
            ta_env = Path("D:/agent/TradingAgents-CN/.env")
            if ta_env.exists():
                with open(ta_env, encoding="utf-8") as f:
                    for line in f:
                        if "TUSHARE_TOKEN" in line and not line.strip().startswith("#"):
                            token_env = line.split("=", 1)[1].strip().strip('"').strip("'")
                            break

        if token_env:
            import tushare as ts
            ts.set_token(token_env)
            api = ts.pro_api()
            # 调用 user API 获取积分信息
            try:
                df = api.query("user", fields="name,credits,level,expire_date")
                if df is not None and not df.empty:
                    row = df.iloc[0]
                    credits = int(row.get("credits", 0))
                    level = str(row.get("level", "?"))
                    expire = str(row.get("expire_date", "?"))
                    result.update(
                        status="ok", credits=credits, level=level,
                        expire_date=expire,
                        msg=f"积分 {credits}, 等级 {level}, 到期 {expire}"
                    )
                    s["tushare_credits"] = credits
                    s["tushare_level"] = level
                    s["tushare_expire"] = expire
                else:
                    result.update(status="warn", msg="user 接口返回空")
            except Exception as e:
                # user 接口可能权限不足，降级用 daily 探活
                df = pro.daily(trade_date=(date.today() - timedelta(days=1)).strftime("%Y%m%d"), limit=1)
                if df is not None and not df.empty:
                    result.update(status="ok", credits=None, msg="连接正常 (积分接口无权限)")
                    s["tushare_credits"] = -1  # -1 = 未知但可用
                else:
                    result.update(status="error", msg=str(e)[:80])
        else:
            result.update(status="error", msg="未找到 TUSHARE_TOKEN")

    except Exception as e:
        result.update(status="error", msg=str(e)[:100])

    s["tushare_checked"] = date.today().isoformat()
    save_state(s)
    return result


def tushare_credit_guard() -> dict:
    """Tushare 积分分级防护
    - < 1000: 仅弹窗提醒
    - < 500: 自动关停低频非必要历史回测接口
    Returns: 防护动作结果
    """
    status = check_tushare_credits()
    credits = status.get("credits")
    guard_result = {
        "credits": credits,
        "level": status.get("level", "?"),
        "checked_at": datetime.now().isoformat(),
        "tier": "normal",
        "actions": [],
        "disabled_apis": [],
    }

    if credits is not None and credits < 0:
        # -1 = 无法查询积分但 API 可用
        guard_result["tier"] = "unknown"
        guard_result["actions"].append("⚠️ 无法查询积分余额，请手动检查")
        return guard_result

    if credits is None:
        guard_result["tier"] = "unknown"
        guard_result["actions"].append("⚠️ 积分查询失败，系统正常运行但不保证积分充足")
        return guard_result

    # ═══ Tier 1: 积分 < 1000 → 弹窗提醒 ═══
    if credits < 1000:
        guard_result["tier"] = "warn"
        guard_result["actions"].append(
            f"⚠️ Tushare 积分仅剩 {credits}，低于 1000 警戒线。"
            f"建议：充值或减少非必要接口调用频率。"
        )

    # ═══ Tier 2: 积分 < 500 → 自动关停低频接口 ═══
    if credits < 500:
        guard_result["tier"] = "critical"
        # 低频非必要历史回测接口列表
        low_freq_apis = [
            "daily_basic",       # 每日指标（可用 daily 替代）
            "adj_factor",        # 复权因子（非实时需要）
            "stk_limit",         # 涨跌停价格
            "bak_basic",         # 备用基本信息
            "fina_indicator",    # 财务指标（改用单次查询）
            "fina_audit",        # 财务审计意见
            "fina_mainbz",       # 主营业务构成
            "index_daily",       # 指数日线（非核心）
            "index_weight",      # 指数权重
            "ths_daily",         # 同花顺日线（备用源）
            "top10_holders",     # 十大股东（周度已够）
            "top10_floatholders",# 十大流通股东
            "stk_holdernumber",  # 股东人数
            "stk_holdertrade",   # 股东增减持
            "block_trade",       # 大宗交易
            "pledge_stat",       # 股权质押
            "repurchase",        # 回购
        ]
        guard_result["disabled_apis"] = low_freq_apis
        guard_result["actions"].append(
            f"🔴 Tushare 积分仅剩 {credits}，低于 500 紧急线。"
            f"已自动关停 {len(low_freq_apis)} 个低频非必要历史回测接口。"
            f"核心接口 (daily/moneyflow/margin/moneyflow_hsgt/trade_cal) 保留运行。"
            f"充值后积分恢复至 500+ 自动解除限制。"
        )

        # 写入禁用标记文件
        guard_file = STATE_DIR / "tushare_guard.json"
        guard_file.write_text(json.dumps(guard_result, ensure_ascii=False, indent=2),
                            encoding="utf-8")
    else:
        # 积分正常 → 清除禁用标记
        guard_file = STATE_DIR / "tushare_guard.json"
        if guard_file.exists():
            guard_file.unlink()

    return guard_result


def is_api_disabled(api_name: str) -> bool:
    """检查指定接口是否被积分防护禁用"""
    guard_file = STATE_DIR / "tushare_guard.json"
    if not guard_file.exists():
        return False
    try:
        data = json.loads(guard_file.read_text(encoding="utf-8"))
        return api_name in data.get("disabled_apis", [])
    except Exception:
        return False


# ═══════════════════════════════════════════════════════
#  API 失败追踪
# ═══════════════════════════════════════════════════════


def record_api_failure(source: str) -> dict:
    """记录一次 API 失败"""
    s = load_state()
    today = date.today().isoformat()

    if source not in s["api_failures"]:
        s["api_failures"][source] = {"count": 0, "last_fail": "", "consecutive_days": 0}

    f = s["api_failures"][source]
    f["count"] += 1
    last = f.get("last_fail", "")
    f["last_fail"] = today

    if last == today or last == (date.today() - timedelta(days=1)).isoformat():
        f["consecutive_days"] += 1
    else:
        f["consecutive_days"] = 1

    # 检查是否需要启动模块 B
    need_browser = f["consecutive_days"] >= API_FAIL_DAYS_THRESHOLD

    save_state(s)
    return {
        "source": source,
        "total_fails": f["count"],
        "consecutive_days": f["consecutive_days"],
        "need_browser_fallback": need_browser,
    }


def record_api_success(source: str):
    """重置失败计数"""
    s = load_state()
    if source in s["api_failures"]:
        s["api_failures"][source]["consecutive_days"] = 0
    save_state(s)


def record_deepseek_error() -> dict:
    """记录一次 DeepSeek 429/503"""
    s = load_state()
    s["deepseek_errors"] += 1

    if s["deepseek_errors"] >= DEEPSEEK_FAIL_COUNT:
        s["deepseek_degraded"] = True

    save_state(s)
    return {
        "errors": s["deepseek_errors"],
        "degraded": s["deepseek_degraded"],
    }


def record_deepseek_ok():
    """DeepSeek 恢复"""
    s = load_state()
    s["deepseek_errors"] = 0
    s["deepseek_degraded"] = False
    save_state(s)


def check_embedding_model() -> dict:
    """校验嵌入模型完整性"""
    model_path = Path("D:/agent/models/BAAI/bge-small-zh-v1___5")
    if not model_path.exists():
        return {"status": "missing", "msg": "模型文件丢失 → 从 E 盘恢复"}
    # 检查核心文件
    required = ["pytorch_model.bin", "config.json", "tokenizer.json", "vocab.txt"]
    missing = [f for f in required if not (model_path / f).exists()]
    if missing:
        return {"status": "corrupt", "msg": f"缺少文件: {missing} → 从 E 盘恢复"}

    # 校验 pytorch_model.bin 大小
    model_file = model_path / "pytorch_model.bin"
    size_mb = model_file.stat().st_size / 1024 / 1024
    if size_mb < 50:  # 应该 ~91MB
        return {"status": "corrupt", "msg": f"模型文件异常 ({size_mb:.0f}MB) → 从 E 盘恢复"}

    return {"status": "ok", "msg": f"BGE-small-zh 完整 ({size_mb:.0f}MB)"}


def full_check() -> dict:
    """全量健康检查"""
    results = {}

    # Tushare
    results["tushare"] = check_tushare_credits()

    # API 失败状态
    s = load_state()
    results["api_failures"] = {}
    for source, info in s["api_failures"].items():
        if info["consecutive_days"] > 0:
            results["api_failures"][source] = info

    # DeepSeek 状态
    results["deepseek"] = {
        "errors": s["deepseek_errors"],
        "degraded": s["deepseek_degraded"],
    }

    # 嵌入模型
    results["embedding"] = check_embedding_model()

    # 磁盘 (复用 disk_guard)
    try:
        from disk_guard import check_disks
        results["disks"] = check_disks()
    except Exception:
        pass

    return results


# ═══════════════════════════════════════════════════

if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["check", "credit_guard", "api_fail", "api_ok", "deepseek_err", "deepseek_ok"])
    ap.add_argument("--source", default="unknown")
    args = ap.parse_args()

    if args.action == "check":
        results = full_check()
        print(json.dumps(results, ensure_ascii=False, indent=2, default=str))

    elif args.action == "credit_guard":
        r = tushare_credit_guard()
        print(json.dumps(r, ensure_ascii=False, indent=2))
        if r["tier"] == "critical":
            print("\n🔴 已关停接口:")
            for api in r["disabled_apis"]:
                print(f"  - {api}")

    elif args.action == "api_fail":
        r = record_api_failure(args.source)
        print(json.dumps(r, ensure_ascii=False))

    elif args.action == "api_ok":
        record_api_success(args.source)
        print(f"✅ {args.source} 恢复正常")

    elif args.action == "deepseek_err":
        r = record_deepseek_error()
        print(json.dumps(r, ensure_ascii=False))

    elif args.action == "deepseek_ok":
        record_deepseek_ok()
        print("✅ DeepSeek 恢复正常")
