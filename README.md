# 知乎（Zhihu）图片上传 + 回答/文章/想法草稿 API 完整管线

> 整理自 2026-07 ~ 2026-12 的实战验证管线，可直接用于自动化写草稿。
> 所有端点均为 Web Cookie 认证，写操作**不需要** `x-zse-96` 签名。
> **只写草稿**，不调用任何 publish 接口——发布动作永远留给人。

## v3.0 更新（2026-12-27）

- **想法（pin）草稿可写**：旧版「无公开写 API」结论作废。`POST api.zhihu.com/content/drafts` 用 `action=pin` + `data.hybrid` 即可新建/更新，`scripts/zhihu_pipeline.py` 新增 `push_pin_draft` / `get_pin_draft` / `delete_pin_draft` / `list_pin_drafts`
- **回答草稿回读验收升级**：图片按 `v2-hash`（= 本地文件 md5）逐张比对，不再按完整 URL；锚点比对去标签、去空白；新增 `clear_answer_draft`（重试叠图后的擦除修复）
- **图片标记契约**：`<!--ZH_IMAGE:文件名-->` 独立成行；未匹配标记 / 图片未落位直接报错，不再把图堆到文末
- **图片上传**：Content-Type 按魔数识别（png/jpeg/gif/webp）、GIF 自动 `.gif` object key、复用 hash URL 先探活、轮询超时补发 `upload_result:"timeout"`
- **护栏升级**：限频状态跨进程落盘；pin 每日写入预算（默认 2 条/天）；`publish` URL 硬阻断
- **新增** `scripts/zhihu_draft_cli.py`（answer/pin 命令行，默认 dry-run）、`scripts/zhihu_question.py`（提问创建）、`tests/` 离线单测
- 详细协议见 `references/pin-drafts.md` 与 `references/field-notes.md`

### v3.0.1 修复（2026-12-27，独立评审后）

- **防丢稿**：pin 覆盖前强制读取旧稿并可选落快照（CLI 默认写 `<report>.snapshot.json`）；同标题查重改为精确匹配（不再对整段 JSON 做子串匹配），正文按去标点签名匹配，命中多篇直接报歧义停止；更新时未指定 `--topic` / `--image` **默认保留原话题与原配图**，要清空必须显式 `--clear-topics` / `--clear-images`
- **防假成功**：回答与 pin 回读验收统一检查「正文长度 + 首/中/尾三段锚点 + figure 数 + 图片 v2-hash + 话题集合 + 标题 + content_id」；4 张图对应 8 个懒加载 `<img>` 正常通过；改稿若只写成功但回读超时/失败，异常里保留稿件 ID（`qid` / `content_id`）并标记 `draft_written=true`，禁止盲目重写
- **清稿**：`clear_answer_draft` 默认保留正文只删图（`--wipe` 才清空），清前可存快照；回读 HTTP 403/超时**不会**报告 `CLEARED`
- **护栏统一**：限频状态加文件锁（并发抢最后额度只放行一个）、损坏状态文件直接停写、每日预算按「写入尝试」计（含更新/删除/失败）、403/429/code 10002 自动写入暂停标记阻止后续运行；预算耗尽时指定 ID 改稿同样在联网前停止
- **公开写隔离**：`zhihu_question.py` 默认只预检不创建；创建问题必须同时给 `--create` 和 `--expect-account`，回读校验标题精确匹配与话题字段
- 离线单测由 20 增至 48 个，覆盖事故回归（截断漏检、话题只出现在正文、清稿 403、并发预算、子串误覆盖等）

## 免责与使用边界

- 仅操作 **draft 端点**，不调用任何 publish 接口，发布动作永远留给人工授权。
- 登录凭证来自用户自己的浏览器登录态，本项目不含任何账号密码登录实现。
- 知乎随时可能调整接口，本文档反映的是 2026-12 验证时的行为。

## 架构总览

```
浏览器(Camofox/Playwright) storage-state.json
        |  提取 z_c0 + _xsrf (+ 全部 cookies)
        v
Python requests (Cookie 认证, 无签名)
        |
        +-- 图片: POST /images -> OSS PUT -> uploading_status -> 轮询 URL
        +-- 回答草稿: POST/PUT /api/v4/questions/{qid}/draft (HTML)
        +-- 文章草稿: POST /api/articles/drafts + PATCH /{id}/draft
        +-- 想法草稿: POST api.zhihu.com/content/drafts  {action:"pin", data:{...}}
        +-- 提问:     POST /api/v4/questions (Camofox 页内 fetch)
```

## 认证层

