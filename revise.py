#!/usr/bin/env python3
"""盘后 yd_reason 精修流程 v3（无 LLM，纯规则）

环境变量：
  R2_ACCOUNT_ID          Cloudflare 账户 ID
  R2_ACCESS_KEY_ID       R2 S3 Access Key
  R2_SECRET_ACCESS_KEY   R2 S3 Secret Key
  CF_ZONE_ID             Cloudflare Zone ID (purge 需要)
  CF_API_TOKEN           Cloudflare API Token (purge 需要)
  CDN_BASE               CDN 基础 URL (默认 https://ashare.ldragon.xyz)
  DATE                   交易日期 (默认当天 YYYY-MM-DD)
  ALERT_SMTP_HOST        SMTP 服务器 (邮件提醒)
  ALERT_SMTP_PORT        SMTP 端口
  ALERT_SMTP_USER        发件人
  ALERT_SMTP_PASS        授权码
  ALERT_TO               收件人
"""
import os, csv, json, io, datetime, time, re, smtplib, sys, threading, difflib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
import requests

# ─── 配置 ───────────────────────────────────────────────
DATE = os.environ.get('DATE') or datetime.datetime.now(
    datetime.timezone(datetime.timedelta(hours=8))
).strftime('%Y-%m-%d')
# analyz_shpan 的 config.YD_REASON_FILENAME_TMPL 用 date8(20261013) 取号，
# 故对齐补一个无横杠版本（R2 上两个 key 都上传，消费方无需改动）
DATE8 = DATE.replace('-', '')
R2_BUCKET = 'ashare'
R2_ENDPOINT = f'https://{os.environ["R2_ACCOUNT_ID"]}.r2.cloudflarestorage.com'
CDN_BASE = os.environ.get('CDN_BASE', 'https://ashare.ldragon.xyz')
DRY_RUN = '--dry-run' in sys.argv

# S3 客户端（延迟初始化，避免模块加载时卡住）
s3 = None

def get_s3():
    global s3
    if s3 is None:
        import boto3
        s3 = boto3.client('s3', endpoint_url=R2_ENDPOINT,
            aws_access_key_id=os.environ['R2_ACCESS_KEY_ID'],
            aws_secret_access_key=os.environ['R2_SECRET_ACCESS_KEY'])
    return s3


# ─── R2 读写 ─────────────────────────────────────────────

def r2_get(key):
    try:
        return get_s3().get_object(Bucket=R2_BUCKET, Key=key)['Body'].read()
    except Exception as e:
        if hasattr(e, 'response') and e.response.get('Error', {}).get('Code') in ('NoSuchKey', '404'):
            return None
        raise


def r2_put(key, data, ct='text/csv; charset=utf-8'):
    if DRY_RUN:
        outdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'out')
        os.makedirs(outdir, exist_ok=True)
        fn = os.path.join(outdir, key.replace('/', '__'))
        with open(fn, 'wb') as f:
            f.write(data)
        print(f'  🧪 [dry-run] {key} -> {fn} ({len(data)} bytes)')
        return
    get_s3().put_object(Bucket=R2_BUCKET, Key=key, Body=data, ContentType=ct)
    print(f'  ✅ s3://{R2_BUCKET}/{key} ({len(data)} bytes)')


# ─── CDN Purge ────────────────────────────────────────────

def purge_cdn(urls):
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


# ─── 邮件提醒 ────────────────────────────────────────────

def send_email(subject, body):
    host = os.environ.get('ALERT_SMTP_HOST')
    port_str = os.environ.get('ALERT_SMTP_PORT', '465').strip()
    port = int(port_str) if port_str else 465
    user = os.environ.get('ALERT_SMTP_USER')
    password = os.environ.get('ALERT_SMTP_PASS')
    to = os.environ.get('ALERT_TO')
    if not all([host, user, password, to]):
        print(f'  ⚠️ SMTP 未配置，跳过邮件提醒')
        return False
    msg = MIMEMultipart()
    msg['From'] = user
    msg['To'] = to
    msg['Subject'] = subject
    msg.attach(MIMEText(body, 'plain', 'utf-8'))
    try:
        with smtplib.SMTP_SSL(host, port, timeout=30) as server:
            server.login(user, password)
            server.sendmail(user, [to], msg.as_string())
        print(f'  📧 邮件已发送: {subject}')
        return True
    except Exception as e:
        print(f'  ⚠️ 邮件发送失败: {e}')
        return False


