"""
Zhihu draft pipeline — shared library (v3, 2026-12-27)
=====================================================
Draft-only. Never calls any publish endpoint (checked by assert_draft_only).

Modules:
  auth    load_cookies / make_headers
  images  upload_image (4-step OSS flow, original_hash fast path, mime-aware)
  html    replace_image_markers / html_stats / v2_hashes
  answer  preflight_answer_draft / push_answer_draft / clear_answer_draft
  pin     list_pin_drafts / get_pin_draft / push_pin_draft / delete_pin_draft
  guards  assert_draft_only / wait_for_write_slot / mark_write

Notes (verified in production 2026-08 ~ 2026-12):
  - Draft writes take full cookie string + x-xsrftoken; no x-zse-96 signature.
  - Answer drafts: POST (or PUT, configure once) to /questions/{qid}/draft with HTML.
    Read-back verify images by v2 hash (== local md5), never by full URL.
  - Pin drafts: POST api.zhihu.com/content/drafts {action:"pin", data:{...}}.
    Updates replace the whole content block: always send hybrid + title + topic +
    media + draft.id together, or the body gets wiped.
  - Pins cannot publish via API (publish endpoint is risk-controlled, code 10000/2000).
"""
from __future__ import annotations

import base64
import glob
import hashlib
import hmac
import html as html_mod
import json
import mimetypes
import os
import re
import time
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable

import requests

API_IMAGES = "https://api.zhihu.com/images"
OSS_UPLOAD_HOST = "https://zhihu-pics-upload.zhimg.com"
PIC4_HOST = "https://pic4.zhimg.com"
ANSWER_DRAFT_URL = "https://www.zhihu.com/api/v4/questions/{qid}/draft"
PIN_DRAFT_URL = "https://api.zhihu.com/content/drafts"
PIN_LIST_URL = "https://www.zhihu.com/api/v4/content/drafts?action=pin"
PIN_DETAIL_URL = "https://api.zhihu.com/content/drafts/{content_id}?action=pin"

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/137.0 Safari/537.36"
)
OSS_USER_AGENT = "aliyun-sdk-js/6.8.0 Firefox 137.0 on OS X 10.15"
TZ_SHANGHAI = timezone(timedelta(hours=8))

DEFAULT_STATE_FILE = os.environ.get(
    "ZHIHU_DRAFT_STATE_FILE", os.path.expanduser("~/.zhihu-draft-state.json")
)

V2_HASH_RE = re.compile(r"v2-([0-9a-f]{32})")
ZH_IMAGE_MARKER_RE = re.compile(r"<!--ZH_IMAGE:([^>]+?)-->")


class DraftVerifyError(RuntimeError):
    """Read-back verification failed after a draft write."""

    def __init__(self, message: str, stats: dict[str, Any] | None = None):
        super().__init__(message)
        self.stats = stats or {}


# ---------------------------------------------------------------- small helpers
class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def plain_text(fragment: str) -> str:
    """Strip HTML tags (and unescape entities) to plain text."""
    parser = _TextExtractor()
    try:
        parser.feed(fragment or "")
    except Exception:
        pass
    return html_mod.unescape("".join(parser.parts))


def text_length(fragment: str) -> int:
    """Character count with all whitespace removed (matches Zhihu textLength usage)."""
    return len(re.sub(r"\s+", "", plain_text(fragment)))


def text_anchor(fragment: str, length: int = 60) -> str:
    """Whitespace-free prefix of the plain text, used as read-back anchor.

    Read-back HTML may split the anchor with inline tags (e.g. <b>), so compare
    against tag-stripped, whitespace-free text on both sides.
    """
    return re.sub(r"\s+", "", plain_text(fragment)).strip()[:length]


def v2_hashes(fragment: str) -> set[str]:
    """All v2 content hashes (32 hex chars) appearing in a fragment."""
    return set(V2_HASH_RE.findall(fragment or ""))


