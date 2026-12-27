# Changelog

All notable changes to this pipeline are documented here.
Format loosely follows Keep a Changelog; dates in Asia/Shanghai.

## [v3.0.1] - 2026-12-27

Safety fixes from an independent review of v3.0. Draft-only boundary unchanged.

### Fixed / Added

- **Pin overwrite safety**: read existing detail before updating; snapshot before overwrite
  (`push_pin_draft(snapshot_path=...)`, CLI defaults to `<report>.snapshot.json`);
  exact-title dedupe (no whole-JSON substring matching), punctuation-insensitive body
  signature fallback, stop on ambiguous matches; `topics=None`/`images=None` preserve the
  existing draft's topics/images on update (`[]` explicitly clears them).
- **Verification no longer head-only**: answer and pin read-back check body length,
  head/mid/tail anchors, figure count, image v2-hashes, topics set, title and content_id.
  Direct-URL images already inside the HTML are hashed and verified too. 4 images with
  8 lazy `<img>` tags pass.
- **Write-then-unverified keeps the id**: read-back failure/timeout raises
  `DraftVerifyError` with `qid`/`content_id` and `draft_written=true` in stats.
- **Clear draft**: `clear_answer_draft(keep_text=True)` removes figures and keeps text
  (`keep_text=False` wipes); optional snapshot; read-back HTTP 403/timeout never returns
  `CLEARED`.
- **Guards unified**: `fcntl` lock around state read-modify-write; atomic
  `reserve_write_slot` counts every write attempt (create/update/delete/failed) and
  blocks the second concurrent process taking the last daily slot; corrupt state file
  stops writes; pause marker persisted on pin 403/429/code 10002 and checked before any
  network call; exhausted budget stops even explicit-ID updates.
- **Public write isolated**: `zhihu_question.py` is preflight-only by default; creating a
  question requires both `--create` and `--expect-account`; read-back checks exact title
  and topics.
- **CLI**: image upload isolates per-file failures and aborts before writing with the full
  failure list; marker preflight runs in dry-run too; new `clear-answer` subcommand;
  `--snapshot`, `--clear-topics`, `--clear-images`, `--forbid-keyword`, `--expect-figures`.
- **Tests**: 20 → 48 offline tests, including regressions for tail truncation, extra
  figures, topic only in body, clear 403, concurrent budget, substring mis-overwrite.

## [v3.0] - 2026-12-27

Big update reflecting production experience from 2026-09 through 2026-12.
Pin (想法) drafts are now writable via API; answer read-back verification is
hash-based; wrong/incomplete writes are repaired instead of silently accepted.

### Added
- **Pin draft API support** in `scripts/zhihu_pipeline.py`:
  `push_pin_draft` (create/update), `get_pin_draft` (single read-back,
  `?action=pin` required), `list_pin_drafts`, `delete_pin_draft`
  (soft delete via POST payload; `DELETE` is 405).
  Documents that updates are full-payload replacement, inline images in the
  body are stripped (`media.medias[]` only), pin publishing is risk-controlled
  (10000/2000), and pin endpoint budget is <= 2 drafts/day.
- `scripts/zhihu_draft_cli.py`: `answer` / `pin` CLI, dry-run by default,
  requires `--write-draft` to touch the account; writes a report on both
  success and failure.
- `scripts/zhihu_question.py`: question creation via Camofox page fetch
  (local assertions -> identity pre-check -> dry 422 probe -> staged payload ->
  single create -> fresh-tab read-back).
- `replace_image_markers`: `<!--ZH_IMAGE:file.png-->` contract.
- `clear_answer_draft`: wipe an answer draft (`PUT {"content":""}`) and verify
  `figures == 0`, for repairing duplicated images after a timed-out retry.
- `tests/test_zhihu_pipeline.py`: 20 offline unit tests (mocked HTTP).
- `references/pin-drafts.md`, `references/question-create.md`.

### Changed
- `upload_image` returns a metadata dict (url/md5/width/height/reused) and:
  sends the true Content-Type (magic bytes first), keeps a `.gif` object key,
  probes hash-assembled URLs before trusting them, sends `upload_result:
  "timeout"` when polling expires, and uses a persistent state file for the
  rate limiter (`wait_for_write_slot` / `mark_write`).
- `push_answer_draft` verifies images by v2-hash (= local md5) instead of full
  URLs, compares a tag-stripped whitespace-free anchor, supports
  `forbid_keywords`, raises `DraftVerifyError` with stats, and defaults to
  `POST` (method configurable; never auto-fallthrough).
- `load_cookies` picks the newest profile by mtime and accepts `cookie_file`.
- README / SKILL.md / field-notes rewritten for 2026-12 behavior.
- Removed stray committed `scripts/__pycache__/` and added `.gitignore`.
- Fixed dangling `examples/test_zhihu_pipeline.py` reference (tests now live
  in `tests/`).

### Verified
- Offline unit tests pass (20 tests).
- CLI dry-run verified for both `answer` and `pin`.
- (Endpoint behavior documented from production runs 2026-09 ~ 2026-12;
  no live write was executed for this release.)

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