# ─── 企业微信 webhook ───────────────────────────────────
WECOM_WEBHOOK_URL = os.environ.get('WECOM_WEBHOOK_URL', '').strip()

def send_wecom(text):
    if not WECOM_WEBHOOK_URL:
        print('  ⚠️ WECOM_WEBHOOK_URL 未配置，跳过企业微信通知')
        return
    try:
        payload = {"msgtype": "markdown", "markdown": {"content": text}}
        resp = requests.post(WECOM_WEBHOOK_URL, json=payload, timeout=15)
        result = resp.json()
        if result.get('errcode') != 0:
            print(f'  ⚠️ 企业微信发送失败: {result}')
        else:
            print('  ✅ 企业微信通知已发送')
    except Exception as e:
        print(f'  ⚠️ 企业微信发送异常: {e}')


# ─── boards.txt / conceptmatch.txt 加载 ──────────────────

_boards_set_cache = None
_conceptmatch_cache = None
_conceptmatch_text_cache = None

def get_boards_list_set():
    global _boards_set_cache
    if _boards_set_cache is not None:
        return _boards_set_cache
    data = r2_get('boards/boards.txt')
    _boards_set_cache = set(data.decode('utf-8-sig').splitlines()) if data else set()
    return _boards_set_cache


# ─── boards/match.txt 板块名→概念名校正 ───────────────────



# ─── 涨停原因清洗 / 序号化 ───────────────────────────────

_REASON_NUM_PREFIX = re.compile(r'^\s*(?:[（(]\s*\d{1,2}\s*[）)]|\d{1,2}\s*[、.．,:：)）])\s*')
_QUOTE_CHARS = '"\'`\u201c\u201d\u2018\u2019'


def strip_wrapping_quotes(s):
    """去掉字符串首尾的引号（中英文引号、成对或落单）及首尾空白。"""
    s = (s or '').strip()
    changed = True
    while changed:
        changed = False
        if s and s[0] in _QUOTE_CHARS:
            s = s[1:].lstrip()
            changed = True
        if s and s[-1] in _QUOTE_CHARS:
            s = s[:-1].rstrip()
            changed = True
    return s


def format_numbered_reason(reason):
    """把涨停原因格式化为带序号的多条，拼接进同一个单元格（无换行）。

    - 先去掉每条原因首尾的引号（含落单的空引号）；
    - 以换行分隔为多条原因，去掉已有编号前缀后按 1、2、3、… 重新编号；
    - 只有一条原因时同样带序号（"1、…"）；
    - 多条原因用空格拼接，写入 C 列（涨停原因）同一单元格，不含换行符。
    """
    if not reason:
        return ''
    text = str(reason).replace('\r\n', '\n').replace('\r', '\n')
    items = []
    for line in text.split('\n'):
        core = strip_wrapping_quotes(line)
        core = _REASON_NUM_PREFIX.sub('', core).strip()
        core = strip_wrapping_quotes(core)
        if core:
            items.append(core)
    if not items:
        return ''
    return ' '.join(f'{i}、{item}' for i, item in enumerate(items, 1))


_NUM_LINE = re.compile(r'^(\d{1,2})、')


def normalize_reason_lines(cell):
    """去引号 → 拆行 → 去编号 → 去空白，返回纯内容行列表（用于比较/校验）。"""
    lines = []
    text = str(cell or '').replace('\r\n', '\n').replace('\r', '\n')
    for line in text.split('\n'):
        s = strip_wrapping_quotes(line)
        s = _REASON_NUM_PREFIX.sub('', s).strip()
        s = strip_wrapping_quotes(s)
        if s:
            lines.append(s)
    return lines


def is_numbered(cell):
    """判断单元格是否是规范的 1、2、3、… 单格多行编号（连续且从 1 开始）。"""
    lines = [l.strip() for l in str(cell or '').replace('\r\n', '\n').split('\n') if l.strip()]
    if not lines:
        return False
    for i, line in enumerate(lines, 1):
        m = _NUM_LINE.match(line)
        if not m or int(m.group(1)) != i:
            return False
    return True


