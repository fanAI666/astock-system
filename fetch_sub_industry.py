# -*- coding: utf-8 -*-
"""
细分行业补齐脚本（subIndustry）
--------------------------------------------------
数据源：东方财富批量行情接口 ulist.np 的 f100 字段（申万二级/细分行业，如 000999→中药Ⅱ、300750→电池）
      （单只 stock/get 的 f127 同值，但该端点易被限流，故走 60 只/批的批量接口）
落点  ：四个信号源 JSON 的每只股票，新增字段 subIndustry，紧跟在 board 字段之后
        - 选股结果/import_final.json    items[]
        - 选股结果/chuang_signals.json  buys[]
        - 选股结果/sanqizhou_report.json stocks[]
        - 选股结果/sequoia_signals.json signals[]
缓存  ：选股结果/sub_industry_map.json（code -> 细分行业），增量抓取，重复运行零请求

用法：
  python fetch_sub_industry.py                  # 预览（只统计不写文件，仍需抓取缺失代码）
  python fetch_sub_industry.py --apply          # 抓取并回填四个 JSON
  python fetch_sub_industry.py --apply --offline  # 只用本地缓存，不联网（无新增代码时可用）

仅标准库；60 只/批 + 3 次重试（失败自动拆批/单只兜底），失败不写空值、保留原值。
"""
import os, sys, json, time, datetime
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
RES = os.path.join(BASE, '选股结果')
MAP_FILE = os.path.join(RES, 'sub_industry_map.json')

TARGETS = [
    ('import_final.json', 'items'),
    ('chuang_signals.json', 'buys'),
    ('sanqizhou_report.json', 'stocks'),
    ('sequoia_signals.json', 'signals'),
]

UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36'


def secid_of(code):
    """东财 secid：沪市 6 开头 -> 1.，其余（深市 0/3、北交所 4/8/9）-> 0."""
    return ('1.' if str(code).startswith('6') else '0.') + str(code)


BATCH_HOST = 'https://push2.eastmoney.com/api/qt/ulist.np/get'
BATCH_SIZE = 60


def _http_json(u):
    req = urllib.request.Request(u, headers={
        'User-Agent': UA,
        'Referer': 'https://quote.eastmoney.com/',
        'Connection': 'close',
    })
    return json.loads(urllib.request.urlopen(req, timeout=20).read().decode('utf-8', 'ignore'))


def fetch_batch(codes):
    """批量取细分行业（东财 ulist.np f100 = 申万二级/细分行业，如 000999→中药Ⅱ）。
    返回 {code: name}；失败自动重试，仍失败则对半拆批递归，最终单只兜底。"""
    if not codes:
        return {}
    secids = ','.join(secid_of(c) for c in codes)
    u = ('%s?fltt=2&invt=2&secids=%s&fields=f12,f14,f100' % (BATCH_HOST, secids))
    for attempt in range(3):
        try:
            d = _http_json(u)
            diff = (d.get('data') or {}).get('diff') or []
            out = {}
            for x in diff:
                v = (x.get('f100') or '').strip()
                if x.get('f12') and v and v != '-':
                    out[str(x['f12'])] = v
            if out or len(codes) == 1:
                return out
            break
        except Exception:
            time.sleep(0.5 * (attempt + 1))
    if len(codes) > 1:
        mid = len(codes) // 2
        a = fetch_batch(codes[:mid])
        b = fetch_batch(codes[mid:])
        a.update(b)
        return a
    return {}


def load_map():
    if os.path.exists(MAP_FILE):
        try:
            d = json.load(open(MAP_FILE, encoding='utf-8'))
            m = d.get('items') if isinstance(d, dict) and 'items' in d else d
            return {str(k): v for k, v in (m or {}).items() if v}
        except Exception:
            pass
    return {}


def save_map(mp):
    os.makedirs(RES, exist_ok=True)
    payload = {
        'updated': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'source': 'eastmoney push2 stock/get f127 (申万二级/细分行业)',
        'count': len(mp),
        'items': dict(sorted(mp.items())),
    }
    with open(MAP_FILE, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)


