# zhihu-draft-pipeline

Zhihu image upload + answer/article draft pipeline, verified in production use from 2026-07 to 2026-08.

Cookie-based Web API only — **no** `x-zse-96` signature required. Draft endpoints only; this project intentionally does **not** implement any publish action (publishing stays a human decision).

## What's covered

- **Auth**: extracting `z_c0` + `_xsrf` (+ full cookie string) from a browser profile `storage-state.json`
- **Image upload 4-step flow**: request STS token -> direct PUT to Aliyun OSS bucket -> `uploading_status` confirmation (mandatory since 2026-07) -> poll for final URL
- **Known pitfall**: re-uploading an identical image hash no longer returns an `upload_token`; the doc includes the reuse-by-`image_id` branch
- **Answer drafts**: `POST /api/v4/questions/{qid}/draft` with raw HTML content
- **Article drafts**: `POST /api/articles/drafts` + `PATCH .../draft`
- **Pins (ideas)**: documented as having **no public write API** (browser-only), including why Draft.js ignores synthetic events
- **Operational guardrails**: rate limits, overwrite protection, retry/backoff, verify-after-write loop

## Not included

- No account/password login automation (use your own logged-in browser state)
- No publish/answer-submission endpoints
- No `x-zse-96` signature implementation (read-API only concern; see notes in README)

## Status

Endpoints verified as of 2026-08. Zhihu may change behavior at any time — treat this as field notes, not a stable contract.

## License

MIT
