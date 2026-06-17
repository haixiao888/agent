#!/usr/bin/env python3
"""更新收盘价缓存——从Tushare拉取最近交易日的收盘价，供盘前模拟盘使用"""
import json, os, sys
from pathlib import Path
from datetime import date, timedelta

CACHE_FILE = Path(r"D:\agent\data\close_cache.json")
CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)

def get_tushare_token():
    token = os.getenv('TUSHARE_TOKEN', '')
    if token:
        return token
    env_f = Path(r'D:\agent\.env')
    if env_f.exists():
        for line in env_f.read_text(encoding='utf-8').splitlines():
            if line.startswith('TUSHARE_TOKEN='):
                return line.split('=', 1)[1].strip().strip('"').strip("'")
    return ''

def update_cache():
    import tushare as ts
    token = get_tushare_token()
    if not token:
        print("ERROR: TUSHARE_TOKEN not found")
        sys.exit(1)
    
    ts.set_token(token)
    pro = ts.pro_api()
    
    # 取最近3个交易日的日线数据
    today = date.today()
    start = (today - timedelta(days=10)).strftime('%Y%m%d')
    end = today.strftime('%Y%m%d')
    
    df = pro.daily(trade_date=end, limit=5000)
    if df is None or df.empty:
        # 如果今天还没数据，取上一个交易日
        yesterday = today - timedelta(days=1)
        end = yesterday.strftime('%Y%m%d')
        df = pro.daily(trade_date=end, limit=5000)
    
    if df is None or df.empty:
        print("ERROR: No daily data from Tushare")
        sys.exit(1)
    
    cache = {}
    for _, row in df.iterrows():
        code = row['ts_code']
        cache[code] = {
            'close': float(row['close']),
            'date': row['trade_date'],
            'name': '',  # name lookup is expensive, skip
        }
    
    CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=2))
    print(f"OK: {len(cache)} stocks cached (date: {end})")

if __name__ == '__main__':
    update_cache()
