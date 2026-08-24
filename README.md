# 知乎（Zhihu）图片上传 + 回答/文章草稿 API 完整管线

> 本文档整理自 2026-07 ~ 2026-08 的实战验证管线，可直接用于自动化发布草稿。
> 所有端点均为 Web Cookie 认证，**不需要** `x-zse-96` 签名。

## 免责与使用边界

- 仅操作 **draft 端点**，不调用任何 publish 接口，发布动作永远留给人工授权。
- 登录凭证来自用户自己的浏览器登录态，本项目不含任何账号密码登录实现。
- 知乎随时可能调整接口，本文档反映的是 2026-08 验证时的行为。

## 架构总览

```
浏览器(Camofox/Playwright) storage-state.json
        |  提取 z_c0 + _xsrf (+ 全部 cookies)
        v
Python requests (Cookie 认证, 无签名)
        |
        +-- 图片: POST /images -> OSS PUT -> uploading_status -> 轮询 URL
        +-- 草稿: POST /api/v4/questions/{qid}/draft (HTML)
```

## 认证层

| 凭证 | 说明 | 获取方式 |
|------|------|---------|
| `z_c0` | 登录凭证，httpOnly，约 30 天有效 | 从浏览器 profile 的 `storage-state.json` 提取 |
| `_xsrf` | CSRF token | 同上；写操作放请求头 `x-xsrftoken` |
| 其余全部 cookies | 建议整串带上，只带 z_c0 会 500 | 同上 |

```python
import json, glob, os

def load_zhihu_cookies(pattern="~/.camofox/profiles/*/storage-state.json"):
    for f in glob.glob(os.path.expanduser(pattern)):
        data = json.load(open(f, encoding="utf-8"))
        zh = [c for c in data.get("cookies", []) if "zhihu" in c.get("domain", "")]
        d = {c["name"]: c["value"] for c in zh}
        if "z_c0" in d and "_xsrf" in d:
            return d
    raise RuntimeError("no zhihu login state found")

def make_headers(cookie_dict, qid=None):
    return {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36",
        "Content-Type": "application/json",
        # 必须完整 cookie 字符串，只带 z_c0 会在部分端点 500
        "Cookie": "; ".join(f"{k}={v}" for k, v in cookie_dict.items()),
        "x-requested-with": "fetch",
        "x-xsrftoken": cookie_dict["_xsrf"],
        "Origin": "https://www.zhihu.com",
        "Referer": f"https://www.zhihu.com/question/{qid}" if qid else "https://zhuanlan.zhihu.com/write",
    }
```

## 图片上传四步流（2026-08-24 实测）

⚠️ **关键不变式：无论 POST 返回的 state 是什么值，都必须走完整链路。**

```python
import hashlib, hmac, base64, time
from datetime import datetime

OSS_UPLOAD_HOST = "https://zhihu-pics-upload.zhimg.com"
API_IMAGES = "https://api.zhihu.com/images"

def upload_image(path, headers):
    data = open(path, "rb").read()
    md5 = hashlib.md5(data).hexdigest()

    # Step 1: 申请上传凭证
    r = requests.post(API_IMAGES, headers=headers,
                      json={"image_hash": md5}, timeout=20)
    d = r.json()

    # 分支 A: 已有同 hash 图（服务端不再发 upload_token），按 image_id 复用
    if "upload_file" not in d or "upload_token" not in d:
        image_id = d.get("image_id") or (d.get("upload_file") or {}).get("image_id")
        for _ in range(60):
            time.sleep(1)
            pr = requests.get(f"{API_IMAGES}/{image_id}", headers=headers)
            pd = pr.json()
            if pd.get("status") == "success":
                return pd.get("original_src") or pd.get("src")
        raise RuntimeError("reuse poll timeout")

    uf = d["upload_file"]; image_id = uf["image_id"]
    ut = d["upload_token"]

    # 分支 B: 强制走完整 OSS 上传（即使 state==2 也不要跳过！跳过会卡 init）
    object_key = "v2-" + md5
    oss_url = f"{OSS_UPLOAD_HOST}/{object_key}"
    utc_date = datetime.utcnow().strftime("%a, %d %b %Y %H:%M:%S GMT")
    ua = "aliyun-sdk-js/6.8.0 Firefox 137.0 on OS X 10.15"
    string_to_sign = "\n".join(["PUT", "", "image/png", utc_date,
                     "x-oss-date:" + utc_date,
                     "x-oss-security-token:" + ut["access_token"],
                     "x-oss-user-agent:" + ua,
                     "/zhihu-pics/" + object_key])
    signature = base64.b64encode(hmac.new(ut["access_key"].encode(),
                                     string_to_sign.encode(),
                                     hashlib.sha1).digest()).decode()
    rr = requests.put(oss_url, timeout=60,
        headers={"User-Agent": ua, "Content-Type": "image/png", "x-oss-date": utc_date,
                 "x-oss-user-agent": ua,
                 "x-oss-security-token": ut["access_token"],
                 "Authorization": "OSS " + ut["access_id"] + ":" + signature},
        data=data)
    assert rr.status_code in (200, 201, 204), rr.text[:200]

    # Step 3: 确认收货 —— 2026-07 新增步骤，缺失则 GET 永远 init
    requests.put(f"{API_IMAGES}/{image_id}/uploading_status",
                 headers=headers, json={"upload_result": "success"}, timeout=20)

    # Step 4: 轮询拿正式 URL
    for _ in range(60):
        time.sleep(1)
        pr = requests.get(f"{API_IMAGES}/{image_id}", headers=headers)
        pd = pr.json()
        if pd.get("status") == "success":
            return pd.get("original_src") or pd.get("src")
    raise RuntimeError(f"poll timeout {path}")
```

