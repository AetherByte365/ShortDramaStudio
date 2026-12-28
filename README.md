# ShortDrama Studio · 短剧采集发布控制台

一个本地运行的短剧「**新剧采集 → 入库去重 → 在线预览 → 全集下载 → 多国家发布 → 每日定时刷新**」一体化 Web 控制台。后端基于 Python（FastAPI + SQLite），前端是零构建的原生 HTML/CSS/JS 单页应用，浏览器打开 `http://127.0.0.1:8000` 即可使用。

---

## 一、核心功能

| 模块 | 说明 |
| --- | --- |
| 新剧抓取 | 多平台适配器发现近期新剧，补全详情与全部分集，按「必须全集 + 跨平台剧名去重」入库；支持手动触发、单平台测试、每日定时抓取 |
| 剧库管理 | 记录平台、剧名、国家、原网址、上线日期、标签、简介、封面、分集与下载状态；支持筛选、搜索、排序、分页、清除剧目、补全上线日期 |
| 在线预览 | 已下载分集走本地 Range 流式播放（可拖动）；未下载的免费分集走 HLS 代理在线播放，无需先下载 |
| 全集下载 | HLS 分片并发下载 + AES-128 解密 + ffmpeg 无损合并为 MP4；失败自动降级 TS 直拼；付费锁定集跳过并记录原因 |
| 链接解析 | 粘贴单部剧详情页链接即可解析全集并一键下载，支持自定义保存根目录 |
| 发布到 DramaTV | 覆盖 10 个国家站点（VN/TH/ID/CA/US/JP/MX/BR/SA/EG），支持导出发布包或 HTTP 接口直推，逐国标记发布状态 |
| 每日定时刷新 | 自定义刷新时间与时区，到点自动抓取启用平台，可选自动发布 / 自动下载 |
| 任务与日志 | 下载队列、进度、取消、暂停恢复、失败重试；抓取日志含每平台耗时、发现/新增/跳过/错误明细 |

---

## 二、技术栈

| 层次 | 技术 | 用途 |
| --- | --- | --- |
| 语言与运行时 | Python 3.11+ | 后端全部逻辑 |
| Web 框架 | FastAPI + Starlette | REST API、静态资源托管、流式响应 |
| ASGI 服务器 | Uvicorn | 运行 FastAPI 应用 |
| 异步 HTTP | httpx（支持 HTTP/2） | 页面抓取、接口请求、HLS 分片下载与预览代理 |
| 浏览器指纹 | curl-cffi | 模拟 Chrome TLS 指纹，处理 Cloudflare 防护站点的封面/页面 |
| 数据存储 | SQLite（WAL 模式，标准库 `sqlite3`） | 剧库、分集、下载任务、发布记录、平台状态、设置 |
| 定时任务 | APScheduler（AsyncIOScheduler + CronTrigger） | 每日定时抓取 |
| HTML 解析 | BeautifulSoup4 + lxml | 通用 HTML 平台抓取、元数据与播放地址提取 |
| 加解密 | cryptography | HLS AES-128-CBC 分片解密 |
| 视频处理 | ffmpeg / ffprobe（随项目放在 `data/bin/`） | 分片合并封装 MP4、时长与视频流校验 |
| 转载源解析 | yt-dlp | YouTube / Dailymotion 公开视频提取与下载 |
| 前端 | 原生 HTML + CSS + JavaScript | 单页控制台，无 Node/打包步骤 |
| 前端播放器 | hls.js（已本地化到 `app/web/vendor/hls.min.js`） | 浏览器端 HLS 播放，不依赖外网 CDN |

---

## 三、目录结构

