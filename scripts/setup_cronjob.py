#!/usr/bin/env python3
"""在 cron-job.org 创建/更新一个任务，定时触发本仓库的 GitHub Actions workflow_dispatch。

前置：
  - 环境变量 CRONJOB_API_KEY：cron-job.org 账户的 API Key。
  - 环境变量 GITHUB_PAT：有 workflow_dispatch 权限的 GitHub PAT。

说明：
  - 触发地址固定为 gen-video.yml 的 workflow_dispatch。
  - 北京时间 21:00（周一~周五）=> cron-job.org 时区 Asia/Shanghai，cron "0 21 * * 1-5"。
    （晚于 summary_today 产出 docx 的时间，确保 ashare/summary_today/<date>_summary_today.docx 已上传）
  - 若已存在同 URL 的任务则更新，否则新建。
"""
import json
import os
import sys

import requests
import urllib3
urllib3.disable_warnings()

CRONJOB_BASE = "https://api.cron-job.org"
REPO = os.environ.get("GITHUB_REPO", "Dragontxl/one_minute_recap")
DISPATCH_URL = (
    f"https://api.github.com/repos/{REPO}/actions/workflows/gen-video.yml/dispatches"
)
GITHUB_PAT = os.environ.get("GITHUB_PAT", "")

CRON_EXPR = "0 21 * * 1-5"          # 21:00 北京，周一~周五
TIMEZONE = "Asia/Shanghai"
JOB_TITLE = f"[word2video] {REPO} 每日复盘视频生成"


def _auth():
    key = os.environ.get("CRONJOB_API_KEY")
    if not key:
        sys.exit("缺少环境变量 CRONJOB_API_KEY（cron-job.org 账户 API Key）")
    return (key, "")  # cron-job.org 用 Basic auth，用户名=apiKey，密码空


def _job_payload():
    if not GITHUB_PAT:
        sys.exit("缺少环境变量 GITHUB_PAT（用于 workflow_dispatch 鉴权）")
    return {
        "job": {
            "url": DISPATCH_URL,
            "enabled": True,
            "schedule": CRON_EXPR,
            "timezone": TIMEZONE,
            "requestMethod": 1,  # 1 = POST
            "headers": [
                {"name": "Content-Type", "value": "application/json"},
                {"name": "Authorization", "value": f"Bearer {GITHUB_PAT}"},
                {"name": "Accept", "value": "application/vnd.github+json"},
                {"name": "X-GitHub-Api-Version", "value": "2022-11-28"},
            ],
            "postData": json.dumps({"ref": "main", "inputs": {"force_run": False}}),
            "title": JOB_TITLE,
        }
    }


def main():
    auth = _auth()
    try:
        r = requests.get(f"{CRONJOB_BASE}/jobs", auth=auth, timeout=20, verify=False)
        r.raise_for_status()
        jobs = r.json().get("jobs", [])
    except Exception as e:
        sys.exit(f"获取已有任务失败: {e}")

    existing_id = None
    for j in jobs:
        if (j.get("job", {}).get("url") or "").rstrip("/") == DISPATCH_URL.rstrip("/"):
            existing_id = j.get("id")
            break

    payload = _job_payload()
    if existing_id:
        r = requests.put(f"{CRONJOB_BASE}/jobs/{existing_id}", auth=auth,
                         json=payload, timeout=20, verify=False)
        verb = "更新"
    else:
        r = requests.post(f"{CRONJOB_BASE}/jobs", auth=auth,
                          json=payload, timeout=20, verify=False)
        verb = "创建"
    print(f"状态码: {r.status_code}")
    print(r.text[:500])
    if r.status_code in (200, 201):
        print(f"[OK] 已{verb} cron-job.org 任务：{JOB_TITLE}")
        print(f"     触发地址: {DISPATCH_URL}")
        print(f"     计划: {CRON_EXPR} ({TIMEZONE}, 周一~周五)")
    else:
        print("[FAIL] 任务未成功创建，请检查 CRONJOB_API_KEY / GITHUB_PAT 与网络。")


if __name__ == "__main__":
    main()