def collect_codes():
    """遍历四个信号源，返回 {code: [items...]}"""
    codes = []
    seen = set()
    for fn, key in TARGETS:
        p = os.path.join(RES, fn)
        if not os.path.exists(p):
            continue
        try:
            d = json.load(open(p, encoding='utf-8'))
        except Exception as e:
            print('读取失败', fn, e)
            continue
        arr = d.get(key) or [] if isinstance(d, dict) else []
        for it in arr:
            c = str(it.get('code') or '')
            if not c:
                # 兜底从 name 末尾取 6 位
                nm = str(it.get('name') or '')
                c = nm[-6:] if nm[-6:].isdigit() else ''
            if c and c not in seen:
                seen.add(c)
                codes.append(c)
    return codes


def insert_after_board(item, sub):
    """返回新 dict：subIndustry 插在 board 之后（若已存在则原位替换）。"""
    if 'subIndustry' in item:
        out = {}
        for k, v in item.items():
            out[k] = sub if k == 'subIndustry' else v
        return out
    out = {}
    placed = False
    for k, v in item.items():
        out[k] = v
        if k == 'board':
            out['subIndustry'] = sub
            placed = True
    if not placed:
        out['subIndustry'] = sub
    return out


def apply_to_file(fn, key, mp):
    p = os.path.join(RES, fn)
    if not os.path.exists(p):
        return 0, 0
    d = json.load(open(p, encoding='utf-8'))
    arr = d.get(key) if isinstance(d, dict) else None
    if not isinstance(arr, list):
        return 0, 0
    changed, missing = 0, 0
    new_arr = []
    for it in arr:
        c = str(it.get('code') or '')
        if not c:
            nm = str(it.get('name') or '')
            c = nm[-6:] if nm[-6:].isdigit() else ''
        sub = mp.get(c)
        if sub:
            nit = insert_after_board(it, sub)
            if nit != it or 'subIndustry' not in it:
                changed += 1
            new_arr.append(nit)
        else:
            missing += 1
            new_arr.append(it)
    d[key] = new_arr
    with open(p, 'w', encoding='utf-8') as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    return changed, missing


def main():
    args = set(sys.argv[1:])
    apply_ = '--apply' in args
    offline = '--offline' in args

    mp = load_map()
    codes = collect_codes()
    miss = [c for c in codes if c not in mp]
    print('信号源去重股票数: %d ｜ 缓存已有: %d ｜ 待抓取: %d' % (len(codes), len(codes) - len(miss), len(miss)))

    if miss and not offline:
        t0 = time.time()
        ok = 0
        for i in range(0, len(miss), BATCH_SIZE):
            chunk = miss[i:i + BATCH_SIZE]
            got = fetch_batch(chunk)
            ok += len(chunk)
            mp.update(got)
            print('  批次 %d~%d/%d 返回 %d 条 (%.1fs)'
                  % (i + 1, min(i + BATCH_SIZE, len(miss)), len(miss), len(got), time.time() - t0))
            time.sleep(0.35)
        print('抓取完成: 命中 %d / %d，耗时 %.1fs' % (len([c for c in miss if c in mp]), len(miss), time.time() - t0))
        save_map(mp)
    elif miss and offline:
        print('离线模式：跳过 %d 个未缓存代码' % len(miss))

    resolved = sum(1 for c in codes if c in mp)
    print('细分行业覆盖: %d / %d (%.1f%%)' % (resolved, len(codes), 100.0 * resolved / max(1, len(codes))))
    sample = [(c, mp[c]) for c in codes[:8] if c in mp]
    print('样例:', sample)

    if not apply_:
        print('（预览模式，未写文件；加 --apply 回填）')
        return

    for fn, key in TARGETS:
        ch, ms = apply_to_file(fn, key, mp)
        print('回填 %-26s %-7s 更新 %3d 只，缺细分行业 %d 只' % (fn, key, ch, ms))
    print('完成。')


if __name__ == '__main__':
    main()
