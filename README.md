# 语雀小记导出工具

把语雀「小记」抓取到本地 sqlite，再按月份生成独立 HTML 文件，方便回顾、总结、分析，或上传到知识库。

- 抓取：在已登录语雀的浏览器会话中分页请求网页 API，边抓边入库（幂等，可中断续跑）
- 存储：单文件 sqlite，字段与语雀原始结构对应，可直接用 SQL / pandas / AI 处理
- 导出：每月一个 HTML，`小记｜yyyy年MM月.html`，格式已从语雀 lake 清洗为标准 HTML

## 目录结构

```
yuque-notes-helper/
├── yuque_notes.py      # 命令行入口：export / stats / fetch / fetch-js
├── fetch_notes.py      # 抓取逻辑：浏览器会话中分页抓取 → sqlite
├── yuque_common.py     # 共享基础：路径常量、接口参数、月份/时间工具、建表与写库
├── data/               # 本地数据（.gitignore 已排除）
│   ├── yuque_notes.db
│   └── fetched_*.json  # 抓取时的原始响应快照（可选备份）
├── 导出/               # 按月 HTML（.gitignore 已排除）
│   ├── 00-索引.html
│   └── 小记｜yyyy年MM月.html
├── LICENSE
└── README.md
```

三个 Python 文件的分工是单向依赖，没有重复实现：

```
yuque_notes.py ──┐
                 ├──> yuque_common.py   （无第三方依赖，纯标准库）
fetch_notes.py ──┘
```

`yuque_common.py` 提供两端共用的东西：`DEFAULT_DB` / `DEFAULT_OUT` / `CST` / API 与限流参数、
`normalize_month` / `month_label` / `describe_period` / `month_range_utc` / `parse_ts`、
`build_page_js`（浏览器端单页抓取脚本）、`init_db` / `save_notes`（建表与幂等写入）。

> 隐私说明：`data/` 与 `导出/` 含个人小记内容，已被 `.gitignore` 排除，不进仓库、不上 GitHub。

## 环境要求

- Python 3.8+，无第三方依赖（全部标准库）
- 抓取需要语雀网页登录态；导出与统计纯本地，不需要联网

## 一、抓取数据

抓取必须在一个**已登录语雀**的浏览器会话里执行，不能纯命令行完成。`fetch_notes.fetch_all()`
的第一个参数是一个「会话对象」，只要它提供 `js(code)` 方法（在已登录的小记页面上下文执行 JS 并返回字符串）即可。

推荐做法：直接让豆包助手帮你抓，例如

> 帮我更新语雀小记数据，用 yuque-notes-helper 抓 2026-01 到 2026-06

助手会打开 https://www.yuque.com/dashboard/notes 确认登录态，然后调用：

```python
import sys
sys.path.insert(0, "<工具目录绝对路径>")
import fetch_notes

fetch_notes.fetch_all(bu)                                # 全量
fetch_notes.fetch_all(bu, start="2026-01", end="2026-06") # 指定区间
```

### 1.1 只抓指定时间段

`start` / `end` 按**创建时间**（北京时间）筛选，**边界月份包含在内**，格式 `YYYY-MM` 或 `YYYY-MM-DD`：

```python
fetch_notes.fetch_all(bu, start="2026-01", end="2026-06")  # 2026 年上半年
fetch_notes.fetch_all(bu, start="2025-03", end="2025-03")  # 只要 2025 年 3 月
fetch_notes.fetch_all(bu, start="2026-08")                 # 从 2026 年 8 月至今
fetch_notes.fetch_all(bu, end="2024-12")                   # 截至 2024 年底
fetch_notes.fetch_range(bu, "2026-01", "2026-06")          # 语义化等价写法
```

抓取策略（自动选择，无需配置）：

1. 先抽样两页（最多 40 条）探测服务端是否真按 `order=created_at` 降序返回。
2. **支持**：按创建时间排序，翻到「整页都早于起始月」时提前停止，只处理区间附近的数据。
3. **不支持 / 探测失败**：回退默认排序（按更新时间），全量扫描一遍，本地按创建时间过滤后入库。
4. 两条路径入库结果一致，只写区间内的小记，其他月份数据不受影响。

控制参数：

| 参数 | 默认 | 说明 |
|---|---|---|
| `fast` | `None` | `None` 自动探测；`True` 直接按创建时间抓；`False` 强制全量扫描 |
| `interval` | `1.2` | 每页间隔秒数，**不要低于 1** |
| `start_offset` | `0` | 起始 offset，可用于断点续跑 |
| `max_pages` | `None` | 最多抓几页（每页 20 条） |
| `db_path` | `data/yuque_notes.db` | 目标数据库 |

返回值：`total`（入库条数）、`matched`（命中）、`scanned`（实际扫描）、`pages`、`db_path`、
`start`、`end`、`mode`（`all` / `created_at_sorted` / `full_scan_filtered`）、`stopped_early`。

> 小记常被回改，若你经常编辑旧内容，用 `fast=False` 全量扫描更稳妥。

### 1.2 应急：手动在浏览器控制台跑

1. 打开 https://www.yuque.com/dashboard/notes 并登录
2. F12 → Console
3. 先取出单页脚本，改 `offset` 反复执行

```bash
python3 yuque_notes.py fetch-js --offset 0 --limit 20
python3 yuque_notes.py fetch-js --order created_at --limit 20   # 按创建时间排序
```

拿到 JSON 后自行入库（不推荐，仅用于排查问题）。

## 二、生成按月 HTML

```bash
python3 yuque_notes.py export
```

