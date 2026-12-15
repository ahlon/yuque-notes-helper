# 语雀小记导出工具

把语雀「小记」抓取到本地 sqlite，再按月份生成独立 HTML 文件，方便回顾、总结、分析，或上传到知识库。



* 抓取：在已登录语雀的浏览器会话中分页请求网页 API，边抓边入库（幂等，可中断续跑）

* 存储：单文件 sqlite，字段与语雀原始结构对应，可直接用 SQL /pandas/ AI 处理

* 导出：每月一个 HTML，按年份放进 `exports/yyyy/`，文件名 `小记｜yyyy年MM月.html`，格式已从语雀 lake 清洗为标准 HTML

## 目录结构



```
yuque-notes-helper/
├── yuque_sync.py       # 命令行同步入口：login / fetch / upload / export / status
├── yuque_api.py        # 语雀 OpenAPI 客户端（上传用：文档读改写 + 目录）
├── upload_notes.py     # Markdown 增量上传（哈希比对 + 目录归类）
├── yuque_notes.py      # 命令行入口：export / stats / fetch / fetch-js
├── fetch_notes.py      # 抓取逻辑：浏览器会话中分页抓取 → sqlite
├── yuque_common.py     # 共享基础：路径常量、接口参数、月份/时间工具、建表与写库
├── SYNC_LOG.md         # 抓取时间线：每次 fetch 自动追加一行
├── data/               # 本地数据（.gitignore 已排除）
│   ├── yuque_notes.db
│   └── fetched_*.json  # 抓取时的原始响应快照（可选备份）
├── exports/            # 按月 HTML + Markdown（.gitignore 已排除）
│   ├── 00-索引.html     # 总索引，按年份分组
│   ├── 00-索引.md
│   └── yyyy/           # 每年一个文件夹
│       ├── 小记｜yyyy年MM月.html
│       └── 小记｜yyyy年MM月.md
├── LICENSE
└── README.md
```

六个 Python 文件的分工是单向依赖，没有重复实现：



```
yuque_notes.py ──┐
                 ├──> yuque_common.py   （无第三方依赖，纯标准库）
fetch_notes.py ──┘
```

`yuque_common.py` 提供两端共用的东西：`DEFAULT_DB` / `DEFAULT_OUT` / `CST` / API 与限流参数、

`normalize_month` / `month_label` / `describe_period` / `month_range_utc` / `parse_ts`、

`build_page_js`（浏览器端单页抓取脚本）、`init_db` / `save_notes`（建表与幂等写入）、

`db_snapshot` / `append_sync_log`（库状态快照与同步日志追加）。

> 隐私说明：
>
> `data/`
>
>  与 
>
> `exports/`
>
>  含个人小记内容，已被 
>
> `.gitignore`
>
>  排除，不进仓库、不上 GitHub。

## 环境要求

* Python 3.8+，导出与统计只用标准库，零依赖
* 命令行同步额外需要 Playwright（`pip install playwright && python3 -m playwright install chromium`）
* 抓取需要语雀网页登录态；导出与统计纯本地，不需要联网

## 一、抓取数据

语雀小记没有公开 OpenAPI，只能带网页登录 cookie 调用内部接口。所以抓取要有一个「已登录的浏览器页面」。

`yuque_sync.py` 用 Playwright 的持久化 profile 解决这件事：**本机登录一次，之后就是纯命令行**。

### 1.0 命令行同步（推荐）

一次性准备（只做一次）：

```
cd <工具目录>
python3 -m pip install playwright        # 已装可跳过
python3 -m playwright install chromium   # 下载内置浏览器
python3 yuque_sync.py login              # 弹出浏览器，扫码登录语雀
```

登录态存在 `~/.yuque-notes-helper/profile`，只在本机，不会上传任何服务器。之后日常同步：

