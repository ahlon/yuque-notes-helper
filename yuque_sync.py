#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
语雀小记 · 命令行同步入口（Playwright 持久登录态）
==================================================

为什么需要这个文件
------------------
语雀小记没有公开 OpenAPI，只能带网页登录 cookie 调用内部接口。
fetch_notes.py 需要一个「能在已登录页面里执行 JS」的会话对象，
本文件用 Playwright 的持久化 profile 提供这个会话，于是抓取可以纯命令行完成。

首次使用
--------
    python3 yuque_sync.py login      # 弹出浏览器，登录一次，登录态存本地 profile

之后每次同步
------------
    python3 yuque_sync.py fetch                      # 增量：只抓有变化的，几秒到几十秒
    python3 yuque_sync.py fetch --full               # 全量：翻完所有页，补历史漏抓
    python3 yuque_sync.py fetch --from 2026-11       # 只抓 2026-11 至今
    python3 yuque_sync.py fetch --from 2026-09 --to 2026-10   # 指定区间（含边界月）
    python3 yuque_sync.py fetch --show               # 显示浏览器窗口（排查问题）
    python3 yuque_sync.py status                     # 看库里现在有多少条
    python3 yuque_sync.py export                     # 抓完顺手导出 HTML + Markdown

退出码：0 成功；2 未登录；3 接口异常；1 参数/运行错误。
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

from yuque_common import (
    DEFAULT_DB, DEFAULT_LIMIT, DEFAULT_OUT, build_page_js, db_snapshot,
    describe_period, month_label, normalize_month, parse_ts,
)

NOTES_URL = "https://www.yuque.com/dashboard/notes"
LOGIN_URL = "https://www.yuque.com/login"
PROFILE_DIR = Path(os.environ.get(
    "YUQUE_PROFILE", Path.home() / ".yuque-notes-helper" / "profile"))
CHANNEL_NOTE = "内置 Chromium（Playwright），登录态仅存本机 profile，不上传任何服务器"

# 未登录时接口返回的状态码
AUTH_ERRORS = {"http_401", "http_403"}


# ---------- 浏览器会话 ----------

class PageSession:
    """把 Playwright 的 page 包成 fetch_notes 需要的会话对象（只要 .js）"""

    def __init__(self, page):
        self.page = page

    def js(self, code):
        return self.page.evaluate(code)


def launch_context(pw, headless):
    return pw.chromium.launch_persistent_context(
        user_data_dir=str(PROFILE_DIR),
        headless=headless,
        viewport={"width": 1280, "height": 900},
        args=["--window-size=1280,900"],
    )


def probe_login(page):
    """
    在页面上下文里请求一页小记，判断登录态。

    返回 (state, status)：
      state = "ok" | "unauth" | "error"
    """
    try:
        out = page.evaluate(build_page_js(0, 1))
        data = json.loads(out)
    except Exception as exc:                       # 页面还没就绪、被风控拦截等
        return "error", str(exc)[:120]
    if data.get("error"):
        err = str(data["error"])
        if err in AUTH_ERRORS:
            return "unauth", err
        return "error", err
    return "ok", "200"


def safe_goto(page, url, tries=3):
    """
    打开页面。首次启动浏览器可能很慢，所以用 commit + 重试，
    并在超时后继续等待 DOM，避免冷启动把第一次登录挡在门外。
    """
    last = None
    for _ in range(tries):
        try:
            page.goto(url, wait_until="commit", timeout=30000)
            try:
                page.wait_for_load_state("domcontentloaded", timeout=20000)
            except Exception:
                pass                       # 页面已在，DOM 慢一点不影响后续探测
            return True
        except Exception as exc:
            last = exc
            time.sleep(2)
    print("页面打开失败：%s" % str(last)[:120])
    return False


def goto_notes(page):
    ok = safe_goto(page, NOTES_URL)
    try:
        page.wait_for_timeout(1000)
    except Exception:
        pass
    return ok


# ---------- 子命令 ----------

