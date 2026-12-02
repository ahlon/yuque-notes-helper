#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
语雀小记抓取模块
================

在浏览器登录态下，通过语雀网页 API 分页抓取「小记」数据并写入本地 sqlite。
本模块不能脱离浏览器会话独立运行（需要语雀网页登录 cookie），
请在豆包浏览器会话中调用（内置浏览器 browser_operator 或 browser_use）。

典型调用方式（豆包工作模式中执行）：

    import sys
    sys.path.insert(0, "/Users/ahlon/Doubao/chats/2026-09-20/new-chat-3/yuque-notes-helper")
    import fetch_notes

    # 全量抓取
    fetch_notes.fetch_all(bu)

    # 只抓 2026 年 1-6 月（按创建时间，含两端月份）
    fetch_notes.fetch_all(bu, start="2026-01", end="2026-06")

    # 只抓 2025 年 3 月
    fetch_notes.fetch_all(bu, start="2025-03", end="2025-03")

    # 之后生成 HTML：
    #   python3 yuque_notes.py export --from 2026-01 --to 2026-06

抓取策略：
  - limit=20（语雀 API 上限），每页间隔 >= 1 秒，避免 IP 限流
  - 边抓边写库（INSERT OR REPLACE，幂等，可随时中断续跑）
  - 失败自动重试 2 次，重试间隔 3 秒
  - 指定时间段时：
      * 先探测服务端是否支持 order=created_at（按创建时间降序）
      * 支持 → 按创建时间排序，翻到早于起始月的整页即提前停止
      * 不支持 → 回退默认排序（按更新时间），全量扫描并在本地按创建时间过滤
      * 两种路径入库结果一致（只写区间内的小记）

数据表结构（自动创建）：
  notes(id INTEGER PRIMARY KEY,
        created_at TEXT, updated_at TEXT, published_at TEXT,
        tags TEXT, word_count INTEGER, content TEXT)