```
python3 yuque_sync.py fetch                              # 增量（默认）：遇到整页无变化就停
python3 yuque_sync.py fetch --full                       # 全量：翻完所有页，补历史漏抓
python3 yuque_sync.py fetch --from 2026-11               # 只抓 2026-11 至今
python3 yuque_sync.py fetch --from 2026-09 --to 2026-10  # 指定区间，含边界月
python3 yuque_sync.py export                             # 抓完导出 HTML + Markdown
python3 yuque_sync.py upload                             # 再把 Markdown 增量传到语雀知识库
python3 yuque_sync.py status                             # 看库里多少条、最近几个月、登录态
```

**三种模式怎么选**

| 模式 | 命令 | 停止条件 | 典型耗时 |
| --- | --- | --- | --- |
| 增量（默认） | `fetch` | 某整页都没有新增或修改，就停 | 十几秒 |
| 全量 | `fetch --full` | 翻完所有页 | 约 9 分钟 |
| 时间段 | `fetch --from/--to` | 整页更新时间早于起始月就停 | 半分钟到 1 分钟 |

- 日常就用默认的**增量**：只处理有新内容或改过的部分，库内旧数据不会被动。
- 换了电脑、怀疑漏抓、或做过大范围回改，跑一次 `--full` 兜底。
- 指定了 `--from/--to` 时，以时间段为准，`--full` 不生效（会提示一句）。

`fetch` 的可选参数：

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--full` | 关 | 全量模式，翻完所有页 |
| `--from` / `--to` | 不限 | 按创建时间筛，格式 `YYYY-MM` 或 `YYYY-MM-DD`，边界月包含 |
| `--db` | `data/yuque_notes.db` | 目标数据库 |
| `--interval` | `1.2` | 每页间隔秒数，**不要低于 1** |
| `--max-pages` | 不限 | 最多抓几页（每页 20 条） |
| `--offset` | `0` | 起始 offset，断点续跑用 |
| `--show` | 关 | 显示浏览器窗口，排查问题时看页面 |
| `--no-auto-login` | 关 | 登录失效时只提示，不自动弹出登录窗口 |
| `--login-wait` | 300 | 自动登录最长等待秒数 |

退出码：`0` 成功、`2` 未登录或登录失效、`3` 接口异常（含 429 限流）、`1` 参数错误。

**忘了参数怎么写？**

直接不带参数跑，会把所有命令和每个命令的全部参数列出来：

```
python3 yuque_sync.py           # 完整说明（命令 + 全部参数 + 常用示例）
python3 yuque_sync.py help      # 同上
python3 yuque_sync.py help fetch   # 只看 fetch 的参数
python3 yuque_sync.py fetch -h     # 等价的传统写法
python3 yuque_sync.py -h           # 同上，看总览
```

帮助内容是从参数定义自动生成的，改代码不会出现文档和实际参数对不上的情况。
命令可随时 Ctrl+C 中断，已入库数据不受影响，重跑同一条命令会接着抓。

**防降级**：列表接口对长小记只返回截断摘要（带 `note-viewmore` 标记）。写入时如果库内已有完整正文，会保留旧正文、只更新时间和标签，不会让摘要把完整内容覆盖掉。

### 1.1 在助手会话里抓（另一种方式）

`fetch_notes.fetch_all()` 的第一个参数是一个「会话对象」，只要它提供 `js(code)` 方法（在已登录的小记页面上下文执行 JS 并返回字符串）即可。也可直接让豆包助手帮你抓：

> 帮我更新语雀小记数据，用 yuque-notes-helper 抓 2026-01 到 2026-06

助手会打开 [https://www.yuque.com/dashboard/notes](https://www.yuque.com/dashboard/notes) 确认登录态，然后调用：

```
import sys
sys.path.insert(0, "<工具目录绝对路径>")
import fetch_notes