def decide_update(master_cell, revised_cell, name='', code=''):
    """是否用 revised 覆盖 master C 列（纯规则，不用 LLM）。

      1. revised 为空 → 不更新
      2. master 为空 → 更新
      3. 规范化后内容相同 → 仅在 master 编号/引号不合规时才重写
      4. 行数不同（多/少一条公告、季报等）→ 直接更新
      5. 行数相同、措辞不同 → difflib 相似度 < 0.90 才更新（保守，避免误改）
    """
    m = normalize_reason_lines(master_cell)
    r = normalize_reason_lines(revised_cell)
    if not r:
        return False
    if not m:
        return True
    if m == r:
        return not is_numbered(master_cell)
    if len(m) != len(r):
        return True
    ratio = difflib.SequenceMatcher(None, '\n'.join(m), '\n'.join(r)).ratio()
    return ratio < 0.90


def build_stocks_from_panzh(panzh_data):
    """panzh.csv → revised_stocks 列表（薄映射，不做 LLM 精简）。

    只做三件事：
    1. 去首尾引号（reason 字段）
    2. 代码归一化（.SS/.SZ 后缀 → 纯 6 位数字）
    3. 跳过 code=000000 或空行

    返回 [{'code','name','concept','reason','boards'}, ...]
    与 panzh.csv 内容基本一致，只是多列 6 位 code。
    """
    stocks = []
    reader = csv.reader(io.StringIO(panzh_data.decode('utf-8-sig')))
    next(reader)  # 跳过表头
    total = 0
    for row in reader:
        if len(row) < 4:
            continue
        total += 1
        raw_code = row[0].strip()
        code_key = raw_code.split('.')[0].zfill(6)
        if not code_key or code_key == '000000':
            continue
        stocks.append({
            'code': code_key,
            'name': row[1].strip(),
            'concept': row[2].strip() if len(row) > 2 else '',
            'reason': strip_wrapping_quotes(row[3]),
            'boards': row[4].strip() if len(row) > 4 else '',
        })
    print(f'   共 {total} 行，有效 {len(stocks)} 只', flush=True)
    return stocks


# ─── master 操作 ─────────────────────────────────────────

class MasterState:
    def __init__(self, csv_data):
        self.rows, self.header, self.by_code, self.by_name = [], [], {}, {}
        self.code_rows = {}
        if csv_data:
            reader = csv.reader(io.StringIO(csv_data.decode('utf-8-sig')))
            self.header = next(reader, [])
            for i, row in enumerate(reader):
                self.rows.append(row)
                if len(row) > 20 and row[20].strip():
                    k = row[20].strip().zfill(6)
                    self.by_code[k] = i
                    self.code_rows.setdefault(k, []).append(i)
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

    def serialize(self, cols=None):
        out = io.StringIO()
        w = csv.writer(out, lineterminator='\r\n')
        if cols is None:
            w.writerow(self.header)
            for r in self.rows:
                w.writerow(r)
        else:
            w.writerow([self.header[i] if i < len(self.header) else '' for i in cols])
            for r in self.rows:
                w.writerow([r[i] if i < len(r) else '' for i in cols])
        return ('\ufeff' + out.getvalue()).encode('utf-8')


# ─── 逐股比较 + 关键词提取 ──────────────────────────────

def add_new_stock(master, stock, date, b_value):
    """新增一只股票到 master：A/C/D/B + stock_code，V 列随后由 extract_v_from_b 写入。"""
    code_key = stock['code'].split('.')[0].zfill(6)
    cells = [''] * len(master.header) if master.header else [''] * 32
    cells[0] = stock['name']
    cells[1] = b_value
    cells[2] = format_numbered_reason(stock['reason'])
    cells[3] = date
    cells[20] = code_key
    return master.append_row(cells)


def is_b_empty(b_value):
    """B 列为空：空白，或只含 +/＋/空格（'+', '++', '＋' 视为空）。"""
    s = (b_value or '').replace('＋', '+').strip()
    if not s:
        return True
    return set(s) == {'+'}


