#!/usr/bin/env python3
"""
Hermes 金融领域知识库引擎 (Domain KB Engine)
=============================================
四个子库：kb_sentiment | kb_risk | kb_fundamental | kb_macro
管道：采集 → 清洗 → 质量分(≥0.70) → 切分 → BGE-small-zh 向量化(512维) → ChromaDB

用法:
  python kb_engine.py pipeline --kb all --reset   # 清库+全量入库
  python kb_engine.py query --kb sentiment --query "华东医药跌了" --stock 000963.SZ
  python kb_engine.py cleanup --retention 90      # 清理90天前旧数据
  python kb_engine.py stats
"""

import os, sys, json, re, time, hashlib
from datetime import datetime, date, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Any, Tuple
from dataclasses import dataclass, field
from enum import Enum

import numpy as np
import pandas as pd

# ── 路径配置 ──────────────────────────────────────
AGENT_DIR = Path("D:/agent")
KB_DATA_DIR = AGENT_DIR / "kb_data"
MODEL_PATH = "D:/agent/models/BAAI/bge-small-zh-v1___5"
HERMES_ENV = Path(os.environ.get("HERMES_HOME", "")) / ".env"

PORTFOLIO = {
    "000963.SZ": {"name": "华东医药", "shares": 7900, "cost": 28.66},
    "600298.SH": {"name": "安琪酵母", "shares": 3400, "cost": 34.90},
}

KB_DATA_DIR.mkdir(parents=True, exist_ok=True)


# ═══════════════════════════════════════════════════
#  数据模型
# ═══════════════════════════════════════════════════

class KBDomain(str, Enum):
    SENTIMENT = "kb_sentiment"
    RISK = "kb_risk"
    FUNDAMENTAL = "kb_fundamental"
    MACRO = "kb_macro"


class SourceType(str, Enum):
    TUSHARE = "tushare"
    EASTMONEY = "eastmoney"
    AKSHARE = "akshare"
    CNINFO = "cninfo"


SOURCE_WEIGHTS = {
    SourceType.TUSHARE: 0.20,
    SourceType.EASTMONEY: 0.15,
    SourceType.AKSHARE: 0.10,
    SourceType.CNINFO: 0.12,
}


class FallbackTracker:
    """数据源降级跟踪：API连续失败2天 → 自动启动备用源; API恢复 → 自动切回"""

    _state_file = AGENT_DIR / "data" / "fallback_state.json"

    @classmethod
    def _load(cls) -> dict:
        if cls._state_file.exists():
            return json.loads(cls._state_file.read_text(encoding="utf-8"))
        return {}

    @classmethod
    def _save(cls, state: dict):
        cls._state_file.parent.mkdir(parents=True, exist_ok=True)
        cls._state_file.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")

    @classmethod
    def api_failed(cls, source: str, api_name: str):
        """记录一次 API 失败"""
        state = cls._load()
        key = f"{source}:{api_name}"
        state[key] = state.get(key, 0) + 1
        cls._save(state)

    @classmethod
    def api_success(cls, source: str, api_name: str):
        """记录 API 成功 → 重置计数器"""
        state = cls._load()
        key = f"{source}:{api_name}"
        if state.get(key, 0) > 0:
            state[key] = 0
            cls._save(state)

    @classmethod
    def should_fallback(cls, source: str, api_name: str) -> bool:
        """API 连续失败 ≥ 2 次 → 应启动备用源"""
        state = cls._load()
        return state.get(f"{source}:{api_name}", 0) >= 2

    @classmethod
    def is_fallback_active(cls, source: str, api_name: str) -> bool:
        """备用源是否激活中"""
        return cls.should_fallback(source, api_name)

    @classmethod
    def status(cls) -> dict:
        return cls._load()


@dataclass
class KBRecord:
    kb_domain: KBDomain
    stock_code: str
    stock_name: str
    record_date: str
    source: SourceType
    text: str
    metadata: Dict[str, Any] = field(default_factory=dict)
    quality_score: float = 0.0
    chunk_id: str = ""

    def __post_init__(self):
        if not self.chunk_id:
            raw = f"{self.kb_domain}|{self.stock_code}|{self.record_date}|{self.source}|{self.text}"
            self.chunk_id = hashlib.md5(raw.encode()).hexdigest()[:24]

    def to_meta(self) -> dict:
        return {
            "kb_domain": self.kb_domain,
            "stock_code": self.stock_code,
            "stock_name": self.stock_name,
            "record_date": self.record_date,
            "source": self.source,
            "quality_score": self.quality_score,
            "chunk_id": self.chunk_id,
            "ingest_time": datetime.now().isoformat(),
            **self.metadata,
        }


# ═══════════════════════════════════════════════════
#  质量打分器
# ═══════════════════════════════════════════════════

