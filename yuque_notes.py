#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
语雀小记导出工具（主程序）
==========================

从本地 sqlite 数据库读取语雀小记数据，按月份生成独立 HTML 文件（含索引页），
供回顾、总结、分析或上传到网络知识库使用。

子命令：
  export   从 sqlite 生成按月 HTML 文件 + 索引页（默认行为）
  stats    查看本地数据库的统计信息（条数、时间范围、月度分布）
  fetch-js 输出抓取小记用的浏览器端 JS 模板（供浏览器会话执行，见 README）

用法示例：
  python3 yuque_notes.py export
  python3 yuque_notes.py export --db data/yuque_notes.db --out 导出
  python3 yuque_notes.py stats
  python3 yuque_notes.py fetch-js --offset 0 --limit 20

说明：抓取小记数据需要浏览器登录态（语雀网页版），无法在纯命令行完成，
     详见 README.md 中的「抓取数据」章节。
"""
import argparse
import html
import json
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote

# ---------- 默认路径 ----------
TOOL_DIR = Path(__file__).resolve().parent
DEFAULT_DB = TOOL_DIR / "data" / "yuque_notes.db"
DEFAULT_OUT = TOOL_DIR / "导出"

CST = timezone(timedelta(hours=8))

# ---------- lake HTML → 标准 HTML ----------


def parse_card_value(value):
    """解析 card 标签的 value 属性（data: + URL编码 JSON）"""
    if not value:
        return None
    if value.startswith("data:"):
        value = value[5:]
    try:
        return json.loads(unquote(value))
    except Exception:
        return None


def card_to_html(card_tag):
    """将 <card ...> 转换为标准 HTML"""
    m_name = re.search(r'name="([^"]+)"', card_tag)
    if not m_name:
        return ""
    name = m_name.group(1)
    m_val = re.search(r'value="([^"]*)"', card_tag)
    val = parse_card_value(m_val.group(1)) if m_val else None

    if name == "checkbox":
        checked = (val is True) or (str(val).lower() == "true")
        return "☑ " if checked else "☐ "

    if name == "hr":
        return "<hr>"

    if name == "image":
        if not val or not val.get("src"):
            return ""
        src = val["src"]
        alt = html.escape(val.get("name") or "图片")
        align = val.get("align") or "left"
        display = val.get("display") or "inline"
        if display == "block":
            margin = 'style="max-width:100%;height:auto;display:block;margin:%s auto"' % (
                "0 auto" if align == "center" else "0"
            )
        else:
            margin = 'style="max-width:100%;height:auto;vertical-align:middle"'
        return '<img src="%s" alt="%s" loading="lazy" %s>' % (html.escape(src), alt, margin)

    if name == "bookmarkInline":
        if not val:
            return ""
        src = val.get("src") or ""
        text = val.get("text") or (val.get("detail") or {}).get("title") or src
        return '<a href="%s" target="_blank" rel="noopener">%s</a>' % (html.escape(src), html.escape(text))

    if name == "bookmarklink":
        if not val:
            return ""
        src = val.get("src") or ""
        detail = val.get("detail") or {}
        title = detail.get("title") or val.get("text") or src
        url = detail.get("url") or src
        return '<div class="link-card"><a href="%s" target="_blank" rel="noopener">🔗 %s</a><div class="link-url">%s</div></div>' % (
            html.escape(url), html.escape(title), html.escape(src))

    if name == "thirdparty":
        if not val:
            return ""
        src = val.get("src") or val.get("url") or ""
        entrance = val.get("entrance") or val.get("type") or "外部视频"
        return '<div class="link-card"><a href="%s" target="_blank" rel="noopener">▶ 视频（%s）</a><div class="link-url">%s</div></div>' % (
            html.escape(src), html.escape(entrance), html.escape(src))

    if name == "yuque":
        if not val:
            return ""
        src = val.get("src") or val.get("url") or ""
        detail = val.get("detail") or {}
        title = detail.get("title") or "语雀文档"
        return '<div class="link-card"><a href="%s" target="_blank" rel="noopener">📄 %s</a><div class="link-url">%s</div></div>' % (
            html.escape(src), html.escape(title), html.escape(src))

    if name == "codeblock":
        if not val:
            return ""
        code = val.get("code") or ""
        lang = val.get("mode") or ""
        lang_attr = ' class="language-%s"' % html.escape(lang) if lang else ""
        return '<pre class="code-block"><code%s>%s</code></pre>' % (lang_attr, html.escape(code))

    # 其他未知卡片：尝试保留文字或忽略
    if val and isinstance(val, dict):
        text = val.get("text") or val.get("title") or val.get("src") or ""
        if text:
            return html.escape(str(text))
    return ""


def clean_lake_attrs(match):
    """清理标签内的 lake 特有属性，保留基础属性"""
    slash = match.group(1)    # 开闭标签的斜杠（空或 /）
    tag_name = match.group(2)  # 标签名
    inner = match.group(3)    # 属性部分
    cleaned = re.sub(r'\s+(?:data-lake-id|id|fid|list|margin|class)="[^"]*"', '', inner)
    return '<%s%s%s>' % (slash, tag_name, cleaned)


def convert_lake_to_html(content):
    """将 lake HTML 转为干净的标准 HTML 正文"""
    if not content:
        return ""
    text = content

    # 1. 删除 doctype 与 meta 头
    text = re.sub(r'<!doctype\s+lake[^>]*>', '', text, flags=re.I)
    text = re.sub(r'<meta[^>]*/?>', '', text)

    # 2. card 标签整体替换（先替换成对/自闭合 card）
    def replace_card(m):
        return card_to_html(m.group(0))
    text = re.sub(r'<card\b[^>]*>.*?</card>', replace_card, text, flags=re.S)
    text = re.sub(r'<card\b[^>]*/>', replace_card, text)

    # 3. cursor 标签：保留内部文本（语雀未完成输入也可能有内容）
    def keep_cursor_text(m):
        return m.group(1) if m.group(1) else ''
    text = re.sub(r'<cursor\b[^>]*>(.*?)</cursor>', keep_cursor_text, text, flags=re.S)
    text = re.sub(r'<cursor\b[^>]*/?>', '', text)

    # 4. 清理普通标签的 lake 特有属性
    text = re.sub(r'<(/?)([a-zA-Z][a-zA-Z0-9]*)\b([^>]*)>', clean_lake_attrs, text)

    # 5. 清理空段落（仅含空白/零宽字符/空br）
    text = re.sub(r'<p>\s*(?:​|&nbsp;|\s|<br\s*/?>)*\s*</p>', '', text)

    # 6. 清理多余的 <p><br></p> 空行（保留一个作为分隔）
    text = re.sub(r'(<p><br\s*/?></p>\s*){2,}', '<p><br></p>', text)

    # 7. 表格补充基础样式
    table_style = 'border="1" cellspacing="0" cellpadding="6" style="border-collapse:collapse;border:1px solid #d9d9d9"'
    if '<table' in text:
        if re.search(r'<table\b[^>]*border=', text) is None:
            text = re.sub(r'<table\b', '<table ' + table_style, text)

    return text.strip()


# ---------- 时间处理 ----------

def parse_ts(ts):
    """解析 ISO 时间 → 北京时间 datetime"""
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt.astimezone(CST)
    except Exception:
        return None


def now_cst():
    return datetime.now(CST)


# ---------- 导出 ----------

def extract_tag_names(tags_json):
    """从 tags JSON 中提取标签名列表"""
    tag_names = []
    try:
        tags = json.loads(tags_json) if tags_json else []
        for t in tags:
            if isinstance(t, dict) and t.get("name"):
                tag_names.append(t["name"])
    except Exception:
        pass
    return tag_names


def build_month_page(year, month, notes, exported_at):
    """生成单个月份的 HTML 页面"""
    article_html = []
    for n in notes:
        body = convert_lake_to_html(n["content"])
        tag_names = extract_tag_names(n["tags"])
        tag_html = ""
        if tag_names:
            tag_html = '<div class="tags">' + "".join(
                '<span class="tag">#%s</span>' % html.escape(name) for name in tag_names
            ) + "</div>"

        meta_parts = ['<span class="created">🕒 %s</span>' % n["created_at"].strftime("%Y-%m-%d %H:%M")]
        if n["updated_at"] and n["updated_at"] != n["created_at"]:
            meta_parts.append('<span class="updated">✎ 更新于 %s</span>' % n["updated_at"].strftime("%Y-%m-%d %H:%M"))
        meta_html = '<div class="meta">' + "".join(meta_parts) + "</div>"

        article_html.append(
            '<article class="note" id="note-%d">\n%s\n%s\n<div class="body">\n%s\n</div>\n</article>\n<hr class="divider">'
            % (n["id"], meta_html, tag_html, body if body else "<p><em>（无文字内容）</em></p>")
        )

    page = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>小记｜%s年%s月</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", "Segoe UI", sans-serif;
         max-width: 860px; margin: 0 auto; padding: 32px 24px 64px; color: #2b2b2b;
         line-height: 1.75; background: #fff; }
  header { margin-bottom: 32px; padding-bottom: 20px; border-bottom: 2px solid #ececec; }
  h1 { font-size: 26px; margin: 0 0 8px; }
  .subtitle { color: #8a8a8a; font-size: 14px; }
  .note { margin: 0 0 28px; }
  .meta { font-size: 13px; color: #8a8a8a; margin-bottom: 8px; }
  .meta .created { margin-right: 12px; }
  .tags { margin-bottom: 10px; }
  .tag { display: inline-block; background: #f2f4f7; color: #4b5563; border-radius: 12px;
         padding: 1px 10px; font-size: 12px; margin-right: 6px; }
  .body { font-size: 15px; overflow-wrap: break-word; }
  .body p { margin: 0.6em 0; }
  .body h1, .body h2, .body h3, .body h4 { margin: 1em 0 0.5em; line-height: 1.4; }
  .body ul, .body ol { padding-left: 1.6em; margin: 0.6em 0; }
  .body blockquote { margin: 0.8em 0; padding: 8px 16px; border-left: 4px solid #d0d7de;
                     background: #f6f8fa; color: #57606a; }
  .body pre { background: #f6f8fa; border: 1px solid #e2e5e9; border-radius: 6px;
              padding: 12px 16px; overflow-x: auto; font-size: 13px; line-height: 1.5; }
  .body code { font-family: "SF Mono", Menlo, Consolas, monospace; background: #f0f1f3;
               border-radius: 3px; padding: 1px 5px; font-size: 13px; }
  .body pre code { background: none; padding: 0; }
  .body table { border-collapse: collapse; margin: 12px 0; max-width: 100%%; }
  .body th, .body td { border: 1px solid #d9d9d9; padding: 6px 12px; }
  .body a { color: #2563eb; text-decoration: none; }
  .body a:hover { text-decoration: underline; }
  .body img { max-width: 100%%; height: auto; }
  .link-card { border: 1px solid #e2e5e9; border-radius: 6px; padding: 10px 14px;
               margin: 8px 0; background: #fafbfc; }
  .link-card a { font-weight: 500; }
  .link-url { font-size: 12px; color: #8a8a8a; margin-top: 2px; word-break: break-all; }
  hr.divider { border: none; border-top: 1px dashed #d9d9d9; margin: 32px 0; }
</style>
</head>
<body>
<header>
  <h1>小记｜%s年%s月</h1>
  <div class="subtitle">共 %d 条 · 按创建时间排序 · 导出于 %s</div>
</header>
%s
</body>
</html>
""" % (year, month, year, month, len(notes), exported_at, "\n".join(article_html))
    return page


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


