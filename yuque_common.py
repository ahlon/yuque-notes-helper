#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
语雀小记工具 · 共享基础模块
============================

被 yuque_notes.py（导出 / 统计 / CLI）与 fetch_notes.py（抓取）共同引用，
集中存放路径常量、时区、月份工具、单页抓取 JS 与数据库读写，
避免两个模块各维护一份相同实现。

本模块不依赖其他项目内模块，也不依赖第三方库。
"""
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ---------- 路径默认值 ----------

TOOL_DIR = Path(__file__).resolve().parent
DEFAULT_DB = TOOL_DIR / "data" / "yuque_notes.db"
DEFAULT_OUT = TOOL_DIR / "exports"
DEFAULT_LOG = TOOL_DIR / "SYNC_LOG.md"

CST = timezone(timedelta(hours=8))

# ---------- 语雀接口参数 ----------

API_BASE = "https://www.yuque.com/api/modules/note/notes/NoteController/index"
DEFAULT_LIMIT = 20            # 语雀 API 单页上限（超过返回 422）
DEFAULT_ORDER = "content_updated_at"   # 接口默认排序（按更新时间降序）
CREATED_ORDER = "created_at"           # 期望的创建时间排序（服务端未必支持）
REQUEST_INTERVAL = 1.2        # 请求间隔（秒），≥1 秒避免限流

# 单页抓取 JS：在已登录语雀的页面上下文里执行，fetch 携带 cookie
PAGE_JS_TEMPLATE = r"""
(async () => {
  const offset = %(offset)d;
  const limit = %(limit)d;
  const url = '%(api)s?offset=' + offset + '&q=&filter_type=all&status=0&merge_dynamic_data=0&order=%(order)s&with_pinned_notes=true&limit=' + limit;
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


def build_page_js(offset, limit=DEFAULT_LIMIT, api=API_BASE, order=DEFAULT_ORDER):
    """构造单页抓取 JS 字符串"""
    return PAGE_JS_TEMPLATE % {
        "offset": offset, "limit": limit, "api": api, "order": order
    }


# ---------- 月份与时间 ----------

def normalize_month(text):
    """将 YYYY-MM / YYYY-MM-DD 归一化为 YYYY-MM；空值返回 None"""
    if not text:
        return None
    s = str(text).strip()
    m = re.fullmatch(r"(\d{4})[-/.](\d{1,2})(?:[-/.](\d{1,2}))?", s)
    if not m:
        raise ValueError("时间格式不正确：%s（支持 YYYY-MM 或 YYYY-MM-DD）" % text)
    year = int(m.group(1))
    month = int(m.group(2))
    day = m.group(3)
    if not 1 <= month <= 12:
        raise ValueError("月份超出范围：%s" % text)
    if day is not None and not 1 <= int(day) <= 31:
        raise ValueError("日期超出范围：%s" % text)
    return "%04d-%02d" % (year, month)


def month_label(month_key):
    """YYYY-MM → YYYY年MM月"""
    y, m = month_key.split("-")
    return "%s年%s月" % (y, m)


def describe_period(start, end):
    """时间段的中文描述"""
    if start and end:
        return "%s 至 %s" % (month_label(start), month_label(end))
    if start:
        return "%s 起" % month_label(start)
    if end:
        return "截至 %s" % month_label(end)
    return ""


def month_range_utc(start_month=None, end_month=None):
    """
    把 YYYY-MM 区间转换为 UTC 时间范围 [lo, hi)（按北京时间归月）。

    返回 (lo, hi)，任一为 None 表示该侧不限制。
    """
    lo = hi = None
    if start_month:
        y, m = (int(x) for x in start_month.split("-"))
        lo = datetime(y, m, 1, tzinfo=CST).astimezone(timezone.utc)
    if end_month:
        y, m = (int(x) for x in end_month.split("-"))
        ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
        hi = datetime(ny, nm, 1, tzinfo=CST).astimezone(timezone.utc)
    return lo, hi


def parse_ts(ts):
    """解析 UTC ISO8601 字符串为北京时间 datetime；失败返回 None"""
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(CST)
    except Exception:
        return None


def now_cst():
    """当前北京时间"""
    return datetime.now(CST)


# ---------- 数据库 ----------

CREATE_TABLE_SQL = """CREATE TABLE IF NOT EXISTS notes (
  id INTEGER PRIMARY KEY,
  created_at TEXT,
  updated_at TEXT,
  published_at TEXT,
  tags TEXT,
  word_count INTEGER,
  content TEXT
)"""

COLUMNS = ("id", "created_at", "updated_at", "published_at",
           "tags", "word_count", "content")


def init_db(db_path):
    """初始化数据库表（幂等），返回连接"""
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute(CREATE_TABLE_SQL)
    conn.commit()
    return conn


def _to_row(note):
    """把一条接口数据规整为可直接入库的行（tags 序列化、类型收敛）"""
    row = []
    for col in COLUMNS:
        val = note.get(col)
        if col == "tags":
            if val is None:
                val = "[]"
            elif not isinstance(val, str):
                val = json.dumps(val, ensure_ascii=False)
        elif col == "word_count":
            val = int(val) if isinstance(val, (int, float)) else 0
        elif col == "id":
            val = int(val)
        row.append(val)
    return tuple(row)


TRUNC_MARK = "note-viewmore"   # 列表接口对长小记的截断标记


def looks_truncated(content):
    """判断正文是否只是列表摘要（被 note-viewmore 标记截断）"""
    return bool(content) and TRUNC_MARK in content


def save_notes(conn, notes):
    """
    批量写入小记（按 id 幂等），返回写入条数。

    防降级：列表接口对长小记只给截断摘要，若库内已有未被截断的完整正文，
    则保留旧正文、只更新时间与标签等元数据，避免完整内容被摘要覆盖掉。
    """
    if not notes:
        return 0
    rows = [_to_row(n) for n in notes]
    ids = [r[0] for r in rows]
    placeholders = ",".join("?" * len(ids))
    old = {i: c for i, c in conn.execute(
        "SELECT id, content FROM notes WHERE id IN (%s)" % placeholders, ids)}

    replace_rows, metadata_only = [], []
    for r in rows:
        prev = old.get(r[0])
        if looks_truncated(r[6]) and prev and not looks_truncated(prev):
            metadata_only.append(r)
        else:
            replace_rows.append(r)

    if replace_rows:
        conn.executemany(
            "INSERT OR REPLACE INTO notes VALUES (?,?,?,?,?,?,?)", replace_rows
        )
    if metadata_only:
        conn.executemany(
            "UPDATE notes SET created_at=?, updated_at=?, published_at=?, "
            "tags=?, word_count=? WHERE id=?",
            [(r[1], r[2], r[3], r[4], r[5], r[0]) for r in metadata_only],
        )
    conn.commit()
    return len(rows)


def db_snapshot(conn):
    """返回 (总条数, 最新更新时间-北京时间字符串)"""
    total = conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
    latest = conn.execute("SELECT MAX(updated_at) FROM notes").fetchone()[0]
    dt = parse_ts(latest)
    return total, (dt.strftime("%Y-%m-%d %H:%M") if dt else "-")


# ---------- 同步日志 ----------

LOG_HEADER = """# 语雀小记同步日志

每次抓取结束后自动追加一行，用于回看抓取时间线。时间为北京时间。

| 同步时间 | 方式 | 扫描 | 新增 | 库内条数 | 最新更新 | 备注 |
|---|---|---|---|---|---|---|
"""


def append_sync_log(time_text="", mode="-", scanned=0, added=0,
                    total=None, latest="-", note="", path=None):
    """
    追加一条同步记录到 Markdown 日志（SYNC_LOG.md）。

    只做追加，不改写历史行；文件不存在时自动写入表头。
    任何异常都静默返回 False，绝不影响抓取主流程。
    """
    path = Path(path) if path else DEFAULT_LOG
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fresh = not path.exists() or path.stat().st_size == 0
        line = "| %s | %s | %s | %s | %s | %s | %s |\n" % (
            time_text or now_cst().strftime("%Y-%m-%d %H:%M"),
            mode, scanned, added,
            "-" if total is None else total, latest, note or "-",
        )
        with path.open("a", encoding="utf-8") as f:
            if fresh:
                f.write(LOG_HEADER)
            f.write(line)
        return True
    except Exception:
        return False