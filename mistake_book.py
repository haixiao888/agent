#!/usr/bin/env python3
"""
错题本系统
==========
- 记录推荐错误 → 本地向量化 → 下次推荐前检索
- 相似度 > 80% → 降1星 + 仓位8折 + 额外风险提示
- 连续 3 次同类错误 → 冻结 7 天

用法:
  python mistake_book.py add <code> <reason>     # 记录错误
  python mistake_book.py check <code> <context>  # 检查是否有相似错误
  python mistake_book.py list                    # 列出最近错误
  python mistake_book.py stats                   # 统计
"""
import json, hashlib, math
from datetime import datetime, date, timedelta
from pathlib import Path
from typing import Optional, List, Dict

MISTAKE_FILE = Path("D:/agent/data/mistakes.json")
MISTAKE_FILE.parent.mkdir(parents=True, exist_ok=True)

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


def load_mistakes() -> list:
    if MISTAKE_FILE.exists():
        return json.loads(MISTAKE_FILE.read_text(encoding="utf-8"))
    return []


def save_mistakes(data: list):
    MISTAKE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def add_mistake(code: str, reason: str, rec_price: float = 0, actual_price: float = 0, strategy_id: str = ""):
    """记录一次推荐错误"""
    mistakes = load_mistakes()
    now = datetime.now()

    # 生成错误摘要向量
    text = f"推荐{code}失败: {reason}"
    try:
        emb = get_embedder().encode([text])[0].tolist()
    except Exception:
        emb = []

    record = {
        "code": code,
        "reason": reason,
        "rec_price": rec_price,
        "actual_price": actual_price,
        "loss_pct": round((actual_price / rec_price - 1) * 100, 2) if rec_price > 0 else 0,
        "strategy_id": strategy_id,
        "date": now.strftime("%Y-%m-%d"),
        "time": now.isoformat(),
        "embedding": emb[:50],  # 截断存储
        "hash": hashlib.md5(text.encode()).hexdigest()[:12],
    }
    mistakes.append(record)
    save_mistakes(mistakes)
    return record


def check_mistake(code: str, context: str = "") -> dict:
    """检查是否有相似错误 → 返回降权建议"""
    mistakes = load_mistakes()
    if not mistakes:
        return {"similar": False, "action": "无历史错误"}

    recent = [m for m in mistakes if (datetime.now() - datetime.fromisoformat(m["time"])).days <= 30]
    if not recent:
        return {"similar": False, "action": "30天内无错误"}

    # 按股票代码匹配
    same_code = [m for m in recent if m["code"] == code]

    # 按语义匹配
    similar = []
    if context and recent:
        try:
            ctx_emb = get_embedder().encode([context])[0]
            for m in recent:
                if m.get("embedding") and len(m["embedding"]) > 0:
                    import numpy as np
                    sim = cosine_sim(ctx_emb, np.array(m["embedding"]))
                    if sim > 0.80:
                        similar.append({"mistake": m, "similarity": round(sim, 3)})
        except Exception:
            pass

    # 统计同类错误次数
    same_hash = [m for m in recent if m.get("hash") == (hashlib.md5(f"推荐{code}失败: {context}".encode()).hexdigest()[:12] if context else "")]

    # 降权规则
    freeze = False
    downgrade_stars = 0
    downgrade_position = 1.0
    extra_warnings = []

    if len(same_code) >= 2:
        downgrade_stars = max(downgrade_stars, 1)
        downgrade_position = min(downgrade_position, 0.8)
        extra_warnings.append(f"⚠️ {code} 近30天已有{len(same_code)}次推荐失败记录")

    if len(similar) > 0:
        downgrade_stars = max(downgrade_stars, 1)
        downgrade_position = min(downgrade_position, 0.8)
        extra_warnings.append(f"⚠️ 语义相似度 {similar[0]['similarity']*100:.0f}% → 历史类似错误")

    if len(same_hash) >= 3:
        freeze = True
        extra_warnings.append(f"🚫 连续3次同类错误 → 冻结7天")

    return {
        "similar": len(similar) > 0 or len(same_code) > 0,
        "downgrade_stars": downgrade_stars,
        "downgrade_position": round(downgrade_position, 2),
        "freeze": freeze,
        "same_code_count": len(same_code),
        "similar_count": len(similar),
        "warnings": extra_warnings,
    }


def list_mistakes(days: int = 7) -> list:
    mistakes = load_mistakes()
    cutoff = datetime.now() - timedelta(days=days)
    result = []
    for m in mistakes:
        ts = m.get("time") or m.get("date", "")
        if not ts:
            continue
        try:
            if datetime.fromisoformat(ts) > cutoff:
                result.append(m)
        except ValueError:
            # date-only string, parse as date
            try:
                if datetime.strptime(ts, "%Y-%m-%d") > cutoff:
                    result.append(m)
            except ValueError:
                continue
    return result


def stats() -> dict:
    mistakes = load_mistakes()
    recent = list_mistakes(30)
    by_code = {}
    for m in recent:
        c = m["code"]
        by_code[c] = by_code.get(c, 0) + 1

    return {
        "total": len(mistakes),
        "recent_30d": len(recent),
        "most_mistakes": sorted(by_code.items(), key=lambda x: -x[1])[:5],
        "avg_loss_pct": round(sum(m.get("loss_pct", 0) for m in recent) / max(len(recent), 1), 2),
    }


# ═══════════════════════════════════════════════════

if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["add", "check", "list", "stats", "auto"])
    ap.add_argument("--code", default="")
    ap.add_argument("--reason", default="")
    ap.add_argument("--context", default="")
    ap.add_argument("--rec_price", type=float, default=0)
    ap.add_argument("--actual_price", type=float, default=0)
    args = ap.parse_args()

    if args.action == "auto":
        # 从模拟盘交易历史自动提取亏损交易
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
                if pnl >= 0:
                    continue  # 只记录亏损
                code = t.get("code", "")
                # 检查是否已记录
                existing = load_mistakes()
                already = any(
                    e["code"] == code and e.get("date") == t.get("date", "")
                    for e in existing
                )
                if already:
                    continue
                loss_pct = round(pnl / t.get("amount", 1) * 100, 1)
                add_mistake(
                    code=code,
                    reason=f"模拟盘亏损 {loss_pct}%",
                )
                added += 1
            print(f"✅ 自动录入 {added} 条错题")

    elif args.action == "add":
        r = add_mistake(args.code, args.reason, args.rec_price, args.actual_price)
        print(f"✅ 已记录 {args.code}: {args.reason}")

    elif args.action == "check":
        result = check_mistake(args.code, args.context)
        print(json.dumps(result, ensure_ascii=False, indent=2))

    elif args.action == "list":
        mistakes = list_mistakes()
        print(f"最近 7 天错误: {len(mistakes)} 条")
        for m in mistakes:
            print(f"  {m['date']} {m['code']} 亏损{m.get('loss_pct',0):+.1f}% — {m['reason'][:50]}")

    elif args.action == "stats":
        s = stats()
        print(f"总错误: {s['total']} | 近30天: {s['recent_30d']} | 均亏损: {s['avg_loss_pct']:.1f}%")
        print("高频错误股:")
        for code, cnt in s["most_mistakes"]:
            print(f"  {code}: {cnt}次")