def extract_v_from_b(b_value, concept=''):
    """从 B 列提取概念关键词，写入 V1-V5。

    - 按 +/＋ 拆分
    - 每段优先取 boards.txt 最长前缀；匹配到前缀的写入该前缀
    - 段以 boards 词开头但更长 → 截断成该前缀（保留 V 列的"标签"语义）
    - 段内含 boards 词（不论长短）→ 提取该词
    - 无 + 分隔的长句 → 在整个段内扫描 boards 词（长词优先）
    - 去重；兜底用 panzh concept 列；最多 5 个
    - 绝不写入整句原文
    """
    if not b_value:
        return []
    boards_set = get_boards_list_set()
    if not boards_set:
        return []

    # 最长在前的 boards 列表（用于段内扫描/前缀匹配结果稳定）
    boards_by_len = sorted(boards_set, key=len, reverse=True)

    out = []
    seen = set()

    def _add(kw):
        kw = kw.strip()
        if kw and kw not in seen:
            seen.add(kw)
            out.append(kw)

    for seg in re.split(r'[+＋]', b_value):
        seg = seg.strip()
        if not seg:
            continue
        # 段是否以某个 board 开头（最长优先）
        prefix = ''
        for b in boards_by_len:
            if b and seg.startswith(b) and len(b) > len(prefix):
                prefix = b
        if prefix:
            _add(prefix)
            continue
        # 段内是否含 boards 词（最长优先，子串匹配）
        contained = []
        for b in boards_by_len:
            if len(b) >= 2 and b in seg:
                contained.append(b)
        if contained:
            for b in contained:
                _add(b)
            continue
        # 段内没有 boards 词且不是板 → 若短且像关键词，写入（避免整句）
        # 只在段 ≤ 12 字时保留原文，否则跳过
        if len(seg) <= 12:
            _add(seg)

        if len(out) >= 5:
            break

    if len(out) >= 5:
        return out[:5]

    # 兜底：panzh concept 列
    if concept:
        # concept 也可能是迭代板形式，拆 + 逐词
        best = ''
        for b in boards_by_len:
            if b and concept.startswith(b) and len(b) > len(best):
                best = b
        if best:
            _add(best)
        elif len(concept) <= 12:
            _add(concept)

    return out[:5]


MASTER_CONFLICTS = []
_conflict_lock = threading.Lock()


def find_master_row(master, code_key, name):
    """按代码匹配，并用名称/同名行消歧，避免脏代码把内容写到别的股票。

    - 该代码只有 1 行：直接用它（名称不同视为改名/ST，照常更新）
    - 该代码有多行：只在候选行里按名称找；找不到则退回全局名称匹配
    """
    rows = master.code_rows.get(code_key) if hasattr(master, 'code_rows') else None
    if not rows:
        return master.by_name.get(name.strip())

    def _row_name(i):
        return (master.rows[i][0] if master.rows[i] else '').strip()

    if len(rows) == 1:
        i = rows[0]
        if name.strip() and _row_name(i) != name.strip():
            with _conflict_lock:
                MASTER_CONFLICTS.append({'code': code_key, 'revised': name.strip(),
                                         'master': _row_name(i), 'row': i,
                                         'resolution': 'update-renamed'})
        return i

    cands = [i for i in rows if _row_name(i) == name.strip()]
    if cands:
        cands.sort(key=lambda i: (bool((master.rows[i][2] if len(master.rows[i]) > 2 else '').strip()), i),
                   reverse=True)
        return cands[0]

    with _conflict_lock:
        MASTER_CONFLICTS.append({'code': code_key, 'revised': name.strip(),
                                 'master': ' / '.join(_row_name(i) for i in rows),
                                 'row': rows[-1], 'resolution': 'name-fallback'})
    return master.by_name.get(name.strip())


def _plan_stock(args):
    """单只股票的处理计划（纯规则，不用 LLM）。

    返回 (stock, master_row_idx, use_revised, format_only, b_value)
    - b_value: 本次要写入 B 列的值（新股票 or master B 空 → panzh reason；否则 None 表示不动 B）
    """
    stock, master, date = args
    code_key = stock['code'].split('.')[0].zfill(6)
    master_row_idx = find_master_row(master, code_key, stock['name'])
    use_revised = False
    format_only = False
    b_value = None

    if master_row_idx is None:
        # 新股票：C = 编号原因，B = panzh 原因原文，D = 日期
        use_revised = True
        b_value = stock['reason'].strip()
    else:
        master_reason = master.rows[master_row_idx][2].strip() if len(master.rows[master_row_idx]) > 2 else ''
        revised_reason = stock['reason'].strip()
        use_revised = decide_update(master_reason, revised_reason, stock['name'], code_key)
        # 仅格式修复（内容相同、只是缺序号/多引号）时不动 C
        format_only = bool(use_revised
                           and normalize_reason_lines(master_reason) == normalize_reason_lines(revised_reason)
                           and not is_numbered(master_reason))
        # B 列空 → 用 panzh 原因填 B；非空 → 不动
        # 与 C 更新/格式修复解耦：即使 C 不变、只是格式修复，B 空也要填
        existing_b = master.rows[master_row_idx][1].strip() if len(master.rows[master_row_idx]) > 1 else ''
        if is_b_empty(existing_b):
            b_value = stock['reason'].strip()

    return stock, master_row_idx, use_revised, format_only, b_value