def html_stats(fragment: str) -> dict[str, int]:
    return {
        "html_chars": len(fragment or ""),
        "text_chars": text_length(fragment or ""),
        "figures": (fragment or "").count("<figure"),
        "img_tags": len(re.findall(r"<img\b", fragment or "", flags=re.I)),
        "bold": len(re.findall(r"<b\b", fragment or "", flags=re.I)),
        "h2": len(re.findall(r"<h2\b", fragment or "", flags=re.I)),
        "tables": len(re.findall(r"<table\b", fragment or "", flags=re.I)),
    }


def assert_draft_only(url: str) -> None:
    """Hard safety block: this library never touches publish endpoints."""
    if "publish" in url.lower():
        raise RuntimeError(f"安全阻断: 草稿工具禁止访问 publish URL: {url}")


# ---------------------------------------------------------------- state / guards
def _state_path(state_file: str | os.PathLike[str] | None) -> Path:
    return Path(os.path.expanduser(str(state_file or DEFAULT_STATE_FILE)))


def _load_state(state_file: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    try:
        data = json.loads(_state_path(state_file).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(state: dict[str, Any], state_file: str | os.PathLike[str] | None = None) -> None:
    path = _state_path(state_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _today() -> str:
    return datetime.now(TZ_SHANGHAI).strftime("%Y-%m-%d")


def wait_for_write_slot(
    min_interval: float = 60.0,
    *,
    state_file: str | os.PathLike[str] | None = None,
    kind: str = "any",
    max_per_day: int | None = None,
) -> float:
    """Persistent (cross-process) rate guard for draft write POSTs.

    Returns the number of seconds slept. Raises RuntimeError if the optional
    daily budget for `kind` is exhausted (pin endpoint: <= 2 pins/day).
    """
    state = _load_state(state_file)
    if max_per_day is not None:
        used = int(
            state.get("writes", {}).get(_today(), {}).get(kind, 0)
        )
        if used >= max_per_day:
            raise RuntimeError(
                f"今日 {kind} 草稿写入已达上限 {used}/{max_per_day}，停止写入（防止端点风控）"
            )
    last = float(state.get("last_write_at", 0) or 0)
    wait = last + min_interval - time.time()
    slept = 0.0
    if wait > 0:
        print(f"[rate-limit] sleeping {wait:.1f}s (min interval {min_interval}s)")
        time.sleep(wait)
        slept = wait
    return slept


def mark_write(
    kind: str = "any",
    *,
    state_file: str | os.PathLike[str] | None = None,
) -> None:
    state = _load_state(state_file)
    now = time.time()
    writes = state.get("writes") if isinstance(state.get("writes"), dict) else {}
    day = writes.get(_today()) if isinstance(writes.get(_today()), dict) else {}
    day[kind] = int(day.get(kind, 0)) + 1
    # keep only the last 7 days
    cutoff = (datetime.now(TZ_SHANGHAI) - timedelta(days=7)).strftime("%Y-%m-%d")
    writes = {d: v for d, v in writes.items() if d >= cutoff}
    writes[_today()] = day
    state.update({"last_write_at": now, "writes": writes})
    _save_state(state, state_file)


# ---------------------------------------------------------------- auth
def load_cookies(
    pattern: str = "~/.camofox/profiles/*/storage-state.json",
    *,
    cookie_file: str | None = None,
) -> dict[str, str]:
    """Extract zhihu cookies from a browser storage-state.json (or a flat JSON file).

    When multiple profiles match, the most recently modified one wins.
    """
    if cookie_file:
        data = json.loads(Path(os.path.expanduser(cookie_file)).read_text(encoding="utf-8"))
        if isinstance(data, dict) and "cookies" in data:
            d = {c["name"]: c["value"] for c in data["cookies"] if "zhihu" in c.get("domain", "")}
        elif isinstance(data, dict):
            d = {str(k): str(v) for k, v in data.items()}
        else:
            d = {}
        if "z_c0" in d and "_xsrf" in d:
            return d
        raise RuntimeError(f"cookie file missing z_c0/_xsrf: {cookie_file}")

    candidates: list[tuple[float, dict[str, str]]] = []
    for f in glob.glob(os.path.expanduser(pattern)):
        try:
            with open(f, encoding="utf-8") as fh:
                data = json.load(fh)
            zh = [c for c in data.get("cookies", []) if "zhihu" in c.get("domain", "")]
            d = {c["name"]: c["value"] for c in zh}
        except Exception:
            continue
        if "z_c0" in d and "_xsrf" in d:
            try:
                mtime = os.path.getmtime(f)
            except OSError:
                mtime = 0.0
            candidates.append((mtime, d))
    if not candidates:
        raise RuntimeError("no zhihu login state found")
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


def make_headers(cookie_dict: dict[str, str], qid: str | None = None,
                 *, referer: str | None = None) -> dict[str, str]:
    if referer is None:
        referer = (
            f"https://www.zhihu.com/question/{qid}" if qid else "https://zhuanlan.zhihu.com/write"
        )
    return {
        "User-Agent": USER_AGENT,
        "Content-Type": "application/json",
        "Accept": "application/json",
        # full cookie string required: z_c0 alone triggers 500 on some endpoints
        "Cookie": "; ".join(f"{k}={v}" for k, v in cookie_dict.items()),
        "x-requested-with": "fetch",
        "x-xsrftoken": cookie_dict["_xsrf"],
        "Origin": "https://www.zhihu.com",
        "Referer": referer,
    }


# ---------------------------------------------------------------- images
_MIME_FALLBACK = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


def guess_image_mime(path: str | os.PathLike[str], data: bytes | None = None) -> str:
    """Mime type by magic bytes first, extension second."""
    if data is None:
        data = Path(path).read_bytes()
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    ext = Path(path).suffix.lower()
    if ext in _MIME_FALLBACK:
        return _MIME_FALLBACK[ext]
    return mimetypes.guess_type(str(path))[0] or "image/png"


def _image_size(path: str | os.PathLike[str]) -> tuple[int, int]:
    try:
        from PIL import Image  # type: ignore

        with Image.open(path) as im:
            return im.size
    except Exception:
        return (0, 0)


def _url_alive(url: str, timeout: float = 10.0) -> bool:
    """Probe a zhimg URL before trusting a hash-assembled URL."""
    assert_draft_only(url)
    for method in ("HEAD", "GET"):
        try:
            r = requests.request(method, url, timeout=timeout, stream=(method == "GET"))
            if r.status_code == 200:
                return True
        except Exception:
            continue
    return False


def _confirm_upload(image_id: str, headers: dict[str, str], result: str = "success") -> None:
    """PUT uploading_status — mandatory since 2026-07; result in success/fail/timeout."""
    resp = requests.put(
        f"{API_IMAGES}/{image_id}/uploading_status",
        headers=headers,
        json={"upload_result": result},
        timeout=20,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"图片确认失败 image_id={image_id}: HTTP {resp.status_code}")


def _poll_image_url(
    image_id: str,
    headers: dict[str, str],
    *,
    max_seconds: float = 180.0,
    verify_hash_url: bool = True,
) -> str:
    deadline = time.time() + max_seconds
    last_detail: dict[str, Any] = {}
    while time.time() < deadline:
        pr = requests.get(f"{API_IMAGES}/{image_id}", headers=headers, timeout=20)
        if pr.status_code == 200:
            try:
                pd = pr.json()
            except Exception:
                pd = {}
            last_detail = pd if isinstance(pd, dict) else {}
            if last_detail.get("status") == "success":
                url = last_detail.get("original_src") or last_detail.get("src")
                if url:
                    return url
            oh = last_detail.get("original_hash")
            if oh:
                url = oh if str(oh).startswith("http") else f"{PIC4_HOST}/{oh}"
                if not verify_hash_url or _url_alive(url):
                    return url
        time.sleep(1)
    # Timeout: tell Zhihu the upload timed out so a later re-upload can proceed.
    try:
        _confirm_upload(image_id, headers, "timeout")
    except Exception:
        pass
    raise RuntimeError(f"poll timeout image {image_id}; last={str(last_detail)[:200]}")


def upload_image(
    path: str | os.PathLike[str],
    headers: dict[str, str],
    *,
    poll_timeout: float | None = None,
    verify_reuse_url: bool = True,
) -> dict[str, Any]:
    """Upload one local image through the 4-step flow; return metadata dict.

    Result: {file, image_id, url, md5, width, height, reused}
    Invariant: whenever a fresh upload_token is issued, run the WHOLE chain
    (OSS PUT -> uploading_status confirm -> poll). Never skip the OSS PUT
    based on `state`; never skip the confirm step.
    """
    path = Path(path)
    data = path.read_bytes()
    md5 = hashlib.md5(data).hexdigest()
    mime = guess_image_mime(path, data)
    width, height = _image_size(path)
    if poll_timeout is None:
        poll_timeout = float(os.environ.get("ZHIHU_IMAGE_POLL_TIMEOUT", "180"))

    r = requests.post(
        API_IMAGES, headers=headers, json={"image_hash": md5}, timeout=30
    )
    if r.status_code >= 400:
        raise RuntimeError(f"图片申请失败 {path.name}: HTTP {r.status_code} {r.text[:200]}")
    d = r.json() if r.content else {}

    uf = d.get("upload_file") or {}
    image_id = uf.get("image_id") or d.get("image_id")
    token = d.get("upload_token")
    if not image_id:
        raise RuntimeError(f"no upload_token and no image_id, resp={str(d)[:200]}")

    base = {
        "file": path.name,
        "image_id": str(image_id),
        "md5": md5,
        "width": width,
        "height": height,
    }

    if not token:
        # Branch A: same hash already on the image host (server sends no token).
        pr = requests.get(f"{API_IMAGES}/{image_id}", headers=headers, timeout=20)
        pd = pr.json() if pr.status_code == 200 and pr.content else {}
        if isinstance(pd, dict) and pd.get("status") == "success":
            url = pd.get("original_src") or pd.get("src")
            if url:
                print(f"[reuse] {url}")
                return {**base, "url": url, "reused": True}
        if isinstance(pd, dict) and pd.get("original_hash"):
            oh = pd["original_hash"]
            url = oh if str(oh).startswith("http") else f"{PIC4_HOST}/{oh}"
            if not verify_reuse_url or _url_alive(url):
                print(f"[reuse] original_hash -> {url}")
                return {**base, "url": url, "reused": True}
        url = _poll_image_url(image_id, headers, max_seconds=poll_timeout,
                              verify_hash_url=verify_reuse_url)
        print(f"[reuse] poll -> {url}")
        return {**base, "url": url, "reused": True}

    # Branch B: fresh upload -> full chain. GIF keeps a .gif object key.
    object_key = "v2-" + md5 + (".gif" if mime == "image/gif" else "")
    oss_url = f"{OSS_UPLOAD_HOST}/{object_key}"
    utc_date = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
    string_to_sign = "\n".join([
        "PUT", "", mime, utc_date,
        "x-oss-date:" + utc_date,
        "x-oss-security-token:" + token["access_token"],
        "x-oss-user-agent:" + OSS_USER_AGENT,
        "/zhihu-pics/" + object_key,
    ])
    signature = base64.b64encode(
        hmac.new(token["access_key"].encode(), string_to_sign.encode(), hashlib.sha1).digest()
    ).decode()
    rr = requests.put(
        oss_url,
        data=data,
        timeout=90,
        headers={
            "User-Agent": OSS_USER_AGENT,
            "Content-Type": mime,
            "x-oss-date": utc_date,
            "x-oss-user-agent": OSS_USER_AGENT,
            "x-oss-security-token": token["access_token"],
            "Authorization": "OSS " + token["access_id"] + ":" + signature,
        },
    )
    if rr.status_code not in (200, 201, 204):
        raise RuntimeError(f"OSS PUT failed {path.name}: HTTP {rr.status_code} {rr.text[:200]}")

    # Step 3: confirm receipt — without this the image stays at status="init"
    _confirm_upload(str(image_id), headers, "success")

    url = _poll_image_url(image_id, headers, max_seconds=poll_timeout,
                          verify_hash_url=verify_reuse_url)
    print(f"[upload] {url}")
    return {**base, "url": url, "reused": False}


def figure_html(item: dict[str, Any]) -> str:
    attrs = f' src="{html_mod.escape(str(item["url"]), quote=True)}"'
    width = item.get("width") or 0
    height = item.get("height") or 0
    if width and height:
        attrs += f' data-rawwidth="{width}" data-rawheight="{height}"'
    return f'<figure class="image"><img{attrs}/></figure>'


def replace_image_markers(
    html_content: str,
    uploaded: Iterable[dict[str, Any]],
    *,
    append_unmarked: bool = False,
) -> str:
    """Replace `<!--ZH_IMAGE:file.png-->` markers (own line) with <figure> blocks.

    Contract:
      - marker filenames must match the uploaded file basenames exactly;
      - a marker left unresolved -> error (never leave raw comments in the draft);
      - an uploaded image with no marker -> error unless append_unmarked=True
        (appending figures to the tail is a known layout defect).
    """
    uploaded = list(uploaded)
    result = html_content
    used_names: list[str] = []
    for item in uploaded:
        marker = f"<!--ZH_IMAGE:{item['file']}-->"
        if marker in result:
            result = result.replace(marker, figure_html(item))
            used_names.append(item["file"])

    leftover = ZH_IMAGE_MARKER_RE.findall(result)
    if leftover:
        raise RuntimeError(
            f"HTML 中仍有未匹配的图片标记: {leftover}；请用 --image 传入同名文件"
        )

    unused = [it["file"] for it in uploaded if it["file"] not in used_names]
    if unused:
        if not append_unmarked:
            raise RuntimeError(
                f"图片没有在 HTML 中找到 <!--ZH_IMAGE:名称--> 标记: {unused}；"
                "请把标记放在独立行，或显式 append_unmarked=True"
            )
        result += "\n" + "\n".join(
            figure_html(it) for it in uploaded if it["file"] in unused
        )
    return result


# ---------------------------------------------------------------- answer drafts
def _read_json(resp: requests.Response, label: str) -> Any:
    try:
        return resp.json()
    except Exception as exc:
        raise RuntimeError(f"{label} 返回非 JSON: HTTP {resp.status_code}") from exc


def extract_answer_content(payload: Any) -> str:
    if isinstance(payload, dict):
        if isinstance(payload.get("content"), str):
            return payload["content"]
        if isinstance(payload.get("editable_content"), str):
            return payload["editable_content"]
        for value in payload.values():
            found = extract_answer_content(value)
            if found:
                return found
    elif isinstance(payload, list):
        for value in payload:
            found = extract_answer_content(value)
            if found:
                return found
    return ""


def preflight_answer_draft(headers: dict[str, str], qid: str) -> str:
    """GET the existing answer draft. Empty question -> HTTP 200 {} (safe to write)."""
    url = ANSWER_DRAFT_URL.format(qid=qid)
    assert_draft_only(url)
    g = requests.get(url, headers=headers, timeout=30)
    if g.status_code not in (200, 204):
        raise RuntimeError(f"回答草稿预检失败: HTTP {g.status_code}")
    if not g.content:
        return ""
    return extract_answer_content(_read_json(g, "回答草稿预检"))


def _verify_answer_readback(
    returned: str,
    html_content: str,
    expected_md5s: list[str],
    *,
    forbid_keywords: Iterable[str] = (),
) -> dict[str, Any]:
    anchor = text_anchor(html_content)
    returned_plain = re.sub(r"\s+", "", plain_text(returned))
    anchor_ok = bool(anchor) and anchor in returned_plain
    returned_hashes = v2_hashes(returned)
    matched = [h for h in expected_md5s if h in returned_hashes]
    stats = {
        **html_stats(returned),
        "anchor_ok": anchor_ok,
        "images_expected": len(expected_md5s),
        "images_returned": len(matched),
        "images_returned_total_tags": len(re.findall(r"<img\b", returned, flags=re.I)),
    }
    for kw in forbid_keywords:
        if kw and kw in plain_text(returned):
            stats.setdefault("forbidden_hits", []).append(kw)
    if not anchor_ok:
        raise DraftVerifyError("回答草稿回读验收失败：正文锚点未找到", stats)
    if expected_md5s and len(matched) != len(expected_md5s):
        raise DraftVerifyError(
            f"回答草稿回读验收失败：图片 {len(matched)}/{len(expected_md5s)} 张按 v2-hash 匹配",
            stats,
        )
    if stats.get("forbidden_hits"):
        raise DraftVerifyError(
            f"回答草稿回读验收失败：旧稿关键词残留 {stats['forbidden_hits']}", stats
        )
    return stats


def push_answer_draft(
    headers: dict[str, str],
    qid: str,
    html_content: str,
    *,
    allow_overwrite: bool = False,
    method: str = "POST",
    min_interval: float = 60.0,
    state_file: str | os.PathLike[str] | None = None,
    expected_md5s: Iterable[str] = (),
    forbid_keywords: Iterable[str] = (),
    readback_attempts: int = 3,
) -> dict[str, Any]:
    """Write an HTML answer draft and verify it by read-back. Draft-only.

    method: POST or PUT (configure once per account; never auto-fallthrough after
    an error — a timeout may mean Zhihu already accepted the write).
    """
    method = method.upper()
    if method not in {"POST", "PUT"}:
        raise ValueError("method must be POST or PUT")
    url = ANSWER_DRAFT_URL.format(qid=qid)
    assert_draft_only(url)

    existing = preflight_answer_draft(headers, qid)
    if existing.strip() and not allow_overwrite:
        raise RuntimeError(
            f"draft for question {qid} is non-empty ({len(existing)} chars); "
            "pass allow_overwrite=True to replace it intentionally"
        )

    wait_for_write_slot(min_interval, state_file=state_file, kind="answer")
    r = requests.request(method, url, headers=headers, json={"content": html_content}, timeout=60)
    if r.status_code >= 400:
        raise RuntimeError(f"回答草稿写入失败: {method} HTTP {r.status_code} {r.text[:200]}")
    mark_write("answer", state_file=state_file)

    expected = list(expected_md5s)
    last_err: Exception | None = None
    for attempt in range(max(1, readback_attempts)):
        g = requests.get(url, headers=headers, timeout=60)
        returned = extract_answer_content(_read_json(g, "回答草稿回读")) if g.content else ""
        try:
            stats = _verify_answer_readback(
                returned, html_content, expected, forbid_keywords=forbid_keywords
            )
            return {
                "status": "DRAFT_SAVED",
                "kind": "answer",
                "qid": str(qid),
                "endpoint": url,
                "method": method,
                "http_status": r.status_code,
                "returned_chars": len(returned),
                **stats,
                "publish_called": False,
            }
        except DraftVerifyError as exc:
            last_err = exc
            if attempt + 1 < readback_attempts:
                time.sleep(2)
    assert isinstance(last_err, DraftVerifyError)
    raise last_err


def clear_answer_draft(
    headers: dict[str, str],
    qid: str,
    *,
    method: str = "PUT",
    min_interval: float = 60.0,
    state_file: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Wipe the answer draft body (repair step after a failed write duplicated figures).

    Verify read-back shows figures == 0, then re-write the clean HTML.
    """
    method = method.upper()
    url = ANSWER_DRAFT_URL.format(qid=qid)
    assert_draft_only(url)
    wait_for_write_slot(min_interval, state_file=state_file, kind="answer")
    r = requests.request(method, url, headers=headers, json={"content": ""}, timeout=60)
    if r.status_code >= 400:
        raise RuntimeError(f"清空回答草稿失败: {method} HTTP {r.status_code}")
    mark_write("answer", state_file=state_file)
    g = requests.get(url, headers=headers, timeout=60)
    returned = extract_answer_content(_read_json(g, "回答草稿回读")) if g.content else ""
    figures = returned.count("<figure")
    if figures:
        raise RuntimeError(f"清空回答草稿后回读仍有 {figures} 个 figure，未清干净")
    return {
        "status": "CLEARED",
        "kind": "answer",
        "qid": str(qid),
        "method": method,
        "figures": figures,
        "returned_chars": len(returned),
        "publish_called": False,
    }


# ---------------------------------------------------------------- pin drafts
def _recursive_find(obj: Any, keys: set[str]) -> Any:
    if isinstance(obj, dict):
        for key in keys:
            if key in obj and obj[key]:
                return obj[key]
        for value in obj.values():
            found = _recursive_find(value, keys)
            if found:
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = _recursive_find(value, keys)
            if found:
                return found
    return None


def _pin_item_text(item: Any) -> str:
    if isinstance(item, dict):
        for key in ("html", "content", "own_text", "text"):
            value = item.get(key)
            if isinstance(value, str):
                return value
        for value in item.values():
            found = _pin_item_text(value)
            if found:
                return found
    elif isinstance(item, list):
        for value in item:
            found = _pin_item_text(value)
            if found:
                return found
    return ""


def list_pin_drafts(headers: dict[str, str]) -> list[dict[str, Any]]:
    assert_draft_only(PIN_LIST_URL)
    r = requests.get(PIN_LIST_URL, headers=headers, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"想法草稿列表回读失败: HTTP {r.status_code}")
    payload = _read_json(r, "想法草稿列表")
    return payload.get("data", []) if isinstance(payload, dict) else []


def get_pin_draft(headers: dict[str, str], content_id: str) -> Any:
    """Single pin draft detail. The ?action=pin query is REQUIRED (else 参数解析错误)."""
    url = PIN_DETAIL_URL.format(content_id=content_id)
    assert_draft_only(url)
    r = requests.get(url, headers=headers, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"想法草稿详情回读失败: HTTP {r.status_code} {r.text[:200]}")
    return _read_json(r, "想法草稿详情")


def delete_pin_draft(headers: dict[str, str], content_id: str) -> dict[str, Any]:
    """Soft-delete a pin draft (DELETE method is 405; POST with deleted=1 works)."""
    assert_draft_only(PIN_DRAFT_URL)
    body = {
        "action": "pin",
        "data": {"draft": {"id": str(content_id)}, "disabled": 1, "deleted": 1},
    }
    r = requests.post(PIN_DRAFT_URL, headers=headers, json=body, timeout=30)
    if r.status_code >= 400:
        raise RuntimeError(f"想法草稿删除失败: HTTP {r.status_code} {r.text[:200]}")
    payload = r.json() if r.content else {}
    deleted = payload.get("deleted") if isinstance(payload, dict) else None
    return {"status": "DELETED" if deleted else "DELETE_UNCONFIRMED",
            "content_id": str(content_id), "response_deleted": deleted,
            "publish_called": False}


def _strip_pin_inline_media(html_content: str) -> tuple[str, int]:
    """Pin body has no inline images: strip <figure>/<img>/leftover markers."""
    stripped = len(re.findall(r"<figure[^>]*>.*?</figure>|<img[^>]*/?>",
                              html_content, flags=re.S | re.I))
    result = re.sub(r"<figure[^>]*>.*?</figure>", "", html_content, flags=re.S | re.I)
    result = re.sub(r"<img[^>]*/?>", "", result, flags=re.S | re.I)
    result = ZH_IMAGE_MARKER_RE.sub("", result)
    if stripped:
        result = re.sub(r"\n{3,}", "\n\n", result).strip()
    return result, stripped


def push_pin_draft(
    headers: dict[str, str],
    title: str,
    html_content: str,
    *,
    topics: Iterable[str] = (),
    images: Iterable[dict[str, Any]] = (),
    draft_id: str | None = None,
    allow_overwrite: bool = False,
    min_interval: float = 60.0,
    max_pins_per_day: int = 2,
    state_file: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Create/update a pin (想法) draft via api.zhihu.com/content/drafts.

    - title is required and should be unique per draft (dedupe matches title first).
    - Updates are FULL REPLACEMENT: always send hybrid + title + topic + media +
      draft.id together; partial sends wipe the body.
    - Inline images in the body are stripped; pass `images` (upload_image results)
      to attach them in data.media.medias[].
    - Publish is NOT possible through this library (and the publish endpoint is
      risk-controlled: code 10000/2000). Publish manually in the app.
    """
    if not title or not title.strip():
        raise RuntimeError("pin 必须提供非空 title")
    assert_draft_only(PIN_DRAFT_URL)

    html_body, stripped = _strip_pin_inline_media(html_content)
    body_anchor = text_anchor(html_body)
    if not body_anchor:
        raise RuntimeError("pin 正文为空")
    image_list = list(images)
    topic_list = [t for t in (topics or []) if t]

    data: dict[str, Any] = {
        "publish": {"traceId": ""},
        "view_permission": "all",
        "publisher": "pc",
        "hybrid": {"html": html_body, "textLength": text_length(html_body)},
        "draft": {"disabled": 1},
        "title": {"title": title},
    }
    if topic_list:
        data["topic"] = {
            "topics": [{"topic_id": "", "topic_name": f"#{name}#"} for name in topic_list]
        }
    if image_list:
        data["media"] = {
            "medias": [
                {
                    "image": {
                        "url": item["url"],
                        "originalUrl": item["url"],
                        "width": item.get("width", 0),
                        "height": item.get("height", 0),
                    }
                }
                for item in image_list
            ]
        }

    existing_id = str(draft_id) if draft_id else None
    if existing_id:
        print(f"[pin] 覆盖模式：指定 content_id={existing_id}", flush=True)
    if not existing_id:
        for item in list_pin_drafts(headers):
            blob = json.dumps(item, ensure_ascii=False)
            if title in blob:
                existing_id = _recursive_find(item, {"content_id", "contentId", "id"})
                if existing_id:
                    break
    if existing_id and not allow_overwrite:
        raise RuntimeError(
            f"发现同标题想法草稿 content_id={existing_id}，未获 allow_overwrite，停止覆盖"
        )
    if existing_id:
        data["draft"]["id"] = str(existing_id)

    wait_for_write_slot(
        min_interval, state_file=state_file, kind="pin",
        max_per_day=None if draft_id else max_pins_per_day,
    )
    r = requests.post(PIN_DRAFT_URL, headers=headers,
                      json={"action": "pin", "data": data}, timeout=60)
    if r.status_code >= 400:
        raise RuntimeError(f"想法草稿写入失败: HTTP {r.status_code} {r.text[:300]}")
    payload = _read_json(r, "想法草稿写入")
    mark_write("pin", state_file=state_file)
    content_id = _recursive_find(payload, {"contentId", "content_id"}) or existing_id
    if not content_id:
        raise RuntimeError("想法草稿写入响应未返回 contentId")

    detail = get_pin_draft(headers, str(content_id))
    detail_blob = json.dumps(detail, ensure_ascii=False)
    returned_raw = _pin_item_text(detail)
    returned_plain = re.sub(r"\s+", "", plain_text(returned_raw or detail_blob))
    stats = {
        "anchor_ok": body_anchor[:50] in returned_plain,
        "images_returned": sum(
            1 for item in image_list if item.get("url") and item["url"] in detail_blob
        ),
        "images_expected": len(image_list),
        "topics_returned": sum(1 for t in topic_list if f"#{t}#" in detail_blob or t in detail_blob),
        "topics_expected": len(topic_list),
    }
    if not stats["anchor_ok"]:
        raise DraftVerifyError("想法草稿回读验收失败：正文锚点未找到", stats)
    if image_list and stats["images_returned"] != len(image_list):
        raise DraftVerifyError(
            f"想法草稿回读验收失败：图片 {stats['images_returned']}/{len(image_list)} 张匹配",
            stats,
        )
    if topic_list and stats["topics_returned"] != len(topic_list):
        raise DraftVerifyError(
            f"想法草稿回读验收失败：tag {stats['topics_returned']}/{len(topic_list)} 个匹配",
            stats,
        )
    return {
        "status": "DRAFT_SAVED",
        "kind": "pin",
        "content_id": str(content_id),
        "title": title,
        "endpoint": PIN_DRAFT_URL,
        "http_status": r.status_code,
        "text_length": text_length(html_body),
        "stripped_inline_figures": stripped,
        **stats,
        "publish_called": False,
    }
