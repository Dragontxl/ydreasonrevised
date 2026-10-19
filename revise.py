#!/usr/bin/env python3
"""盘后 yd_reason 精修流程 v2

环境变量：
  R2_ACCOUNT_ID          Cloudflare 账户 ID
  R2_ACCESS_KEY_ID       R2 S3 Access Key
  R2_SECRET_ACCESS_KEY   R2 S3 Secret Key
  AGNES_API_KEY          LLM 主密钥
  AGNES_API_KEY_BACKUP   LLM 备用密钥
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
import os, csv, json, io, datetime, time, re, smtplib, sys, threading
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from concurrent.futures import ThreadPoolExecutor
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
AGNES_URL = 'https://api.agnes-ai.cn/v1/chat/completions'
AGNES_MODEL = 'agnes-3.0-flash'
API_KEYS = [k for k in [
    os.environ.get('AGNES_API_KEY'),
    os.environ.get('AGNES_API_KEY_BACKUP'),
    os.environ.get('AGNES_API_KEY_3'),
    os.environ.get('AGNES_API_KEY_4'),
    os.environ.get('AGNES_API_KEY_5'),
] if k]
CDN_BASE = os.environ.get('CDN_BASE', 'https://ashare.ldragon.xyz')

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
WECOM_WEBHOOK_URL = 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=REDACTED_WECOM_KEY'

def send_wecom(text):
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


# ─── LLM 客户端（多 key 并行槽 + 失败重试/轮询其它 key） ──

_LLM_MAX_ATTEMPTS = 3

_key_free = {}
_key_free_lock = threading.Lock()
_key_rotate = 0


def _init_key_slots():
    global _key_free
    with _key_free_lock:
        if set(_key_free) != set(API_KEYS):
            _key_free = {k: True for k in API_KEYS}


def _acquire_key():
    if not API_KEYS:
        return None
    _init_key_slots()
    global _key_rotate
    while True:
        with _key_free_lock:
            keys = list(_key_free.keys())
            start = _key_rotate % len(keys)
            _key_rotate += 1
            for i in range(len(keys)):
                k = keys[(start + i) % len(keys)]
                if _key_free[k]:
                    _key_free[k] = False
                    return k
        time.sleep(0.05)


def _release_key(k):
    with _key_free_lock:
        _key_free[k] = True


def call_llm(prompt, timeout=20):
    """每个 key 同一时刻只跑 1 个任务；失败自动换其它 key 重试（最多 _LLM_MAX_ATTEMPTS 次）。"""
    if not API_KEYS:
        return None
    for attempt in range(_LLM_MAX_ATTEMPTS):
        key = _acquire_key()
        try:
            r = requests.post(AGNES_URL,
                headers={'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'},
                json={'model': AGNES_MODEL, 'messages': [{'role': 'user', 'content': prompt}],
                      'max_tokens': 300, 'temperature': 0.3},
                timeout=timeout)
            if r.status_code == 200:
                return r.json()['choices'][0]['message']['content'].strip()
            if r.status_code == 429:
                time.sleep(min(1 + attempt * 2, 5))
        except requests.exceptions.Timeout:
            pass
        except Exception:
            pass
        finally:
            _release_key(key)
    return None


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


def get_boards_list_text():
    data = r2_get('boards/boards.txt')
    return '\n'.join(sorted(set(data.decode('utf-8-sig').splitlines()))) if data else ''


def get_conceptmatch():
    global _conceptmatch_cache
    if _conceptmatch_cache is not None:
        return _conceptmatch_cache
    data = r2_get('boards/conceptmatch.txt')
    lines = data.decode('utf-8-sig').splitlines() if data else []
    entries = []
    for line in lines:
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        sep = '：' if '：' in line else ':' if ':' in line else None
        if sep:
            keyword, meanings = line.split(sep, 1)
            entries.append({
                'keyword': keyword.strip(),
                'meanings': [m.strip() for m in meanings.replace('，', ',').split(',') if m.strip()]
            })
    _conceptmatch_cache = entries
    return entries


def get_conceptmatch_text():
    global _conceptmatch_text_cache
    if _conceptmatch_text_cache is not None:
        return _conceptmatch_text_cache
    data = r2_get('boards/conceptmatch.txt')
    _conceptmatch_text_cache = data.decode('utf-8-sig') if data else ''
    return _conceptmatch_text_cache


def get_conceptmatch_keywords():
    return {e['keyword'] for e in get_conceptmatch()}


# ─── boards/match.txt 板块名→概念名校正 ───────────────────

_match_map_cache = None

def get_match_map():
    """加载 boards/match.txt：板块名 → 概念名 映射（':' 或 '：' 分隔，# 注释行跳过）。"""
    global _match_map_cache
    if _match_map_cache is not None:
        return _match_map_cache
    data = r2_get('boards/match.txt')
    m = {}
    if data:
        for line in data.decode('utf-8-sig').splitlines():
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            sep = '：' if '：' in line else ':' if ':' in line else None
            if sep:
                k, v = line.split(sep, 1)
                if k.strip() and v.strip():
                    m[k.strip()] = v.strip()
    _match_map_cache = m
    return m


