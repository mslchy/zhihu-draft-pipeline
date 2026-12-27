---
name: zhihu-draft-pipeline
description: |
  知乎图片上传 + 回答/文章/想法草稿自动化管线（Cookie 认证，无需签名）。
  当需要：上传本地图片到知乎图床、创建/更新回答草稿、文章草稿、想法(pin)草稿、
  程序化创建提问、或建立限频/防覆盖/回读验收护栏时使用。
  仅操作 draft 端点，不实现任何发布动作。
---

# Zhihu Draft Pipeline Skill（v3.0.1 · 2026-12-27）

把图片传上知乎图床、把 HTML 正文存进草稿箱、把想法存进想法草稿箱——发布永远由人按下按钮。

## 何时触发

- 需要把本地图片上传到知乎图床并拿到外链
- 需要程序化创建/更新回答草稿（`POST/PUT /api/v4/questions/{qid}/draft`）
- 需要程序化创建/更新专栏文章草稿（zhuanlan drafts API）
- 需要程序化创建/更新/删除想法（pin）草稿（`api.zhihu.com/content/drafts`，`action=pin`）
- 需要程序化创建知乎提问（`POST /api/v4/questions`，走 Camofox 页内 fetch）
- 需要为批量发稿建立限频、防覆盖、回读验收、图片标记契约等工程护栏

## 快速开始

```python
from zhihu_pipeline import (load_cookies, make_headers, upload_image,
                            replace_image_markers, push_answer_draft,
                            push_pin_draft, clear_answer_draft)

cookies = load_cookies()                       # 取 mtime 最新的浏览器 profile（z_c0/_xsrf）
headers = make_headers(cookies, qid="123456")  # 完整 cookie 串 + CSRF 头

# --- 回答草稿 ---
html = open("answer.html", encoding="utf-8").read()   # 正文里的图片位写 <!--ZH_IMAGE:01-cover.png-->
uploaded = [upload_image("images/01-cover.png", headers)]
html = replace_image_markers(html, uploaded)           # 标记→<figure>，未匹配直接报错
rep = push_answer_draft(headers, "123456", html, allow_overwrite=True,
                        expected_md5s=[u["md5"] for u in uploaded])
print(rep["status"])  # DRAFT_SAVED；失败抛 DraftVerifyError(带 stats)

# --- 想法草稿（全量 payload；媒体走 media.medias[]，正文不内联图）---
# topics/images 传 None（省略）= 覆盖时保留旧稿原有话题/配图；传 [] 才清空
rep = push_pin_draft(headers, "标题", "<p>正文</p>", topics=["人工智能"],
                     images=uploaded, allow_overwrite=True,
                     snapshot_path="old-pin.json")
print(rep["content_id"], rep["status"])
```

命令行（默认 dry-run，必须 `--write-draft` 才写草稿）：

```bash
python3 scripts/zhihu_draft_cli.py answer --qid 123 --html-file answer.html \
    --image images/01-cover.png --write-draft --report report.json
python3 scripts/zhihu_draft_cli.py pin --title "标题" --html-file pin.html \
    --topic 人工智能 --image images/pin.png --write-draft
python3 scripts/zhihu_draft_cli.py clear-answer --qid 123 --snapshot old.json --write-draft
```

`zhihu_question.py` 默认只做预检；创建问题必须 `--create --expect-account "账号名"`。

## 目录结构

```
zhihu-draft-pipeline/
├── SKILL.md                      # 本文件：Agent 加载入口
├── README.md                     # 人类读者入口（中文，完整踩坑手册）
├── README.en.md                  # English overview
├── scripts/
│   ├── zhihu_pipeline.py         # 共享库（认证/上传/HTML/回答/想法/护栏）
│   ├── zhihu_draft_cli.py        # 命令行：answer / pin / clear-answer，默认 dry-run
│   └── zhihu_question.py         # 创建知乎提问（默认只预检；--create 才创建）
├── tests/
│   └── test_zhihu_pipeline.py    # 离线单测（mock HTTP，48 条）
├── examples/
│   └── draft_workflow.md         # 一次完整发稿的操作序列 + 故障手册
├── references/
│   ├── field-notes.md            # 端点矩阵、行为怪癖、版本变化
│   ├── pin-drafts.md             # 想法草稿协议、payload 样例、预算/风控
│   └── question-create.md        # 提问 API 协议、约束与回读
└── docs/
    └── CHANGELOG.md              # 版本记录
```

