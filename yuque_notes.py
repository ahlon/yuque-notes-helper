#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
语雀小记导出工具（主程序 / CLI）
================================

从本地 sqlite 数据库读取语雀小记，按月份生成独立 HTML 文件（含索引页），
供回顾、总结、分析或上传到网络知识库使用。

子命令：
  export   从 sqlite 生成按月 HTML 文件 + 索引页
  stats    查看本地数据库统计（条数、时间范围、有内容 / 带标签数量）
  fetch    打印指定时间段的抓取调用片段（实际抓取需浏览器登录态）
  fetch-js 输出单页抓取的浏览器端 JS（应急手动执行用）

用法示例：
  python3 yuque_notes.py export
  python3 yuque_notes.py export --from 2026-01 --to 2026-06
  python3 yuque_notes.py stats
  python3 yuque_notes.py fetch --from 2026-11 --to 2026-11

抓取逻辑在 fetch_notes.py，共享基础在 yuque_common.py。
"""
import argparse
import html
import json
import re
import sqlite3
import sys
from pathlib import Path
from urllib.parse import unquote

from yuque_common import (
    CST, DEFAULT_DB, DEFAULT_LIMIT, DEFAULT_OUT, TOOL_DIR,
    build_page_js, describe_period, month_label, normalize_month,
    now_cst, parse_ts,
)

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
    slash = match.group(1)     # 开闭标签的斜杠（空或 /）
    tag_name = match.group(2)  # 标签名
    inner = match.group(3)     # 属性部分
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

    # 2. 清理普通标签的 lake 特有属性（放在 card 之前，避免把生成的 class 一起删掉）
    text = re.sub(r'<(/?)([a-zA-Z][a-zA-Z0-9]*)\b([^>]*)>', clean_lake_attrs, text)

    # 3. card 标签整体替换（先替换成对/自闭合 card）
    def replace_card(m):
        return card_to_html(m.group(0))
    text = re.sub(r'<card\b[^>]*>.*?</card>', replace_card, text, flags=re.S)
    text = re.sub(r'<card\b[^>]*/>', replace_card, text)

    # 4. cursor 标签：保留内部文本（语雀未完成输入也可能有内容）
    def keep_cursor_text(m):
        return m.group(1) if m.group(1) else ''
    text = re.sub(r'<cursor\b[^>]*>(.*?)</cursor>', keep_cursor_text, text, flags=re.S)
    text = re.sub(r'<cursor\b[^>]*/?>', '', text)

    # 5. 清理空段落（仅含空白/零宽字符/空br）
    text = re.sub(r'<p>\s*(?:​|&nbsp;|\s|<br\s*/?>)*\s*</p>', '', text)

    # 6. 清理多余的 <p><br></p> 空行（保留一个作为分隔）
    text = re.sub(r'(<p><br\s*/?></p>\s*){2,}', '<p><br></p>', text)

    # 7. 表格：去掉语雀的固定列宽与重复 style（会把表格撑出页面），统一补基础属性
    if '<table' in text:
        text = re.sub(r'<colgroup\b.*?</colgroup>', '', text, flags=re.S | re.I)
        text = re.sub(r'<col\b[^>]*>', '', text, flags=re.I)

        def normalize_table(m):
            tag = re.sub(r'\s+style="[^"]*"', '', m.group(0))
            tag = re.sub(r'\s+width="[^"]*"', '', tag)
            inner = tag[:-1].rstrip()
            if ' border=' not in inner:
                inner += ' border="1" cellspacing="0" cellpadding="6"'
            return inner + ' style="border-collapse:collapse">'

        text = re.sub(r'<table\b[^>]*>', normalize_table, text)

    return text.strip()


# ---------- 页面生成 ----------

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


WEEKDAYS_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

# 浅色 / 深色共用的配色变量
PALETTE_CSS = """
  :root {
    color-scheme: light dark;
    --bg: #ffffff;
    --fg: #1f2328;
    --fg-soft: #3f4653;
    --muted: #667085;
    --faint: #98a1ae;
    --rule: #e5e7eb;
    --rule-soft: #f1f2f4;
    --surface: #f6f8fa;
    --tag-bg: #eef1f5;
    --tag-fg: #4b5563;
    --accent: #1d5fd6;
    --hover: #fafbfc;
    --bar: #d7dff0;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #15171b;
      --fg: #e6e8ec;
      --fg-soft: #cdd2da;
      --muted: #9aa3af;
      --faint: #737c88;
      --rule: #2b2f37;
      --rule-soft: #23262d;
      --surface: #1c1f25;
      --tag-bg: #262a32;
      --tag-fg: #b7bec9;
      --accent: #7aa7ff;
      --hover: #1a1d22;
      --bar: #2e3746;
    }
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--fg);
         font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB",
                      "Microsoft YaHei", "Segoe UI", sans-serif;
         font-size: 16px; line-height: 1.85; -webkit-font-smoothing: antialiased; }
  a { color: var(--accent); }