def normalize_concept_by_boards(name):
    """板块名 → 概念名：boards.txt 精确命中保持；match.txt 命中用映射；否则原样返回。"""
    name = (name or '').strip()
    if not name:
        return ''
    if name in get_boards_list_set():
        return name
    m = get_match_map()
    return m.get(name, name)


def filter_conceptmatch_by_reason(reason, entries, max_entries=30):
    """根据涨停原因筛选相关的 conceptmatch 条目，减小 prompt 体积"""
    reason_lower = reason.lower()
    scored = []
    for e in entries:
        score = 0
        kw = e['keyword'].lower()
        if kw in reason_lower or reason_lower in kw:
            score += 10
        for m in e['meanings']:
            ml = m.lower()
            if ml in reason_lower or reason_lower in ml:
                score += 5
            # 部分匹配
            for word in ml.split():
                if len(word) >= 2 and word in reason_lower:
                    score += 1
        if score > 0:
            scored.append((score, e))
    scored.sort(key=lambda x: -x[0])
    if not scored:
        return entries[:max_entries]
    return [e for _, e in scored[:max_entries]]


# ─── jiuyan cookies 管理 ─────────────────────────────────

JIUYAN_COOKIES_KEY = 'yd_reason/jiuyan_cookies.json'

def load_jiuyan_cookies():
    """从 R2 读取 jiuyan cookies。返回 dict 或 None。"""
    data = r2_get(JIUYAN_COOKIES_KEY)
    if data is None:
        print('  ⚠️ R2 无 jiuyan_cookies.json')
        return None
    try:
        cookies = json.loads(data.decode('utf-8'))
        if not cookies:
            return None
        return cookies
    except Exception as e:
        print(f'  ⚠️ 解析 cookies 失败: {e}')
        return None

def save_jiuyan_cookies(cookies):
    """将 cookies 上传到 R2。"""
    data = json.dumps(cookies, indent=2).encode('utf-8')
    r2_put(JIUYAN_COOKIES_KEY, data, ct='application/json')
    print(f'  ✅ cookies 已更新到 R2 ({len(cookies)} 条)')

def check_jiuyan_cookies_valid(cookies):
    """检查 cookies 是否有效（非过期）。返回 (valid, message)。"""
    if not cookies:
        return False, 'cookies 为空'
    now = time.time()
    # 检查关键 cookie (SESSION) 是否过期
    for c in cookies:
        if c.get('name') == 'SESSION' and c.get('domain', '').startswith('web-api'):
            expires = c.get('expires', 0)
            if expires > 0 and expires < now:
                return False, f'SESSION 已过期 (expires: {expires})'
            return True, 'SESSION 有效'
    return False, '未找到 SESSION cookie'

def refresh_jiuyan_cookies_if_needed():
    """检查 cookies 是否过期，如过期则尝试更新。
    
    更新策略：
    1. 从 R2 读取 cookies
    2. 检查是否过期
    3. 如过期，运行 scraper 更新（需要 JIUYAN_COOKIES env 或本地文件）
    """
    cookies = load_jiuyan_cookies()
    valid, msg = check_jiuyan_cookies_valid(cookies)
    print(f'  🔍 jiuyan cookies 状态: {msg}')
    
    if valid:
        return True
    
    print(f'  ⚠️ cookies 需要更新...')
    return False


