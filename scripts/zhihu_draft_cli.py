#!/usr/bin/env python3
"""Zhihu draft CLI — answer / pin / clear-answer, dry-run by default.

Examples:
  python3 zhihu_draft_cli.py answer --qid 123 --html-file answer.html \
      --image answer-cover.png --image answer-body.png --write-draft

  python3 zhihu_draft_cli.py pin --title '标题' --html-file pin.html \
      --topic 编程 --topic 人工智能 --image pin.png --write-draft

  python3 zhihu_draft_cli.py clear-answer --qid 123 --snapshot old.json --write-draft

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
    clear_answer_draft,
    extract_html_images,
    html_stats,
    load_cookies,
    make_headers,
    push_answer_draft,
    push_pin_draft,
    replace_image_markers,
    text_length,
    upload_image,
    validate_image_markers,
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
    pin.add_argument("--topic", action="append", default=None,
                     help="话题；省略=覆盖时保留原有话题")
    pin.add_argument("--clear-topics", action="store_true", help="显式清空话题")
    pin.add_argument("--clear-images", action="store_true", help="显式清空配图")
    pin.add_argument("--overwrite-id", help="指定要原地覆盖的想法草稿 content_id")
    pin.add_argument("--snapshot", help="覆盖前旧稿快照路径（默认写到 <report>.snapshot.json）")
    pin.add_argument("--max-pins-per-day", type=int, default=2)
    pin.add_argument("--forbid-keyword", action="append", default=[])
    _common(pin)

    clr = sub.add_parser("clear-answer", help="移除回答草稿中的图片（默认保留正文）")
    clr.add_argument("--qid", required=True)
    clr.add_argument("--method", choices=("POST", "PUT"), default=os.environ.get(
        "ZHIHU_ANSWER_DRAFT_METHOD", "PUT").upper())
    clr.add_argument("--wipe", action="store_true", help="清空整个草稿（默认仅删图保留正文）")
    clr.add_argument("--snapshot", help="清稿前快照路径")
    clr.add_argument("--report")
    clr.add_argument("--min-interval", type=float, default=60.0)
    clr.add_argument("--state-file")
    clr.add_argument("--cookie-file")
    clr.add_argument("--cookies-pattern", default="~/.camofox/profiles/*/storage-state.json")
    clr.add_argument("--write-draft", action="store_true", help="执行写入；省略则仅 dry-run")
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


def _upload_all(paths: list[Path], headers: dict[str, str]) -> list[dict[str, Any]]:
    """Upload each image in isolation: one failure does not stop the rest.

    After trying every file, raises once with the complete failure list so the
    caller never writes a draft with silently missing images.
    """
    uploaded: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []
    for path in paths:
        try:
            uploaded.append(upload_image(path, headers))
        except Exception as exc:  # isolate per-image failure
            failures.append({"file": path.name, "error": str(exc)})
            print(f"[upload-failed] {path.name}: {exc}", file=sys.stderr)
    if failures:
        raise RuntimeError(
            f"图片上传失败 {len(failures)}/{len(paths)} 张，已中止写入（其余 {len(uploaded)} 张已传）: "
            + "; ".join(f"{f['file']}={f['error']}" for f in failures)
        )
    return uploaded


def dispatch_answer(args: argparse.Namespace) -> dict[str, Any]:
    assert_draft_only("https://www.zhihu.com/api/v4/questions/{qid}/draft".format(qid=args.qid))
    html_content = _load_html(args.html_file)
    image_paths = _validate_images(args.image)
    # Local preflight BEFORE any network call: marker contract must hold in
    # dry-run and write alike (markers own line, 1:1 with image basenames).
    markers = validate_image_markers(
        html_content, [p.name for p in image_paths],
        append_unmarked=args.append_unmarked,
    )
    report: dict[str, Any] = {
        "kind": "answer",
        "qid": str(args.qid),
        "dry_run": not args.write_draft,
        "images": len(image_paths),
        "markers": len(markers),
        **html_stats(html_content),
        "publish_called": False,
    }
    if not args.write_draft:
        report["status"] = "DRY_RUN"
        return report

    cookies = load_cookies(args.cookies_pattern, cookie_file=args.cookie_file)
    headers = make_headers(cookies, qid=str(args.qid))
    uploaded = _upload_all(image_paths, headers)
    if uploaded:
        html_content = replace_image_markers(
            html_content, uploaded, append_unmarked=args.append_unmarked
        )
    html_imgs = extract_html_images(html_content)
    if html_imgs["img_tags"] > html_imgs["figures"]:
        raise RuntimeError(
            "正文中的 <img> 必须全部包在 <figure class=\"image\"> 内"
        )
    figures = html_imgs["figures"]
    if args.expect_figures is not None and figures != args.expect_figures:
        raise RuntimeError(f"figure 数 {figures} != --expect-figures {args.expect_figures}")
    expected_hashes = sorted(set(html_imgs["hashes"]) | {u["md5"] for u in uploaded})
    result = push_answer_draft(
        headers,
        str(args.qid),
        html_content,
        allow_overwrite=args.allow_overwrite,
        method=args.method,
        min_interval=args.min_interval,
        state_file=args.state_file,
        expected_md5s=expected_hashes,
        expected_figures=figures,
        forbid_keywords=args.forbid_keyword,
    )
    report.update({
        "dry_run": False,
        "images": len(uploaded),
        "figures_expected": figures,
        "uploaded": [
            {"file": u["file"], "url": u["url"], "md5": u["md5"], "reused": u.get("reused")}
            for u in uploaded
        ],
        **result,
    })
    return report


def dispatch_pin(args: argparse.Namespace) -> dict[str, Any]:
    assert_draft_only("https://api.zhihu.com/content/drafts")
    if args.topic and args.clear_topics:
        raise RuntimeError("--topic 与 --clear-topics 不能同时使用")
    if args.image and args.clear_images:
        raise RuntimeError("--image 与 --clear-images 不能同时使用")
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
    uploaded = _upload_all(image_paths, headers)

    # None = not specified -> preserve existing on update; [] = explicitly clear.
    topics = [] if args.clear_topics else (args.topic if args.topic is not None else None)
    images: list[dict[str, Any]] | None = (
        [] if args.clear_images else (uploaded if args.image else None)
    )

    snapshot_path = args.snapshot
    if not snapshot_path and args.report:
        snapshot_path = args.report + ".snapshot.json"
    result = push_pin_draft(
        headers,
        args.title,
        html_content,
        topics=topics,
        images=images,
        draft_id=args.overwrite_id,
        allow_overwrite=args.allow_overwrite,
        min_interval=args.min_interval,
        max_pins_per_day=args.max_pins_per_day,
        state_file=args.state_file,
        snapshot_path=snapshot_path,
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


def dispatch_clear_answer(args: argparse.Namespace) -> dict[str, Any]:
    assert_draft_only("https://www.zhihu.com/api/v4/questions/{qid}/draft".format(qid=args.qid))
    report: dict[str, Any] = {
        "kind": "clear-answer",
        "qid": str(args.qid),
        "dry_run": not args.write_draft,
        "keep_text": not args.wipe,
        "publish_called": False,
    }
    if not args.write_draft:
        report["status"] = "DRY_RUN"
        return report
    cookies = load_cookies(args.cookies_pattern, cookie_file=args.cookie_file)
    headers = make_headers(cookies, qid=str(args.qid))
    result = clear_answer_draft(
        headers,
        str(args.qid),
        method=args.method,
        min_interval=args.min_interval,
        state_file=args.state_file,
        keep_text=not args.wipe,
        snapshot_path=args.snapshot,
    )
    report.update({"dry_run": False, **result})
    return report


def main() -> int:
    args = build_parser().parse_args()
    try:
        if args.kind == "answer":
            result = dispatch_answer(args)
        elif args.kind == "pin":
            result = dispatch_pin(args)
        else:
            result = dispatch_clear_answer(args)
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
