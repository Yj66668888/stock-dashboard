#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""金叉候选池每日全盘扫描
收录: 周K与日K**同时**满足「刚金叉(最近2根内K上穿D)」或「K上行且K≤50」(两周期方向一致, 禁周K朝上但日K下跌)
移出: 已收录但周K开始下跌 或 日K开始下跌(本周K < 上周K) 或 沦为ST/退市整理
范围: 主板 sh60/sz00, 剔ST/退市
产物: docs/watchlist.json + deploy/watchlist.json, 经 push_files_api 推远端
交易日校验: 最后日K日期 != 今天 -> 跳过
"""
import re, json, os, sys, time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

BASE = os.path.dirname(os.path.abspath(__file__))
WORKERS = 12
LIMIT_K = 50.0
TURNOVER_LO = 2.0   # ★ 换手率下限（%）2026-12-01 用户拍板：收录/保留均要求当日换手>2%
VOLRATIO_LO = 1.0   # ★ 量比下限（今日量/前5日均量）2026-12-01 用户拍板：放量>1
# MA5门 2026-12-02 用户拍板：收盘站上5日线 或 当日K线触碰5日线(最低<=MA5<=最高)
MV_LO, MV_HI = 50.0, 200.0   # ★ 总市值门（亿）2026-12-02 用户拍板：50亿-200亿之间
MKT = None          # 流通股本缓存 {code: float_shares}，main() 里加载
MKT_CAP = None      # 总市值缓存 {code: 亿元}，main() 里批量拉 qt.gtimg 字段45

opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
HDR = {'User-Agent': 'Mozilla/5.0'}

def fetch_json(url, retry=2):
    for i in range(retry + 1):
        try:
            with opener.open(urllib.request.Request(url, headers=HDR), timeout=12) as r:
                return json.loads(r.read().decode())
        except Exception:
            time.sleep(0.5 * (i + 1))
    return None

def fetch_total_mv(codes):
    """批量拉总市值(亿元)：qt.gtimg 字段45，60只一批。收盘后值稳定"""
    import re
    out = {}
    for i in range(0, len(codes), 60):
        chunk = codes[i:i+60]
        try:
            req = urllib.request.Request('https://qt.gtimg.cn/q=' + ','.join(chunk), headers=HDR)
            with opener.open(req, timeout=12) as r:
                raw = r.read().decode('gbk', 'ignore')
            for m in re.finditer(r'v_(\w+)="([^"]+)"', raw):
                f = m.group(2).split('~')
                if len(f) > 45:
                    try: out[m.group(1)] = float(f[45])
                    except Exception: pass
        except Exception:
            pass
    return out

def fetch_bars(code, period):
    url = f'https://web.ifzq.gtimg.cn/appstock/app/kline/kline?param={code},{period},,,320'
    d = fetch_json(url)
    if not d or not isinstance(d.get('data'), dict) or code not in d['data']:
        return None
    kl = d['data'][code].get(period) or []
    bars = []
    for s in kl:
        f = s.split(',') if isinstance(s, str) else s
        if len(f) < 5: continue
        vol = float(f[5]) if len(f) > 5 else 0.0   # 成交量(手)，2026-12-01 换手率门用
        bars.append((f[0], float(f[1]), float(f[2]), float(f[3]), float(f[4]), vol))
    return bars or None

def kdj(bars):
    K = [50.0]; D = [50.0]
    for i in range(len(bars)):
        s = max(0, i - 8)
        hh = max(b[3] for b in bars[s:i+1]); ll = min(b[4] for b in bars[s:i+1])
        rsv = (bars[i][2] - ll) / (hh - ll) * 100 if hh > ll else 50
        K.append((K[i] * 2 + rsv) / 3); D.append((D[i] * 2 + K[i + 1]) / 3)
    return K[1:], D[1:]

def cross_ago(K, D):
    for i in (-1, -2):
        if K[i] > D[i] and K[i-1] <= D[i-1]:
            return -i - 1  # 0=本根,1=上一根
    return None

def analyze(code):
    """返回 dict: kw,kwp,wd,wc / dk,dkp,dd,dc / pct20 / ok(达标)"""
    bd = fetch_bars(code, 'day'); bw = fetch_bars(code, 'week')
    if not bd or len(bd) < 60 or not bw or len(bw) < 15:
        return None
    # ★ 2026-12-23 退市/长期停牌防线：最后日K距今天>7天视为已退市/停牌，不收录不保留
    #   (静态股票缓存含已退市票如华北高速2017/营口港2021，老K线仍有几百根，须靠新鲜度拦截)
    from datetime import date
    try:
        if (date.today() - date.fromisoformat(bd[-1][0])).days > 7:
            return None
    except (ValueError, TypeError):
        return None
    KD, DD = kdj(bd); KW, DW = kdj(bw)
    dc = cross_ago(KD, DD); wc = cross_ago(KW, DW)
    dk, dkp = KD[-1], KD[-2]; kw, kwp = KW[-1], KW[-2]
    dup = dk > dkp; wup = kw > kwp
    cl = [b[2] for b in bd]
    pct20 = round((cl[-1] / cl[-21] - 1) * 100, 1) if len(cl) > 20 else None
    # ★ 换手率（2026-12-01）：成交量(手)×100 / 流通股本 ×100%，与 qt.gtimg f38 一致(误差<0.005%)
    fs = (MKT or {}).get(code, {}).get('float_shares')
    vol = bd[-1][5] if len(bd[-1]) > 5 else 0
    turn = round(vol * 100 / fs * 100, 2) if fs and fs > 0 else None
    # ★ 量比（2026-12-01）= 今日量 / 前5日均量，收盘后与 qt.gtimg f49 误差<1%
    v5 = [b[5] for b in bd[-6:-1]] if len(bd) >= 6 else []
    vr = round(vol / (sum(v5) / len(v5)), 2) if v5 and sum(v5) > 0 else None
    # ★ MA5门（2026-12-02）：收盘站上5日线 或 当日K线触碰5日线(最低<=MA5<=最高)
    ma5 = sum(b[2] for b in bd[-5:]) / 5 if len(bd) >= 5 else None
    c0, lo0, hi0 = cl[-1], bd[-1][4], bd[-1][3]
    ma5_up = ma5 is not None and c0 >= ma5
    ma5_touch = ma5 is not None and lo0 <= ma5 <= hi0
    ma5_ok = ma5_up or ma5_touch
    # ★ 2026-12-23 二次收紧：周K与日K必须同时「朝上」(dup/wup 为硬前提)，
    #   再叠「刚金叉 或 K≤50」；杜绝「刚金叉但已掉头向下」的票混入(如 dc=1 却 dk<dkp)
    ok_d = dup and (dc is not None or dk <= LIMIT_K)
    ok_w = wup and (wc is not None or kw <= LIMIT_K)
    ok_t = turn is not None and turn >= TURNOVER_LO
    ok_v = vr is not None and vr >= VOLRATIO_LO
    # ★ 总市值门（2026-12-02）：50亿-200亿之间
    mv = (MKT_CAP or {}).get(code)
    ok_mv = mv is not None and MV_LO <= mv <= MV_HI
    return dict(kw=round(kw,1), kwp=round(kwp,1), wd=round(DW[-1],1), wc=wc, wup=wup,
                dk=round(dk,1), dkp=round(dkp,1), dd=round(DD[-1],1), dc=dc, dup=dup,
                pct20=pct20, turn=turn, vr=vr, ma5=round(ma5,2) if ma5 else None, ma5_ok=ma5_ok,
                mv=round(mv,1) if mv is not None else None,
                ok=bool(ok_d and ok_w and ok_t and ok_v and ma5_ok and ok_mv), last_day=bd[-1][0])


def inject_main_net(stocks):
    """★ 2026-12-23：给金叉池每只票注入当日主力净流入(万元, 新浪 MoneyFlow)。
    浏览器端东财被屏蔽/新浪无CORS，故由服务端预计算写进 watchlist.json，
    与仪表盘 CAPITAL_FLOW_CACHE 同思路；页面手机卡片读 st.mainNet 兜底。"""
    import urllib.request
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def one(st):
        c = st['code']
        url = 'https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/MoneyFlow.ssi_ssfx_flzjtj?daima=' + c
        try:
            raw = op.open(urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'}), timeout=8).read().decode('gbk', 'ignore')
            d = json.loads(raw)
            st['mainNet'] = round(float(d['netamount']) / 1e4, 1)   # 元 -> 万元
        except Exception:
            pass
    with ThreadPoolExecutor(10) as ex:
        list(ex.map(one, stocks))
    return sum(1 for s in stocks if s.get('mainNet') is not None)

def main():
    now = time.strftime('%Y-%m-%d %H:%M:%S')
    today = None   # ★ 2026-12-08 改为探测到的最新交易日（见下方 probe），支持凌晨/周末补跑
    global MKT
    mkt = json.load(open(os.path.join(BASE, '.cache_all_market_list.json')))['data']
    MKT = mkt
    pool = {c: v.get('name', '') for c, v in mkt.items()
            if c.startswith('sh60') or c.startswith('sz00')}
    global MKT_CAP
    print('拉全市场总市值...', flush=True)
    MKT_CAP = fetch_total_mv(list(pool.keys()))
    print(f'总市值到手 {len(MKT_CAP)}/{len(pool)}', flush=True)

    wl_path = os.path.join(BASE, 'docs', 'watchlist.json')
    old = {'stocks': [], 'ts': None}
    if os.path.exists(wl_path):
        try: old = json.load(open(wl_path))
        except Exception: pass
    members = {s['code']: s for s in old.get('stocks', [])}

    # 交易日探测：用最后日K日期作为本次扫描的交易日（而非系统日期）
    # ★ 2026-12-08 修复：原逻辑用系统日期，凌晨/周末补跑会因"今天≠最后日K"永久跳过；
    #   云端 workflow 在凌晨误触发时也中招 → 池子连续多日不更新
    probe = analyze('sh600000') if 'sh600000' in pool else analyze(list(pool)[0])
    if not probe or not probe.get('last_day'):
        print('行情数据不可用，跳过')
        return 0
    today = probe['last_day']   # 以最新交易日为准
    print(f'本次扫描交易日 = {today}（数据最后日K）', flush=True)

    todo = [c for c in pool if c not in members]
    print(f'候选 {len(todo)} 只 + 存量 {len(members)} 只，扫描...', flush=True)
    results = {}
    t0 = time.time()
    with ThreadPoolExecutor(WORKERS) as ex:
        futs = {ex.submit(analyze, c): c for c in pool}
        for i, fu in enumerate(as_completed(futs)):
            c = futs[fu]
            try:
                r = fu.result()
                if r: results[c] = r
            except Exception:
                pass
            if (i+1) % 800 == 0:
                print(f'  进度 {i+1}/{len(pool)}  {time.time()-t0:.0f}s', flush=True)
    print(f'完成 耗时{time.time()-t0:.0f}s 有效{len(results)}', flush=True)

    # 移出: 周K开始下跌 或 ST
    kept, removed = {}, []
    for c, s in members.items():
        nm = pool.get(c, s.get('name', ''))
        r = results.get(c)
        if not nm or 'ST' in nm.upper() or '退' in nm:
            removed.append((c, s.get('name',''), 'ST/退市')); continue
        if not r:
            kept[c] = s  # 数据缺失保留一天
            continue
        if r['kw'] < r['kwp']:
            removed.append((c, nm, f"周K下跌 {r['kwp']}→{r['kw']}")); continue
        if r['dk'] < r['dkp']:
            removed.append((c, nm, f"日K下跌 {r['dkp']}→{r['dk']}")); continue
        if r['turn'] is not None and r['turn'] < TURNOVER_LO:
            removed.append((c, nm, f"换手不足 {r['turn']}%<{TURNOVER_LO}%")); continue
        if r['vr'] is not None and r['vr'] < VOLRATIO_LO:
            removed.append((c, nm, f"量比不足 {r['vr']}<{VOLRATIO_LO}")); continue
        if not r['ma5_ok']:
            removed.append((c, nm, f"跌破5日线(收盘在MA5{r.get('ma5')}下方)")); continue
        if r['mv'] is not None and not (MV_LO <= r['mv'] <= MV_HI):
            removed.append((c, nm, f"市值不符 {r['mv']}亿(需{MV_LO}-{MV_HI}亿)")); continue
        kept[c] = dict(s, kw=r['kw'], kwp=r['kwp'], wd=r['wd'], wc=r['wc'],
                       dk=r['dk'], dkp=r['dkp'], dd=r['dd'], dc=r['dc'], pct20=r['pct20'], turn=r['turn'], vr=r['vr'], ma5=r['ma5'], mv=r['mv'])
    # 收录: 达标新票
    added = []
    for c, r in results.items():
        if c in kept or not r['ok']: continue
        nm = pool.get(c, '')
        if not nm or 'ST' in nm.upper() or '退' in nm: continue
        kept[c] = dict(code=c, name=nm, added=today, kw=r['kw'], kwp=r['kwp'], wd=r['wd'],
                       wc=r['wc'], dk=r['dk'], dkp=r['dkp'], dd=r['dd'], dc=r['dc'], pct20=r['pct20'], turn=r['turn'], vr=r['vr'], ma5=r['ma5'], mv=r['mv'])
        added.append((c, nm))
    stocks = sorted(kept.values(), key=lambda s: (-100 if s.get('kw',99) < s.get('kwp',99) else 0, s.get('kw', 99)))
    # 简单按 kw 升序即可（页面上再按30分K排）
    stocks = sorted(kept.values(), key=lambda s: s.get('kw', 99))
    got = inject_main_net(stocks)   # ★ 注入当日主力净流入(万元)
    print(f'主力净流入注入 {got}/{len(stocks)} 只', flush=True)
    out = {'ts': now, 'rule': '收录=周K与日K同时满足「最近2根内K上穿D」或「K上行且K≤50」(两周期须同时朝上dup/wup,再叠刚金叉或K≤50,禁任一周期向下)且换手率≥2%且量比≥1且站上或触碰5日线且总市值50-200亿; 移出=周K下跌/日K下跌/换手不足2%/量比不足1/跌破5日线/市值越界/ST; 范围=主板60/00剔ST',
           'count': len(stocks), 'stocks': stocks}
    for p in ('docs/watchlist.json', 'deploy/watchlist.json'):
        json.dump(out, open(os.path.join(BASE, p), 'w'), ensure_ascii=False, indent=1)
    print(f'收录+{len(added)} 移出-{len(removed)} 现有{len(stocks)}只')
    for c, nm in added[:20]: print(f'  + {c} {nm}')
    for c, nm, why in removed[:20]: print(f'  - {c} {nm} ({why})')
    return 0

if __name__ == '__main__':
    sys.exit(main())
