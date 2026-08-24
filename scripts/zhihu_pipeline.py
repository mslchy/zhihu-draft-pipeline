"""
Zhihu draft pipeline — shared library (v2, 2026-08-25)
=====================================================
Improvements over v1 (per GitHub ecosystem research 2026-08-25):
  A. original_hash reuse branch: identical-hash re-upload resolves URL via
     GET /images/{image_id} -> original_hash -> pic4.zhimg.com/{original_hash}
     (no token re-request, no blind polling)   [source: yesheng-oss/Article-published]
  B. preflight_check(): GET existing draft before POST; refuse silent overwrite
     unless allow_overwrite=True              [source: WloBy-Labs/ZhihuMCP]
  C. rate_limit_guard(): enforce min interval between write POSTs
                                             [source: WloBy-Labs / Douyh123]

Usage:
    from zhihu_pipeline import load_cookies, make_headers, upload_image, \
                              preflight_check, rate_limit_guard, push_answer_draft

Draft-only. Never calls any publish endpoint.
"""
import json, glob, os, re, time, hashlib, hmac, base64, requests
from datetime import datetime

API_IMAGES = "https://api.zhihu.com/images"
OSS_UPLOAD_HOST = "https://zhihu-pics-upload.zhimg.com"
PIC4_HOST = "https://pic4.zhimg.com"

_state = {"last_write_ts": 0.0}


# ---------------------------------------------------------------- auth
def load_cookies(pattern="~/.camofox/profiles/*/storage-state.json"):
    """Extract zhihu cookies from a browser automation profile.
    Override `pattern` for Playwright/other tools (any storage-state.json with
    zhihu cookies works)."""
    for f in glob.glob(os.path.expanduser(pattern)):
        try:
            data = json.load(open(f, encoding="utf-8"))
        except Exception:
            continue
        zh = [c for c in data.get("cookies", []) if "zhihu" in c.get("domain", "")]
        d = {c["name"]: c["value"] for c in zh}
        if "z_c0" in d and "_xsrf" in d:
            return d
    raise RuntimeError("no zhihu login state found")


def make_headers(cookie_dict, qid=None):
    return {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36",
        "Content-Type": "application/json",
        # full cookie string required: z_c0 alone triggers 500 on some endpoints
        "Cookie": "; ".join(f"{k}={v}" for k, v in cookie_dict.items()),
        "x-requested-with": "fetch",
        "x-xsrftoken": cookie_dict["_xsrf"],
        "Origin": "https://www.zhihu.com",
        "Referer": f"https://www.zhihu.com/question/{qid}" if qid else "https://zhuanlan.zhihu.com/write",
    }


# ---------------------------------------------------------------- guard (C)
def rate_limit_guard(min_interval=60.0):
    """Block until the configured interval has passed since the last write POST."""
    wait = _state["last_write_ts"] + min_interval - time.time()
    if wait > 0:
        print(f"[rate-limit] sleeping {wait:.1f}s (min interval {min_interval}s)")
        time.sleep(wait)


def _mark_write():
    _state["last_write_ts"] = time.time()


# ---------------------------------------------------------------- image upload (A)
def _poll_image_url(image_id, headers, max_seconds=60):
    for _ in range(max_seconds):
        time.sleep(1)
        pr = requests.get(f"{API_IMAGES}/{image_id}", headers=headers, timeout=15)
        if pr.status_code == 200:
            pd = pr.json()
            if pd.get("status") == "success":
                return pd.get("original_src") or pd.get("src")
            # A: original_hash present means the object is already on OSS;
            # we can assemble the CDN URL directly without waiting further
            oh = pd.get("original_hash")
            if oh:
                return f"{PIC4_HOST}/{oh}"
    raise RuntimeError(f"poll timeout image {image_id}")