class QualityScorer:
    """0-1 质量分，门禁 ≥0.70"""

    @staticmethod
    def _parse_date(date_str: str) -> Optional[datetime]:
        if not date_str:
            return None
        for fmt in ["%Y-%m-%d", "%Y%m%d", "%Y-%m", "%Y%m", "%Y"]:
            try:
                return datetime.strptime(str(date_str)[:10], fmt)
            except (ValueError, TypeError):
                continue
        return None

    @staticmethod
    def score(record: KBRecord) -> float:
        s = 0.0

        # 完整性 (0-0.4)
        required = ["stock_code", "record_date", "text"]
        if record.kb_domain == KBDomain.MACRO:
            required.remove("stock_code")
        filled = sum(1 for f in required if getattr(record, f, None))
        s += (filled / len(required)) * 0.40

        # 时效性 (0-0.3)
        d = QualityScorer._parse_date(record.record_date)
        if d:
            days_ago = (datetime.now() - d).days
            if days_ago <= 1:       s += 0.30
            elif days_ago <= 7:     s += 0.28
            elif days_ago <= 30:    s += 0.25
            elif days_ago <= 90:    s += 0.20
            elif days_ago <= 365:   s += 0.15
            else:                   s += 0.10
        else:
            s += 0.10

        # 数据源可靠性 (0-0.2)
        s += SOURCE_WEIGHTS.get(record.source, 0.05)

        # 数据价值 (0-0.1)
        has_numbers = bool(re.search(r'\d+\.?\d*', record.text))
        text_len = len(record.text)
        if has_numbers and text_len > 30:
            s += 0.10
        elif has_numbers or text_len > 20:
            s += 0.05

        return round(min(s, 1.0), 4)

    @staticmethod
    def gate(record: KBRecord) -> Tuple[bool, float]:
        s = QualityScorer.score(record)
        record.quality_score = s
        return s >= 0.70, s


# ═══════════════════════════════════════════════════
#  文本切分器
# ═══════════════════════════════════════════════════

class Chunker:
    @staticmethod
    def sentiment_daily(stock_code: str, stock_name: str, date_str: str,
                        close: float, pct_chg: float, amount: float,
                        lhb_net: Optional[float] = None,
                        fund_flow_main: Optional[float] = None) -> str:
        parts = [f"{stock_name}({stock_code}) {date_str}"]
        parts.append(f"收盘{close:.2f}元 涨跌{pct_chg:+.2f}% 成交{amount/1e5:.0f}亿")
        if fund_flow_main is not None:
            parts.append(f"主力净流入{fund_flow_main/1e4:+.0f}万")
        if lhb_net is not None:
            parts.append(f"龙虎榜净买额{lhb_net/1e8:+.2f}亿")
        return " ".join(parts)

    @staticmethod
    def sentiment_lhb(row: dict) -> str:
        code = row.get("SECURITY_CODE", "?")
        name = row.get("SECURITY_NAME_ABBR", "?")
        date_raw = str(row.get("TRADE_DATE", ""))[:10]
        net = (row.get("BILLBOARD_NET_AMT") or 0) / 1e8
        buy = (row.get("BILLBOARD_BUY_AMT") or 0) / 1e8
        sell = (row.get("BILLBOARD_SELL_AMT") or 0) / 1e8
        reason = row.get("EXPLAIN", "")[:50]
        return f"龙虎榜 {name}({code}) {date_raw} 净买{net:+.2f}亿 买入{buy:.2f}亿 卖出{sell:.2f}亿 {reason}"

    @staticmethod
    def sentiment_lhb_akshare(row) -> str:
        """AKShare LHB 字段适配"""
        import pandas as pd
        code = str(row.get("代码", "?"))
        name = str(row.get("名称", "?"))
        date_raw = str(row.get("上榜日期", ""))[:10]
        net = float(row.get("净买额", 0) or 0) / 1e8
        buy = float(row.get("买入额", 0) or 0) / 1e8
        sell = float(row.get("卖出额", 0) or 0) / 1e8
        reason = str(row.get("上榜原因", ""))[:50]
        return f"龙虎榜 {name}({code}) {date_raw} 净买{net:+.2f}亿 买入{buy:.2f}亿 卖出{sell:.2f}亿 {reason}"

    @staticmethod
    def risk_shareholder(stock_code: str, row) -> str:
        name = str(row.get("holder_name", ""))[:20]
        change = row.get("hold_change", 0)
        ratio = row.get("hold_ratio", 0)
        end_date = str(row.get("end_date", ""))[:10]
        return f"股东变动 {stock_code} {end_date} {name} 变动{change/10000:+.0f}万股 持股{ratio:.2f}%"

    @staticmethod
    def fundamental_financial(stock_code: str, stock_name: str, row) -> str:
        eps = row.get("eps", 0) or 0
        roe = row.get("roe", 0) or 0
        gp = row.get("grossprofit_margin", 0) or 0
        debt = row.get("debt_to_assets", 0) or 0
        end_date = str(row.get("end_date", ""))[:10]
        return (f"财务 {stock_name}({stock_code}) {end_date} "
                f"EPS{eps:.2f} ROE{roe:.1f}% 毛利率{gp:.1f}% 负债率{debt:.1f}%")

    @staticmethod
    def fundamental_research(row: dict) -> str:
        code = row.get("stockCode", "?")
        name = row.get("stockName", "?")
        org = row.get("orgName", "?")
        rating = row.get("rating", "?")
        target = row.get("targetPrice", "?")
        pub_date = row.get("publishDate", "?")
        title = row.get("title", "")[:60]
        return f"研报 {name}({code}) {pub_date} {org} 评级{rating} 目标价{target} {title}"

    @staticmethod
    def fundamental_research_akshare(row) -> str:
        """AKShare 研报字段适配"""
        code = str(row.get("股票代码", "?"))
        name = str(row.get("股票简称", "?"))
        org = str(row.get("机构", "?"))
        rating = str(row.get("东财评级", "?"))
        pub_date = str(row.get("日期", "?"))[:10]
        title = str(row.get("报告名称", ""))[:60]
        eps = row.get("2026-盈利预测-收益", "")
        return f"研报 {name}({code}) {pub_date} {org} 评级{rating} EPS预测{eps} {title}"

    @staticmethod
    def macro_indicator(name: str, date_str: str, value: float, unit: str = "") -> str:
        return f"宏观 {name} {date_str} {value:.2f}{unit}"