fetch_notes.fetch_all(bu)                                # 全量
fetch_notes.fetch_all(bu, start="2026-01", end="2026-06") # 指定区间
```

### 1.2 只抓指定时间段

`start` / `end` 按**创建时间**（北京时间）筛选，**边界月份包含在内**，格式 `YYYY-MM` 或 `YYYY-MM-DD`：



```
fetch_notes.fetch_all(bu, start="2026-01", end="2026-06")  # 2026 年上半年
fetch_notes.fetch_all(bu, start="2025-03", end="2025-03")  # 只要 2025 年 3 月
fetch_notes.fetch_all(bu, start="2026-08")                 # 从 2026 年 8 月至今
fetch_notes.fetch_all(bu, end="2024-12")                   # 截至 2024 年底
fetch_notes.fetch_range(bu, "2026-01", "2026-06")          # 语义化等价写法
```

抓取策略（自动，无需配置）：

1. 语雀接口只接受 `order=content_updated_at`，传 `created_at` 会直接返回 **422**，所以统一按更新时间倒序扫描。

2. **提前停止**：`created_at <= updated_at` 恒成立，因此当整页的 `updated_at` 都早于起始月时，后面不可能再命中，立即停止。停之前还会校验跨页仍是倒序（防置顶、防异常），不一致就继续扫。

3. 入库前按 `created_at` 本地过滤，只写区间内的小记，其他月份不受影响。

4. 实测 `--from 2026-11`：改前全量扫约 430 页（约 9 分钟），改后 18 页、约 47 秒，命中结果完全一致。

控制参数：

| 参数             | 默认                    | 说明                            |
| -------------- | --------------------- | ----------------------------- |
| `interval`     | `1.2`                 | 每页间隔秒数，**不要低于 1**            |
| `start_offset` | `0`                   | 起始 offset，可用于断点续跑            |
| `max_pages`    | `None`                | 最多抓几页（每页 20 条）               |
| `db_path`      | `data/yuque_notes.db` | 目标数据库                         |
| `fast`         | —                     | 已废弃，保留仅为兼容旧调用，传什么都不影响行为      |

返回值：`total`（入库条数）、`matched`（命中）、`scanned`（实际扫描）、`pages`、`db_path`、

`start`、`end`、`mode`（`all` / `range_updated_sorted` / `full_scan_filtered`）、`stopped_early`。

### 1.3 应急：手动在浏览器控制台跑



1. 打开 [https://www.yuque.com/dashboard/notes](https://www.yuque.com/dashboard/notes) 并登录

2. F12 → Console

3. 先取出单页脚本，改 `offset` 反复执行



```
python3 yuque_notes.py fetch-js --offset 0 --limit 20
python3 yuque_notes.py fetch-js --order created_at --limit 20   # 按创建时间排序
```

拿到 JSON 后自行入库（不推荐，仅用于排查问题）。

### 1.4 同步日志

每次 `fetch_all` 结束都会自动往 `SYNC_LOG.md` 追加一行，不用手动记：

| 同步时间 | 方式 | 扫描 | 新增 | 库内条数 | 最新更新 | 备注 |
|---|---|---|---|---|---|---|
| 2026-12-07 00:35 | 增量 | 80 | 0 | 8584 | 2026-12-06 12:21 | 无新增、无改动 |

* `扫描` 本次翻到的条数，`新增` 真正入库的新 id 数（重复翻页不会重复计数）
* `库内条数` / `最新更新` 抓完后的库状态，最新更新为北京时间
* 写日志失败只静默跳过，不影响抓取结果

想单独补记一条：


```
python3 -c "import yuque_common as y; y.append_sync_log(mode='手动', scanned=0, added=0, total=8584, latest='2026-12-06 12:21', note='备注')"
```

## 二、上传到语雀知识库（可选）

把 `exports/yyyy/小记｜yyyy年MM月.md` 同步进语雀知识库，**按正文哈希做增量**：没变的月份一个请求都不发。

```
python3 yuque_sync.py upload --dry-run   # 先看差异，不改动语雀
python3 yuque_sync.py upload             # 真正上传
```

典型一次输出：

```
知识库：小记 · 小记整理（ahlon/vle8dq），待处理 72 个月
  小记｜2026年12月  已更新（10504 字符）

