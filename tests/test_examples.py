#!/usr/bin/env python3
"""End-to-end tests of the two example apps (examples/forum.nyx, examples/video_site.nyx): real HTTP, real accounts, real uploads,
live updates over SSE and WebSockets.   python tests/test_examples.py     (NYX_RUN / NYX_TEST_PG work like in test_scale.py)"""
import http.client, json, os, re, shutil, sys, tempfile, time, unittest, urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from test_scale import free_port, leftovers, start, sse_open, sse_events, ws_open, ws_recv, ws_send   # noqa: E402


class Site(unittest.TestCase):
    example = None
    env = {}

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="nyx-ex-")
        cls.app = os.path.join(cls.tmp, cls.example)
        shutil.copy(os.path.join(ROOT, "examples", cls.example), cls.app)
        cls.port = free_port()
        cls.proc = start(cls.app, cls.port, "--threads", "4", env=dict(cls.env, NYX_SECRET="x", VIDEO_DATA=os.path.join(cls.tmp, "data")))

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(5)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def req(self, method, path, fields=None, jar=None, headers=None, raw=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        h = dict(headers or {})
        body = raw
        if fields is not None:
            body = urllib.parse.urlencode(fields)
            h["Content-Type"] = "application/x-www-form-urlencoded"
        if jar:
            h["Cookie"] = "; ".join("%s=%s" % kv for kv in jar.items())
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        data = r.read()
        for sc in r.msg.get_all("Set-Cookie") or []:
            k, _, v = sc.split(";")[0].partition("=")
            if jar is not None:
                if "Max-Age=0" in sc:
                    jar.pop(k, None)
                else:
                    jar[k] = v
        c.close()
        return r, data.decode("utf-8", "replace") if "text" in (r.getheader("Content-Type") or "") or "json" in (r.getheader("Content-Type") or "") else data

    def signup(self, name):
        jar = {}
        r, d = self.req("POST", "/register", {"username": name, "password": "password-" + name}, jar)
        self.assertEqual(r.status, 302, d)
        self.assertIn("nyx_session", jar)
        return jar


class Forum(Site):
    example = "forum.nyx"

    def test_forum_flow(self):
        alice, bob = self.signup("alice"), self.signup("bob")
        r, d = self.req("GET", "/")
        self.assertEqual(r.status, 200)
        self.assertIn("Nothing here yet", d)
        # anonymous visitors are sent to the login page and come back afterwards
        r, _ = self.req("POST", "/b/general", {"title": "x"})
        self.assertEqual((r.status, r.getheader("Location")), (302, "/login?next=%2Fb%2Fgeneral"))
        # alice posts (the title has HTML in it: it must come out escaped)
        r, _ = self.req("POST", "/b/general", {"title": "Hello <script>alert(1)</script>", "body": "first post\nsecond line"}, alice)
        self.assertEqual(r.status, 302)
        post_url = r.getheader("Location")
        self.assertRegex(post_url, r"^/b/general/\d+$")
        pid = post_url.rsplit("/", 1)[1]
        r, d = self.req("GET", post_url, jar=bob)
        self.assertIn("Hello &lt;script&gt;alert(1)&lt;/script&gt;", d)
        self.assertNotIn("<script>alert(1)", d)
        # bob listens for live comments, alice comments
        s, head = sse_open(self.port, "/events/" + pid)
        time.sleep(0.3)
        r, _ = self.req("POST", post_url, {"body": "nice <b>post</b>"}, bob)
        self.assertEqual(r.status, 302)
        ev = sse_events(s, 1)
        s.close()
        self.assertEqual(json.loads(ev[0][0][6:])["user"], "bob")
        r, d = self.req("GET", post_url, jar=alice)
        self.assertIn("nice &lt;b&gt;post&lt;/b&gt;", d)
        self.assertIn("1 comments", self.req("GET", "/b/general")[1])
        # a reply
        cid = re.search(r'name="parent" value="(\d+)"', d).group(1)
        self.req("POST", post_url, {"body": "thanks", "parent": cid}, alice)
        d = self.req("GET", post_url)[1]
        self.assertRegex(d, r'margin-left: 1\.2em[^>]*>\s*<div style="display: flex; gap: 0\.6em">(?s:.)*?thanks')
        # voting: up, again = take it back, down; scores follow
        score = lambda: int(re.search(r'<b>(-?\d+)</b>', self.req("GET", post_url)[1]).group(1))
        form = {"kind": "post", "id": pid, "direction": "up", "next": post_url}
        self.req("POST", "/vote", form, bob)
        self.assertEqual(score(), 1)
        self.req("POST", "/vote", form, bob)
        self.assertEqual(score(), 0)
        self.req("POST", "/vote", dict(form, direction="down"), bob)
        self.req("POST", "/vote", dict(form, direction="down"), alice)
        self.assertEqual(score(), -2)
        self.req("POST", "/vote", dict(form, direction="up"), bob)                    # change of mind: -1 -> +1
        self.assertEqual(score(), 0)
        # the next url is never an open redirect
        r, _ = self.req("POST", "/vote", dict(form, next="//evil.example"), bob)
        self.assertEqual(r.getheader("Location"), "/")
        # front page (hot and new) and profile
        self.assertIn("Hello &lt;script&gt;", self.req("GET", "/?sort=new")[1])
        self.assertIn("/b/general", self.req("GET", "/")[1])
        self.assertIn("alice", self.req("GET", "/u/alice")[1])
        self.assertEqual(self.req("GET", "/u/nobody")[0].status, 404)
        self.assertEqual(self.req("GET", "/b/x")[0].status, 404)            # board names need 2+ characters
        self.assertEqual(self.req("GET", "/b/general/99999")[0].status, 404)

    def test_cross_site_vote_is_blocked(self):
        bob = self.signup("mallory")
        r, _ = self.req("POST", "/vote", {"kind": "post", "id": "1", "direction": "up"}, bob, headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(r.status, 403)

    def test_login_logout(self):
        self.signup("carol")
        jar = {}
        r, d = self.req("POST", "/login", {"username": "carol", "password": "nope-nope"}, jar)
        self.assertEqual(r.status, 200)
        self.assertIn("Wrong username or password", d)
        r, _ = self.req("POST", "/login", {"username": "carol", "password": "password-carol", "next": "/u/carol"}, jar)
        self.assertEqual((r.status, r.getheader("Location")), (302, "/u/carol"))
        self.assertIn("log out", self.req("GET", "/", jar=jar)[1])
        self.req("POST", "/logout", {}, jar)
        self.assertIn("log in", self.req("GET", "/", jar=jar)[1])


class Video(Site):
    example = "video_site.nyx"

    def multipart(self, title, filename, data):
        b = "----t" + os.urandom(6).hex()
        body = ('--%s\r\nContent-Disposition: form-data; name="title"\r\n\r\n%s\r\n--%s\r\nContent-Disposition: form-data; '
                'name="video"; filename="%s"\r\nContent-Type: video/mp4\r\n\r\n' % (b, title, b, filename)).encode() + data + \
               ("\r\n--%s--\r\n" % b).encode()
        return body, {"Content-Type": "multipart/form-data; boundary=" + b}

    def test_upload_seek_and_live_chat(self):
        uploader = self.signup("uma")
        before = set(os.listdir(tempfile.gettempdir()))
        video = os.urandom(5 * 1024 * 1024 + 123)
        body, h = self.multipart("My <b>clip</b>", "../clip.mp4", video)
        r, d = self.req("POST", "/upload", jar=uploader, headers=h, raw=body)
        self.assertEqual(r.status, 302, d)
        watch = r.getheader("Location")
        vid = watch.rsplit("/", 1)[1]
        self.assertEqual(leftovers(before), [])
        # the file lives outside the web folder and can't be fetched by name
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "data", vid + ".mp4")))
        self.assertEqual(self.req("GET", "/data/%s.mp4" % vid)[0].status, 404)
        # watch page, whole file, seeking
        self.assertIn("My &lt;b&gt;clip&lt;/b&gt;", self.req("GET", watch)[1])
        r, d = self.req("GET", "/video/" + vid)
        self.assertEqual((r.status, d == video, r.getheader("Content-Type")), (200, True, "video/mp4"))
        r, d = self.req("GET", "/video/" + vid, headers={"Range": "bytes=1000000-1000999"})
        self.assertEqual((r.status, d == video[1000000:1001000]), (206, True))
        r, d = self.req("GET", "/video/" + vid, headers={"Range": "bytes=-10"})
        self.assertEqual((r.status, d == video[-10:]), (206, True))
        self.assertIn("1 views", self.req("GET", watch)[1])             # only the playback start counted, not the seeks
        # wrong types are refused
        body, h = self.multipart("virus", "x.exe", b"MZ" + os.urandom(50))
        self.assertIn("Allowed:", self.req("POST", "/upload", jar=uploader, headers=h, raw=body)[1])
        # anonymous can't upload
        r, _ = self.req("GET", "/upload")
        self.assertEqual(r.status, 302)
        # live chat: logged-in user writes, an anonymous viewer reads
        cookie = "; ".join("%s=%s" % kv for kv in uploader.items())
        a, head, _ = ws_open(self.port, "/chat/" + vid, cookie=cookie)
        b, _, _ = ws_open(self.port, "/chat/" + vid)
        self.assertIn("welcome, uma", json.loads(ws_recv(a)[1])["text"])
        self.assertIn("read along", json.loads(ws_recv(b)[1])["text"])
        time.sleep(0.3)
        ws_send(b, "I am not logged in")                               # ignored
        ws_send(a, "hello viewers")
        msg = json.loads(ws_recv(b)[1])
        self.assertEqual((msg["user"], msg["text"]), ("uma", "hello viewers"))
        self.assertEqual(json.loads(ws_recv(a)[1])["text"], "hello viewers")   # nothing from the anonymous one came before
        a.close()
        b.close()
        self.assertEqual(self.req("GET", "/chat/9999")[0].status, 404)

    def test_views_count_on_playback_start(self):
        u = self.signup("vic")
        body, h = self.multipart("Counted", "c.webm", os.urandom(3000))
        vid = self.req("POST", "/upload", jar=u, headers=h, raw=body)[0].getheader("Location").rsplit("/", 1)[1]
        for _ in range(3):
            self.req("GET", "/video/" + vid, headers={"Range": "bytes=0-99"})
        self.req("GET", "/video/" + vid, headers={"Range": "bytes=100-199"})
        self.assertIn("3 views", self.req("GET", "/watch/" + vid)[1])


PG = os.environ.get("NYX_TEST_PG")


@unittest.skipIf(not PG, "set NYX_TEST_PG=postgres://... to run the forum on PostgreSQL")
class ForumOnPostgres(Forum):
    env = {"DATABASE_URL": PG or ""}

    @classmethod
    def setUpClass(cls):
        import nyx
        con = nyx.DB(PG)
        for t in ("votes", "comments", "posts", "videos", "nyx_users", "nyx_cache", "nyx_rate", "nyx_jobs", "nyx_events", "nyx_metrics"):
            con.script("DROP TABLE IF EXISTS %s" % t)
        super().setUpClass()


if __name__ == "__main__":
    unittest.main(verbosity=1)
