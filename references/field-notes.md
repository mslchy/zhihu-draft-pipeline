# Field Notes: Zhihu API Behavior (as of 2026-12)

Deep reference compiled from production use (2026-07 ~ 2026-12) + GitHub
ecosystem research (yesheng-oss/Article-published, liyupi/zhihu-markdown-image-uploader,
WloBy-Labs/ZhihuMCP, easychen/CookieCloud, RSSHub issues).

## Endpoint matrix

| Operation | Endpoint | Auth | Signature | Status (2026-12) |
|---|---|---|---|---|
| Image upload token | `POST api.zhihu.com/images` `{image_hash}` | full cookie | none | works |
| OSS PUT | `zhihu-pics-upload.zhimg.com/v2-{md5}[.gif]` | STS token | OSS V1 HMAC-SHA1 | works |
| Upload confirm | `PUT api.zhihu.com/images/{id}/uploading_status` | full cookie | none | **mandatory since ~2026-07** |
| Image status poll | `GET api.zhihu.com/images/{id}` | full cookie | none | works |
| Answer draft write | `POST`/`PUT www.zhihu.com/api/v4/questions/{qid}/draft` | full cookie + xsrf header | none | works; repeat write overwrites |
| Article draft create | `POST zhuanlan.zhihu.com/api/articles/drafts` | full cookie | none | works |
| Article draft update | `PATCH zhuanlan.zhihu.com/api/articles/{id}/draft` | full cookie | none | works |
| Article draft read | `GET zhuanlan.zhihu.com/api/articles/{id}/draft` | full cookie | none | works (list GET unreliable) |
| Pin draft list | `GET www.zhihu.com/api/v4/content/drafts?action=pin` | full cookie | none | works |
| Pin draft write | `POST api.zhihu.com/content/drafts` `{action:"pin", data:{...}}` | full cookie | none | works since 2026-09; rate-limited (see below) |
| Pin draft read-back | `GET api.zhihu.com/content/drafts/{id}?action=pin` | full cookie | none | works; **query param required** |
| Pin draft delete | `POST api.zhihu.com/content/drafts` `{action:"pin", data:{draft:{id}, disabled:1, deleted:1}}` | full cookie | none | soft delete; `DELETE` is 405 |
| Pin publish | `POST www.zhihu.com/api/v4/content/publish` | full cookie | none | **risk-controlled: 10000 / 2000** |
| Question create | `POST www.zhihu.com/api/v4/questions` | cookie via Camofox page fetch | none | works (2026-10) |
| Question read (private) | `GET www.zhihu.com/api/v4/questions/{qid}` | full cookie | **x-zse-96 required** | 403 to plain requests |
| One-step image upload (alt) | `POST zhuanlan.zhihu.com/api/uploaded_images` multipart `picture`+`source` | full cookie | none | works per liyupi 2026-01; long-term URL stability unverified |

## Behavioral quirks worth remembering

1. **state field lies by omission.** After the first successful upload of a
   hash, re-POSTing `/images` returns no `upload_token`. Resolve via
   `original_hash` (probe the URL once) or by polling the image id.
2. **Skipping steps strands images.** Two failure modes leave an image at
   `status:"init"` forever:
   - skipping the `uploading_status` PUT after OSS success
   - skipping the OSS PUT because `state==2` was misread as "already there"
   Both are fixed by the invariant: **whenever a token is issued, run the chain**.
3. **Content-Type must match the file.** The OSS signature includes
   Content-Type; sniff PNG/JPEG/GIF/WEBP from magic bytes. GIF object keys
   need a `.gif` suffix.
4. **Poll timeout handling.** After `upload_result:"timeout"` the record can be
   reused for a new upload. Without it the image id stays stuck.
5. **CDN subdomains vary.** The same object may surface as `pic1`/`pic4`/
   `picx.zhimg.com`, with `/50/` and `_b.jpg` variants in read-back HTML.
   Always compare by `v2-([0-9a-f]{32})` = local md5, never full URL.
6. **ztext lazy-load doubles `<img>`.** Server-rendered content has a
   `<noscript>` real image plus a placeholder `<img>`. Count `<figure`
   elements or unique v2 hashes, not `<img` tags.
7. **HTML only, never markdown.** `<p>`, `<b>`, `<h2>`, `<figure class="image">`,
   `<table data-draft-type="table">` all render natively.
8. **Answer draft write is idempotent per question.** Re-POSTing replaces the
   draft. A question without a draft returns `200 {}` to GET.
9. **Answer draft method is per-account.** POST and PUT both exist; configure
   one. Do not auto-switch after an error: a timeout may mean the write
   succeeded, and switching methods duplicates figures.
10. **Retry tip: read back before rewriting.** After a timeout, GET the draft;
    if the previous write already landed, stop. If figures doubled, wipe with
    `PUT {"content":""}` first.
11. **Pin updates are full replacements.** Sending `draft.id` replaces the
    whole content block: always include hybrid + title + topic + media. Partial
    payloads (`content:[{type:'text'}]`, title only) wipe the body.
12. **Pin body has no inline images.** `<figure>`/`<img>` are stripped;
    images belong in `data.media.medias[]` and appear in the attachment area.
13. **Pin read-back must carry `?action=pin`.** Without it: 参数解析错误.
14. **Pin publish is locked.** Code 10000 from raw requests; 10000/2000 from
    browser page fetch. Write the complete draft and publish by hand.
15. **Pin endpoint has a request budget.** Production observation: 8-9 pin
    write requests in one day triggered 403/10002; cooldown is hours. One new
    pin = 1 write + 1 read = 2 requests. Safe ceiling <= 2 pins/day per
    endpoint. Do not probe with numbering tricks.
16. **Question create is unsigned but login lives in the browser.** It works
    from Camofox page fetch, not from plain requests. Empty payload should
    return 422 as a liveness probe. `GET /api/v4/questions/{qid}` with plain
    requests is 403 (x-zse-96). Description line breaks do not render in the web
    UI and there is no reliable description-edit path — write it right once.
17. **Cookie lifetime ≈ 30 days.** Community-standard refresh path:
    CookieCloud self-hosted sync. Multiple browser profiles: pick newest mtime.
18. **Read APIs are a different world.** `www.zhihu.com/api/v4/*` read endpoints
    require `x-zse-96` (fast-moving, 44->68 chars, v2->v3). Write/draft
    endpoints do not check it. Do not couple the two.

## Rate/behavior guidance from community projects

| Project | Guidance |
|---|---|
| WloBy-Labs/ZhihuMCP | 60s between writes, max 3/hour; refuse overwrite of non-empty drafts |
| Douyh123/zhihu-mcp | <= 5-10 articles/day |
| liuboacean | exponential backoff 30s->10min, rebuild session on crash |

## What we deliberately do NOT implement

- publish / answer-submission calls (human-in-the-loop by design)
- account-password login automation (bring your own browser session)
- x-zse-96 signing for read APIs (maintenance burden, not needed for drafts)