完成：共 72 个月，新建 0，更新 1，跳过 71（未变化），失败 0
知识库：https://www.yuque.com/ahlon/vle8dq
```

**增量是怎么判断的**

本地库里有张 `uploads` 表，记着「知识库 + 标题 → doc_id + 正文 sha256」。每篇先算哈希：

- 哈希一致、且语雀上这篇还在 → 跳过（`跳过 71` 就是这么来的）
- 哈希变了 → `PUT` 覆盖正文
- 语雀上找不到这个标题 → `POST` 新建，并自动归到对应年份目录

**三种模式**

`upload` 用 `-m/--mode` 选口径，默认 `incremental`：

| 模式 | 传哪些 | 判定 | 典型场景 |
| --- | --- | --- | --- |
| `incremental`（默认） | 全部月份 | 只传正文哈希变了的 | 日常同步 |
| `range` | `--from/--to` 划的范围 | **忽略哈希，范围内全部重传** | 只想刷新某几个月 |
| `full` | 全部月份 | **忽略哈希，全部重传** | 换知识库、改过模板后整体刷新 |

```
python3 yuque_sync.py upload                                  # 增量，只动有变化的
python3 yuque_sync.py upload --from 2026-11 --to 2026-11      # 增量 + 只看这一个月
python3 yuque_sync.py upload --mode range --from 2026-11      # 这一个月强制重传
python3 yuque_sync.py upload --full                           # 全量重传（= --mode full）
```

几个约定：

- `--from/--to` 是**月份**粒度（`YYYY-MM`，也接受 `YYYY-MM-DD`，但只会取到月），两头都含
- 增量模式配 `--from/--to`，是「只在这个范围里找有变化的」，没变照样跳过
- `range` 模式必须给范围，否则直接报错退出（不会误传全库）
- `--force` 仍然保留，含义是「忽略哈希」，可单独和 `--from/--to` 组合；`--full` 就是它的全量版
- `--dry-run` 和三种模式都能一起用，先看要动几篇
- `mode range` / `mode full` 下如果中途 429 中断，重跑会从头再来一遍（因为不看哈希），建议加 `--interval 2`

**目录怎么处理**

接口 `PUT /repos/{book_id}/toc` 支持 `appendNode`。上传时先读目录：没有本年「yyyy年」分组就建一个，再把新月份尾插进去；已经在目录里的不动，所以不会出现重复节点。

**token 从哪来**

按顺序找，第一个命中就用：

1. 环境变量 `YUQUE_TOKEN`
2. `~/.yuque-notes-helper/token`（一行纯文本）
3. `~/.agents/skills/yuque/.env` 里的 `TOKEN` / `YUQUE_TOKEN`（既有配置，直接复用）

**参数**

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--repo` | `ahlon/vle8dq` | 目标知识库，`用户/知识库` 形式 |
| `--out` | `exports/` | 从哪读 Markdown |
| `-m, --mode` | `incremental` | `incremental` / `range` / `full`，见上面三种模式 |
| `--from` / `--to` | 不限 | 月份范围，格式 `YYYY-MM`，两头都含 |
| `--full` | 关 | 等同 `--mode full` |
| `--force` | 关 | 忽略哈希；配合 `--from/--to` 可只强刷某几段 |
| `--dry-run` | 关 | 只对比，不发写请求 |
| `--no-toc` | 关 | 只同步正文，不动目录 |
| `--interval` | 1.2 | 请求间隔秒数，**不要低于 1** |

**注意**

- 上传前先 `export`，否则传上去的是旧的导出文件
- 语雀对 token 调用有频率限制，偶发 429 会自动退避重试 3 次，仍失败就跳过这一篇、下次补
- 正文里只有本地意义的「> 返回索引：../00-索引.md」会在上传时自动去掉，语雀上不会出现死链

## 三、生成按月 HTML



```
python3 yuque_notes.py export
```

默认读 `data/yuque_notes.db`，写到 `exports/`：



* `00-索引.html` — 全部月份导航（建议从这页开始看），按年分组、带相对数量条

* `yyyy/小记｜yyyy年MM月.html` — 每月一个文件，按年份分目录存放，按创建时间升序

* 年份目录在导出时自动创建，例如 `exports/2026/`、`exports/2025/`；跨年的上月/下月翻页链接会自动写成 `../2025/...` 这种相对路径

**Markdown 长什么样**

按「月份 → 日期 → 时间」三级标题组织，粘贴到语雀、Obsidian 都能直接用大纲跳转：

