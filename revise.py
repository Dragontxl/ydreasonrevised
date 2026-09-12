#!/usr/bin/env python3
"""盘后 yd_reason 精修流程

环境变量：
  R2_ACCOUNT_ID          Cloudflare 账户 ID
  R2_ACCESS_KEY_ID       R2 S3 Access Key
  R2_SECRET_ACCESS_KEY   R2 S3 Secret Key
  AGNES_API_KEY          LLM 主密钥
  AGNES_API_KEY_BACKUP   LLM 备用密钥
  CF_ZONE_ID             Cloudflare Zone ID (purge 需要)
  CF_API_TOKEN           Cloudflare API Token (purge 需要)
  CDN_BASE               CDN 基础 URL (默认 https://ashare.osschina.site)
  DATE                   交易日期 (默认当天 YYYY-MM-DD)
"""
import os, csv, json, io, datetime, time
import boto3, openpyxl, requests

# ─── 配置 ───────────────────────────────────────────────
DATE = os.environ.get('DATE') or datetime.datetime.now(
    datetime.timezone(datetime.timedelta(hours=8))
).strftime('%Y-%m-%d')
R2_BUCKET = 'ashare'
R2_ENDPOINT = f'https://{os.environ["R2_ACCOUNT_ID"]}.r2.cloudflarestorage.com'
AGNES_URL = 'https://api.agnes-ai.cn/v1/chat/completions'
AGNES_MODEL = 'agnes-3.0-flash'
API_KEYS = [k for k in [os.environ.get('AGNES_API_KEY'), os.environ.get('AGNES_API_KEY_BACKUP')] if k]
CDN_BASE = os.environ.get('CDN_BASE', 'https://ashare.ldragon.xyz')

# S3 客户端（boto3）
s3 = boto3.client('s3', endpoint_url=R2_ENDPOINT,
    aws_access_key_id=os.environ['R2_ACCESS_KEY_ID'],
    aws_secret_access_key=os.environ['R2_SECRET_ACCESS_KEY'])


# ─── R2 读写 ─────────────────────────────────────────────

def r2_get(key):
    try:
        return s3.get_object(Bucket=R2_BUCKET, Key=key)['Body'].read()
    except s3.exceptions.ClientError as e:
        if e.response['Error']['Code'] in ('NoSuchKey', '404'):
            return None
        raise


def r2_put(key, data, ct='text/csv; charset=utf-8'):
    s3.put_object(Bucket=R2_BUCKET, Key=key, Body=data, ContentType=ct)
    print(f'  ✅ s3://{R2_BUCKET}/{key} ({len(data)} bytes)')


# ─── CDN Purge ────────────────────────────────────────────

def purge_cdn(urls):
    """调 Cloudflare Purge API 清除 CDN 缓存"""
    zone_id = os.environ.get('CF_ZONE_ID')
    api_token = os.environ.get('CF_API_TOKEN')
    if not zone_id or not api_token:
        print('  ⚠️ CF_ZONE_ID/CF_API_TOKEN 未配置，跳过 purge')
        return
    for i in range(0, len(urls), 30):
        batch = urls[i:i+30]
        try:
            r = requests.delete(
                f'https://api.cloudflare.com/client/v4/zones/{zone_id}/purge_cache',
                headers={'Authorization': f'Bearer {api_token}', 'Content-Type': 'application/json'},
                data=json.dumps({'files': batch}),
                timeout=30)
            if r.status_code == 200 and r.json().get('success'):
                print(f'  🗑️  Purged {len(batch)} URLs')
            else:
                print(f'  ⚠️ Purge 失败: {r.status_code} {r.text[:200]}')
        except Exception as e:
            print(f'  ⚠️ Purge 异常: {e}')


# ─── LLM 客户端（双 key 并发） ─────────────────────────

def call_llm(prompt, max_retries=2, timeout=30):
    """调用 Agnes，双 key 轮询 + 重试"""
    for key in API_KEYS:
        for attempt in range(max_retries):
            try:
                r = requests.post(AGNES_URL,
                    headers={'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'},
                    json={'model': AGNES_MODEL, 'messages': [{'role': 'user', 'content': prompt}],
                          'max_tokens': 300, 'temperature': 0.3},
                    timeout=timeout)
                if r.status_code == 200:
                    return r.json()['choices'][0]['message']['content'].strip()
                if r.status_code in (401, 429):
                    print(f'    ⚠️ key 限流/失效，切换下一个')
                    break
            except Exception as e:
                print(f'    ⚠️ LLM 重试 ({attempt+1}): {e}')
                time.sleep(2)
    return None


# ─── jiuyan xlsx 加载（合并去重） ────────────────────────

