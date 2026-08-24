# Example: full draft workflow for one article

Sequence used in production for a 2000-char answer with cover + 3 inline
images (2026-08-24). Times are cumulative from a real run.

```python
import sys
sys.path.insert(0, "scripts")
from zhihu_pipeline import (load_cookies, make_headers, upload_image,
                            push_answer_draft)

QID = "2074086385397544896"
cookies = load_cookies()
headers = make_headers(cookies, qid=QID)

# 1. upload images (idempotent — re-runs hit original_hash fast path)
cover  = upload_image("images/01-cover.png",  headers)   # ~0.5s if seen before
fig1   = upload_image("images/02-chart.png",  headers)
fig2   = upload_image("images/03-map.png",    headers)   # first upload: ~15-60s
fig3   = upload_image("images/04-metaphor.png", headers)

# 2. compose HTML (markdown -> HTML happens before this; see README pitfalls)
html = "\n".join([
    f'<figure class="image"><img src="{cover}"/></figure>',
    "<p>...</p>",
])
for u in (fig1, fig2, fig3):
    html += f'\n<figure class="image"><img src="{u}"/></figure>'
# insert figures at their anchor paragraphs in real usage

# 3. push with overwrite authorization (draft was iterated earlier that day)
status, code = push_answer_draft(headers, QID, html, allow_overwrite=True)
print(status, code)   # DRAFT_SAVED 200
```

## Real-world timings (2026-08-24 run)

| Step | Duration |
|---|---|
| 4 image uploads (1 reused, 3 fresh OSS PUTs) | ~90s total |
| HTML composition | instant |
| Draft POST + verify GET | ~2s |

## Failure playbook

| Symptom | Cause | Action |
|---|---|---|
| poll stays `init` >60s | uploading_status PUT missed | re-PUT confirm, keep polling |
| KeyError upload_token on re-upload | same hash uploaded before | expected; reuse branch handles it |
| POST /draft 500 | cookie string incomplete | send ALL zhihu cookies, not just z_c0 |
| POST /draft 422 | payload has extra fields | send only {"content": html} |
| markdown shows literally | content is not HTML | convert before pushing |
