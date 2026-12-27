#!/usr/bin/env python3
"""Zhihu draft CLI — answer / pin drafts, dry-run by default.

Examples:
  python3 zhihu_draft_cli.py answer --qid 123 --html-file answer.html \
      --image answer-cover.png --image answer-body.png --write-draft

  python3 zhihu_draft_cli.py pin --title '标题' --html-file pin.html \
      --topic 编程 --topic 人工智能 --image pin.png --write-draft

Only draft endpoints are touched; publish is never called.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from zhihu_pipeline import (
    DraftVerifyError,
    assert_draft_only,
    html_stats,
    load_cookies,
    make_headers,
    push_answer_draft,
    push_pin_draft,
    replace_image_markers,
    text_length,
    upload_image,
)


def _common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--html-file", required=True)
    parser.add_argument("--image", action="append", default=[])
    parser.add_argument("--report")
    parser.add_argument("--min-interval", type=float, default=60.0)
    parser.add_argument("--state-file")
    parser.add_argument("--cookie-file")
    parser.add_argument("--cookies-pattern", default="~/.camofox/profiles/*/storage-state.json")
    parser.add_argument("--write-draft", action="store_true",
                        help="执行写入；省略则仅 dry-run")
    parser.add_argument("--allow-overwrite", action="store_true")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="知乎回答/想法草稿写入器（只写草稿，不发布）")
    sub = parser.add_subparsers(dest="kind", required=True)

    ans = sub.add_parser("answer")
    ans.add_argument("--qid", required=True)
    ans.add_argument("--method", choices=("POST", "PUT"), default=os.environ.get(
        "ZHIHU_ANSWER_DRAFT_METHOD", "POST").upper())
    ans.add_argument("--expect-figures", type=int)
    ans.add_argument("--forbid-keyword", action="append", default=[])
    ans.add_argument("--append-unmarked", action="store_true")
    _common(ans)

    pin = sub.add_parser("pin")
    pin.add_argument("--title", required=True)
    pin.add_argument("--topic", action="append", default=[])
    pin.add_argument("--overwrite-id", help="指定要原地覆盖的想法草稿 content_id")
    pin.add_argument("--max-pins-per-day", type=int, default=2)
    _common(pin)
    return parser


def _write_report(path: str | None, report: dict[str, Any]) -> None:
    if path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _load_html(path_str: str) -> str:
    path = Path(path_str)
    content = path.read_text(encoding="utf-8")
    if not content.strip():
        raise RuntimeError(f"HTML 文件为空: {path}")
    return content


def _validate_images(paths: list[str]) -> list[Path]:
    result = []
    for p in paths:
        path = Path(p)
        if not path.is_file() or path.stat().st_size == 0:
            raise RuntimeError(f"图片不存在或为空: {path}")
        result.append(path)
    return result


def dispatch_answer(args: argparse.Namespace) -> dict[str, Any]:
    assert_draft_only("https://www.zhihu.com/api/v4/questions/{qid}/draft".format(qid=args.qid))
    html_content = _load_html(args.html_file)
    image_paths = _validate_images(args.image)
    report: dict[str, Any] = {
        "kind": "answer",
        "qid": str(args.qid),
        "dry_run": not args.write_draft,
        "images": len(image_paths),
        **html_stats(html_content),
        "publish_called": False,
    }
    if not args.write_draft:
        markers = html_content.count("<!--ZH_IMAGE:")
        if image_paths and not markers and not args.append_unmarked:
            raise RuntimeError(
                "HTML 中没有 <!--ZH_IMAGE:文件名--> 标记；请按标记契约插入，"
                "或显式 --append-unmarked"
            )
        report["markers"] = markers
        report["status"] = "DRY_RUN"
        return report

    cookies = load_cookies(args.cookies_pattern, cookie_file=args.cookie_file)
    headers = make_headers(cookies, qid=str(args.qid))
    uploaded = [upload_image(p, headers) for p in image_paths]
    if uploaded:
        html_content = replace_image_markers(
            html_content, uploaded, append_unmarked=args.append_unmarked
        )
    if args.expect_figures is not None and html_content.count("<figure") != args.expect_figures:
        raise RuntimeError(
            f"figure 数 {html_content.count('<figure')} != --expect-figures {args.expect_figures}"
        )
    result = push_answer_draft(
        headers,
        str(args.qid),
        html_content,
        allow_overwrite=args.allow_overwrite,
        method=args.method,
        min_interval=args.min_interval,
        state_file=args.state_file,
        expected_md5s=[u["md5"] for u in uploaded],
        forbid_keywords=args.forbid_keyword,
    )
    report.update({
        "dry_run": False,
        "images": len(uploaded),
        "uploaded": [
            {"file": u["file"], "url": u["url"], "md5": u["md5"], "reused": u.get("reused")}
            for u in uploaded
        ],
        **result,
    })
    return report


def dispatch_pin(args: argparse.Namespace) -> dict[str, Any]:
    assert_draft_only("https://api.zhihu.com/content/drafts")
    html_content = _load_html(args.html_file)
    image_paths = _validate_images(args.image)
    report: dict[str, Any] = {
        "kind": "pin",
        "title": args.title,
        "dry_run": not args.write_draft,
        "images": len(image_paths),
        "topics": args.topic,
        "text_length": text_length(html_content),
        "publish_called": False,
    }
    if not args.write_draft:
        report["status"] = "DRY_RUN"
        return report

    cookies = load_cookies(args.cookies_pattern, cookie_file=args.cookie_file)
    headers = make_headers(cookies, referer="https://www.zhihu.com/creator")
    uploaded = [upload_image(p, headers) for p in image_paths]
    result = push_pin_draft(
        headers,
        args.title,
        html_content,
        topics=args.topic,
        images=uploaded,
        draft_id=args.overwrite_id,
        allow_overwrite=args.allow_overwrite,
        min_interval=args.min_interval,
        max_pins_per_day=args.max_pins_per_day,
        state_file=args.state_file,
    )
    report.update({
        "dry_run": False,
        "images": len(uploaded),
        "uploaded": [
            {"file": u["file"], "url": u["url"], "md5": u["md5"], "reused": u.get("reused")}
            for u in uploaded
        ],
        **result,
    })
    return report


def main() -> int:
    args = build_parser().parse_args()
    try:
        result = dispatch_answer(args) if args.kind == "answer" else dispatch_pin(args)
        _write_report(args.report, result)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except DraftVerifyError as exc:
        failure = {
            "status": "VERIFY_FAILED",
            "error": str(exc),
            "verify_stats": exc.stats,
            "publish_called": False,
        }
    except Exception as exc:
        failure = {"status": "FAILED", "error": str(exc), "publish_called": False}
    _write_report(getattr(args, "report", None), failure)
    print(json.dumps(failure, ensure_ascii=False), file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
