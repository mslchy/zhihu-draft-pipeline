<div align="center">

<img src="./assets/banner.svg" alt="zhihu-draft-pipeline banner" width="100%" />

# zhihu-draft-pipeline

**知乎图片上传 + 回答 / 文章 / 想法草稿自动化管线**

Cookie 认证 · 无需 `x-zse-96` 签名 · 写后回读验收 · 只写草稿，发布永远交给人工

[![GitHub](https://img.shields.io/badge/GitHub-mslchy-181717?style=flat-square&logo=github)](https://github.com/mslchy)
[![Repository](https://img.shields.io/github/stars/mslchy/zhihu-draft-pipeline?style=flat-square&logo=github&label=stars)](https://github.com/mslchy/zhihu-draft-pipeline/stargazers)
[![License](https://img.shields.io/badge/license-MIT-2ea44f?style=flat-square)](./LICENSE)
[![Python](https://img.shields.io/badge/python-3.9%2B-3776ab?style=flat-square&logo=python&logoColor=white)](#-快速开始)
[![Tests](https://img.shields.io/badge/tests-48%20passed-2ea44f?style=flat-square)](#-测试)
[![Release](https://img.shields.io/badge/release-v3.0.1-2ea44f?style=flat-square)](./docs/CHANGELOG.md)
[![Draft only](https://img.shields.io/badge/publish-never%20automated-e5534b?style=flat-square)](#-边界与免责)

[简体中文](./README.md) · [English](./README.en.md)

[快速开始](#-快速开始) · [能力矩阵](#-能力矩阵) · [工作原理](#-工作原理) · [工程护栏](#-工程护栏) · [文档导航](#-文档导航)

</div>

---

## 💡 这是什么

一套从 2026 年 7 月到 12 月反复实测、踩坑、回填的**知乎草稿自动化管线**。不碰签名逆向、不做账号密码登录——只复用你自己浏览器里的登录态，把「传图 → 写草稿 → 回读验收」这条链路做成可复用的 Python 库和命令行工具。

> [!WARNING]
> **只写草稿，永不发布。** 仓库里没有任何发布实现，所有 URL 先过 `assert_draft_only` 硬阻断；知乎发布接口本身也被风控锁死。最终发布动作永远由人在知乎 App / 网页完成。

<div align="center">

| 🖼️ 图片四步上传 | 📝 五类写操作 | 🛡️ 回读验收 | 🔒 写入护栏 |
| :---: | :---: | :---: | :---: |
| 魔数 Content-Type · GIF 处理 · hash 复用探活 · 超时确认 | 回答 · 想法 · 文章草稿 · 提问（需显式授权） | 长度 + 首中尾锚点 + figure 数 + v2-hash · 48 条离线单测 | 文件锁原子占额 · 每日预算 · 403 自动暂停 · 串行限频 |

</div>

## 📑 目录

- [这是什么](#-这是什么)
- [快速开始](#-快速开始)
- [能力矩阵](#-能力矩阵)
- [工作原理](#-工作原理)
- [端点与实战细节](#-端点与实战细节)
  - [回答草稿](#回答草稿问题维度)
  - [图片标记契约](#图片标记契约钉死写法)
  - [回读验收](#回读验收写入后必做)
  - [失败重试会叠图 → 先擦后写](#失败重试会叠图--先擦后写)
  - [想法（pin）草稿](#想法pin草稿)
  - [文章草稿](#文章草稿专栏维度)
  - [提问](#提问问题创建)
- [命令行](#-命令行默认-dry-run)
- [工程护栏](#-工程护栏)
- [测试](#-测试)
- [文档导航](#-文档导航)
- [版本记录](#-版本记录)
- [边界与免责](#-边界与免责)

## 🚀 快速开始

**环境要求**：Python 3.9+、`requests`；一个能正常登录知乎的浏览器 profile（Camofox / Playwright 的 `storage-state.json`，或导出的 cookie JSON）。

```bash
git clone https://github.com/mslchy/zhihu-draft-pipeline.git
cd zhihu-draft-pipeline
pip install requests

# 1) 先预演：不联网、不写草稿，只做本地检查
python3 scripts/zhihu_draft_cli.py answer --qid 2074086385397544896 \
    --html-file answer.html \
    --image images/01-cover.png --image images/02-chart.png \
    --expect-figures 2

# 2) 确认无误后写草稿（必须显式 --write-draft；不会发布）
python3 scripts/zhihu_draft_cli.py answer --qid 2074086385397544896 \
    --html-file answer.html \
    --image images/01-cover.png --image images/02-chart.png \
    --expect-figures 2 --write-draft --report report.json
```

**作为 Python 库使用**：

```python
import sys
sys.path.insert(0, "scripts")

from zhihu_pipeline import (load_cookies, make_headers, upload_image,
                            push_answer_draft, replace_image_markers)

cookies = load_cookies()   # 默认 ~/.camofox/profiles/*/storage-state.json，取 mtime 最新
headers = make_headers(cookies, qid="2074086385397544896")

image = upload_image("images/01-cover.png", headers)
html = replace_image_markers(open("answer.html", encoding="utf-8").read(), [image])

report = push_answer_draft(headers, "2074086385397544896", html,
                           expected_md5s=[image["md5"]],
                           min_interval=0)
print(report["status"], report["publish_called"])   # DRAFT_SAVED False
```

> [!NOTE]
> 浏览器登录态里需要 `z_c0` + `_xsrf` + 全部其余 cookies；只带 `z_c0` 会在部分端点 500/422。也可以显式指定 `load_cookies(cookie_file="~/.hermes/zhihu-cookies.json")`。

## 🧭 能力矩阵

| 能力 | 库 / 脚本入口 | 状态 | 说明 |
| :--- | :--- | :---: | :--- |
| 图片上传 | `upload_image` | ✅ | 四步流：申请凭证 → OSS PUT → `uploading_status` 确认 → 轮询 URL；支持 hash 复用与超时确认 |
| 回答草稿 | `push_answer_draft` · `clear_answer_draft` · `preflight_answer_draft` | ✅ | 问题维度；HTML 直接写入；写前判空、写后结构化验收 |
| 想法（pin）草稿 | `push_pin_draft` · `get_pin_draft` · `list_pin_drafts` · `delete_pin_draft` | ✅ | `action=pin` + `data.hybrid`；全量更新；查重、快照、每日 ≤2 次写入尝试 |
| 文章草稿 | 协议见 `references/field-notes.md` | 📄 | 端点已验证，目前只提供协议文档，未做库封装 |
| 提问 | `scripts/zhihu_question.py` | ⚠️ | 公开写操作，默认只预检；创建必须同时 `--create --expect-account` |
| 发布 | — | ❌ | 永不实现；`assert_draft_only` 硬阻断，发布永远留给人工 |

## 🏗️ 工作原理

```mermaid
flowchart LR
    subgraph AUTH["① 登录态"]
        A1["浏览器 profile<br/>storage-state.json"]
        A2["load_cookies()<br/>z_c0 + _xsrf + 全部 cookies"]
        A1 --> A2
    end

    subgraph API["② Cookie 认证请求 · 无需 x-zse-96"]
        B1["图片四步上传<br/>POST /images → OSS PUT → uploading_status → 轮询"]
        B2["回答草稿<br/>POST/PUT /api/v4/questions/{qid}/draft"]
        B3["想法草稿<br/>POST api.zhihu.com/content/drafts"]
        B4["文章草稿<br/>POST /api/articles/drafts"]
        B5["提问（需显式授权）<br/>Camofox 页内 fetch"]
    end

    subgraph VERIFY["③ 写后回读验收"]
        C1["正文长度 · 首/中/尾锚点 · figure 数<br/>图片 v2-hash · 话题 · 标题 · content_id"]
        C2["DraftVerifyError<br/>保留稿件 ID · draft_written=true"]
        C3["✅ 草稿待人工发布<br/>publish_called=false"]
    end

    A2 --> B1 & B2 & B3 & B4 & B5
    B1 & B2 & B3 & B4 --> C1
    B5 --> C1
    C1 -->|通过| C3
    C1 -->|失败| C2
    C3 -.->|永不自动化| X["❌ publish"]
```

### 认证层

| 凭证 | 说明 | 获取方式 |
| :--- | :--- | :--- |
| `z_c0` | 登录凭证，httpOnly，约 30 天有效 | 从浏览器 profile 的 `storage-state.json` 提取 |
| `_xsrf` | CSRF token | 同上；写操作放请求头 `x-xsrftoken` |
| 其余全部 cookies | 整串带上，只带 `z_c0` 会 500/422 | 同上 |

多份 profile 同时存在时取 `mtime` 最新的一份；也可用 `cookie_file=` 显式指定：

```python
from zhihu_pipeline import load_cookies, make_headers

cookies = load_cookies()                      # 默认 ~/.camofox/profiles/*/storage-state.json
cookies = load_cookies(cookie_file="~/.hermes/zhihu-cookies.json")
headers = make_headers(cookies, qid="123456")
```

### 图片上传四步流（2026-08-24 实测）

> [!IMPORTANT]
> **关键不变式：只要服务端发了 `upload_token`，就必须走完整链路**（OSS PUT → `uploading_status` 确认 → 轮询）。基于 `state` 字段跳过 OSS PUT、或跳过确认步骤，都会让图片永远卡在 `status:"init"`。

```python
from zhihu_pipeline import upload_image

item = upload_image("images/01-cover.png", headers)
# item = {file, image_id, url, md5, width, height, reused}
```

要点：

- **Content-Type 按实际文件类型**（魔数优先：png / jpeg / gif / webp），OSS 签名串里的 Content-Type 必须一致
- **GIF 的 object key 追加 `.gif`**：`v2-{md5}.gif`
- 同 hash 图再次申请时服务端不再发 `upload_token`（`KeyError` 陷阱）；按 `image_id` 复用：
  `GET /images/{id}` 若 `status=="success"` 直接取 URL；若只有 `original_hash`，先探活
  `pic4.zhimg.com/{original_hash}` 再返回，探不活就继续轮询
- 轮询默认 180s（`ZHIHU_IMAGE_POLL_TIMEOUT` 可调）；超时会补发一次
  `PUT /images/{id}/uploading_status {"upload_result":"timeout"}` 再报错
- 备选简化路径（未长期验证，A/B 后采用）：`POST zhuanlan.zhihu.com/api/uploaded_images`
  （文章）或 `POST www.zhihu.com/api/v4/uploaded_images`（回答），字段 `picture` + `source`，响应直接含 `src`

## 🔌 端点与实战细节

### 回答草稿（问题维度）

```
POST 或 PUT https://www.zhihu.com/api/v4/questions/{question_id}/draft
payload = {"content": "<p>...</p>"}
```

- ✅ `content` 直接收 HTML：`<p>`、`<b>`、`<h2>`、`<figure class="image"><img src="..."/></figure>` 原生渲染
- ✅ 重复写入同一 `question_id` 是覆盖更新，不会新建；无草稿时 GET 返回 `200 {}`
- ✅ 方法（POST / PUT）按账号配置一次，**失败后不要自动换方法**：超时可能意味着已写入，换方法会重复写
- ❌ `/api/v4/questions/{qid}/drafts`（复数）404；`PATCH/DELETE` draft 405
- ❌ markdown 源码会原样显示不渲染，必须先转 HTML
- ❌ 只带 `z_c0` 不带完整 cookie 串会 500/422
- 表格用原生 `<table>`（可加 `data-draft-type="table"`）

### 图片标记契约（钉死写法）

HTML 里把 `<!--ZH_IMAGE:文件名.png-->` 放在**独立行**（封面置顶、其余按段落均匀插入），
`--image` 传入同名文件后由脚本整体替换成 `<figure>`：

```html
<!--ZH_IMAGE:01-cover.png-->
<p><b>📌 先给结论</b></p>
<h2>🧭 第一节</h2>
<p>...</p>
<!--ZH_IMAGE:02-chart.png-->
```

- 标记文件名必须与 `--image` 的 basename 精确一致
- 标记必须独占一行；写在属性里、和正文同一行、重复标记、有标记没图、有图没标记（除非显式 `append_unmarked=True`）→ 直接报错
- dry-run 也会跑标记预检；不传 `--image` 时 `images` 为 0、标记原样残留，写入前务必核对

### 回读验收（写入后必做）

- **图片按 v2-hash 比对**：回读时知乎会把 URL 规范化（`picx` → `pic4`、加 `/50/` 和 `_b.jpg`），
  按完整 URL 匹配会误报缺图；提取 `v2-([0-9a-f]{32})` 与上传返回的 md5 逐张比对
- `content.count('<img')` 是图数的 2 倍（ztext 懒加载：`<noscript>` 真图 + 占位 img），
  图数一律看 `figures`（`<figure` 计数）或按 v2-hash 去重；4 张图对应 8 个 `<img>` 标签属于正常，验收通过
- **验收五件事**：正文长度 ≥ 期望 90%、去标签去空白后的首 / 中 / 尾三段锚点都在、figure 数与期望一致、
  图片 hash 集合匹配、没有多余关键词（`forbid_keywords` / `--forbid-keyword`）
- 写成功但回读失败/超时时抛 `DraftVerifyError`（或带 `draft_written=True` 的错误），stats 里保留 `qid` / `content_id`——
  **此时稿件可能已经写进去了，先人工核验，禁止盲目重写**

### 失败重试会叠图 → 先擦后写

回答草稿写入超时后重试，第一次可能已把图挂上，重试再追加一遍（4 张变 8 个 img 标签）。
修复路径：`clear_answer_draft(headers, qid)` → 默认**删掉 `<figure>`、保留正文**，回读 `figures:0` 后再正常写入；
要整篇清空用 `keep_text=False`（CLI `--wipe`）。清稿前可 `snapshot_path=` 留底；回读 HTTP 403 / 超时**不会**报告 `CLEARED`。

### 想法（pin）草稿

> 2026-09 打通，2026-10 ~ 12 持续验证。旧版「pin 无公开写 API」的结论已作废。

```
新建/更新  POST https://api.zhihu.com/content/drafts
body       {"action": "pin", "data": { ... }}          # action 与 data 平级
列表       GET  https://www.zhihu.com/api/v4/content/drafts?action=pin
单篇回读   GET  https://api.zhihu.com/content/drafts/{id}?action=pin   # 参数不可省
删除       POST https://api.zhihu.com/content/drafts  {action:"pin", data:{draft:{id}, disabled:1, deleted:1}}
```

`data` 关键块：`hybrid{html,textLength}`、`title{title}`、`topic{topics:[{topic_id:"",topic_name:"#话题#"}]}`、
`media{medias:[{image:{url,originalUrl,width,height}}]}`、`draft{disabled:1, id?}`。

- `draft.id` 缺省 = 新建（返回 `data.contentId`）；带 id = 原位更新
- **更新是全量替换**：带 `draft.id` 时必须一次带全 hybrid + title + topic + media + draft，
  只发 title 或 `content:[{type:'text'}]` 会把正文擦空。库内更新时会先读旧稿并合并字段：
  `topics=None` / `images=None` 默认保留原有话题与配图，传 `[]` 才是显式清空
- **正文不支持内联图**：`<figure>/<img>` 会被剥掉，图片只走 `media.medias[]` 附件区
- **查重与快照**：标题精确匹配优先，其次按去标点正文签名；命中多篇直接报歧义停止。
  命中已有草稿需 `allow_overwrite=True`，覆盖前强制读旧稿并落快照（`snapshot_path=`，CLI 默认 `<report>.snapshot.json`）
- 单篇回读必须带 `?action=pin`，否则返回「参数解析错误」；回读校验正文长度 + 首中尾锚点 + 标题 + 话题集合 + 配图 URL + `content_id`；
  话题只出现在正文、没进 `topics` 字段会验收失败
- **发布无法 API 直发**：`POST www.zhihu.com/api/v4/content/publish` 被服务端风控锁死
  （裸请求 code 10000；浏览器页内 fetch 10000/2000 交替）。正确姿势 = API 写完整草稿 + 人手动发
- **端点预算**：想法端点按请求频率风控（实测单日 8-9 次写入即 403/10002，冷却小时级）。
  一条想法 = 1 写 + 1 读 = 2 次，**任何产线单日最多安全 2 条**；库内置 `max_pins_per_day=2` 强制，
  预算按写入尝试计（含更新 / 删除 / 失败）
- 删除是软删除（POST 语义，DELETE 方法 405）；删除后列表仍会回空壳记录

完整协议与 payload 样例见 [`references/pin-drafts.md`](./references/pin-drafts.md)。

### 文章草稿（专栏维度）

```
POST  https://zhuanlan.zhihu.com/api/articles/drafts     # 建 {title, content:"", delta_time:0} → 返回 id
PATCH https://zhuanlan.zhihu.com/api/articles/{id}/draft # 更新 {title, content(HTML)}
GET   https://zhuanlan.zhihu.com/api/articles/{id}/draft # 回读：state/title/content
```

- 文章草稿列表 GET 不可靠（403/500 都可能），验证只走单篇
- 封面字段是 `title_image` 不是 `cover`；每张正文图回读出现 2 个 v2-hash（图 + 缩略变体）是正常结构

### 提问（问题创建）

```
POST https://www.zhihu.com/api/v4/questions          # 免 x-zse-96 签名
{"type":0, "title":"…？", "topic_url_tokens":["19551275"], "detail":"…", "is_anonymous":false}
```

走 Camofox 页内 fetch（登录态在 Camofox 里，不是裸 requests）。要点：

- 标题 ≥ 15 字、以问号结尾；描述 150-300 字、纯文本、单段可读（`\n` 网页端不渲染）
- 空 payload POST 应返回 422（确认端点免签名且存活），再实建；成功后问题立即可见
- 长中文不要内插进 JS 字符串：先 `window.__qPayload = {...}` 暂存，再页内 fetch 引用
- 回读必须开独立新 tab 等 12-14 秒，核对 h1 精确标题 + 描述特征词 + 话题字段

> [!CAUTION]
> 提问是**公开写操作**。`scripts/zhihu_question.py` 默认只做预检，不会创建问题；创建必须同时提供
> `--create` 和 `--expect-account "账号名"`，否则在联网前退出。请务必在人工授权后执行，细节见
> [`references/question-create.md`](./references/question-create.md)。

## 💻 命令行（默认 dry-run）

```bash
# 预演（不联网、不写）
python3 scripts/zhihu_draft_cli.py answer --qid 123 --html-file answer.html \
    --image images/01-cover.png --image images/02-chart.png

# 真实写入草稿（必须显式 --write-draft；不会发布）
python3 scripts/zhihu_draft_cli.py answer --qid 123 --html-file answer.html \
    --image images/01-cover.png --image images/02-chart.png \
    --expect-figures 2 --write-draft --report report.json

# 想法草稿
python3 scripts/zhihu_draft_cli.py pin --title "标题" --html-file pin.html \
    --topic 人工智能 --image images/pin.png --write-draft --report pin-report.json

# 清稿（默认只删图、保留正文；加 --wipe 才清空）
python3 scripts/zhihu_draft_cli.py clear-answer --qid 123 --snapshot old.json --write-draft
```

- `--allow-overwrite` 覆盖已有非空草稿；`--overwrite-id` 指定原地覆盖的想法草稿
- 想法更新时省略 `--topic` / `--image` 会保留旧稿原有话题/配图；要清空用 `--clear-topics` / `--clear-images`
- `--expect-figures` 写前核对 figure 数；`--forbid-keyword` 换稿后断言旧稿关键词残留为 0
- `--method POST|PUT` 配置回答草稿写入方法（默认 POST，env `ZHIHU_ANSWER_DRAFT_METHOD`）
- 成功/失败都会落 `--report`（失败写 `status: FAILED / VERIFY_FAILED`，不会残留上一轮旧报告）

## 🛡️ 工程护栏

| # | 护栏 | 实现 |
| :-: | :--- | :--- |
| 1 | **限频与预算** | 写操作间隔 ≥60s；文件锁 + 跨进程状态文件，写前原子预占名额；pin 每日 ≤2 次写入尝试（含更新 / 删除 / 失败），回答额度独立；预算耗尽时指定 ID 改稿也在联网前停止 |
| 2 | **防覆盖** | 回答写前 GET 判空，非空需 `allow_overwrite`；想法按「精确标题 → 去标点正文签名」查重，命中需授权、多篇命中报歧义停止；覆盖前读旧稿并可落快照 |
| 3 | **重试** | 只在网络层重试；HTTP 已返回的错误不盲目重试（可能已写入）。轮询超时自动补发 timeout 确认 |
| 4 | **降级** | 批量传图逐张失败隔离，全部尝试完后带失败清单中止写入；图片复用 URL 先探活 |
| 5 | **验证闭环** | 每次写入后 GET 回读，校验正文长度 + 首 / 中 / 尾锚点 + figure 数 + 图片 v2-hash（+ pin 话题 / 标题 / content_id）；失败抛 `DraftVerifyError` 带 stats 与稿件 ID，禁止盲目重写 |
| 6 | **登录态监控** | `z_c0` 约 30 天过期；CookieCloud 等方案可自动同步浏览器 cookie |
| 7 | **风控止损** | pin 403 / 429 / code 10002 写入暂停标记（默认 6h）阻断后续运行；人工确认后 `clear_write_pause()`；状态文件损坏直接停写 |
| 8 | **公开写隔离** | `zhihu_question.py` 默认只预检；创建须 `--create --expect-account`；`assert_draft_only` 对任何 `publish` URL 硬抛错 |

## 🧪 测试

```bash
python3 -m unittest discover -s tests -v
```

离线单测（**48 条**，全部 mock HTTP，不碰网络）覆盖：图片四步流 / 复用 / 超时、回答草稿防覆盖 / 首中尾锚点 + 图数 + hash 校验 / 清稿保留正文 / 清稿回读 403、想法 payload / 全量更新保留字段与显式清空 / 精确标题与正文签名查重 / 预算与并发锁 / 风控暂停 / 删除、cookie 选最新 profile、图片标记契约（嵌入属性、非独立行、无图、重复）、上传失败隔离、提问脚本的创建门禁。

未覆盖（需线上实测后再收紧）：pin 详情响应的实际字段路径、回答回读 `data.content` 结构、`zhihu_question.py` 的 Camofox 页内 fetch 流程。

## 🗂️ 文档导航

| 文档 | 内容 |
| :--- | :--- |
| [`SKILL.md`](./SKILL.md) | Agent Skills 入口：快速用法、护栏说明、踩坑表 |
| [`INDEX.md`](./INDEX.md) | 仓库文件目录 |
| [`references/field-notes.md`](./references/field-notes.md) | 端点矩阵、字段、Cookie 提取、历史踩坑 |
| [`references/pin-drafts.md`](./references/pin-drafts.md) | 想法草稿协议、完整 payload 样例、预算与风控 |
| [`references/question-create.md`](./references/question-create.md) | 提问 API、话题 id、创建门禁、独立 tab 回读 |
| [`examples/draft_workflow.md`](./examples/draft_workflow.md) | 4 图回答草稿端到端示例 |
| [`docs/CHANGELOG.md`](./docs/CHANGELOG.md) | 版本演进与每次踩坑记录 |

## 📌 版本记录

- **v3.0.1**（2026-12-27，独立评审后修复）：想法覆盖快照与精确查重；回读验收升级为正文长度 + 首 / 中 / 尾锚点 + figure 数 + hash + 话题 + 标题；清稿默认留正文且 403 不报 `CLEARED`；文件锁原子预算、损坏状态停写、风控暂停标记；提问默认只预检；单测 20 → 48。
- **v3.0**（2026-12-27）：打通想法（pin）草稿写入；图片按 v2-hash 验收；`<!--ZH_IMAGE:文件名-->` 标记契约；魔数 Content-Type、GIF 处理、复用探活、超时确认；新增 CLI 与离线单测。
- **v2.0**（2026-08-25）：首个共享库版本，回答草稿、图片上传、Cookie 认证与限频护栏。

完整变更见 [`docs/CHANGELOG.md`](./docs/CHANGELOG.md)。

## ⚠️ 边界与免责

- **仅操作 draft 端点**，不调用任何 publish 接口，发布动作永远留给人工授权。
- 登录凭证来自用户自己的浏览器登录态；本项目不含任何账号密码登录实现。
- 知乎随时可能调整接口，本项目反映的是 **2026-12 验证时**的行为；如遇 403 / 10002 请先停手，不要加次数硬撞。

## 📄 License

[MIT](./LICENSE) © 2026 mslchy

<div align="center">
<sub>草稿交给 API，发布交给人 · built by <a href="https://github.com/mslchy">mslchy</a></sub>
</div>
