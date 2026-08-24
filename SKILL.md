---
name: zhihu-draft-pipeline
description: |
  知乎图片上传 + 回答/文章草稿自动化管线（Cookie 认证，无需签名）。
  当需要：上传本地图片到知乎图床、创建/更新回答草稿或文章草稿、批量配图发稿时使用。
  仅操作 draft 端点，不实现任何发布动作。
---

# Zhihu Draft Pipeline Skill

把图片传上知乎图床、把 HTML 正文存进草稿箱——发布永远由人按下按钮。

## 何时触发

- 需要把本地图片上传到知乎图床并拿到外链
- 需要程序化创建/更新回答草稿（`POST /api/v4/questions/{qid}/draft`）
- 需要程序化创建/更新专栏文章草稿（zhuanlan drafts API）
- 需要为批量发稿建立限频、防覆盖、验证闭环等工程护栏

## 快速开始

```python
from zhihu_pipeline import (load_cookies, make_headers, upload_image,
                            preflight_check, rate_limit_guard, push_answer_draft)

cookies = load_cookies()                       # 从浏览器 profile 提取 z_c0/_xsrf
headers = make_headers(cookies, qid="123456")  # 完整 cookie 串 + CSRF 头

url = upload_image("cover.png", headers)       # 四步流上传，含 original_hash 复用
html = f'<figure class="image"><img src="{url}"/></figure><p>正文</p>'

status, code = push_answer_draft(headers, "123456", html)   # 防覆盖+限频+回读验证
print(status)  # DRAFT_SAVED / VERIFY_FAILED
```

## 目录结构

```
zhihu-draft-pipeline/
├── SKILL.md                  # 本文件：Agent 加载入口
├── README.md                 # 人类读者入口（中文，完整踩坑手册）
├── README.en.md              # English overview
├── scripts/
│   └── zhihu_pipeline.py     # 可直接 import 的共享库（认证/上传/草稿/护栏）
├── examples/
│   ├── test_zhihu_pipeline.py    # 三改进的实测脚本（original_hash/防覆盖/限频）
│   └── draft_workflow.md         # 一次完整发稿的操作序列示例
├── references/
│   └── field-notes.md      # 深度参考：端点行为、版本变化、社区方案对比
└── docs/
    └── CHANGELOG.md          # 版本记录
```

## 核心知识（30 秒版）

| 主题 | 要点 |
|------|------|
| 认证 | 浏览器 storage-state.json 提取 `z_c0`+`_xsrf`，**整串 cookie** 必须带上（只带 z_c0 会 500）；无需 x-zse-96 签名 |
| 图片四步流 | POST /images(STS凭证) → OSS PUT → **uploading_status 确认(2026-07起必须)** → 轮询 URL |
| 同 hash 重传 | 服务端不再发 upload_token → GET /images/{id} 取 `original_hash` 直接拼 pic4.zhimg.com URL |
| 回答草稿 | POST /api/v4/questions/{qid}/draft，content 直收 HTML；重复 POST 是覆盖更新 |
| 文章草稿 | POST zhuanlan/api/articles/drafts 建 + PATCH /{id}/draft 更新 |
| 想法 pin | 无公开写 API，只能浏览器真实键盘输入（Draft.js 忽略合成事件） |

## 工程护栏（库内已内置）

1. `preflight_check` — POST 前 GET 草稿判空，非空拒绝静默覆盖
2. `rate_limit_guard` — 写操作间强制最小间隔（默认 60s）
3. verify-after-write — 每次写后回读校验 figures/bold 数量
4. original_hash fast path — 幂等重传 0.5s 返回，失败自动回落轮询

## 边界与免责

- **仅 draft**：不实现 publish/answer 提交，不碰签名逆向，不含账号密码登录
- 凭证来自用户自己的浏览器登录态
- 接口行为以 2026-08 实测为准，知乎可能随时调整
