"""upload.py 시험. 인터넷은 쓰지 않고 가짜 전송(send_fn)으로 한다. 실행: python -m unittest test_upload"""
import json
import unittest
import unittest.mock
import urllib.error
from datetime import datetime, timedelta, timezone

import upload

KEY = "secret-key-0123456789"
NOW = datetime(2026, 12, 18, 10, 15, 2, tzinfo=timezone(timedelta(hours=9)))


def feed(n=3, name="곡"):
    return {"feed": {"updated": {"label": "2026-12-11T18:24:00-07:00"}, "author": {"name": {"label": "iTunes Store"}},
                     "entry": [{"im:name": {"label": f"{name}{i}"},
                                "im:artist": {"label": "RESCENE", "attributes": {"href": "h"}},
                                "im:image": [{"label": "s55"}, {"label": "s60"}, {"label": "s170", "attributes": {"height": "170"}}],
                                "im:price": {"label": "¥255"}, "link": [{"attributes": {"href": "x"}}],
                                "id": {"label": "u"}} for i in range(n)]}}


class FakeSend:
    """나라별 응답(없으면 정상 원본)과 올리기 응답을 정해 둔다. 받은 요청을 남긴다."""

    def __init__(self, feeds=None, uploads=None):
        self.feeds, self.uploads, self.reqs = feeds or {}, list(uploads or []), []

    def __call__(self, req):
        self.reqs.append(req)
        if req.get_method() == "POST":
            r = self.uploads.pop(0) if self.uploads else (200, b'{"ok":true}')
        else:
            cc = req.full_url.split("/")[3]
            r = self.feeds.get(cc, (200, json.dumps(feed()).encode("utf-8")))
        if isinstance(r, Exception):
            raise r
        return r

    def posts(self):
        return [r for r in self.reqs if r.get_method() == "POST"]