```
ShortDramaStudio/
├─ main.py                   # 启动入口（Web 控制台 + 定时任务），支持 --host/--port/--no-browser/--reload
├─ start.bat                 # Windows 双击启动脚本（优先使用 .venv）
├─ requirements.txt          # 真实第三方依赖清单
├─ reqirement.txt            # 兼容历史拼写：内容为 "-r requirements.txt"
├─ reqirements.txt           # 兼容少写 u 的拼写：内容为 "-r requirements.txt"
├─ proxy.txt.example         # 代理配置示例（复制为 proxy.txt 生效）
├─ config/
│  └─ platforms.json         # 零代码接入的通用 HTML 平台规则
├─ app/
│  ├─ api.py                 # FastAPI 路由：剧库 / 抓取 / 下载 / 预览代理 / 发布 / 设置
│  ├─ config.py              # 路径、发布国家、默认设置
│  ├─ db.py                  # SQLite 数据层（WAL、短连接）
│  ├─ crawler.py             # 抓取编排：并发调度、重试、封面、去重、入库
│  ├─ downloader.py          # HLS 解析、并发下载、AES 解密、ffmpeg 合并、任务队列
│  ├─ preview.py             # 本地文件 Range/HEAD 流、m3u8 改写、媒体类型推断
│  ├─ http.py                # HTTP 客户端工厂、重试退避、共享连接池、curl_cffi 封装
│  ├─ link_parser.py         # 单链接解析与入库
│  ├─ publisher.py           # 发布包导出 / HTTP 直推
│  ├─ scheduler.py           # 每日定时任务
│  ├─ fileops.py / utils.py / js_lite.py
│  ├─ scrapers/              # 各平台适配器（基类 + 内置平台 + 通用 HTML）
│  └─ web/                   # 前端：index.html / app.js / style.css / vendor/hls.min.js
└─ data/                     # 运行期数据（可整体备份/迁移）
   ├─ app.db                 # SQLite 数据库
   ├─ bin/                   # ffmpeg.exe / ffprobe.exe
   ├─ covers/                # 封面缓存
   ├─ downloads/             # 下载的视频（<根目录>/<剧名>/01.mp4）
   ├─ exports/               # 导出的发布包（exports/DramaTV/...）
   ├─ tmp/                   # 分片临时目录
   └─ logs/                  # 运行日志
```

---

## 四、环境配置与安装

### 1. 前置要求

| 项目 | 要求 |
| --- | --- |
| 操作系统 | Windows 10/11（主要支持）；Linux/macOS 亦可运行（需自备 ffmpeg 并在设置里指定路径） |
| Python | 3.11 及以上（3.10 可运行，推荐 3.11） |
| 网络 | 可访问目标短剧站点；部分站点需自备 HTTP 代理 |
| ffmpeg | 项目已内置 `data/bin/ffmpeg.exe`、`data/bin/ffprobe.exe`，无需另外安装 |

### 2. 创建虚拟环境并安装依赖

Windows PowerShell / cmd：

```bat
cd /d D:\ShortDramaStudio

:: 1) 创建虚拟环境（已有 .venv 可跳过）
python -m venv .venv

:: 2) 升级 pip 并安装依赖（默认源）
.venv\Scripts\python.exe -m pip install -U pip
.venv\Scripts\python.exe -m pip install -r requirements.txt

:: 或使用清华镜像加速
.venv\Scripts\python.exe -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
```

> 依赖文件名兼容：`pip install -r reqirements.txt`、`pip install -r reqirement.txt` 与 `pip install -r requirements.txt` 等价（前两者内容均为 `-r requirements.txt`）。

Linux / macOS：

```bash
cd ShortDramaStudio
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 3. 启动

```bat
:: 启动 Web 控制台（默认 http://127.0.0.1:8000，1.5 秒后自动打开浏览器）
.venv\Scripts\python.exe main.py

