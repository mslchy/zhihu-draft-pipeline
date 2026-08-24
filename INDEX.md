# Zhihu（知乎）Draft Pipeline — 图片上传 + 草稿自动化完整方案

> 2026-07 ~ 2026-08 生产环境实战验证。Cookie 认证，**无需** `x-zse-96` 签名。
> 仅操作 draft 端点——发布动作永远留给人工。

**Agent 用户**：本仓库遵循 [Agent Skills](https://agentskills.io) 开放标准，入口见 [`SKILL.md`](./SKILL.md)，可直接对 Agent 说「安装这个 skill：https://github.com/mslclaw/zhihu-draft-pipeline」。
**人类用户**：从 [README.md](./README.md) 开始，它是完整的踩坑手册。

## 目录

| 路径 | 说明 |
|------|------|
| [`SKILL.md`](./SKILL.md) | Agent Skills 标准入口：触发条件 + 快速开始 + 核心知识速查 |
| [`README.md`](./README.md) | 完整原理与踩坑手册（中文） |
| [`README.en.md`](./README.en.md) | English overview |
| [`scripts/zhihu_pipeline.py`](./scripts/zhihu_pipeline.py) | 可 import 的共享库：认证 / 四步流上传 / original_hash 复用 / 防覆盖 / 限频 / 回读验证 |
| [`examples/test_zhihu_pipeline.py`](./examples/test_zhihu_pipeline.py) | 三改进的验收测试（实测 ALL_TESTS_PASSED） |
| [`examples/draft_workflow.md`](./examples/draft_workflow.md) | 一次完整发稿的操作序列 + 真实耗时 + 故障手册 |
| [`references/field-notes.md`](./references/field-notes.md) | 深度参考：端点矩阵、行为怪癖、社区限频建议、刻意不做清单 |
| [`docs/CHANGELOG.md`](./docs/CHANGELOG.md) | 版本记录 |

## 安装方式

**Agent 安装**（Claude Code / Codex / OpenClaw 等）：

```
安装这个 skill：https://github.com/mslclaw/zhihu-draft-pipeline
```

**手动使用**：clone 后把 `scripts/zhihu_pipeline.py` 放进你的项目直接 import；或把整个目录放进工具的 skills 路径（如 `~/.claude/skills/`、`~/.openclaw/skills/`）。

## v2.0 更新（2026-08-25）

从一次性脚本重构为共享库，融入 GitHub 生态调研的三项改进：

- **A · original_hash 复用**：同图重传 0.5s 返回（原盲等 ~14s），失败自动回落轮询
- **B · 防覆盖护栏**：POST 前回读草稿判空，非空拒绝静默覆盖
- **C · 限频器**：写操作间强制最小间隔

详见 [`docs/CHANGELOG.md`](./docs/CHANGELOG.md)。

## 边界

不含 publish 动作、不含账号密码登录、不含签名逆向。凭证来自你自己的浏览器登录态。

## License

MIT