def load_jiuyan(date):
    """下载 jiuyan xlsx，返回 dict: code → {name, boards, items[{board,title,content}]}"""
    data = r2_get(f'yd_reason/yd_jiuyan/{date}_yd_jiuyan.xlsx')
    if data is None:
        print('  ⚠️ R2 无 jiuyan xlsx，降级跳过精简')
        return {}

    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True)
    stocks = {}
    for sheet_name in wb.sheetnames:
        if sheet_name in ('板块汇总', '所有个股汇总'):
            continue
        rows = list(wb[sheet_name].iter_rows(values_only=True))
        if len(rows) < 2:
            continue
        for row in rows[1:]:
            if len(row) < 8:
                continue
            code = str(row[2] or '').strip().zfill(6)
            name = str(row[1] or '').strip()
            boards_str = str(row[4] or '').strip()
            title = str(row[7] or '').strip() if len(row) > 7 else ''
            content = str(row[8] or '').strip() if len(row) > 8 else ''
            if not code or code == '000000':
                continue
            if code not in stocks:
                stocks[code] = {'name': name, 'boards': boards_str, 'items': []}
            stocks[code]['items'].append({'board': sheet_name, 'title': title, 'content': content})
    wb.close()
    return stocks


# ─── LLM 精简 ────────────────────────────────────────────

def llm_condense(name, code, content):
    prompt = f"""将以下股票异动解析精简为涨停原因摘要（60-100字）。
股票：{name}（{code}）
---
{content}
---
要求：保留核心催化剂/逻辑链，去除冗余。直接输出文本。"""
    return call_llm(prompt)


def build_revised(panzh_data, jiuyan_stocks):
    """panzh → revised：jiuyan 有则 LLM 精简替换涨停原因列，无则保持原值"""
    reader = csv.reader(io.StringIO(panzh_data.decode('utf-8-sig')))
    next(reader)  # 跳过表头

    revised = []
    for row in reader:
        if len(row) < 4:
            continue
        code, name, concept, reason = row[0].strip(), row[1].strip(), row[2].strip(), row[3].strip()
        boards = row[4].strip() if len(row) > 4 else ''

        if code not in jiuyan_stocks or not jiuyan_stocks[code]['items']:
            revised.append({'code': code, 'name': name, 'concept': concept, 'reason': reason, 'boards': boards})
            continue

        # 合并去重所有板块的详细内容
        all_contents = list(dict.fromkeys(
            item['content'] for item in jiuyan_stocks[code]['items'] if item['content']
        ))
        combined = '\n'.join(all_contents)
        if not combined.strip():
            revised.append({'code': code, 'name': name, 'concept': concept, 'reason': reason, 'boards': boards})
            continue

        # LLM 精简
        condensed = llm_condense(name, code, combined)
        revised.append({'code': code, 'name': name, 'concept': concept,
                        'reason': condensed or reason, 'boards': boards})

    return revised


def serialize_revised(revised):
    out = io.StringIO()
    w = csv.writer(out, lineterminator='\r\n')
    w.writerow(['股票代码', '股票名称', '概念', '涨停原因', '连板'])
    for s in revised:
        w.writerow([s['code'], s['name'], s['concept'], s['reason'], s['boards']])
    return ('\ufeff' + out.getvalue()).encode('utf-8')


# ─── master 更新（仅 panzh 命中股票） ─────────────────────

class MasterState:
    def __init__(self, csv_data):
        self.rows, self.header, self.by_code, self.by_name = [], [], {}, {}
        if csv_data:
            reader = csv.reader(io.StringIO(csv_data.decode('utf-8-sig')))
            self.header = next(reader, [])
            for i, row in enumerate(reader):
                self.rows.append(row)
                if len(row) > 20 and row[20].strip():
                    self.by_code[row[20].strip().zfill(6)] = i
                if row and row[0].strip():
                    self.by_name[row[0].strip()] = i

    def set_cell(self, ri, col, val):
        r = self.rows[ri]
        while len(r) <= col:
            r.append('')
        r[col] = val

    def append_row(self, cells):
        last = max((i for i, r in enumerate(self.rows) if any(c.strip() for c in r)), default=-1)
        idx = last + 1
        while len(self.rows) <= idx:
            self.rows.append([])
        self.rows[idx] = cells
        return idx

    def serialize(self):
        out = io.StringIO()
        w = csv.writer(out, lineterminator='\r\n')
        w.writerow(self.header)
        for r in self.rows:
            w.writerow(r)
        return ('\ufeff' + out.getvalue()).encode('utf-8')


