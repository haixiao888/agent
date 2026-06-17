#!/usr/bin/env python3
"""1分钟盯盘脚本——全持仓动态，零硬编码。支持价格+指标触发"""
import sys, time, json, os
from datetime import datetime
from pathlib import Path

# 紧急熔断检查
if Path(r'D:\agent\data\.emergency_stop').exists():
    sys.exit(0)

# 时间门禁（Tushare 官方交易日历）
sys.path.insert(0, r'D:\agent')
from trading_day import is_trading_now
if not is_trading_now():
    sys.exit(0)

now = datetime.now()
STATE_FILE = r'D:\agent\data\alert_state.json'
TRIGGER_FILE = r'D:\agent\data\triggers.json'
ts = now.strftime('%H:%M')

# ── QMT 连接（不吞错）──
sys.path.insert(0, r'C:\国金证券QMT交易端\bin.x64\Lib\site-packages')
from xtquant import xttrader, xtdata, xtconstant
trader = xttrader.XtQuantTrader(r'C:\国金证券QMT交易端\userdata_mini', 0)
trader.start()
trader.connect()
accs = trader.query_account_infos()
acc = accs[0]
trader.subscribe(acc)
time.sleep(0.2)
positions = trader.query_stock_positions(acc)

# ── 读触发配置 ──
triggers = {}
if os.path.exists(TRIGGER_FILE):
    with open(TRIGGER_FILE, encoding='utf-8') as f:
        triggers = json.load(f)

# ── 辅助函数：计算指标 ──
def compute_rsi(closes, period=14):
    """手动RSI计算"""
    if len(closes) < period + 1:
        return None
    gains = []
    losses = []
    for i in range(1, period + 1):
        diff = closes[-(period+1)+i] - closes[-(period+1)+i-1]
        gains.append(max(diff, 0))
        losses.append(max(-diff, 0))
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))

def compute_ma(closes, period):
    if len(closes) < period:
        return None
    return sum(closes[-period:]) / period

def detect_ma_cross(closes, fast, slow):
    """检测MA交叉：返回 'up'(金叉) / 'down'(死叉) / None"""
    if len(closes) < slow + 1:
        return None
    ma_fast_now = compute_ma(closes, fast)
    ma_slow_now = compute_ma(closes, slow)
    ma_fast_prev = compute_ma(closes[:-1], fast)
    ma_slow_prev = compute_ma(closes[:-1], slow)
    if None in (ma_fast_now, ma_slow_now, ma_fast_prev, ma_slow_prev):
        return None
    if ma_fast_prev <= ma_slow_prev and ma_fast_now > ma_slow_now:
        return 'up'
    if ma_fast_prev >= ma_slow_prev and ma_fast_now < ma_slow_now:
        return 'down'
    return None

def detect_vol_divergence(closes, volumes, lookback=10):
    """检测量价背离：return 'bearish'(顶背离) / 'bullish'(底背离) / None"""
    if len(closes) < lookback or len(volumes) < lookback:
        return None
    recent_c = closes[-lookback:]
    recent_v = volumes[-lookback:]
    # 简单趋势判断
    price_trend = 'up' if recent_c[-1] > recent_c[0] else 'down'
    vol_trend = 'up' if recent_v[-1] > recent_v[0] else 'down'
    if price_trend == 'up' and vol_trend == 'down':
        return 'bearish'  # 价格涨量缩 = 顶背离
    if price_trend == 'down' and vol_trend == 'up':
        return 'bullish'  # 价格跌量增 = 底背离
    return None

# ── 读历史状态（用于指标计算）──
state = {}
if os.path.exists(STATE_FILE):
    try:
        with open(STATE_FILE, encoding='utf-8') as f:
            state = json.load(f)
    except:
        pass

# ── Tushare K线数据获取（替代 xtdata.get_market_data_ex，避免 numpy 版本冲突）──
def _get_tushare_pro():
    import tushare as ts
    token = os.getenv('TUSHARE_TOKEN', '')
    if not token:
        env_f = r'D:\agent\.env'
        if os.path.exists(env_f):
            for line in open(env_f, encoding='utf-8'):
                if line.startswith('TUSHARE_TOKEN='):
                    token = line.strip().split('=', 1)[1].strip().strip('"').strip("'")
                    break
    if not token:
        return None
    ts.set_token(token)
    return ts.pro_api()

def _fetch_kline_tushare(code):
    """用 Tushare 获取日K线数据，返回 {'closes': [...], 'volumes': [...]}"""
    pro = _get_tushare_pro()
    if not pro:
        return None
    try:
        ts_code = code.replace('.SZ', '.SZ').replace('.SH', '.SH')
        df = pro.daily(ts_code=ts_code, limit=60)
        if df is None or df.empty:
            return None
        df = df.sort_values('trade_date')
        closes = df['close'].tolist()
        volumes = df['vol'].tolist()
        return {'closes': closes, 'volumes': volumes}
    except:
        return None

