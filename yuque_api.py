#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
语雀 OpenAPI 客户端
===================

只封装「上传导出的 Markdown 到知识库」需要的那几个接口：
读知识库、列文档、读/新建/更新文档、读目录。

token 来源（按优先级）：
  1. 环境变量 YUQUE_TOKEN
  2. ~/.yuque-notes-helper/token（纯文本，一行）
  3. ~/.agents/skills/yuque/.env 里的 TOKEN / YUQUE_TOKEN

限流：语雀对 token 调用比较严，实测会偶发 429。这里统一做
「请求间隔 ≥ interval」+「429/5xx 指数退避重试」，避免批量上传时被掐断。
"""
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

API_ROOT = "https://www.yuque.com/api/v2"
USER_AGENT = "yuque-notes-helper"
MAX_RETRY = 3
RETRY_BASE = 5.0          # 秒；每次重试翻倍

_last_call = [0.0]        # 上一次请求时间，用于限速


class YuqueError(Exception):
    """接口错误，带状态码，便于上层判断 401 / 429 等"""

    def __init__(self, status, message):
        self.status = status
        self.message = message
        super().__init__("[%s] %s" % (status, message))


def load_token():
    """按约定顺序找 token，找不到返回 None"""
    token = os.environ.get("YUQUE_TOKEN", "").strip()
    if token:
        return token

    local = Path.home() / ".yuque-notes-helper" / "token"
    if local.exists():
        text = local.read_text(encoding="utf-8").strip()
        if text:
            return text

    env_file = Path.home() / ".agents" / "skills" / "yuque" / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if "TOKEN" not in line.upper() or "=" not in line:
                continue
            value = line.split("=", 1)[1].strip().strip('"').strip("'")
            if value:
                return value
    return None


def _throttle(interval):
    elapsed = time.time() - _last_call[0]
    if elapsed < interval:
        time.sleep(interval - elapsed)
    _last_call[0] = time.time()


def api(method, path, body=None, token=None, interval=1.0, timeout=90):
    """调用一个 v2 接口，返回 JSON 的 data 部分"""
    token = token or load_token()
    if not token:
        raise YuqueError(401, "没有找到语雀 token（YUQUE_TOKEN / ~/.yuque-notes-helper/token）")

    url = path if path.startswith("http") else API_ROOT + path
    payload = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "X-Auth-Token": token,
        "User-Agent": USER_AGENT,
        "Content-Type": "application/json",
    }

    last_error = None
    for attempt in range(MAX_RETRY + 1):
        _throttle(interval)
        req = urllib.request.Request(url, data=payload, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            status = exc.code
            try:
                detail = json.loads(raw)
                message = detail.get("message") or detail.get("code") or raw[:200]
            except Exception:
                detail, message = None, raw[:200]

            # 429 / 5xx：退避后重试；其余直接抛
            if status in (429, 500, 502, 503, 504) and attempt < MAX_RETRY:
                wait = RETRY_BASE * (2 ** attempt)
                print("    接口 %s，%.0f 秒后重试（%d/%d）" % (status, wait, attempt + 1, MAX_RETRY))
                time.sleep(wait)
                last_error = YuqueError(status, message)
                continue
            raise YuqueError(status, message)
        except urllib.error.URLError as exc:
            if attempt < MAX_RETRY:
                wait = RETRY_BASE * (2 ** attempt)
                print("    网络异常（%s），%.0f 秒后重试（%d/%d）"
                      % (str(exc.reason)[:60], wait, attempt + 1, MAX_RETRY))
                time.sleep(wait)
                last_error = YuqueError(0, str(exc.reason))
                continue
            raise YuqueError(0, str(exc.reason))

    raise last_error or YuqueError(0, "请求失败")


# ---------- 具体接口 ----------

def get_repo(repo):
    """repo 形如 ahlon/vle8dq，返回知识库信息"""
    return api("GET", "/repos/%s" % repo)["data"]


def list_docs(repo, limit=100):
    """列出知识库全部文档（自动翻页）"""
    docs, offset = [], 0
    while True:
        page = api("GET", "/repos/%s/docs?limit=%d&offset=%d" % (repo, limit, offset))["data"]
        docs.extend(page)
        if len(page) < limit:
            break
        offset += limit
    return docs


def get_toc(repo):
    """读取知识库目录（包含年份目录与文档节点）"""
    return api("GET", "/repos/%s/toc" % repo)["data"]


def get_doc(repo, doc_id):
    return api("GET", "/repos/%s/docs/%s" % (repo, doc_id))["data"]


def create_doc(repo, title, body, slug=None):
    """新建文档；slug 缺省时用标题 hash，避免冲突"""
    import hashlib
    slug = slug or hashlib.md5((title + str(time.time())).encode("utf-8")).hexdigest()
    body_payload = {"title": title, "slug": slug, "public": 0,
                    "body": body, "format": "markdown"}
    return api("POST", "/repos/%s/docs" % repo, body_payload)["data"]


def update_doc(repo, doc_id, title, body):
    """覆盖更新文档正文（保持标题不变）"""
    return api("PUT", "/repos/%s/docs/%s" % (repo, doc_id),
               {"title": title, "body": body, "format": "markdown"})["data"]


def strip_local_links(markdown_text):
    """
    去掉只对本地文件系统有意义的行：
      > 返回索引：../00-索引.md
      > 索引：00-索引.md
    """
    out = []
    for line in markdown_text.splitlines():
        if re.match(r"^>\s*(返回索引|索引)\s*[：:]", line):
            continue
        out.append(line)
    return "\n".join(out).rstrip() + "\n"

def get_toc_by_id(repo_id):
    """按 book_id 读目录（TOC 写接口只认 book_id，不认 namespace）"""
    return api("GET", "/repos/%s/toc" % repo_id)["data"]


def append_toc_node(repo_id, target_uuid="", node_type="DOC", title=None,
                    doc_ids=None, visible=1):
    """
    往目录里尾插一个节点。
    target_uuid 为空表示插到根；node_type 取 DOC / TITLE / LINK。
    返回接口的目录快照。
    """
    payload = {"action": "appendNode", "action_mode": "child",
               "target_uuid": target_uuid, "type": node_type, "visible": visible}
    if doc_ids:
        payload["doc_ids"] = list(doc_ids)
    if title:
        payload["title"] = title
    return api("PUT", "/repos/%s/toc" % repo_id, payload)
