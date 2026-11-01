#!/usr/bin/env python3
"""master yd_reason.csv 存量批量修复（离线预览 / 可选推送）。

修复内容：
  1. 表头：把 pandas 导出的 Unnamed: N 换成规范列名（列数/顺序不变，下游按位置读取不受影响）
  2. 碎片行：无代码、无名称、行内只有一条被截断的原因 → 删除
  3. 代码：去掉 .SS/.SZ/.SH/.BJ 后缀；个别错码按 CODE_FIXES 修正；000000 置空
  4. C 列：补齐 1、2、3 序号并去掉首尾引号（内容不改）
  5. B 列：剔除“其他/其它/ST板块”；剥空后若 C 有内容则用规则兜底补关键词

用法：
    python scripts/repair_master.py backup/2026-10-30_master_before.csv            # 只预览
    python scripts/repair_master.py <master.csv> --write                          # 写 out/repair_<name>.csv
默认不联网；B 列补词需要 boards/conceptmatch 词表，缺失时跳过补词。
"""
import argparse
import csv
import importlib.util
import io
import os
import re
import sys
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CANON_HEADER = (
    ['股票名称', '异动原因', '涨停原因', '更新日期']
    + [''] * 16
    + ['stock_code']
    + ['概念关键词1', '概念关键词2', '概念关键词3', '概念关键词4', '概念关键词5']
    + [''] * 6
)

# 明确的人工核对过的错码（名称 → 正确代码）
CODE_FIXES = {
    '康恩贝': '600572',
}

CODE_SUFFIXES = ('.SS', '.SZ', '.SH', '.BJ')
JUNK_NAMES = {'', '1', '2', '3', '4', '5'}
VALID_CODE = re.compile(r'^(000|001|002|003|300|301|600|601|603|605|688|689|430|8[3-9]\d|87\d|92\d|200|900)')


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
        print(f'  ⚠️ 读取 {name} 失败: {e}（跳过 B 补词）', flush=True)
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
    if boards:
        rev.get_boards_list_set = lambda: boards
    if entries:
        rev.get_conceptmatch = lambda: entries
    return boards, entries


def normalize_code(raw):
    code = (raw or '').strip()
    for suf in CODE_SUFFIXES:
        if code.upper().endswith(suf):
            code = code[: -len(suf)]
            break
    return code.strip()


def is_junk_row(row):
    name = row[0].strip() if row else ''
    b = row[1].strip() if len(row) > 1 else ''
    c = row[2].strip() if len(row) > 2 else ''
    code = normalize_code(row[20] if len(row) > 20 else '')
    if name not in JUNK_NAMES or b:
        return False
    if re.fullmatch(r'\d{6}', code):
        return False
    # 碎片行：C 为空但第 20 列塞进了“2、…”，或 C 本身是“2、…”
    tail = row[20].strip() if len(row) > 20 else ''
    if (not c and tail[:2] in ('1、', '2、', '3、')) or c[:2] in ('1、', '2、', '3、'):
        return True
    # 空壳行：除非法代码外全空
    rest = [x.strip() for i, x in enumerate(row) if i != 20]
    return not any(rest)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('master')
    ap.add_argument('--write', action='store_true', help='写出 out/repair_*.csv')
    ap.add_argument('--no-vocab', action='store_true', help='不联网取词表（不补 B 词）')
    ap.add_argument('--limit', type=int, default=10)
    args = ap.parse_args()

    rev = load_revise()
    if not args.no_vocab:
        load_vocab(rev)

    raw = open(args.master, 'rb').read()
    rows = list(csv.reader(io.StringIO(raw.decode('utf-8-sig'))))
    header, data = rows[0], [r for r in rows[1:]]

    stats = {'header': 0, 'junk': [], 'code_suffix': 0, 'code_fix': [], 'code_clear': [],
             'c_fix': [], 'b_banned': [], 'b_filled': [], 'b_empty_left': 0, 'c_skipped': 0}

    # 1) 表头
    if header != CANON_HEADER:
        stats['header'] = 1

    kept = []
    for r in data:
        if is_junk_row(r):
            stats['junk'].append(r[20][:60] if len(r) > 20 else '')
            continue
        kept.append(r)

    for r in kept:
        while len(r) < 32:
            r.append('')
        name = r[0].strip()

        # 2) 代码
        raw_code = r[20].strip()
        code = normalize_code(raw_code)
        if raw_code != code and code:
            stats['code_suffix'] += 1
        if code.isdigit() and 0 < len(code) < 6:
            padded = code.zfill(6)
            if VALID_CODE.match(padded):
                code = padded
                stats['code_zero_pad'] = stats.get('code_zero_pad', 0) + 1
            else:
                stats.setdefault('code_unresolved', []).append((name, raw_code, padded))
        if name in CODE_FIXES and code != CODE_FIXES[name]:
            stats['code_fix'].append((name, raw_code, CODE_FIXES[name]))
            code = CODE_FIXES[name]
        if code in ('000000', '0'):
            stats['code_clear'].append((name, raw_code))
            code = ''
        r[20] = code

        # 3) C 列编号/引号
        c = r[2]
        if c.strip() and not rev.is_numbered(c):
            new_c = rev.format_numbered_reason(c)
            if new_c != c:
                stats['c_fix'].append((name, c[:40], new_c[:40]))
                r[2] = new_c

        # 4) B 列：剔除无效词
        b = r[1].strip()
        if b:
            toks = [t.strip() for t in b.split('+') if t.strip()]
            clean = [t for t in toks if not rev.is_banned_keyword(t)]
            if clean != toks:
                stats['b_banned'].append((name, b, '+'.join(clean)))
                b = '+'.join(clean)
                r[1] = b

        # 5) B 为空但有 C → 规则兜底补词
        if not b and r[2].strip():
            concept = r[21].strip() if len(r) > 21 else ''
            kws = rev.fallback_keywords(r[2], concept) if not args.no_vocab else []
            kws = rev.strip_banned_keywords([rev.clean_keyword_token(k) for k in kws
                                             if k and not rev.is_noise_keyword(k)])
            if concept and rev.is_valid_concept(concept) and not rev.is_banned_keyword(concept):
                kws = [k for k in kws if not rev._is_same_concept(k, concept)]
                kws = [concept] + kws
            kws = list(dict.fromkeys([k for k in kws if k]))
            if kws:
                r[1] = '+'.join(kws)
                stats['b_filled'].append((name, r[1]))
                v_cols = []
                for kw in kws:
                    p = rev.longest_board_prefix(kw)
                    v_cols.append(p if p else kw)
                for i, v in enumerate(v_cols[:5]):
                    r[21 + i] = v
            else:
                stats['b_empty_left'] += 1

    for k, v in stats.items():
        if isinstance(v, list):
            print(f'{k}: {len(v)}')
            for item in v[:args.limit]:
                print('   ', item)
        else:
            print(f'{k}: {v}')

    out = io.StringIO()
    w = csv.writer(out, lineterminator='\r\n')
    w.writerow(CANON_HEADER)
    w.writerows(kept)
    result = ('\ufeff' + out.getvalue()).encode('utf-8')

    if args.write:
        outdir = os.path.join(ROOT, 'out')
        os.makedirs(outdir, exist_ok=True)
        name = os.path.splitext(os.path.basename(args.master))[0]
        path = os.path.join(outdir, f'repair_{name}.csv')
        with open(path, 'wb') as f:
            f.write(result)
        print(f'\n已写入: {path} ({len(result)} bytes)')
    else:
        print('\n(未写文件，加 --write 输出)')


if __name__ == '__main__':
    main()
