# Pin（想法）草稿协议（2026-09 破解，2026-10 ~ 12 验证）

版本基线：2026-12-27。旧版「pin 无公开写 API，只能浏览器真实键盘输入」的结论已作废。

## 端点

| 操作 | 请求 | 说明 |
|---|---|---|
| 新建/更新 | `POST https://api.zhihu.com/content/drafts` | body 顶层 `{"action":"pin","data":{...}}` |
| 列表 | `GET https://www.zhihu.com/api/v4/content/drafts?action=pin` | 返回 `data: []`；按标题查重用 |
| 单篇回读 | `GET https://api.zhihu.com/content/drafts/{id}?action=pin` | **`?action=pin` 不可省**，否则「参数解析错误」 |
| 软删除 | `POST https://api.zhihu.com/content/drafts` | `{"action":"pin","data":{"draft":{"id":<id>},"disabled":1,"deleted":1}}`；`DELETE` 方法 405 |
| 发布 | `POST https://www.zhihu.com/api/v4/content/publish` | **风控锁死**（10000 / 2000），不要尝试通过本库发布 |

认证与回答草稿相同：完整 cookie 串 + `x-requested-with` + `x-xsrftoken`，无需签名。

## 新建 payload 样例

```json
{
  "action": "pin",
  "data": {
    "publish": {"traceId": ""},
    "view_permission": "all",
    "publisher": "pc",
    "hybrid": {"html": "<p>正文 HTML</p>", "textLength": 4},
    "draft": {"disabled": 1},
    "title": {"title": "草稿标题"},
    "topic": {"topics": [{"topic_id": "", "topic_name": "#人工智能#"}]},
    "media": {"medias": [
      {"image": {"url": "https://picx.zhimg.com/v2-...", "originalUrl": "https://picx.zhimg.com/v2-...", "width": 1080, "height": 1440}}
    ]}
  }
}
```

响应含 `data.contentId`。

## 更新 payload

```json
{"action":"pin","data":{
  "publish":{"traceId":""},"view_permission":"all","publisher":"pc",
  "hybrid":{"html":"...","textLength":...},
  "draft":{"disabled":1,"id":"<contentId>"},
  "title":{"title":"..."},
  "topic":{"topics":[...]},
  "media":{"medias":[...]}
}}
```

**更新是全量替换**。带 `draft.id` 时，`hybrid` / `title` / `topic` / `media` / `draft` 必须一次带全。
已验证的坑：只发 `title` 或 `content:[{type:"text"}]` 会把正文擦空；改写时必须用 `hybrid.html`。

## 约束

- **标题**：`data.title.title`；草稿箱支持标题字段，有助于按标题定位与查重；同批多条必须逐条不同标题
- **正文**：只接受 HTML 字符串；**不支持内联图**，`<figure>`/`<img>` 会被剥掉，图片只走 `media.medias[]` 附件区
- **话题**：`topic_name` 需要带 `#...#`（脚本自动包）；`topic_id` 可留空
- **发布**：API 不可发布。正确姿势 = 写完整草稿 → 人在 App 里手动发布
- **预算**：想法端点按请求频次风控。生产观察：单日 8-9 次写入即 `403/10002`，冷却小时级；
  一条新想法 = 1 次写 + 1 次读 = 2 次请求，因此单日最多安全 2 条。
  库内 `max_pins_per_day=2` 默认强制，状态文件跨进程计数（含更新/删除/失败尝试）；
  预算耗尽时指定 ID 改稿也会在联网前停止。收到 403/429/code 10002 会写入暂停标记（默认 6h），
  后续运行直接拒绝；人工确认后调 `clear_write_pause()`
- **查重与覆盖**：标题精确匹配优先，其次按去标点正文签名；命中多篇或歧义直接停止并报错，
  不再用整段 JSON 子串匹配。覆盖前强制读旧稿；`--snapshot` / `<report>.snapshot.json` 落快照；
  更新时未指定话题/配图默认保留旧稿字段，清空需显式 `--clear-topics` / `--clear-images`
- **删除**：软删除，删除后列表仍回空壳记录；不要用删除来试探风控

## 库内接口

```python
from zhihu_pipeline import (push_pin_draft, get_pin_draft,
                            list_pin_drafts, delete_pin_draft)

rep = push_pin_draft(headers, "标题", html, topics=["人工智能"],
                     images=uploaded, allow_overwrite=True,
                     snapshot_path="old-pin.json")
# topics/images 传 None = 更新时保留旧稿原值；传 [] = 显式清空
# rep: {status:"DRAFT_SAVED", content_id, title_ok, anchors_ok, length_ok,
#       images_ok, topics_ok, dedupe_match, snapshot_saved,
#       stripped_inline_figures, publish_called:false}
# 失败抛 DraftVerifyError，stats 带 content_id / draft_written

detail = get_pin_draft(headers, rep["content_id"])
delete_pin_draft(headers, rep["content_id"], state_file=state_file)
```
