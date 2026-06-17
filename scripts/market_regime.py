#!/usr/bin/env python3
"""市场状态检测——供推荐引擎读取，输出仓位系数和板块偏好"""
import json, sys
from pathlib import Path
from datetime import date

sys.path.insert(0, r'D:\agent')
STATE_FILE = Path(r"D:\agent\data\alert_state.json")
REGIME_FILE = Path(r"D:\agent\data\market_regime.json")

def detect_regime():
    """检测市场状态并输出仓位系数"""
    result = {"date": date.today().isoformat(), "regime": "unknown", "position_mult": 1.0}
    
    # 1. 读取sentinel的板块数据
    if STATE_FILE.exists():
        state = json.loads(STATE_FILE.read_text(encoding='utf-8'))
        market = state.get('_market', {})
        
        # 计算板块平均涨跌
        chgs = [d.get('chg', 0) for d in market.values()]
        if chgs:
            avg_chg = sum(chgs) / len(chgs)
            up_count = sum(1 for c in chgs if c > 0)
            down_count = len(chgs) - up_count
            
            # 板块广度
            breadth = up_count / len(chgs) if chgs else 0.5
            
            if avg_chg > 1.0 and breadth > 0.6:
                result["regime"] = "强势"
                result["position_mult"] = 1.0
            elif avg_chg > 0 and breadth >= 0.5:
                result["regime"] = "偏强"
                result["position_mult"] = 0.9
            elif avg_chg < -1.0 and breadth < 0.4:
                result["regime"] = "弱势"
                result["position_mult"] = 0.4
            elif avg_chg < 0:
                result["regime"] = "偏弱"
                result["position_mult"] = 0.6
            else:
                result["regime"] = "震荡"
                result["position_mult"] = 0.7
            
            result["avg_chg"] = round(avg_chg, 2)
            result["breadth"] = round(breadth, 2)
            result["up_sectors"] = [d.get('label','?') for d in market.values() if d.get('chg',0) > 0]
            result["down_sectors"] = [d.get('label','?') for d in market.values() if d.get('chg',0) < 0]
    
    REGIME_FILE.parent.mkdir(parents=True, exist_ok=True)
    REGIME_FILE.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    return result

if __name__ == '__main__':
    r = detect_regime()
    print(f"市场: {r['regime']} | 仓位系数: {r['position_mult']}")
    print(f"上涨: {r.get('up_sectors',[])}")
    print(f"下跌: {r.get('down_sectors',[])}")