:: 或直接双击 start.bat
```

常用参数：

```bat
.venv\Scripts\python.exe main.py --port 9000          :: 更换端口
.venv\Scripts\python.exe main.py --no-browser         :: 不自动打开浏览器
.venv\Scripts\python.exe main.py --host 0.0.0.0       :: 允许局域网访问（注意安全）
.venv\Scripts\python.exe main.py --reload             :: 开发调试，代码变更自动重载
```

启动成功后可访问：

- 控制台：`http://127.0.0.1:8000/`
- 健康检查：`http://127.0.0.1:8000/api/health`
- 接口文档（FastAPI 自动生成）：`http://127.0.0.1:8000/docs`

首次启动会自动创建 `data/` 下的数据库与目录，并执行数据迁移与自检（文件状态校验、恢复中断下载任务等）。

### 4. 环境变量与代理配置

| 配置方式 | 说明 |
| --- | --- |
| `DRAMA_DATA_DIR` 环境变量 | 覆盖数据目录（默认 `项目根/data`），便于多实例或把数据放到其他磁盘 |
| 设置页 → `http_proxy` | 显式 HTTP 代理，优先级最高 |
| `proxy.txt` | 项目根目录文本文件，每行一个代理地址，`#` 开头为注释（参考 `proxy.txt.example`） |
| 环境变量代理 | `HTTPS_PROXY` / `http_proxy` / `ALL_PROXY` 等 |
| Windows 系统代理 | 自动读取注册表 Internet Settings |

代理对所有抓取、封面下载、HLS 预览代理、视频下载与 yt-dlp 生效。可在「定时与平台 → 下载与网络」直接填写并保存。

---

## 五、第三方库说明

完整版本约束见 [`requirements.txt`](requirements.txt)：

| 库 | 版本范围 | 作用 |
| --- | --- | --- |
| `fastapi` | `>=0.111,<1.0` | Web API 框架，提供路由、请求校验、异常处理 |
| `uvicorn[standard]` | `>=0.30,<1.0` | ASGI 服务器，承载 FastAPI 应用 |
| `httpx[http2]` | `>=0.27,<1.0` | 异步 HTTP 客户端，用于抓取、下载、HLS 代理 |
| `APScheduler` | `>=3.10,<4.0` | 每日定时抓取调度 |
| `cryptography` | `>=42.0` | AES-128-CBC 解密加密的 HLS 分片 |
| `beautifulsoup4` | `>=4.12` | HTML 解析 |
| `lxml` | `>=5.2` | BeautifulSoup 解析引擎，提升解析速度与容错 |
| `yt-dlp` | `>=2026.1.1` | YouTube / Dailymotion 转载源解析与下载 |
| `curl-cffi` | `>=0.7.0` | 浏览器 TLS 指纹模拟，绕过部分 Cloudflare 拦截 |
| `tzdata` | `>=2024.1` | Windows 上 `zoneinfo` 的 IANA 时区数据库 |
| `python-dotenv` | `>=1.0` | 可选，读取 `.env` 中的环境变量 |

> 前端 hls.js 已放在 `app/web/vendor/hls.min.js`，不需要 npm 安装，也不依赖外网 CDN。

---

## 六、如何使用

### 1. 抓取新剧

1. 启动后进入「剧库」页，点击「立即刷新新剧」；
2. 选择平台（默认全部启用平台）、抓取最近 N 天、单平台上限，点击开始；
3. 后台并发抓取，前端每 1.5 秒轮询进度，抓取日志实时显示各平台发现 / 新增 / 处理数量与错误；
4. 抓取结果自动入库、下载封面并按剧名跨平台去重；
5. 可在「定时与平台」中启用/停用平台、填写 `Cookie` / `base_url` / 入口地址，并「测试抓取」。

### 2. 在线预览

打开任意剧目的「详情 / 预览」弹窗，点击分集号即可播放：

- **已下载分集**：本地文件 Range 流（`GET /api/episodes/{id}/stream`），支持拖动进度条、HEAD 探测与 ETag / Last-Modified 缓存校验；
- **未下载分集**：后端解析播放地址并改写 m3u8（`GET /api/episodes/{id}/preview.m3u8`），分片 / 密钥 / init 分片统一经 `/api/proxy` 透传，自动附带平台 Referer 与 Cookie；
- **直链 MP4**：自动识别并交给代理透传，由浏览器原生播放；
- **付费锁定集**：返回 409 并提示无法预览，前端直接提示。

