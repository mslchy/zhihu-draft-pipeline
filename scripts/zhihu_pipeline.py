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
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable

import requests

try:  # POSIX advisory file lock; falls back to no-op on platforms without fcntl
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore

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


def text_anchors(fragment: str, length: int = 60) -> list[str]:
    """Head / middle / tail anchors of the plain text (deduped, non-empty).

    Checking only the head passes when the server truncates the tail; checking
    all three catches truncation and major body loss.
    """
    compact = re.sub(r"\s+", "", plain_text(fragment)).strip()
    if not compact:
        return []
    if len(compact) <= length * 2:
        return [compact]
    mid = max(0, (len(compact) - length) // 2)
    tail = compact[-length:]
    anchors: list[str] = []
    for piece in (compact[:length], compact[mid:mid + length], tail):
        if piece and piece not in anchors:
            anchors.append(piece)
    return anchors


def body_signature(fragment: str) -> str:
    """Punctuation/emoji/whitespace-insensitive signature for dedupe matches."""
    compact = re.sub(r"[^\w]+", "", plain_text(fragment or ""), flags=re.UNICODE)
    return compact.lower()


def normalize_title(title: str) -> str:
    return re.sub(r"\s+", "", title or "").strip()


def normalize_topic(name: str) -> str:
    return (name or "").strip().strip("#").strip()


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


@contextmanager
def _state_lock(state_file: str | os.PathLike[str] | None = None):
    """Serialise state read-modify-write across processes (advisory flock)."""
    path = _state_path(state_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    with open(lock_path, "a+", encoding="utf-8") as fh:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _load_state(state_file: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Load state; a missing file is empty, a CORRUPT file stops writes."""
    path = _state_path(state_file)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RuntimeError(
            f"限频状态文件损坏，停止写入以避免绕过预算: {path} ({exc})"
        ) from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"限频状态文件格式异常（非对象），停止写入: {path}")
    return data


def _save_state(state: dict[str, Any], state_file: str | os.PathLike[str] | None = None) -> None:
    path = _state_path(state_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _today() -> str:
    return datetime.now(TZ_SHANGHAI).strftime("%Y-%m-%d")


def _prune_writes(writes: dict[str, Any]) -> dict[str, Any]:
    cutoff = (datetime.now(TZ_SHANGHAI) - timedelta(days=7)).strftime("%Y-%m-%d")
    return {d: v for d, v in writes.items() if d >= cutoff}


def _usage_today(state: dict[str, Any], kind: str) -> int:
    """Daily budget counts write ATTEMPTS (incl. failed/blocked), not successes."""
    attempts = state.get("attempts", {}).get(_today(), {}).get(kind, 0)
    writes = state.get("writes", {}).get(_today(), {}).get(kind, 0)
    return int(max(attempts or 0, writes or 0))


def _check_pause(state: dict[str, Any]) -> None:
    paused = state.get("paused")
    if isinstance(paused, dict):
        until = float(paused.get("until", 0) or 0)
        if until > time.time():
            when = datetime.fromtimestamp(until, TZ_SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")
            raise RuntimeError(
                f"端点处于风控暂停期（至 {when}）：{paused.get('reason', '')}；"
                "请人工确认后再清空 paused 状态，禁止自动重试"
            )


def record_write_pause(
    reason: str,
    *,
    hours: float = 6.0,
    state_file: str | os.PathLike[str] | None = None,
) -> None:
    """Persist a pause so follow-up runs stop hitting a risk-controlled endpoint."""
    with _state_lock(state_file):
        state = _load_state(state_file)
        state["paused"] = {
            "until": time.time() + hours * 3600,
            "reason": reason,
            "set_at": datetime.now(TZ_SHANGHAI).isoformat(timespec="seconds"),
        }
        _save_state(state, state_file)


def clear_write_pause(state_file: str | os.PathLike[str] | None = None) -> None:
    with _state_lock(state_file):
        state = _load_state(state_file)
        state.pop("paused", None)
        _save_state(state, state_file)


def precheck_write(
    kind: str,
    max_per_day: int | None = None,
    *,
    state_file: str | os.PathLike[str] | None = None,
) -> None:
    """Fail fast on pause / exhausted budget BEFORE any network read or write."""
    with _state_lock(state_file):
        state = _load_state(state_file)
        _check_pause(state)
        if max_per_day is not None:
            used = _usage_today(state, kind)
            if used >= max_per_day:
                raise RuntimeError(
                    f"今日 {kind} 草稿写入已达上限 {used}/{max_per_day}，停止写入（防止端点风控）"
                )


def reserve_write_slot(
    min_interval: float = 60.0,
    *,
    state_file: str | os.PathLike[str] | None = None,
    kind: str = "any",
    max_per_day: int | None = None,
) -> float:
    """Atomically wait for the interval, check the daily budget, and COUNT this attempt.

    Counting before the network call means:
      - failed/timeout writes still consume budget (they hit the endpoint);
      - two concurrent processes cannot both take the last slot;
      - a crash after reserving never under-counts.
    """
    slept = 0.0
    while True:
        with _state_lock(state_file):
            state = _load_state(state_file)
            _check_pause(state)
            if max_per_day is not None:
                used = _usage_today(state, kind)
                if used >= max_per_day:
                    raise RuntimeError(
                        f"今日 {kind} 草稿写入已达上限 {used}/{max_per_day}，停止写入（防止端点风控）"
                    )
            last = float(state.get("last_write_at", 0) or 0)
            wait = last + min_interval - time.time()
            if wait <= 0:
                attempts = state.get("attempts") if isinstance(state.get("attempts"), dict) else {}
                day = attempts.get(_today()) if isinstance(attempts.get(_today()), dict) else {}
                day[kind] = int(day.get(kind, 0)) + 1
                attempts[_today()] = day
                state["attempts"] = _prune_writes(attempts)
                state["last_write_at"] = time.time()
                _save_state(state, state_file)
                return slept
        print(f"[rate-limit] sleeping {wait:.1f}s (min interval {min_interval}s)")
        time.sleep(wait)
        slept += wait


def wait_for_write_slot(
    min_interval: float = 60.0,
    *,
    state_file: str | os.PathLike[str] | None = None,
    kind: str = "any",
    max_per_day: int | None = None,
) -> float:
    """Check pause/budget and sleep for the interval WITHOUT consuming budget.

    Kept for callers/tests that only probe the guard; writers use
    `reserve_write_slot` (atomic check + attempt count) instead.
    """
    with _state_lock(state_file):
        state = _load_state(state_file)
        _check_pause(state)
        if max_per_day is not None:
            used = _usage_today(state, kind)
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
    """Record a successful write; keeps `attempts >= writes` for budget math."""
    with _state_lock(state_file):
        state = _load_state(state_file)
        now = time.time()
        writes = state.get("writes") if isinstance(state.get("writes"), dict) else {}
        attempts = state.get("attempts") if isinstance(state.get("attempts"), dict) else {}
        day = writes.get(_today()) if isinstance(writes.get(_today()), dict) else {}
        day[kind] = int(day.get(kind, 0)) + 1
        writes[_today()] = day
        att_day = attempts.get(_today()) if isinstance(attempts.get(_today()), dict) else {}
        att_day[kind] = max(int(att_day.get(kind, 0)), day[kind])
        attempts[_today()] = att_day
        state.update({
            "last_write_at": max(float(state.get("last_write_at", 0) or 0), now),
            "writes": _prune_writes(writes),
            "attempts": _prune_writes(attempts),
        })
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


def _marker_is_standalone(html_content: str, marker: str) -> bool:
    """True only when every occurrence of `marker` occupies its own line."""
    lines = html_content.splitlines()
    found = False
    for line in lines:
        if marker not in line:
            continue
        found = True
        if line.strip() != marker:
            return False
    return found


def validate_image_markers(
    html_content: str,
    image_names: Iterable[str],
    *,
    append_unmarked: bool = False,
) -> list[str]:
    """Local preflight (no network): enforce the <!--ZH_IMAGE:file--> contract.

    Rules:
      - every marker must occupy its own line (never inside a tag/attribute);
      - marker names must match the supplied image basenames exactly, 1:1;
      - no duplicate markers, no duplicate image basenames;
      - markers present without images -> error (catches forgotten --image);
      - images present without markers -> error unless append_unmarked=True.
    Returns the marker filename list in document order.
    """
    names = [str(n) for n in image_names]
    dup_files = sorted({n for n in names if names.count(n) > 1})
    if dup_files:
        raise RuntimeError(f"图片文件名重复，无法与标记一一对应: {dup_files}")

    markers = ZH_IMAGE_MARKER_RE.findall(html_content)
    if markers:
        # markers that are not on a standalone line (e.g. embedded in an attribute)
        for name in sorted(set(markers)):
            marker = f"<!--ZH_IMAGE:{name}-->"
            if not _marker_is_standalone(html_content, marker):
                raise RuntimeError(
                    f"图片标记必须独占一行（不得嵌入标签/属性）: {marker}"
                )
        # occurrences beyond the regex findall (e.g. malformed markers)
        raw_count = html_content.count("<!--ZH_IMAGE:")
        if raw_count != len(markers):
            raise RuntimeError(
                f"存在格式不完整的图片标记（<!--ZH_IMAGE: 出现 {raw_count} 次，"
                f"规范匹配 {len(markers)} 次）"
            )
        dup_markers = sorted({m for m in markers if markers.count(m) > 1})
        if dup_markers:
            raise RuntimeError(f"图片标记重复出现: {dup_markers}")

    marker_set, name_set = set(markers), set(names)
    missing_images = [m for m in markers if m not in name_set]
    if missing_images:
        raise RuntimeError(
            f"HTML 中的图片标记没有对应 --image 文件: {missing_images}；"
            "请用 --image 传入同名文件"
        )
    unused_images = [n for n in names if n not in marker_set]
    if unused_images and not append_unmarked:
        raise RuntimeError(
            f"图片没有在 HTML 中找到 <!--ZH_IMAGE:名称--> 标记: {unused_images}；"
            "请把标记放在独立行，或显式 append_unmarked=True"
        )
    return markers


def extract_html_images(html_content: str) -> dict[str, Any]:
    """Images already present in the final HTML (e.g. direct picx URL fallback)."""
    hashes = v2_hashes(html_content)
    srcs = re.findall(r"<img\b[^>]*\bsrc=[\"']([^\"']+)[\"']", html_content, flags=re.I)
    return {
        "figures": html_content.count("<figure"),
        "img_tags": len(re.findall(r"<img\b", html_content, flags=re.I)),
        "hashes": sorted(hashes),
        "srcs": srcs,
    }


def replace_image_markers(
    html_content: str,
    uploaded: Iterable[dict[str, Any]],
    *,
    append_unmarked: bool = False,
) -> str:
    """Replace `<!--ZH_IMAGE:file.png-->` markers (own line) with <figure> blocks.

    Validation happens before any replacement; unresolved markers or unplaced
    images raise instead of silently dumping figures at the tail.
    """
    uploaded = list(uploaded)
    markers = validate_image_markers(
        html_content, [it["file"] for it in uploaded], append_unmarked=append_unmarked
    )
    result = html_content
    for item in uploaded:
        marker = f"<!--ZH_IMAGE:{item['file']}-->"
        if item["file"] in markers:
            result = result.replace(marker, figure_html(item))

    leftover = ZH_IMAGE_MARKER_RE.findall(result)
    if leftover:
        raise RuntimeError(
            f"HTML 中仍有未匹配的图片标记: {leftover}；请用 --image 传入同名文件"
        )

    if append_unmarked:
        unused = [it["file"] for it in uploaded if it["file"] not in markers]
        if unused:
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
    expected_md5s: Iterable[str] = (),
    *,
    expected_figures: int | None = None,
    forbid_keywords: Iterable[str] = (),
) -> dict[str, Any]:
    returned_plain = re.sub(r"\s+", "", plain_text(returned))
    anchors = text_anchors(html_content)
    missing_anchors = [a for a in anchors if a not in returned_plain]
    anchors_ok = bool(anchors) and not missing_anchors

    html_imgs = extract_html_images(html_content)
    expected_hashes = set(expected_md5s) | set(html_imgs["hashes"])
    returned_hashes = v2_hashes(returned)
    matched = sorted(h for h in expected_hashes if h in returned_hashes)
    expected_fig = expected_figures if expected_figures is not None else html_imgs["figures"]
    figures_returned = returned.count("<figure")
    expected_text = text_length(html_content)
    returned_text = len(returned_plain)
    length_ok = returned_text >= max(1, int(expected_text * 0.9) - 10) if expected_text else True
    stats = {
        **html_stats(returned),
        "anchors_ok": anchors_ok,
        "missing_anchors": missing_anchors,
        "figures_expected": expected_fig,
        "figures_returned": figures_returned,
        "images_expected": len(expected_hashes),
        "images_returned": len(matched),
        "missing_hashes": sorted(expected_hashes - returned_hashes),
        "images_returned_total_tags": len(re.findall(r"<img\b", returned, flags=re.I)),
        "text_length_expected": expected_text,
        "text_length_returned": returned_text,
        "length_ok": length_ok,
    }
    for kw in forbid_keywords:
        if kw and kw in plain_text(returned):
            stats.setdefault("forbidden_hits", []).append(kw)
    if not anchors_ok:
        raise DraftVerifyError(
            f"回答草稿回读验收失败：正文首/中/尾锚点缺失 {len(missing_anchors)} 个", stats
        )
    if figures_returned != expected_fig:
        raise DraftVerifyError(
            f"回答草稿回读验收失败：figure 数 {figures_returned} != 期望 {expected_fig}"
            "（缺图或重试叠图）",
            stats,
        )
    if expected_hashes and len(matched) != len(expected_hashes):
        raise DraftVerifyError(
            f"回答草稿回读验收失败：图片 {len(matched)}/{len(expected_hashes)} 张按 v2-hash 匹配",
            stats,
        )
    if not length_ok:
        raise DraftVerifyError(
            f"回答草稿回读验收失败：正文长度 {returned_text} 明显短于提交 {expected_text}",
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
    expected_figures: int | None = None,
    forbid_keywords: Iterable[str] = (),
    readback_attempts: int = 3,
) -> dict[str, Any]:
    """Write an HTML answer draft and verify it by read-back. Draft-only.

    Verification checks the FINAL html: figure count, v2 hashes of every <img>
    already in the HTML (direct URL fallback included), head/mid/tail anchors
    and body length. method: POST or PUT (configure once; never auto-fallthrough
    after an error — a timeout may mean Zhihu already accepted the write).
    """
    method = method.upper()
    if method not in {"POST", "PUT"}:
        raise ValueError("method must be POST or PUT")
    url = ANSWER_DRAFT_URL.format(qid=qid)
    assert_draft_only(url)

    html_imgs = extract_html_images(html_content)
    if html_imgs["img_tags"] > html_imgs["figures"]:
        raise RuntimeError(
            "正文中的 <img> 必须全部包在 <figure class=\"image\"> 内，否则无法做图数验收"
        )
    precheck_write("answer", state_file=state_file)

    existing = preflight_answer_draft(headers, qid)
    if existing.strip() and not allow_overwrite:
        raise RuntimeError(
            f"draft for question {qid} is non-empty ({len(existing)} chars); "
            "pass allow_overwrite=True to replace it intentionally"
        )

    reserve_write_slot(min_interval, state_file=state_file, kind="answer")
    r = requests.request(method, url, headers=headers, json={"content": html_content}, timeout=60)
    if r.status_code >= 400:
        raise RuntimeError(f"回答草稿写入失败: {method} HTTP {r.status_code} {r.text[:200]}")
    mark_write("answer", state_file=state_file)

    expected = list(expected_md5s)
    last_err: Exception | None = None
    for attempt in range(max(1, readback_attempts)):
        g = requests.get(url, headers=headers, timeout=60)
        if g.status_code != 200:
            last_err = DraftVerifyError(
                f"回答草稿回读 HTTP {g.status_code}", {"http_status": g.status_code}
            )
            if attempt + 1 < readback_attempts:
                time.sleep(2)
            continue
        returned = extract_answer_content(_read_json(g, "回答草稿回读")) if g.content else ""
        try:
            stats = _verify_answer_readback(
                returned, html_content, expected,
                expected_figures=expected_figures,
                forbid_keywords=forbid_keywords,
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
    assert last_err is not None
    if isinstance(last_err, DraftVerifyError):
        last_err.stats.setdefault("qid", str(qid))
        last_err.stats.setdefault("draft_written", True)
        raise last_err
    raise RuntimeError(
        f"回答草稿回读失败（稿件已写入，qid={qid}，请人工核验，禁止盲目重写）: {last_err}"
    ) from last_err


def clear_answer_draft(
    headers: dict[str, str],
    qid: str,
    *,
    method: str = "PUT",
    min_interval: float = 60.0,
    state_file: str | os.PathLike[str] | None = None,
    keep_text: bool = True,
    snapshot_path: str | os.PathLike[str] | None = None,
    readback_attempts: int = 3,
) -> dict[str, Any]:
    """Remove figures from an answer draft while keeping its text (default).

    Our October practice: write the text-only body first, confirm old figures
    are gone, then write the clean HTML+figure version. `keep_text=False` wipes
    the draft to empty (PUT {"content": ""}) and requires the same verification.
    Read-back HTTP failures NEVER report CLEARED. Saves an optional snapshot.
    """
    method = method.upper()
    url = ANSWER_DRAFT_URL.format(qid=qid)
    assert_draft_only(url)
    precheck_write("answer", state_file=state_file)
    existing = preflight_answer_draft(headers, qid)
    if snapshot_path:
        snap = Path(snapshot_path)
        snap.parent.mkdir(parents=True, exist_ok=True)
        snap.write_text(json.dumps({
            "qid": str(qid),
            "snapshot_at": datetime.now(TZ_SHANGHAI).isoformat(timespec="seconds"),
            "snapshot_html": existing,
        }, ensure_ascii=False, indent=2), encoding="utf-8")

    if keep_text:
        body = re.sub(r"<figure[^>]*>.*?</figure>", "", existing, flags=re.S | re.I)
        body = re.sub(r"<img\b[^>]*/?>", "", body, flags=re.I)
        body = re.sub(r"\n{3,}", "\n\n", body).strip()
        expected_anchor = text_anchor(body)
    else:
        body = ""
        expected_anchor = ""

    reserve_write_slot(min_interval, state_file=state_file, kind="answer")
    r = requests.request(method, url, headers=headers, json={"content": body}, timeout=60)
    if r.status_code >= 400:
        raise RuntimeError(f"清稿写入失败: {method} HTTP {r.status_code} {r.text[:200]}")
    mark_write("answer", state_file=state_file)

    last_err: Exception | None = None
    for attempt in range(max(1, readback_attempts)):
        g = requests.get(url, headers=headers, timeout=60)
        if g.status_code != 200:
            last_err = RuntimeError(f"清稿后回读失败: HTTP {g.status_code}（不得视为已清空）")
            if attempt + 1 < readback_attempts:
                time.sleep(2)
            continue
        returned = extract_answer_content(_read_json(g, "回答草稿回读")) if g.content else ""
        figures = returned.count("<figure")
        returned_plain = re.sub(r"\s+", "", plain_text(returned))
        if figures:
            last_err = RuntimeError(f"清稿后回读仍有 {figures} 个 figure，未清干净")
        elif expected_anchor and expected_anchor not in returned_plain:
            last_err = RuntimeError("清稿后回读未找到保留下来的正文锚点")
        elif keep_text and text_length(body) and len(returned_plain) < int(text_length(body) * 0.9) - 10:
            last_err = RuntimeError("清稿后回读正文变短，疑似正文丢失")
        else:
            return {
                "status": "CLEARED",
                "kind": "answer",
                "qid": str(qid),
                "method": method,
                "figures": figures,
                "kept_text": bool(keep_text and text_length(body)),
                "returned_chars": len(returned),
                "snapshot_saved": bool(snapshot_path),
                "publish_called": False,
            }
        if attempt + 1 < readback_attempts:
            time.sleep(2)
    assert last_err is not None
    raise last_err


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


def _is_pin_risk_response(status_code: int, text: str) -> bool:
    """Detect the pin endpoint's risk-control responses (403 / 429 / code 10002)."""
    if status_code in (403, 429):
        return True
    return bool(re.search(r'"code"\s*:\s*(?:10002|10000|2000)\b', text or ""))


def _pin_find_values(obj: Any, keys: set[str], *, depth: int = 0, out: list[Any] | None = None) -> list[Any]:
    if out is None:
        out = []
    if depth > 10:
        return out
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in keys:
                out.append(value)
            _pin_find_values(value, keys, depth=depth + 1, out=out)
    elif isinstance(obj, list):
        for value in obj:
            _pin_find_values(value, keys, depth=depth + 1, out=out)
    return out


def _first_str(values: Iterable[Any]) -> str:
    for value in values:
        if isinstance(value, (str, int)) and str(value).strip():
            return str(value)
    return ""


def pin_detail_fields(detail: Any) -> dict[str, Any]:
    """Extract structured fields from a pin draft list item / detail payload."""
    content_id = _first_str(_pin_find_values(detail, {"contentId", "content_id"}))
    if not content_id:
        for draft_val in _pin_find_values(detail, {"draft"}):
            if isinstance(draft_val, dict) and draft_val.get("id"):
                content_id = str(draft_val["id"])
                break

    title = ""
    for value in _pin_find_values(detail, {"title"}):
        if isinstance(value, str) and value.strip():
            title = value.strip()
            break
        if isinstance(value, dict):
            inner = value.get("title") or value.get("name")
            if isinstance(inner, str) and inner.strip():
                title = inner.strip()
                break

    body_html = ""
    for key in ("hybrid", "html", "content", "own_text", "text"):
        for value in _pin_find_values(detail, {key}):
            if isinstance(value, str) and value.strip():
                body_html = value
                break
            if isinstance(value, dict):
                for inner_key in ("html", "content", "text"):
                    inner = value.get(inner_key)
                    if isinstance(inner, str) and inner.strip():
                        body_html = inner
                        break
                if body_html:
                    break
        if body_html:
            break

    topics: list[str] = []
    for value in _pin_find_values(detail, {"topics"}):
        if not isinstance(value, list):
            continue
        for entry in value:
            name = ""
            if isinstance(entry, str):
                name = entry
            elif isinstance(entry, dict):
                for k in ("topic_name", "name", "title", "topicName"):
                    if isinstance(entry.get(k), str) and entry[k].strip():
                        name = entry[k]
                        break
            name = normalize_topic(name)
            if name and name not in topics:
                topics.append(name)

    media_urls: list[str] = []
    for value in _pin_find_values(detail, {"medias", "media"}):
        entries = value if isinstance(value, list) else ([value] if isinstance(value, dict) else [])
        for entry in entries:
            url = ""
            if isinstance(entry, str):
                url = entry
            elif isinstance(entry, dict):
                image = entry.get("image")
                if isinstance(image, dict):
                    url = image.get("url") or image.get("originalUrl") or image.get("original_url") or ""
                url = url or entry.get("url") or entry.get("originalUrl") or entry.get("original_url") or ""
            url = str(url).strip()
            if url and url not in media_urls:
                media_urls.append(url)

    return {
        "content_id": content_id,
        "title": title,
        "html": body_html,
        "topics": topics,
        "media_urls": media_urls,
    }


def _image_expected(item: dict[str, Any] | str) -> dict[str, str]:
    if isinstance(item, str):
        urls, md5 = [item], ""
    else:
        urls = [str(item.get("url", ""))]
        md5 = str(item.get("md5", ""))
    if not md5:
        hashes = v2_hashes(" ".join(urls))
        md5 = sorted(hashes)[0] if hashes else ""
    return {"url": urls[0], "md5": md5}


def _verify_pin_readback(
    detail: Any,
    *,
    expected_content_id: str,
    expected_title: str,
    expected_body: str,
    expected_topics: list[str],
    expected_images: list[dict[str, Any]],
    forbid_keywords: Iterable[str] = (),
) -> dict[str, Any]:
    fields = pin_detail_fields(detail)
    id_ok = str(fields["content_id"]) == str(expected_content_id)
    title_ok = normalize_title(fields["title"]) == normalize_title(expected_title)
    returned_plain = re.sub(r"\s+", "", plain_text(fields["html"]))
    anchors = text_anchors(expected_body)
    missing_anchors = [a for a in anchors if a not in returned_plain]
    anchors_ok = bool(anchors) and not missing_anchors
    expected_text = text_length(expected_body)
    length_ok = len(returned_plain) >= max(1, int(expected_text * 0.9) - 10) if expected_text else True

    returned_topics = [normalize_topic(t) for t in fields["topics"]]
    expected_topic_set = {normalize_topic(t) for t in expected_topics if normalize_topic(t)}
    returned_topic_set = set(returned_topics)
    topics_missing = sorted(expected_topic_set - returned_topic_set)
    topics_extra = sorted(returned_topic_set - expected_topic_set)

    exp_images = [_image_expected(it) for it in expected_images]
    exp_hashes = sorted({img["md5"] for img in exp_images if img["md5"]})
    returned_hashes = v2_hashes(" ".join(fields["media_urls"]))
    matched = [h for h in exp_hashes if h in returned_hashes]
    if exp_hashes:
        images_ok = len(matched) == len(exp_hashes) and len(fields["media_urls"]) == len(exp_images)
    else:
        returned_url_set = set(fields["media_urls"])
        images_ok = all(not img["url"] or img["url"] in returned_url_set for img in exp_images) \
            and len(fields["media_urls"]) == len(exp_images)

    stats = {
        "content_id_returned": fields["content_id"],
        "content_id_ok": id_ok,
        "title_ok": title_ok,
        "title_returned": fields["title"],
        "anchors_ok": anchors_ok,
        "missing_anchors": missing_anchors,
        "text_length_expected": expected_text,
        "text_length_returned": len(returned_plain),
        "length_ok": length_ok,
        "images_expected": len(exp_images),
        "images_returned": len(matched) if exp_hashes else len(fields["media_urls"]),
        "media_urls_returned": len(fields["media_urls"]),
        "missing_image_hashes": sorted(set(exp_hashes) - returned_hashes),
        "images_ok": images_ok,
        "topics_expected": len(expected_topic_set),
        "topics_returned": len(returned_topic_set),
        "topics_missing": topics_missing,
        "topics_extra": topics_extra,
        "topics_ok": not topics_missing and not topics_extra,
    }
    for kw in forbid_keywords:
        if kw and kw in plain_text(fields["html"]):
            stats.setdefault("forbidden_hits", []).append(kw)

    if not id_ok:
        raise DraftVerifyError(
            f"想法草稿回读验收失败：content_id {fields['content_id']!r} != 期望 {expected_content_id!r}",
            stats,
        )
    if not title_ok:
        raise DraftVerifyError(
            f"想法草稿回读验收失败：标题 {fields['title']!r} != 期望 {expected_title!r}", stats
        )
    if not anchors_ok:
        raise DraftVerifyError(
            f"想法草稿回读验收失败：正文首/中/尾锚点缺失 {len(missing_anchors)} 个", stats
        )
    if not length_ok:
        raise DraftVerifyError("想法草稿回读验收失败：正文长度明显短于提交", stats)
    if not images_ok:
        raise DraftVerifyError(
            f"想法草稿回读验收失败：图片匹配 {stats['images_returned']}/{len(exp_images)}，"
            f"回读附件 {len(fields['media_urls'])} 个",
            stats,
        )
    if not stats["topics_ok"]:
        raise DraftVerifyError(
            f"想法草稿回读验收失败：话题缺失 {topics_missing} / 多余 {topics_extra}", stats
        )
    if stats.get("forbidden_hits"):
        raise DraftVerifyError(
            f"想法草稿回读验收失败：旧稿关键词残留 {stats['forbidden_hits']}", stats
        )
    return stats


def delete_pin_draft(
    headers: dict[str, str],
    content_id: str,
    *,
    min_interval: float = 60.0,
    max_pins_per_day: int = 2,
    state_file: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Soft-delete a pin draft (DELETE method is 405; POST with deleted=1 works).

    Counted against the same daily pin budget as writes (it hits the endpoint).
    """
    assert_draft_only(PIN_DRAFT_URL)
    body = {
        "action": "pin",
        "data": {"draft": {"id": str(content_id)}, "disabled": 1, "deleted": 1},
    }
    reserve_write_slot(min_interval, state_file=state_file, kind="pin",
                       max_per_day=max_pins_per_day)
    r = requests.post(PIN_DRAFT_URL, headers=headers, json=body, timeout=30)
    if r.status_code >= 400:
        if _is_pin_risk_response(r.status_code, r.text):
            record_write_pause(f"pin 删除 HTTP {r.status_code} {r.text[:120]}", state_file=state_file)
        raise RuntimeError(f"想法草稿删除失败: HTTP {r.status_code} {r.text[:200]}")
    if _is_pin_risk_response(r.status_code, r.text):
        record_write_pause(f"pin 删除风控响应 {r.text[:120]}", state_file=state_file)
        raise RuntimeError(f"想法草稿删除被风控: {r.text[:200]}")
    mark_write("pin", state_file=state_file)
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


def _pin_find_existing(
    headers: dict[str, str], title: str, body_html: str
) -> tuple[str | None, str]:
    """Exact-title match first, then punctuation-insensitive body signature.

    Substring matching over the whole JSON blob is NOT used: it can bind a
    short title to longer unrelated drafts, or match text inside a body.
    Ambiguous matches stop instead of guessing.
    """
    items = list_pin_drafts(headers)
    norm_title = normalize_title(title)
    title_hits: list[str] = []
    for item in items:
        fields = pin_detail_fields(item)
        if fields["content_id"] and normalize_title(fields["title"]) == norm_title:
            title_hits.append(fields["content_id"])
    if len(title_hits) > 1:
        raise RuntimeError(
            f"发现 {len(title_hits)} 篇同标题想法草稿 {sorted(title_hits)}，"
            "无法确定覆盖对象；请显式传 draft_id/content_id"
        )
    if title_hits:
        return title_hits[0], "title"

    signature = body_signature(body_html)
    if len(signature) >= 20:
        body_hits: list[str] = []
        for item in items:
            fields = pin_detail_fields(item)
            if fields["content_id"] and body_signature(fields["html"]) == signature:
                body_hits.append(fields["content_id"])
        if len(body_hits) > 1:
            raise RuntimeError(
                f"发现 {len(body_hits)} 篇正文相同的想法草稿 {sorted(body_hits)}，"
                "无法确定覆盖对象；请显式传 draft_id/content_id"
            )
        if body_hits:
            return body_hits[0], "body"
    return None, ""


def push_pin_draft(
    headers: dict[str, str],
    title: str,
    html_content: str,
    *,
    topics: Iterable[str] | None = None,
    images: Iterable[dict[str, Any]] | None = None,
    draft_id: str | None = None,
    allow_overwrite: bool = False,
    min_interval: float = 60.0,
    max_pins_per_day: int = 2,
    state_file: str | os.PathLike[str] | None = None,
    snapshot_path: str | os.PathLike[str] | None = None,
    forbid_keywords: Iterable[str] = (),
) -> dict[str, Any]:
    """Create/update a pin (想法) draft via api.zhihu.com/content/drafts.

    - `topics=None` / `images=None` mean "not specified": on an update the
      existing draft's topics/images are PRESERVED; pass `[]` to clear them.
    - Updates are full replacement; the existing detail is fetched first and
      merged, and an optional snapshot is written before overwriting.
    - Daily pin budget counts every write attempt (create, update, delete);
      risk responses persist a pause marker so the next run stops.
    - Publish is NOT possible through this library (publish endpoint is risk
      controlled: code 10000/2000). Publish manually in the app.
    """
    if not title or not title.strip():
        raise RuntimeError("pin 必须提供非空 title")
    assert_draft_only(PIN_DRAFT_URL)
    precheck_write("pin", max_pins_per_day, state_file=state_file)

    html_body, stripped = _strip_pin_inline_media(html_content)
    if not text_anchor(html_body):
        raise RuntimeError("pin 正文为空")

    topics_specified = topics is not None
    images_specified = images is not None
    topics_eff = [normalize_topic(t) for t in (topics or []) if normalize_topic(t)]
    images_eff: list[dict[str, Any]] = list(images or [])

    existing_id = str(draft_id) if draft_id else None
    dedupe_mode = "explicit" if existing_id else ""
    if not existing_id:
        existing_id, dedupe_mode = _pin_find_existing(headers, title, html_body)
    if existing_id and not allow_overwrite:
        raise RuntimeError(
            f"发现已有想法草稿 content_id={existing_id}（匹配方式: {dedupe_mode}），"
            "未获 allow_overwrite，停止覆盖"
        )

    if existing_id:
        print(f"[pin] 覆盖模式：content_id={existing_id} ({dedupe_mode})", flush=True)
        detail_before = get_pin_draft(headers, existing_id)
        before_fields = pin_detail_fields(detail_before)
        if snapshot_path:
            snap = Path(snapshot_path)
            snap.parent.mkdir(parents=True, exist_ok=True)
            snap.write_text(json.dumps({
                "content_id": str(existing_id),
                "snapshot_at": datetime.now(TZ_SHANGHAI).isoformat(timespec="seconds"),
                "detail": detail_before,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
        if not topics_specified:
            topics_eff = list(before_fields["topics"])
        if not images_specified:
            images_eff = [{"url": u, "md5": next(iter(v2_hashes(u)), ""), "width": 0, "height": 0}
                          for u in before_fields["media_urls"] if u]

    data: dict[str, Any] = {
        "publish": {"traceId": ""},
        "view_permission": "all",
        "publisher": "pc",
        "hybrid": {"html": html_body, "textLength": text_length(html_body)},
        "draft": {"disabled": 1},
        "title": {"title": title},
    }
    if topics_eff:
        data["topic"] = {
            "topics": [{"topic_id": "", "topic_name": f"#{name}#"} for name in topics_eff]
        }
    if images_eff:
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
                for item in images_eff
            ]
        }
    if existing_id:
        data["draft"]["id"] = str(existing_id)

    reserve_write_slot(min_interval, state_file=state_file, kind="pin",
                       max_per_day=max_pins_per_day)
    r = requests.post(PIN_DRAFT_URL, headers=headers,
                      json={"action": "pin", "data": data}, timeout=60)
    if r.status_code >= 400:
        if _is_pin_risk_response(r.status_code, r.text):
            record_write_pause(
                f"pin 写入 HTTP {r.status_code} {r.text[:120]}", state_file=state_file
            )
        raise RuntimeError(f"想法草稿写入失败: HTTP {r.status_code} {r.text[:300]}")
    if _is_pin_risk_response(r.status_code, r.text):
        record_write_pause(f"pin 写入风控响应 {r.text[:120]}", state_file=state_file)
        raise RuntimeError(f"想法草稿写入被风控: {r.text[:300]}")
    payload = _read_json(r, "想法草稿写入")
    mark_write("pin", state_file=state_file)
    content_id = _recursive_find(payload, {"contentId", "content_id"}) or existing_id
    if not content_id:
        raise RuntimeError("想法草稿写入响应未返回 contentId")

    try:
        detail = get_pin_draft(headers, str(content_id))
        stats = _verify_pin_readback(
            detail,
            expected_content_id=str(content_id),
            expected_title=title,
            expected_body=html_body,
            expected_topics=topics_eff,
            expected_images=images_eff,
            forbid_keywords=forbid_keywords,
        )
    except DraftVerifyError as exc:
        exc.stats.setdefault("content_id", str(content_id))
        exc.stats.setdefault("draft_written", True)
        raise
    except Exception as exc:
        raise RuntimeError(
            f"想法草稿已写入但回读失败（content_id={content_id}，请人工核验）: {exc}"
        ) from exc
    return {
        "status": "DRAFT_SAVED",
        "kind": "pin",
        "content_id": str(content_id),
        "title": title,
        "endpoint": PIN_DRAFT_URL,
        "http_status": r.status_code,
        "text_length": text_length(html_body),
        "stripped_inline_figures": stripped,
        "dedupe_match": dedupe_mode,
        "snapshot_saved": bool(snapshot_path and existing_id),
        "topics": topics_eff,
        "images_count": len(images_eff),
        **stats,
        "publish_called": False,
    }