class UploadTest(unittest.TestCase):
    def run_main(self, send, env=None):
        return upload.main({"ITUNES_UPLOAD_KEY": KEY} if env is None else env, send, NOW)

    def test_constants_match_collector(self):
        self.assertEqual(upload.COUNTRIES, ("jp", "tw", "hk", "th", "vn", "id", "ph", "my", "sg"))
        self.assertEqual(upload.FEED_URL.format("jp"), "https://itunes.apple.com/jp/rss/topsongs/limit=100/json")
        self.assertEqual(upload.FETCH_HEADERS, {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
        self.assertEqual(upload.UPLOAD_UA, "rescene-itunes-upload/1.0")

    def test_all_ok_one_upload(self):
        send = FakeSend()
        self.assertEqual(self.run_main(send), 0)
        gets = [r for r in send.reqs if r.get_method() == "GET"]
        self.assertEqual([r.full_url.split("/")[3] for r in gets], list(upload.COUNTRIES))  # 순서 그대로
        self.assertEqual(gets[0].get_header("User-agent"), upload.FETCH_HEADERS["User-Agent"])
        posts = send.posts()
        self.assertEqual(len(posts), 1)
        p = posts[0]
        self.assertEqual(p.full_url, upload.INGEST_URL)
        self.assertEqual(p.get_header("Authorization"), "Bearer " + KEY)
        self.assertEqual(p.get_header("User-agent"), "rescene-itunes-upload/1.0")
        self.assertEqual(p.get_header("Content-type"), "application/json")
        body = json.loads(p.data.decode("utf-8"))
        self.assertEqual(body["fetched_at"], "2026-12-18T01:15:02+00:00")
        self.assertEqual(list(body["countries"]), list(upload.COUNTRIES))
        jp = body["countries"]["jp"]
        self.assertEqual(jp["feed"]["updated"], {"label": "2026-12-11T18:24:00-07:00"})
        e = jp["feed"]["entry"][0]
        self.assertEqual(sorted(e), ["im:artist", "im:image", "im:name"])  # 수집기가 쓰는 칸만
        self.assertEqual(e["im:image"], [{"label": "s170", "attributes": {"height": "170"}}])  # 가장 큰 그림

    def test_one_country_fails_rest_uploaded(self):
        send = FakeSend(feeds={"tw": (500, b"x"), "hk": urllib.error.URLError("timeout"),
                               "th": (200, b"not json"), "vn": (200, b'{"feed": {}}')})
        self.assertEqual(self.run_main(send), 0)
        body = json.loads(send.posts()[0].data.decode("utf-8"))
        self.assertEqual(list(body["countries"]), ["jp", "id", "ph", "my", "sg"])

    def test_all_fail_exit_1(self):
        send = FakeSend(feeds={cc: (403, b"") for cc in upload.COUNTRIES})
        self.assertEqual(self.run_main(send), 1)
        self.assertEqual(send.posts(), [])

    def test_upload_rejected_exit_1_and_key_hidden(self):
        send = FakeSend(uploads=[(401, ("키가 맞지 않습니다 " + KEY).encode("utf-8"))])
        with unittest.mock.patch("builtins.print") as pr:
            self.assertEqual(self.run_main(send), 1)
        out = " ".join(str(c.args[0]) for c in pr.call_args_list)
        self.assertIn("HTTP 401", out)
        self.assertNotIn(KEY, out)

    def test_blocked_stops_remaining_countries(self):
        for code in (403, 429):
            with self.subTest(code=code):
                send = FakeSend(feeds={"jp": (code, b"")})
                self.assertEqual(self.run_main(send), 1)
                self.assertEqual(len([r for r in send.reqs if r.get_method() == "GET"]), 1)  # 막힌 뒤 더 요청하지 않는다
                self.assertEqual(send.posts(), [])

    def test_blocked_midway_uploads_fetched_only_exit_1(self):
        send = FakeSend(feeds={"th": (403, b""), "tw": (500, b"x")})
        self.assertEqual(self.run_main(send), 1)
        gets = [r.full_url.split("/")[3] for r in send.reqs if r.get_method() == "GET"]
        self.assertEqual(gets, ["jp", "tw", "hk", "th"])  # 다시 시도하지 않는다
        body = json.loads(send.posts()[0].data.decode("utf-8"))
        self.assertEqual(list(body["countries"]), ["jp", "hk"])

    def test_no_key_exit_1_without_requests(self):
        send = FakeSend()
        self.assertEqual(self.run_main(send, env={}), 1)
        self.assertEqual(send.reqs, [])

    def test_old_upload_key_name_not_used(self):
        # 예전 이름(UPLOAD_KEY)만 있으면 쓰지 않는다. 아이튠즈 전용 키만 받는다.
        send = FakeSend()
        self.assertEqual(self.run_main(send, env={"UPLOAD_KEY": KEY}), 1)
        self.assertEqual(send.reqs, [])

    def test_ingest_url_override(self):
        send = FakeSend()
        self.assertEqual(self.run_main(send, env={"ITUNES_UPLOAD_KEY": KEY, "INGEST_URL": "https://e.example/ingest/itunes"}), 0)
        self.assertEqual(send.posts()[0].full_url, "https://e.example/ingest/itunes")

    def test_pack_splits_over_limit(self):
        feeds = {cc: upload.slim(feed(40, name="가" * 50)) for cc in upload.COUNTRIES}
        one = len(upload.encode("t", {"jp": feeds["jp"]}))
        batches, too_big = upload.pack(feeds, "t", limit=one * 3)
        self.assertEqual(too_big, [])
        self.assertGreater(len(batches), 1)
        self.assertEqual([cc for b, _ in batches for cc in b], list(upload.COUNTRIES))
        for countries, body in batches:
            self.assertLessEqual(len(body), one * 3)
            self.assertEqual(list(json.loads(body)["countries"]), countries)
        batches, too_big = upload.pack(feeds, "t", limit=one - 1)
        self.assertEqual((batches, too_big), ([], list(upload.COUNTRIES)))

    def test_partial_upload_failure_keeps_others(self):
        """여러 묶음 중 하나가 실패해도 나머지 묶음은 올리고, 하나라도 올렸으면 종료 코드 0."""
        send = FakeSend(uploads=[(500, b"x")])
        real_pack = upload.pack
        one_each = lambda f, t: real_pack(f, t, limit=len(upload.encode(t, {"jp": f["jp"]})))  # noqa: E731 나라마다 한 묶음
        with unittest.mock.patch.object(upload, "pack", one_each):
            self.assertEqual(self.run_main(send), 0)
        self.assertEqual(len(send.posts()), 9)


if __name__ == "__main__":
    unittest.main()