```markdown
# 小记｜2026年12月

> 共 93 条 · 2026-12-01 至 2026-12-11 · 导出于 2026-12-12 21:47

## 2026-12-01

### 08:07

小红书投资反向指标

### 17:13 · 改 18:02

借用一段话，低级的快乐通过放纵就可获得……
```

* 同一天改过的笔记，时间后面跟「改 HH:MM」；跨天修改的，正文前加一行 `> ✎ 更新于 …`
* 笔记自带的标题统一降两级（`#` → `###`），不会和月份/日期/时间标题撞级；代码块里的 `#` 不动
* 链接卡片只保留「标题 + 链接」，不再把 URL 重复贴一遍（旧版会重复，已在本次修掉）
* 标签行形如 `标签：#读书 #笔记`（标签名用行内代码包裹），图片保留语雀 CDN 原地址

排版与阅读体验：



* 月份页按天分组，日期标题滚动时吸顶；每条小记左侧是时间栏，右侧是正文，长月份也能快速定位

* 时间栏显示创建时间（北京时间）；当天改过的在下方标注「改 HH:MM」，跨天改过的在正文下标注「更新于 yyyy-MM-dd HH:MM」

* 标签显示为 `#标签` 徽章；无文字内容的小记显示「（无文字内容）」，不会留下空白

* 保留标题、列表、表格、引用、图片、代码块、链接卡片；图片用原始 CDN 链接，点击在新标签页打开原图

* 宽表格放在可横向滚动的容器里，不会把页面撑开

* 跟随系统深浅色；打印时隐藏导航、避免小记被分页截断

* 页脚可返回索引、翻到上 / 下个月份

* lake 专有属性已清洗，样式内联在 `<style>` 里，粘贴到语雀 / Notion / 公众号等编辑器不易丢样式

### 2.1 只导出指定时间段



```
python3 yuque_notes.py export --from 2026-01 --to 2026-06   # 2026 上半年（含两端）
python3 yuque_notes.py export --from 2025-03 --to 2025-03   # 只要 2025 年 3 月
python3 yuque_notes.py export --from 2026-08                 # 从 2026 年 8 月至今
python3 yuque_notes.py export --to 2021-12                   # 截至 2021 年底
python3 yuque_notes.py export --from 2026-01-15 --to 2026-03-31  # 精确日期也可，仍按整月归档
```



* `--from` / `--start`：起始月份（**含**）；`--to` / `--end`：结束月份（**含**）

* 按**创建时间**（北京时间）归月，跨月内容归入创建月

* 月份文件仍是同名 `小记｜yyyy年MM月.html`，只是落在各自的年份目录里（内容为该月全部小记）

* 索引页使用**独立文件名**，不覆盖全量索引：


  * 范围 `00-索引｜2026年01月-2026年06月.html`

  * 单月 `00-索引｜2025年03月.html`

  * 起始 `00-索引｜2026年08月起.html`

  * 结束 `00-索引｜截至2021年12月.html`

## 四、查看统计



```
python3 yuque_notes.py stats
```

输出：总条数、有内容条数、带标签条数、时间范围、数据库路径。

## 命令速查



| 命令                                                          | 说明               |
| ----------------------------------------------------------- | ---------------- |
| `python3 yuque_sync.py login`                               | 首次登录，登录态存本机      |
| `python3 yuque_sync.py fetch`                               | 增量同步到 sqlite（默认） |
| `python3 yuque_sync.py fetch --full`                        | 全量重扫所有页        |
| `python3 yuque_sync.py fetch --from 2026-11`                | 只同步 2026-11 至今    |
| `python3 yuque_sync.py fetch --from 2026-09 --to 2026-10`   | 同步指定区间           |
| `python3 yuque_sync.py export`                              | 同步后导出 HTML + Markdown |
| `python3 yuque_sync.py upload --dry-run`                    | 看哪些月份需要上传     |
| `python3 yuque_sync.py upload`                              | 增量上传到语雀知识库    |
| `python3 yuque_sync.py status`                              | 看库内条数与登录态        |
| `python3 yuque_sync.py`                                     | 不带参数：完整帮助        |
| `python3 yuque_sync.py help fetch`                          | 看某个命令的全部参数       |
| `python3 yuque_notes.py export`                             | 生成全部月份 HTML + 索引 |
| `python3 yuque_notes.py export --from 2026-01 --to 2026-06` | 只导出区间（含两端）       |
| `python3 yuque_notes.py export --db a.db --out 目录`          | 指定数据库 / 输出目录     |
| `python3 yuque_notes.py stats`                              | 查看数据库统计          |
| `python3 yuque_notes.py fetch --from 2026-01 --to 2026-06`  | 打印该区间的抓取调用片段     |
| `python3 yuque_notes.py fetch-js --offset 0 --limit 20`     | 输出单页抓取 JS        |
| `python3 yuque_notes.py --help`                             | 查看帮助             |