# ─── jiuyan xlsx 加载（合并去重） ────────────────────────

def load_jiuyan(date):
    """从 R2 下载 jiuyan xlsx 并解析。
    
    工作流会在 revise.py 之前自动采集并上传到 R2。
    如果 R2 无文件，说明采集失败或未配置 JIUYAN_COOKIES。
    """
    import openpyxl
    key = f'yd_reason/yd_jiuyan/{date}_yd_jiuyan.xlsx'
    data = r2_get(key)
    if data is None:
        print(f'  ⚠️ R2 无 jiuyan xlsx ({key})，降级跳过精简')
        print('     提示: 配置 JIUYAN_COOKIES secret 可自动采集')
        return {}
    if len(data) < 100:
        print(f'  ⚠️ jiuyan xlsx 文件过小 ({len(data)} bytes)，可能为空文件')
        return {}
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=False)
    stocks = {}
    print(f'   jiuyan xlsx 子表: {wb.sheetnames}', flush=True)
    for sheet_name in wb.sheetnames:
        if sheet_name in ('板块汇总', '所有个股汇总'):
            continue
        rows = list(wb[sheet_name].iter_rows(values_only=True))
        if len(rows) < 2:
            continue
        print(f'   [{sheet_name}] {len(rows)-1} 行, 列数: {len(rows[0]) if rows else 0}', flush=True)
        for row in rows[1:]:
            if len(row) < 9:
                continue
            code = str(row[2] or '').strip().lower()
            for prefix in ('sz', 'sh', 'bj'):
                if code.startswith(prefix):
                    code = code[len(prefix):]
                    break
            code = code.zfill(6)
            name = str(row[1] or '').strip()
            boards_str = str(row[4] or '').strip()
            title = strip_wrapping_quotes(str(row[7] or '')) if len(row) > 7 else ''
            content = strip_wrapping_quotes(str(row[8] or '')) if len(row) > 8 else ''
            if not code or code == '000000' or not code.isdigit():
                continue
            if code not in stocks:
                stocks[code] = {'name': name, 'boards': boards_str, 'items': []}
            stocks[code]['items'].append({'board': sheet_name, 'title': title, 'content': content})
    wb.close()
    print(f'   jiuyan 共 {len(stocks)} 只个股', flush=True)
    # 调试：显示前5只股票代码格式
    sample_codes = list(stocks.keys())[:5]
    print(f'   jiuyan 代码示例: {sample_codes}', flush=True)
    return stocks


# ─── LLM 精简 ────────────────────────────────────────────

