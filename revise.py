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
import os, csv, json, io, datetime, time, re, smtplib, sys
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
import requests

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


# ─── LLM 客户端（双 key 轮询 + 节流退避） ────────────────

_last_llm_ts = 0.0
_LLM_MIN_INTERVAL = 1.2
_429_sleep = 5
_key_idx = 0  # 轮询指针

def call_llm(prompt, max_retries=2, timeout=30):
    global _last_llm_ts, _key_idx
    if not API_KEYS:
        return None
    errors = []
    for attempt in range(max_retries * len(API_KEYS)):
        key = API_KEYS[_key_idx % len(API_KEYS)]
        _key_idx += 1
        wait = _last_llm_ts + _LLM_MIN_INTERVAL - time.time()
        if wait > 0:
            time.sleep(wait)
        _last_llm_ts = time.time()
        try:
            r = requests.post(AGNES_URL,
                headers={'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'},
                json={'model': AGNES_MODEL, 'messages': [{'role': 'user', 'content': prompt}],
                      'max_tokens': 300, 'temperature': 0.3},
                timeout=timeout)
            if r.status_code == 200:
                return r.json()['choices'][0]['message']['content'].strip()
            if r.status_code == 429:
                backoff = _429_sleep * (attempt + 1)
                print(f'    ⚠️ 429 限流，退避 {backoff}s 后重试', flush=True)
                time.sleep(backoff)
                continue
            if r.status_code == 401:
                print(f'    ⚠️ key 失效，切换下一个', flush=True)
                continue
            print(f'    ⚠️ HTTP {r.status_code}: {r.text[:150]}', flush=True)
            errors.append(f'HTTP {r.status_code}')
        except requests.exceptions.Timeout:
            print(f'    ⚠️ 超时，切换 key 重试', flush=True)
            errors.append('timeout')
            continue
        except Exception as e:
            print(f'    ⚠️ LLM 重试 ({attempt+1}): {e}', flush=True)
            errors.append(str(e))
            time.sleep(2)
    print(f'    ❌ LLM 全部失败: {errors[:3]}', flush=True)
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
            title = str(row[7] or '').strip() if len(row) > 7 else ''
            content = str(row[8] or '').strip() if len(row) > 8 else ''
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
    prompt = f"""将以下股票异动解析精简为涨停原因摘要（60-100字）。
股票：{name}（{code}）
---
{content}
---
要求：保留核心催化剂/逻辑链，去除冗余。直接输出文本。"""
    return call_llm(prompt)


def build_revised(panzh_data, jiuyan_stocks):
    reader = csv.reader(io.StringIO(panzh_data.decode('utf-8-sig')))
    next(reader)
    revised = []
    llm_count = 0
    jy_found = 0
    jy_empty = 0
    jy_has_content = 0
    total = sum(1 for _ in csv.reader(io.StringIO(panzh_data.decode('utf-8-sig')))) - 1
    print(f'   共 {total} 只股票待处理', flush=True)
    # 调试：显示前5只股票代码格式
    sample_codes = []
    for idx2, row2 in enumerate(csv.reader(io.StringIO(panzh_data.decode('utf-8-sig')))):
        if idx2 == 0:
            continue
        if idx2 > 5:
            break
        if len(row2) >= 1:
            c = row2[0].strip().split('.')[0].zfill(6)
            sample_codes.append(c)
    print(f'   panzh 代码示例: {sample_codes}', flush=True)
    for idx, row in enumerate(reader, 1):
        if len(row) < 4:
            continue
        code, name, concept, reason = row[0].strip(), row[1].strip(), row[2].strip(), row[3].strip()
        boards = row[4].strip() if len(row) > 4 else ''
        code_key = code.split('.')[0].zfill(6)
        if idx % 20 == 0:
            print(f'   进度: {idx}/{total}', flush=True)
        jy = jiuyan_stocks.get(code_key)
        if not jy or not jy.get('items'):
            revised.append({'code': code, 'name': name, 'concept': concept, 'reason': reason, 'boards': boards})
            continue
        jy_found += 1
        all_contents = []
        seen = set()
        for item in jy['items']:
            for text in (item.get('title'), item.get('content')):
                t = (text or '').strip()
                if t and t not in seen:
                    seen.add(t)
                    all_contents.append(t)
        combined = '\n'.join(all_contents)
        if not combined.strip():
            jy_empty += 1
            revised.append({'code': code, 'name': name, 'concept': concept, 'reason': reason, 'boards': boards})
            continue
        jy_has_content += 1
        condensed = llm_condense(name, code_key, combined)
        if condensed:
            llm_count += 1
        revised.append({'code': code, 'name': name, 'concept': concept,
                        'reason': condensed or reason, 'boards': boards})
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

    def serialize(self):
        out = io.StringIO()
        w = csv.writer(out, lineterminator='\r\n')
        w.writerow(self.header)
        for r in self.rows:
            w.writerow(r)
        return ('\ufeff' + out.getvalue()).encode('utf-8')


# ─── LLM 比较涨停原因 ───────────────────────────────────

def llm_compare_reasons(master_reason, revised_reason, stock_name, code):
    if not master_reason and revised_reason:
        return True
    if not revised_reason:
        return False
    if master_reason == revised_reason:
        return False

    prompt = f"""比较以下两段涨停原因，判断它们的内容和原因排序是否基本一致。

股票：{stock_name}（{code}）
版本A（master）：{master_reason}
版本B（revised）：{revised_reason}

判断规则：
- 如果两者的原因内容和排序基本一致 → 输出 "SAME"
- 如果两者有明显区别（内容不同，或原因排序不同，如前者第一个原因是机器人、第二个原因是大消费，后者第一个原因是大消费、第二个原因是机器人）→ 输出 "DIFFERENT"

只输出 SAME 或 DIFFERENT，不要其他内容。"""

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


