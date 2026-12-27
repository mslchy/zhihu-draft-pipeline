# Example: full draft workflow for one answer (v3)

Sequence used in production for a long-form answer with cover + 3 inline
images, updated to the v3 library API (2026-12-27).

```python
import sys
sys.path.insert(0, "scripts")
from zhihu_pipeline import (load_cookies, make_headers, upload_image,
                            replace_image_markers, push_answer_draft)

QID = "2074086385397544896"
cookies = load_cookies()                      # newest profile by mtime
headers = make_headers(cookies, qid=QID)

# 1. upload images (idempotent — re-runs hit the original_hash fast path)
uploaded = [
    upload_image("images/01-cover.png", headers),   # ~0.5s if seen before
    upload_image("images/02-chart.png", headers),
    upload_image("images/03-map.png", headers),     # first upload: ~15-60s
    upload_image("images/04-metaphor.png", headers),
]

# 2. answer.html carries <!--ZH_IMAGE:01-cover.png--> on its own line at each slot
html = open("answer.html", encoding="utf-8").read()
html = replace_image_markers(html, uploaded)   # markers -> <figure>, errors if unmatched

# 3. write + verify (preflight blocks non-empty drafts unless allow_overwrite=True)
rep = push_answer_draft(
    headers, QID, html,
    allow_overwrite=True,
    expected_md5s=[u["md5"] for u in uploaded],
    forbid_keywords=["旧稿残留关键词"],
)
print(rep["status"], rep["figures"], rep["images_returned"])  # DRAFT_SAVED 4 4
```

## Pin (想法) draft workflow

```python
from zhihu_pipeline import push_pin_draft

pin_img = upload_image("images/pin-cover.png", headers)
rep = push_pin_draft(
    headers, "想法草稿标题", "<p>正文 HTML（不含内联图）</p>",
    topics=["人工智能"],
    images=[pin_img],               # -> data.media.medias[]
    allow_overwrite=True,
)
print(rep["content_id"], rep["status"])
# Publish is manual in the Zhihu app — the publish endpoint is risk-controlled.
```

## Real-world timings (2026-08-24 run)

| Step | Duration |
|---|---|
| 4 image uploads (1 reused, 3 fresh OSS PUTs) | ~90s total |
| HTML composition + marker replacement | instant |
| Draft write + verify GET | ~2s |

## Failure playbook

| Symptom | Cause | Action |
|---|---|---|
| poll stays `init` >60s | uploading_status PUT missed | re-PUT confirm, keep polling |
| KeyError upload_token on re-upload | same hash uploaded before | expected; reuse branch handles it |
| reuse URL 404 | hash URL not live yet | library probes URL, falls back to polling |
| POST /draft 500 | cookie string incomplete | send ALL zhihu cookies, not just z_c0 |
| POST /draft 422 | payload has extra fields | send only `{"content": html}` |
| markdown shows literally | content is not HTML | convert before pushing |
| read-back reports fewer figures | retried write duplicated figures / timeout | `clear_answer_draft(headers, qid)` (PUT `{"content":""}`) → verify `figures:0` → write again |
| verify says missing image though `<img>` present | URL normalization | compare by v2-hash (library already does) |
| pin write 403/10002 | pin endpoint rate limit | stop for hours; <=2 pins/day; do not retry variants |
| pin update wiped body | partial payload with `draft.id` | always send hybrid+title+topic+media+draft together |