### 3. 下载与发布

- **下载全集**：剧目详情点「下载全集」，或在「下载任务」页查看队列；支持自定义下载根目录（全局或单剧），实际路径为 `<根目录>/<剧名>/01.mp4...`，同目录生成 `cover.jpg` 与 `简介.txt`；下载流程为「解析 m3u8 → 分片并发下载 → AES-128 解密 → 本地拼接 → ffmpeg 无损封装 MP4」，ffmpeg 不可用时自动降级为 TS 直拼；
- **链接解析**：在「链接解析」页粘贴详情页链接，可先「仅解析预览」或直接「解析并直接下载」；
- **发布到 DramaTV**：在「发布配置」页选择「导出发布包」（默认，输出到 `data/exports/DramaTV/{平台}_{剧目ID}_{剧名}/`，含 `metadata.json`、`publish_payload.json`、`cover.jpg`、`episodes/`）或填写 HTTP 接口直推参数（`API Base URL`、接口路径、Token 等），逐国标记已发布 / 待发布；
- **每日定时**：在「定时与平台」设置每天刷新时间、时区、抓取窗口、并发与代理，保存后立即生效。定时任务运行在控制台进程内，关闭窗口即停止。

### 4. 采集平台

内置适配器：FlickReels、NetShort、ReelShort、ShortMax、Free3Drama、MoboReels、GoodShort、ONShort（聚合转载源）、ShortDramaTV、Dramagas、YouTube、Dailymotion；`config/platforms.json` 可零代码增加通用 HTML 平台（自带 DramaBox 模板）。

各平台可用性随源站改版、地区封锁与会员策略变化，控制台会在平台卡片与剧目详情给出实测下载能力提示：

| 平台 | 典型情况 |
| --- | --- |
| FlickReels / NetShort / MoboReels | 列表、详情、分集可抓；免费集可下载，后续集源站付费锁定 |
| ReelShort / GoodShort | 国内直连可能 403，需配置可用代理；免费集可下、后续锁定 |
| ShortMax | 可抓清单，但网页流为私有加密，程序不破解、不会产出假视频 |
| ONShort | 多平台聚合转载源，可识别源平台；实测多数源可下全集 |
| YouTube / Dailymotion | 转载长片检索；可能需有效 Cookie 或可用网络（如 `data/youtube_cookies.txt`） |
| Free3Drama / DramaBox | 默认域名不可用或 WAF 拦截，模板建议关闭 |

> 本程序不绕过付费墙、会员限制或 DRM；锁定分集会标记为 `locked` 并写明原因。

**接入更多平台**：编辑 `config/platforms.json` 增加条目（`entry_urls`、`detail_re`、`detail_exclude_re`、`id_re`、`episode_re`、`tag_re`、`locked_hint_re`、`options`），重启后在界面启用；复杂站点可在 `app/scrapers/` 新增适配器并在 `app/scrapers/__init__.py` 的 `BUILTIN` 注册。

---

## 七、抓取与预览优化说明（本版本重点）

### 抓取（`app/crawler.py`）

- **平台级并发**：多个平台同时抓取（默认 3 个），受 `asyncio.Semaphore` 控制；
- **候选剧并发处理**：同一平台内多部候选剧并发补全详情、下载封面、入库（默认 4 个），整体耗时由串行累加变为按并发批次完成；
- **封面并发限流**：封面下载单独限流（默认 6 个），避免瞬时请求过多被 CDN 限流；
- **超时保护**：单平台 `fetch_new` 默认 300 秒、单部候选剧默认 75 秒，超时只影响当前项，不会拖死整次抓取；
- **同平台去重**：单次 `fetch_new` 结果先按 `platform_id` 去重并合并空字段；
- **并发安全查重**：对「剧名查重 → 下载封面 → 入库」增加在途占位（`_inflight_titles`），多平台并发时同名剧不会重复入库；
- **实时进度**：每处理完一部候选剧即写回 `crawl_runs` 进度，前端轮询可看到实时进展；
- **重试与容错**：保留指数退避重试；单个候选剧异常或超时只记录错误，不中断其他任务。