默认读 `data/yuque_notes.db`，写到 `导出/`：

- `00-索引.html` — 全部月份导航（建议从这页开始看）
- `小记｜yyyy年MM月.html` — 每月一个文件，按创建时间升序

每条小记的内容特性：

- 顶部显示创建时间（北京时间），有编辑过的追加「更新于」
- 标签显示为 `#标签` 徽章
- 小记之间用虚线分隔
- 保留标题、列表、表格、引用、图片、代码块、链接卡片；图片用原始 CDN 链接
- lake 专有属性已清洗，样式内联在 `<style>` 里，粘贴到语雀 / Notion / 公众号等编辑器不易丢样式

### 2.1 只导出指定时间段

```bash
python3 yuque_notes.py export --from 2026-01 --to 2026-06   # 2026 上半年（含两端）
python3 yuque_notes.py export --from 2025-03 --to 2025-03   # 只要 2025 年 3 月
python3 yuque_notes.py export --from 2026-08                 # 从 2026 年 8 月至今
python3 yuque_notes.py export --to 2021-12                   # 截至 2021 年底
python3 yuque_notes.py export --from 2026-01-15 --to 2026-03-31  # 精确日期也可，仍按整月归档
```

- `--from` / `--start`：起始月份（**含**）；`--to` / `--end`：结束月份（**含**）
- 按**创建时间**（北京时间）归月，跨月内容归入创建月
- 月份文件仍是同名 `小记｜yyyy年MM月.html`（内容为该月全部小记）
- 索引页使用**独立文件名**，不覆盖全量索引：
  - 范围 `00-索引｜2026年01月-2026年06月.html`
  - 单月 `00-索引｜2025年03月.html`
  - 起始 `00-索引｜2026年08月起.html`
  - 结束 `00-索引｜截至2021年12月.html`

## 三、查看统计

```bash
python3 yuque_notes.py stats
```

输出：总条数、有内容条数、带标签条数、时间范围、数据库路径。

## 命令速查

| 命令 | 说明 |
|---|---|
| `python3 yuque_notes.py export` | 生成全部月份 HTML + 索引 |
| `python3 yuque_notes.py export --from 2026-01 --to 2026-06` | 只导出区间（含两端） |
| `python3 yuque_notes.py export --db a.db --out 目录` | 指定数据库 / 输出目录 |
| `python3 yuque_notes.py stats` | 查看数据库统计 |
| `python3 yuque_notes.py fetch --from 2026-01 --to 2026-06` | 打印该区间的抓取调用片段 |
| `python3 yuque_notes.py fetch-js --offset 0 --limit 20` | 输出单页抓取 JS |
| `python3 yuque_notes.py --help` | 查看帮助 |

`--from` / `--to` 同时接受 `--start` / `--end` 别名；格式支持 `YYYY-MM` 与 `YYYY-MM-DD`。

## 数据库结构

表 `notes`：

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | INTEGER PRIMARY KEY | 小记 ID |
| `created_at` | TEXT | 创建时间（UTC ISO8601） |
| `updated_at` | TEXT | 更新时间（UTC ISO8601） |
| `published_at` | TEXT | 发布时间（UTC ISO8601） |
| `tags` | TEXT | 标签 JSON 数组 `[{"id":...,"name":"..."}]` |
| `word_count` | INTEGER | 字数 |
| `content` | TEXT | 内容（语雀 lake HTML 原文） |

时间字段存 UTC，导出时统一转北京时间归月，所以不会出现「月初的小记跑到上月」。
可直接用 SQL、SQLiteStudio、pandas 或 AI 工具继续分析。

## 常见问题

**抓取提示未登录 / 401？**
确认浏览器已登录 https://www.yuque.com/dashboard/notes，并先导航到该页再抓取。

**中途断网或中断了？**
直接重跑同样的调用。写入是 `INSERT OR REPLACE`（按 id 幂等），已抓的会覆盖，不会重复，会继续补齐剩余分页。

**担心限流？**
内置每页 ≥1.2 秒间隔 + 失败重试 2 次（间隔 3 秒）。若仍遇 429，把 `interval` 提到 2.0 再跑。

**重新导出会覆盖旧文件吗？**
月份文件按同名覆盖，以最新数据库为准。全量导出写 `00-索引.html`；带 `--from/--to` 时写独立范围索引，**不会覆盖**全量索引。

**某个月文件缺失？**
该月没有创建过小记（按创建时间归月）。例如 2021-04 就没有记录。

**只想上传到知识库？**
用浏览器打开 `导出/00-索引.html`，点进月份文件全选复制，粘贴到语雀文档 / Notion 即可。图片是外部链接，粘贴后通常保留。

## 更新记录

- 2026-12-06：结构整理。抽出 `yuque_common.py` 作为唯一共享层，消除两个模块里重复的月份工具、时间解析、路径常量与浏览器 JS；导出产物经逐字节比对与重构前一致。
- 2026-12-02：`fetch` 新增 `start` / `end`（CLI `--from/--to`），支持只抓指定月份区间，自动探测排序能力，支持时提前停止、不支持时全量扫描后本地过滤。
- 2026-12-02：`export` 新增 `--from` / `--to`，支持只导出指定区间；范围索引用独立文件名，不覆盖全量索引。
- 2026-09-20：工具化。早期一次性转换脚本的逻辑并入 `yuque_notes.py`，新增 `stats` / `fetch-js` 子命令与 `fetch_notes.py` 抓取模块；文件名统一为「小记｜yyyy年MM月」。

## License

[MIT](LICENSE) © 2026 ahlon