| 凭证 | 说明 | 获取方式 |
|------|------|---------|
| `z_c0` | 登录凭证，httpOnly，约 30 天有效 | 从浏览器 profile 的 `storage-state.json` 提取 |
| `_xsrf` | CSRF token | 同上；写操作放请求头 `x-xsrftoken` |
| 其余全部 cookies | 整串带上，只带 z_c0 会 500/422 | 同上 |

多份 profile 同时存在时取 `mtime` 最新的一份；也可用 `cookie_file=` 显式指定：

```python
from zhihu_pipeline import load_cookies, make_headers

cookies = load_cookies()                      # 默认 ~/.camofox/profiles/*/storage-state.json
cookies = load_cookies(cookie_file="~/.hermes/zhihu-cookies.json")
headers = make_headers(cookies, qid="123456")
```

## 图片上传四步流（2026-08-24 实测）

⚠️ **关键不变式：只要服务端发了 `upload_token`，就必须走完整链路**（OSS PUT → `uploading_status` 确认 → 轮询）。
基于 `state` 字段跳过 OSS PUT、或跳过确认步骤，都会让图片永远卡在 `status:"init"`。

```python
from zhihu_pipeline import upload_image

item = upload_image("images/01-cover.png", headers)
# item = {file, image_id, url, md5, width, height, reused}
```

要点：

- **Content-Type 按实际文件类型**（魔数优先：png/jpeg/gif/webp），OSS 签名串里的 Content-Type 必须一致
- **GIF 的 object key 追加 `.gif`**：`v2-{md5}.gif`
- 同 hash 图再次申请时服务端不再发 `upload_token`（`KeyError` 陷阱）；按 `image_id` 复用：
  `GET /images/{id}` 若 `status=="success"` 直接取 URL；若只有 `original_hash`，先探活
  `pic4.zhimg.com/{original_hash}` 再返回，探不活就继续轮询
- 轮询默认 180s（`ZHIHU_IMAGE_POLL_TIMEOUT` 可调）；超时会补发一次
  `PUT /images/{id}/uploading_status {"upload_result":"timeout"}` 再报错
- 备选简化路径（未长期验证，A/B 后采用）：`POST zhuanlan.zhihu.com/api/uploaded_images`
  （文章）或 `POST www.zhihu.com/api/v4/uploaded_images`（回答），字段 `picture` + `source`，响应直接含 `src`

## 回答草稿（问题维度）

```
POST 或 PUT https://www.zhihu.com/api/v4/questions/{question_id}/draft
payload = {"content": "<p>...</p>"}
```

- ✅ content 直接收 HTML：`<p>`、`<b>`、`<h2>`、`<figure class="image"><img src="..."/></figure>` 原生渲染
- ✅ 重复写入同一 question_id 是覆盖更新，不会新建；无草稿时 GET 返回 `200 {}`
- ✅ 方法（POST/PUT）按账号配置一次，**失败后不要自动换方法**：超时可能意味着已写入，换方法会重复写
- ❌ `/api/v4/questions/{qid}/drafts`（复数）404；`PATCH/DELETE` draft 405
- ❌ markdown 源码会原样显示不渲染，必须先转 HTML
- ❌ 只带 z_c0 不带完整 cookie 串会 500/422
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
- 有未匹配标记、或图片没找到标记（除非显式 `append_unmarked=True`）→ 直接报错
- 不传 `--image` 时 dry-run 的 `images` 为 0、标记原样残留，写入前务必核对

### 回读验收（写入后必做）

- **图片按 v2-hash 比对**：回读时知乎会把 URL 规范化（`picx` → `pic4`、加 `/50/` 和 `_b.jpg`），
  按完整 URL 匹配会误报缺图；提取 `v2-([0-9a-f]{32})` 与上传返回的 md5 逐张比对
- `content.count('<img')` 是图数的 2 倍（ztext 懒加载：`<noscript>` 真图 + 占位 img），
  图数一律看 `figures`（`<figure` 计数）或按 v2-hash 去重
- 锚点取正文去标签、去空白后的前 60 字（`<b>` 会把句子劈开，不能按原 HTML 字符串比对）
- 换稿后用 `forbid_keywords` 断言旧稿关键词残留为 0

### 失败重试会叠图 → 先擦后写

回答草稿写入超时后重试，第一次可能已把图挂上，重试再追加一遍（4 张变 8 个 img 标签）。
修复：`clear_answer_draft()`（`PUT {"content": ""}`）→ 回读 `figures:0` → 再正常写入。

## 想法（pin）草稿（2026-09 破解，2026-10 ~ 12 持续验证）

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
  只发 title 或 `content:[{type:'text'}]` 会把正文擦空
