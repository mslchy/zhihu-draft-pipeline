# Changelog

All notable changes to this pipeline are documented here.
Format loosely follows Keep a Changelog; dates in Asia/Shanghai.

## [v2.0] - 2026-08-25

Shared library extracted from one-off scripts, with three improvements
sourced from the 2026-08 GitHub ecosystem research (yesheng-oss /
WloBy-Labs / liyupi projects).

### Added
- `scripts/zhihu_pipeline.py` — importable shared library:
  auth loading, image upload, answer draft push, guardrails
- **original_hash reuse branch (A)**: identical-hash re-uploads resolve the
  CDN URL via `GET /images/{image_id}` -> `original_hash` ->
  `pic4.zhimg.com/{original_hash}` in ~0.5s instead of blind polling (~14s).
  Falls back to status polling automatically if the field is absent.
- **preflight overwrite guard (B)**: `preflight_check()` GETs the existing
  draft before any POST and refuses silent overwrite unless
  `allow_overwrite=True` is passed explicitly
- **rate limiter (C)**: `rate_limit_guard()` enforces a minimum interval
  between write POSTs (default 60s)
- verify-after-write loop inside `push_answer_draft()`: GET-back and check
  figures/imgs/bold counts before reporting DRAFT_SAVED
- `examples/test_zhihu_pipeline.py` — acceptance test for A/B/C, run against
  a live account with draft-only operations

### Verified
- All three improvements tested live 2026-08-25 (ALL_TESTS_PASSED):
  - reuse fast path returned pic4 URL in 0.5s; idempotent second call OK
  - non-empty draft (3884 chars) correctly blocked without allow_overwrite
  - rate guard enforced the configured sleep interval

### Notes
- Discovered during testing: `original_hash` assembles a `pic4.zhimg.com`
  URL while status polling may return `pic1.zhimg.com` — both are valid CDN
  forms of the same object.

## [v1.0] - 2026-07 ~ 2026-08

Initial production pipeline (one-off scripts), battle-tested across two
long-form Zhihu answers with 4+ images each.

### Key discoveries (documented in README)
- `PUT /images/{id}/uploading_status` confirmation became mandatory ~2026-07;
  skipping it leaves images stuck at `status:"init"` forever
- Full cookie string required — `z_c0` alone triggers 500 on draft endpoints
- Never skip the OSS PUT based on the `state` field value; state=2 with a
  skipped PUT also strands the image at init
- Same-hash re-upload no longer returns an upload_token (KeyError trap),
  which motivated improvement A above
- Answer draft endpoint accepts raw HTML (`<p>`, `<b>`,
  `<figure class="image">`); markdown source is rendered literally
- Pins (ideas) have no public write API; Draft.js editors ignore synthetic
  input events — browser-only path