def do_login(pw, wait_seconds=600):
    """
    在已启动的 Playwright 实例里走一次登录：弹窗 → 等登录 → 保存登录态。
    返回 True 表示登录成功。cmd_login 与 fetch 自动补登录都复用它。
    """
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    ctx = launch_context(pw, headless=False)
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    safe_goto(page, LOGIN_URL)

    print("浏览器已打开，请在窗口里登录语雀（扫码或账号密码都行）。")
    print("登录成功后会自动保存，无需手动关闭；最长等 %d 秒。" % wait_seconds)
    deadline = time.time() + wait_seconds
    on_notes = False
    try:
        while time.time() < deadline:
            time.sleep(3)
            try:
                url = page.url
                if "yuque.com" not in url or "/login" in url:
                    continue
                # 登录后只切到小记页一次，之后反复探测，避免每轮都刷新
                if not on_notes:
                    if not goto_notes(page):
                        continue
                    on_notes = True
                state, detail = probe_login(page)
                if state == "ok":
                    print("登录成功，登录态已保存到：%s" % PROFILE_DIR)
                    return True
                if state == "error":
                    print("  探测异常：%s（继续等待登录）" % detail)
                    on_notes = False
            except Exception:
                continue
    finally:
        ctx.close()
    print("等待超时，仍未检测到有效登录态。可重跑 python3 yuque_sync.py login。")
    return False


def open_notes_session(pw, headless):
    """打开浏览器并落到小记页，返回 (ctx, page)；打不开返回 (None, None)"""
    ctx = launch_context(pw, headless=headless)
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    if not goto_notes(page):
        ctx.close()
        return None, None
    return ctx, page


def cmd_login(args):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        ok = do_login(pw, args.wait)
    return 0 if ok else 2


def cmd_fetch(args):
    from playwright.sync_api import sync_playwright
    import fetch_notes

    start = normalize_month(args.start)
    end = normalize_month(args.end)
    if start and end and start > end:
        print("起始月份不能晚于结束月份：%s > %s" % (start, end))
        return 1

    with sync_playwright() as pw:
        ctx, page = open_notes_session(pw, headless=not args.show)
        if ctx is None:
            print("打不开语雀小记页，检查网络后重试。")
            return 3

        state, detail = probe_login(page)
        if state == "unauth":
            print("登录态已失效（%s）。" % detail)
            if args.no_auto_login:
                print("已指定 --no-auto-login，跳过自动登录。请手动执行：python3 yuque_sync.py login")
                ctx.close()
                return 2
            print("自动进入登录流程，登录成功后接着同步……")
            ctx.close()
            if not do_login(pw, args.login_wait):
                return 2
            ctx, page = open_notes_session(pw, headless=not args.show)
            if ctx is None:
                print("登录后仍打不开小记页，检查网络后重试。")
                return 3
            state, detail = probe_login(page)
            if state != "ok":
                print("登录后探测仍失败（%s），可加 --show 观察页面。" % detail)
                ctx.close()
                return 2
        elif state == "error":
            print("接口调用异常：%s" % detail)
            print("如果是 http_429，说明被限流；等几分钟再试，或加 --show 观察页面。")
            ctx.close()
            return 3

        scope = describe_period(start, end) if (start or end) else "全部小记"
        print("开始同步：%s（数据库 %s）" % (scope, args.db))
        if args.full and (start or end):
            print("提示：已指定 --from/--to，按时间段处理，--full 不生效。")
        bu = PageSession(page)
        try:
            res = fetch_notes.fetch_all(
                bu,
                db_path=args.db,
                start=start,
                end=end,
                interval=args.interval,
                max_pages=args.max_pages,
                start_offset=args.offset,
                incremental=not args.full,
            )
        except Exception as exc:
            print("同步中断：%s" % exc)
            print("已入库的数据不受影响，重跑同一条命令会接着抓（幂等）。")
            ctx.close()
            return 3
        ctx.close()

    mode_text = {
        "incremental": "增量",
        "all": "全量",
        "range_updated_sorted": "时间段（提前停止）",
        "full_scan_filtered": "时间段（扫完整个历史）",
    }.get(res["mode"], res["mode"])
    print()
    print("完成：%s · %s，扫描 %d 条，命中 %d 条，新增 %d 条，共 %d 页"
          % (scope, mode_text, res["scanned"], res["matched"], res["added"],
             res["pages"]))
    print("数据库现有 %d 条，最新更新时间 %s" % (res["db_total"], res["db_latest"]))
    if res.get("stopped_early"):
        print("（已提前停止，后面的数据都是库里已同步过的）")
    print("提示：需要按月文件就跑 python3 yuque_sync.py export")
    return 0


def cmd_export(args):
    import yuque_notes

    argv = ["export", "--db", args.db, "--out", args.out]
    if args.start:
        argv += ["--from", args.start]
    if args.end:
        argv += ["--to", args.end]
    return yuque_notes.main(argv)