## 核心知识（30 秒版）

| 主题 | 要点 |
|------|------|
| 认证 | 浏览器 storage-state.json 取 mtime 最新 profile；`z_c0`+`_xsrf`，**整串 cookie** 必须带上（只带 z_c0 会 500）；无需 x-zse-96 |
| 图片四步流 | POST /images(STS凭证) → OSS PUT → **uploading_status 确认(2026-07起必须)** → 轮询 URL；有 token 就必须全链 |
| 同 hash 重传 | 服务端不再发 upload_token → GET /images/{id} 取 `original_hash`，**先探活** `pic4.zhimg.com/{hash}`，探不活回落轮询 |
| 回答草稿 | POST/PUT `/api/v4/questions/{qid}/draft`，content 直收 HTML；重复写是覆盖；无草稿 GET 返回 `200 {}` |
| 回答回读 | 图片按 **v2-hash=本地 md5** 比对（URL 会被规范化）；`<img` 计数是图数 2 倍；锚点去标签去空白比对 |
| 叠图修复 | `clear_answer_draft(keep_text=True)` 删图留正文（`--wipe` 才清空）；回读 403/超时不得报 CLEARED |
| 文章草稿 | POST zhuanlan/api/articles/drafts 建 + PATCH /{id}/draft 更新；封面字段 `title_image` |
| 想法 pin | POST `api.zhihu.com/content/drafts` `{action:"pin", data:{...}}`；`draft.id` 更新=全量替换；正文不内联图；单篇回读必须 `?action=pin` |
| 想法发布 | **API 无法发布**（风控锁 10000/2000）；只写草稿，人手动发 |
| 想法预算 | 端点按请求频次风控；单日最多安全 2 条（含回读），冷却小时级 |
| 提问 | POST `/api/v4/questions` 免签名，但要走 Camofox 页内 fetch；标题≥15字以？结尾；描述 150-300 字单段；空 payload 应 422 |
| 图片标记 | `<!--ZH_IMAGE:文件名-->` 独立成行，文件名与 `--image` basename 精确一致；未匹配/未落位报错 |

## 工程护栏（库内已内置）

1. 写前判空：回答非空需 `allow_overwrite=True`；pin 精确标题/正文签名查重，命中即要求 `allow_overwrite`，歧义或多篇命中直接停；覆盖前读旧稿、可落快照
2. `reserve_write_slot` — 文件锁 + 跨进程状态文件：等待间隔（默认 60s）同时原子预占名额；预算按「写入尝试」计（含更新/删除/失败）；状态文件损坏即停写
3. 风控暂停：pin 返回 403/429/code 10002 写入暂停标记（默认 6h），所有写函数联网前检查；人工确认后用 `clear_write_pause()` 解除
4. 回读验收 — 正文长度 + 首/中/尾锚点 + figure 数 + 图片 v2-hash + 话题集合 + 标题 + content_id；失败抛 `DraftVerifyError`，stats 带 `qid`/`content_id`/`draft_written`
5. `assert_draft_only` — 任何 URL 含 `publish` 直接抛错
6. `validate_image_markers` — dry-run 也跑；标记独占一行且与图片 1:1，禁止尾堆

## 边界与免责

- **仅 draft**：不实现 publish/answer 提交，不碰签名逆向，不含账号密码登录
- 凭证来自用户自己的浏览器登录态
- 接口行为以 2026-12 实测为准，知乎可能随时调整
