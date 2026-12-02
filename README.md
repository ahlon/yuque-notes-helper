# 语雀小记导出工具

将语雀「小记」数据抓取到本地 sqlite，并按月份生成独立 HTML 文件，供回顾、总结、分析，或上传到网络知识库使用。

## 目录结构

```
yuque-notes-helper/
├── yuque_notes.py      # 主程序：导出 HTML / 统计 / 输出抓取 JS
├── fetch_notes.py      # 抓取模块：浏览器会话中循环抓取小记 → sqlite
├── data/               # 本地 sqlite 数据库（自动创建，已被 .gitignore 排除）
│   └── yuque_notes.db
├── 导出/               # 按月 HTML 文件输出目录（自动创建，已被 .gitignore 排除）
│   ├── 00-索引.html
│   ├── 小记｜2020年12月.html
│   └── ...
└── README.md           # 本文档
```

> 隐私说明：`data/`（数据库）与 `导出/`（按月 HTML）包含个人小记内容，
> 已被 `.gitignore` 排除，不会进入 Git 仓库 / 上传 GitHub；仅代码与文档入库。

## 快速开始

### 环境要求

- macOS + Python 3.8+（`python3` 可用，无需额外安装依赖，全部标准库）
- 浏览器登录态：抓取小记需要在已登录语雀的浏览器会话中执行

### 1. 抓取数据（更新本地数据库）

抓取依赖语雀网页登录态，**必须在豆包浏览器会话中完成**，不能纯命令行执行。两种方式：

### 1.1 方式 A（推荐）：让豆包助手执行

在豆包工作模式中这样说：

> 帮我更新语雀小记数据，用 `yuque-notes-helper/fetch_notes.py` 抓取到 `data/yuque_notes.db`

助手会按以下流程执行（也可自行在浏览器会话中跑）：

```python
import sys
sys.path.insert(0, "<工具目录绝对路径>")
import seed_browser_use as bu
import fetch_notes

bu.navigate("https://www.yuque.com/dashboard/notes")  # 确认登录态
bu.wait_for_load()
fetch_notes.fetch_all(bu)   # 自动分页抓取全部小记并写入 sqlite
```

> 抓取特点：limit=20（语雀上限）、每页间隔 ≥1.2 秒防限流、边抓边写库（可中断续跑）、失败自动重试 2 次。

### 1.2 只抓取指定时间段

抓取支持 `start` / `end` 参数（命令行对应 `--from` / `--to`，别名 `--start` / `--end`），按**创建时间**（北京时间）筛选，边界月份包含在内：

```python
# 2026 年 1-6 月
fetch_notes.fetch_all(bu, start="2026-01", end="2026-06")

# 只要 2025 年 3 月
fetch_notes.fetch_all(bu, start="2025-03", end="2025-03")

# 2026 年 8 月至今
fetch_notes.fetch_all(bu, start="2026-08")

# 截至 2024 年底
fetch_notes.fetch_all(bu, end="2024-12")

# 语义化写法（等价）
fetch_notes.fetch_range(bu, "2026-01", "2026-06")
```

也可以先让命令行打印出可直接执行的调用片段：

```bash
python3 yuque_notes.py fetch --from 2026-01 --to 2026-06
```

抓取策略（自动选择，无需手工配置）：
1. 先抽样两页（最多 40 条）探测服务端是否真的支持 `order=created_at`（按创建时间降序）。
2. **支持**：按创建时间排序，翻到"整页都早于起始月"时提前停止，只处理区间附近的数据。
3. **不支持或探测失败**：回退默认排序（按更新时间），全量扫描一遍，在本地按创建时间过滤后入库。
4. 两条路径的入库结果一致，只写入区间内的小记；已有其他月份数据不受影响。

控制参数：
- `fast=None`（默认）自动探测；`fast=True` 直接尝试；`fast=False` 强制全量扫描
- 返回值包含 `matched`（命中）、`scanned`（实际扫描）、`mode`（`all` / `created_at_sorted` / `full_scan_filtered`）、`stopped_early`

> 提示：由于默认排序是「更新时间」，若你的小记经常回改旧内容，建议用 `fast=False` 全量扫描，确保不漏。

### 1.3 方式 B：手动在浏览器控制台执行 JS

1. 打开 https://www.yuque.com/dashboard/notes 并登录
2. 打开开发者工具（F12）→ Console
3. 运行主程序输出单页 JS，手动翻 offset 循环执行：

```bash
python3 yuque_notes.py fetch-js --offset 0 --limit 20
```

把输出的 JS 粘贴到控制台执行，得到 JSON 后自行写入 sqlite（不推荐，仅应急）。

### 2. 生成按月 HTML 文件

```bash
# 在工具目录下执行
python3 yuque_notes.py export
```

默认读取 `data/yuque_notes.db`，输出到 `导出/` 目录，自动生成：
- `00-索引.html` — 全部月份导航页（建议从此页开始浏览）
- `小记｜yyyy年MM月.html` — 每个月一个独立文件，按创建时间升序

输出文件特性：
- 每条小记前显示创建时间（北京时间），有编辑时附更新时间
- 标签以 `#标签` 徽章展示
- 内容保留标题、列表、表格、引用、图片、代码块、链接卡片等格式（lake 格式已转为标准 HTML，适合上传到语雀 / Notion 等网络编辑器）
- 图片保留原始链接（cdn.nlark.com），外链可点击

### 2.1 只导出指定时间段

默认导出全部小记；用 `--from` / `--to`（别名 `--start` / `--end`）可只导出某段时间：