def compare_and_update(master, revised_stocks, date):
    total = len(revised_stocks)
    print(f'   共 {total} 只股票待处理', flush=True)

    new_count = 0
    c_updated = 0
    b_filled = 0

    for stock in revised_stocks:
        stock, master_row_idx, use_revised, format_only, b_value = _plan_stock(
            (stock, master, date))

        if master_row_idx is None:
            new_count += 1
            row_idx = add_new_stock(master, stock, date, b_value or '')
            v_kws = extract_v_from_b(b_value or '', stock.get('concept', ''))
            for ki, v in enumerate(v_kws[:5]):
                master.set_cell(row_idx, 21 + ki, v)
            continue

        # 已有股票：D 列总是写当日日期
        master.set_cell(master_row_idx, 3, date)
        # U 列：存量也同步股票代码（始终为 6 位纯数字，管理员改错也能纠正）
        master.set_cell(master_row_idx, 20, stock['code'].split('.')[0].zfill(6))

        # B 列：计划里有值（B 空被填）才写入
        if b_value:
            b_filled += 1
            master.set_cell(master_row_idx, 1, b_value)

        # C 列：use_revised 时才写（含格式修复）
        if use_revised:
            c_updated += 1
            master.set_cell(master_row_idx, 2, format_numbered_reason(stock['reason'].strip()))

        # V 列：存量也跟随 B 更新（用户要求"存量也要跟着B更新"）
        # 读取写入后的最终 B 值
        final_b = master.rows[master_row_idx][1].strip() if len(master.rows[master_row_idx]) > 1 else ''
        v_kws = extract_v_from_b(final_b, stock.get('concept', ''))
        if v_kws:
            for ki, v in enumerate(v_kws[:5]):
                master.set_cell(master_row_idx, 21 + ki, v)
            # 清掉超出新词个数的旧 V，避免残留
            for ki in range(len(v_kws), 5):
                master.set_cell(master_row_idx, 21 + ki, '')

    print(f'   新增 {new_count}，C 更新 {c_updated}，B 填充 {b_filled}', flush=True)
    if MASTER_CONFLICTS:
        print(f'   ⚠️ 代码/名称不一致 {len(MASTER_CONFLICTS)} 例', flush=True)
        for c in MASTER_CONFLICTS[:5]:
            print(f"      {c['code']} revised={c['revised']} master={c['master']} row={c['row']}", flush=True)


# ─── pub.csv 生成 ────────────────────────────────────────

def generate_pub_csv(master):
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


# ─── 交易日判断（东方财富财经早餐） ─────────────────────

def is_trading_day():
    """判断今天是否为交易日：调东方财富财经早餐API，标题含'早餐'+今日日期 → 交易日"""
    import re as _re
    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
    month, day = now.month, now.day
    cn_dates = [f'{month}月{day}日', f'{month:02d}月{day:02d}日']

    try:
        req_id = f'{int(time.time()*1000)}-{os.urandom(4).hex()}'
        url = (
            f'https://np-listapi.eastmoney.com/comm/web/getNewsByColumns'
            f'?client=web&biz=web_news_col&column=1207&order=1&needInteractData=0'
            f'&page_index=1&page_size=100&req_trace={req_id}'
            f'&fields=code,showTime,title,mediaName,summary,image,url,uniqueUrl,Np_dst'
            f'&types=1,20&callback=_emcb'
        )
        resp = requests.get(url, headers={'Referer': 'https://stock.eastmoney.com/a/czpnc.html'}, timeout=10)
        if not resp.ok:
            raise Exception(f'HTTP {resp.status_code}')
        body = resp.text.strip()
        body = body[len('_emcb('):-1] if body.startswith('_emcb(') else body
        body = body.rstrip(';')
        data = json.loads(body)
        items = data.get('data', {}).get('list', [])
        for item in items:
            title = item.get('title', '')
            if '早餐' not in title:
                continue
            for cd in cn_dates:
                if cd in title:
                    return True
        return False
    except Exception as e:
        print(f'[交易日] 判定接口异常: {e}')
        raise