# ═══════════════════════════════════════════════════
#  向量嵌入器
# ═══════════════════════════════════════════════════

class Embedder:
    def __init__(self, model_path: str = MODEL_PATH):
        self._model = None
        self._model_path = model_path

    @property
    def model(self):
        if self._model is None:
            from sentence_transformers import SentenceTransformer
            self._model = SentenceTransformer(self._model_path)
        return self._model

    def encode(self, texts: List[str], batch_size: int = 64) -> np.ndarray:
        if not texts:
            return np.array([])
        return self.model.encode(
            texts, batch_size=batch_size,
            show_progress_bar=len(texts) > 100,
            normalize_embeddings=True,
        )

    @property
    def dim(self) -> int:
        return self.model.get_sentence_embedding_dimension()


# ═══════════════════════════════════════════════════
#  ChromaDB 集合管理器
# ═══════════════════════════════════════════════════

class KBCollection:
    def __init__(self, domain: KBDomain, persist_dir: Path = KB_DATA_DIR):
        import chromadb
        self.domain = domain
        self._client = chromadb.PersistentClient(path=str(persist_dir))
        self._collection = self._client.get_or_create_collection(
            name=domain.value,
            metadata={"hnsw:space": "cosine"},
        )

    def upsert(self, records: List[KBRecord], embeddings: np.ndarray, batch_size: int = 5000):
        """幂等入库：同 ID 覆盖，避免重复累积"""
        if not records:
            return
        for i in range(0, len(records), batch_size):
            batch_r = records[i:i+batch_size]
            batch_e = embeddings[i:i+batch_size]
            self._collection.upsert(
                ids=[r.chunk_id for r in batch_r],
                embeddings=batch_e.tolist(),
                documents=[r.text for r in batch_r],
                metadatas=[r.to_meta() for r in batch_r],
            )

    def archive_before(self, before_date: str) -> int:
        before_count = self._collection.count()
        try:
            self._collection.delete(where={"record_date": {"$lt": before_date}})
        except Exception:
            pass
        return before_count - self._collection.count()

    def query(self, query_text: str, embedder: Embedder,
              n_results: int = 10, where: dict = None) -> dict:
        q_emb = embedder.encode([query_text])
        return self._collection.query(
            query_embeddings=q_emb.tolist(),
            n_results=n_results, where=where,
            include=["documents", "metadatas", "distances"],
        )

    def count(self) -> int:
        return self._collection.count()

    def stats(self) -> dict:
        return {"name": self._collection.name, "count": self._collection.count()}


# ═══════════════════════════════════════════════════
#  采集器
# ═══════════════════════════════════════════════════