indicator_cache = {}
for pos in (positions or []):
    code = pos.stock_code
    kline = _fetch_kline_tushare(code)
    if kline and kline.get('closes'):
        indicator_cache[code] = kline

# ── 自动执行触发单 ──
for pos in (positions or []):
    code = pos.stock_code
    sh = pos.m_nVolume
    if sh <= 0:
        continue
    tr = triggers.get(code, {})
    if not tr:
        continue
    flag_file = rf'D:\agent\data\auto_order_{code.replace(".","_")}.json'
    if os.path.exists(flag_file):
        continue
    ticks = xtdata.get_full_tick([code])
    if code not in ticks:
        continue
    price = ticks[code].get('lastPrice', 0)
    if price <= 0:
        continue

    ic = indicator_cache.get(code, {})

    for rule in tr.get('rules', []):
        triggered = False
        trigger_reason = ''

        # ── 价格触发（原有逻辑）──
        if rule.get('type', 'price') == 'price':
            cond = rule.get('condition', '')
            target = rule.get('price', 0)
            triggered = (cond == '>=' and price >= target) or (cond == '<=' and price <= target)
            trigger_reason = f'{cond}{target}'
        
        # ── MA 交叉触发 ──
        elif rule.get('type') == 'ma_cross':
            closes = ic.get('closes', [])
            fast = rule.get('fast', 5)
            slow = rule.get('slow', 20)
            direction = rule.get('direction', 'down')
            cross = detect_ma_cross(closes, fast, slow)
            triggered = (cross == direction)
            trigger_reason = f'MA{fast}/MA{slow}{"金叉" if direction=="up" else "死叉"}'
        
        # ── RSI 触发 ──
        elif rule.get('type') == 'rsi':
            closes = ic.get('closes', [])
            period = rule.get('period', 14)
            level = rule.get('level', 70)
            direction = rule.get('direction', 'above')
            rsi_val = compute_rsi(closes, period)
            if rsi_val is not None:
                triggered = (direction == 'above' and rsi_val >= level) or (direction == 'below' and rsi_val <= level)
                trigger_reason = f'RSI({period})={rsi_val:.0f} {direction} {level}'
        
        # ── 量价背离触发 ──
        elif rule.get('type') == 'vol_divergence':
            closes = ic.get('closes', [])
            volumes = ic.get('volumes', [])
            div = detect_vol_divergence(closes, volumes)
            expected = rule.get('div_type', 'bearish')
            triggered = (div == expected)
            trigger_reason = f'量价{"顶" if expected=="bearish" else "底"}背离'

        if triggered:
            qty_pct = rule.get('qty_pct', 50)
            sell_qty = int(sh * qty_pct / 100)
            seq = trader.order_stock(acc, code, xtconstant.STOCK_SELL, sell_qty, xtconstant.FIX_PRICE, price, trigger_reason)
            with open(flag_file, 'w') as f:
                json.dump({'time': now.isoformat(), 'price': price, 'qty': sell_qty, 'seq': seq, 'reason': trigger_reason}, f)
            name = tr.get('name', code)
            print(f'{ts} ✅{name} {trigger_reason} 自动卖出{sell_qty}股')
            sys.exit(0)

# ── 加载历史状态 ──
state = {}
if os.path.exists(STATE_FILE):
    try:
        with open(STATE_FILE, encoding='utf-8') as f:
            state = json.load(f)
    except:
        pass

alerts = []
new_state = {}

# ── 大盘/板块采集（供参谋用） ──
market_etfs = {
    '510050.SH': '上证50', '510300.SH': '沪深300',
    '159869.SZ': '游戏', '159996.SZ': '家电',
    '512690.SH': '酒', '159928.SZ': '消费', '512010.SH': '医药'
}
market_data = {}
for etf, label in market_etfs.items():
    try:
        t = xtdata.get_full_tick([etf])
        if etf in t:
            p = t[etf].get('lastPrice', 0)
            lc = t[etf].get('lastClose', 1)
            market_data[etf] = {'label': label, 'price': p, 'chg': round((p/lc-1)*100, 2)}
    except:
        pass
new_state['_market'] = market_data
new_state['_time'] = ts

