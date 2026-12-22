#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""金叉池多周期低位/金叉共振微信提醒（2026-12-23 用户拍板）
================================================================
监测对象：docs/watchlist.json 的金叉池票（主板60/00，周K与日K同向）
四个周期：5分 / 15分 / 30分 / 60分 KDJ(9,3,3)，数据源腾讯 ifzq mkline（与页面同源同口径）

命中规则（用户："60分需要朝上走，30/15/5分如果同时到位或金叉就发微信，
          比如15分刚金叉+30分刚到位也可以，反正只要同时到了低位就发"）：
  前提：60分K 朝上走 —— K60>D60 且 (K60 上行 或 近2根内刚金叉)
  触发：{30分, 15分, 5分} 中 ≥2 个周期同时满足「到位(K<20)」或「刚金叉(近2根K上穿D)」
  → 例如 15分刚金叉+30分到位、或 30分+15分+5分同时K<20，均命中

推送：
  - push_type='wl_multikd'（2026-12-23 新增独立通道，放行 _mkt_only_gate，不占大盘4条预算，
    全局5条硬顶仍生效；大盘三通道先跑、本提醒最后跑，不挤占大盘）
  - 命中票聚合成一条消息；每票当日去重；脚本每日最多 MAX_DAILY_PUSH 条
  - 仅交易时段运行；--test 只打印不推送
