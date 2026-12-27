# Zhihu（知乎）Draft Pipeline — 图片上传 + 草稿自动化完整方案

> 2026-07 ~ 2026-12 生产环境实战验证。Cookie 认证，**无需** `x-zse-96` 签名。
> 仅操作 draft 端点——发布动作永远留给人工。

**Agent 用户**：本仓库遵循 [Agent Skills](https://agentskills.io) 开放标准，入口见 [`SKILL.md`](./SKILL.md)，可直接对 Agent 说「安装这个 skill：https://github.com/mslclaw/zhihu-draft-pipeline」。
**人类用户**：从 [README.md](./README.md) 开始，它是完整的踩坑手册。

## 目录

| 路径 | 说明 |
|------|------|
| [`SKILL.md`](./SKILL.md) | Agent Skills 标准入口：触发条件 + 快速开始 + 核心知识速查 |
| [`README.md`](./README.md) | 完整原理与踩坑手册（中文） |
| [`README.en.md`](./README.en.md) | English overview |
| [`scripts/zhihu_pipeline.py`](./scripts/zhihu_pipeline.py) | 共享库：认证 / 四步流上传 / 标记替换 / 回答草稿 / 想法草稿 / 提问辅助 / 护栏 |
| [`scripts/zhihu_draft_cli.py`](./scripts/zhihu_draft_cli.py) | 命令行：`answer` / `pin` / `clear-answer`，默认 dry-run，`--write-draft` 才落草稿 |
| [`scripts/zhihu_question.py`](./scripts/zhihu_question.py) | 创建知乎提问（默认只预检；`--create --expect-account` 才创建，Camofox 页内 fetch + 独立 tab 回读） |
| [`tests/test_zhihu_pipeline.py`](./tests/test_zhihu_pipeline.py) | 离线单测 48 条（mock HTTP）：上传 / 回答 / 想法 / 查重与快照 / 限频并发 / 风控暂停 / 标记契约 |
| [`examples/draft_workflow.md`](./examples/draft_workflow.md) | 一次完整发稿的操作序列 + 真实耗时 + 故障手册 |
| [`references/field-notes.md`](./references/field-notes.md) | 深度参考：端点矩阵、行为怪癖、社区限频建议、刻意不做清单 |
| [`references/pin-drafts.md`](./references/pin-drafts.md) | 想法草稿协议、payload 样例、全量更新规则、预算与风控 |
| [`references/question-create.md`](./references/question-create.md) | 提问 API 协议、字段约束、Camofox 注意事项 |
| [`docs/CHANGELOG.md`](./docs/CHANGELOG.md) | 版本记录 |

## 安装方式

**Agent 安装**（Claude Code / Codex / OpenClaw 等）：

```
安装这个 skill：https://github.com/mslclaw/zhihu-draft-pipeline
```

**手动使用**：clone 后把 `scripts/zhihu_pipeline.py` 放进你的项目直接 import；或把整个目录放进工具的 skills 路径（如 `~/.claude/skills/`、`~/.openclaw/skills/`）。

## v3.0 更新（2026-12-27）

- **想法（pin）草稿可写**：`POST api.zhihu.com/content/drafts`（`action=pin`）新建/更新/删除/回读
- **回答草稿回读升级**：v2-hash 图数比对（不按 URL）、去标签锚点、`clear_answer_draft` 擦除修复、旧稿关键词残留断言
- **图片标记契约**：`<!--ZH_IMAGE:文件名-->` 独立成行，未匹配/未落位报错
- **上传细节**：按魔数定 Content-Type、GIF 加 `.gif`、复用 hash URL 探活、超时补发 `upload_result:"timeout"`
- **护栏**：限频状态文件、pin 每日预算 2 条、`publish` URL 硬阻断
- **新增脚本**：`zhihu_draft_cli.py`（dry-run 默认）、`zhihu_question.py`（提问创建）、`tests/` 离线单测

详见 [`docs/CHANGELOG.md`](./docs/CHANGELOG.md)。

## v3.0.1 修复（2026-12-27，独立评审后）

- **防丢稿**：想法覆盖前读旧稿 + 快照；精确标题/正文签名查重，歧义即停；更新未指定话题/配图默认保留，清空需显式 flag
- **防假成功**：回读校验正文长度 + 首中尾锚点 + figure 数 + 图片 hash + 话题 + 标题 + content_id；写后回读失败保留稿件 ID
- **清稿安全**：默认删图留正文，回读 403/超时不得报 CLEARED
- **护栏统一**：文件锁原子占名额（并发抢最后额度只放行一个）、损坏状态停写、pin 403/429/10002 写暂停标记、预算耗尽指定 ID 改稿也停
- **公开写隔离**：提问默认只预检，必须 `--create --expect-account`

详见 [`docs/CHANGELOG.md`](./docs/CHANGELOG.md)。

## 边界

不含 publish 动作、不含账号密码登录、不含签名逆向。凭证来自你自己的浏览器登录态。

## License

MIT