class Collectors:
    HEADERS = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
        "Referer": "https://data.eastmoney.com/",
    }

    @staticmethod
    def _get_tushare_pro():
        import tushare as ts
        token = None
        if HERMES_ENV.exists():
            with open(HERMES_ENV, encoding="utf-8") as f:
                for line in f:
                    if "TUSHARE_TOKEN" in line and not line.strip().startswith("#"):
                        token = line.split("=", 1)[1].strip().strip('"').strip("'")
                        token = re.sub(r'[\s"\'\u200b\u200c\u2060]+', '', token)
                        break
        return ts.pro_api(token=token) if token else None

    @staticmethod
    def _retry(fn, max_r=3, empty_ok=True):
        for i in range(max_r + 1):
            try:
                r = fn()
                if r is None:
                    if i < max_r: time.sleep(2); continue
                    return None
                if hasattr(r, '__len__') and len(r) == 0:
                    if empty_ok: return r
                    if i < max_r: time.sleep(2); continue
                return r
            except Exception:
                if i == max_r: return None
                time.sleep(2)
        return None

    # ── kb_sentiment ──────────────────────────

    @staticmethod
    def collect_sentiment_daily() -> List[KBRecord]:
        pro = Collectors._get_tushare_pro()
        if not pro: return []

        d = date.today()
        if d.weekday() == 0: d -= timedelta(days=3)
        elif d.weekday() >= 5: d -= timedelta(days=d.weekday() - 4)
        else: d -= timedelta(days=1)
        td = d.strftime("%Y%m%d")

        def _fetch():
            df = pro.daily(trade_date=td)
            if df is None or df.empty: return []
            df = df[df["ts_code"].str.endswith(("SH", "SZ", "BJ"))]
            records = []
            for _, row in df.iterrows():
                code = row["ts_code"]
                name = PORTFOLIO.get(code, {}).get("name", code)
                text = Chunker.sentiment_daily(
                    code, name, d.strftime("%Y-%m-%d"),
                    float(row["close"]), float(row["pct_chg"]), float(row["amount"]),
                )
                records.append(KBRecord(
                    kb_domain=KBDomain.SENTIMENT, stock_code=code, stock_name=name,
                    record_date=d.strftime("%Y-%m-%d"), source=SourceType.TUSHARE,
                    text=text,
                    metadata={"open": float(row["open"]), "high": float(row["high"]),
                              "low": float(row["low"]), "close": float(row["close"]),
                              "pct_chg": float(row["pct_chg"]), "volume": float(row["vol"]),
                              "amount": float(row["amount"])},
                ))
            return records
        return Collectors._retry(_fetch) or []

    @staticmethod
    def collect_sentiment_lhb() -> List[KBRecord]:
        """龙虎榜采集：AKShare 主源 → 连续失败2天 → 东财 REST 备用"""
        # 主源：AKShare stock_lhb_detail_em
        try:
            records = Collectors._collect_lhb_akshare()
            if records:
                FallbackTracker.api_success("akshare", "stock_lhb_detail_em")
                return records
        except Exception as e:
            pass

        FallbackTracker.api_failed("akshare", "stock_lhb_detail_em")

        # 备用源：东财 REST (仅 AKShare 连续失败2天时激活)
        if FallbackTracker.should_fallback("akshare", "stock_lhb_detail_em"):
            try:
                records = Collectors._collect_lhb_eastmoney_fallback()
                if records:
                    return records
            except Exception:
                pass

        return []

    @staticmethod
    def _collect_lhb_akshare() -> List[KBRecord]:
        """AKShare 龙虎榜详情（合规API）"""
        import akshare as ak
        s = (date.today() - timedelta(days=3)).strftime("%Y-%m-%d")
        e = date.today().strftime("%Y-%m-%d")

        def _fetch():
            df = ak.stock_lhb_detail_em(start_date=s, end_date=e)
            if df is None or df.empty: return []
            records = []
            for _, row in df.iterrows():
                code = str(row.get("代码", ""))
                if not code: continue
                name = str(row.get("名称", ""))
                date_raw = str(row.get("上榜日期", ""))[:10]
                text = Chunker.sentiment_lhb_akshare(row)
                records.append(KBRecord(
                    kb_domain=KBDomain.SENTIMENT,
                    stock_code=f"{code}.SZ" if code.startswith(("0","3")) else f"{code}.SH",
                    stock_name=name, record_date=date_raw,
                    source=SourceType.AKSHARE, text=text,
                    metadata={
                        "lhb_net_amt": float(row.get("净买额", 0) or 0),
                        "lhb_buy_amt": float(row.get("买入额", 0) or 0),
                        "lhb_sell_amt": float(row.get("卖出额", 0) or 0),
                        "change_rate": float(row.get("涨跌幅", 0) or 0),
                        "reason": str(row.get("上榜原因", "")),
                    },
                ))
            return records
        return Collectors._retry(_fetch) or []

    @staticmethod
    def _collect_lhb_eastmoney_fallback() -> List[KBRecord]:
        """东财 REST 龙虎榜（备用仅API失效时激活）"""
        import urllib.request, urllib.parse
        s = (date.today() - timedelta(days=3)).strftime("%Y-%m-%d")
        e = date.today().strftime("%Y-%m-%d")

        def _fetch():
            params = {
                "reportName": "RPT_DAILYBILLBOARD_DETAILSNEW", "columns": "ALL",
                "pageSize": "200", "pageNumber": "1",
                "sortColumns": "TRADE_DATE", "sortTypes": "-1",
                "source": "WEB", "client": "WEB",
                "filter": f"(TRADE_DATE<='{e}')(TRADE_DATE>='{s}')",
            }
            url = "https://datacenter-web.eastmoney.com/api/data/v1/get?" + urllib.parse.urlencode(params)
            req = urllib.request.Request(url, headers=Collectors.HEADERS)
            resp = json.loads(urllib.request.urlopen(req, timeout=30).read())
            data = resp.get("result", {}).get("data", []) if resp.get("success") else []
            records = []
            for row in data:
                try:
                    code = row.get("SECURITY_CODE", "")
                    name = row.get("SECURITY_NAME_ABBR", "")
                    date_raw = str(row.get("TRADE_DATE", ""))[:10]
                    text = Chunker.sentiment_lhb(row)
                    records.append(KBRecord(
                        kb_domain=KBDomain.SENTIMENT,
                        stock_code=f"{code}.SZ" if code.startswith(("0","3")) else f"{code}.SH",
                        stock_name=name, record_date=date_raw,
                        source=SourceType.EASTMONEY,
                        text=text,
                        metadata={"lhb_net_amt": row.get("BILLBOARD_NET_AMT"),
                                  "lhb_buy_amt": row.get("BILLBOARD_BUY_AMT"),
                                  "lhb_sell_amt": row.get("BILLBOARD_SELL_AMT"),
                                  "change_rate": row.get("CHANGE_RATE"),
                                  "explain": row.get("EXPLAIN","")},
                    ))
                except Exception:
                    continue
            return records
        return Collectors._retry(_fetch) or []

    # ── 情绪因子辅助采集器 ──────────────────

    @staticmethod
    def collect_sentiment_fund_flow(trade_date: str = None) -> dict:
        """主力资金净流向 → Tushare moneyflow 全市场汇总
        Returns: {"net_amount": float(亿), "net_ratio": float, "score_0_10": float}
        """
        if trade_date is None:
            trade_date = (date.today() - timedelta(days=1)).strftime("%Y%m%d")
        pro = Collectors._get_tushare_pro()
        if not pro:
            return {"error": "Tushare不可用"}

        try:
            df = pro.moneyflow(trade_date=trade_date)
            if df is None or df.empty:
                return {"error": "无数据"}

            net_amount = float(df["net_mf_amount"].sum())  # 万元
            net_vol = float(df["net_mf_vol"].sum())  # 手

            # 主力净买入占比 = net_mf_vol / (buy_lg_vol + buy_elg_vol + sell_lg_vol + sell_elg_vol)
            total_lg = float(df["buy_lg_vol"].sum()) + float(df["sell_lg_vol"].sum())
            total_elg = float(df["buy_elg_vol"].sum()) + float(df["sell_elg_vol"].sum())
            denom = total_lg + total_elg
            net_ratio = net_vol / denom if denom > 0 else 0.0

            # 归一化 0-10: 主力净额(亿)分段映射
            net_yi = net_amount / 1e4  # 万元 → 亿
            if net_yi > 200:
                score = 10.0
            elif net_yi > 100:
                score = 5.0 + (net_yi - 100) / 20  # 5~10
            elif net_yi > 0:
                score = 5.0 * (net_yi / 100)  # 0~5
            elif net_yi > -50:
                score = 5.0 * (1 + net_yi / 50)  # 0~5 (负→降)
            elif net_yi > -100:
                score = 5.0 * (net_yi + 100) / 50  # 0~5→0
            else:
                score = 0.0

            return {
                "net_amount_yi": round(net_yi, 2),
                "net_ratio": round(net_ratio, 4),
                "score_0_10": round(max(0, min(10, score)), 2),
                "stocks_count": len(df),
                "source": "tushare_moneyflow",
            }
        except Exception as e:
            return {"error": str(e)[:80]}

    @staticmethod
    def collect_sentiment_margin(trade_date: str = None) -> dict:
        """融资融券余额及增速 → Tushare margin
        Returns: {"balance_yi": float, "mom_pct": float, "score_0_10": float}
        """
        if trade_date is None:
            trade_date = (date.today() - timedelta(days=1)).strftime("%Y%m%d")
        pro = Collectors._get_tushare_pro()
        if not pro:
            return {"error": "Tushare不可用"}

        try:
            df = pro.margin(trade_date=trade_date)
            if df is None or df.empty:
                return {"error": "无数据"}

            # SSE + SZSE 融资余额合计
            sse_row = df[df["exchange_id"] == "SSE"]
            szse_row = df[df["exchange_id"] == "SZSE"]
            if sse_row.empty or szse_row.empty:
                return {"error": "沪深数据不全"}

            rzye_today = float(sse_row["rzye"].iloc[0]) + float(szse_row["rzye"].iloc[0])

            # 获取前一交易日融资余额 → 计算环比增速
            prev_date = (datetime.strptime(trade_date, "%Y%m%d") - timedelta(days=1)).strftime("%Y%m%d")
            mom_pct = 0.0
            try:
                df_prev = pro.margin(trade_date=prev_date)
                if df_prev is not None and not df_prev.empty:
                    sse_prev = df_prev[df_prev["exchange_id"] == "SSE"]
                    szse_prev = df_prev[df_prev["exchange_id"] == "SZSE"]
                    if not sse_prev.empty and not szse_prev.empty:
                        rzye_prev = float(sse_prev["rzye"].iloc[0]) + float(szse_prev["rzye"].iloc[0])
                        if rzye_prev > 0:
                            mom_pct = (rzye_today - rzye_prev) / rzye_prev * 100
            except Exception:
                pass  # 无法获取前日数据则增速为0

            # 归一化 0-10: 融资增速 MoM% 分段映射
            if mom_pct > 2.0:
                score = 10.0
            elif mom_pct > 1.0:
                score = 5.0 + (mom_pct - 1.0) * 5  # 5~10
            elif mom_pct > 0:
                score = 5.0 * mom_pct  # 0~5
            elif mom_pct > -1.0:
                score = 5.0 * (1 + mom_pct)  # 5→0
            elif mom_pct > -2.0:
                score = 5.0 * (2 + mom_pct)  # 5→0 (更下限)
            else:
                score = 0.0

            balance_yi = rzye_today / 1e8  # 元→亿

            return {
                "balance_yi": round(balance_yi, 0),
                "mom_pct": round(mom_pct, 2),
                "score_0_10": round(max(0, min(10, score)), 2),
                "source": "tushare_margin",
            }
        except Exception as e:
            return {"error": str(e)[:80]}

    @staticmethod
    def collect_sentiment_north_flow(trade_date: str = None) -> dict:
        """北向资金净流向 → Tushare moneyflow_hsgt
        Returns: {"net_yi": float, "score_0_10": float}
        """
        if trade_date is None:
            trade_date = (date.today() - timedelta(days=1)).strftime("%Y%m%d")
        pro = Collectors._get_tushare_pro()
        if not pro:
            return {"error": "Tushare不可用"}

        try:
            df = pro.moneyflow_hsgt(trade_date=trade_date)
            if df is None or df.empty:
                return {"error": "无数据"}

            north_money = float(df["north_money"].iloc[0])  # 万元

            # 归一化 0-10: 北向净额(亿)分段映射 (北向通常规模 < 主力)
            net_yi = north_money / 1e4  # 万元→亿
            if net_yi > 100:
                score = 10.0
            elif net_yi > 50:
                score = 5.0 + (net_yi - 50) / 10  # 5~10
            elif net_yi > 0:
                score = 5.0 * (net_yi / 50)  # 0~5
            elif net_yi > -30:
                score = 5.0 * (1 + net_yi / 30)  # 5→0
            elif net_yi > -50:
                score = 5.0 * (net_yi + 50) / 20  # 0→5→0
            else:
                score = 0.0

            return {
                "net_yi": round(net_yi, 2),
                "score_0_10": round(max(0, min(10, score)), 2),
                "source": "tushare_moneyflow_hsgt",
            }
        except Exception as e:
            return {"error": str(e)[:80]}

    # ── kb_risk ──────────────────────────────

    @staticmethod
    def collect_risk_shareholders() -> List[KBRecord]:
        pro = Collectors._get_tushare_pro()
        if not pro: return []
        records = []
        for code in PORTFOLIO:
            def _fetch(c=code):
                df = pro.top10_floatholders(ts_code=c)
                if df is None or df.empty: return []
                result = []
                name = PORTFOLIO[c]["name"]
                for _, row in df.iterrows():
                    change = row.get("hold_change", 0)
                    if change == 0: continue
                    text = Chunker.risk_shareholder(c, row)
                    result.append(KBRecord(
                        kb_domain=KBDomain.RISK, stock_code=c, stock_name=name,
                        record_date=str(row.get("end_date",""))[:10],
                        source=SourceType.TUSHARE, text=text,
                        metadata={"holder_name": row.get("holder_name",""),
                                  "hold_amount": float(row.get("hold_amount",0)),
                                  "hold_change": float(change),
                                  "hold_ratio": float(row.get("hold_ratio",0))},
                    ))
                return result
            r = Collectors._retry(_fetch)
            if r: records.extend(r)
            time.sleep(0.15)
        return records

    # ── kb_fundamental ───────────────────────

    @staticmethod
    def collect_fundamental_financials() -> List[KBRecord]:
        pro = Collectors._get_tushare_pro()
        if not pro: return []
        records = []
        for code in PORTFOLIO:
            def _fetch(c=code):
                df = pro.fina_indicator(
                    ts_code=c,
                    fields="ts_code,end_date,eps,roe,roa,grossprofit_margin,"
                           "netprofit_margin,debt_to_assets,current_ratio,or_yoy,profit_dedt")
                if df is None or df.empty: return []
                name = PORTFOLIO[c]["name"]
                result = []
                for _, row in df.iterrows():
                    text = Chunker.fundamental_financial(c, name, row)
                    result.append(KBRecord(
                        kb_domain=KBDomain.FUNDAMENTAL, stock_code=c, stock_name=name,
                        record_date=str(row.get("end_date",""))[:10],
                        source=SourceType.TUSHARE, text=text,
                        metadata={"eps": float(row.get("eps", 0) or 0),
                                  "roe": float(row.get("roe", 0) or 0),
                                  "grossprofit_margin": float(row.get("grossprofit_margin", 0) or 0),
                                  "debt_to_assets": float(row.get("debt_to_assets", 0) or 0)},
                    ))
                return result
            r = Collectors._retry(_fetch)
            if r: records.extend(r)
            time.sleep(0.15)
        return records

    @staticmethod
    def collect_fundamental_research() -> List[KBRecord]:
        """研报采集：AKShare 主源 → 连续失败2天 → 东财 REST 备用"""
        # 主源：AKShare stock_research_report_em
        try:
            records = Collectors._collect_research_akshare()
            if records:
                FallbackTracker.api_success("akshare", "stock_research_report_em")
                return records
        except Exception:
            pass

        FallbackTracker.api_failed("akshare", "stock_research_report_em")

        # 备用源：东财 REST (仅 AKShare 连续失败2天时激活)
        if FallbackTracker.should_fallback("akshare", "stock_research_report_em"):
            try:
                records = Collectors._collect_research_eastmoney_fallback()
                if records:
                    return records
            except Exception:
                pass

        return []

    @staticmethod
    def _collect_research_akshare() -> List[KBRecord]:
        """AKShare 研报（合规API）"""
        import akshare as ak
        records = []
        for code_full in PORTFOLIO:
            short = code_full.split(".")[0]
            def _fetch(c=short):
                df = ak.stock_research_report_em(symbol=c)
                if df is None or df.empty: return []
                return df
            reports = Collectors._retry(_fetch)
            if reports is None or (hasattr(reports, 'empty') and reports.empty):
                continue
            name = PORTFOLIO[code_full]["name"]
            for _, r in reports.head(20).iterrows():
                text = Chunker.fundamental_research_akshare(r)
                records.append(KBRecord(
                    kb_domain=KBDomain.FUNDAMENTAL, stock_code=code_full, stock_name=name,
                    record_date=str(r.get("日期", ""))[:10], source=SourceType.AKSHARE,
                    text=text,
                    metadata={"org_name": str(r.get("机构", "")),
                              "rating": str(r.get("东财评级", "")),
                              "eps_forecast": float(r.get("2026-盈利预测-收益", 0) or 0),
                              "title": str(r.get("报告名称", ""))},
                ))
        return records

    @staticmethod
    def _collect_research_eastmoney_fallback() -> List[KBRecord]:
        """东财 REST 研报（备用仅API失效时激活）"""
        import urllib.request, urllib.parse
        records = []
        for code_full in PORTFOLIO:
            short = code_full.split(".")[0]
            def _fetch(c=short):
                url = "https://reportapi.eastmoney.com/report/list"
                params = {
                    "industryCode": "*", "industry": "*", "rating": "*", "ratingChange": "*",
                    "beginTime": "2020-01-01", "endTime": f"{date.today().year+1}-01-01",
                    "pageSize": "20", "pageNo": "1", "qType": "0", "orgCode": "",
                    "code": c, "rcode": "",
                }
                req = urllib.request.Request(
                    url + "?" + urllib.parse.urlencode(params),
                    headers={**Collectors.HEADERS, "Referer": "https://data.eastmoney.com/report/"})
                resp = json.loads(urllib.request.urlopen(req, timeout=30).read())
                return resp.get("data", [])
            reports = Collectors._retry(_fetch)
            if not reports: continue
            name = PORTFOLIO[code_full]["name"]
            for r in reports[:20]:
                text = Chunker.fundamental_research(r)
                records.append(KBRecord(
                    kb_domain=KBDomain.FUNDAMENTAL, stock_code=code_full, stock_name=name,
                    record_date=r.get("publishDate","")[:10], source=SourceType.EASTMONEY,
                    text=text,
                    metadata={"org_name": r.get("orgName",""), "rating": r.get("rating",""),
                              "target_price": r.get("targetPrice",""), "title": r.get("title","")},
                ))
        return records

    # ── kb_macro ─────────────────────────────

    @staticmethod
    def collect_macro_pmi() -> List[KBRecord]:
        try:
            import akshare as ak
            df = ak.macro_china_pmi_yearly()
            if df is None or df.empty: return []
            df_mfg = df[df["商品"] == "中国官方制造业PMI"].tail(12)
            records = []
            for _, row in df_mfg.iterrows():
                date_str = str(row.get("日期",""))[:10]
                val = row.get("今值", 0)
                if pd.notna(val) and val > 0:
                    text = Chunker.macro_indicator("制造业PMI", date_str, float(val))
                    records.append(KBRecord(
                        kb_domain=KBDomain.MACRO, stock_code="", stock_name="",
                        record_date=date_str, source=SourceType.AKSHARE, text=text,
                        metadata={"indicator": "PMI", "value": float(val)},
                    ))
            return records
        except Exception: return []

    @staticmethod
    def collect_macro_social_financing() -> List[KBRecord]:
        try:
            import akshare as ak
            df = ak.macro_china_shrzgm()
            if df is None or df.empty: return []
            records = []
            for _, row in df.tail(12).iterrows():
                date_str = str(row.get("月份",""))[:10]
                val = row.get("社会融资规模增量", 0)
                if val:
                    text = Chunker.macro_indicator("社融增量", date_str, float(val), "亿元")
                    records.append(KBRecord(
                        kb_domain=KBDomain.MACRO, stock_code="", stock_name="",
                        record_date=date_str, source=SourceType.AKSHARE, text=text,
                        metadata={"indicator": "social_financing", "value": float(val)},
                    ))
            return records
        except Exception: return []

    @staticmethod
    def collect_macro_interest() -> List[KBRecord]:
        try:
            import akshare as ak
            df = ak.macro_china_lpr()
            if df is None or df.empty: return []
            records = []
            for _, row in df.tail(24).iterrows():
                date_str = str(row.get("TRADE_DATE",""))[:10]
                lpr_1y = row.get("LPR1Y", 0)
                if pd.notna(lpr_1y) and lpr_1y > 0:
                    text = Chunker.macro_indicator("1年期LPR", date_str, float(lpr_1y), "%")
                    records.append(KBRecord(
                        kb_domain=KBDomain.MACRO, stock_code="", stock_name="",
                        record_date=date_str, source=SourceType.AKSHARE, text=text,
                        metadata={"indicator": "LPR_1Y", "value": float(lpr_1y)},
                    ))
            return records
        except Exception: return []


