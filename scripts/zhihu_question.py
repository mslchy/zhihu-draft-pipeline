#!/usr/bin/env python3
"""知乎提问 API（2026-12-27 版）：本地断言 → 身份预检 → dry 422 → 暂存 payload → 实建一次 → 独立 tab 回读。

默认只做预检（身份 + dry 422），**不会创建问题**。创建是公开写操作，必须显式加
`--create` 且提供 `--expect-account`（防止用错账号公开提问）。

用法（预检）：
  python3 zhihu_question.py --title "标题（≥15字，以？结尾）" --detail-file detail.txt --topic 19551275

创建（需明确授权）：
  python3 zhihu_question.py --title ... --detail-file ... --topic 19551275 \
      --expect-account "账号名" --expect-topic 人工智能 --create --out-dir ./evidence

依赖 Camofox REST（默认 http://localhost:9377，userId 用 --user-id 或 CAMOFOX_USER_ID）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

import requests

DEFAULT_BASE = os.environ.get("CAMOFOX_BASE", "http://localhost:9377")
DEFAULT_USER = os.environ.get("CAMOFOX_USER_ID", "")


def make_requester(sess: requests.Session, base: str):
    def req(method: str, path: str, body: dict | None = None):
        r = sess.request(method, base + path, json=body, timeout=120)
        r.raise_for_status()
        return r.json()
    return req


def main() -> int:
    ap = argparse.ArgumentParser(description="知乎提问创建（免签名，走 Camofox 页内 fetch）")
    ap.add_argument("--title", required=True)
    ap.add_argument("--detail")
    ap.add_argument("--detail-file")
    ap.add_argument("--topic", action="append", default=[],
                    help="话题数字 token，可多次传入（如 19551275）")
    ap.add_argument("--out-dir", default="./question-evidence")
    ap.add_argument("--feature", default=None, help="回读用描述特征词；省略则自动取描述中段 4 字")
    ap.add_argument("--base", default=DEFAULT_BASE)
    ap.add_argument("--user-id", default=DEFAULT_USER)
    ap.add_argument("--expect-account", default=os.environ.get("ZHIHU_EXPECT_ACCOUNT") or None,
                    help="期望的登录账号名；--create 时必填")
    ap.add_argument("--expect-topic", action="append", default=[],
                    help="回读应出现的话题名（--create 时逐项校验）")
    ap.add_argument("--create", action="store_true",
                    help="真正创建问题（公开写操作）；省略则只做预检，不创建")
    ap.add_argument("--dry-only", action="store_true",
                    help="兼容旧参数：等同于默认行为（只预检，不创建）")
    args = ap.parse_args()

    if not args.user_id:
        sys.exit("缺少 --user-id（或设置 CAMOFOX_USER_ID）")
    if args.create and not args.expect_account:
        sys.exit("ABORT: --create 必须同时提供 --expect-account，防止用错账号公开提问")
    if args.detail is None and not args.detail_file:
        sys.exit("需要 --detail 或 --detail-file")
    detail = args.detail if args.detail is not None else Path(args.detail_file).read_text(
        encoding="utf-8").strip()

    # ---- 本地断言（放在开 tab 之前）----
    title = args.title.strip()
    if len(title) < 15:
        sys.exit(f"标题不足 15 字: {len(title)}")
    if not (title.endswith("？") or title.endswith("?")):
        sys.exit("标题必须以问号结尾（知乎对无问号标题报错）")
    if "(AI)" in title or "（AI）" in title:
        sys.exit("发布前去掉内部赛道分类（标题里不能带 (AI)）")
    compact = "".join(detail.split())
    if not (150 <= len(compact) <= 300):
        sys.exit(f"描述（去空白）={len(compact)} 字，需 150-300")
    feature = args.feature or compact[len(compact) // 2: len(compact) // 2 + 4]

    payload = {
        "type": 0,
        "title": title,
        "topic_url_tokens": args.topic,
        "detail": detail,
        "is_anonymous": False,
    }
    out_dir = Path(args.out_dir)
    (out_dir / "03-evidence").mkdir(parents=True, exist_ok=True)

    sess = requests.Session()
    sess.headers["Connection"] = "close"
    req = make_requester(sess, args.base.rstrip("/"))
    uid = args.user_id
    tabs: list[str] = []

    def ev(tab: str, expr: str):
        o = req("POST", f"/tabs/{tab}/evaluate", {"userId": uid, "expression": expr})
        if not o.get("ok"):
            raise RuntimeError(str(o)[:400])
        v = o.get("result")
        if isinstance(v, str):
            try:
                return json.loads(v)
            except ValueError:
                return v
        return v

    def open_tab(url: str, key: str) -> str:
        key = f"{key}-{time.time_ns()}"
        t = req("POST", "/tabs", {"userId": uid, "sessionKey": key, "url": url})
        tid = t.get("tabId") or t.get("id")
        if not tid:
            raise RuntimeError(f"Camofox 未返回 tabId（requests.post 必须用 json= 传参）: {t}")
        tabs.append(tid)
        return tid

    try:
        # 1) 身份预检
        t0 = open_tab("https://www.zhihu.com/", "zh-q-create")
        time.sleep(7)
        me = ev(t0, """(async()=>{let r=await fetch('/api/v4/me',{credentials:'include',headers:{'x-requested-with':'fetch'}});let t=await r.text();let x={};try{x=JSON.parse(t)}catch(e){};return JSON.stringify({status:r.status,name:x.name,xsrf:!!document.cookie.match(/(?:^|;\\s*)_xsrf=/),host:location.host})})()""")
        print("identity:", json.dumps(me, ensure_ascii=False), flush=True)
        if me.get("status") != 200 or not me.get("name") or not me.get("xsrf"):
            sys.exit("ABORT: 登录身份未通过预检（未登录或缺少 _xsrf）")
        if args.expect_account and me.get("name") != args.expect_account:
            sys.exit(f"ABORT: 登录账号 {me.get('name')!r} != 期望 {args.expect_account!r}")

        # 2) dry：空 payload → 422 标题过短（确认端点免签名且存活）
        dry = ev(t0, """(async()=>{const xsrf=(document.cookie.match(/(?:^|;\\s*)_xsrf=([^;]+)/)||[])[1];const r=await fetch('https://www.zhihu.com/api/v4/questions',{method:'POST',credentials:'include',headers:{'Content-Type':'application/json','x-requested-with':'fetch','x-xsrfToken':decodeURIComponent(xsrf)},body:JSON.stringify({type:0,title:'',topic_url_tokens:[],detail:'',is_anonymous:false})});const raw=await r.text();return JSON.stringify({status:r.status,body:raw.slice(0,200)})})()""")
        print("dry:", json.dumps(dry, ensure_ascii=False), flush=True)
        if dry.get("status") != 422:
            sys.exit(f"DRY_UNEXPECTED: {dry}")
        if args.dry_only:
            print("DRY_OK (未创建问题)")
            return 0
        if not args.create:
            print("PREFLIGHT_OK (未创建问题；确认过审后加 --create 才创建)")
            return 0

        # 3) 暂存 payload 到 window（长中文不内插进 fetch 字符串）
        staged = ev(t0, "window.__qPayload=" + json.dumps(payload, ensure_ascii=True)
                    + "; JSON.stringify({title:window.__qPayload.title,detailLength:window.__qPayload.detail.length,topics:window.__qPayload.topic_url_tokens})")
        if staged.get("title") != title or staged.get("detailLength") != len(detail):
            sys.exit(f"暂存校验失败: {staged}")

        # 4) 实建一次
        result = ev(t0, """(async()=>{try{const xsrf=(document.cookie.match(/(?:^|;\\s*)_xsrf=([^;]+)/)||[])[1];const r=await fetch('https://www.zhihu.com/api/v4/questions',{method:'POST',credentials:'include',headers:{'Content-Type':'application/json','x-requested-with':'fetch','x-xsrfToken':decodeURIComponent(xsrf)},body:JSON.stringify(window.__qPayload)});const raw=await r.text();let d={};try{d=JSON.parse(raw)}catch(e){d={raw:raw.slice(0,300)}};return JSON.stringify({status:r.status,data:d})}catch(e){return JSON.stringify({error:String(e),outcome:'unknown'})}})()""")
        print("creation:", json.dumps(result, ensure_ascii=False)[:400], flush=True)
        (out_dir / "03-evidence" / "creation-response.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        if result.get("status") != 200 or not result.get("data", {}).get("id"):
            print("CREATE_UNCONFIRMED: 先核查（搜索标题/我的提问）再决定是否重试，禁止盲目再 POST",
                  file=sys.stderr)
            return 1
        qid = str(result["data"]["id"])
        print("QID", qid, flush=True)

        # 5) 回读：必须开独立新 tab（同 tab 重导航会读旧页）
        t1 = open_tab(f"https://www.zhihu.com/question/{qid}", "zh-q-verify")
        time.sleep(14)
        rb = ev(t1, "JSON.stringify({url:location.href,h1s:Array.from(document.querySelectorAll('h1')).map(e=>e.innerText.trim()),bodyHasTitle:document.body.innerText.includes(%s),hasFeature:document.documentElement.innerHTML.includes(%s),topics:Array.from(document.querySelectorAll('.QuestionHeader-topics a,[class*=TopicTag]')).map(e=>e.innerText.trim()).filter(Boolean).slice(0,6)})"
                % (json.dumps(title, ensure_ascii=False), json.dumps(feature, ensure_ascii=False)))
        print("readback:", json.dumps(rb, ensure_ascii=False), flush=True)
        title_ok = any(re.sub(r"\s+", "", h) == re.sub(r"\s+", "", title)
                       for h in (rb.get("h1s") or []))
        returned_topics = rb.get("topics") or []
        topics_missing = [
            t for t in args.expect_topic
            if not any(t == rt or t in rt for rt in returned_topics)
        ]
        topics_ok = not topics_missing
        ok = title_ok and bool(rb.get("hasFeature")) and topics_ok
        print("TITLE_MATCH", title_ok, "FEATURE", rb.get("hasFeature"),
              "TOPICS_MISSING", topics_missing, "QID", qid)
        (out_dir / "03-evidence" / "readback.json").write_text(
            json.dumps({"qid": qid, "feature": feature, "title_ok": title_ok,
                        "topics_missing": topics_missing, **rb},
                       ensure_ascii=False, indent=2), encoding="utf-8")
        print("URL", f"https://www.zhihu.com/question/{qid}")
        return 0 if ok else 1
    finally:
        for t in tabs:
            try:
                req("DELETE", f"/tabs/{t}?userId={uid}")
            except Exception as exc:  # noqa: BLE001
                print("close error", str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