```bash
# 2026 年 1 月至 6 月（含两端）
python3 yuque_notes.py export --from 2026-01 --to 2026-06

# 只要 2025 年 3 月
python3 yuque_notes.py export --from 2025-03 --to 2025-03

# 2026 年 8 月至今（只给起始）
python3 yuque_notes.py export --from 2026-08

# 截至 2021 年底（只给结束）
python3 yuque_notes.py export --to 2021-12

# 也支持精确日期写法，同样按整月归档
python3 yuque_notes.py export --from 2026-01-15 --to 2026-03-31
```

参数说明：
- `--from` / `--start`：起始月份（**含**），`YYYY-MM` 或 `YYYY-MM-DD`
- `--to` / `--end`：结束月份（**含**），`YYYY-MM` 或 `YYYY-MM-DD`
- 时间段按**创建时间**（北京时间）归月，跨月内容归入创建月

与全量导出的区别：
- 月份文件仍为同名 `小记｜yyyy年MM月.html`（内容就是该月全部小记）
- 索引页使用**独立文件名**，不会覆盖全量索引 `00-索引.html`：
  - 范围：`00-索引｜2026年01月-2026年06月.html`
  - 单月：`00-索引｜2025年03月.html`
  - 起始：`00-索引｜2026年08月起.html`
  - 结束：`00-索引｜截至2021年12月.html`
- 范围索引页标题会标注筛选范围，只列出范围内的月份

### 3. 查看统计

```bash
python3 yuque_notes.py stats
```

输出：总条数、有内容条数、带标签条数、时间范围。

## 常用命令速查

| 命令 | 说明 |
|---|---|
| `python3 yuque_notes.py export` | 从数据库生成按月 HTML + 索引 |
| `python3 yuque_notes.py export --from 2026-01 --to 2026-06` | 只导出指定时间段（含两端） |
| `python3 yuque_notes.py export --from 2026-08` | 从某月至今 |
| `python3 yuque_notes.py export --to 2021-12` | 到某月为止 |
| `python3 yuque_notes.py fetch --from 2026-01 --to 2026-06` | 打印抓取指定时间段的调用片段 |
| `python3 yuque_notes.py export --db 其他.db --out 其他目录` | 指定数据库 / 输出目录 |
| `python3 yuque_notes.py stats` | 查看数据库统计 |
| `python3 yuque_notes.py fetch-js --offset 0 --limit 20` | 输出单页抓取 JS 模板 |
| `python3 yuque_notes.py fetch-js --order created_at` | 输出按创建时间排序的 JS 模板 |
| `python3 yuque_notes.py --help` | 查看帮助 |

## 数据库说明

sqlite 表 `notes` 结构：

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | INTEGER PRIMARY KEY | 小记唯一 ID |
| `created_at` | TEXT | 创建时间（UTC ISO8601） |
| `updated_at` | TEXT | 更新时间（UTC ISO8601） |
| `published_at` | TEXT | 发布时间（UTC ISO8601） |
| `tags` | TEXT | 标签 JSON 数组（`[{"id":...,"name":"..."}]`） |
| `word_count` | INTEGER | 字数 |
| `content` | TEXT | 内容（lake HTML 原文） |

可直接用 SQL / 任何支持 sqlite 的工具（如 AI、Python pandas、SQLiteStudio）做进一步分析。

## 常见问题

**Q：抓取时提示未登录 / 401？**
A：确认浏览器已登录 https://www.yuque.com/dashboard/notes，重新导航到该页后再抓取。

**Q：抓取中途断网 / 中断了怎么办？**
A：直接重跑 `fetch_all(bu)` 即可。写入使用 `INSERT OR REPLACE`（按 id 幂等），已抓过的记录会更新覆盖，不会重复，且会继续补齐剩余分页。

**Q：担心被语雀限流？**
A：工具已内置每页 ≥1.2 秒间隔 + 失败重试。若仍遇 429，可增大 `fetch_notes.REQUEST_INTERVAL`（如 2.0）后重跑。

**Q：重新导出会不会覆盖旧文件？**
A：月份文件按同名覆盖，以最新数据库为准。索引页分两种：全量导出写 `00-索引.html`；带 `--from/--to` 时写独立的范围索引（如 `00-索引｜2026年01月-2026年06月.html`），**不会覆盖**全量索引。

**Q：`--from` / `--to` 是否包含边界月份？**
A：包含。`--from 2026-01 --to 2026-06` 会导出 1、2、3、4、5、6 共 6 个月。按创建时间（北京时间）归月。

**Q：想上传到网络知识库？**
A：用浏览器打开 `导出/00-索引.html`，进入任意月份文件，全选复制后粘贴到目标知识库（语雀文档 / Notion 等）。图片为外部链接，粘贴后一般会保留。

## 更新记录

- 2026-12-02：抓取新增 `start` / `end` 时间段参数（CLI：`fetch --from/--to`），支持只抓取指定月份区间；自动探测服务端排序能力，支持时提前停止，不支持时全量扫描后本地过滤。
- 2026-12-02：`export` 新增 `--from` / `--to`（别名 `--start` / `--end`）时间段参数，支持只导出指定月份区间；范围索引使用独立文件名，不覆盖全量索引。
- 2026-09-20：工具化重构。原一次性脚本 `convert_notes.py`（项目根目录）逻辑已整合进 `yuque_notes.py`，新增 `stats`、`fetch-js` 子命令与 `fetch_notes.py` 抓取模块；文件名统一为「小记｜yyyy年MM月」。

## License

本项目基于 [MIT License](LICENSE) 开源。可自由使用、修改、商用（含闭源），需保留版权声明。