- **正文不支持内联图**：`<figure>/<img>` 会被剥掉，图片只走 `media.medias[]` 附件区
- 草稿支持标题字段（`data.title.title`）；脚本按标题查重，同批多条必须逐条不同标题
- 单篇回读必须带 `?action=pin`，否则返回「参数解析错误」
- **发布无法 API 直发**：`POST www.zhihu.com/api/v4/content/publish` 被服务端风控锁死
  （裸请求 code 10000；浏览器页内 fetch 10000/2000 交替）。正确姿势 = API 写完整草稿 + 人手动发
- **端点预算**：想法端点按请求频率风控（实测单日 8-9 次写入即 403/10002，冷却小时级）。
  一条想法 = 1 写 + 1 读 = 2 次，**任何产线单日最多安全 2 条**；脚本内置 `max_pins_per_day=2`
- 删除是软删除（POST 语义，DELETE 方法 405）；删除后列表仍回空壳记录

完整协议与 payload 样例见 [`references/pin-drafts.md`](./references/pin-drafts.md)。

## 文章草稿（专栏维度）

```
POST  https://zhuanlan.zhihu.com/api/articles/drafts     # 建 {title, content:"", delta_time:0} → 返回 id
PATCH https://zhuanlan.zhihu.com/api/articles/{id}/draft # 更新 {title, content(HTML)}
GET   https://zhuanlan.zhihu.com/api/articles/{id}/draft # 回读：state/title/content
```

- 文章草稿列表 GET 不可靠（403/500 都可能），验证只走单篇
- 封面字段是 `title_image` 不是 `cover`；每张正文图回读出现 2 个 v2-hash（图 + 缩略变体）是正常结构

## 提问（问题创建）

```
POST https://www.zhihu.com/api/v4/questions          # 免 x-zse-96 签名
{"type":0, "title":"…？", "topic_url_tokens":["19551275"], "detail":"…", "is_anonymous":false}
```

走 Camofox 页内 fetch（登录态在 Camofox 里，不是裸 requests）。要点：

- 标题 ≥ 15 字、以问号结尾；描述 150-300 字、纯文本、单段可读（`\n` 网页端不渲染）
- 空 payload POST 应返回 422（确认端点免签名且存活），再实建；成功后问题立即可见
- 长中文不要内插进 JS 字符串：先 `window.__qPayload = {...}` 暂存，再页内 fetch 引用
- 回读必须开独立新 tab 等 12-14 秒，核对 h1 标题 + 描述特征词 + 话题

脚本：`scripts/zhihu_question.py`，细节见 [`references/question-create.md`](./references/question-create.md)。

## 命令行（默认 dry-run）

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
- 成功/失败都会落 `--report`（失败写 `status: FAILED/VERIFY_FAILED`，不会残留上一轮旧报告）

## 工程护栏

1. **限频与预算**：写操作间隔 ≥60s（文件锁 + 跨进程状态文件，写前原子预占名额）；pin 每日 ≤2 次写入尝试（含更新/删除/失败）；回答额度独立
2. **防覆盖**：回答写前 GET 判空，非空需 `allow_overwrite`；想法按「精确标题 → 去标点正文签名」查重，命中需授权、多篇命中报歧义停止；覆盖前读旧稿并可落快照
3. **重试**：只在网络层重试；HTTP 已返回的错误不盲目重试（可能已写入）。轮询超时自动补发 timeout 确认
4. **降级**：批量传图逐张失败隔离，全部尝试完后带失败清单中止写入；图片复用 URL 先探活
5. **验证闭环**：每次写入后 GET 回读，校验正文长度 + 首/中/尾锚点 + figure 数 + 图片 v2-hash（+ pin 话题/标题/content_id）；失败抛 `DraftVerifyError` 带 stats 与稿件 ID，禁止盲目重写
6. **登录态监控**：z_c0 约 30 天过期；CookieCloud 等方案可自动同步浏览器 cookie
7. **风控止损**：pin 403/429/code 10002 写入暂停标记（6h）阻断后续运行；人工确认后 `clear_write_pause()`
8. **公开写隔离**：`zhihu_question.py` 默认只预检；创建须 `--create --expect-account`

## 测试

```bash
python3 -m unittest discover -s tests -v
```

离线单测（48 条）覆盖：图片四步流/复用/超时、回答草稿防覆盖/首中尾锚点+图数+hash 校验/清稿保留正文/清稿回读 403、想法 payload/全量更新保留字段与显式清空/精确标题与正文签名查重/预算与并发锁/风控暂停/删除、cookie 选最新 profile、图片标记契约（嵌入属性、非独立行、无图、重复）、上传失败隔离、提问脚本的创建门禁。

未覆盖（需线上实测后再收紧）：pin 详情响应的实际字段路径、回答回读 `data.content` 结构、`zhihu_question.py` 的 Camofox 页内 fetch 流程。

## License

MIT
