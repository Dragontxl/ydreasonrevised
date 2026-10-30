#!/usr/bin/env python3
"""对账 / dry-run 报告：给定 master 快照 + 当日 revised，预览 C/B 会如何变化。

- 不写 R2、不发通知、不改任何文件（除 out/ 报告）
- 默认不调用 LLM（--llm 才调用）；LLM 不可用时按相似度兜底
- 用法：
    python scripts/dryrun_report.py \
        backup/2026-10-30_master_before.csv \
        backup/2026-10-30_revised.csv \
        --date 2026-10-30
"""
import argparse
import csv
import importlib.util
import io
import os
import sys
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_revise():
    os.environ.setdefault('R2_ACCOUNT_ID', 'dummy')
    os.environ.setdefault('R2_ACCESS_KEY_ID', 'dummy')
    os.environ.setdefault('R2_SECRET_ACCESS_KEY', 'dummy')
    spec = importlib.util.spec_from_file_location('revise', os.path.join(ROOT, 'revise.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def fetch_text(name):
    url = f'https://ashare.ldragon.xyz/boards/{name}'
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        return urllib.request.urlopen(req, timeout=15).read().decode('utf-8-sig')
    except Exception as e:
        print(f'  ⚠️ 读取 {name} 失败: {e}', flush=True)
        return ''


def load_vocab(rev):
    boards = {l.strip() for l in fetch_text('boards.txt').splitlines() if l.strip()}
    entries = []
    for line in fetch_text('conceptmatch.txt').splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        sep = '：' if '：' in line else (':' if ':' in line else None)
        if not sep:
            continue
        kw, meanings = line.split(sep, 1)
        entries.append({'keyword': kw.strip(),
                        'meanings': [m.strip() for m in meanings.replace('，', ',').split(',') if m.strip()]})
    rev.get_boards_list_set = lambda: boards
    rev.get_conceptmatch = lambda: entries
    return boards, entries


def preview_keywords(rev, reason, concept):
    """规则兜底预览（真实运行时 LLM 成功会在此基础上更丰富）。"""
    kws = rev.fallback_keywords(reason, concept)
    kws = [rev.clean_keyword_token(k) for k in kws]
    kws = [k for k in kws if k]
    if concept and rev.is_valid_concept(concept):
        kws = [k for k in kws if not rev._is_same_concept(k, concept)]
        kws = [concept] + kws
    kws = list(dict.fromkeys(kws))
    return '+'.join(kws)


def load_revised(path):
    raw = open(path, 'rb').read().decode('utf-8-sig')
    rows = list(csv.reader(io.StringIO(raw)))
    header, data = rows[0], rows[1:]
    out = []
    for r in data:
        if len(r) < 4:
            continue
        out.append({'code': r[0].strip(), 'name': r[1].strip(), 'concept': r[2].strip(),
                    'reason': r[3].strip(), 'boards': r[4].strip() if len(r) > 4 else ''})
    return header, out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('master')
    ap.add_argument('revised')
    ap.add_argument('--date', default='')
    ap.add_argument('--llm', action='store_true', help='允许调用 LLM（默认关闭）')
    ap.add_argument('--limit', type=int, default=20, help='控制台展示条数')
    args = ap.parse_args()

    rev = load_revise()
    if not args.llm:
        rev.call_llm = lambda *a, **k: None
    boards, _ = load_vocab(rev)

    master_bytes = open(args.master, 'rb').read()
    master = rev.MasterState(master_bytes)
    _, revised = load_revised(args.revised)

    results = []
    for s in revised:
        code = s['code'].split('.')[0].zfill(6)
        idx = rev.find_master_row(master, code, s['name'])
        if idx is None:
            results.append({'code': code, 'name': s['name'], 'master_name': '',
                            'action': '新增', 'c_before': '', 'c_after': rev.format_numbered_reason(s['reason']),
                            'b_before': '', 'b_after': preview_keywords(rev, s['reason'], s['concept']),
                            'note': 'master 无此股票'})
            continue
        row = master.rows[idx]
        c_before = row[2] if len(row) > 2 else ''
        b_before = row[1] if len(row) > 1 else ''
        update = rev.decide_update(c_before, s['reason'], s['name'], code)
        format_only = bool(update
                           and rev.normalize_reason_lines(c_before) == rev.normalize_reason_lines(s['reason'])
                           and not rev.is_numbered(c_before))
        c_after = rev.format_numbered_reason(s['reason']) if update else c_before
        b_after = preview_keywords(rev, s['reason'], s['concept']) if (update and not format_only) else b_before
        if format_only:
            action, note = '补序号', '内容相同但 master 不合规（B/V 不动）'
        elif update:
            action, note = '更新', ''
        else:
            action, note = '不变', ''
        # 与运行时一致的保护：低信息单词 / 兜底词数少于老 B → 保留老 B/V
        if update and not format_only and b_before:
            prev = [x for x in b_after.split('+') if x] if b_after else []
            old_count = len([x for x in b_before.split('+') if x])
            weak_single = len(prev) == 1 and rev.is_weak_keyword(prev[0])
            fallback_loss = len(prev) < old_count
            if weak_single or fallback_loss:
                b_after = b_before
                note = (note + '；' if note else '') + (
                    '新结果仅低信息词，保留原 B/V' if weak_single else '兜底词数变少，保留原 B/V')
        results.append({'code': code, 'name': s['name'],
                        'master_name': (row[0] if row else '').strip(),
                        'action': action, 'c_before': c_before, 'c_after': c_after,
                        'b_before': b_before, 'b_after': b_after, 'note': note})

    # 汇总
    from collections import Counter
    cnt = Counter(r['action'] for r in results)
    print(f'日期: {args.date or "(未指定)"}  股票数: {len(results)}')
    print('动作统计:', dict(cnt))
    if rev.MASTER_CONFLICTS:
        print(f"⚠️ 代码/名称冲突: {len(rev.MASTER_CONFLICTS)} 例")
        for c in rev.MASTER_CONFLICTS[:5]:
            print(f"   {c['code']} revised={c['revised']} master={c['master']} row={c['row']}")
    print()

    show = [r for r in results if r['action'] != '不变'][:args.limit]
    print(f'--- 将变更的前 {len(show)} 只 ---')
    for r in show:
        print(f"[{r['action']}] {r['code']} {r['name']}")
        if r['action'] == '新增':
            print(f"   C: (空) -> {r['c_after']}")
            print(f"   B: (空) -> {r['b_after']}")
        else:
            if r['c_before'] != r['c_after']:
                print(f"   C-: {r['c_before'][:100]}")
                print(f"   C+: {r['c_after'][:100]}")
            if r['b_before'] != r['b_after']:
                print(f"   B-: {r['b_before']}")
                print(f"   B+: {r['b_after']}  (规则兜底预览)")
        if r['note']:
            print(f"   注: {r['note']}")

    # 存量 C 合规率模拟
    total_c = [r for r in master.rows if len(r) > 2 and r[2].strip()]
    ok_before = sum(1 for r in total_c if rev.is_numbered(r[2]))
    ok_after = 0
    rev_codes = {r['code'] for r in results}
    for r in master.rows:
        if len(r) > 2 and r[2].strip():
            ok_after += 1 if rev.is_numbered(r[2]) else 0
    print()
    print(f'存量 C 合规率(当前): {ok_before}/{len(total_c)} = {ok_before / len(total_c) * 100:.1f}%')

    outdir = os.path.join(ROOT, 'out')
    os.makedirs(outdir, exist_ok=True)
    out_path = os.path.join(outdir, f"dryrun_{args.date or 'latest'}.csv")
    with open(out_path, 'w', newline='', encoding='utf-8-sig') as f:
        w = csv.writer(f)
        w.writerow(['action', 'code', 'name', 'master_name', 'C_before', 'C_after',
                    'B_before', 'B_after_preview', 'note'])
        for r in results:
            w.writerow([r['action'], r['code'], r['name'], r['master_name'],
                        r['c_before'], r['c_after'], r['b_before'], r['b_after'], r['note']])
    print(f'报告已写入: {out_path}')


if __name__ == '__main__':
    main()