### 备选简化路径（未长期验证，A/B 后采用）

- **一步式 multipart 直传**：`POST zhuanlan.zhihu.com/api/uploaded_images`（文章）或 `POST www.zhihu.com/api/v4/uploaded_images`（回答），字段 `picture` + `source`，响应直接含 `src`。可砍掉 STS/OSS/确认/轮询。
- **跳过 uploading_status 直接拼 URL**：`https://pic4.zhimg.com/{object_key}`。需自行验证 URL 长期有效性。
- GIF 的 object key 需追加 `.gif` 后缀。

## 回答草稿（问题维度）

```
POST https://www.zhihu.com/api/v4/questions/{question_id}/draft
payload = {"content": "<p>...</p>"}   # 只传 content 字段即可，直收 HTML
```

- ✅ content 直接收 HTML：`<p>`、`<b>`、`<figure class="image"><img src="..."/></figure>` 全部原生渲染
- ✅ 重复 POST 同一 question_id 是覆盖更新，不会新建
- ❌ `/api/v4/questions/{qid}/drafts`（复数）404；PUT/PATCH/DELETE draft 均 405
- ❌ markdown 源码会原样显示不渲染，必须先转 HTML
- ❌ 只带 z_c0 不带完整 cookie 串会 500/422
- 表格转 HTML 时用原生 `<table>`（可加 `data-draft-type="table"` 提升保真度）

## 文章草稿（专栏维度）

```
POST  https://zhuanlan.zhihu.com/api/articles/drafts     # 建 {title, content:"", delta_time:0}
PATCH https://zhuanlan.zhihu.com/api/articles/{draft_id}/draft   # 更新 {title, content}
```

同样不需要签名，社区项目 2026-06 实跑验证仍可用。

## 想法（pin）：无公开写 API

- 列表：`GET /api/v4/content/drafts?action=pin`
- 创建：`POST /api.zhihu.com/content/drafts` 只能建空骨架，content 恒空
- 内容写入唯一可行路径是浏览器真实键盘输入（Draft.js 忽略合成事件）
- 唯一例外：圈子(ring) 有独立 OpenAPI 通道（`pin publish --ring-id`）

## 工程护栏建议

1. **限频**：写操作间隔 ≥60s，每小时 ≤3 次，每天 ≤10 篇量级
2. **防覆盖**：POST 前 GET 现有草稿，非空时要求显式确认才覆盖
3. **重试**：网络类失败指数退避（30s→2min→10min）；轮询超时可补发 `{"upload_result":"timeout"}` 再重传
4. **降级**：批量传图失败时逐张隔离，记录失败清单继续其余
5. **验证闭环**：每次写操作后 GET 回读，校验 figures/bold/table 数量后才算成功
6. **登录态监控**：z_c0 约 30 天过期；可用 CookieCloud 类方案自动同步浏览器 cookie
