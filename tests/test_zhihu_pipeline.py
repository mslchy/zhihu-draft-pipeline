"""Offline unit tests for zhihu_pipeline v3.0.1 (mocked HTTP, no network)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import zhihu_pipeline as zp  # noqa: E402
import zhihu_draft_cli as cli  # noqa: E402


class FakeResp:
    def __init__(self, status=200, payload=None, text=None):
        self.status_code = status
        self._payload = payload
        self.content = b"" if payload is None else json.dumps(payload).encode("utf-8")
        self.text = text if text is not None else self.content.decode("utf-8", "ignore")

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class TestHelpers(unittest.TestCase):
    def test_mime_sniff(self):
        png = b"\x89PNG\r\n\x1a\n" + b"0" * 10
        gif = b"GIF89a" + b"0" * 10
        jpg = b"\xff\xd8\xff\xe0" + b"0" * 10
        self.assertEqual(zp.guess_image_mime("x.bin", png), "image/png")
        self.assertEqual(zp.guess_image_mime("x.bin", gif), "image/gif")
        self.assertEqual(zp.guess_image_mime("x.bin", jpg), "image/jpeg")

    def test_anchor_handles_inline_bold(self):
        html = "<p><b>📌 开头是加粗</b>然后正文，继续说完。</p>"
        anchor = zp.text_anchor(html, 12)
        self.assertEqual(anchor, "📌开头是加粗然后正文，继")

    def test_v2_hashes(self):
        html = '<img src="https://pic4.zhimg.com/50/v2-0123456789abcdef0123456789abcdef_b.jpg">'
        self.assertEqual(zp.v2_hashes(html), {"0123456789abcdef0123456789abcdef"})

    def test_replace_markers(self):
        item = {"file": "cover.png", "url": "https://picx.zhimg.com/v2-abc", "width": 10, "height": 20}
        html = "<p>a</p>\n<!--ZH_IMAGE:cover.png-->\n<p>b</p>"
        out = zp.replace_image_markers(html, [item])
        self.assertIn('<figure class="image"><img src="https://picx.zhimg.com/v2-abc"', out)
        self.assertNotIn("ZH_IMAGE", out)

    def test_replace_markers_leftover_raises(self):
        with self.assertRaises(RuntimeError):
            zp.replace_image_markers("<!--ZH_IMAGE:missing.png-->\n<p>x</p>", [])

    def test_replace_markers_unused_raises_unless_append(self):
        item = {"file": "a.png", "url": "https://picx.zhimg.com/v2-abc"}
        with self.assertRaises(RuntimeError):
            zp.replace_image_markers("<p>x</p>", [item])
        out = zp.replace_image_markers("<p>x</p>", [item], append_unmarked=True)
        self.assertTrue(out.endswith("</figure>"))

    def test_assert_draft_only(self):
        with self.assertRaises(RuntimeError):
            zp.assert_draft_only("https://www.zhihu.com/api/v4/content/publish")


class TestMarkerContract(unittest.TestCase):
    def test_marker_inside_attribute_rejected(self):
        html = '<p><img src="<!--ZH_IMAGE:a.png-->"></p>'
        with self.assertRaises(RuntimeError):
            zp.validate_image_markers(html, ["a.png"])

    def test_marker_not_standalone_line_rejected(self):
        html = "<p>正文</p><!--ZH_IMAGE:a.png-->"
        with self.assertRaises(RuntimeError):
            zp.validate_image_markers(html, ["a.png"])

    def test_markers_without_images_rejected(self):
        html = "<p>正文</p>\n<!--ZH_IMAGE:a.png-->\n<p>尾</p>"
        with self.assertRaises(RuntimeError):
            zp.validate_image_markers(html, [])

    def test_duplicate_markers_rejected(self):
        html = "<!--ZH_IMAGE:a.png-->\n<!--ZH_IMAGE:a.png-->"
        with self.assertRaises(RuntimeError):
            zp.validate_image_markers(html, ["a.png"])

    def test_valid_markers_pass(self):
        html = "<p>正文</p>\n<!--ZH_IMAGE:a.png-->\n<p>尾</p>"
        self.assertEqual(zp.validate_image_markers(html, ["a.png"]), ["a.png"])


class TestUpload(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.img = Path(self.tmp.name) / "pic.png"
        self.img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"payload")

    def test_fresh_upload_full_chain(self):
        headers = {"Cookie": "z_c0=x", "x-xsrftoken": "t"}
        calls = {"put": [], "confirm": []}

        def fake_post(url, **kw):
            return FakeResp(200, {"upload_file": {"image_id": "i1"},
                                  "upload_token": {"access_id": "id", "access_key": "k",
                                                   "access_token": "s"}})

        def fake_put(url, **kw):
            if url.endswith("/uploading_status"):
                calls["confirm"].append(kw.get("json"))
                return FakeResp(200, {})
            calls["put"].append((url, kw))
            return FakeResp(200, {})

        def fake_get(url, **kw):
            return FakeResp(200, {"status": "success", "original_src": "https://picx.zhimg.com/v2-mm"})

        with mock.patch.object(zp.requests, "post", side_effect=fake_post), \
             mock.patch.object(zp.requests, "put", side_effect=fake_put), \
             mock.patch.object(zp.requests, "get", side_effect=fake_get):
            res = zp.upload_image(self.img, headers, poll_timeout=2)
        self.assertEqual(res["url"], "https://picx.zhimg.com/v2-mm")
        self.assertFalse(res["reused"])
        self.assertEqual(res["md5"], zp.hashlib.md5(self.img.read_bytes()).hexdigest())
        self.assertEqual(len(calls["put"]), 1)
        self.assertEqual(calls["put"][0][1]["headers"]["Content-Type"], "image/png")
        self.assertEqual(calls["confirm"], [{"upload_result": "success"}])

    def test_reuse_original_hash_url_probed(self):
        headers = {"Cookie": "z_c0=x", "x-xsrftoken": "t"}
        fake_post = mock.Mock(return_value=FakeResp(200, {"upload_file": {"image_id": "i2"}}))
        fake_get = mock.Mock(return_value=FakeResp(
            200, {"status": "init", "original_hash": "v2-deadbeef"}))
        alive = mock.Mock(return_value=True)
        with mock.patch.object(zp.requests, "post", fake_post), \
             mock.patch.object(zp.requests, "get", fake_get), \
             mock.patch.object(zp, "_url_alive", alive), \
             mock.patch.object(zp.requests, "put") as fake_put:
            res = zp.upload_image(self.img, headers, poll_timeout=2)
        self.assertTrue(res["reused"])
        self.assertEqual(res["url"], "https://pic4.zhimg.com/v2-deadbeef")
        alive.assert_called_once()
        fake_put.assert_not_called()

    def test_timeout_sends_timeout_confirm(self):
        headers = {"Cookie": "z_c0=x", "x-xsrftoken": "t"}
        confirms = []

        def fake_put(url, **kw):
            confirms.append(kw.get("json"))
            return FakeResp(200, {})

        with mock.patch.object(zp.requests, "put", side_effect=fake_put):
            with self.assertRaises(RuntimeError):
                zp._poll_image_url("i3", headers, max_seconds=0)
        self.assertEqual(confirms, [{"upload_result": "timeout"}])


class TestAnswerDraft(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = str(Path(self.tmp.name) / "state.json")
        self.headers = {"Cookie": "z_c0=x", "x-xsrftoken": "t"}

    def test_blocked_when_nonempty(self):
        with mock.patch.object(zp.requests, "get",
                               return_value=FakeResp(200, {"content": "<p>old</p>"})), \
             mock.patch.object(zp.requests, "request") as req:
            with self.assertRaises(RuntimeError):
                zp.push_answer_draft(self.headers, "1", "<p>new</p>",
                                     min_interval=0, state_file=self.state)
        req.assert_not_called()

    def test_success_verifies_hash_anchor_and_figure_count(self):
        md5 = "0123456789abcdef0123456789abcdef"
        html = (
            "<p><b>📌 标题句子</b>，这里是正文内容。</p>\n"
            f'<figure class="image"><img src="https://picx.zhimg.com/v2-{md5}"></figure>'
        )
        readback = (
            "<p><b>📌 标题句子</b>，这里是正文内容。</p>"
            f'<figure class="image"><img src="https://pic4.zhimg.com/50/v2-{md5}_b.jpg"></figure>'
            f'<noscript><img src="https://picx.zhimg.com/v2-{md5}.png"></noscript>'
        )
        gets = [FakeResp(200, {}), FakeResp(200, {"content": readback})]
        with mock.patch.object(zp.requests, "get", side_effect=gets), \
             mock.patch.object(zp.requests, "request",
                               return_value=FakeResp(200, {"content": html})) as req:
            res = zp.push_answer_draft(self.headers, "42", html,
                                       method="PUT", min_interval=0, state_file=self.state,
                                       expected_md5s=[md5])
        self.assertEqual(res["status"], "DRAFT_SAVED")
        self.assertEqual(res["images_returned"], 1)
        self.assertEqual(res["figures_returned"], 1)
        self.assertTrue(res["anchors_ok"])
        self.assertEqual(req.call_args[0][0], "PUT")
        self.assertFalse(res["publish_called"])
        state = json.loads(Path(self.state).read_text())
        self.assertEqual(state["writes"][zp._today()]["answer"], 1)

    def test_four_images_eight_lazy_img_tags_pass(self):
        hashes = [f"{i:032x}" for i in range(1, 5)]
        figures = "\n".join(
            f'<figure class="image"><img src="https://picx.zhimg.com/v2-{h}"></figure>'
            for h in hashes
        )
        html = f"<p>正文开头{'中间内容' * 30}正文结尾。</p>\n{figures}"
        readback = f"<p>正文开头{'中间内容' * 30}正文结尾。</p>\n" + "\n".join(
            f'<figure class="image"><img src="https://pic4.zhimg.com/50/v2-{h}_b.jpg"></figure>'
            f'<noscript><img src="https://picx.zhimg.com/v2-{h}.png"></noscript>'
            for h in hashes
        )
        res = zp._verify_answer_readback(readback, html)
        self.assertEqual(res["figures_returned"], 4)
        self.assertEqual(res["images_returned"], 4)
        self.assertEqual(res["images_returned_total_tags"], 8)

    def test_direct_url_images_verified_from_html(self):
        md5 = "a" * 32
        html = (
            "<p>直接贴 URL 的图片正文，没有经过上传。</p>\n"
            f'<figure class="image"><img src="https://picx.zhimg.com/v2-{md5}"></figure>'
        )
        readback = (
            "<p>直接贴 URL 的图片正文，没有经过上传。</p>\n"
            f'<figure class="image"><img src="https://pic4.zhimg.com/50/v2-{md5}_b.jpg"></figure>'
            f'<noscript><img src="https://picx.zhimg.com/v2-{md5}.png"></noscript>'
        )
        res = zp._verify_answer_readback(readback, html)
        self.assertEqual(res["images_returned"], 1)

    def test_tail_truncation_caught(self):
        html = "<p>" + "开头段落" + "中段内容" * 40 + "这是结尾绝不能丢的句子" + "</p>"
        returned = "<p>开头段落" + "中段内容" * 5 + "</p>"
        with self.assertRaises(zp.DraftVerifyError) as ctx:
            zp._verify_answer_readback(returned, html)
        self.assertFalse(ctx.exception.stats["anchors_ok"])

    def test_extra_figure_caught(self):
        md5 = "b" * 32
        html = (
            "<p>正文</p>\n"
            f'<figure class="image"><img src="https://picx.zhimg.com/v2-{md5}"></figure>'
        )
        fig = f'<figure class="image"><img src="https://pic4.zhimg.com/50/v2-{md5}_b.jpg"></figure>'
        returned = f"<p>正文</p>\n{fig}\n{fig}"
        with self.assertRaises(zp.DraftVerifyError) as ctx:
            zp._verify_answer_readback(returned, html)
        self.assertEqual(ctx.exception.stats["figures_returned"], 2)

    def test_verify_fail_raises(self):
        html = "<p>正文开头，这里没有图片。</p>"
        md5 = "0123456789abcdef0123456789abcdef"
        gets = [FakeResp(200, {}), FakeResp(200, {"content": html}),
                FakeResp(200, {"content": html}), FakeResp(200, {"content": html})]
        with mock.patch.object(zp.requests, "get", side_effect=gets), \
             mock.patch.object(zp.requests, "request", return_value=FakeResp(200, {})), \
             mock.patch.object(zp.time, "sleep"):
            with self.assertRaises(zp.DraftVerifyError) as ctx:
                zp.push_answer_draft(self.headers, "42", html,
                                     min_interval=0, state_file=self.state,
                                     expected_md5s=[md5])
        self.assertEqual(ctx.exception.stats["images_returned"], 0)
        self.assertEqual(ctx.exception.stats["qid"], "42")
        self.assertTrue(ctx.exception.stats["draft_written"])

    def test_readback_http_error_never_reports_cleared(self):
        gets = [FakeResp(200, {"content": "<p>旧正文</p>"}),
                FakeResp(403, text="forbidden"), FakeResp(403, text="forbidden"),
                FakeResp(403, text="forbidden")]
        with mock.patch.object(zp.requests, "get", side_effect=gets), \
             mock.patch.object(zp.requests, "request", return_value=FakeResp(200, {})), \
             mock.patch.object(zp.time, "sleep"):
            with self.assertRaises(RuntimeError) as ctx:
                zp.clear_answer_draft(self.headers, "42", method="PUT",
                                      min_interval=0, state_file=self.state)
        self.assertIn("403", str(ctx.exception))

    def test_clear_keeps_text_by_default(self):
        existing = ('<p>正文保留</p>'
                    '<figure class="image"><img src="https://picx.zhimg.com/v2-abc"></figure>')
        gets = [FakeResp(200, {"content": existing}), FakeResp(200, {"content": "<p>正文保留</p>"})]
        with mock.patch.object(zp.requests, "get", side_effect=gets), \
             mock.patch.object(zp.requests, "request", return_value=FakeResp(200, {})) as req:
            res = zp.clear_answer_draft(self.headers, "42", method="PUT",
                                        min_interval=0, state_file=self.state)
        self.assertEqual(res["status"], "CLEARED")
        self.assertTrue(res["kept_text"])
        body = req.call_args[1]["json"]["content"]
        self.assertIn("正文保留", body)
        self.assertNotIn("<figure", body)

    def test_clear_snapshot_written(self):
        snap = Path(self.tmp.name) / "old.json"
        existing = "<p>旧正文</p>"
        gets = [FakeResp(200, {"content": existing}), FakeResp(200, {"content": existing})]
        with mock.patch.object(zp.requests, "get", side_effect=gets), \
             mock.patch.object(zp.requests, "request", return_value=FakeResp(200, {})):
            res = zp.clear_answer_draft(self.headers, "42", min_interval=0,
                                        state_file=self.state, snapshot_path=snap)
        self.assertTrue(res["snapshot_saved"])
        self.assertIn("旧正文", json.loads(snap.read_text())["snapshot_html"])

    def test_clear_wipe_writes_empty(self):
        gets = [FakeResp(200, {"content": "<p>旧正文</p>"}), FakeResp(200, {"content": ""})]
        with mock.patch.object(zp.requests, "get", side_effect=gets), \
             mock.patch.object(zp.requests, "request", return_value=FakeResp(200, {})) as req:
            res = zp.clear_answer_draft(self.headers, "42", min_interval=0,
                                        state_file=self.state, keep_text=False)
        self.assertEqual(res["status"], "CLEARED")
        self.assertEqual(req.call_args[1]["json"], {"content": ""})

    def test_clear_old_draft(self):
        gets = [FakeResp(200, {"content": ""}), FakeResp(200, {"content": ""})]
        with mock.patch.object(zp.requests, "get", side_effect=gets), \
             mock.patch.object(zp.requests, "request", return_value=FakeResp(200, {})) as req:
            res = zp.clear_answer_draft(self.headers, "42", method="PUT",
                                        min_interval=0, state_file=self.state)
        self.assertEqual(res["status"], "CLEARED")
        self.assertEqual(req.call_args[1]["json"], {"content": ""})


class TestPinDraft(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = str(Path(self.tmp.name) / "state.json")
        self.headers = {"Cookie": "z_c0=x", "x-xsrftoken": "t"}

    def test_pin_requires_title(self):
        with self.assertRaises(RuntimeError):
            zp.push_pin_draft(self.headers, "", "<p>x</p>")

    def test_pin_create_payload_and_verify(self):
        md5 = "a" * 32
        url = f"https://picx.zhimg.com/v2-{md5}"
        body = "<p>开头正文，这里说观点。</p><!--ZH_IMAGE:a.png-->"
        img = {"file": "a.png", "url": url, "width": 10, "height": 20, "md5": md5}
        detail = {"data": {"contentId": "777",
                           "content": "<p>开头正文，这里说观点。</p>",
                           "title": "我的标题",
                           "topics": [{"topic_name": "#人工智能#"}],
                           "media": [{"image": {"url": url}}]}}
        posted = {}

        def fake_post(url_, **kw):
            posted["url"] = url_
            posted["json"] = kw["json"]
            return FakeResp(200, {"data": {"contentId": "777"}})

        def fake_get(url_, **kw):
            if "content/drafts?" in url_:
                return FakeResp(200, {"data": []})
            if "/content/drafts/777" in url_:
                posted["detail_url"] = url_
                return FakeResp(200, detail)
            raise AssertionError(url_)

        with mock.patch.object(zp.requests, "post", side_effect=fake_post), \
             mock.patch.object(zp.requests, "get", side_effect=fake_get):
            res = zp.push_pin_draft(self.headers, "我的标题", body,
                                    topics=["人工智能"], images=[img],
                                    min_interval=0, state_file=self.state)
        self.assertEqual(res["status"], "DRAFT_SAVED")
        self.assertEqual(res["content_id"], "777")
        payload = posted["json"]
        self.assertEqual(payload["action"], "pin")
        data = payload["data"]
        self.assertIn("hybrid", data)
        self.assertEqual(data["title"], {"title": "我的标题"})
        self.assertEqual(data["topic"]["topics"][0]["topic_name"], "#人工智能#")
        self.assertEqual(data["media"]["medias"][0]["image"]["url"], url)
        self.assertNotIn("ZH_IMAGE", data["hybrid"]["html"])
        self.assertEqual(res["stripped_inline_figures"], 0)
        self.assertIn("?action=pin", posted["detail_url"])
        self.assertFalse(res["publish_called"])
        self.assertTrue(res["topics_ok"])
        self.assertTrue(res["images_ok"])

    def test_pin_update_preserves_topics_and_images_when_unspecified(self):
        old_md5 = "b" * 32
        old_url = f"https://picx.zhimg.com/v2-{old_md5}"
        old_body = "<p>旧正文内容，这里说观点。</p>"
        new_body = "<p>新正文内容，这里说新的观点。</p>"
        before = {"data": {"contentId": "999", "content": old_body,
                           "title": {"title": "我的标题"},
                           "topics": [{"topic_name": "#旧话题#"}],
                           "media": [{"image": {"url": old_url}}]}}
        after = {"data": {"contentId": "999", "content": new_body,
                          "title": {"title": "我的标题"},
                          "topics": [{"topic_name": "#旧话题#"}],
                          "media": [{"image": {"url": old_url}}]}}
        captured = {}
        state = {"detail_calls": 0}

        def fake_post(url_, **kw):
            captured["data"] = kw["json"]["data"]
            return FakeResp(200, {"data": {"contentId": "999"}})

        def fake_get(url_, **kw):
            state["detail_calls"] += 1
            return FakeResp(200, before if state["detail_calls"] == 1 else after)

        snap = Path(self.tmp.name) / "snap.json"
        with mock.patch.object(zp.requests, "post", side_effect=fake_post), \
             mock.patch.object(zp.requests, "get", side_effect=fake_get):
            res = zp.push_pin_draft(self.headers, "我的标题", new_body,
                                    draft_id="999", allow_overwrite=True,
                                    min_interval=0, state_file=self.state,
                                    snapshot_path=snap)
        self.assertEqual(res["status"], "DRAFT_SAVED")
        data = captured["data"]
        self.assertEqual(data["draft"]["id"], "999")
        self.assertEqual(data["hybrid"]["html"], new_body)
        self.assertEqual(data["topic"]["topics"][0]["topic_name"], "#旧话题#")
        self.assertEqual(data["media"]["medias"][0]["image"]["url"], old_url)
        self.assertTrue(res["snapshot_saved"])
        self.assertIn("旧正文", json.dumps(json.loads(snap.read_text()), ensure_ascii=False))
        self.assertEqual(res["topics"], ["旧话题"])
        self.assertEqual(res["images_count"], 1)

    def test_pin_update_explicit_clear_removes_topic_and_media(self):
        before = {"data": {"contentId": "999", "content": "<p>旧正文。</p>",
                           "title": {"title": "我的标题"},
                           "topics": [{"topic_name": "#旧话题#"}],
                           "media": [{"image": {"url": "https://picx.zhimg.com/v2-" + "c" * 32}}]}}
        after = {"data": {"contentId": "999", "content": "<p>新正文。</p>",
                          "title": {"title": "我的标题"}}}
        captured = {}
        calls = {"n": 0}

        def fake_post(url_, **kw):
            captured["data"] = kw["json"]["data"]
            return FakeResp(200, {"data": {"contentId": "999"}})

        def fake_get(url_, **kw):
            calls["n"] += 1
            return FakeResp(200, before if calls["n"] == 1 else after)

        with mock.patch.object(zp.requests, "post", side_effect=fake_post), \
             mock.patch.object(zp.requests, "get", side_effect=fake_get):
            res = zp.push_pin_draft(self.headers, "我的标题", "<p>新正文。</p>",
                                    topics=[], images=[], draft_id="999",
                                    allow_overwrite=True, min_interval=0,
                                    state_file=self.state)
        self.assertEqual(res["status"], "DRAFT_SAVED")
        self.assertNotIn("topic", captured["data"])
        self.assertNotIn("media", captured["data"])
        self.assertEqual(res["topics"], [])
        self.assertEqual(res["images_count"], 0)

    def test_pin_dedupe_exact_title_only(self):
        md5 = "d" * 32
        new_detail = {"data": {"contentId": "1001", "content": "<p>全新正文内容。</p>",
                               "title": "我的标题"}}
        posted = {}

        def fake_post(url_, **kw):
            posted["data"] = kw["json"]["data"]
            return FakeResp(200, {"data": {"contentId": "1001"}})

        def fake_get(url_, **kw):
            if "content/drafts?" in url_:
                return FakeResp(200, {"data": [
                    {"contentId": "1", "title": {"title": "我的标题 - 副标题"},
                     "content": "<p>别人的正文。</p>"}
                ]})
            return FakeResp(200, new_detail)

        with mock.patch.object(zp.requests, "post", side_effect=fake_post), \
             mock.patch.object(zp.requests, "get", side_effect=fake_get):
            res = zp.push_pin_draft(self.headers, "我的标题", "<p>全新正文内容。</p>",
                                    min_interval=0, state_file=self.state)
        self.assertEqual(res["status"], "DRAFT_SAVED")
        self.assertNotIn("id", posted["data"]["draft"])
        self.assertEqual(res["content_id"], "1001")

    def test_pin_dedupe_ambiguous_title_stops(self):
        def fake_get(url_, **kw):
            return FakeResp(200, {"data": [
                {"contentId": "1", "title": "我的标题", "content": "<p>a</p>"},
                {"contentId": "2", "title": "我的标题", "content": "<p>b</p>"},
            ]})

        with mock.patch.object(zp.requests, "get", side_effect=fake_get), \
             mock.patch.object(zp.requests, "post") as post:
            with self.assertRaises(RuntimeError) as ctx:
                zp.push_pin_draft(self.headers, "我的标题", "<p>正文</p>",
                                  min_interval=0, state_file=self.state)
        self.assertIn("同标题", str(ctx.exception))
        post.assert_not_called()

    def test_pin_dedupe_body_signature_fallback(self):
        body = "<p>正文完全相同，标点不同也能匹配到这篇旧稿，防止重复创建。</p>"
        def fake_get(url_, **kw):
            return FakeResp(200, {"data": [
                {"contentId": "55", "title": "另一个标题",
                 "content": "正文完全相同标点不同也能匹配到这篇旧稿防止重复创建"}
            ]})

        with mock.patch.object(zp.requests, "get", side_effect=fake_get), \
             mock.patch.object(zp.requests, "post") as post:
            with self.assertRaises(RuntimeError) as ctx:
                zp.push_pin_draft(self.headers, "新标题", body,
                                  min_interval=0, state_file=self.state)
        self.assertIn("55", str(ctx.exception))
        post.assert_not_called()

    def test_pin_budget_covers_update_and_delete(self):
        zp.mark_write("pin", state_file=self.state)
        zp.mark_write("pin", state_file=self.state)
        with mock.patch.object(zp.requests, "post") as post, \
             mock.patch.object(zp.requests, "get") as get:
            with self.assertRaises(RuntimeError) as ctx:
                zp.push_pin_draft(self.headers, "我的标题", "<p>正文</p>",
                                  draft_id="999", allow_overwrite=True,
                                  min_interval=0, state_file=self.state)
            self.assertIn("上限", str(ctx.exception))
            with self.assertRaises(RuntimeError):
                zp.delete_pin_draft(self.headers, "999", min_interval=0,
                                    state_file=self.state)
        post.assert_not_called()
        get.assert_not_called()

    def test_daily_pin_budget(self):
        zp.mark_write("pin", state_file=self.state)
        zp.mark_write("pin", state_file=self.state)
        with self.assertRaises(RuntimeError):
            zp.wait_for_write_slot(0, state_file=self.state, kind="pin", max_per_day=2)

    def test_reserve_slot_is_atomic_for_last_budget(self):
        results = []
        barrier = threading.Barrier(2)

        def worker():
            barrier.wait()
            try:
                zp.reserve_write_slot(0, state_file=self.state, kind="pin", max_per_day=1)
                results.append("ok")
            except RuntimeError:
                results.append("blocked")

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(results), ["blocked", "ok"])

    def test_corrupt_state_file_stops_writes(self):
        Path(self.state).write_text("{not json", encoding="utf-8")
        with self.assertRaises(RuntimeError) as ctx:
            zp.reserve_write_slot(0, state_file=self.state, kind="pin", max_per_day=2)
        self.assertIn("损坏", str(ctx.exception))

    def test_pin_403_sets_pause_and_blocks_next_run(self):
        with mock.patch.object(zp.requests, "get",
                               return_value=FakeResp(200, {"data": []})), \
             mock.patch.object(zp.requests, "post",
                               return_value=FakeResp(403, {"error": {"code": 10002}},
                                                     text='{"error":{"code":10002}}')):
            with self.assertRaises(RuntimeError):
                zp.push_pin_draft(self.headers, "标题", "<p>正文内容</p>",
                                  min_interval=0, state_file=self.state)
        state = json.loads(Path(self.state).read_text())
        self.assertIn("paused", state)
        with mock.patch.object(zp.requests, "get") as get, \
             mock.patch.object(zp.requests, "post") as post:
            with self.assertRaises(RuntimeError) as ctx:
                zp.push_pin_draft(self.headers, "标题", "<p>正文内容</p>",
                                  min_interval=0, state_file=self.state)
        self.assertIn("暂停期", str(ctx.exception))
        get.assert_not_called()
        post.assert_not_called()
        zp.clear_write_pause(state_file=self.state)

    def test_pin_verify_rejects_topic_only_in_body(self):
        body = "<p>正文里写了 #人工智能# 但话题字段没有。</p>"
        detail = {"data": {"contentId": "1", "title": "标题", "content": body}}
        with self.assertRaises(zp.DraftVerifyError) as ctx:
            zp._verify_pin_readback(detail, expected_content_id="1",
                                    expected_title="标题", expected_body=body,
                                    expected_topics=["人工智能"], expected_images=[])
        self.assertEqual(ctx.exception.stats["topics_missing"], ["人工智能"])

    def test_pin_verify_rejects_extra_topic_and_wrong_title_and_image(self):
        md5 = "e" * 32
        url = f"https://picx.zhimg.com/v2-{md5}"
        detail = {"data": {"contentId": "1", "title": "别的标题",
                           "content": "<p>正文</p>",
                           "topics": [{"topic_name": "#A#"}, {"topic_name": "#B#"}],
                           "media": [{"image": {"url": "https://picx.zhimg.com/v2-" + "f" * 32}}]}}
        with self.assertRaises(zp.DraftVerifyError):
            zp._verify_pin_readback(detail, expected_content_id="1", expected_title="标题",
                                    expected_body="<p>正文</p>", expected_topics=["A"],
                                    expected_images=[])
        with self.assertRaises(zp.DraftVerifyError) as ctx:
            zp._verify_pin_readback({**detail, "data": {**detail["data"], "title": "标题"}},
                                    expected_content_id="1", expected_title="标题",
                                    expected_body="<p>正文</p>", expected_topics=["A"],
                                    expected_images=[{"url": url, "md5": md5}])
        self.assertEqual(ctx.exception.stats["images_expected"], 1)
        self.assertFalse(ctx.exception.stats["images_ok"])

    def test_pin_readback_failure_keeps_content_id(self):
        with mock.patch.object(zp.requests, "get", return_value=FakeResp(200, {"data": []})), \
             mock.patch.object(zp.requests, "post",
                               return_value=FakeResp(200, {"data": {"contentId": "321"}})):
            with mock.patch.object(zp, "get_pin_draft",
                                   return_value={"data": {"contentId": "321",
                                                          "title": "标题",
                                                          "content": "<p>错的正文</p>"}}):
                with self.assertRaises(zp.DraftVerifyError) as ctx:
                    zp.push_pin_draft(self.headers, "标题", "<p>正确正文内容</p>",
                                      min_interval=0, state_file=self.state)
        self.assertEqual(ctx.exception.stats["content_id"], "321")
        self.assertTrue(ctx.exception.stats["draft_written"])

    def test_delete_pin(self):
        with mock.patch.object(zp.requests, "post",
                               return_value=FakeResp(200, {"deleted": 1})) as post:
            res = zp.delete_pin_draft(self.headers, "777", min_interval=0,
                                      state_file=self.state)
        self.assertEqual(res["status"], "DELETED")
        self.assertEqual(post.call_args[1]["json"]["data"]["deleted"], 1)
        self.assertEqual(post.call_args[1]["json"]["data"]["draft"]["id"], "777")


class TestCli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def _write(self, name, content):
        p = self.dir / name
        p.write_text(content, encoding="utf-8")
        return str(p)

    def test_upload_all_isolates_failures(self):
        p1, p2 = self.dir / "a.png", self.dir / "b.png"
        p1.write_bytes(b"x")
        p2.write_bytes(b"y")
        calls = []
        def fake_upload(path, headers):
            calls.append(path.name)
            if path.name == "a.png":
                raise RuntimeError("boom")
            return {"file": "b.png", "url": "u", "md5": "m"}
        with mock.patch.object(cli, "upload_image", side_effect=fake_upload):
            with self.assertRaises(RuntimeError) as ctx:
                cli._upload_all([p1, p2], {})
        self.assertIn("boom", str(ctx.exception))
        self.assertEqual(calls, ["a.png", "b.png"])

    def test_answer_dry_run_marker_preflight(self):
        img = self.dir / "a.png"
        img.write_bytes(b"x")
        html_no_marker = self._write("a.html", "<p>正文</p>")
        args = cli.build_parser().parse_args(["answer", "--qid", "1", "--html-file", html_no_marker,
                                              "--image", str(img)])
        with self.assertRaises(RuntimeError):
            cli.dispatch_answer(args)

        html_marker = self._write("b.html", "<p>正文</p>\n<!--ZH_IMAGE:a.png-->")
        args = cli.build_parser().parse_args(["answer", "--qid", "1", "--html-file", html_marker])
        with self.assertRaises(RuntimeError):
            cli.dispatch_answer(args)

        args = cli.build_parser().parse_args(["answer", "--qid", "1", "--html-file", html_marker,
                                              "--image", str(img)])
        res = cli.dispatch_answer(args)
        self.assertEqual(res["status"], "DRY_RUN")
        self.assertEqual(res["markers"], 1)

    def test_pin_dry_run_defaults_unspecified(self):
        html = self._write("p.html", "<p>想法正文</p>")
        args = cli.build_parser().parse_args(["pin", "--title", "标题", "--html-file", html])
        self.assertIsNone(args.topic)
        res = cli.dispatch_pin(args)
        self.assertEqual(res["status"], "DRY_RUN")

    def test_question_requires_create_flag_and_expect_account(self):
        script = str(SCRIPTS / "zhihu_question.py")
        base = [sys.executable, script, "--title", "这是一个足够长的知乎问题标题吗？",
                "--detail", "描" * 160, "--user-id", "u"]
        out = subprocess.run([sys.executable, script, "--help"], capture_output=True,
                             text=True, timeout=30)
        self.assertEqual(out.returncode, 0)
        self.assertIn("--create", out.stdout)
        out = subprocess.run(base + ["--create"], capture_output=True, text=True, timeout=30)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("--expect-account", out.stderr)


class TestCookies(unittest.TestCase):
    def test_picks_newest_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name, mtime in (("old", 1000), ("new", 2000)):
                d = Path(tmp) / name
                d.mkdir()
                f = d / "storage-state.json"
                f.write_text(json.dumps({"cookies": [
                    {"name": "z_c0", "value": name, "domain": ".zhihu.com"},
                    {"name": "_xsrf", "value": "x", "domain": ".zhihu.com"},
                ]}))
                os.utime(f, (mtime, mtime))
            cookies = zp.load_cookies(pattern=str(Path(tmp) / "*" / "storage-state.json"))
        self.assertEqual(cookies["z_c0"], "new")


if __name__ == "__main__":
    unittest.main()