# ═══════════════════════════════════════════════════
#  KB 引擎总管
# ═══════════════════════════════════════════════════

class KBEngine:
    def __init__(self):
        self.embedder = Embedder()
        self.scorer = QualityScorer()
        self.collections: Dict[KBDomain, KBCollection] = {
            d: KBCollection(d) for d in KBDomain
        }

    def _collectors_map(self):
        return {
            KBDomain.SENTIMENT: [
                ("全市场日线", Collectors.collect_sentiment_daily),
                ("龙虎榜", Collectors.collect_sentiment_lhb),
            ],
            KBDomain.RISK: [
                ("股东变动", Collectors.collect_risk_shareholders),
            ],
            KBDomain.FUNDAMENTAL: [
                ("财务指标", Collectors.collect_fundamental_financials),
                ("研报", Collectors.collect_fundamental_research),
            ],
            KBDomain.MACRO: [
                ("PMI", Collectors.collect_macro_pmi),
                ("社融", Collectors.collect_macro_social_financing),
                ("利率", Collectors.collect_macro_interest),
            ],
        }

    def collect(self, domain: KBDomain = None) -> List[KBRecord]:
        domains = [domain] if domain else list(KBDomain)
        all_records = []
        for d in domains:
            for name, fn in self._collectors_map().get(d, []):
                records = Collectors._retry(fn)
                if records:
                    all_records.extend(records)
                    print(f"  [{d.value}] {name}: {len(records)} 条")
                else:
                    print(f"  [{d.value}] {name}: 0 条 (跳过)")
                time.sleep(0.3)
        return all_records

    def filter_quality(self, records: List[KBRecord]) -> List[KBRecord]:
        passed = []
        rejected = 0
        for r in records:
            ok, _ = self.scorer.gate(r)
            if ok: passed.append(r)
            else: rejected += 1
        print(f"  质量门: {len(passed)}/{len(records)} 通过 (拒绝 {rejected}, 门禁≥0.70)")
        return passed

    def index(self, records: List[KBRecord]):
        if not records:
            print("  无数据需入库")
            return
        # 同批去重（按 chunk_id，保留首次出现）
        seen = set()
        deduped = []
        for r in records:
            if r.chunk_id not in seen:
                seen.add(r.chunk_id)
                deduped.append(r)
        if len(deduped) < len(records):
            print(f"  去重: {len(records)} → {len(deduped)} 条")

        # 增量去重：Hash 比对，跳过已入库内容
        hash_file = KB_DATA_DIR / "_content_hashes.json"
        known_hashes = set()
        if hash_file.exists():
            known_hashes = set(json.loads(hash_file.read_text(encoding="utf-8")))
        
        new_records = []
        new_hashes = set()
        for r in deduped:
            h = hashlib.md5(r.text.encode()).hexdigest()
            if h not in known_hashes and h not in new_hashes:
                new_hashes.add(h)
                new_records.append(r)
        
        if len(new_records) < len(deduped):
            skipped = len(deduped) - len(new_records)
            print(f"  增量过滤: 跳过 {skipped} 条已入库 (Hash 命中)")
        
        # 更新 Hash 库
        known_hashes.update(new_hashes)
        hash_file.write_text(json.dumps(list(known_hashes), ensure_ascii=False),
                           encoding="utf-8")

        if not new_records:
            print("  无新数据需向量化")
            return

        from collections import defaultdict
        by_domain = defaultdict(list)
        for r in new_records:
            by_domain[r.kb_domain].append(r)
        for domain, recs in by_domain.items():
            texts = [r.text for r in recs]
            embeddings = self.embedder.encode(texts)
            self.collections[domain].upsert(recs, embeddings)
            print(f"  [{domain.value}] 入库 {len(recs)} 条 (upsert)")

    def query(self, domain: KBDomain, query_text: str,
              stock_code: str = None, n: int = 10) -> dict:
        where = {"stock_code": stock_code} if stock_code else None
        return self.collections[domain].query(query_text, self.embedder, n, where)

    def stats(self) -> dict:
        return {d.value: self.collections[d].stats() for d in KBDomain}

    def reset(self, domain: KBDomain = None):
        import chromadb
        client = chromadb.PersistentClient(path=str(KB_DATA_DIR))
        domains = [domain] if domain else list(KBDomain)
        for d in domains:
            try: client.delete_collection(d.value)
            except Exception: pass
        self.collections = {d: KBCollection(d) for d in KBDomain}
        print(f"  已重置: {', '.join(d.value for d in domains)}")