`--from` / `--to` 同时接受 `--start` / `--end` 别名；格式支持 `YYYY-MM` 与 `YYYY-MM-DD`。

## 数据库结构

表 `notes`：



| 字段             | 类型                  | 说明                                     |
| -------------- | ------------------- | -------------------------------------- |
| `id`           | INTEGER PRIMARY KEY | 小记 ID                                  |
| `created_at`   | TEXT                | 创建时间（UTC ISO8601）                      |
| `updated_at`   | TEXT                | 更新时间（UTC ISO8601）                      |
| `published_at` | TEXT                | 发布时间（UTC ISO8601）                      |
| `tags`         | TEXT                | 标签 JSON 数组 `[{"id":...,"name":"..."}]` |
| `word_count`   | INTEGER             | 字数                                     |
| `content`      | TEXT                | 内容（语雀 lake HTML 原文）                    |

时间字段存 UTC，导出时统一转北京时间归月，所以不会出现「月初的小记跑到上月」。

可直接用 SQL、SQLiteStudio、pandas 或 AI 工具继续分析。

## 常见问题

**抓取提示未登录 / 401？**

不用管，`fetch` 会自己弹出登录窗口：识别到失效 → 提示一句 → 打开浏览器等你登录 → 登录成功自动关窗、继续把原来的同步跑完。你只要在弹出的窗口里扫码即可。

