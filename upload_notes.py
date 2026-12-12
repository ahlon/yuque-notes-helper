#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把导出的按月 Markdown 上传到语雀知识库（增量）
==============================================

做什么：
  exports/yyyy/小记｜yyyy年MM月.md  →  语雀知识库同名文档

增量怎么判断：
  sqlite 里存一张 uploads 表（repo + 标题 → doc_id + 正文 sha256）。
  每篇先算正文哈希，和上次上传时一致就跳过；变了才 PUT 覆盖。
  这样每天跑也只会动当月那一篇，其余 71 篇一次请求都不发。

目录怎么处理：
  语雀 v2 接口里 PUT /repos/{book_id}/toc 支持 appendNode。
  上传时先读目录，找不到本年「yyyy年」分组就建一个，再把新文档尾插进去；
  已经在目录里的文档不会重复插入。

用法（一般通过 yuque_sync.py upload 调用）：

    import upload_notes
    stats = upload_notes.upload_all("ahlon/vle8dq", "exports")
"""
import hashlib
import re
import sqlite3
from datetime import datetime, timezone, timedelta
from pathlib import Path

import yuque_api
from yuque_api import YuqueError

CST = timezone(timedelta(hours=8))

SCHEMA = """
CREATE TABLE IF NOT EXISTS uploads (
    repo         TEXT NOT NULL,
    title        TEXT NOT NULL,
    doc_id       INTEGER,
    path         TEXT,
    content_hash TEXT,
    body_len     INTEGER,
    uploaded_at  TEXT,
    PRIMARY KEY (repo, title)
);
"""


def _now():
    return datetime.now(CST).strftime("%Y-%m-%d %H:%M")


def _hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def init_upload_table(db_path):
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def load_uploaded(db_path, repo):
    """读出该知识库已上传记录：标题 → (doc_id, hash)"""
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT title, doc_id, content_hash FROM uploads WHERE repo = ?", (repo,)
        ).fetchall()
    finally:
        conn.close()
    return {r[0]: (r[1], r[2]) for r in rows}


def save_uploaded(db_path, repo, title, doc_id, path, content_hash, body_len):
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT OR REPLACE INTO uploads "
            "(repo, title, doc_id, path, content_hash, body_len, uploaded_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (repo, title, doc_id, str(path), content_hash, body_len, _now()),
        )
        conn.commit()
    finally:
        conn.close()


def scan_files(out_dir, start=None, end=None):
    """扫出 exports/yyyy/小记｜yyyy年MM月.md，返回 [(月份, Path)]"""
    out_dir = Path(out_dir)
    items = []
    for path in sorted(out_dir.glob("*/小记｜*年*月.md")):
        m = re.search(r"小记｜(\d{4})年(\d{2})月\.md$", path.name)
        if not m:
            continue
        month = "%s-%s" % (m.group(1), m.group(2))
        if start and month < start:
            continue
        if end and month > end:
            continue
        items.append((month, path))
    return items


def _year_folder(repo_id, toc, year):
    """找到「yyyy年」分组节点；没有就建一个，返回 uuid"""
    label = "%s年" % year
    for node in toc:
        if node.get("type") == "TITLE" and node.get("title") == label:
            return node["uuid"]

    yuque_api.append_toc_node(repo_id, target_uuid="", node_type="TITLE", title=label)
    toc[:] = yuque_api.get_toc_by_id(repo_id)
    for node in toc:
        if node.get("type") == "TITLE" and node.get("title") == label:
            return node["uuid"]
    raise YuqueError(0, "创建年份分组失败：%s" % label)


def upload_all(repo, out_dir, db_path, start=None, end=None, dry_run=False,
               force=False, interval=1.0, place_toc=True, log=print):
    """
    增量上传。dry_run=True 只算差异、不发写请求。
    返回统计字典：updated / created / skipped / placed / unplaced / failed / errors
    """
    init_upload_table(db_path)
    files = scan_files(out_dir, start, end)
    stats = {"total": len(files), "updated": 0, "created": 0, "skipped": 0,
             "placed": 0, "unplaced": [], "failed": 0, "errors": []}
    if not files:
        return stats

    repo_info = yuque_api.get_repo(repo)
    repo_id = repo_info["id"]
    log("知识库：%s（%s），待处理 %d 个月" % (repo_info["name"], repo, len(files)))

    remote = {d["title"]: d for d in yuque_api.list_docs(repo)}
    uploaded = load_uploaded(db_path, repo)
    remote_ids = {d["id"] for d in remote.values()}

    for month, path in files:
        title = path.stem
        body = yuque_api.strip_local_links(path.read_text(encoding="utf-8"))
        digest = _hash(body)

        stored_id, stored_hash = uploaded.get(title, (None, None))
        doc_id = stored_id if stored_id in remote_ids else None
        if doc_id is None and title in remote:
            doc_id = remote[title]["id"]

        if not force and doc_id and stored_hash == digest:
            stats["skipped"] += 1
            log("  %s  未变化，跳过" % title)
            continue

        if dry_run:
            kind = "更新" if doc_id else "新建"
            log("  %s  [预演] 将%s（%d 字符）" % (title, kind, len(body)))
            stats["updated" if doc_id else "created"] += 1
            continue

        try:
            if doc_id:
                yuque_api.update_doc(repo, doc_id, title, body)
                stats["updated"] += 1
                log("  %s  已更新（%d 字符）" % (title, len(body)))
            else:
                doc = yuque_api.create_doc(repo, title, body)
                doc_id = doc["id"]
                remote[title] = doc
                stats["created"] += 1
                log("  %s  已新建（%d 字符）" % (title, len(body)))
            save_uploaded(db_path, repo, title, doc_id, path, digest, len(body))
        except YuqueError as exc:
            stats["failed"] += 1
            stats["errors"].append("%s: %s" % (title, exc))
            log("  %s  失败：%s" % (title, exc))
        finally:
            yuque_api._throttle(interval)

    if dry_run or not place_toc:
        return stats

    # ---- 目录：把不在目录里的月份文档插到对应年份分组下 ----
    toc = yuque_api.get_toc_by_id(repo_id)
    placed_titles = {n.get("title") for n in toc if n.get("type") == "DOC"}
    for month, path in files:
        title = path.stem
        if title in placed_titles:
            continue
        year = month.split("-")[0]
        doc = remote.get(title)
        if not doc:
            continue
        try:
            folder_uuid = _year_folder(repo_id, toc, year)
            yuque_api.append_toc_node(repo_id, target_uuid=folder_uuid,
                                      node_type="DOC", doc_ids=[doc["id"]])
            stats["placed"] += 1
            placed_titles.add(title)
            log("  %s  已归入「%s年」目录" % (title, year))
        except YuqueError as exc:
            stats["unplaced"].append(title)
            stats["errors"].append("目录 %s: %s" % (title, exc))
            log("  %s  入目录失败：%s" % (title, exc))

    return stats