UPLOAD_MODES = {
    "incremental": "增量：只传正文有变化的月份（按哈希判断）",
    "range": "时间段：范围内所有月份全部重传",
    "full": "全量：所有月份全部重传",
}


def cmd_upload(args):
    """上传导出的 Markdown 到语雀知识库（增量 / 时间段 / 全量）"""
    import upload_notes
    import yuque_api

    try:
        start = normalize_month(args.start)
        end = normalize_month(args.end)
    except ValueError as exc:
        print("参数有误：%s" % exc)
        return 1
    if start and end and start > end:
        print("起始月份不能晚于结束月份：%s > %s" % (start, end))
        return 1

    mode = args.mode
    if args.full:
        mode = "full"
    if mode == "range" and not (start or end):
        print("时间段模式要说明范围，例如：")
        print("  python3 yuque_sync.py upload --mode range --from 2026-11 --to 2026-11")
        print("只想传某个月，也可以只写一头：--from 2026-11")
        return 1
    # 增量模式 + 时间段，等于「只在这个范围里找有变化的」；range/full 一律忽略哈希
    force = args.force or mode in ("range", "full")

    print("模式：%s" % UPLOAD_MODES[mode])
    if start or end:
        print("范围：%s" % describe_period(start, end))
    elif mode != "full":
        print("范围：全部月份")

    if not yuque_api.load_token():
        print("没有找到语雀 token。任选一种方式提供：")
        print("  1. 环境变量 YUQUE_TOKEN=xxx")
        print("  2. 写入 ~/.yuque-notes-helper/token（一行纯文本）")
        return 2

    try:
        stats = upload_notes.upload_all(
            args.repo, args.out, args.db, start=start, end=end,
            dry_run=args.dry_run, force=force, interval=args.interval,
            place_toc=not args.no_toc,
        )
    except yuque_api.YuqueError as exc:
        print("上传中断：%s" % exc)
        if exc.status == 401:
            print("提示：token 无效或已过期，换成新的 X-Auth-Token 再试。")
        elif exc.status == 429:
            print("提示：被限流了，等几分钟重跑，已上传的部分不会重复处理。")
        return 3

    print()
    head = "预演结果" if args.dry_run else "完成"
    print("%s：共 %d 个月，新建 %d，更新 %d，跳过 %d（未变化），失败 %d"
          % (head, stats["total"], stats["created"], stats["updated"],
             stats["skipped"], stats["failed"]))
    if stats["placed"]:
        print("已归入年份目录：%d 篇" % stats["placed"])
    if stats["unplaced"]:
        print("以下月份没能自动归入目录，可在语雀里手动拖一下：%s"
              % "、".join(stats["unplaced"]))
    for err in stats["errors"][:5]:
        print("  失败明细：%s" % err)
    if args.dry_run:
        print("（这是预演，语雀那边没有发生任何改动）")
    else:
        print("知识库：https://www.yuque.com/%s" % args.repo)
    return 0 if stats["failed"] == 0 else 3


def cmd_status(args):
    db = Path(args.db)
    if not db.exists():
        print("数据库不存在：%s" % db)
        return 1
    import sqlite3
    conn = sqlite3.connect(db)
    total, latest = db_snapshot(conn)
    rows = conn.execute(
        "SELECT substr(created_at,1,7) m, COUNT(*) c FROM notes "
        "GROUP BY m ORDER BY m DESC LIMIT 3").fetchall()
    conn.close()
    print("数据库：%s" % db)
    print("总条数：%d，最新更新：%s（北京时间）" % (total, latest))
    if rows:
        print("最近月份：" + "，".join("%s %d 条" % (m, c) for m, c in rows))
    print("登录态：%s" % ("已保存 " + str(PROFILE_DIR) if PROFILE_DIR.exists() else "未登录"))
    return 0


# ---------- 参数 ----------

SUB_HELP = {}


def _disp_width(text):
    """中文字符按 2 个字符宽度计算，保证帮助里的对齐不错位"""
    width = 0
    for ch in text:
        width += 2 if ord(ch) > 0x2E80 else 1
    return width


def _flag_signature(action):
    """把一个 argparse action 渲染成 `--from/--start YYYY-MM` 这样的签名"""
    if not action.option_strings:
        return (action.metavar or action.dest).upper()
    text = "/".join(action.option_strings)
    if action.nargs != 0:
        text += " " + (action.metavar or action.dest.upper())
    return text