不想要这个行为就加 `--no-auto-login`，改成只提示。登录态约几个月有效，过期返回 401。
在助手会话里抓则确认浏览器已登录 [https://www.yuque.com/dashboard/notes](https://www.yuque.com/dashboard/notes)，并先导航到该页再抓取。

**`fetch` 报 http_429 / 退出码 3？**

被限流了。等几分钟到一小时再试，或把间隔调大：`python3 yuque_sync.py fetch --interval 2.5`。

**提示 playwright 未安装 / 找不到浏览器？**

```
python3 -m pip install playwright
python3 -m playwright install chromium
```

**中途断网或中断了？**

直接重跑同一条命令。写入按 id 幂等，已抓的会更新而不是重复，继续补齐剩余分页。

**换了电脑怎么继续？**

`data/yuque_notes.db` 是全部数据，拷过去即可。登录态不跟机器走，新机器跑一次 `login` 就行。

**重新导出会覆盖旧文件吗？**

月份文件按同名覆盖，以最新数据库为准。全量导出写 `00-索引.html`；带 `--from/--to` 时写独立范围索引，**不会覆盖**全量索引。

**某个月文件缺失？**

该月没有创建过小记（按创建时间归月）。例如 2021-04 就没有记录。

**只想上传到知识库？**

用浏览器打开 `exports/00-索引.html`，点进月份文件全选复制，粘贴到语雀文档 / Notion 即可。图片是外部链接，粘贴后通常保留。

## 更新记录

* **2026-12-15** `upload` 增加 `-m/--mode` 三档：`incremental`（默认，按哈希只传变化月份）、`range`（`--from/--to` 范围内全部重传）、`full`（全部重传，`--full` 是简写）；`range` 缺范围会直接报错，避免误传全库。输出开头会打印当前模式与范围。顺手处理了 `| head` 这类管道关闭时的 `BrokenPipeError` 报错。

* **2026-12-12** 重做 Markdown 内容结构：由「加粗时间戳 + 分割线」改为「H1 月份 → H2 日期 → H3 时间」，大纲可跳转；正文标题自动降两级避让结构层级，代码块不处理；链接卡片去掉重复 URL（18 处）；顶部信息补上日期范围。全量重导 72 个文件，条数仍是 8657，语雀侧已同步 72 篇。

* **2026-12-12** 新增 `upload` 子命令：把 `exports/yyyy/*.md` 增量上传到知识库。按正文 sha256 判断变更，未变的月份不发请求；新建月份自动在目录里建「yyyy年」分组并尾插。实测 72 个月首轮全部更新、0 失败，第二次运行 72 篇全部跳过；正文里本地专用的「返回索引」行上传时剥离。

* **2026-12-12** 导出产物按年份分目录：月份文件从 `exports/` 平铺改为 `exports/yyyy/小记｜yyyy年MM月.html`，年份目录自动创建；索引里的链接、月份页的返回索引、跨年翻月链接全部改成相对路径（跨年走 `../yyyy/`），Markdown 月页加了「返回索引」行。已把现有 144 个文件归入 2020–2026 各年目录，内容与库内 8657 条完全一致。

* **2026-12-12** 帮助体验对齐命令行习惯：不带任何参数直接打印完整说明（命令 + 每个命令的全部参数 + 常用示例 + 退出码），新增 `help [命令]` 子命令，`-h/--help` 同样输出这份总览；帮助文案由参数定义自动生成，中文字符按双宽对齐。

* **2026-12-12** 登录失效自动补登录：`fetch` 检测到 http_401 时不再只打印"请重新执行 login"，而是自动弹出登录窗口（`do_login` 与 `login` 共用同一套逻辑），登录成功后重开浏览器复探并继续原同步；新增 `--no-auto-login`、`--login-wait`（默认 300 秒）。

* 2026-12-12：重做按月 HTML 的排版。月份页改为按天分组、日期标题吸顶、左侧时间栏，正文按中文阅读节奏重设字号与间距；索引页按年分组并加相对数量条。顺带修掉几个显示问题：链接卡片 / 代码块的 class 被属性清洗误删、表格固定列宽把页面撑开、同日编辑显示成相同时间的「更新于」、正文空段落与空列表项留下的空白。导出流程与文件名不变，Markdown 产物内容不变（仅导出时间戳更新）。

* 2026-12-12：`fetch` 区分增量与全量。默认增量：整页无新增/无修改即停，日常同步十几秒完成；`--full` 才翻完所有页，用于补历史漏抓。实测同一库增量 1 页、全量按页数走完，两种结果一致。

* 2026-12-12：修复抓取不停止的问题。语雀只接受 `order=content_updated_at`，原来探测 `created_at` 永远失败，导致每次都全量扫约 430 页；改为按 `updated_at` 判断提前停止（附跨页倒序校验），`--from 2026-11` 由约 9 分钟降到 47 秒，命中结果一致。

* 2026-12-12：新增 `yuque_sync.py` 命令行入口。用 Playwright 持久化 profile 保存登录态，`login` 一次之后 `fetch` / `export` / `status` 全部可在终端直接跑，不再依赖助手会话；写入增加防降级判断，列表摘要不会覆盖库内完整正文。

* 2026-12-06：结构整理。抽出 `yuque_common.py` 作为唯一共享层，消除两个模块里重复的月份工具、时间解析、路径常量与浏览器 JS；导出产物经逐字节比对与重构前一致。

* 2026-12-02：`fetch` 新增 `start` / `end`（CLI `--from/--to`），支持只抓指定月份区间，自动探测排序能力，支持时提前停止、不支持时全量扫描后本地过滤。

* 2026-12-02：`export` 新增 `--from` / `--to`，支持只导出指定区间；范围索引用独立文件名，不覆盖全量索引。

* 2026-09-20：工具化。早期一次性转换脚本的逻辑并入 `yuque_notes.py`，新增 `stats` / `fetch-js` 子命令与 `fetch_notes.py` 抓取模块；文件名统一为「小记｜yyyy 年 MM 月」。

## License

[MIT](LICENSE) © 2026 ahlon