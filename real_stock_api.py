import os
import re
import json
import time
import requests
from flask import Flask, jsonify, request
from flask_cors import CORS
from datetime import datetime

# Disable proxy to avoid network issues
os.environ['NO_PROXY'] = '*'
os.environ['no_proxy'] = '*'

app = Flask(__name__)
CORS(app)

HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36',
}

def get_realtime_data(symbol):
    """Fetch realtime data using Tencent API for A-shares and Sina for US stocks."""
    symbol = symbol.upper()
    if symbol.isdigit():
        # A-share
        prefix = 'sh' if symbol.startswith('6') else 'sz'
        url = f"http://qt.gtimg.cn/q={prefix}{symbol}"
        try:
            resp = requests.get(url, headers=HEADERS, timeout=5)
            data = resp.content.decode('gbk')
            match = re.search(r'="([^"]*)"', data)
            if match:
                parts = match.group(1).split('~')
                if len(parts) > 52:
                    price = float(parts[3])
                    change = float(parts[31])
                    change_pct = float(parts[32])
                    volume_lots = float(parts[6])
                    turnover_10k = float(parts[37])

                    # PE动态 (index 39) 和 PE TTM (index 52)
                    pe_dynamic = float(parts[39]) if parts[39] else 0
                    pe_ttm    = float(parts[52]) if parts[52] else 0

                    # PB (index 46), 总市值 100亿 (index 45)
                    pb = float(parts[46]) if parts[46] else 0
                    mkt_cap_100m = float(parts[45]) if parts[45] else 0

                    # 股息率 (index 43)，腾讯API该位置为年化股息率 %
                    try:
                        dividend_yield = float(parts[43]) if parts[43] else 0.0
                    except (ValueError, IndexError):
                        dividend_yield = 0.0

                    if volume_lots >= 10000:
                        vol_str = f"{volume_lots/10000:.2f}万手"
                    else:
                        vol_str = f"{volume_lots:.0f}手"

                    if turnover_10k >= 10000:
                        turnover_str = f"{turnover_10k/10000:.2f}亿元"
                    else:
                        turnover_str = f"{turnover_10k:.2f}万元"

                    return {
                        'name': parts[1],
                        'price': price,
                        'change': change,
                        'change_percent': change_pct,
                        'open': float(parts[5]),
                        'high': float(parts[33]),
                        'low': float(parts[34]),
                        'volume_str': vol_str,
                        'turnover_str': turnover_str,
                        'exchange': '上海证券交易所' if prefix == 'sh' else '深圳证券交易所',
                        'pe': pe_dynamic,       # 动态PE，用于显示
                        'pe_ttm': pe_ttm,       # TTM PE，用于格雷厄姆估值计算
                        'pb': pb,
                        'market_cap': f"{mkt_cap_100m:.2f}亿元",
                        'raw_mkt_cap': mkt_cap_100m * 100000000,
                        'dividend_yield': dividend_yield
                    }
        except Exception as e:
            print(f"Error fetching A-share realtime: {e}")
    else:
        # US stock using Sina
        url = f"http://hq.sinajs.cn/list=gb_{symbol.lower()}"
        try:
            headers = HEADERS.copy()
            headers['Referer'] = 'http://finance.sina.com.cn'
            resp = requests.get(url, headers=headers, timeout=5)
            data = resp.text
            match = re.search(r'="([^"]*)"', data)
            if match:
                items = match.group(1).split(',')
                if len(items) > 14:
                    price = float(items[1])
                    pe = float(items[14]) if items[14] else 0
                    vol = float(items[10])
                    mkt_cap = float(items[12])
                    # Sina US items[13] is dividend yield
                    try:
                        div_yield = float(items[13]) if items[13] else 0.0
                    except ValueError:
                        div_yield = 0.0

                    return {
                        'name': items[0],
                        'price': price,
                        'change_percent': float(items[2]),
                        'change': float(items[4]),
                        'open': float(items[5]),
                        'high': float(items[6]),
                        'low': float(items[7]),
                        'volume_str': f"{vol/1000000:.2f}M" if vol > 1000000 else f"{vol/1000:.2f}K",
                        'exchange': 'NASDAQ/NYSE',
                        'pe': pe,
                        'pe_ttm': pe,   # Sina only provides one PE value
                        'pb': 0,
                        'market_cap': f"${mkt_cap/100000000:.2f}B",
                        'raw_mkt_cap': mkt_cap,
                        'dividend_yield': div_yield
                    }
        except Exception as e:
            print(f"Error fetching US realtime: {e}")
    return None

