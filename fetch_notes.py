#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
语雀小记抓取模块
================

在浏览器登录态下，通过语雀网页 API 分页抓取「小记」数据并写入本地 sqlite。
本模块不能脱离浏览器会话独立运行（需要语雀网页登录 cookie），
请在豆包浏览器会话（mac_computer_use_tool + plane="bu"）中调用。

典型调用方式（豆包工作模式中执行）：

    import sys
    sys.path.insert(0, "/Users/ahlon/Doubao/chats/2026-09-20/new-chat-3/yuque_notes_tool")
    import seed_browser_use as bu
    import fetch_notes

    # 1) 先打开语雀小记页面（确认登录态）
    bu.navigate("https://www.yuque.com/dashboard/notes")
    bu.wait_for_load()

    # 2) 循环抓取全部小记，写入 sqlite（默认 data/yuque_notes.db）
    fetch_notes.fetch_all(bu)

    # 3) 之后运行主程序生成 HTML：
    #    python3 yuque_notes.py export

抓取策略（与方案一致）：
  - limit=20（语雀 API 上限），每页间隔 >= 1 秒，避免 IP 限流
  - 边抓边写库（INSERT OR REPLACE，幂等，可随时中断续跑）
  - 失败自动重试 2 次，重试间隔 3 秒

数据表结构（自动创建）：
  notes(id INTEGER PRIMARY KEY,
        created_at TEXT, updated_at TEXT, published_at TEXT,
        tags TEXT, word_count INTEGER, content TEXT)
"""
import json
import sqlite3
import time
from pathlib import Path

# 默认数据库路径（与 yuque_notes.py 保持一致）
TOOL_DIR = Path(__file__).resolve().parent
DEFAULT_DB = TOOL_DIR / "data" / "yuque_notes.db"

# 语雀小记列表 API（浏览器登录态下可访问）
API_BASE = "https://www.yuque.com/api/modules/note/notes/NoteController/index"
DEFAULT_LIMIT = 20          # 语雀 API 单页上限
REQUEST_INTERVAL = 1.2      # 请求间隔（秒），>= 1 秒避免限流
MAX_RETRY = 2               # 单页失败重试次数
RETRY_INTERVAL = 3.0        # 重试间隔（秒）

# 单页抓取 JS（在浏览器会话内通过 bu.js 执行；fetch 携带登录 cookie）
PAGE_JS = r"""
(async () => {
  const offset = %(offset)d;
  const limit = %(limit)d;
  const url = '%(api)s?offset=' + offset + '&q=&filter_type=all&status=0&merge_dynamic_data=0&order=content_updated_at&with_pinned_notes=true&limit=' + limit;
  const r = await fetch(url, {credentials: 'include'});
  if (!r.ok) return JSON.stringify({error: 'http_' + r.status});
  const j = await r.json();
  const notes = (j.notes || []).map(n => ({
    id: n.id,
    created_at: n.created_at,
    updated_at: n.updated_at,
    published_at: n.published_at,
    tags: JSON.stringify(n.tags || []),
    word_count: n.word_count,
    content: n.content ? n.content.abstract : null
  }));
  return JSON.stringify({has_more: j.has_more === true, notes: notes});
})()
"""


def build_page_js(offset, limit=DEFAULT_LIMIT, api=API_BASE):
    """构造单页抓取 JS 字符串"""
    return PAGE_JS % {"offset": offset, "limit": limit, "api": api}


def _init_db(db_path):
    """初始化数据库表（幂等）"""
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """CREATE TABLE IF NOT EXISTS notes (
          id INTEGER PRIMARY KEY,
          created_at TEXT,
          updated_at TEXT,
          published_at TEXT,
          tags TEXT,
          word_count INTEGER,
          content TEXT
        )"""
    )
    conn.commit()
    return conn


def _save_page(conn, notes):
    """将一页小记写入数据库（INSERT OR REPLACE，幂等）"""
    rows = [
        (n["id"], n["created_at"], n["updated_at"], n["published_at"],
         n["tags"], n["word_count"], n["content"])
        for n in notes
    ]
    conn.executemany(
        "INSERT OR REPLACE INTO notes VALUES (?,?,?,?,?,?,?)", rows
    )
    conn.commit()
    return len(rows)


def fetch_one_page(bu, offset, limit=DEFAULT_LIMIT, api=API_BASE):
    """在浏览器会话中抓取一页，返回 (has_more, notes列表) 或抛错"""
    js = build_page_js(offset, limit, api)
    out = bu.js(js)
    data = json.loads(out)
    if data.get("error"):
        raise RuntimeError("API 错误: %s (offset=%d)" % (data["error"], offset))
    return data.get("has_more", False), data.get("notes", [])


def fetch_all(bu, db_path=None, start_offset=0, max_pages=None,
              interval=REQUEST_INTERVAL, verbose=True, auto_save=True):
    """
    循环抓取全部小记并写入 sqlite。

    参数：
      bu          浏览器会话库（seed_browser_use，已在豆包环境注入）
      db_path     数据库路径（默认 <工具目录>/data/yuque_notes.db）
      start_offset 起始 offset（默认 0；断点续跑可传上次进度）
      max_pages    最多抓取页数（默认 None=全部；每页 20 条）
      interval     请求间隔秒数（默认 1.2，勿低于 1）
      verbose      是否打印进度
      auto_save    是否边抓边写库（默认 True）

    返回：dict{total, pages, db_path}
    """
    db_path = Path(db_path) if db_path else DEFAULT_DB
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = _init_db(db_path)

    offset = start_offset
    has_more = True
    total = 0
    pages = 0
    guard = 0
    max_pages = max_pages if max_pages is not None else float("inf")

    try:
        while has_more and pages < max_pages and guard < 10000:
            last_err = None
            for attempt in range(MAX_RETRY + 1):
                try:
                    has_more, notes = fetch_one_page(bu, offset)
                    last_err = None
                    break
                except Exception as e:
                    last_err = e
                    if verbose:
                        print("  第 %d 页抓取失败(%s)，重试 %d/%d ..."
                              % (offset, e, attempt + 1, MAX_RETRY))
                    time.sleep(RETRY_INTERVAL)
            if last_err is not None:
                raise last_err

            if auto_save:
                _save_page(conn, notes)
            total += len(notes)
            pages += 1
            if verbose:
                print("  offset %d → %d 条 (累计 %d, has_more=%s)"
                      % (offset, len(notes), total, has_more))
            offset += DEFAULT_LIMIT
            guard += 1
            time.sleep(interval)
    finally:
        conn.close()

    return {"total": total, "pages": pages, "db_path": str(db_path)}


# ---------- 命令行说明 ----------

def main():
    print(__doc__)
    print("当前默认数据库: %s" % DEFAULT_DB)
    print()
    print("本模块不能在纯命令行下抓取（需要浏览器登录态）。")
    print("请在豆包工作模式中让助手执行抓取，或参考 README.md。「抓取数据」章节。")


if __name__ == "__main__":
    main()