def llm_condense(name, code, content):
    prompt = f"精简为涨停原因摘要(60-100字)，保留核心逻辑。股票:{name}({code})\n{content}\n摘要:"
    return call_llm(prompt)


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
    """把涨停原因格式化为带序号的多条，拼接进同一个单元格。

    - 先去掉每条原因首尾的引号（含落单的空引号）；
    - 以换行分隔为多条原因，去掉已有编号前缀后按 1、2、3、… 重新编号；
    - 只有一条原因时同样带序号（"1、…"）；
    - 多条原因用换行拼接，写入 C 列（涨停原因）同一个单元格，csv 会自动加引号包裹。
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
    return '\n'.join(f'{i}、{item}' for i, item in enumerate(items, 1))


def _build_revised_one(args):
    code, name, concept, reason, boards, code_key, jy = args
    entry = {'code': code, 'name': name, 'concept': concept, 'reason': reason, 'boards': boards}
    if not jy or not jy.get('items'):
        return entry, 'none'
    all_contents = []
    seen = set()
    for item in jy['items']:
        for text in (item.get('title'), item.get('content')):
            t = strip_wrapping_quotes(text)
            if t and t not in seen:
                seen.add(t)
                all_contents.append(t)
    combined = ''.join(f'{i + 1}、{t}。' for i, t in enumerate(all_contents))
    if not combined.strip():
        return entry, 'empty'
    condensed = strip_wrapping_quotes(llm_condense(name, code_key, combined))
    # 板块名称替代概念：替代前先经 boards.txt / match.txt 校正
    board_name = ''
    for item in jy['items']:
        b = (item.get('board') or '').strip()
        if b:
            board_name = b
            break
    entry['concept'] = normalize_concept_by_boards(board_name) or concept
    entry['reason'] = condensed or reason
    return entry, 'llm' if condensed else 'pass'


def build_revised(panzh_data, jiuyan_stocks):
    reader = csv.reader(io.StringIO(panzh_data.decode('utf-8-sig')))
    next(reader)
    tasks = []
    total = 0
    for row in reader:
        if len(row) < 4:
            continue
        total += 1
        code, name, concept, reason = row[0].strip(), row[1].strip(), row[2].strip(), strip_wrapping_quotes(row[3])
        boards = row[4].strip() if len(row) > 4 else ''
        code_key = code.split('.')[0].zfill(6)
        tasks.append((code, name, concept, reason, boards, code_key, jiuyan_stocks.get(code_key)))
    print(f'   共 {total} 只股票待处理', flush=True)

    workers = min(5, len(API_KEYS)) if API_KEYS else 5
    if workers > 1 and len(tasks) > 1:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            results = list(ex.map(_build_revised_one, tasks))
    else:
        results = [_build_revised_one(t) for t in tasks]

    revised = [r for r, _ in results]
    llm_count = sum(1 for _, st in results if st == 'llm')
    jy_found = sum(1 for _, st in results if st != 'none')
    jy_empty = sum(1 for _, st in results if st == 'empty')
    jy_has_content = sum(1 for _, st in results if st in ('llm', 'pass'))
    print(f'   LLM 精简 {llm_count} 只 / 共 {len(revised)} 只', flush=True)
    print(f'   jiuyan 匹配: {jy_found} 只, 内容为空: {jy_empty} 只, 有内容: {jy_has_content} 只', flush=True)
    return revised


def serialize_revised(revised):
    out = io.StringIO()
    w = csv.writer(out, lineterminator='\r\n')
    w.writerow(['股票代码', '股票名称', '概念', '涨停原因', '连板'])
    for s in revised:
        w.writerow([s['code'], s['name'], s['concept'], s['reason'], s['boards']])
    return ('\ufeff' + out.getvalue()).encode('utf-8')


# ─── master 操作 ─────────────────────────────────────────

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


# ─── LLM 比较涨停原因 ───────────────────────────────────

def llm_compare_reasons(master_reason, revised_reason, stock_name, code):
    if not master_reason and revised_reason:
        return True
    if not revised_reason:
        return False
    if master_reason == revised_reason:
        return False

    prompt = f"比较两段涨停原因是否内容和排序基本一致。A:{master_reason}\nB:{revised_reason}\n一致输出SAME，不同输出DIFFERENT"

    result = call_llm(prompt)
    if result:
        result = result.strip().upper()
        if 'SAME' in result:
            return False
        if 'DIFFERENT' in result:
            return True
    return False


# ─── 概念强度 + 首次涨停时间 ────────────────────────────

def compute_concept_strength(revised_stocks):
    strength = {}
    for stock in revised_stocks:
        concept = stock.get('concept', '')
        if concept:
            strength[concept] = strength.get(concept, 0) + 1
    return dict(sorted(strength.items(), key=lambda x: -x[1]))


def extract_first_limit_times(panzh_data):
    times = {}
    reader = csv.reader(io.StringIO(panzh_data.decode('utf-8-sig')))
    next(reader)
    for row in reader:
        if len(row) >= 6:
            code = row[0].strip().split('.')[0].zfill(6)
            time_str = row[5].strip()
            if code and time_str:
                times[code] = time_str
    return times


# ─── 新概念检测 ──────────────────────────────────────────

def detect_new_concepts(jiuyan_stocks, conceptmatch_keywords):
    board_counts = {}
    for code, data in jiuyan_stocks.items():
        for item in data.get('items', []):
            board = item.get('board', '')
            board_counts[board] = board_counts.get(board, 0) + 1
    new_concepts = []
    sorted_boards = sorted(board_counts.items(), key=lambda x: -x[1])
    for board, count in sorted_boards[:3]:
        if count > 10 and board not in conceptmatch_keywords:
            new_concepts.append({'name': board, 'count': count})
    return new_concepts


# ─── 同前缀关键词合并 ───────────────────────────────────

def merge_prefix_keywords(keywords):
    boards_set = get_boards_list_set()
    result = []
    prefix_map = {}
    for kw in keywords:
        found_prefix = None
        for board in boards_set:
            if kw.startswith(board) and len(kw) > len(board):
                found_prefix = board
                break
        if found_prefix:
            suffix = kw[len(found_prefix):]
            prefix_map.setdefault(found_prefix, []).append(suffix)
        else:
            result.append(kw)
    for prefix, suffixes in prefix_map.items():
        if len(suffixes) == 1:
            result.append(f'{prefix}{suffixes[0]}')
        else:
            result.append(f'{prefix}{"、".join(suffixes)}')
    return result


# ─── 增强关键词提取 ──────────────────────────────────────

def is_shouban(stock):
    b = stock.get('boards', '')
    return '首' in b or b.startswith('1')


def is_valid_concept(kw):
    return bool(kw) and len(kw) <= 8 and not re.search(r'[，。、；：,;]', kw)


def _is_same_concept(kw, concept):
    """判断关键词 kw 是否与 concept 相同/同义/变体，用于打头去重。

    三层判定：
      1) 精确相等
      2) 去尾缀（概念/板块/板）后相等 或 前缀包含（PCB板 vs PCB、人工智能AIGC vs 人工智能）
      3) conceptmatch.txt 反向命中：该行的 meanings 包含 concept 或 kw
    """
    if not kw or not concept:
        return False
    kw = kw.strip()
    concept = concept.strip()
    if kw == concept:
        return True
    if concept in kw or kw in concept:
        return True
    # 剥尾缀比较
    def _strip(s):
        for suf in ('概念', '板块', '板'):
            if s.endswith(suf) and len(s) > len(suf):
                return s[:-len(suf)]
        return s
    if _strip(kw) == _strip(concept):
        return True
    # conceptmatch 反向：keyword 的 meanings 命中对方
    for e in get_conceptmatch():
        meanings = e.get('meanings') or []
        if concept in meanings and kw == e.get('keyword'):
            return True
        if kw in meanings and concept == e.get('keyword'):
            return True
    return False


def build_enhanced_keyword_prompt(reason, date, is_shouban_flag, concept_strength, first_limit_time, conceptmatch_lines, new_concept_note=''):
    strength_text = ','.join(f'{k}:{v}' for k, v in list(concept_strength.items())[:8])

    shouban_note = ''
    if is_shouban_flag:
        shouban_note = f'\n首板({date} {first_limit_time})。首条为"公告"需验证日期是否{date}，非今日则提取意义关键词。'

    return f"""提取概念关键词，每条1个，JSON数组输出。