def upload_image(path, headers):
    """Upload one local image, return its zhihu CDN URL."""
    data = open(path, "rb").read()
    md5 = hashlib.md5(data).hexdigest()

    r = requests.post(API_IMAGES, headers=headers,
                      json={"image_hash": md5}, timeout=20)
    d = r.json()

    # Branch A: same hash already uploaded before -> server sends no upload_token.
    # Resolve via original_hash (fast path) or fall back to polling image status.
    if "upload_file" not in d or "upload_token" not in d:
        image_id = d.get("image_id") or (d.get("upload_file") or {}).get("image_id")
        if not image_id:
            raise RuntimeError(f"no upload_token and no image_id, resp={str(d)[:200]}")
        pr = requests.get(f"{API_IMAGES}/{image_id}", headers=headers, timeout=15)
        pd = pr.json() if pr.status_code == 200 else {}
        oh = pd.get("original_hash")
        if oh:
            url = f"{PIC4_HOST}/{oh}"
            print(f"reuse via original_hash: {url}")
            return url
        url = _poll_image_url(image_id, headers)
        print(f"reuse via poll: {url}")
        return url

    uf = d["upload_file"]
    image_id = uf["image_id"]
    ut = d["upload_token"]

    # Branch B: full flow. NEVER skip OSS PUT based on state value —
    # state=2 with skipped PUT leaves the image stuck at init forever.
    object_key = "v2-" + md5
    oss_url = f"{OSS_UPLOAD_HOST}/{object_key}"
    utc_date = datetime.utcnow().strftime("%a, %d %b %Y %H:%M:%S GMT")
    ua = "aliyun-sdk-js/6.8.0 Firefox 137.0 on OS X 10.15"
    string_to_sign = "\n".join([
        "PUT", "", "image/png", utc_date,
        "x-oss-date:" + utc_date,
        "x-oss-security-token:" + ut["access_token"],
        "x-oss-user-agent:" + ua,
        "/zhihu-pics/" + object_key,
    ])
    signature = base64.b64encode(
        hmac.new(ut["access_key"].encode(), string_to_sign.encode(), hashlib.sha1).digest()
    ).decode()
    rr = requests.put(oss_url, data=data, timeout=60, headers={
        "User-Agent": ua, "Content-Type": "image/png", "x-oss-date": utc_date,
        "x-oss-user-agent": ua,
        "x-oss-security-token": ut["access_token"],
        "Authorization": "OSS " + ut["access_id"] + ":" + signature,
    })
    assert rr.status_code in (200, 201, 204), rr.text[:200]

    # Step 3: mandatory since 2026-07 — without this the image stays at init
    sr = requests.put(f"{API_IMAGES}/{image_id}/uploading_status", headers=headers,
                      json={"upload_result": "success"}, timeout=20)
    print(f"oss:{rr.status_code} confirm:{sr.status_code}")

    url = _poll_image_url(image_id, headers)
    print(f"uploaded: {url}")
    return url


# ---------------------------------------------------------------- drafts (B)
def preflight_check(headers, qid, allow_overwrite=False):
    """GET the existing answer draft; refuse to silently overwrite non-empty content."""
    g = requests.get(f"https://www.zhihu.com/api/v4/questions/{qid}/draft",
                     headers=headers, timeout=30)
    existing = (g.json().get("content") or "") if g.status_code == 200 else ""
    if existing.strip() and not allow_overwrite:
        raise RuntimeError(
            f"draft for question {qid} is non-empty ({len(existing)} chars); "
            "pass allow_overwrite=True to replace it intentionally"
        )
    return len(existing)


def push_answer_draft(headers, qid, html_content, allow_overwrite=False, min_interval=60.0):
    """POST an HTML answer draft. Draft-only; never publishes."""
    existing_len = preflight_check(headers, qid, allow_overwrite=allow_overwrite)
    if existing_len:
        print(f"[preflight] overwriting existing draft ({existing_len} chars) as authorized")

    rate_limit_guard(min_interval)

    payload = {"content": html_content}
    r = requests.post(f"https://www.zhihu.com/api/v4/questions/{qid}/draft",
                      headers=headers, json=payload, timeout=30)
    _mark_write()
    print(f"POST draft: {r.status_code}")

    # verify-after-write loop
    ok = False
    for _ in range(3):
        g = requests.get(f"https://www.zhihu.com/api/v4/questions/{qid}/draft",
                         headers=headers, timeout=30)
        c = (g.json().get("content") or "") if g.status_code == 200 else ""
        if g.status_code == 200 and len(c) > 100:
            stats = {
                "len": len(c),
                "figures": c.count("<figure"),
                "imgs": c.count("<img"),
                "bold": c.count("<b>"),
            }
            print(f"verify: {stats}")
            ok = stats["imgs"] >= 1 or stats["len"] >= len(html_content) * 0.5
            break
        time.sleep(2)
    return ("DRAFT_SAVED" if ok else "VERIFY_FAILED"), r.status_code
