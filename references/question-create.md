# 知乎提问 API（2026-10 实测，2026-12 更新）

端点：`POST https://www.zhihu.com/api/v4/questions`，**免 `x-zse-96` 签名**。
但登录态在浏览器/Camofox 里，裸 `requests` 没有 cookie，必须走 Camofox REST 的页内 fetch。

## Payload

```json
{
  "type": 0,
  "title": "问题标题？",
  "topic_url_tokens": ["19551275"],
  "detail": "纯文本描述……",
  "is_anonymous": false
}
```

成功返回 200 + `{"id": <qid>, ...}`。空 payload（title 为空）应返回 422 —— 用作端点存活探测。

## 字段约束

- **标题**：≥ 15 字，以 `？`（中文问号）结尾，否则报「您还没有给问题添加问号」；
  不要在标题里保留内部赛道分类（如 `(AI)`）
- **描述**：去空白后 150-300 字；纯文本；`\n` 在网页端不渲染，必须按**单段**设计；
  折叠预览约前 82 字（前 80 字要能独立成立）
- **话题**：`topic_url_tokens` 填旧版数字 topic id，如 人工智能=19551275、智算中心=28146257、
  AI算力=21762828、数据中心=19573940、gpu=19570894；新话题 token 可从任意同域问题页 HTML
  里抽 `topic/\d+`
- 多话题提交后展示顺序为倒序

## 流程（脚本 `scripts/zhihu_question.py` 已实现）

1. 本地断言（标题字数/问号/无内部标记、描述字数），不通过直接退出，不开 tab
2. 打开 `https://www.zhihu.com/`，页内 `fetch /api/v4/me`：要求 200 + 有 name + 有 `_xsrf`；
   可用 `--expect-account` 断言登录账号
3. dry：页内 POST 空 payload，期望 422（确认免签名且端点存活）
4. 暂存法：`window.__qPayload = {...}`（用 `json.dumps(..., ensure_ascii=True)` 生成，
   长中文不要内插进 fetch 字符串），校验标题与描述长度后再 fetch
5. 实建**只调一次**；响应落 `03-evidence/creation-response.json`；拿不到 id 时先人工核查
   （搜索标题/我的提问）再决定是否重试，禁止盲目再 POST
6. 回读：**开独立新 tab** 打开 `https://www.zhihu.com/question/{qid}`，等 12-14 秒；
   新版问题页没有 `h1.QuestionHeader-title`，用 `document.querySelectorAll('h1')` 精确比对
   标题（不回退到「正文里出现标题」），`document.documentElement.innerHTML` 找描述特征词，
   `[class*=TopicTag]` 找话题并与 `--expect-topic` 逐项核对

脚本默认只做预检（第 1-3 步），**不会创建问题**；真正创建必须同时给 `--create` 和
`--expect-account "账号名"`，否则在联网前退出。提问是公开写操作，必须人工授权后再执行。

## Camofox REST 注意

- 默认 `http://localhost:9377`；`POST /tabs {userId, sessionKey, url}` 返回 `tabId`
- `POST /tabs/{id}/evaluate {userId, expression}`；**请求必须用 `json=` 传参**，
  用 `data=` 会没有 tabId 后续报 "Tab not found"
- 回读用独立 tab（同 tab 重导航会读到旧页面）；结束 `DELETE /tabs/{id}?userId=...`

## 不可做 / 不可靠

- `GET /api/v4/questions/{qid}` 对裸请求 403（需要 `x-zse-96` 签名）
- 改描述：PUT 需要 `{"question":{...}}` 包裹 + 未知 reason 字段；PATCH 405；网页端修改面板提交无响应
  → **描述一次写对**
- `/question/create` 页面 2026-11 起 404，不要依赖
- 提问是公开写操作：必须人工授权后再执行