def render_overview(parser):
    """不带参数时展示的完整说明：命令 + 每个命令的全部参数"""
    lines = []
    lines.append("语雀小记工具 · yuque-notes-helper")
    lines.append("")
    lines.append("用法：")
    lines.append("  python3 yuque_sync.py <命令> [参数]")
    lines.append("  python3 yuque_sync.py help <命令>      # 看某个命令的全部参数")
    lines.append("")
    lines.append("命令：")
    for name, sp in SUB_HELP.items():
        desc = sp.description or ""
        lines.append("  %-7s %s" % (name, desc))
        flags = [a for a in sp._actions
                 if a.dest not in ("help",) and a.option_strings]
        if not flags:
            continue
        width = max(_disp_width(_flag_signature(a)) for a in flags)
        for a in flags:
            sig = _flag_signature(a)
            pad = " " * (width - _disp_width(sig))
            lines.append("          %s%s  %s" % (sig, pad, (a.help or "").strip()))
        lines.append("")
    lines.append("")
    lines.append("常用：")
    lines.append("  python3 yuque_sync.py login                 # 首次登录，或登录失效时重登")
    lines.append("  python3 yuque_sync.py fetch                 # 日常增量同步（十几秒）")
    lines.append("  python3 yuque_sync.py fetch --full          # 全量兜底（翻完所有页）")
    lines.append("  python3 yuque_sync.py fetch --from 2026-11  # 只抓某段时间")
    lines.append("  python3 yuque_sync.py export                # 生成按月 HTML + Markdown")
    lines.append("  python3 yuque_sync.py upload                # 增量上传 Markdown 到语雀知识库")
    lines.append("  python3 yuque_sync.py upload --from 2026-11 --to 2026-11   # 只在这个范围里找变化")
    lines.append("  python3 yuque_sync.py upload --mode range --from 2026-11    # 范围内强制重传")
    lines.append("  python3 yuque_sync.py upload --full         # 全量重传（忽略哈希）")
    lines.append("  python3 yuque_sync.py status                # 看库里多少条、登录态是否有效")
    lines.append("")
    lines.append("退出码：0 成功 / 2 未登录或登录失效 / 3 接口异常（含 429）/ 1 参数错误")
    return "\n".join(lines)


def print_help(topic=None):
    if topic:
        topic = topic.strip().lower()
        sp = SUB_HELP.get(topic)
        if sp is None:
            print("没有这个命令：%s" % topic)
            print("可用命令：%s" % "、".join(k for k in SUB_HELP if k != "help"))
            return 1
        sp.print_help()
        return 0
    print(render_overview(None))
    return 0


def cmd_help(args):
    return print_help(getattr(args, "topic", None))


