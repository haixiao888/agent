#!/usr/bin/env python3
"""动态读取QMT持仓 — 所有cron统一入口"""
import sys, json, time
from pathlib import Path

sys.path.insert(0, r'C:\国金证券QMT交易端\bin.x64\Lib\site-packages')
from xtquant import xttrader, xtdata

def get_positions():
    """返回持仓列表 [{code, full_code, shares, cost, price, market_value}]"""
    trader = xttrader.XtQuantTrader(r'C:\国金证券QMT交易端\userdata_mini', 0)
    trader.start()
    time.sleep(0.3)
    if trader.connect() != 0:
        return []
    accounts = trader.query_account_infos()
    if not accounts:
        return []
    positions = trader.query_stock_positions(accounts[0])
    result = []
    for p in (positions or []):
        code = p.stock_code  # 已经是 "600298.SH" 格式
        # 获取实时价
        price = 0
        try:
            tick = xtdata.get_full_tick([code])
            if tick and code in tick:
                t = tick[code]
                price = t.get('lastPrice', 0) or t.get('lastClose', 0)
        except:
            pass
        result.append({
            'code': code,
            'full_code': code,  # 原格式就是完整code
            'shares': p.volume,
            'can_use': p.can_use_volume,
            'cost': round(p.open_price, 2) if p.open_price else 0,
            'price': round(price, 2),
            'market_value': round(p.market_value, 2) if p.market_value else 0,
        })
    return result

if __name__ == '__main__':
    positions = get_positions()
    if positions:
        print(json.dumps(positions, ensure_ascii=False))
        Path(r'D:\agent\data\current_positions.json').write_text(
            json.dumps(positions, ensure_ascii=False, indent=2))
        for p in positions:
            print(f"{p['code']}: {p['shares']}股 成本{p['cost']} 现价{p['price']} 市值{p['market_value']}")
    else:
        cache = Path(r'D:\agent\data\current_positions.json')
        if cache.exists():
            print(cache.read_text())