def build_index(months, exported_at, period=None):
    """生成索引页面；period=(start, end) 时标注范围并生成范围索引"""
    index_rows = []
    for mk, cnt, name in months:
        y, m = mk.split("-")
        index_rows.append(
            '<tr><td><a href="%s">%s年%s月</a></td><td>%d 条</td></tr>'
            % (name, y, int(m), cnt)
        )
    total = sum(c for _, c, _ in months)
    first = months[0][0] if months else "-"
    last = months[-1][0] if months else "-"
    period_desc = describe_period(*period) if period else ""

    if period_desc:
        title = "语雀小记 · 索引（%s）" % period_desc
        subtitle = "共 %d 条小记，覆盖 %d 个文件 · 筛选范围 %s · 导出于 %s" % (
            total, len(months), period_desc, exported_at)
    else:
        title = "语雀小记 · 全部索引"
        subtitle = "共 %d 条小记（%s 至 %s），按月份归档 %d 个文件 · 导出于 %s" % (
            total, first, last, len(months), exported_at)

    index_html = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<title>%s</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif;
         max-width: 720px; margin: 0 auto; padding: 40px 24px; color: #2b2b2b; line-height: 1.7; }
  h1 { font-size: 24px; }
  table { border-collapse: collapse; width: 100%%; margin-top: 20px; }
  th, td { border-bottom: 1px solid #ececec; padding: 8px 12px; text-align: left; font-size: 14px; }
  th { color: #8a8a8a; font-weight: 500; }
  a { color: #2563eb; text-decoration: none; }
  a:hover { text-decoration: underline; }
</style>
</head>
<body>
<h1>%s</h1>
<p>%s</p>
<table>
<tr><th>月份</th><th>条数</th></tr>
%s
</table>
</body>
</html>
""" % (title, title, subtitle, "\n".join(index_rows))
    return index_html


def build_index_filename(start, end):
    """按范围生成索引文件名；全量时用默认名"""
    if start and end:
        scope = month_label(start) if start == end else "%s-%s" % (month_label(start), month_label(end))
    elif start:
        scope = "%s起" % month_label(start)
    elif end:
        scope = "截至%s" % month_label(end)
    else:
        return "00-索引.html"
    return "00-索引｜%s.html" % scope



def cmd_export(args):
    """export 子命令：从 sqlite 生成按月 HTML + 索引（可限定时间段）"""
    db_path = Path(args.db)
    out_dir = Path(args.out)

    # 解析时间段参数
    try:
        start = normalize_month(getattr(args, "start", None))
        end = normalize_month(getattr(args, "end", None))
    except ValueError as e:
        print("错误：%s" % e)
        return 1
    if start and end and start > end:
        print("错误：起始月份不能晚于结束月份（%s > %s）" % (month_label(start), month_label(end)))
        return 1

    if not db_path.exists():
        print("错误：数据库不存在：%s" % db_path)
        print("提示：先抓取数据（见 README「抓取数据」章节），或使用 --db 指定已有数据库。")
        return 1

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    # 检查表是否存在
    tables = cur.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='notes'"
    ).fetchall()
    if not tables:
        print("错误：数据库中没有 notes 表，可能不是语雀小记数据库。")
        conn.close()
        return 1

    rows = cur.execute(
        "SELECT id, created_at, updated_at, tags, word_count, content FROM notes"
    ).fetchall()
    conn.close()

    if not rows:
        print("数据库为空，没有可导出的小记。")
        return 1

    # 按月份分组（按北京时间）
    months = {}
    for r in rows:
        dt = parse_ts(r["created_at"])
        if not dt:
            continue
        month_key = dt.strftime("%Y-%m")
        months.setdefault(month_key, []).append({
            "id": r["id"],
            "created_at": dt,
            "updated_at": parse_ts(r["updated_at"]),
            "tags": r["tags"],
            "word_count": r["word_count"],
            "content": r["content"],
        })

    out_dir.mkdir(parents=True, exist_ok=True)
    exported_at = now_cst().strftime("%Y-%m-%d %H:%M")
    summary = []

    # 按时间段过滤月份（YYYY-MM 字符串可直接比较）
    target_months = [
        mk for mk in sorted(months.keys())
        if (not start or mk >= start) and (not end or mk <= end)
    ]

    if not target_months:
        scope = describe_period(start, end)
        print("提示：时间段 %s 内没有小记。" % scope if scope else "提示：没有可导出的小记。")
        return 1

    for month_key in target_months:
        notes = months[month_key]
        notes.sort(key=lambda n: n["created_at"])
        year, month = month_key.split("-")
        file_name = "小记｜%s年%s月.html" % (year, month)
        file_path = out_dir / file_name
        page = build_month_page(year, month, notes, exported_at)
        file_path.write_text(page, encoding="utf-8")
        summary.append((month_key, len(notes), file_name))

    # 生成索引（限定范围时使用独立文件名，避免覆盖全量索引）
    period = (start, end) if (start or end) else None
    index_name = build_index_filename(start, end)
    index_path = out_dir / index_name
    index_path.write_text(build_index(summary, exported_at, period), encoding="utf-8")

    # 输出汇总
    total = sum(c for _, c, _ in summary)
    if period:
        print("导出范围: %s" % describe_period(start, end))
    print("共生成 %d 个月份 HTML 文件（%d 条小记）：" % (len(summary), total))
    for mk, cnt, name in summary:
        print("  %s: %d 条 → %s" % (mk, cnt, (out_dir / name).name))
    print("索引文件: %s" % index_path)
    print("导出目录: %s" % out_dir)
    return 0


# ---------- 统计 ----------

def cmd_stats(args):
    """stats 子命令：查看数据库统计信息"""
    db_path = Path(args.db)
    if not db_path.exists():
        print("错误：数据库不存在：%s" % db_path)
        print("提示：先抓取数据（见 README「抓取数据」章节）。")
        return 1

    conn = sqlite3.connect(str(db_path))
    cur = conn.cursor()
    try:
        total = cur.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
        with_content = cur.execute("SELECT COUNT(*) FROM notes WHERE content IS NOT NULL").fetchone()[0]
        with_tags = cur.execute("SELECT COUNT(*) FROM notes WHERE tags != '[]'").fetchone()[0]
        min_ts = cur.execute("SELECT MIN(created_at) FROM notes").fetchone()[0]
        max_ts = cur.execute("SELECT MAX(created_at) FROM notes").fetchone()[0]
    except sqlite3.OperationalError as e:
        print("错误：无法读取数据库（%s）。确认这是语雀小记数据库。" % e)
        conn.close()
        return 1
    conn.close()

    print("语雀小记数据库统计")
    print("=" * 40)
    print("总条数: %d" % total)
    print("有内容: %d" % with_content)
    print("带标签: %d" % with_tags)
    print("时间范围: %s 至 %s" % (min_ts, max_ts))
    print("数据库文件: %s" % db_path)
    return 0


# ---------- 抓取 JS 模板 ----------

FETCH_JS_TEMPLATE = r"""
(async () => {
  const offset = %(offset)d;
  const limit = %(limit)d;
  const url = 'https://www.yuque.com/api/modules/note/notes/NoteController/index?offset=' + offset + '&q=&filter_type=all&status=0&merge_dynamic_data=0&order=%(order)s&with_pinned_notes=true&limit=' + limit;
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


def cmd_fetch_js(args):
    """fetch-js 子命令：输出浏览器端抓取 JS 模板"""
    js = FETCH_JS_TEMPLATE % {
        "offset": args.offset,
        "limit": args.limit,
        "order": args.order,
    }
    print(js)
    print("# 使用说明：在已登录语雀的浏览器会话中执行该 JS（fetch 带 credentials），")
    print("# 将返回 JSON 写入 sqlite 的 notes 表。完整自动化抓取见 fetch_notes.py 与 README。")
    return 0


def cmd_fetch(args):
    """fetch 子命令：打印指定时间段的抓取调用方式（实际抓取需浏览器登录态）"""
    try:
        start = normalize_month(args.start)
        end = normalize_month(args.end)
    except ValueError as e:
        print("错误：%s" % e)
        return 1
    if start and end and start > end:
        print("错误：起始月份不能晚于结束月份（%s > %s）"
              % (month_label(start), month_label(end)))
        return 1

    scope = describe_period(start, end) or "全部小记"
    print("抓取范围: %s（按创建时间，含边界月份）" % scope)
    print("数据库: %s" % args.db)
    print()
    print("抓取需要浏览器登录态，请在豆包工作模式中让助手执行以下代码：")
    print()
    print("import sys")
    print("sys.path.insert(0, %r)" % str(TOOL_DIR))
    print("import fetch_notes")
    print()
    print("# 先打开并确认已登录语雀小记页")
    print('# 内置浏览器：tab = await gcu.createBrowserTab("bib", "https://www.yuque.com/dashboard/notes")')
    print("# 旧版 browser_use：bu.navigate(...); bu.wait_for_load()")
    print()
    if start or end:
        print("fetch_notes.fetch_all(bu, start=%r, end=%r)" % (start, end))
    else:
        print("fetch_notes.fetch_all(bu)")
    print()
    print("# 抓取完成后生成 HTML：")
    if start or end:
        print("python3 yuque_notes.py export --from %s --to %s"
              % (start or "1900-01", end or "2999-12"))
    else:
        print("python3 yuque_notes.py export")
    return 0


# ---------- 入口 ----------

def build_parser():
    parser = argparse.ArgumentParser(
        prog="yuque_notes",
        description="语雀小记导出工具：抓取小记到 sqlite，并按月生成 HTML 文件。",
    )
    sub = parser.add_subparsers(dest="command")

    # export
    p_export = sub.add_parser("export", help="从 sqlite 生成按月 HTML + 索引（默认路径自动创建）")
    p_export.add_argument("--db", default=str(DEFAULT_DB), help="sqlite 数据库路径（默认 %s）" % DEFAULT_DB)
    p_export.add_argument("--out", default=str(DEFAULT_OUT), help="HTML 输出目录（默认 %s）" % DEFAULT_OUT)
    p_export.add_argument("--from", "--start", dest="start", metavar="YYYY-MM",
                          help="起始月份（含），支持 YYYY-MM 或 YYYY-MM-DD")
    p_export.add_argument("--to", "--end", dest="end", metavar="YYYY-MM",
                          help="结束月份（含），支持 YYYY-MM 或 YYYY-MM-DD")
    p_export.set_defaults(func=cmd_export)

    # fetch
    p_fetch = sub.add_parser("fetch", help="打印指定时间段的抓取调用方式（需浏览器登录态）")
    p_fetch.add_argument("--db", default=str(DEFAULT_DB), help="sqlite 数据库路径（默认 %s）" % DEFAULT_DB)
    p_fetch.add_argument("--from", "--start", dest="start", metavar="YYYY-MM",
                         help="起始月份（含），支持 YYYY-MM 或 YYYY-MM-DD")
    p_fetch.add_argument("--to", "--end", dest="end", metavar="YYYY-MM",
                         help="结束月份（含），支持 YYYY-MM 或 YYYY-MM-DD")
    p_fetch.set_defaults(func=cmd_fetch)

    # stats
    p_stats = sub.add_parser("stats", help="查看数据库统计信息")
    p_stats.add_argument("--db", default=str(DEFAULT_DB), help="sqlite 数据库路径（默认 %s）" % DEFAULT_DB)
    p_stats.set_defaults(func=cmd_stats)

    # fetch-js
    p_fetch_js = sub.add_parser("fetch-js", help="输出浏览器端抓取 JS 模板（供浏览器会话执行）")
    p_fetch_js.add_argument("--offset", type=int, default=0, help="起始 offset（默认 0）")
    p_fetch_js.add_argument("--limit", type=int, default=20, help="每页条数（默认 20，语雀上限 20）")
    p_fetch_js.add_argument("--order", default="content_updated_at",
                            choices=["content_updated_at", "created_at"],
                            help="排序字段（默认 content_updated_at）")
    p_fetch_js.set_defaults(func=cmd_fetch_js)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.command:
        parser.print_help()
        return 0

    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