"""
import json, os, subprocess, sys, time
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed

BASE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE, '.wl_multikd_state.json')
WL_PATH = os.path.join(BASE, 'docs', 'watchlist.json')
MAX_DAILY_PUSH = 2          # 每日最多2条（聚合消息，通常1条足够）
LOW_K = 20.0                # 到位阈值 K<20（与页面30分金顶/60分蓝标一致）
WORKERS = 10
_CLEAN_ENV = {k: v for k, v in os.environ.items()
              if k.lower() not in ('http_proxy', 'https_proxy', 'all_proxy',
                                   'http_proxy_noproxy', 'no_proxy')}


def bj_now():
    return datetime.now(timezone(timedelta(hours=8)))


def in_trading_time(now):
    if now.weekday() >= 5:
        return False
    m = now.hour * 60 + now.minute
    return (9 * 60 + 35 <= m <= 11 * 60 + 31) or (13 * 60 + 5 <= m <= 15 * 60 + 1)


def curl_get(url, timeout=10):
    cmd = ['curl', '-s', '--noproxy', '*', '--connect-timeout', str(timeout),
           '--max-time', str(timeout + 3), '-H', 'User-Agent: Mozilla/5.0',
           '-H', 'Referer: https://gu.qq.com/', url]
    try:
        r = subprocess.run(cmd, capture_output=True, env=_CLEAN_ENV, timeout=timeout + 5)
        return r.stdout
    except Exception:
        return b''


def fetch_kdj(code, period):
    """拉单票单周期分钟K并算 KDJ(9,3,3)，返回 (K, D, K_prev, cross_ago) 或 None
    cross_ago: 0=本根刚金叉, 1=上一根金叉, None=近2根无金叉
    """
    url = f'https://ifzq.gtimg.cn/appstock/app/kline/mkline?param={code},{period},,120'
    raw = curl_get(url)
    if not raw:
        return None
    try:
        d = json.loads(raw.decode('utf-8', errors='ignore'))
        bars = d['data'][code][period]
    except (KeyError, TypeError, json.JSONDecodeError):
        return None
    if not bars or len(bars) < 30:
        return None
    # [time, open, close, high, low, vol] → (high, low, close)
    hlc = []
    try:
        for b in bars:
            hlc.append((float(b[3]), float(b[4]), float(b[2])))
    except (ValueError, IndexError):
        return None
    Ks, Ds = [50.0], [50.0]
    for i in range(len(hlc)):
        s = max(0, i - 8)
        hh = max(x[0] for x in hlc[s:i + 1]); ll = min(x[1] for x in hlc[s:i + 1])
        rsv = 50.0 if hh == ll else (hlc[i][2] - ll) / (hh - ll) * 100
        Ks.append((Ks[i] * 2 + rsv) / 3)
        Ds.append((Ds[i] * 2 + Ks[i + 1]) / 3)
    n = len(Ks) - 1
    k, d, kp = Ks[n], Ds[n], Ks[n - 1]
    cross = None
    for off in (0, 1):          # 检查末根与倒数第2根
        i = n - off
        if i >= 1 and Ks[i] > Ds[i] and Ks[i - 1] <= Ds[i - 1]:
            cross = off
            break
    return (k, d, kp, cross)


def analyze_stock(st):
    code = st['code']; name = st.get('name', '')
    res = {}
    for p in ('m60', 'm30', 'm15', 'm5'):
        res[p] = fetch_kdj(code, p)
    if not all(res.values()):
        return None
    k60, d60, k60p, c60 = res['m60']
    # 60分朝上：K>D 且 (上行 或 刚金叉)
    m60_up = (k60 > d60) and (k60 > k60p or c60 is not None)
    if not m60_up:
        return None
    # 30/15/5 各自：到位(K<20) 或 刚金叉(cross_ago 非 None)
    detail = []
    hit_cnt = 0
    for p, label in (('m30', '30分'), ('m15', '15分'), ('m5', '5分')):
        k, d, kp, c = res[p]
        low = k < LOW_K
        gold = c is not None
        if low or gold:
            hit_cnt += 1
            tag = ('到位' if low else '') + ('+金叉' if (low and gold) else ('刚金叉' if gold else ''))
            detail.append(f'{label}K={k:.1f}{tag}')
        else:
            detail.append(f'{label}K={k:.1f}')
    if hit_cnt < 2:
        return None
    return dict(code=code, name=name, k60=k60, hit_cnt=hit_cnt,
                detail=' / '.join(detail))


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    with open(STATE_FILE, 'w') as f:
        json.dump(st, f, ensure_ascii=False, indent=1)


def main():
    test = '--test' in sys.argv
    now = bj_now()
    today = now.strftime('%Y-%m-%d')
    if not test and not in_trading_time(now):
        print(f'{now.strftime("%H:%M")} 非交易时段，跳过')
        return 0
    if not os.path.exists(WL_PATH):
        print('watchlist.json 不存在，跳过')
        return 0
    wl = json.load(open(WL_PATH))
    stocks = wl.get('stocks', [])
    if not stocks:
        print('金叉池为空，跳过')
        return 0
    state = load_state()
    if state.get('date') != today:
        state = {'date': today, 'pushed_codes': [], 'pushes': 0}
    pushed = set(state.get('pushed_codes', []))
    if state.get('pushes', 0) >= MAX_DAILY_PUSH:
        print(f'今日已推 {state["pushes"]} 条，达上限 {MAX_DAILY_PUSH}，跳过')
        return 0

    print(f'扫描金叉池 {len(stocks)} 只（60分朝上 + 30/15/5中≥2个到位或刚金叉）...', flush=True)
    hits = []
    t0 = time.time()
    with ThreadPoolExecutor(WORKERS) as ex:
        futs = {ex.submit(analyze_stock, s): s for s in stocks}
        for fu in as_completed(futs):
            try:
                r = fu.result()
                if r: hits.append(r)
            except Exception:
                pass
    hits.sort(key=lambda x: (-x['hit_cnt'], x['k60']))
    new_hits = [h for h in hits if h['code'] not in pushed]
    print(f'完成 {time.time()-t0:.1f}s | 命中 {len(hits)} 只，未推过 {len(new_hits)} 只', flush=True)
    for h in new_hits[:30]:
        print(f"  {h['code']} {h['name']:<6} 60分K={h['k60']:.1f}↑ | {h['detail']}")

    if not new_hits:
        print('无新命中票，不推送')
        return 0

    # 聚合成一条消息（最多列25只，避免超限）
    title = f'金叉池多周期到位 {len(new_hits)}只'
    lines = [f'### 金叉池多周期共振（60分朝上 + 30/15/5中≥2到位或金叉）',
             f'时间 {now.strftime("%H:%M")}｜池内 {len(stocks)} 只｜命中 {len(hits)} 只｜本次 {len(new_hits)} 只', '']
    for h in new_hits[:25]:
        lines.append(f"- **{h['name']}** {h['code'][2:]}：60分K={h['k60']:.1f}↑｜{h['detail']}")
    if len(new_hits) > 25:
        lines.append(f'… 另有 {len(new_hits)-25} 只')
    lines.append('')
    lines.append('> 到位=K<20，金叉=近2根K上穿D；买不买自己定')
    desp = '\n'.join(lines)

    if test:
        print('--- TEST 模式，不推送 ---\n' + desp)
        return 0

    from wechat_notify import send_wechat
    ok = send_wechat(title, desp, push_type='wl_multikd')
    if ok:
        state['pushed_codes'] = list(pushed | set(h['code'] for h in new_hits))
        state['pushes'] = state.get('pushes', 0) + 1
        save_state(state)
        print(f'推送成功，今日第 {state["pushes"]} 条，累计已推 {len(state["pushed_codes"])} 票')
    else:
        print('推送未成功（额度/闸门拦截），不记状态，下一轮可重试')
    return 0


if __name__ == '__main__':
    sys.exit(main())
