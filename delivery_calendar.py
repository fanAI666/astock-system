# -*- coding: utf-8 -*-
"""每月交割日窗口提示（双口径 · 仅提示，不干预评分/信号）

规则口径（用户确认 2026-12-23）：
  1) 股指期货交割日：中金所 IF/IH/IC/IM 当月合约到期日 = 每月第三个星期五
  2) ETF/股指期权到期日：每月第四个星期三（50ETF/300ETF/500ETF/创业板ETF 期权等）
  遇交易所休市日顺延至下一交易日。
  提示窗口：交割日/到期日前 2 个交易日 ~ 后 1 个交易日（含两端）。
  约束强度：仅提示，不改动选股评分、达标阈值与交易信号。

用法：
  python delivery_calendar.py                       # 今天：文本摘要
  python delivery_calendar.py --date 2026-12-23     # 指定日期
  python delivery_calendar.py --md                  # 窗口内输出可直接插入简报的 Markdown 风险提示
  python delivery_calendar.py --json                # 结构化 JSON（供脚本消费）
  python delivery_calendar.py --months 6            # 列出未来 6 个月交割日历

休市日依据：上交所 2026 年部分节假日休市安排（上证公告〔2025〕45号）；
2027 年按国务院办公厅 2026-11-05 放假通知推导，以交易所年度公告为准。
"""
import argparse
import calendar
import datetime as dt
import json

# 工作日休市日（周末无需列出，is_trading_day 自动排除）
HOLIDAYS = {
    # 2026（上交所官方公告）
    '2026-01-01', '2026-01-02',
    '2026-02-16', '2026-02-17', '2026-02-18', '2026-02-19',
    '2026-02-20', '2026-02-23',
    '2026-04-06',
    '2026-05-01', '2026-05-04', '2026-05-05',
    '2026-06-19',
    '2026-09-25',
    '2026-10-01', '2026-10-02', '2026-10-05', '2026-10-06', '2026-10-07',
    # 2027（按国务院 2026-11-05 放假通知推导，交易所公告发布后请复核）
    '2027-01-01',
    '2027-02-05', '2027-02-08', '2027-02-09', '2027-02-10',
    '2027-02-11', '2027-02-12',
    '2027-04-05',
    '2027-05-03', '2027-05-04', '2027-05-05',
    '2027-06-09',
    '2027-09-15',
    '2027-10-01', '2027-10-04', '2027-10-05', '2027-10-06', '2027-10-07',
}

WINDOW_BEFORE = 2
WINDOW_AFTER = 1

TYPES = [
    ('futures', '股指期货交割日', 'IF/IH/IC/IM 当月合约到期（每月第三个星期五）', 4, 3),
    ('options', 'ETF/股指期权到期日', '50ETF/300ETF/500ETF/创业板ETF 期权到期（每月第四个星期三）', 2, 4),
]


def is_trading_day(d):
    return d.weekday() < 5 and d.strftime('%Y-%m-%d') not in HOLIDAYS


def next_trading_day(d):
    while not is_trading_day(d):
        d += dt.timedelta(days=1)
    return d


def prev_trading_day(d):
    while not is_trading_day(d):
        d -= dt.timedelta(days=1)
    return d


def shift_trading_days(d, n):
    """按交易日偏移 n 天（n>0 向后，n<0 向前）。"""
    step = 1 if n > 0 else -1
    for _ in range(abs(n)):
        d += dt.timedelta(days=step)
        d = next_trading_day(d) if step > 0 else prev_trading_day(d)
    return d


def nth_weekday_of_month(year, month, weekday, n):
    """第 n 个指定星期几（weekday: 周一=0 … 周日=6）。"""
    first = dt.date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + dt.timedelta(days=offset + 7 * (n - 1))


def month_deliveries(year, month):
    """返回当月两个交割/到期日（已按休市顺延）。"""
    out = []
    for key, label, desc, wd, nth in TYPES:
        nominal = nth_weekday_of_month(year, month, wd, nth)
        actual = next_trading_day(nominal)
        out.append({
            'key': key, 'label': label, 'desc': desc,
            'nominal': nominal.isoformat(), 'date': actual.isoformat(),
            'postponed': actual != nominal,
            'window_start': shift_trading_days(actual, -WINDOW_BEFORE).isoformat(),
            'window_end': shift_trading_days(actual, WINDOW_AFTER).isoformat(),
        })
    return out