def build_parser():
    p = argparse.ArgumentParser(
        prog="yuque_sync.py",
        description="语雀小记命令行同步（Playwright 持久登录态 → sqlite）",
        epilog="不带参数会打印完整说明；也可以用 help <命令> 看某个命令的参数。",
        add_help=False,
    )
    p.add_argument("-h", "--help", action="store_true", help="显示帮助")
    sub = p.add_subparsers(dest="command")

    p_login = sub.add_parser("login", help="首次登录（弹出浏览器，登录态存本地）",
                             description="登录语雀：弹出浏览器，登录成功后把登录态存到本地 profile")
    p_login.add_argument("--wait", type=int, default=600, metavar="秒", help="最长等待秒数（默认 600）")
    p_login.set_defaults(func=cmd_login)

    p_fetch = sub.add_parser("fetch", help="抓取小记写入 sqlite",
                             description="抓取小记写入 sqlite（默认增量；登录失效会自动弹登录）")
    p_fetch.add_argument("--from", "--start", dest="start", metavar="YYYY-MM",
                         help="起始月份（含边界月，可写 YYYY-MM-DD）")
    p_fetch.add_argument("--to", "--end", dest="end", metavar="YYYY-MM",
                         help="结束月份（含边界月，可写 YYYY-MM-DD）")
    p_fetch.add_argument("--db", default=str(DEFAULT_DB), metavar="路径", help="sqlite 路径（默认 data/yuque_notes.db）")
    p_fetch.add_argument("--interval", type=float, default=1.2,
                         metavar="秒", help="每页间隔秒数，勿低于 1（默认 1.2）")
    p_fetch.add_argument("--max-pages", type=int, default=None, metavar="页", help="最多抓多少页（每页 %d 条）" % DEFAULT_LIMIT)
    p_fetch.add_argument("--offset", type=int, default=0, metavar="偏移", help="起始 offset（断点续跑用）")
    p_fetch.add_argument("--full", action="store_true",
                         help="全量模式：翻完所有页（默认是增量，遇到无变化即停）")
    p_fetch.add_argument("--show", action="store_true", help="显示浏览器窗口，便于排查")
    p_fetch.add_argument("--no-auto-login", action="store_true",
                         help="登录失效时只提示，不自动弹出登录窗口")
    p_fetch.add_argument("--login-wait", type=int, default=300,
                         metavar="秒", help="自动登录最长等待秒数（默认 300）")
    p_fetch.set_defaults(func=cmd_fetch)

    p_export = sub.add_parser("export", help="从 sqlite 生成按月 HTML + Markdown",
                              description="从 sqlite 生成按月 HTML + Markdown（默认全量导出）")
    p_export.add_argument("--from", "--start", dest="start", metavar="YYYY-MM", help="起始月份")
    p_export.add_argument("--to", "--end", dest="end", metavar="YYYY-MM", help="结束月份")
    p_export.add_argument("--db", default=str(DEFAULT_DB), metavar="路径", help="sqlite 路径")
    p_export.add_argument("--out", default=str(DEFAULT_OUT), metavar="目录", help="输出目录（默认 exports/）")
    p_export.set_defaults(func=cmd_export)

    p_upload = sub.add_parser("upload", help="把导出的 Markdown 上传到语雀知识库（增量/时间段/全量）",
                               description="把 exports/ 里的按月 Markdown 上传到语雀知识库：默认增量，也可指定时间段或全量")
    p_upload.add_argument("--repo", default="ahlon/vle8dq", metavar="用户/知识库",
                          help="目标知识库（默认 ahlon/vle8dq 小记 · 小记整理）")
    p_upload.add_argument("--out", default=str(DEFAULT_OUT), metavar="目录",
                          help="导出目录（默认 exports/）")
    p_upload.add_argument("--db", default=str(DEFAULT_DB), metavar="路径",
                          help="记录增量状态的 sqlite（默认 data/yuque_notes.db）")
    p_upload.add_argument("-m", "--mode", choices=("incremental", "range", "full"),
                          default="incremental", metavar="模式",
                          help="incremental 增量（默认）/ range 时间段内全部重传 / full 全部重传")
    p_upload.add_argument("--from", "--start", dest="start", metavar="YYYY-MM",
                          help="起始月份（含），可写 YYYY-MM-DD")
    p_upload.add_argument("--to", "--end", dest="end", metavar="YYYY-MM",
                          help="结束月份（含），可写 YYYY-MM-DD")
    p_upload.add_argument("--full", action="store_true",
                          help="等同 --mode full：忽略哈希，所有月份重传")
    p_upload.add_argument("--force", action="store_true",
                          help="忽略哈希：配合 --from/--to 可只重传某几段")
    p_upload.add_argument("--dry-run", action="store_true", help="只对比差异，不改动语雀")
    p_upload.add_argument("--no-toc", action="store_true", help="不处理目录归类（只同步正文）")
    p_upload.add_argument("--interval", type=float, default=1.2, metavar="秒",
                          help="请求间隔秒数，勿低于 1（默认 1.2）")
    p_upload.set_defaults(func=cmd_upload)


    p_status = sub.add_parser("status", help="查看数据库与登录态",
                              description="查看本地库条数、最近月份、登录态路径")
    p_status.add_argument("--db", default=str(DEFAULT_DB), metavar="路径", help="sqlite 路径")
    p_status.set_defaults(func=cmd_status)

    p_help = sub.add_parser("help", help="查看帮助（help fetch 看某命令参数）",
                            description="查看帮助：不带参数看总览，带命令名看该命令的全部参数")
    p_help.add_argument("topic", nargs="?", metavar="命令", help="命令名，如 fetch")
    p_help.set_defaults(func=cmd_help)

    SUB_HELP.clear()
    for name in ("login", "fetch", "export", "upload", "status", "help"):
        SUB_HELP[name] = sub.choices[name]
    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "help", False):
        return print_help(None)
    if not getattr(args, "command", None):
        # 不带任何参数：打印完整说明，和 `help` 一致
        return print_help(None)
    try:
        return args.func(args) or 0
    except BrokenPipeError:
        # 输出被 `| head` 之类的管道提前关掉，安静退出即可
        try:
            sys.stdout.close()
        except Exception:
            pass
        return 0


if __name__ == "__main__":
    sys.exit(main())