def update_master(master_csv_data, revised_stocks, date):
    """更新 master：仅处理 revised 中的股票，其余不变"""
    master = MasterState(master_csv_data)

    for stock in revised_stocks:
        code, name, reason = stock['code'], stock['name'], stock['reason']
        row_idx = master.by_code.get(code) or master.by_name.get(name)

        if row_idx is not None:
            # 已有：替换 C 列（涨停原因） + 刷新 V/W/X/B 列
            master.set_cell(row_idx, 2, reason)
        else:
            # 新增：追加 U/A/C 列
            cells = [''] * 30
            cells[0] = name
            cells[2] = reason
            cells[20] = code
            row_idx = master.append_row(cells)

        # LLM 提取关键词 → V/W/X... + B 列
        keywords = extract_keywords(reason, date, is_shouban(stock))
        for ki, kw in enumerate(keywords):
            master.set_cell(row_idx, 21 + ki, kw)
        # 清除旧的多余关键词
        r = master.rows[row_idx]
        clear_from = 21 + len(keywords)
        while clear_from < len(r) and r[clear_from].strip():
            r[clear_from] = ''
            clear_from += 1
        master.set_cell(row_idx, 1, '+'.join(keywords))

        # revised 概念列 = V 列
        if keywords:
            stock['concept'] = keywords[0]

    return master


def is_shouban(stock):
    b = stock.get('boards', '')
    return '首' in b or b.startswith('1')


# ─── 关键词提取 ──────────────────────────────────────────

def build_keyword_prompt(reason, date, is_shouban_flag):
    boards_data = r2_get('boards/boards.txt')
    boards_list = '\n'.join(sorted(
        set(boards_data.decode('utf-8-sig').splitlines()) if boards_data else []
    ))
    shouban_note = (f'当前日期：{date}。该股票是首板。'
        f'如果首条关键词为"公告"，验证公告日期是否为{date}。'
        f'若非今日公告，从内容提取意义关键词（如"芯片""算力"）而非用"公告"。'
        if is_shouban_flag else '')
    return f"""从涨停原因提取概念关键词（每条1个，优先匹配标准概念）。

涨停原因：{reason}
标准概念：{boards_list}

规则：
1. 原因以、，。；分隔为多条，每条提取1个关键词
2. 优先匹配标准概念列表
3. 相同关键词合并
4. 首条含"公告"→关键词取"公告"
5. {shouban_note}
6. 输出 JSON 数组，如 ["公告","芯片"]"""


def extract_keywords(reason, date, is_shouban_flag):
    prompt = build_keyword_prompt(reason, date, is_shouban_flag)
    result = call_llm(prompt)
    if result:
        try:
            kws = json.loads(result)
            seen = set()
            return [k for k in kws if k not in seen and not seen.add(k)]
        except Exception:
            pass
    return [reason[:10]] if reason else []


# ─── pub.csv 生成（仅 ABC 三列） ─────────────────────────

def generate_pub_csv(master):
    """从 master 提取 ABC 三列生成对外发布版"""
    out = io.StringIO()
    w = csv.writer(out, lineterminator='\r\n')
    w.writerow(['股票名称', '异动原因', '涨停原因'])
    for row in master.rows:
        if not row or not any(c.strip() for c in row):
            continue
        name = row[0].strip() if len(row) > 0 else ''
        reason_b = row[1].strip() if len(row) > 1 else ''
        reason_c = row[2].strip() if len(row) > 2 else ''
        if name:
            w.writerow([name, reason_b, reason_c])
    return ('\ufeff' + out.getvalue()).encode('utf-8')


# ─── 主流程 ──────────────────────────────────────────────

def main():
    print(f'[盘后精修] 日期: {DATE}')

    # 交易日检查
    panzh_key = f'yd_reason/yd_reason_today/{DATE}_yd_reason_today_panzh.csv'
    panzh_data = r2_get(panzh_key)
    if panzh_data is None:
        print('⚠️ 无 panzh 文件，非交易日或采集未运行，跳过')
        return

    print('① 下载 jiuyan xlsx...')
    jiuyan = load_jiuyan(DATE)
    print(f'   {len(jiuyan)} 只个股')

    print('② panzh → revised（jiuyan LLM 精简）...')
    revised = build_revised(panzh_data, jiuyan)
    print(f'   {len(revised)} 只')

    print('③ 更新 master yd_reason.csv（仅 panzh 命中股票）...')
    master_data = r2_get('yd_reason/yd_reason.csv') or b''
    updated_master = update_master(master_data, revised, DATE)

    print('④ 生成 yd_reason_pub.csv（仅 ABC 三列）...')
    pub_csv = generate_pub_csv(updated_master)

    print('⑤ 上传 R2...')
    r2_put(f'yd_reason/revised/{DATE}_yd_reason_today_revised.csv',
           serialize_revised(revised))
    r2_put('yd_reason/yd_reason.csv', updated_master.serialize())
    r2_put(f'yd_reason/{DATE}_yd_reason.csv', updated_master.serialize())
    r2_put(f'yd_reason/{DATE}_yd_reason_pub.csv', pub_csv)

    # Purge CDN 缓存（master + boards + match）
    print('⑥ Purge CDN 缓存...')
    purge_cdn([
        f'{CDN_BASE}/yd_reason/yd_reason.csv',
        f'{CDN_BASE}/boards/boards.txt',
        f'{CDN_BASE}/boards/match.txt',
    ])

    print('[盘后精修] 完成 ✅')


if __name__ == '__main__':
    main()
