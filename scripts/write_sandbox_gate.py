#!/usr/bin/env python3
"""沙盘闸门写入脚本 — 由 23:30 cron 作为 no_agent script 执行。
读 red_line_state.json 和 reconciliation_pass.json，写 sandbox_result.json。
LLM 不能跳过此脚本。"""
import json, os, sys
from pathlib import Path
from datetime import datetime

DATA = Path("D:/agent/data")

def main():
    gate = {
        "date": datetime.now().strftime("%Y-%m-%d"),
        "gate": "open",
        "max_position": 0.30,
        "holds": True,
        "market_regime": "偏空",
        "position_coefficient": 0.60,
        "alerts": [],
        "updated": datetime.now().isoformat(),
    }

    # 读风控红线
    rl_path = DATA / "red_line_state.json"
    if rl_path.exists():
        try:
            rl = json.loads(rl_path.read_text(encoding="utf-8"))
            if rl.get("overall_tag") == "红灯":
                gate["gate"] = "empty"
                gate["max_position"] = 0.0
                gate["alerts"].append("风控红灯→强制空仓")
        except Exception:
            pass

    # 读对账状态
    rec_path = DATA / "reconciliation_pass.json"
    if rec_path.exists():
        try:
            rec = json.loads(rec_path.read_text(encoding="utf-8"))
            if not rec.get("ok"):
                gate["alerts"].append("对账未通过→降低仓位")
                gate["max_position"] = 0.15
        except Exception:
            gate["alerts"].append("对账文件读取失败")

    # 写闸门
    DATA.mkdir(parents=True, exist_ok=True)
    (DATA / "sandbox_result.json").write_text(
        json.dumps(gate, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"闸门: {gate['gate']} 仓位上限: {gate['max_position']*100:.0f}%")
    if gate["alerts"]:
        for a in gate["alerts"]:
            print(f"  ⚠️ {a}")

if __name__ == "__main__":
    main()
