#!/usr/bin/env python3
"""
正样本库系统
=============
- 记录推荐成功 → 本地向量化 → 下次推荐前检索
- 相似度 > 80% → 因子加权 +15%
- 连续 5 次同类成功 → 固化策略权重

用法:
  python positive_book.py add <code> <reason> [rec_price] [actual_price] [strategy_id]
  python positive_book.py check <code> <context>
  python positive_book.py list
  python positive_book.py stats
"""
import json, hashlib, math
from datetime import datetime, date, timedelta
from pathlib import Path
from typing import Optional, List, Dict

POSITIVE_FILE = Path("D:/agent/data/positives.json")
POSITIVE_FILE.parent.mkdir(parents=True, exist_ok=True)

# 嵌入模型 (懒加载)
_embedder = None


def get_embedder():
    global _embedder
    if _embedder is None:
        from sentence_transformers import SentenceTransformer
        _embedder = SentenceTransformer("D:/agent/models/BAAI/bge-small-zh-v1___5")
    return _embedder


def cosine_sim(a, b) -> float:
    import numpy as np
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))


def load_positives() -> list:
    if POSITIVE_FILE.exists():
        return json.loads(POSITIVE_FILE.read_text(encoding="utf-8"))
    return []


def save_positives(data: list):
    POSITIVE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def add_positive(code: str, reason: str, core_factors: str = "",
                 rec_price: float = 0, actual_price: float = 0,
                 strategy_id: str = "", verify_result: str = "成功"):
    """记录一次成功推荐"""
    positives = load_positives()
    now = datetime.now()

    gain_pct = round((actual_price / rec_price - 1) * 100, 2) if rec_price > 0 else 0

    # 生成摘要向量
    text = f"推荐{code}成功: {reason}"
    try:
        emb = get_embedder().encode([text])[0].tolist()
    except Exception:
        emb = []

    record = {
        "code": code,
        "reason": reason,
        "core_factors": core_factors,      # 如"机构净买入+北向增持"
        "rec_price": rec_price,
        "actual_price": actual_price,
        "gain_pct": gain_pct,
        "verify_result": verify_result,    # 成功/部分成功
        "strategy_id": strategy_id,
        "date": now.strftime("%Y-%m-%d"),
        "time": now.isoformat(),
        "embedding": emb[:50],
        "hash": hashlib.md5(text.encode()).hexdigest()[:12],
    }
    positives.append(record)
    save_positives(positives)
    return record


def check_positive(code: str, context: str = "") -> dict:
    """检查是否有相似成功记录 → 返回因子加权建议"""
    positives = load_positives()
    if not positives:
        return {"boost": 0, "total": 0, "matches": []}

    try:
        emb = get_embedder().encode([f"推荐{code}成功: {context}"])[0]
    except Exception:
        emb = []

    boost = 0
    recent = [p for p in positives if p["date"] >= (date.today() - timedelta(days=30)).isoformat()]

    if emb:
        for p in positives:
            if p.get("embedding"):
                sim = cosine_sim(emb, p["embedding"][:len(emb)])
                if sim > 0.80:
                    boost += 15  # +15% 权重

    # 连续 5 次同类成功：固化
    code_count = sum(1 for p in positives if p["code"] == code and p["verify_result"] == "成功")

    return {
        "boost": min(boost, 30),        # 最多加 30%
        "total": len(positives),
        "recent_30d": len(recent),
        "code_success_count": code_count,
        "stabilized": code_count >= 5,   # 固化标记
    }


def list_positives(limit: int = 20) -> list:
    positives = load_positives()
    positives.sort(key=lambda x: x["time"], reverse=True)
    return positives[:limit]


def stats() -> dict:
    positives = load_positives()
    if not positives:
        return {"total": 0, "by_code": {}, "avg_gain_pct": 0, "code_count": 0}

    by_code = {}
    for p in positives:
        c = p["code"]
        if c not in by_code:
            by_code[c] = {"total": 0, "success": 0, "partial": 0}
        by_code[c]["total"] += 1
        vr = p.get("verify_result", "成功")
        if vr == "成功":
            by_code[c]["success"] += 1
        elif vr == "部分成功":
            by_code[c]["partial"] += 1

    return {
        "total": len(positives),
        "by_code": by_code,
        "avg_gain_pct": round(sum(p["gain_pct"] for p in positives) / len(positives), 2) if positives else 0,
        "code_count": len(by_code),
    }


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=["add", "check", "list", "stats", "auto"])
    p.add_argument("code", nargs="?", default="")
    p.add_argument("reason", nargs="?", default="")
    p.add_argument("--rec-price", type=float, default=0)
    p.add_argument("--actual-price", type=float, default=0)
    p.add_argument("--strategy", default="")
    p.add_argument("--factors", default="")
    args = p.parse_args()

    if args.action == "auto":
        history_file = Path("D:/agent/data/paper_history.json")
        if not history_file.exists():
            print("无模拟盘交易历史，跳过")
        else:
            trades = json.loads(history_file.read_text(encoding="utf-8"))
            added = 0
            for t in trades:
                if t.get("type") != "sell":
                    continue
                pnl = t.get("pnl", 0)
                if pnl <= 0:
                    continue  # 只记录盈利
                code = t.get("code", "")
                existing = load_positives()
                already = any(
                    e["code"] == code and e.get("date") == t.get("date", "")
                    for e in existing
                )
                if already:
                    continue
                gain_pct = round(pnl / t.get("amount", 1) * 100, 1)
                add_positive(
                    code=code,
                    reason=f"模拟盘盈利 {gain_pct}%",
                )
                added += 1
            print(f"✅ 自动录入 {added} 条正样本")

    elif args.action == "add":
        r = add_positive(args.code, args.reason, core_factors=args.factors,
                         rec_price=args.rec_price, actual_price=args.actual_price,
                         strategy_id=args.strategy)
        print(json.dumps(r, ensure_ascii=False, indent=2))
    elif args.action == "check":
        r = check_positive(args.code, args.reason)
        print(json.dumps(r, ensure_ascii=False, indent=2))
    elif args.action == "list":
        for p in list_positives():
            print(f"{p['date']} {p['code']} [{p.get('verify_result','?')}] "
                  f"{p.get('gain_pct',0):.1f}% {p['reason'][:60]}")
    elif args.action == "stats":
        s = stats()
        print(f"总记录: {s['total']}")
        print(f"去重标的: {s['code_count']}")
        print(f"平均涨幅: {s['avg_gain_pct']}%")