def evaluate(ref=None):
    """评估指定日期是否落在任一交割日提示窗口内。"""
    if ref is None:
        ref = dt.date.today()
    elif isinstance(ref, str):
        ref = dt.date.fromisoformat(ref)
    base = prev_trading_day(ref) if not is_trading_day(ref) else ref

    hits = []
    months = [(base.year, base.month)]
    months.append((base.year + 1, 1) if base.month == 12 else (base.year, base.month + 1))
    months.append((base.year - 1, 12) if base.month == 1 else (base.year, base.month - 1))
    for y, m in months:
        try:
            items = month_deliveries(y, m)
        except (ValueError, calendar.IllegalMonthError):
            continue
        for it in items:
            if it['window_start'] <= base.isoformat() <= it['window_end']:
                target = dt.date.fromisoformat(it['date'])
                if base == target:
                    pos, offset = '交割/到期当日', 0
                else:
                    step = 1 if base < target else -1
                    n, cur = 0, base
                    while cur != target and n < 10:
                        cur = shift_trading_days(cur, step)
                        n += 1
                    offset = -n if step > 0 else n
                    desc = '前' if step > 0 else '后'
                    pos = '交割/到期%s %d 个交易日' % (desc, n)
                hit = dict(it)
                hit.update(position=pos, offset=offset, month=f'{y}-{m:02d}')
                hits.append(hit)
    hits.sort(key=lambda x: (x['date'], x['key']))

    # 最近两个待观察/刚过去的交割日（供看板展示）
    upcoming = []
    y, m = base.year, base.month
    for _ in range(4):
        for it in month_deliveries(y, m):
            if it['date'] >= base.isoformat():
                upcoming.append(it)
        m += 1
        if m > 12:
            m, y = 1, y + 1
        if len(upcoming) >= 2:
            break
    upcoming = upcoming[:2]

    return {
        'date': ref.isoformat(),
        'baseTradingDay': base.isoformat(),
        'inWindow': bool(hits),
        'rule': '股指期货交割日(每月第三个周五) + ETF/股指期权到期日(每月第四个周三)，遇休市顺延；前2~后1交易日仅提示',
        'windowBefore': WINDOW_BEFORE,
        'windowAfter': WINDOW_AFTER,
        'hits': hits,
        'upcoming': upcoming,
    }


def to_md(res):
    """生成可直接插入每日盘后简报「风险提示」章节的一行 Markdown。"""
    if not res['inWindow']:
        return ''
    parts = []
    for h in res['hits']:
        win = f"{h['window_start'][5:]}～{h['window_end'][5:]}"
        extra = '（遇休市顺延）' if h['postponed'] else ''
        parts.append(f"{h['label']} {h['date']}（{h['position']}，窗口 {win}{extra}）")
    return ('- ⚠️ **每月交割日窗口提示**：今日处于 ' + '；'.join(parts)
            + '。集中到期与移仓换月期间，尾盘波动、期现基差及成分股成交可能放大；'
            '本规则仅作风险提示，不改动选股评分与信号，建议控制仓位、严格执行止损、避免临近交割追高。')


def to_text(res):
    if res['inWindow']:
        head = '⚠️ 处于交割日提示窗口（基准交易日 %s）' % res['baseTradingDay']
        body = '\n'.join('  • %s：%s，名义日 %s，窗口 %s～%s，%s' % (
            h['label'], h['date'], h['nominal'],
            h['window_start'], h['window_end'], h['position']) for h in res['hits'])
    else:
        head = '✅ 不在交割日提示窗口（基准交易日 %s）' % res['baseTradingDay']
        body = ''
    up = '\n'.join('  → 下一%s：%s（窗口 %s～%s）' % (
        u['label'], u['date'], u['window_start'], u['window_end']) for u in res['upcoming'])
    return '\n'.join([head, body, up]).strip()


def main():
    ap = argparse.ArgumentParser(description='每月交割日窗口提示')
    ap.add_argument('--date', default=None, help='基准日期 YYYY-MM-DD（默认今天）')
    ap.add_argument('--json', action='store_true', help='输出结构化 JSON')
    ap.add_argument('--md', action='store_true', help='仅窗口内输出简报用 Markdown 行')
    ap.add_argument('--text', action='store_true', help='输出纯文本摘要（默认）')
    ap.add_argument('--months', type=int, default=0, help='列出未来 N 个月交割日历')
    args = ap.parse_args()

    if args.months > 0:
        base = dt.date.fromisoformat(args.date) if args.date else dt.date.today()
        y, m = base.year, base.month
        rows = []
        for _ in range(args.months):
            for it in month_deliveries(y, m):
                rows.append({'month': f'{y}-{m:02d}', **it})
            m += 1
            if m > 12:
                m, y = 1, y + 1
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return

    res = evaluate(args.date)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.md:
        line = to_md(res)
        if line:
            print(line)
    else:
        print(to_text(res))


if __name__ == '__main__':
    main()