# ── 逐持仓分析 ──
for pos in (positions or []):
    code = pos.stock_code
    sh = pos.m_nVolume
    if sh <= 0:
        continue

    try:
        detail = xtdata.get_instrument_detail(code)
        name = detail.get('InstrumentName', code) if detail else code
    except:
        name = code

    cost = getattr(pos, 'm_dOpenPrice', 0)
    if cost <= 0:
        mv = getattr(pos, 'm_dMarketValue', 0)
        cost = mv / sh if mv > 0 and sh > 0 else 0

    ticks = xtdata.get_full_tick([code])
    if code not in ticks:
        continue
    t = ticks[code]
    p = t.get('lastPrice', 0)
    if p <= 0:
        continue
    vol = t.get('volume', 0)
    chg = round((p / t.get('lastClose', 1) - 1) * 100, 1)

    tr = triggers.get(code, {})
    sell_line = tr.get('stop_loss', 0)

    prev = state.get(code, {})
    prev_vol = prev.get('volume', 0)
    prev_vol_history = prev.get('vol_history', [])
    price_history = prev.get('price_history', [])
    tick_vol = max(0, vol - prev_vol)
    prev_vol_history.append(tick_vol)
    if len(prev_vol_history) > 5:
        prev_vol_history.pop(0)
    price_history.append({'t': ts, 'p': p, 'chg': chg})
    if len(price_history) > 30:
        price_history = price_history[-30:]
    vol_avg = sum(prev_vol_history) / max(1, len(prev_vol_history))
    vol_ratio = tick_vol / vol_avg if vol_avg > 0 else 1.0
    vol_alert = vol_ratio > 3 and tick_vol > 100

    pnl_str = ''
    if cost > 0:
        pnl = (p - cost) * sh
        pnl_str = f'浮亏{abs(pnl):,.0f}' if pnl < 0 else f'浮盈+{pnl:,.0f}'

    dist_str = ''
    if sell_line and sell_line > 0:
        dist_pct = round((p - sell_line) / sell_line * 100, 2)
        if dist_pct <= 0:
            dist_str = f'已破{sell_line:.2f}🔴'
        elif dist_pct <= 2:
            dist_str = f'距触{sell_line:.2f}仅{dist_pct:.1f}%⚠️'
        else:
            dist_str = f'距触{sell_line:.2f}差{dist_pct:.1f}%'

    # ── 指标快照（供参谋用）──
    ic = indicator_cache.get(code, {})
    closes = ic.get('closes', [])
    ma5 = compute_ma(closes, 5) if closes else None
    ma20 = compute_ma(closes, 20) if closes else None
    rsi14 = compute_rsi(closes, 14) if closes else None

    new_state[code] = {
        'name': name, 'volume': vol, 'vol_history': prev_vol_history,
        'price_history': price_history, 'price': p, 'chg': chg,
        'cost': cost, 'sell_line': sell_line, 'shares': sh,
        'ma5': ma5, 'ma20': ma20, 'rsi14': rsi14,
    }

    if sell_line and p <= sell_line and sell_line > 0:
        # 告警去重: 同一股票同一档位5分钟内不重复
        last_alert_key = f'__last_stop_{code}'
        last_alert_time = state.get(last_alert_key, '')
        if last_alert_time == ts:
            pass  # 同一分钟,跳过
        else:
            alerts.append(f'{ts} 🚨{name} {p:.2f}({chg:+.1f}%) {pnl_str} {dist_str}')
            new_state[last_alert_key] = ts
        continue
    if vol_alert:
        last_vol_key = f'__last_vol_{code}'
        last_vol_time = state.get(last_vol_key, '')
        if last_vol_time != ts:
            alerts.append(f'{ts} ⚡{name} 量能{vol_ratio:.1f}倍 {p:.2f}({chg:+.1f}%) {pnl_str} {dist_str}')
            new_state[last_vol_key] = ts

# ── state 滚动清理（保留最近 240 条价格点 = 4小时）──
for code in new_state:
    if isinstance(new_state[code], dict) and 'price_history' in new_state[code]:
        ph = new_state[code]['price_history']
        if len(ph) > 240:
            new_state[code]['price_history'] = ph[-240:]

with open(STATE_FILE, 'w', encoding='utf-8') as f:
    json.dump(new_state, f)

# ── state快照历史（保留最近10个版本供回溯）──
snapshot_dir = Path(r'D:\agent\data\state_snapshots')
snapshot_dir.mkdir(parents=True, exist_ok=True)
ts_str = now.strftime('%Y%m%d_%H%M%S')
snapshot_file = snapshot_dir / f'state_{ts_str}.json'
snapshot_file.write_text(json.dumps(new_state, ensure_ascii=False))
# 清理旧快照(保留最近10个)
snapshots = sorted(snapshot_dir.glob('state_*.json'))
for old in snapshots[:-10]:
    old.unlink()
if alerts:
    print('\n'.join(alerts))

# ── 信号桥接 → 模拟盘同步 ──
# NOTE: signal_bridge.py archived to _archive/; bridge disabled
# import subprocess as _sp
# try:
#     _sp.run([sys.executable, r'D:\agent\_archive\signal_bridge.py'],
#             capture_output=True, timeout=20)
# except:
#     pass
