#!/usr/bin/env python3
"""盘前飞行检查——06:55执行,验证所有前置条件"""
import json, sys, os
from pathlib import Path
from datetime import date

CHECKS = []

def check(name, condition, detail=""):
    global CHECKS
    ok = condition
    CHECKS.append({"name": name, "ok": ok, "detail": detail})
    return ok

# 1. 模拟盘是否已初始化
acc_file = Path(r"D:\agent\data\paper_account.json")
acc_ok = acc_file.exists()
if acc_ok:
    acc = json.loads(acc_file.read_text(encoding='utf-8'))
    acc_ok = acc.get('cash', 0) > 0
check("模拟盘初始化", acc_ok, f"现金¥{acc.get('cash',0):,.0f}" if acc_ok else "未初始化")

# 2. 沙盘闸门是否存在
sandbox_file = Path(r"D:\agent\data\sandbox_result.json")
sandbox_ok = sandbox_file.exists()
gate_info = ""
if sandbox_ok:
    gate = json.loads(sandbox_file.read_text(encoding='utf-8')).get('gate_decision', {})
    sandbox_ok = not gate.get('force_empty', False)  # force_empty不算失败,只是空仓
    gate_info = f"force_empty={gate.get('force_empty')}, cap={gate.get('max_position_cap', 0.3)}"
check("沙盘闸门", sandbox_file.exists(), gate_info)

# 3. 收盘价缓存
cache_file = Path(r"D:\agent\data\close_cache.json")
cache_ok = cache_file.exists() and cache_file.stat().st_size > 1000
cache_age = 0
if cache_ok:
    from datetime import datetime
    cache_age = (datetime.now().timestamp() - cache_file.stat().st_mtime) / 3600
check("收盘价缓存", cache_ok, f"{cache_file.stat().st_size//1024}KB, {cache_age:.1f}h前" if cache_ok else "缺失")

# 4. 交易日确认
sys.path.insert(0, r'D:\agent')
from trading_day import is_trading_day
is_td = is_trading_day()
check("交易日", is_td, "今日交易" if is_td else "休市")

# 5. QMT连通性
qmt_ok = False
try:
    sys.path.insert(0, r'C:\国金证券QMT交易端\bin.x64\Lib\site-packages')
    from xtquant import xttrader
    t = xttrader.XtQuantTrader(r'C:\国金证券QMT交易端\userdata_mini', 0)
    t.start()
    import time; time.sleep(0.3)
    qmt_ok = t.connect() == 0
except:
    pass
check("QMT连接", qmt_ok, "在线" if qmt_ok else "离线(盘前正常)")

# 6. 市场状态
regime_file = Path(r"D:\agent\data\market_regime.json")
regime_ok = regime_file.exists()
regime_info = ""
if regime_ok:
    r = json.loads(regime_file.read_text(encoding='utf-8'))
    regime_info = f"{r.get('regime','?')}, 仓位×{r.get('position_mult',1.0)}"
check("市场状态", regime_ok, regime_info)

# 汇总
all_ok = all(c['ok'] for c in CHECKS)
today = date.today().isoformat()

result = {"date": today, "all_ok": all_ok, "checks": CHECKS}
Path(r"D:\agent\data\preflight.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))

# 输出
print(f"✈️ 盘前检查 | {today}")
print(f"━━━━━━━━━━━━━━━━━━━━━━")
for c in CHECKS:
    emoji = "✅" if c['ok'] else "❌"
    print(f"{emoji} {c['name']}: {c['detail']}")
print(f"━━━━━━━━━━━━━━━━━━━━━━")
print(f"{'✅ 全部通过,可以起飞' if all_ok else '❌ 有前置失败,建议排查'}")
sys.exit(0 if all_ok else 1)