相关可调设置（`settings` 表 / `PUT /api/settings`）：

| 键 | 默认 | 范围 | 说明 |
| --- | --- | --- | --- |
| `crawl_concurrency` | `3` | 1–12 | 同时抓取的平台数 |
| `crawl_item_concurrency` | `4` | 1–16 | 每平台同时处理的候选剧数 |
| `crawl_cover_concurrency` | `6` | 1–16 | 封面并发下载数 |

### 预览（`app/api.py`、`app/preview.py`、`app/web/app.js`、`app/http.py`）

- **共享连接池**：HLS 代理与播放列表请求复用长连接 `AsyncClient`（按请求头/代理/超时生成池 key，默认 TTL 300 秒），避免每个分片重新 TCP + TLS 握手，首帧与拖动明显更快；
- **解析与清单短缓存**：播放地址缓存 30 秒、改写后的 m3u8 缓存 20 秒，重复点击或刷新不反复请求上游，降低被限流概率；
- **嵌套清单动态改写**：`/api/proxy` 收到 m3u8（内容类型或 `.m3u8` 后缀）时自动拉取并改写子清单 / 分片 / 密钥为代理地址，主清单嵌套场景也能播放；
- **修复 URL 二次解码**：移除对查询参数多余的 `unquote`，含 `%20` 等转义字符的分片地址不再被破坏；
- **本地流增强**：支持 `HEAD`、`Range`（含后缀范围与 416）、`ETag` / `Last-Modified`、媒体类型精确推断、`X-Content-Type-Options: nosniff`；
- **代理响应优化**：分片透传 `Range` / `Content-Range` / `Content-Encoding` 等头，成功响应带 `Cache-Control: public, max-age=3600` 允许浏览器缓存，异常响应不缓存；并发流受全局限流（48）保护；
- **安全防护**：代理仅允许 `http/https`，拒绝本机 / 内网 / 链路本地等地址，防止被当作 SSRF 跳板；
- **前端播放器增强**：丢弃切换分集后过期的异步响应、及时释放 Blob URL、HLS 网络错误自动重试（最多 3 次）与媒体错误自动恢复、Safari 原生 HLS 同样走 Blob 地址（修复直接指向可能返回 JSON 的接口的问题）。

---

## 八、主要配置项

保存在 SQLite `settings` 表，可在控制台界面或 `PUT /api/settings` 修改：

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `daily_time` | `09:00` | 每日定时抓取时间（HH:MM） |
| `timezone` | `Asia/Shanghai` | 定时任务时区 |
| `crawl_days` | `7` | 只抓最近 N 天内上线的剧（0 表示不过滤） |
| `per_platform_limit` | `30` | 单平台单次最多处理候选剧数 |
| `crawl_concurrency` / `crawl_item_concurrency` / `crawl_cover_concurrency` | `3` / `4` / `6` | 抓取并发（见上文） |
| `auto_publish` | `false` | 抓取完成后自动发布新剧 |
| `auto_download` | `false` | 抓取完成后自动下载新剧可播放分集 |
| `download_concurrency` / `episode_concurrency` / `segment_concurrency` | `4` / `2` / `12` | 下载任务并发 / 单剧分集并发 / 单集 HLS 分片并发 |
| `quality` | `best` | 清晰度偏好：`best` / `1080` / `720` / `480` / `360` |
| `download_dir` | `""` | 下载根目录（留空用 `data/downloads`）；所有剧目保存在 `<根目录>/<剧名>/` 下 |
| `ffmpeg_path` | `""` | 留空自动探测 `data/bin` 与 `PATH` |
| `http_proxy` | `""` | 显式 HTTP 代理 |
| `publisher.mode` | `export` | `export` 导出发布包 / `http` 直推接口 |
| `publisher.api_base_url` / `publish_endpoint` / `api_token` / `token_header` / `timeout` | — | HTTP 直推参数 |