def build_enhanced_keyword_prompt(reason, date, is_shouban_flag, concept_strength, first_limit_time, conceptmatch_lines, new_concept_note=''):
    strength_text = '\n'.join(f'  {k}: {v}只涨停' for k, v in list(concept_strength.items())[:10])

    shouban_note = ''
    if is_shouban_flag:
        shouban_note = f"""
该股票是首板（{date}首次涨停，时间 {first_limit_time}）。
如果首条关键词为"公告"：
  - 验证公告日期是否为{date}。若非今日公告，从公告内容中提取意义关键词（如"芯片""算力"）而非用"公告"。
  - 若公告确为{date}发布，使用"公告"作为首条关键词。
如果公告不在首条原因中，该条原因提取概念关键词要根据意思优先匹配conceptmatch中的概念。"""

    return f"""从涨停原因中提取概念关键词。每条原因提取1个关键词，按优先级排序。

涨停原因：{reason}
当前日期：{date}
首次涨停时间：{first_limit_time}

概念匹配表（概念关键词:核心意思）：
{conceptmatch_lines}

当日概念涨停强度（Top 10）：
{strength_text}
{new_concept_note}

规则：
1. 原因以"、"，"，"，"。"，"；"分隔为多条，每条提取1个关键词
2. 概念匹配表中，当检测到相关核心意思表述时要优先归类到相应的概念关键词
   - 核心意思是指语句真正要描述的概念
   - 例如"用于光通信的PCB"或"该公司的PCB产品用于光通信"，核心意思都是PCB，应归属"PCB"
   - 有核心意思的不是枚举所有核心意思，只是检测到已枚举的需要优先归类
   - 核心意思为空时，由大模型判断表述语句属于哪个概念关键词
3. 相同关键词合并
4. 首条含"公告"→关键词取"公告"（但首板需验证公告日期，见上方说明）
5. 如果提取的不同概念关键词有相同前缀（如"人工智能AIGC"和"人工智能AI安全"），合并为"人工智能AIGC、AI安全"
6. 输出 JSON 数组，如 ["公告","芯片","算力"]"""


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

def add_new_stock(master, stock):
    code_key = stock['code'].split('.')[0].zfill(6)
    cells = [''] * 30
    cells[0] = stock['name']
    cells[2] = stock['reason']
    cells[20] = code_key
    return master.append_row(cells)


def extract_and_set_keywords(master, row_idx, stock, date, concept_strength, first_limit_times, jiuyan_stocks):
    reason = stock['reason']
    code_key = stock['code'].split('.')[0].zfill(6)
    is_shouban_flag = is_shouban(stock)
    first_limit_time = first_limit_times.get(code_key, '')

    keywords = extract_keywords_enhanced(
        reason, date, is_shouban_flag, concept_strength,
        first_limit_time, jiuyan_stocks
    )
    if not keywords:
        return

    for ki, kw in enumerate(keywords):
        master.set_cell(row_idx, 21 + ki, kw)
    r = master.rows[row_idx]
    clear_from = 21 + len(keywords)
    while clear_from < len(r) and r[clear_from].strip():
        r[clear_from] = ''
        clear_from += 1
    master.set_cell(row_idx, 1, '+'.join(keywords))

    v_col = keywords[0] if keywords else ''
    if is_valid_concept(v_col):
        stock['concept'] = v_col


def compare_and_update(master, revised_stocks, date, concept_strength, first_limit_times, jiuyan_stocks):
    llm_compare_count = 0
    llm_keyword_count = 0
    total = len(revised_stocks)
    print(f'   共 {total} 只股票待比较', flush=True)

    for idx, stock in enumerate(revised_stocks, 1):
        code_key = stock['code'].split('.')[0].zfill(6)
        if idx % 20 == 0:
            print(f'   进度: {idx}/{total}', flush=True)
        master_row_idx = master.by_code.get(code_key) or master.by_name.get(stock['name'])

        if master_row_idx is None:
            row_idx = add_new_stock(master, stock)
            extract_and_set_keywords(master, row_idx, stock, date, concept_strength, first_limit_times, jiuyan_stocks)
            llm_keyword_count += 1
            continue

        master_reason = master.rows[master_row_idx][2].strip() if len(master.rows[master_row_idx]) > 2 else ''
        revised_reason = stock['reason'].strip()

        use_revised = llm_compare_reasons(master_reason, revised_reason, stock['name'], code_key)
        llm_compare_count += 1

        if use_revised:
            master.set_cell(master_row_idx, 2, revised_reason)
            extract_and_set_keywords(master, master_row_idx, stock, date, concept_strength, first_limit_times, jiuyan_stocks)
            llm_keyword_count += 1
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
            f'?client=web&biz=web_news_col&column=344&order=1&needInteractData=0'
            f'&page_index=1&page_size=100&req_trace={req_id}'
            f'&fields=code,showTime,title,mediaName,summary,image,url,uniqueUrl,Np_dst'
            f'&types=1,20&callback=_emcb'
        )
        resp = requests.get(url, headers={'Referer': 'https://finance.eastmoney.com/a/ccjdd.html'}, timeout=10)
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
        r2_put(f'yd_reason/{DATE}_yd_reason.csv', master.serialize())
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

        print(f'[盘后精修 v2] 完成 ✅ ({elapsed:.0f}s)', flush=True)

    except Exception as e:
        elapsed = time.time() - start_time
        print(f'[盘后精修] 失败: {e}', flush=True)
        send_email(f'[盘后精修] {DATE} 失败', f'错误: {e}\n耗时: {elapsed:.0f}秒\n\n完整日志请查看运行记录。')
        raise


if __name__ == '__main__':
    main()
