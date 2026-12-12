#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
语雀小记抓取模块
================

在浏览器登录态下，通过语雀网页 API 分页抓取「小记」并写入本地 sqlite。
本模块不能脱离浏览器会话独立运行（需要语雀网页登录 cookie），
请在豆包工作模式的浏览器会话中调用。

典型调用方式（豆包工作模式中执行）：

    import sys
    sys.path.insert(0, "<工具目录绝对路径>")
    import fetch_notes

    # 全量抓取
    fetch_notes.fetch_all(bu)

    # 只抓 2026 年 1-6 月（按创建时间，含两端月份）
    fetch_notes.fetch_all(bu, start="2026-01", end="2026-06")

    # 只抓 2025 年 3 月
    fetch_notes.fetch_all(bu, start="2025-03", end="2025-03")

    # 之后生成 HTML
    #   python3 yuque_notes.py export --from 2026-01 --to 2026-06

抓取策略：
  - limit=20（语雀 API 上限），每页间隔 ≥1 秒，避免 IP 限流
  - 边抓边写库（INSERT OR REPLACE，幂等，可随时中断续跑）
  - 失败自动重试 2 次，重试间隔 3 秒
  - 指定时间段时：
      * 语雀只接受 order=content_updated_at（传 created_at 返回 422），
        所以统一按更新时间倒序扫描
      * 整页 updated_at 都早于起始月即提前停止（created_at <= updated_at，
        后面的页不可能再命中）
      * 入库前再按 created_at 本地过滤，保证只写区间内的小记