def get_history_data(symbol, days=30):
    """Fetch historical data using Tencent API."""
    symbol = symbol.upper()
    if symbol.isdigit():
        prefix = 'sh' if symbol.startswith('6') else 'sz'
        full_symbol = f"{prefix}{symbol}"
    else:
        full_symbol = f"us{symbol}"

    url = f"http://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={full_symbol},day,,,{days},qfq"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=5)
        data = resp.json()
        if data['code'] == 0:
            stock_data = data['data'][full_symbol]
            kline_key = 'qfqday' if 'qfqday' in stock_data else 'day'
            if kline_key in stock_data:
                kline = stock_data[kline_key]
                dates   = [item[0] for item in kline]
                prices  = [float(item[2]) for item in kline]   # 收盘价
                volumes = [float(item[5]) / 10000 for item in kline]
                return dates, prices, volumes
    except Exception as e:
        print(f"Error fetching history: {e}")
    return [], [], []

def get_eps_from_eastmoney(symbol):
    """
    从东方财富直接获取 EPS（每股收益，可为负数）。
    用于兜底：当腾讯API的PE为负数或缺失时，仍能拿到真实EPS。
    返回 (eps_value, source_desc)，eps_value 可以是负数。
    """
    symbol = symbol.upper()
    if not symbol.isdigit():
        return None, "US stocks not supported"
    secid = f"1.{symbol}" if symbol.startswith('6') else f"0.{symbol}"
    url = f"https://push2.eastmoney.com/api/qt/stock/get?secid={secid}&fields=f55,f162,f167"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=5)
        d = resp.json().get('data', {})
        if d:
            # f55: EPS(最新报告期，单位元，直接使用无需换算)
            # f162: PE_TTM × 100  f167: PB × 100
            raw_eps = d.get('f55')
            if raw_eps is not None and raw_eps != '-':
                return float(raw_eps), "eastmoney_f55"
    except Exception as e:
        print(f"Eastmoney EPS fetch error: {e}")
    return None, "unavailable"

def estimate_growth_rate(symbol):
    """
    用过去约1年的股价走势估算年化增长率 g（作为盈利增长的代理）。
    使用年化复利公式，不强制最小值，保留0或小于0的情况。
    结果限制在 [0%, 15%] 区间，符合格雷厄姆公式的合理前提。
    """
    dates, prices, _ = get_history_data(symbol, days=250)
    if len(prices) < 20:
        return 3.0  # 数据不足时返回保守默认值

    start_price = prices[0]
    end_price   = prices[-1]

    if start_price <= 0:
        return 3.0

    trading_days = len(prices)
    years = trading_days / 250.0  # 约1年

    # 年化复利增长率
    annual_g = ((end_price / start_price) ** (1.0 / years) - 1) * 100

    # 格雷厄姆公式要求 g >= 0（负增长公司估值意义有限）
    # 上限15%避免过度乐观
    g = max(0.0, min(annual_g, 15.0))
    return round(g, 2)

def check_profit_growth(symbol):
    """
    通过5年年度K线判断股价（作为企业价值代理）是否呈增长趋势。
    格雷厄姆要求10年盈利增长33%，此处用5年价格趋势作简化替代。
    """
    symbol = symbol.upper()
    if symbol.isdigit():
        prefix = 'sh' if symbol.startswith('6') else 'sz'
        full_symbol = f"{prefix}{symbol}"
    else:
        full_symbol = f"us{symbol}"

    url = f"http://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={full_symbol},year,,,5,qfq"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=5)
        data = resp.json()
        if data['code'] == 0:
            year_data = data['data'][full_symbol].get('year', [])
            if len(year_data) >= 2:
                latest_close  = float(year_data[-1][2])
                earliest_close = float(year_data[0][2])
                # 5年涨幅超过15%（折合约3%/年，接近格雷厄姆33%/10年标准）
                return latest_close > earliest_close * 1.15
    except:
        pass
    return False

