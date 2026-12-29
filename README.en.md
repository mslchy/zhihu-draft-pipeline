<div align="center">

<img src="./assets/banner.svg" alt="zhihu-draft-pipeline banner" width="100%" />

# zhihu-draft-pipeline

**Zhihu image upload + answer / article / pin draft automation pipeline**

Cookie auth · No `x-zse-96` signature · Verified read-back · Draft-only, publishing always stays manual

[![GitHub](https://img.shields.io/badge/GitHub-mslchy-181717?style=flat-square&logo=github)](https://github.com/mslchy)
[![License](https://img.shields.io/badge/license-MIT-2ea44f?style=flat-square)](./LICENSE)
[![Python](https://img.shields.io/badge/python-3.9%2B-3776ab?style=flat-square&logo=python&logoColor=white)](#quick-start)
[![Tests](https://img.shields.io/badge/tests-48%20passed-2ea44f?style=flat-square)](#tests)
[![Release](https://img.shields.io/badge/release-v3.0.1-2ea44f?style=flat-square)](./docs/CHANGELOG.md)
[![Draft only](https://img.shields.io/badge/publish-never%20automated-e5534b?style=flat-square)](#boundaries)

[简体中文](./README.md) · **English**

</div>

---

A battle-tested Zhihu draft pipeline built from production use between July and December 2026. It reuses your own browser login state, turns the "upload images → write draft → read back and verify" loop into a reusable Python library and CLI, and **never calls any publish endpoint**.

> [!WARNING]
> **Draft-only by design.** No publish implementation exists in this repository; every request URL goes through `assert_draft_only`. Publishing always stays a human action in the Zhihu app or website.

## Highlights

- **Image upload 4-step flow** — request upload token → direct OSS PUT (Content-Type sniffed from magic bytes, GIF gets `.gif`) → `uploading_status` confirmation → poll URL. Reuse via `image_id` / `original_hash` probes the URL before trusting it; timeout sends an explicit `timeout` confirmation.
- **Answer drafts** — `POST`/`PUT /api/v4/questions/{qid}/draft` with raw HTML, overwrite guard, `<!--ZH_IMAGE:file.png-->` marker contract on its own line, and `clear_answer_draft` to remove duplicated figures while keeping text.
- **Pin (idea) drafts** — `POST api.zhihu.com/content/drafts` with `{"action":"pin","data":{...}}`; full-payload updates preserve existing topics/images unless explicitly cleared; exact-title + punctuation-insensitive body dedupe; snapshot before overwrite; hard budget of 2 write attempts/day.
- **Read-back verification** — body length, head/mid/tail anchors, figure count, image v2-hashes, topics set, title and content id. Fails with `DraftVerifyError` carrying the draft id and `draft_written=true` instead of pretending success.
- **Operational guardrails** — cross-process file lock with atomic budget reservation, persistent pause marker on 403/429/10002, corrupt state stops writes, `publish` URL hard block.
- **Question creation** — `scripts/zhihu_question.py` is preflight-only by default; creating a public question requires both `--create` and `--expect-account`.
- **Tests** — 48 offline unit tests with mocked HTTP (`python3 -m unittest discover -s tests -v`).

## Quick start

Requirements: Python 3.9+, `requests`, and a logged-in Zhihu browser profile (`storage-state.json` from Camofox / Playwright, or an exported cookie JSON).

```bash
git clone https://github.com/mslchy/zhihu-draft-pipeline.git
cd zhihu-draft-pipeline
pip install requests

# 1) Dry run: no network, no draft write — local checks only
python3 scripts/zhihu_draft_cli.py answer --qid 2074086385397544896 \
    --html-file answer.html \
    --image images/01-cover.png --image images/02-chart.png \
    --expect-figures 2

# 2) Write the draft (requires explicit --write-draft; never publishes)
python3 scripts/zhihu_draft_cli.py answer --qid 2074086385397544896 \
    --html-file answer.html \
    --image images/01-cover.png --image images/02-chart.png \
    --expect-figures 2 --write-draft --report report.json
```

```python
import sys
sys.path.insert(0, "scripts")

from zhihu_pipeline import (load_cookies, make_headers, upload_image,
                            push_answer_draft, replace_image_markers)

cookies = load_cookies()   # default: ~/.camofox/profiles/*/storage-state.json (newest mtime)
headers = make_headers(cookies, qid="2074086385397544896")

image = upload_image("images/01-cover.png", headers)
html = replace_image_markers(open("answer.html", encoding="utf-8").read(), [image])
report = push_answer_draft(headers, "2074086385397544896", html,
                           expected_md5s=[image["md5"]], min_interval=0)
print(report["status"], report["publish_called"])   # DRAFT_SAVED False
```

## Capability matrix

| Capability | Entry point | Status | Notes |
| :--- | :--- | :---: | :--- |
| Image upload | `upload_image` | ✅ | 4-step flow; hash reuse with probe; timeout confirmation |
| Answer drafts | `push_answer_draft`, `clear_answer_draft`, `preflight_answer_draft` | ✅ | Question-scoped HTML draft; overwrite guard; structured verify |
| Pin drafts | `push_pin_draft`, `get_pin_draft`, `list_pin_drafts`, `delete_pin_draft` | ✅ | `action=pin` + `data.hybrid`; full updates; snapshot; ≤2 write attempts/day |
| Article drafts | protocol in `references/field-notes.md` | 📄 | Endpoints verified; documented only, not wrapped in the library yet |
| Question creation | `scripts/zhihu_question.py` | ⚠️ | Public write; preflight only unless `--create --expect-account` |
| Publish | — | ❌ | Never implemented; blocked by `assert_draft_only` |

## Documentation

| Document | Content |
| :--- | :--- |
| [`SKILL.md`](./SKILL.md) | Agent Skill entry: quick usage, guardrails, pitfalls |
| [`INDEX.md`](./INDEX.md) | Repository file map |
| [`references/field-notes.md`](./references/field-notes.md) | Endpoint matrix, fields, cookie extraction, field notes |
| [`references/pin-drafts.md`](./references/pin-drafts.md) | Pin draft protocol, full payload samples, budget and risk control |
| [`references/question-create.md`](./references/question-create.md) | Question API, topic ids, create gate, fresh-tab read-back |
| [`examples/draft_workflow.md`](./examples/draft_workflow.md) | End-to-end 4-image answer draft example |
| [`docs/CHANGELOG.md`](./docs/CHANGELOG.md) | Version history and lessons from each incident |

## Boundaries

- **Draft endpoints only.** No publish or answer-submission calls; publishing requires human authorization.
- Credentials come from your own browser login state; no account/password login automation is included.
- Zhihu can change its APIs at any time. This project reflects behavior verified as of **December 2026**; on 403 / 10002, stop rather than retrying harder.

## License

[MIT](./LICENSE) © 2026 mslchy

<div align="center">
<sub>Drafts by API, publishing by human · built by <a href="https://github.com/mslchy">mslchy</a></sub>
</div>