数据表结构与路径常量见 yuque_common.py。
"""
import json
import time
from pathlib import Path

from yuque_common import (
    API_BASE, DEFAULT_DB, DEFAULT_LIMIT, DEFAULT_ORDER,
    REQUEST_INTERVAL, append_sync_log, build_page_js, db_snapshot, init_db,
    month_label, describe_period, month_range_utc, normalize_month, parse_ts, save_notes,
)

MAX_RETRY = 2            # 单页失败重试次数
RETRY_INTERVAL = 3.0     # 重试间隔（秒）


# ---------- 单页抓取 ----------

def fetch_one_page(bu, offset, limit=DEFAULT_LIMIT, api=API_BASE,
                   order=DEFAULT_ORDER):
    """在浏览器会话中抓取一页，返回 (has_more, notes列表) 或抛错"""
    js = build_page_js(offset, limit, api, order)
    out = bu.js(js)
    data = json.loads(out)
    if data.get("error"):
        raise RuntimeError("API 错误: %s (offset=%d)" % (data["error"], offset))
    return data.get("has_more", False), data.get("notes", [])


def can_stop_early(notes, lo):
    """
    按更新时间倒序扫描时，判断是否可以安全停止。

    依据：created_at <= updated_at 恒成立。若整页的 updated_at 都早于起始月，
    则后面所有页（按 updated_at 降序）的 created_at 也一定早于起始月，
    不可能再命中区间，可以停。

    语雀只接受 order=content_updated_at（传 created_at 会 422），
    所以按创建时间排序提前停止不可用，这里是唯一安全且有效的提前停止条件。
    """
    if lo is None or not notes:
        return False
    times = [t for t in (parse_ts(n.get("updated_at")) for n in notes) if t]
    if not times:
        return False
    return all(t < lo for t in times)


def _in_range(note, lo, hi):
    """判断小记创建时间是否落在 [lo, hi) 内"""
    dt = parse_ts(note.get("created_at"))
    if dt is None:
        return False
    if lo is not None and dt < lo:
        return False
    if hi is not None and dt >= hi:
        return False
    return True


# ---------- 抓取主循环 ----------

def fetch_all(bu, db_path=None, start_offset=0, max_pages=None,
              interval=REQUEST_INTERVAL, verbose=True, auto_save=True,
              start=None, end=None, fast=None, incremental=False):
    """
    循环抓取小记并写入 sqlite；可选只抓指定时间段。

    参数：
      bu           浏览器会话库（页面上下文中已绑定，需提供 .js(code) 方法）
      db_path      数据库路径（默认 <工具目录>/data/yuque_notes.db）
      start_offset 起始 offset（默认 0；断点续跑可传上次进度）
      max_pages    最多抓取页数（默认 None=全部；每页 20 条）
      interval     请求间隔秒数（默认 1.2，勿低于 1）
      verbose      是否打印进度
      auto_save    是否边抓边写库（默认 True）
      start        起始月份（含），YYYY-MM 或 YYYY-MM-DD；None 表示不限
      end          结束月份（含），YYYY-MM 或 YYYY-MM-DD；None 表示不限
      incremental  增量模式（默认 False=全量）：
                     True  = 从最新开始翻，遇到「整页都没有新增或更新」就停，
                             日常同步用这个，通常几秒到几十秒
                     False = 翻完所有页，可补回历史漏抓的数据
                     指定 start/end 时以时间段为准，incremental 不生效
      fast         已废弃，保留仅为兼容旧调用：语雀只接受 order=content_updated_at，
                     传 created_at 会 422，因此提前停止改由 updated_at 判断

    返回：dict{
      total / matched / scanned / pages / db_path /
      start / end / mode / stopped_early
    }
      total   入库条数（= matched）
      matched 落在时间段内的条数
      scanned 实际扫描到的条数
      mode    'incremental' | 'all' | 'range_updated_sorted' | 'full_scan_filtered'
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

    conn = init_db(db_path)
    before_ids = {r[0] for r in conn.execute("SELECT id FROM notes")}
    seen_ids = set()

    # 增量模式：记下库里每条小记的更新时间，用来判断「这一页有没有新东西」
    incremental = bool(incremental) and not ranged
    known_updated = {}
    if incremental:
        known_updated = {i: (u or "") for i, u in
                         conn.execute("SELECT id, updated_at FROM notes")}
        if verbose:
            print("同步模式: 增量（遇到整页无新增/无修改就停）")
    elif verbose and not ranged:
        print("同步模式: 全量（翻完所有页，可补回历史漏抓）")

    # 排序策略：语雀只接受 content_updated_at（传 created_at 会 422），
    # 所以统一按更新时间倒序扫描，靠 can_stop_early() 安全提前停止。
    order = DEFAULT_ORDER
    if ranged and verbose:
        print("时间段抓取模式: 按更新时间倒序 + 整页早于起始月即停止")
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
    last_upd = None          # 上一页最后一条的 updated_at，用于判断跨页是否仍倒序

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

            # 整页 updated_at 都早于起始月 → 后面不可能再命中，停。
            # 停之前再确认排序确实在倒序（含跨页衔接），防止置顶等异常导致误停。
            page_upd = [t for t in (parse_ts(n.get("updated_at")) for n in notes) if t]
            in_order = all(page_upd[i] >= page_upd[i + 1]
                           for i in range(len(page_upd) - 1))
            if in_order and last_upd is not None and page_upd:
                in_order = last_upd >= page_upd[0]
            if page_upd:
                last_upd = page_upd[-1]

            if can_stop_early(notes, lo):
                if in_order:
                    stopped_early = True
                    if verbose:
                        print("  已在 offset %d 提前停止（本页更新时间全部早于 %s）"
                              % (offset, month_label(start_m)))
                    break
                if verbose:
                    print("  本页已早于 %s 但排序不连续，继续扫描以免漏抓"
                          % month_label(start_m))

            kept = notes if not ranged else [
                n for n in notes if _in_range(n, lo, hi)
            ]

            # 统计本页真正有变化的条数（新 id，或更新时间变新）
            changed = sum(
                1 for n in kept
                if n.get("id") not in known_updated
                or (n.get("updated_at") or "") > known_updated[n.get("id")]
            )

            if auto_save and kept:
                save_notes(conn, kept)
            for n in kept:
                known_updated[n.get("id")] = n.get("updated_at") or ""
            seen_ids.update(n.get("id") for n in kept)
            scanned += len(notes)
            matched += len(kept)
            pages += 1

            # 增量模式：整页都没变化就没必要再往后翻了（本页已是库内最新状态）
            if incremental and notes and changed == 0:
                stopped_early = True
                if verbose:
                    print("  已在 offset %d 停止：本页 %d 条均无新增或修改"
                          % (offset, len(notes)))
                offset += DEFAULT_LIMIT
                break
            if verbose and (pages <= 2 or pages % 10 == 0 or not has_more):
                print("  offset %-5d 本页 %d 条 / 命中 %d（累计扫描 %d，命中 %d）%s"
                      % (offset, len(notes), len(kept), scanned, matched,
                         "" if has_more else "已到末页"))
            offset += DEFAULT_LIMIT
            guard += 1
            time.sleep(interval)

        db_total, db_latest = db_snapshot(conn)
    finally:
        conn.close()

    if ranged:
        mode = "range_updated_sorted" if stopped_early else "full_scan_filtered"
    elif incremental:
        mode = "incremental"
    else:
        mode = "all"

    added = len(seen_ids - before_ids)

    # 记录同步日志（写入失败不影响抓取结果）
    append_sync_log(
        mode=mode, scanned=scanned, added=added,
        total=db_total, latest=db_latest,
        note=("范围 %s" % describe_period(start_m, end_m)) if ranged
        else ("增量同步" if incremental else "全量扫描"),
    )

    return {
        "total": matched if ranged else scanned,
        "matched": matched,
        "scanned": scanned,
        "added": added,
        "pages": pages,
        "db_path": str(db_path),
        "db_total": db_total,
        "db_latest": db_latest,
        "start": start_m,
        "end": end_m,
        "mode": mode,
        "stopped_early": stopped_early,
        "incremental": incremental,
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
    print("在豆包工作模式中执行 fetch_all(bu, start=..., end=...)，")
    print("或参考 README.md 的「抓取数据」章节。")


if __name__ == "__main__":
    main()