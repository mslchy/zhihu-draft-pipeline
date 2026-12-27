"""Offline unit tests for zhihu_pipeline v3 (mocked HTTP, no network)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import zhihu_pipeline as zp  # noqa: E402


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
            zp.replace_image_markers("<!--ZH_IMAGE:missing.png--><p>x</p>", [])

    def test_replace_markers_unused_raises_unless_append(self):
        item = {"file": "a.png", "url": "https://picx.zhimg.com/v2-abc"}
        with self.assertRaises(RuntimeError):
            zp.replace_image_markers("<p>x</p>", [item])
        out = zp.replace_image_markers("<p>x</p>", [item], append_unmarked=True)
        self.assertTrue(out.endswith("</figure>"))

    def test_assert_draft_only(self):
        with self.assertRaises(RuntimeError):
            zp.assert_draft_only("https://www.zhihu.com/api/v4/content/publish")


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

    def test_success_verifies_hash_and_anchor(self):
        md5 = "0123456789abcdef0123456789abcdef"
        html = "<p><b>📌 标题句子</b>，这里是正文内容。</p>"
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
        self.assertTrue(res["anchor_ok"])
        self.assertEqual(req.call_args[0][0], "PUT")
        self.assertFalse(res["publish_called"])
        state = json.loads(Path(self.state).read_text())
        self.assertEqual(state["writes"][zp._today()]["answer"], 1)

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

    def test_clear_answer_draft(self):
        gets = [FakeResp(200, {"content": ""})]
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
        body = "<p>开头正文，这里说观点。</p><!--ZH_IMAGE:a.png-->"
        img = {"file": "a.png", "url": "https://picx.zhimg.com/v2-abc",
               "width": 10, "height": 20, "md5": "0" * 32}
        detail = {"data": {"content": "<p>开头正文，这里说观点。</p>",
                           "title": "我的标题",
                           "topics": [{"topic_name": "#人工智能#"}],
                           "media": [{"url": "https://picx.zhimg.com/v2-abc"}]}}
        posted = {}

        def fake_post(url, **kw):
            posted["url"] = url
            posted["json"] = kw["json"]
            return FakeResp(200, {"data": {"contentId": "777"}})

        def fake_get(url, **kw):
            if "content/drafts?" in url:
                return FakeResp(200, {"data": []})
            if "/content/drafts/777" in url:
                posted["detail_url"] = url
                return FakeResp(200, detail)
            raise AssertionError(url)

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
        self.assertEqual(data["media"]["medias"][0]["image"]["url"], img["url"])
        self.assertNotIn("ZH_IMAGE", data["hybrid"]["html"])
        self.assertEqual(res["stripped_inline_figures"], 0)
        self.assertIn("?action=pin", posted["detail_url"])
        self.assertFalse(res["publish_called"])

    def test_pin_update_is_full_payload(self):
        detail = {"content": "<p>开头正文，这里说观点。</p>", "title": {"title": "我的标题"}}
        captured = {}

        def fake_post(url, **kw):
            captured["data"] = kw["json"]["data"]
            return FakeResp(200, {"data": {"contentId": "888"}})

        with mock.patch.object(zp.requests, "post", side_effect=fake_post), \
             mock.patch.object(zp.requests, "get",
                               return_value=FakeResp(200, detail)):
            res = zp.push_pin_draft(self.headers, "我的标题", "<p>开头正文，这里说观点。</p>",
                                    draft_id="888", allow_overwrite=True,
                                    min_interval=0, state_file=self.state)
        self.assertEqual(res["status"], "DRAFT_SAVED")
        data = captured["data"]
        self.assertEqual(data["draft"]["id"], "888")
        for key in ("hybrid", "title", "draft"):
            self.assertIn(key, data)

    def test_daily_pin_budget(self):
        zp.mark_write("pin", state_file=self.state)
        zp.mark_write("pin", state_file=self.state)
        with self.assertRaises(RuntimeError):
            zp.wait_for_write_slot(0, state_file=self.state, kind="pin", max_per_day=2)

    def test_delete_pin(self):
        with mock.patch.object(zp.requests, "post",
                               return_value=FakeResp(200, {"deleted": 1})) as post:
            res = zp.delete_pin_draft(self.headers, "777")
        self.assertEqual(res["status"], "DELETED")
        self.assertEqual(post.call_args[1]["json"]["data"]["deleted"], 1)
        self.assertEqual(post.call_args[1]["json"]["data"]["draft"]["id"], "777")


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
