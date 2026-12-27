# zhihu-draft-pipeline

Zhihu image upload + answer / article / pin (idea) draft pipeline, verified in production use from 2026-07 to 2026-12.

Cookie-based Web API only — **no** `x-zse-96` signature required. Draft endpoints only; this project intentionally does **not** implement any publish action (publishing stays a human decision).

## What's covered

- **Auth**: extracting `z_c0` + `_xsrf` (+ full cookie string) from a browser profile `storage-state.json`; picks the newest profile by mtime
- **Image upload 4-step flow**: request STS token -> direct PUT to Aliyun OSS bucket (Content-Type sniffed from magic bytes; GIF gets a `.gif` object key) -> `uploading_status` confirmation (mandatory since 2026-07) -> poll for final URL
- **Known pitfall**: re-uploading an identical image hash no longer returns an `upload_token`; the library resolves via `image_id` / `original_hash` and probes the assembled URL before trusting it
- **Answer drafts**: `POST` or `PUT /api/v4/questions/{qid}/draft` with raw HTML; overwrite guard; read-back verification by v2-hash (local md5) + tag-stripped anchor; `clear_answer_draft` to repair duplicated-image retries
- **Image markers**: `<!--ZH_IMAGE:file.png-->` on its own line; unresolved markers or unplaced images raise instead of dumping figures at the tail
- **Article drafts**: `POST /api/articles/drafts` + `PATCH .../draft`
- **Pin (idea) drafts**: `POST api.zhihu.com/content/drafts` with `{"action":"pin","data":{...}}` — create/update (update = full payload replacement), list, single read-back (`?action=pin` is required), soft delete; pin has a daily write budget (2/day) and **cannot be published via API** (risk-controlled)
- **Question creation**: `POST /api/v4/questions` (no signature, but must run inside Camofox page fetch for the login state); `scripts/zhihu_question.py` handles dry-422 probe, payload staging, single create and fresh-tab read-back
- **Operational guardrails**: persistent rate limiter, overwrite protection, verify-after-write loop, `publish` URL hard block
- **Tests**: offline unit suite (`python3 -m unittest discover -s tests`) with mocked HTTP

## Not included

- No account/password login automation (use your own logged-in browser state)
- No publish/answer-submission endpoints
- No `x-zse-96` signature implementation (read-API only concern; see notes in README)

## Status

Endpoints verified as of 2026-12. Zhihu may change behavior at any time — treat this as field notes, not a stable contract.

## License

MIT