原因：{reason}
日期：{date} {first_limit_time}

概念表：
{conceptmatch_lines}

强度：{strength_text}{new_concept_note}

规则：
1. 按"、，。；"分隔，每条提取1个关键词
2. 优先匹配概念表中的关键词（核心意思匹配）
3. 相同关键词合并，相同前缀合并（如"人工智能A"+"人工智能B"→"人工智能A、B"）
4. 输出JSON数组，如["公告","芯片","算力"]"""


def extract_keywords_enhanced(reason, date, is_shouban_flag, concept_strength, first_limit_time, jiuyan_stocks):
    entries = get_conceptmatch()
    filtered = filter_conceptmatch_by_reason(reason, entries)
    conceptmatch_lines = '\n'.join(
        f'{e["keyword"]}' + (f'：{"，".join(e["meanings"])}' if e['meanings'] else '')
        for e in filtered
    )
    if len(filtered) < len(entries):
        pass  # 过滤生效，减少 prompt 体积
    new_concepts = detect_new_concepts(jiuyan_stocks, get_conceptmatch_keywords())
    new_concept_note = ''
    if new_concepts:
        names = '、'.join(c['name'] for c in new_concepts)
        new_concept_note = f'\n当日强势新概念（不在概念匹配表中）：{names}'

    prompt = build_enhanced_keyword_prompt(
        reason, date, is_shouban_flag, concept_strength,
        first_limit_time, conceptmatch_lines, new_concept_note
    )
    result = call_llm(prompt)
    if result:
        try:
            kws = json.loads(result)
            if isinstance(kws, list):
                cleaned = [str(k).strip() for k in kws if str(k).strip()]
                cleaned = list(dict.fromkeys(cleaned))
                return merge_prefix_keywords(cleaned)
        except Exception:
            pass
    return []


# ─── 逐股比较 + 关键词提取 ──────────────────────────────

def add_new_stock(master, stock, date):
    code_key = stock['code'].split('.')[0].zfill(6)
    cells = [''] * 30
    cells[0] = stock['name']
    cells[2] = format_numbered_reason(stock['reason'])
    cells[3] = date
    cells[20] = code_key
    return master.append_row(cells)


def extract_and_set_keywords(master, row_idx, stock, date, concept_strength, first_limit_times, jiuyan_stocks, keywords=None):
    reason = stock['reason']
    code_key = stock['code'].split('.')[0].zfill(6)
    if keywords is None:
        is_shouban_flag = is_shouban(stock)
        first_limit_time = first_limit_times.get(code_key, '')
        keywords = extract_keywords_enhanced(
            reason, date, is_shouban_flag, concept_strength,
            first_limit_time, jiuyan_stocks
        )

    # 盘后精修概念作为第一个关键词：先剔除 LLM 提取中与 concept 相同/同义/变体的词，
    # 再固定把 concept 放第一位（V 列概念 = 盘后概念，与 revised.csv 一致）
    concept = (stock.get('concept') or '').strip()
    if concept and is_valid_concept(concept):
        keywords = [k for k in keywords if not _is_same_concept(k, concept)]
        keywords = [concept] + keywords
    keywords = list(dict.fromkeys(keywords))
    if not keywords:
        return

    # 1. 先写 B 列（完整关键词，+ 连接）
    b_value = '+'.join(keywords)
    master.set_cell(row_idx, 1, b_value)

    # 2. 从 B 列提取 boards.txt 前缀，写入 V/W/X 列
    boards_set = get_boards_list_set()
    v_keywords = []
    for kw in keywords:
        # 查找 boards.txt 中的前缀，优先匹配最长的
        longest_prefix = None
        for board in boards_set:
            if kw.startswith(board) and len(board) > len(longest_prefix or ''):
                longest_prefix = board
        # 有前缀则取前缀，否则取完整关键词
        v_keywords.append(longest_prefix if longest_prefix else kw)

    for ki, v_kw in enumerate(v_keywords):
        master.set_cell(row_idx, 21 + ki, v_kw)
    # 清空多余的列
    r = master.rows[row_idx]
    clear_from = 21 + len(v_keywords)
    while clear_from < len(r) and r[clear_from].strip():
        r[clear_from] = ''
        clear_from += 1

    # 3. concept 列取 V 列（前缀）
    v_col = v_keywords[0] if v_keywords else ''
    if is_valid_concept(v_col):
        stock['concept'] = v_col


def _plan_stock(args):
    stock, master, date, concept_strength, first_limit_times, jiuyan_stocks = args
    code_key = stock['code'].split('.')[0].zfill(6)
    master_row_idx = master.by_code.get(code_key) or master.by_name.get(stock['name'])
    use_revised = None
    if master_row_idx is not None:
        master_reason = master.rows[master_row_idx][2].strip() if len(master.rows[master_row_idx]) > 2 else ''
        revised_reason = stock['reason'].strip()
        use_revised = llm_compare_reasons(master_reason, revised_reason, stock['name'], code_key)
    need_keywords = (master_row_idx is None) or bool(use_revised)
    keywords = []
    if need_keywords:
        keywords = extract_keywords_enhanced(
            stock['reason'], date, is_shouban(stock), concept_strength,
            first_limit_times.get(code_key, ''), jiuyan_stocks
        )
    return stock, master_row_idx, use_revised, keywords


def compare_and_update(master, revised_stocks, date, concept_strength, first_limit_times, jiuyan_stocks):
    total = len(revised_stocks)
    print(f'   共 {total} 只股票待比较', flush=True)

    args = [(s, master, date, concept_strength, first_limit_times, jiuyan_stocks) for s in revised_stocks]
    workers = min(5, len(API_KEYS)) if API_KEYS else 5
    if workers > 1 and len(args) > 1:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            plans = list(ex.map(_plan_stock, args))
    else:
        plans = [_plan_stock(a) for a in args]

    llm_compare_count = 0
    llm_keyword_count = 0
    for stock, master_row_idx, use_revised, keywords in plans:
        if master_row_idx is None:
            llm_keyword_count += 1
            row_idx = add_new_stock(master, stock, date)
            extract_and_set_keywords(master, row_idx, stock, date, concept_strength, first_limit_times, jiuyan_stocks, keywords=keywords)
            continue

        # 更新 D 列为当日日期
        master.set_cell(master_row_idx, 3, date)

        llm_compare_count += 1
        if use_revised:
            llm_keyword_count += 1
            master.set_cell(master_row_idx, 2, format_numbered_reason(stock['reason'].strip()))
            extract_and_set_keywords(master, master_row_idx, stock, date, concept_strength, first_limit_times, jiuyan_stocks, keywords=keywords)
            v_col = master.rows[master_row_idx][21] if len(master.rows[master_row_idx]) > 21 else ''
            if v_col and is_valid_concept(v_col):
                stock['concept'] = v_col

    print(f'   LLM 比较 {llm_compare_count} 只，关键词提取 {llm_keyword_count} 只', flush=True)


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

        print('① 下载 jiuyan xlsx...', flush=True)
        jiuyan = load_jiuyan(DATE)
        print(f'   {len(jiuyan)} 只个股', flush=True)

        print('② panzh → revised（jiuyan LLM 精简）...', flush=True)
        revised = build_revised(panzh_data, jiuyan)
        print(f'   {len(revised)} 只', flush=True)

        print('③ 加载 master yd_reason.csv...', flush=True)
        master_data = r2_get('yd_reason/yd_reason.csv') or b''
        master = MasterState(master_data)

        concept_strength = compute_concept_strength(revised)
        first_limit_times = extract_first_limit_times(panzh_data)

        print('④ 比较 revised vs master + 提取关键词...', flush=True)
        compare_and_update(master, revised, DATE, concept_strength, first_limit_times, jiuyan)

        print('⑤ 生成 pub.csv...', flush=True)
        pub_csv = generate_pub_csv(master)

        print('⑥ 上传 R2...', flush=True)
        r2_put(f'yd_reason/revised/{DATE}_yd_reason_today_revised.csv',
               serialize_revised(revised))
        r2_put('yd_reason/yd_reason.csv', master.serialize())
        ab_csv = master.serialize([0, 1])  # A/B 两列
        r2_put(f'yd_reason/{DATE}_yd_reason.csv', ab_csv)
        r2_put(f'yd_reason/{DATE8}_yd_reason.csv', ab_csv)
        r2_put(f'yd_reason/{DATE}_yd_reason_pub.csv', pub_csv)

        print('⑦ Purge CDN...', flush=True)
        purge_cdn([
            f'{CDN_BASE}/yd_reason/yd_reason.csv',
            f'{CDN_BASE}/boards/boards.txt',
            f'{CDN_BASE}/boards/match.txt',
            f'{CDN_BASE}/boards/conceptmatch.txt',
        ])

        elapsed = time.time() - start_time
        summary = f'日期: {DATE}\n涨停股数: {len(revised)}\njiuyan: {len(jiuyan)} 只\n耗时: {elapsed:.0f}秒\n状态: 成功'
        send_email(f'[盘后精修] {DATE} 完成', summary)
        send_wecom(f'### 盘后精修 {DATE} 完成\n> 涨停股数: {len(revised)}\n> jiuyan: {len(jiuyan)} 只\n> 耗时: {elapsed:.0f}秒\n> [查看 yd_reason.csv]({CDN_BASE}/yd_reason/yd_reason.csv)')

        print(f'[盘后精修 v2] 完成 ✅ ({elapsed:.0f}s)', flush=True)

    except Exception as e:
        elapsed = time.time() - start_time
        print(f'[盘后精修] 失败: {e}', flush=True)
        send_email(f'[盘后精修] {DATE} 失败', f'错误: {e}\n耗时: {elapsed:.0f}秒\n\n完整日志请查看运行记录。')
        send_wecom(f'### 盘后精修 {DATE} 失败\n> 错误: {e}\n> 耗时: {elapsed:.0f}秒\n> [查看 yd_reason.csv]({CDN_BASE}/yd_reason/yd_reason.csv)')
        raise


if __name__ == '__main__':
    main()