# ═══════════════════════════════════════════════════
#  CLI
# ═══════════════════════════════════════════════════

if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Hermes 金融领域知识库引擎")
    ap.add_argument("action", choices=["collect", "index", "query", "stats", "pipeline", "reset", "cleanup"])
    ap.add_argument("--kb", default="all")
    ap.add_argument("--stock", default="")
    ap.add_argument("--query", default="")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--reset", action="store_true", help="入库前清空集合")
    ap.add_argument("--retention", type=int, default=90, help="ChromaDB 保留天数 (默认90)")
    args = ap.parse_args()

    _KB_MAP = {
        "sentiment": KBDomain.SENTIMENT, "risk": KBDomain.RISK,
        "fundamental": KBDomain.FUNDAMENTAL, "macro": KBDomain.MACRO,
        "kb_sentiment": KBDomain.SENTIMENT, "kb_risk": KBDomain.RISK,
        "kb_fundamental": KBDomain.FUNDAMENTAL, "kb_macro": KBDomain.MACRO,
    }

    engine = KBEngine()

    if args.action == "stats":
        print(json.dumps(engine.stats(), ensure_ascii=False, indent=2))

    elif args.action == "collect":
        domain = _KB_MAP.get(args.kb)
        records = engine.collect(domain)
        print(f"\n总采集: {len(records)} 条")
        if records:
            print(f"  样例: {records[0].text[:80]}...")
            print(f"  质量分: {QualityScorer.score(records[0]):.3f}")

    elif args.action == "pipeline":
        print("=" * 50)
        print("KB Pipeline: 采集 → 清洗 → 质量门 → 嵌入 → 索引")
        print("=" * 50)
        domains = [_KB_MAP[args.kb]] if args.kb != "all" else list(KBDomain)
        if args.reset:
            engine.reset(domains[0] if len(domains) == 1 else None)
        for d in domains:
            print(f"\n📂 {d.value}")
            records = engine.collect(d)
            if args.dry_run:
                records = engine.filter_quality(records)
                print(f"  [dry-run] 将通过 {len(records)} 条 (不入库)")
                continue
            records = engine.filter_quality(records)
            engine.index(records)
        print("\n" + "=" * 50)
        print("✅ Pipeline 完成")
        for k, v in engine.stats().items():
            print(f"  {k}: {v['count']} 条")

    elif args.action == "reset":
        domain = _KB_MAP.get(args.kb)
        engine.reset(domain)

    elif args.action == "cleanup":
        cutoff = (date.today() - timedelta(days=args.retention)).strftime("%Y-%m-%d")
        domains = [_KB_MAP[args.kb]] if args.kb != "all" else list(KBDomain)
        total = 0
        for d in domains:
            n = engine.collections[d].archive_before(cutoff)
            total += n
            print(f"  [{d.value}] 清理 {n} 条 (保留 {args.retention} 天)")
        print(f"  共清理 {total} 条")

    elif args.action == "query":
        domain = _KB_MAP.get(args.kb, KBDomain.SENTIMENT)
        result = engine.query(domain, args.query, stock_code=args.stock or None)
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