# ─── 主流程 ──────────────────────────────────────────────

def main():
    force = '--force' in sys.argv
    print(f'[盘后精修 v2] 日期: {DATE}' + (' (强制模式)' if force else ''), flush=True)
    start_time = time.time()

    # 交易日判断
    if not force:
        try:
            trading = is_trading_day()
            if not trading:
                print('非交易日，正常退出', flush=True)
                return
        except Exception as e:
            print(f'交易日判定失败: {e}', flush=True)
            sys.exit(1)

    try:
        panzh_key = f'yd_reason/yd_reason_today/{DATE}_yd_reason_today_panzh.csv'
        panzh_data = r2_get(panzh_key)
        if panzh_data is None:
            if force:
                print('⚠️ 无 panzh 文件（强制模式，继续执行）', flush=True)
                panzh_data = '股票代码,股票名称,概念,涨停原因,连板\n'.encode('utf-8')
            else:
                print('⚠️ 无 panzh 文件，非交易日或采集未运行，跳过', flush=True)
                return

        print('② panzh → revised（薄映射，无 LLM 精简）...', flush=True)
        revised = build_stocks_from_panzh(panzh_data)
        print(f'   {len(revised)} 只', flush=True)

        print('③ 加载 master yd_reason.csv...', flush=True)
        master_data = r2_get('yd_reason/yd_reason.csv') or b''
        master = MasterState(master_data)

        print('④ 比较 panzh vs master + 填充 B/V 列...', flush=True)
        compare_and_update(master, revised, DATE)

        print('⑤ 生成 pub.csv...', flush=True)
        pub_csv = generate_pub_csv(master)

        print('⑥ 上传 R2...', flush=True)
        r2_put('yd_reason/yd_reason.csv', master.serialize())
        ab_csv = master.serialize([0, 1])  # A/B 两列
        r2_put(f'yd_reason/{DATE}_yd_reason.csv', ab_csv)
        r2_put(f'yd_reason/{DATE8}_yd_reason.csv', ab_csv)
        r2_put(f'yd_reason/{DATE}_yd_reason_pub.csv', pub_csv)

        print('⑦ Purge CDN...', flush=True)
        if DRY_RUN:
            print('  🧪 [dry-run] 跳过 CDN purge', flush=True)
        else:
            purge_cdn([
                f'{CDN_BASE}/yd_reason/yd_reason.csv',
                # 当日三个产物：首次是 MISS，但同日重跑(force)时会被 4h 缓存挡住，必须一并 purge
                f'{CDN_BASE}/yd_reason/{DATE}_yd_reason.csv',
                f'{CDN_BASE}/yd_reason/{DATE8}_yd_reason.csv',
                f'{CDN_BASE}/yd_reason/{DATE}_yd_reason_pub.csv',
                f'{CDN_BASE}/boards/boards.txt',
                f'{CDN_BASE}/boards/match.txt',
                f'{CDN_BASE}/boards/conceptmatch.txt',
            ])

        elapsed = time.time() - start_time
        summary = f'日期: {DATE}\n涨停股数: {len(revised)}\n耗时: {elapsed:.0f}秒\n状态: 成功'
        if DRY_RUN:
            print('  🧪 [dry-run] 跳过邮件/企业微信通知', flush=True)
        else:
            send_email(f'[盘后精修] {DATE} 完成', summary)
            send_wecom(f'### 盘后精修 {DATE} 完成\n> 涨停股数: {len(revised)}\n> 耗时: {elapsed:.0f}秒\n> [查看 yd_reason.csv]({CDN_BASE}/yd_reason/yd_reason.csv)')

        print(f'[盘后精修 v3] 完成 ✅ ({elapsed:.0f}s)', flush=True)

    except Exception as e:
        elapsed = time.time() - start_time
        print(f'[盘后精修] 失败: {e}', flush=True)
        if not DRY_RUN:
            send_email(f'[盘后精修] {DATE} 失败', f'错误: {e}\n耗时: {elapsed:.0f}秒\n\n完整日志请查看运行记录。')
            send_wecom(f'### 盘后精修 {DATE} 失败\n> 错误: {e}\n> 耗时: {elapsed:.0f}秒\n> [查看 yd_reason.csv]({CDN_BASE}/yd_reason/yd_reason.csv)')
        raise


if __name__ == '__main__':
    main()