@app.route('/api/analyze/<symbol>')
def analyze(symbol):
    symbol = symbol.upper()
    realtime = get_realtime_data(symbol)
    if not realtime:
        return jsonify({"error": "Symbol not found or data unavailable"}), 404

    dates, prices, volumes = get_history_data(symbol, days=30)
    if not dates:
        dates   = [datetime.now().strftime('%Y-%m-%d')]
        prices  = [realtime['price']]
        volumes = [0]

    current_price = realtime['price']
    pe_dynamic    = realtime.get('pe', 0)       # 动态PE（显示用）
    pe_ttm        = realtime.get('pe_ttm', 0)   # TTM PE（估值计算用）
    pb            = realtime.get('pb', 0)
    div_yield     = realtime.get('dividend_yield', 0)

    # ── 《证券分析》核心原则深度分析 ──────────────────────────────────────

    # 1. EPS(TTM) 计算策略（优先级从高到低）:
    #    ① 若 PE_TTM > 0 → eps = 价格 / PE_TTM（最准确，历史滚动盈利）
    #    ② 若 PE_TTM < 0 但 PE_动 > 0 → eps = 价格 / PE_动（预期盈利，次优）
    #    ③ 两个PE均 ≤ 0 → 说明公司处于亏损状态，尝试东方财富拿真实EPS
    #    ④ 均无效 → eps = 0
    eps_source = "pe_ttm"
    is_loss_making = False
    if pe_ttm > 0:
        eps = current_price / pe_ttm
        eps_source = "pe_ttm"
    elif pe_dynamic > 0:
        eps = current_price / pe_dynamic
        eps_source = "pe_dynamic"
    else:
        # 公司亏损或PE缺失：从东方财富获取实际EPS（含负数）
        em_eps, em_source = get_eps_from_eastmoney(symbol)
        if em_eps is not None:
            eps = em_eps          # 可能是负数
            eps_source = em_source
        else:
            eps = 0
            eps_source = "unavailable"
        if eps <= 0:
            is_loss_making = True

    # 2. 动态估算增长率 g（年化，基于过去约1年的股价走势代理盈利趋势）
    g = estimate_growth_rate(symbol)

    # 3. 内在价值 (Intrinsic Value) — 格雷厄姆公式: V = EPS(TTM) × (8.5 + 2g)
    #    仅对盈利公司有意义（EPS > 0）；亏损公司公式无意义，标记为0
    if eps > 0:
        intrinsic_value = eps * (8.5 + 2 * g)
        valuation_note = ""
    else:
        intrinsic_value = 0
        valuation_note = (
            f"公司当前亏损 (EPS={eps:.4f}元)，格雷厄姆公式不适用于亏损企业"
            if eps < 0 else "PE数据不可用，无法推算EPS"
        )

    # 4. 安全边际 (Margin of Safety) = (内在价值 - 当前价) / 内在价值
    if intrinsic_value > 0:
        safety_margin = ((intrinsic_value - current_price) / intrinsic_value) * 100
    else:
        safety_margin = None   # None 表示无法计算，区别于数值上的负值

    # 5. 格雷厄姆七大选股准则（防御型投资者版本，《智慧型股票投资人》第14章）
    has_dividend  = div_yield > 0
    has_growth    = check_profit_growth(symbol)

    # 准则3：持续盈利 = TTM PE 与动态PE均为正，说明近期没有亏损年份
    is_profitable = (pe_ttm > 0 and pe_dynamic > 0) and not is_loss_making

    # 准则6：适度市盈率使用PE_TTM（更稳定，不受短期预期波动影响）
    moderate_pe   = (pe_ttm > 0 and pe_ttm <= 15)

    # 准则7：乘积准则 PE_TTM × PB ≤ 22.5（格雷厄姆原著明确）
    pe_pb_ok      = ((pe_ttm * pb) < 22.5) if (pe_ttm > 0 and pb > 0) else False

    graham_rules = [
        {
            "name": "① 适当企业规模",
            "check": realtime.get('raw_mkt_cap', 0) > 2_000_000_000,
            "desc": f"总市值 {realtime['market_cap']}，标准 > 20亿"
        },
        {
            "name": "② 资产质量 (PB)",
            "check": pb > 0 and pb < 1.5,
            "desc": f"市净率 PB={pb:.2f}，标准 < 1.5"
        },
        {
            "name": "③ 持续盈利",
            "check": is_profitable,
            "desc": f"PE(TTM)={pe_ttm:.2f} 且 PE(动)={pe_dynamic:.2f}，均需 > 0"
        },
        {
            "name": "④ 股息记录",
            "check": has_dividend,
            "desc": f"股息率 {div_yield:.2f}%" if has_dividend else "当前无股息派发"
        },
        {
            "name": "⑤ 盈利增长",
            "check": has_growth,
            "desc": "5年涨幅 > 15%（代理盈利增长)" if has_growth else "5年趋势不达标"
        },
        {
            "name": "⑥ 适度市盈率",
            "check": moderate_pe,
            "desc": f"PE(TTM)={pe_ttm:.2f}，标准 ≤ 15"
        },
        {
            "name": "⑦ 乘积准则",
            "check": pe_pb_ok,
            "desc": f"PE(TTM)×PB = {pe_ttm*pb:.1f}，标准 < 22.5"
        }
    ]

    passed_rules = len([r for r in graham_rules if r['check']])

    # 投资建议综合判断：安全边际 + 格雷厄姆得分
    if is_loss_making:
        evaluation = "亏损企业"
        advice = f"公司当前亏损 (EPS={eps:.4f}元)，格雷厄姆价值投资框架不适用，建议等待盈利能力恢复后再评估"
    elif safety_margin is not None and safety_margin >= 30 and passed_rules >= 5:
        evaluation = "强烈低估"
        advice = "安全边际充足且符合格雷厄姆防御型标准，值得关注"
    elif safety_margin is not None and safety_margin > 0 and passed_rules >= 4:
        evaluation = "低估"
        advice = "有一定安全边际，但需审慎评估风险"
    elif safety_margin is None or (safety_margin is not None and safety_margin < 0 and passed_rules < 3):
        evaluation = "高估/无法估值"
        advice = "股价高于内在价值或数据不足，格雷厄姆原则多项不达标"
    else:
        evaluation = "中性"
        advice = "部分条件满足，建议结合更多基本面数据综合判断"

    response = {
        "name": realtime['name'],
        "exchange": realtime['exchange'],
        "price": current_price,
        "change": realtime['change'],
        "changePercent": realtime['change_percent'],
        "lastUpdate": datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        "metrics": {
            "pe": pe_dynamic,
            "pe_ttm": pe_ttm,
            "pb": pb,
            "eps": round(eps, 4),
            "eps_source": eps_source,
            "is_loss_making": is_loss_making,
            "divYield": div_yield,
            "g": g,
            "intrinsicValue": round(intrinsic_value, 2),
            "safetyMargin": round(safety_margin, 2) if safety_margin is not None else None,
            "valuation_note": valuation_note,
            "marketCap": realtime['market_cap'],
            "grahamScore": f"{passed_rules}/7"
        },
        "graham_analysis": graham_rules,
        "financials": {
            "currentVolume": realtime['volume_str'],
            "turnover": realtime.get('turnover_str', '---')
        },
        "historicalData": {
            "prices": prices,
            "volumes": volumes,
            "dates": dates
        },
        "summary": {
            "principle": "本杰明·格雷厄姆《智慧型股票投资人》防御型投资者七大准则",
            "evaluation": evaluation,
            "advice": advice
        }
    }

    return jsonify(response)

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True)
