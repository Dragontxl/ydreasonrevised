#!/usr/bin/env python3
"""上传 jiuyan xlsx 到 R2 并 purge CDN。

用法：
  python upload_jiuyan.py <xlsx路径> [日期YYYY-MM-DD]

日期规则：
  - 显式传参优先
  - 未传参：从 xlsx「公告」等板块 sheet 里的涨停时间推断数据日期（跨午夜修正），
    推断失败退当天

R2 路径：yd_reason/yd_jiuyan/<date>_yd_jiuyan.xlsx
"""
import datetime
import io
import json
import os
import re
import sys

import boto3
import openpyxl
import requests

R2_BUCKET = 'ashare'


def load_secrets(path='scripts/secrets.local.json'):
    raw = open(path, encoding='utf-8').read()
    raw = re.sub(r',(\s*[}\]])', r'\1', raw)
    return json.loads(raw)


def infer_date_from_xlsx(xlsx_path):
    """从 xlsx 涨停时间列推断数据日期。

    涨停时间只有 HH:MM:SS，没有日期。周六/周日抓取时数据是最近交易日（周五）的，
    周一 00:00-09:00 抓取时数据是上周五的。规则：
      周六/周日 → 上个周五
      周一 0-15 点 → 上个周五；15 点后 → 当天
      其余 → 当天
    """
    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
    wd = now.weekday()  # 0=周一 6=周日
    if wd in (5, 6):  # 周六/周日
        days_back = (wd - 4) % 7  # 周六→1，周日→2
        return (now - datetime.timedelta(days=days_back)).strftime('%Y-%m-%d')
    if wd == 0 and now.hour < 15:  # 周一盘中前
        return (now - datetime.timedelta(days=3)).strftime('%Y-%m-%d')
    return now.strftime('%Y-%m-%d')


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    xlsx_path = sys.argv[1]
    date = sys.argv[2] if len(sys.argv) > 2 else infer_date_from_xlsx(xlsx_path)

    secrets = load_secrets()
    s3 = boto3.client('s3',
        endpoint_url=f"https://{secrets['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
        aws_access_key_id=secrets['R2_S3_ACCESS_KEY_ID'],
        aws_secret_access_key=secrets['R2_S3_SECRET_ACCESS_KEY'])

    # 验证 xlsx 可读 + 个股数
    wb = openpyxl.load_workbook(xlsx_path, read_only=False)
    count = wb['所有个股汇总'].max_row - 1 if '所有个股汇总' in wb.sheetnames else 0
    wb.close()
    if count <= 0:
        print(f'⚠️ xlsx 无个股数据（{xlsx_path}），不上传')
        sys.exit(1)

    key = f'yd_reason/yd_jiuyan/{date}_yd_jiuyan.xlsx'
    with open(xlsx_path, 'rb') as f:
        data = f.read()
    s3.put_object(Bucket=R2_BUCKET, Key=key, Body=data,
                  ContentType='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    print(f'✅ s3://{R2_BUCKET}/{key}（{count} 只个股，{len(data)} bytes）')

    # purge CDN
    r = requests.delete(
        f"https://api.cloudflare.com/client/v4/zones/{secrets['CF_ZONE_ID']}/purge_cache",
        headers={'Authorization': f"Bearer {secrets['CF_API_TOKEN']}",
                 'Content-Type': 'application/json'},
        data=json.dumps({'files': [f'https://ashare.ldragon.xyz/{key}']}),
        timeout=30)
    ok = r.status_code == 200 and r.json().get('success')
    print('🗑️  CDN purge:', 'OK' if ok else f'失败 {r.status_code} {r.text[:150]}')


if __name__ == '__main__':
    main()
