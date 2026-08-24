# Field Notes: Zhihu API Behavior (as of 2026-08)

Deep reference compiled from production use + GitHub ecosystem research
(yesheng-oss/Article-published, liyupi/zhihu-markdown-image-uploader,
WloBy-Labs/ZhihuMCP, easychen/CookieCloud, RSSHub issues).

## Endpoint matrix

| Operation | Endpoint | Auth | Signature | Status (2026-08) |
|---|---|---|---|---|
| Image upload token | `POST api.zhihu.com/images` `{image_hash}` | full cookie | none | works |
| OSS PUT | `zhihu-pics-upload.zhimg.com/v2-{md5}` | STS token | OSS V1 HMAC-SHA1 | works |
| Upload confirm | `PUT api.zhihu.com/images/{id}/uploading_status` | full cookie | none | **mandatory since ~2026-07** |
| Image status poll | `GET api.zhihu.com/images/{id}` | full cookie | none | works |
| Answer draft | `POST www.zhihu.com/api/v4/questions/{qid}/draft` | full cookie + xsrf header | none | works; repeat POST overwrites |
| Article draft create | `POST zhuanlan.zhihu.com/api/articles/drafts` | full cookie | none | works (2026-06 community-verified) |
| Article draft update | `PATCH zhuanlan.zhihu.com/api/articles/{id}/draft` | full cookie | none | works |
| Pin list drafts | `GET /api/v4/content/drafts?action=pin` | full cookie | none | works (read-only) |
| Pin write | — | — | — | **no public API** |
| One-step image upload (alt) | `POST zhuanlan.zhihu.com/api/uploaded_images` multipart `picture`+`source` | full cookie | none | works per liyupi 2026-01; long-term URL stability unverified |

## Behavioral quirks worth remembering

1. **state field lies by omission.** After the first successful upload of a
   hash, re-POSTing `/images` returns no `upload_token`. If your code assumes
   `d["upload_token"]` always exists it will KeyError. Resolve via
   `original_hash` instead.
2. **Skipping steps strands images.** Two distinct failure modes leave an
   image at `status:"init"` forever:
   - skipping the `uploading_status` PUT after OSS success
   - skipping the OSS PUT because `state==2` was misread as "already there"
   Both are fixed by the invariant: **always run the full chain**.
3. **CDN subdomains vary.** The same object may surface as `pic1`/`pic4`/
   `picx.zhimg.com` depending on which path surfaced it. All are valid.
4. **HTML only, never markdown.** Draft content fields render HTML
   (`<p>`, `<b>`, `<figure class="image">`, `<table data-draft-type="table">`);
   markdown source text is displayed literally.
5. **Draft POST is idempotent per question.** Re-POSTing to the same question
   replaces the draft rather than creating a second one.
6. **Cookie lifetime ≈ 30 days.** Community-standard refresh path:
   CookieCloud self-hosted sync (browser extension -> encrypted payload ->
   `decrypt.py`).
7. **Read APIs are a different world.** `www.zhihu.com/api/v4/*` read endpoints
   require `x-zse-96` (algorithm publicly reverse-engineered but fast-moving:
   44->68 char outputs, v2->v3, JS-side automation detection). Write/draft
   endpoints currently do not check it. Do not couple the two.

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