"""
import json
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

# 默认数据库路径（与 yuque_notes.py 保持一致）
TOOL_DIR = Path(__file__).resolve().parent
DEFAULT_DB = TOOL_DIR / "data" / "yuque_notes.db"

# 语雀小记列表 API（浏览器登录态下可访问）
API_BASE = "https://www.yuque.com/api/modules/note/notes/NoteController/index"
DEFAULT_LIMIT = 20          # 语雀 API 单页上限
DEFAULT_ORDER = "content_updated_at"   # 默认排序（接口默认值）
CREATED_ORDER = "created_at"           # 期望的创建时间排序
REQUEST_INTERVAL = 1.2      # 请求间隔（秒），>= 1 秒避免限流
MAX_RETRY = 2               # 单页失败重试次数
RETRY_INTERVAL = 3.0        # 重试间隔（秒）

CST = timezone(timedelta(hours=8))

# 单页抓取 JS（在浏览器会话内通过 bu.js 执行；fetch 携带登录 cookie）
PAGE_JS = r"""
(async () => {
  const offset = %(offset)d;
  const limit = %(limit)d;
  const order = '%(order)s';
  const url = '%(api)s?offset=' + offset + '&q=&filter_type=all&status=0&merge_dynamic_data=0&order=' + order + '&with_pinned_notes=true&limit=' + limit;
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


# ---------- 时间处理 ----------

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


def _parse_ts(ts):
    """解析 UTC ISO8601 字符串为 aware datetime"""
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except Exception:
        return None


def _in_range(note, lo, hi):
    """判断小记创建时间是否落在 [lo, hi) 内"""
    dt = _parse_ts(note.get("created_at"))
    if dt is None:
        return False
    if lo is not None and dt < lo:
        return False
    if hi is not None and dt >= hi:
        return False
    return True


def month_label(month_key):
    """YYYY-MM → YYYY年MM月"""
    y, m = month_key.split("-")
    return "%s年%s月" % (y, m)


# ---------- 抓取 ----------

def build_page_js(offset, limit=DEFAULT_LIMIT, api=API_BASE, order=DEFAULT_ORDER):
    """构造单页抓取 JS 字符串"""
    return PAGE_JS % {"offset": offset, "limit": limit, "api": api, "order": order}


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


def fetch_one_page(bu, offset, limit=DEFAULT_LIMIT, api=API_BASE,
                   order=DEFAULT_ORDER):
    """在浏览器会话中抓取一页，返回 (has_more, notes列表) 或抛错"""
    js = build_page_js(offset, limit, api, order)
    out = bu.js(js)
    data = json.loads(out)
    if data.get("error"):
        raise RuntimeError("API 错误: %s (offset=%d)" % (data["error"], offset))
    return data.get("has_more", False), data.get("notes", [])


def detect_created_order(bu, limit=DEFAULT_LIMIT, interval=REQUEST_INTERVAL):
    """
    探测服务端是否真的按 created_at 降序返回。

    抽样两页（最多 40 条），要求：
      - 每页内 created_at 非递增
      - 跨页衔接（第一页末条 >= 第二页首条）

    返回 True 表示可以安全地按创建时间提前停止；否则 False。
    任何异常/不确定都返回 False（回退全量扫描，保证不漏数据）。
    """
    try:
        has_more1, page1 = fetch_one_page(bu, 0, limit=limit, order=CREATED_ORDER)
        if len(page1) < 2:
            return False
        times1 = [t for t in (_parse_ts(n.get("created_at")) for n in page1) if t]
        if len(times1) < 2:
            return False
        if any(times1[i] < times1[i + 1] for i in range(len(times1) - 1)):
            return False

        if not has_more1:
            # 只有一页数据：排序无关紧要，不做提前停止
            return False

        time.sleep(interval)
        _, page2 = fetch_one_page(bu, limit, limit=limit, order=CREATED_ORDER)
        times2 = [t for t in (_parse_ts(n.get("created_at")) for n in page2) if t]
        if not times2:
            return False
        if any(times2[i] < times2[i + 1] for i in range(len(times2) - 1)):
            return False
        if times1[-1] < times2[0]:
            return False
        return True
    except Exception:
        return False


def fetch_all(bu, db_path=None, start_offset=0, max_pages=None,
              interval=REQUEST_INTERVAL, verbose=True, auto_save=True,
              start=None, end=None, fast=None):
    """
    循环抓取小记并写入 sqlite；可选只抓指定时间段。

    参数：
      bu           浏览器会话库（页面上下文中已绑定）
      db_path      数据库路径（默认 <工具目录>/data/yuque_notes.db）
      start_offset 起始 offset（默认 0；断点续跑可传上次进度）
      max_pages    最多抓取页数（默认 None=全部；每页 20 条）
      interval     请求间隔秒数（默认 1.2，勿低于 1）
      verbose      是否打印进度
      auto_save    是否边抓边写库（默认 True）
      start        起始月份（含），YYYY-MM 或 YYYY-MM-DD；None 表示不限
      end          结束月份（含），YYYY-MM 或 YYYY-MM-DD；None 表示不限
      fast         是否尝试按创建时间排序 + 提前停止：
                     None（默认）= 自动探测服务端是否支持
                     True          = 直接尝试（探测失败仍会自动回退）
                     False         = 不探测，始终全量扫描

    返回：dict{
      total / matched / scanned / pages / db_path /
      start / end / mode
    }
      total   入库条数（= matched）
      matched 落在时间段内的条数
      scanned 实际扫描到的条数
      mode    'all' | 'created_at_sorted' | 'full_scan_filtered'
    """
    db_path = Path(db_path) if db_path else DEFAULT_DB

    # 参数校验与范围准备
    start_m = normalize_month(start)
    end_m = normalize_month(end)
    if start_m and end_m and start_m > end_m:
        raise ValueError("起始月份不能晚于结束月份（%s > %s）"
                         % (month_label(start_m), month_label(end_m)))
    lo, hi = month_range_utc(start_m, end_m)
    ranged = bool(start_m or end_m)

    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = _init_db(db_path)

    # 选择排序策略
    use_created_order = False
    if ranged and fast is not False:
        use_created_order = True if fast is True else detect_created_order(
            bu, interval=interval)
        if verbose:
            print("时间段抓取模式: %s"
                  % ("按创建时间排序 + 提前停止" if use_created_order
                     else "全量扫描 + 本地按创建时间过滤"))
    order = CREATED_ORDER if use_created_order else DEFAULT_ORDER
    if ranged and verbose:
        scope = []
        if start_m:
            scope.append("从 %s" % month_label(start_m))
        if end_m:
            scope.append("至 %s" % month_label(end_m))
        print("目标范围: %s（含边界月份）" % " ".join(scope))

    offset = start_offset
    has_more = True
    pages = 0
    scanned = 0
    matched = 0
    guard = 0
    max_pages = max_pages if max_pages is not None else float("inf")
    stopped_early = False

    try:
        while has_more and pages < max_pages and guard < 10000:
            last_err = None
            for attempt in range(MAX_RETRY + 1):
                try:
                    has_more, notes = fetch_one_page(bu, offset, order=order)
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

            page_times = [t for t in (_parse_ts(n.get("created_at")) for n in notes) if t]

            # 按创建时间降序时，整页都早于起始月即可停止
            if use_created_order and lo is not None and page_times:
                if all(t < lo for t in page_times):
                    stopped_early = True
                    if verbose:
                        print("  已在 offset %d 提前停止（本页全部早于 %s）"
                              % (offset, month_label(start_m)))
                    break

            kept = notes if not ranged else [
                n for n in notes if _in_range(n, lo, hi)
            ]

            if auto_save and kept:
                _save_page(conn, kept)
            scanned += len(notes)
            matched += len(kept)
            pages += 1
            if verbose:
                print("  offset %d → %d 条，命中 %d 条 (累计扫描 %d / 命中 %d, has_more=%s)"
                      % (offset, len(notes), len(kept), scanned, matched, has_more))
            offset += DEFAULT_LIMIT
            guard += 1
            time.sleep(interval)
    finally:
        conn.close()

    if ranged:
        mode = "created_at_sorted" if use_created_order else "full_scan_filtered"
    else:
        mode = "all"

    return {
        "total": matched if ranged else scanned,
        "matched": matched,
        "scanned": scanned,
        "pages": pages,
        "db_path": str(db_path),
        "start": start_m,
        "end": end_m,
        "mode": mode,
        "stopped_early": stopped_early,
    }


def fetch_range(bu, start=None, end=None, **kwargs):
    """
    只抓取指定时间段（按创建时间，含边界月份）的语义化包装。

    fetch_range(bu, "2026-01", "2026-06")
    fetch_range(bu, "2025-03", "2025-03")
    fetch_range(bu, end="2024-12")
    """
    return fetch_all(bu, start=start, end=end, **kwargs)


# ---------- 命令行说明 ----------

def main():
    print(__doc__)
    print("当前默认数据库: %s" % DEFAULT_DB)
    print()
    print("本模块不能在纯命令行下抓取（需要浏览器登录态）。")
    print("在豆包工作模式中让助手执行 fetch_all(bu, start=..., end=...)，")
    print("或参考 README.md 的「抓取数据」章节。")


if __name__ == "__main__":
    main()
