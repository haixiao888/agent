#!/usr/bin/env python3
"""交易日判断——Tushare 官方日历，含突发休市。缓存到本地。"""
import json, os, sys
from datetime import date, datetime
from pathlib import Path

CACHE_FILE = Path(__file__).parent / 'data' / 'trading_calendar.json'

def _read_token():
    token = os.getenv('TUSHARE_TOKEN', '')
    if token:
        return token
    env_file = Path(__file__).parent / '.env'
    if env_file.exists():
        for line in env_file.read_text(encoding='utf-8').splitlines():
            line = line.strip()
            if line.startswith('TUSHARE_TOKEN='):
                return line.split('=', 1)[1].strip().strip('"').strip("'")
    return ''

def _load_calendar():
    """从 Tushare 拉全年交易日历，缓存到本地"""
    import tushare as ts
    token = _read_token()
    if not token:
        raise RuntimeError('TUSHARE_TOKEN not found')
    
    ts.set_token(token)
    pro = ts.pro_api()
    year = date.today().year
    df = pro.trade_cal(exchange='SSE', start_date=f'{year}0101', end_date=f'{year}1231')
    trading_days = set()
    for _, row in df.iterrows():
        if row['is_open'] == 1:
            trading_days.add(row['cal_date'])
    
    calendar = {
        'year': year,
        'updated': date.today().isoformat(),
        'trading_days': sorted(trading_days)
    }
    CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(CACHE_FILE, 'w', encoding='utf-8') as f:
        json.dump(calendar, f)
    return calendar

def _get_calendar():
    """获取日历，缓存优先。Tushare挂掉时降级使用过期缓存"""
    if CACHE_FILE.exists():
        try:
            with open(CACHE_FILE, encoding='utf-8') as f:
                cal = json.load(f)
            if cal.get('year') == date.today().year and cal.get('updated') == date.today().isoformat():
                return cal
            # 缓存过期但同一年 → 尝试刷新
        except:
            pass
    
    try:
        return _load_calendar()
    except Exception:
        # Tushare挂了 → 降级使用过期缓存
        if CACHE_FILE.exists():
            try:
                with open(CACHE_FILE, encoding='utf-8') as f:
                    cal = json.load(f)
                if cal.get('year') == date.today().year:
                    return cal  # 返回过期缓存，可能漏掉突发休市
            except:
                pass
        raise RuntimeError('交易日历不可用：Tushare离线且无缓存')

def is_trading_day(d: date = None) -> bool:
    """判断是否为A股交易日（含突发休市）"""
    if d is None:
        d = date.today()
    cal = _get_calendar()
    return d.strftime('%Y%m%d') in set(cal.get('trading_days', []))

def is_trading_now() -> bool:
    """判断当前时刻是否在交易时段（盘中）"""
    if not is_trading_day():
        return False
    now = datetime.now()
    h, m = now.hour, now.minute
    am = (h == 9 and m >= 30) or h == 10 or (h == 11 and m <= 30)
    pm = h >= 13 and h < 15
    return am or pm

def is_market_day() -> bool:
    """判断今天是否交易日（全天）"""
    return is_trading_day()

if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--check-now':
        sys.exit(0 if is_trading_now() else 1)
    elif len(sys.argv) > 1 and sys.argv[1] == '--check-day':
        sys.exit(0 if is_trading_day() else 1)
    
    today = date.today()
    print(f'今日 {today}: {"交易日" if is_trading_day() else "休市"}')
    print(f'盘中: {"是" if is_trading_now() else "否"}')
    
    from datetime import timedelta
    print('\n未来7天:')
    for i in range(7):
        d = today + timedelta(days=i)
        w = ['一','二','三','四','五','六','日'][d.weekday()]
        status = '交易' if is_trading_day(d) else '休市'
        print(f'  {d} 周{w} {status}')