"""

MONTH_PAGE_CSS = PALETTE_CSS + """
  .page { max-width: 46rem; margin: 0 auto; padding: 56px 24px 80px; }
  .topline { display: flex; align-items: baseline; justify-content: space-between; gap: 16px; }
  .kicker { font-size: 12px; letter-spacing: .08em; color: var(--faint); }
  .back { font-size: 13px; color: var(--muted); text-decoration: none; }
  .back:hover { color: var(--accent); }
  h1 { margin: 6px 0 10px; font-size: 30px; line-height: 1.25; letter-spacing: -.01em; }
  .lede { margin: 0; font-size: 14px; color: var(--muted); }
  .lede .dot { margin: 0 .55em; color: var(--faint); }
  .exported { margin: 4px 0 0; font-size: 12.5px; color: var(--faint); }

  .day { margin-top: 36px; }
  .day-head { position: sticky; top: 0; z-index: 2;
              display: flex; align-items: baseline; gap: 10px;
              margin: 0; padding: 9px 0 7px;
              background: var(--bg); border-bottom: 1px solid var(--rule);
              font-size: 15px; font-weight: 600; }
  .day-week { font-size: 12.5px; font-weight: 400; color: var(--muted); }
  .day-count { margin-left: auto; font-size: 12.5px; font-weight: 400;
               color: var(--faint); font-variant-numeric: tabular-nums; }

  .notes { margin: 0; padding: 0; list-style: none; }
  .note { display: grid; grid-template-columns: 3.7rem minmax(0, 1fr); column-gap: 14px;
          padding: 14px 0; border-bottom: 1px solid var(--rule-soft); scroll-margin-top: 3.6rem; }
  .note:last-child { border-bottom: none; }
  .note-time { padding-top: 2px; font-size: 12.5px; color: var(--faint);
               font-variant-numeric: tabular-nums; letter-spacing: .01em; }
  .note-time a { color: inherit; text-decoration: none; }
  .note-time a:hover { color: var(--accent); }
  .note-time .edited { display: block; font-size: 11.5px; }
  .note-main { min-width: 0; }

  .tags { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 7px; }
  .tag { display: inline-block; padding: 0 9px; border-radius: 999px;
         background: var(--tag-bg); color: var(--tag-fg); font-size: 12px; line-height: 1.75; }

  .body { font-size: 16px; line-height: 1.85; overflow-wrap: anywhere; }
  .body > :first-child { margin-top: 0; }
  .body > :last-child { margin-bottom: 0; }
  .body p { margin: .55em 0; }
  .body p:empty { display: none; }
  .body p.empty { color: var(--faint); font-size: 14px; }
  .body h1, .body h2, .body h3, .body h4, .body h5, .body h6 {
    margin: 1.25em 0 .5em; line-height: 1.45; font-weight: 600; }
  .body h1 { font-size: 1.35em; }
  .body h2 { font-size: 1.22em; }
  .body h3 { font-size: 1.1em; }
  .body h4, .body h5, .body h6 { font-size: 1em; }
  .body ul, .body ol { margin: .5em 0; padding-left: 1.5em; }
  .body li { margin: .2em 0; }
  .body li > ul, .body li > ol { margin: .2em 0; }
  .body ul[data-lake-indent="1"], .body ol[data-lake-indent="1"] { margin-left: 1.1em; }
  .body ul[data-lake-indent="2"], .body ol[data-lake-indent="2"] { margin-left: 2.2em; }
  .body blockquote { margin: .9em 0; padding: .1em 0 .1em 1em;
                     border-left: 3px solid var(--rule); color: var(--fg-soft); }
  .body blockquote p { margin: .35em 0; }
  .body code { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
               font-size: .88em; background: var(--surface); padding: .1em .35em;
               border-radius: 4px; }
  .body pre { margin: .9em 0; padding: 14px 16px; overflow-x: auto;
              background: var(--surface); border: 1px solid var(--rule);
              border-radius: 8px; font-size: 13.5px; line-height: 1.6; }
  .body pre code { background: none; padding: 0; font-size: inherit; }
  .table-wrap { margin: .9em 0; overflow-x: auto; }
  .body table { border-collapse: collapse; min-width: 100%; font-size: 14.5px; }
  .body th, .body td { border: 1px solid var(--rule); padding: 7px 12px;
                       text-align: left; vertical-align: top; min-width: 4.5em; }
  .body th { background: var(--surface); font-weight: 600; }
  .body td p { margin: 0; }
  .body a { color: var(--accent); text-decoration: underline;
            text-decoration-thickness: 1px; text-underline-offset: 2px; }
  .body img { max-width: 100%; height: auto; max-height: 72vh;
              border-radius: 6px; vertical-align: middle; }
  .body a.zoom { display: inline-block; max-width: 100%; }
  .body a.zoom:hover img { opacity: .92; }
  .body p > a.zoom:only-child { display: block; margin: .5em 0; }
  .body p > a.zoom:only-child img { border: 1px solid var(--rule); }
  .link-card { margin: .8em 0; padding: 10px 14px; background: var(--surface);
               border: 1px solid var(--rule); border-left: 3px solid var(--accent);
               border-radius: 6px; }
  .link-card a { font-weight: 500; text-decoration: none; }
  .link-card a:hover { text-decoration: underline; }
  .link-url { margin-top: 3px; font-size: 12px; color: var(--faint); word-break: break-all; }

  .note-edit { margin-top: 7px; font-size: 12px; color: var(--faint); }

  /* 语雀正文里的深色内联字色在深色模式下会看不见，深色模式统一跟随主题 */
  @media (prefers-color-scheme: dark) {
    .body [style*="color"] { color: inherit !important; background-color: transparent !important; }
  }

  .page-footer { display: flex; flex-wrap: wrap; align-items: center; gap: 10px;
                 margin-top: 56px; padding-top: 20px; border-top: 1px solid var(--rule);
                 font-size: 13px; }
  .page-footer a { padding: 5px 12px; border: 1px solid var(--rule);
                   border-radius: 999px; color: var(--muted); text-decoration: none; }
  .page-footer a:hover { color: var(--accent); border-color: currentColor; }
  .pager { display: flex; flex-wrap: wrap; gap: 10px; margin-left: auto; }

  @media (max-width: 560px) {
    .page { padding: 36px 18px 60px; }
    h1 { font-size: 25px; }
    .note { grid-template-columns: 3rem minmax(0, 1fr); column-gap: 10px; }
    .body { font-size: 15.5px; }
  }
  @media print {
    :root { --bg: #fff; --fg: #000; --fg-soft: #222; --muted: #444; --faint: #666;
            --rule: #ccc; --rule-soft: #e5e5e5; --surface: #f5f5f5;
            --tag-bg: #eee; --tag-fg: #333; --accent: #000; --hover: #fff; }
    .page { max-width: none; padding: 0; }
    .back, .page-footer { display: none; }
    .day-head { position: static; }
    .note { break-inside: avoid; }
    .body a { color: inherit; text-decoration: none; }
  }
"""


def _visible_text(fragment):
    """去掉标签、实体和不可见字符后剩下的文字（判断内容是否为空）"""
    text = re.sub(r"<[^>]+>", "", fragment or "")
    text = html.unescape(text).replace("\u200b", "").replace("\xa0", " ")
    return text.strip()


def _prune_empty_paragraphs(body):
    """去掉空段落（只有空白 / 换行 / 零宽字符，且没有图片），避免正文被撑出大段空白"""
    def drop_empty(m):
        inner = m.group(1)
        return "" if (not _visible_text(inner) and "<img" not in inner) else m.group(0)

    return re.sub(r"<p\b[^>]*>(.*?)</p>", drop_empty, body, flags=re.S | re.I)


def _prune_empty_list_items(body):
    """去掉只含空白 / 零宽字符的空列表项，再删掉随之变空的列表"""
    if "<li" not in body:
        return body

    def drop_empty(m):
        inner = m.group(1)
        return "" if (not _visible_text(inner) and "<img" not in inner) else m.group(0)

    # 只处理没有嵌套列表的叶子项，反复几轮把嵌套的空项由内向外清掉
    leaf_li = re.compile(r"<li\b[^>]*>((?:(?!<li\b|</li>).)*?)</li>", re.S | re.I)
    while True:
        cleaned = leaf_li.sub(drop_empty, body)
        if cleaned == body:
            break
        body = cleaned
    return re.sub(r"<(ul|ol)\b[^>]*>\s*</\1>", "", body, flags=re.I)


def _wrap_tables(body):
    """宽表格加横向滚动容器，避免把页面撑开"""
    if "<table" not in body:
        return body
    return re.sub(r"<table\b.*?</table>",
                  lambda m: '<div class="table-wrap">%s</div>' % m.group(0),
                  body, flags=re.S | re.I)


def _link_images(body):
    """正文图片套上原图链接（点击看大图）；已经在链接里的图片保持不变"""
    if "<img" not in body:
        return body
    anchors = [(m.start(), m.end())
               for m in re.finditer(r"<a\b[^>]*>.*?</a>", body, re.S | re.I)]

    def in_anchor(pos):
        return any(start <= pos < end for start, end in anchors)

    parts, last = [], 0
    for m in re.finditer(r"<img\b[^>]*>", body, re.I):
        if in_anchor(m.start()):
            continue
        src = re.search(r'src="([^"]*)"', m.group(0))
        if not src:
            continue
        parts.append(body[last:m.start()])
        parts.append('<a class="zoom" href="%s" target="_blank" rel="noopener">%s</a>'
                     % (src.group(1), m.group(0)))
        last = m.end()
    if not parts:
        return body
    parts.append(body[last:])
    return "".join(parts)


def _render_body(content):
    """小记正文：清洗 → 去空列表项 / 空段 → 表格包裹 → 图片可点开"""
    body = convert_lake_to_html(content)
    body = re.sub(r"<!--.*?-->", "", body, flags=re.S)   # 抓取时的 note-viewmore 标记
    body = _prune_empty_list_items(body)
    body = _prune_empty_paragraphs(body)
    if not _visible_text(body) and "<img" not in body:
        return '<p class="empty">（无文字内容）</p>'
    return _link_images(_wrap_tables(body))


def _render_note(n):
    """单条小记：左侧时间栏 + 右侧标签 / 正文 / 编辑时间"""
    created = n["created_at"]
    updated = n["updated_at"]
    created_stamp = created.strftime("%Y-%m-%d %H:%M")
    time_html = '<a href="#note-%d" title="创建于 %s">%s</a>' % (
        n["id"], created_stamp, created.strftime("%H:%M"))
    edit_tail = ""
    if updated:
        updated_stamp = updated.strftime("%Y-%m-%d %H:%M")
        if updated_stamp != created_stamp:
            if updated.date() == created.date():
                time_html += '<span class="edited" title="更新于 %s">改 %s</span>' % (
                    updated_stamp, updated.strftime("%H:%M"))
            else:
                edit_tail = '<div class="note-edit">更新于 %s</div>' % updated_stamp

    tag_names = extract_tag_names(n["tags"])
    main_parts = []
    if tag_names:
        main_parts.append('<div class="tags">%s</div>' % "".join(
            '<span class="tag">#%s</span>' % html.escape(name) for name in tag_names))
    main_parts.append('<div class="body">\n%s\n</div>' % _render_body(n["content"]))
    if edit_tail:
        main_parts.append(edit_tail)

    return ('<li class="note" id="note-%d">\n'
            '<div class="note-time">%s</div>\n'
            '<div class="note-main">\n%s\n</div>\n'
            '</li>' % (n["id"], time_html, "\n".join(main_parts)))


def _month_target(month_key, from_year=None):
    """YYYY-MM → (年, 月, 链接)，用于翻月导航

    月份文件按年份分目录存放；from_year 是当前页所在年份，
    同年只写文件名，跨年则写 ../目标年/文件名。
    """
    if not month_key:
        return None
    year, month = month_key.split("-")
    name = "小记｜%s年%s月.html" % (year, month)
    href = name if (from_year is None or str(from_year) == year) else "../%s/%s" % (year, name)
    return year, month, href


def _month_nav(target, is_next):
    if not target:
        return ""
    year, month, name = target
    label = "%s年%s月" % (year, int(month))
    if is_next:
        return '<a href="%s">%s →</a>' % (name, label)
    return '<a href="%s">← %s</a>' % (name, label)


def build_month_page(year, month, notes, exported_at, index_name="00-索引.html",
                     prev_month=None, next_month=None):
    """生成单个月份的 HTML 页面（按天分组，左侧时间栏）

    index_name：本月页所属索引文件名，用作返回链接
    prev_month / next_month：(年, 月, 文件名)，用于页脚翻月
    """
    groups = []
    for n in notes:
        day = n["created_at"].date()
        if not groups or groups[-1][0] != day:
            groups.append((day, []))
        groups[-1][1].append(n)

    sections = []
    for day, day_notes in groups:
        sections.append(
            '<section class="day">\n'
            '<h2 class="day-head"><span class="day-date">%d月%d日</span>'
            '<span class="day-week">%s</span>'
            '<span class="day-count">%d 条</span></h2>\n'
            '<ol class="notes">\n%s\n</ol>\n'
            '</section>'
            % (day.month, day.day, WEEKDAYS_CN[day.weekday()], len(day_notes),
               "\n".join(_render_note(n) for n in day_notes)))

    if notes:
        first, last = notes[0]["created_at"], notes[-1]["created_at"]
        span = "%d月%d日 – %d月%d日" % (first.month, first.day, last.month, last.day)
    else:
        span = ""
    lede = "%d 条<span class=\"dot\">·</span>%d 天有记录<span class=\"dot\">·</span>%s" % (
        len(notes), len(groups), span)
    pager = " ".join(part for part in (
        _month_nav(prev_month, False), _month_nav(next_month, True)) if part)
    pager_html = '\n  <div class="pager">%s</div>' % pager if pager else ""

    page = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>小记｜%s年%s月</title>
<style>
%s
</style>
</head>
<body>
<div class="page">
<header class="page-header">
  <div class="topline">
    <span class="kicker">语雀小记 · %s</span>
    <a class="back" href="%s">索引 →</a>
  </div>
  <h1>%s年%s月</h1>
  <p class="lede">%s</p>
  <p class="exported">导出于 %s · 按创建时间排序</p>
</header>
<main>
%s
</main>
<footer class="page-footer">
  <a href="%s">← 返回索引</a>%s
</footer>
</div>
</body>
</html>
""" % (year, month, MONTH_PAGE_CSS.rstrip(), year, index_name, year, month, lede, exported_at,
       "\n".join(sections), index_name, pager_html)
    return page


INDEX_PAGE_CSS = PALETTE_CSS + """
  .page { max-width: 40rem; margin: 0 auto; padding: 56px 24px 80px; }
  .kicker { font-size: 12px; letter-spacing: .08em; color: var(--faint); }
  h1 { margin: 6px 0 10px; font-size: 30px; line-height: 1.25; letter-spacing: -.01em; }
  .lede { margin: 0; font-size: 14px; color: var(--muted); }
  .lede .dot { margin: 0 .55em; color: var(--faint); }
  .exported { margin: 4px 0 0; font-size: 12.5px; color: var(--faint); }

  .index-table { width: 100%; margin-top: 30px; border-collapse: collapse;
                 font-variant-numeric: tabular-nums; }
  .index-table thead th { position: sticky; top: 0; z-index: 1;
                          padding: 0 10px 8px; background: var(--bg);
                          border-bottom: 1px solid var(--rule);
                          font-size: 12px; font-weight: 500; color: var(--faint);
                          text-align: left; }
  .index-table thead th.num { text-align: right; }
  .index-table tbody td { padding: 8px 10px; border-bottom: 1px solid var(--rule-soft);
                          font-size: 14.5px; }
  .index-table tbody tr:hover td { background: var(--hover); }
  .index-table td.month a { color: var(--accent); text-decoration: none; }
  .index-table td.month a:hover { text-decoration: underline; }
  .index-table td.num { width: 4.5em; text-align: right; color: var(--muted); }
  .index-table .bar-col { width: 34%; }
  .index-table .bar { display: block; height: 7px; min-width: 2px;
                      border-radius: 4px; background: var(--bar); }
  .index-table tr.year th { padding: 26px 10px 7px; text-align: left;
                            border-bottom: 1px solid var(--rule);
                            font-size: 13px; font-weight: 600; color: var(--muted); }
  .year-sum { margin-left: 8px; font-weight: 400; color: var(--faint); }

  @media (max-width: 560px) {
    .page { padding: 36px 18px 60px; }
    h1 { font-size: 25px; }
    .index-table .bar-col { display: none; }
  }
  @media print {
    :root { --bg: #fff; --fg: #000; --muted: #444; --faint: #666; --rule: #ccc;
            --rule-soft: #e5e5e5; --bar: #bbb; --accent: #000; --hover: #fff; }
    .page { max-width: none; padding: 0; }
    .index-table thead th { position: static; }
  }
"""


def build_index(months, exported_at, period=None):
    """生成索引页面；period=(start, end) 时标注范围并生成范围索引"""
    total = sum(c for _, c, _ in months)
    first = months[0][0] if months else "-"
    last = months[-1][0] if months else "-"
    period_desc = describe_period(*period) if period else ""
    max_count = max((c for _, c, _ in months), default=1) or 1

    # 按年分组：年份标题 + 该年条数，月份行带相对数量条
    years = []
    for mk, cnt, name in months:
        year = mk.split("-")[0]
        if not years or years[-1][0] != year:
            years.append((year, []))
        years[-1][1].append((mk, cnt, name))

    index_rows = []
    for year, items in years:
        index_rows.append(
            '<tr class="year"><th colspan="3">%s 年<span class="year-sum">%d 条</span></th></tr>'
            % (year, sum(c for _, c, _ in items)))
        for mk, cnt, name in items:
            _, month = mk.split("-")
            width = max(2.0, round(cnt / max_count * 100, 1))
            index_rows.append(
                '<tr><td class="month"><a href="%s">%d月</a></td>'
                '<td class="num">%d</td>'
                '<td class="bar-col"><span class="bar" style="width:%s%%"></span></td></tr>'
                % (name, int(month), cnt, width))

    if period_desc:
        heading = "索引 · %s" % period_desc
        lede = "共 %d 条<span class=\"dot\">·</span>%d 个月份文件" % (total, len(months))
    else:
        heading = "全部索引"
        lede = "共 %d 条<span class=\"dot\">·</span>%d 个月份文件<span class=\"dot\">·</span>%s 至 %s" % (
            total, len(months), first, last)

    index_html = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>语雀小记 · %s</title>
<style>
%s
</style>
</head>
<body>
<div class="page">
<header>
  <div class="kicker">语雀小记</div>
  <h1>%s</h1>
  <p class="lede">%s</p>
  <p class="exported">导出于 %s</p>
</header>
<main>
<table class="index-table">
<thead>
<tr><th scope="col">月份</th><th scope="col" class="num">条数</th><th scope="col" class="bar-col"></th></tr>
</thead>
<tbody>
%s
</tbody>
</table>
</main>
</div>
</body>
</html>
""" % (heading, INDEX_PAGE_CSS.rstrip(), heading, lede, exported_at, "\n".join(index_rows))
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


# ---------- 标准 HTML → Markdown ----------

INLINE_TAGS = (
    (r"<(?:strong|b)\b[^>]*>(.*?)</(?:strong|b)>", r"**\1**"),
    (r"<(?:em|i)\b[^>]*>(.*?)</(?:em|i)>", r"*\1*"),
    (r"<(?:del|s|strike)\b[^>]*>(.*?)</(?:del|s|strike)>", r"~~\1~~"),
    (r"<code\b[^>]*>(.*?)</code>", r"`\1`"),
    (r'<a\b[^>]*href="([^"]*)"[^>]*>(.*?)</a>', r"[\2](\1)"),
    (r'<img\b[^>]*src="([^"]*)"[^>]*>', r"![](\1)"),
)


def _apply_inline(text):
    """行内标签 → Markdown，去掉其余标签并还原实体（保留换行）"""
    if not text:
        return ""
    out = text
    for pattern, repl in INLINE_TAGS:
        out = re.sub(pattern, repl, out, flags=re.S | re.I)
    out = re.sub(r"<[^>]+>", "", out)
    return html.unescape(out)


def _inline_md(text):
    """单行场景（表格单元格、列表项）：在 _apply_inline 基础上压平换行"""
    out = _apply_inline(text)
    return re.sub(r"[ \t]*\n[ \t]*", " ", out).strip()


def html_to_markdown(content):
    """把已清洗的标准 HTML 正文转成 Markdown（支持标题/列表/引用/代码块/表格/链接/图片）"""
    if not content or not content.strip():
        return ""

    text = content
    codes = []

    # 1. 代码块先抽出，避免内部标签被误处理
    def save_pre(m):
        attrs, body = m.group(1) or "", m.group(2) or ""
        lang = re.search(r"language-([\w+#.-]+)", attrs)
        code = html.unescape(re.sub(r"<[^>]+>", "", body)).strip("\n")
        codes.append("```%s\n%s\n```" % (lang.group(1) if lang else "", code))
        return "\x00PRE%d\x00" % (len(codes) - 1)

    text = re.sub(r"<pre\b([^>]*)>(.*?)</pre>", save_pre, text, flags=re.S | re.I)

    # 1.5 链接卡片：只保留标题链接，丢掉重复展示的 URL 块
    def conv_linkcard(m):
        a = re.search(r'<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>', m.group(0), flags=re.S | re.I)
        if not a:
            return ""
        url, label = a.group(1), _inline_md(a.group(2)).strip() or a.group(1)
        return "\n\n[%s](%s)\n\n" % (label, url)

    text = re.sub(r'<div class="link-card">.*?</div>\s*</div>', conv_linkcard,
                  text, flags=re.S | re.I)

    # 2. 表格 → Markdown 表格
    def conv_table(m):
        rows = re.findall(r"<tr\b[^>]*>(.*?)</tr>", m.group(0), flags=re.S | re.I)
        lines = []
        for i, row in enumerate(rows):
            cells = re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", row, flags=re.S | re.I)
            cells = [_inline_md(c).replace("|", "\\|") or " " for c in cells]
            if not cells:
                continue
            lines.append("| " + " | ".join(cells) + " |")
            if i == 0:
                lines.append("|" + "|".join([" --- "] * len(cells)) + "|")
        return "\n\n" + "\n".join(lines) + "\n\n" if lines else ""

    text = re.sub(r"<table\b[^>]*>.*?</table>", conv_table, text, flags=re.S | re.I)

    # 3. 标题
    for level in range(6, 0, -1):
        pattern = r"<h%d\b[^>]*>(.*?)</h%d>" % (level, level)
        text = re.sub(pattern,
                      lambda m, lv=level: "\n\n" + "#" * lv + " " + _inline_md(m.group(1)) + "\n\n",
                      text, flags=re.S | re.I)

    # 4. 引用
    def conv_quote(m):
        inner = re.sub(r"<[^>]+>", "\n", m.group(1))
        inner = html.unescape(inner)
        lines = [l.strip() for l in inner.splitlines() if l.strip()]
        return "\n\n" + "\n".join("> " + l for l in lines) + "\n\n" if lines else ""

    text = re.sub(r"<blockquote\b[^>]*>(.*?)</blockquote>", conv_quote, text, flags=re.S | re.I)

    # 5. 列表（嵌套列表扁平化）
    def conv_list(m, ordered=False):
        items = re.findall(r"<li\b[^>]*>(.*?)</li>", m.group(1), flags=re.S | re.I)
        lines = []
        for idx, item in enumerate(items, 1):
            body = _inline_md(item)
            if body:
                lines.append(("%d. " % idx if ordered else "- ") + body)
        return "\n\n" + "\n".join(lines) + "\n\n" if lines else ""

    while re.search(r"<ul\b[^>]*>.*?</ul>", text, flags=re.S | re.I):
        text = re.sub(r"<ul\b[^>]*>(.*?)</ul>", lambda m: conv_list(m, False),
                      text, count=1, flags=re.S | re.I)
    while re.search(r"<ol\b[^>]*>.*?</ol>", text, flags=re.S | re.I):
        text = re.sub(r"<ol\b[^>]*>(.*?)</ol>", lambda m: conv_list(m, True),
                      text, count=1, flags=re.S | re.I)

    # 6. 段落、换行、分隔线
    text = re.sub(r"</(?:p|div)\s*>", "\n\n", text, flags=re.I)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"<hr\b[^>]*>", "\n\n---\n\n", text, flags=re.I)

    # 7. 行内标签（保留段落换行）
    text = _apply_inline(text)

    # 8. 还原代码块
    for i, block in enumerate(codes):
        text = text.replace("\x00PRE%d\x00" % i, "\n\n" + block + "\n\n")

    text = text.replace("\u200b", "").replace("\xa0", " ")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n[ \t]+\n", "\n\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _demote_headings(markdown_text, levels=2):
    """
    把正文里的 ATX 标题整体降级（# → ###），避免和「月份 H1 / 日期 H2 / 时间 H3」
    的结构打架；代码块里的 # 不动（可能是注释或 shell 提示符）。
    """
    out, in_fence = [], False
    for line in markdown_text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            out.append(line)
            continue
        if not in_fence:
            m = re.match(r"^(#{1,6})\s+(.*)$", line)
            if m:
                level = min(6, len(m.group(1)) + levels)
                out.append("%s %s" % ("#" * level, m.group(2)))
                continue
        out.append(line)
    return "\n".join(out)


def build_month_markdown(year, month, notes, exported_at, index_name=None):
    """
    生成单个月份的 Markdown：H1 月份 → H2 日期 → H3 时间 → 正文。
    这样在语雀、Obsidian 里都能用大纲跳转，不再是一条条加粗时间戳堆下来。
    """
    first_day = notes[0]["created_at"].date() if notes else None
    last_day = notes[-1]["created_at"].date() if notes else None
    if first_day and first_day == last_day:
        span = first_day.strftime("%Y-%m-%d")
    else:
        span = "%s 至 %s" % (first_day.strftime("%Y-%m-%d"), last_day.strftime("%Y-%m-%d"))

    blocks = [
        "# 小记｜%s年%s月" % (year, month),
        "> 共 %d 条 · %s · 导出于 %s" % (len(notes), span, exported_at),
    ]
    if index_name:
        blocks.append("> 返回索引：%s" % index_name.replace(".html", ".md"))

    current_day = None
    for n in notes:
        day = n["created_at"].date()
        if day != current_day:
            blocks.append("## %s" % day.strftime("%Y-%m-%d"))
            current_day = day

        created = n["created_at"]
        updated = n["updated_at"]
        head = "### %s" % created.strftime("%H:%M")
        if updated and updated != created:
            if updated.date() == created.date():
                head += " · 改 %s" % updated.strftime("%H:%M")
            else:
                head += "\n\n> ✎ 更新于 %s" % updated.strftime("%Y-%m-%d %H:%M")
        blocks.append(head)

        tag_names = extract_tag_names(n["tags"])
        if tag_names:
            blocks.append("标签：" + " ".join("`#%s`" % t for t in tag_names))

        body = html_to_markdown(convert_lake_to_html(n["content"]))
        body = _demote_headings(body, 2) if body else ""
        blocks.append(body if body.strip() else "*（无文字内容）*")

    return "\n\n".join(blocks) + "\n"


def build_index_markdown(months, exported_at, period=None):
    """生成 Markdown 索引"""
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

    lines = ["# %s" % title, "> %s" % subtitle, "", "| 月份 | 条数 |", "| --- | --- |"]
    for mk, cnt, name in months:
        y, m = mk.split("-")
        lines.append("| [%s年%s月](%s) | %d |" % (y, int(m), name.replace(".html", ".md"), cnt))
    return "\n".join(lines) + "\n"


# ---------- 子命令：export ----------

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

    fmt = getattr(args, "format", "both") or "both"
    want_html = fmt in ("both", "html")
    want_md = fmt in ("both", "md")

    if not db_path.exists():
        print("错误：数据库不存在：%s" % db_path)
        print("提示：先抓取数据（见 README「抓取数据」章节），或使用 --db 指定已有数据库。")
        return 1

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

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

    # 索引文件名先算出来：月份页的「返回索引」要指向本次导出生成的索引
    period = (start, end) if (start or end) else None
    index_name = build_index_filename(start, end)

    for i, month_key in enumerate(target_months):
        notes = months[month_key]
        notes.sort(key=lambda n: n["created_at"])
        year, month = month_key.split("-")
        base_name = "小记｜%s年%s月" % (year, month)
        year_dir = out_dir / year
        year_dir.mkdir(parents=True, exist_ok=True)
        if want_html:
            prev_month = _month_target(target_months[i - 1], year) if i > 0 else None
            next_month = _month_target(target_months[i + 1], year) if i + 1 < len(target_months) else None
            (year_dir / (base_name + ".html")).write_text(
                build_month_page(year, month, notes, exported_at, "../" + index_name,
                                 prev_month, next_month), encoding="utf-8")
        if want_md:
            (year_dir / (base_name + ".md")).write_text(
                build_month_markdown(year, month, notes, exported_at, "../" + index_name),
                encoding="utf-8")
        summary.append((month_key, len(notes), "%s/%s.html" % (year, base_name)))

    # 生成索引（限定范围时使用独立文件名，避免覆盖全量索引）
    index_path = out_dir / index_name
    if want_html:
        index_path.write_text(build_index(summary, exported_at, period), encoding="utf-8")
    index_md_path = out_dir / index_name.replace(".html", ".md")
    if want_md:
        index_md_path.write_text(build_index_markdown(summary, exported_at, period), encoding="utf-8")

    total = sum(c for _, c, _ in summary)
    if period:
        print("导出范围: %s" % describe_period(start, end))
    kinds = {"both": "HTML + Markdown", "html": "HTML", "md": "Markdown"}[fmt]
    print("共生成 %d 个月份文件（%s，%d 条小记）：" % (len(summary), kinds, total))
    for mk, cnt, _ in summary:
        print("  %s: %d 条" % (mk, cnt))
    if want_html:
        print("HTML 索引: %s" % index_path)
    if want_md:
        print("Markdown 索引: %s" % index_md_path)
    print("导出目录: %s" % out_dir)
    return 0


# ---------- 子命令：stats ----------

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


# ---------- 子命令：fetch / fetch-js ----------

def cmd_fetch_js(args):
    """fetch-js 子命令：输出浏览器端单页抓取 JS（应急手动执行）"""
    print(build_page_js(args.offset, args.limit, order=args.order))
    print("# 使用说明：在已登录语雀的浏览器控制台执行该 JS（fetch 带 credentials），")
    print("# 返回 JSON 后写入 sqlite 的 notes 表。完整自动化抓取见 fetch_notes.py。")
    return 0


def cmd_fetch(args):
    """fetch 子命令：打印指定时间段的抓取调用片段（实际抓取需浏览器登录态）"""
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
    print("目标数据库: %s" % args.db)
    print()
    print("推荐：直接用命令行同步（首次先跑一次 login，之后无需再登）")
    print()
    cmd = "python3 yuque_sync.py fetch"
    if start:
        cmd += " --from %s" % start
    if end:
        cmd += " --to %s" % end
    print("  python3 yuque_sync.py login      # 仅首次")
    print("  %s" % cmd)
    print("  python3 yuque_sync.py export     # 同步后导出 HTML + Markdown")
    print()
    print("如果要在自定义浏览器会话里抓，也可以手动调用：")
    print()
    print("import sys")
    print("sys.path.insert(0, %r)" % str(TOOL_DIR))
    print("import fetch_notes")
    print()
    print("# 先打开 https://www.yuque.com/dashboard/notes 并确认已登录")
    arg = ""
    if start or end:
        parts = []
        if start:
            parts.append("start=%r" % start)
        if end:
            parts.append("end=%r" % end)
        arg = ", " + ", ".join(parts)
    print("fetch_notes.fetch_all(bu%s)" % arg)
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

    p_export = sub.add_parser("export", help="从 sqlite 生成按月 HTML + 索引（默认路径自动创建）")
    p_export.add_argument("--db", default=str(DEFAULT_DB), help="sqlite 数据库路径（默认 %s）" % DEFAULT_DB)
    p_export.add_argument("--out", default=str(DEFAULT_OUT), help="HTML 输出目录（默认 %s）" % DEFAULT_OUT)
    p_export.add_argument("--from", "--start", dest="start", metavar="YYYY-MM",
                          help="起始月份（含），支持 YYYY-MM 或 YYYY-MM-DD")
    p_export.add_argument("--to", "--end", dest="end", metavar="YYYY-MM",
                          help="结束月份（含），支持 YYYY-MM 或 YYYY-MM-DD")
    p_export.add_argument("--format", default="both", choices=["both", "html", "md"],
                          help="输出格式：both（默认，同时生成 HTML 与 Markdown）/ html / md")
    p_export.set_defaults(func=cmd_export)

    p_fetch = sub.add_parser("fetch", help="打印指定时间段的抓取调用方式（需浏览器登录态）")
    p_fetch.add_argument("--db", default=str(DEFAULT_DB), help="sqlite 数据库路径（默认 %s）" % DEFAULT_DB)
    p_fetch.add_argument("--from", "--start", dest="start", metavar="YYYY-MM",
                         help="起始月份（含），支持 YYYY-MM 或 YYYY-MM-DD")
    p_fetch.add_argument("--to", "--end", dest="end", metavar="YYYY-MM",
                         help="结束月份（含），支持 YYYY-MM 或 YYYY-MM-DD")
    p_fetch.set_defaults(func=cmd_fetch)

    p_stats = sub.add_parser("stats", help="查看数据库统计信息")
    p_stats.add_argument("--db", default=str(DEFAULT_DB), help="sqlite 数据库路径（默认 %s）" % DEFAULT_DB)
    p_stats.set_defaults(func=cmd_stats)

    p_fetch_js = sub.add_parser("fetch-js", help="输出浏览器端单页抓取 JS（应急手动执行）")
    p_fetch_js.add_argument("--offset", type=int, default=0, help="起始 offset（默认 0）")
    p_fetch_js.add_argument("--limit", type=int, default=DEFAULT_LIMIT,
                            help="每页条数（默认 20，语雀上限 20）")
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