平台级配置（控制台 → 定时与平台 → 某平台配置）：`base_url`、`cookies`、`entry_urls`、`headers`、`language_id` 等。

---

## 九、主要 API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | 健康检查 |
| GET | `/api/stats` | 总览统计（剧数、下载状态、上次抓取、下次定时、ffmpeg 状态） |
| GET | `/api/dramas` | 剧库列表（筛选 / 搜索 / 排序 / 分页） |
| GET / PATCH / DELETE | `/api/dramas/{id}` | 详情 / 修改 / 删除 |
| POST | `/api/crawl` | 触发抓取（`platforms`、`days`、`limit`、`refresh_existing`） |
| GET | `/api/crawl/runs[/{id}]` | 抓取记录与实时进度 |
| GET / PATCH | `/api/platforms[/{name}]` | 平台列表 / 启停与配置 |
| GET / PUT | `/api/settings` | 读取 / 保存设置 |
| POST | `/api/link/parse` / `/api/link/download` | 链接解析 / 解析并下载 |
| POST | `/api/dramas/{id}/download`、`/api/episodes/{id}/download` | 整剧 / 单集下载 |
| GET | `/api/downloads[/{task_id}]` | 下载任务列表 / 详情 |
| POST | `/api/downloads/{task_id}/cancel` 等 | 取消、暂停、恢复、重试失败 |
| GET / HEAD | `/api/episodes/{id}/stream` | 本地视频流（Range / HEAD） |
| GET | `/api/episodes/{id}/preview.m3u8` | 预览入口（本地返回 JSON 流地址，远端返回改写后的 m3u8） |
| GET / HEAD | `/api/proxy?url=&p=` | HLS 清单/分片代理（仅公网 http/https） |
| GET / POST | `/api/publish/*` | 发布统计、发布、人工标记 |

完整交互式文档：启动后访问 `/docs`（Swagger UI）。

---

## 十、常见问题

- **平台 403 / 超时 / 抓取失败**：多为地区封锁或反爬。配置有效 HTTP 代理，或在平台配置填 Cookie、改 `base_url` / `entry_urls` 后点「测试抓取」。
- **抓取变慢或请求过多**：在设置中下调 `crawl_concurrency`、`crawl_item_concurrency`、`crawl_cover_concurrency`；反之可适当上调加快速度。
- **预览失败 / 卡顿**：播放地址可能过期或源站限制，可重试；若仍失败，先下载该集后本地播放。确认左下角显示 `ffmpeg 就绪`。
- **只能下载前几集**：源站对付费/会员集不下发播放地址，程序标记 `locked` 并跳过，不会绕过；若你本人已开通会员，可在平台配置填自己的 Cookie 后重试。
- **端口被占用**：`main.py --port 9000` 换端口；若已有控制台实例在运行，脚本会直接打开已有页面。
- **清空数据重来**：关闭服务后删除 `data/app.db`（按需删除 `covers/`、`downloads/`、`exports/`），重启自动重建。
- **换机器迁移**：复制整个项目目录（`.venv` 建议在新机器重建，再执行 `pip install -r requirements.txt`）。

---

## 十一、说明与边界

- 采集平台可能随时改版，标注试验性的适配器可能需要按实际页面调整规则（`app/scrapers/` 或 `config/platforms.json`）。
- 本项目不提供绕过付费、会员、DRM 或私有加密的能力，也不对第三方内容的版权负责；请遵守目标站点服务条款与所在地区法律法规。
