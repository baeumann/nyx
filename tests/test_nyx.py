#!/usr/bin/env python3
"""Tests for nyx.   python tests/test_nyx.py           (or: nython tests/test_nyx.py)
Set NYX_RUN to test through another launcher, e.g.  NYX_RUN="nython" python tests/test_nyx.py"""
import http.client, json, os, shutil, socket, subprocess, sys, tempfile, time, unittest, urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
import nyx


def render(src, **ns):
    code, _ = nyx.compile_template(src, "t.pyp")
    out = []
    g = {"_w": out.append, "_e": nyx.e, "_f": nyx.FILTERS}
    g.update(ns)
    exec(code, g)
    return "".join(out)


class Compiler(unittest.TestCase):
    def test_text_and_expressions(self):
        self.assertEqual(render("a{{ 1 + 1 }}b"), "a2b")

    def test_escaping_and_filters(self):
        self.assertEqual(render("{{ x }}", x="<b>&\"'"), "&lt;b&gt;&amp;&quot;&#x27;")
        self.assertEqual(render("{{ x | safe }}", x="<b>"), "<b>")
        self.assertEqual(render("[{{ None }}]"), "[]")
        self.assertEqual(render("{{ n | upper | truncate(3) }}", n="hello"), "HE\u2026")
        self.assertEqual(render("{{ a | default('z') }}{{ b | default('z') }}", a=1, b=None), "1z")
        self.assertEqual(render("{{ 1 or 2 }}{{ 3 | tojson }}"), "13")
        self.assertIn("\\u003c", render("{{ x | tojson }}", x="</script>"))

    def test_if_elif_else(self):
        src = "{% if x == 1 %}one{% elif x == 2 %}two{% else %}many{% end %}"
        self.assertEqual([render(src, x=i) for i in (1, 2, 3)], ["one", "two", "many"])

    def test_loops_nesting_and_end_names(self):
        src = "{% for i in range(2) %}{% for j in range(2) %}{{ i }}{{ j }} {% endfor %}{% endfor %}"
        self.assertEqual(render(src), "00 01 10 11 ")

    def test_tags_alone_on_a_line_leave_no_blank_line(self):
        src = "<ul>\n{% for i in range(2) %}\n  <li>{{ i }}</li>\n{% end %}\n</ul>\n"
        self.assertEqual(render(src), "<ul>\n  <li>0</li>\n  <li>1</li>\n</ul>\n")

    def test_python_section(self):
        self.assertEqual(render("---\nx = 5\nfor i in range(3):\n    x += i\n---\nx={{ x }}"), "x=8")

    def test_set_comment_try_empty_block(self):
        self.assertEqual(render("{# note #}{% set y = 2 %}{{ y }}"), "2")
        self.assertEqual(render("{% try %}{{ 1 / 0 }}{% except ZeroDivisionError %}zero{% end %}"), "zero")
        self.assertEqual(render("{% for i in range(1) %}{% end %}ok"), "ok")

    def test_errors_name_the_line(self):
        for src, word, line in (("a\n{% if 1 %}x", "end", 2), ("{% end %}", "without", 1), ("{% foo %}", "unknown", 1),
                                ("x\n\n{% set x = %}", "invalid", 3), ("---\nx = (\n---\nhi", "never closed", 2)):
            with self.assertRaises(nyx.TemplateError) as cm:
                render(src)
            self.assertIn(word, str(cm.exception))
            self.assertIn(":%d:" % line, str(cm.exception))


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="nyx-test-")
        cls.www = os.path.join(cls.tmp, "www")
        shutil.copytree(os.path.join(ROOT, "www"), cls.www)
        def w(name, text):
            os.makedirs(os.path.dirname(os.path.join(cls.www, name)), exist_ok=True)
            with open(os.path.join(cls.www, name), "w", encoding="utf-8") as f:
                f.write(text)
        w("hello.pyp", '---\nlayout = None\nname = query.get("n", "x")\n---\nHello {{ name }}')
        w("post.pyp", "{{ method }}:{{ form.get('a') }}:{{ len(files) }}")
        w("boom.pyp", "---\n1 / 0\n---\n")
        w("old.pyp", '---\nredirect("/hello?n=moved", 301)\n---\n')
        w("cookie.pyp", '---\ncookie("c", "v w")\nheader("X-Test", "1")\n---\nok')
        w("_private.pyp", "secret")
        w("notes.db", "secret")
        w("stat.txt", "static text")
        w("dir/index.pyp", "dir index")
        w("shop/[cat]/[item].pyp", "item {{ params['cat'] }}/{{ params['item'] }}")
        w("shop/[cat]/index.pyp", "cat {{ params['cat'] }}")
        w("docs/[...path].pyp", "docs {{ params['path'] }}")
        w("data.pyp", "---\nsend_json({'got': request.json})\n---\n")
        w("plain.pyp", "---\nlayout = None\n---\nno layout")
        w("titled.pyp", '---\ntitle = "My title"\n---\nbody')
        w("hx.pyp", "fragment")
        cls.port = free_port()
        run = os.environ.get("NYX_RUN", sys.executable).split()
        cls.proc = subprocess.Popen(run + [os.path.join(ROOT, "nyx.py"), cls.www, "--port", str(cls.port), "--threads",
                                           "4"], cwd=cls.tmp, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", cls.port), 0.2).close()
                break
            except OSError:
                time.sleep(0.1)

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(10)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def req(self, method, path, body=None, headers=None, conn=None):
        c = conn or http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        data = r.read()
        if not conn:
            c.close()
        return r, data

    def test_page_and_query(self):
        r, d = self.req("GET", "/hello?n=%3Cb%3E")
        self.assertEqual(r.status, 200)
        self.assertIn(b"Hello &lt;b&gt;", d)
        self.assertTrue(r.getheader("Content-Type").startswith("text/html"))

    def test_layout_wraps_pages_and_can_be_switched_off(self):
        _, d = self.req("GET", "/titled")
        self.assertIn(b"<title>My title</title>", d)
        self.assertIn(b"body", d)
        self.assertEqual(self.req("GET", "/plain")[1], b"no layout")
        _, d = self.req("GET", "/hx", headers={"HX-Request": "true"})
        self.assertEqual(d, b"fragment")                                  # htmx fragments get no layout
        self.assertIn(b"<html", self.req("GET", "/hx")[1])

    def test_index_and_clean_urls(self):
        self.assertEqual(self.req("GET", "/")[0].status, 200)
        self.assertIn(b"Hello a", self.req("GET", "/hello?n=a")[1])
        self.assertIn(b"dir index", self.req("GET", "/dir")[1])
        self.assertIn(b"dir index", self.req("GET", "/dir/")[1])
        self.assertEqual(self.req("GET", "/hello.pyp")[0].status, 404)    # one URL per page

    def test_route_parameters(self):
        self.assertIn(b"item a/b", self.req("GET", "/shop/a/b")[1])
        self.assertIn(b"cat a", self.req("GET", "/shop/a")[1])
        self.assertIn(b"docs x/y/z", self.req("GET", "/docs/x/y/z")[1])
        self.assertIn(b"User 42", self.req("GET", "/users/42")[1])
        self.assertEqual(self.req("GET", "/users/abc")[0].status, 404)

    def test_404_uses_error_page(self):
        r, d = self.req("GET", "/nope")
        self.assertEqual(r.status, 404)
        self.assertIn(b"nothing at this address", d)

    def test_private_and_blocked_files(self):
        for p in ("/_private.pyp", "/_layout.pyp", "/notes.db", "/.nyx_secret", "/%2e%2e/nyx.py", "/../nyx.py",
                  "/..%2f..%2fetc/passwd", "/%00", "/css/..%5c..%5cnyx.py", "/boom.pyp"):
            self.assertIn(self.req("GET", p)[0].status, (400, 404), p)

    def test_static_file_and_304(self):
        r, d = self.req("GET", "/stat.txt")
        self.assertEqual((r.status, d), (200, b"static text"))
        self.assertTrue(r.getheader("Content-Type").startswith("text/plain"))
        r2, _ = self.req("GET", "/stat.txt", headers={"If-None-Match": r.getheader("ETag")})
        self.assertEqual(r2.status, 304)
        self.assertEqual(self.req("POST", "/stat.txt", body=b"x")[0].status, 405)

    def test_post_forms(self):
        r, d = self.req("POST", "/post", body="a=1%202&b=3", headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertIn(b"POST:1 2:0", d)
        b = "--XX\r\nContent-Disposition: form-data; name=\"a\"\r\n\r\nhi\r\n--XX\r\nContent-Disposition: form-data; " \
            "name=\"f\"; filename=\"x.txt\"\r\nContent-Type: text/plain\r\n\r\nDATA\r\n--XX--\r\n"
        r, d = self.req("POST", "/post", body=b, headers={"Content-Type": "multipart/form-data; boundary=XX"})
        self.assertIn(b"POST:hi:1", d)

    def test_json_in_and_out(self):
        r, d = self.req("POST", "/data", body=json.dumps({"x": [1, 2]}), headers={"Content-Type": "application/json"})
        self.assertEqual(json.loads(d), {"got": {"x": [1, 2]}})
        self.assertEqual(r.getheader("Content-Type"), "application/json")
        r, _ = self.req("POST", "/data", body="{bad", headers={"Content-Type": "application/json"})
        self.assertEqual(r.status, 400)

    def test_cross_site_posts_are_blocked(self):
        form = {"Content-Type": "application/x-www-form-urlencoded"}
        host = "127.0.0.1:%d" % self.port
        self.assertEqual(self.req("POST", "/post", body="a=1", headers=dict(form, Origin="http://" + host))[0].status, 200)
        self.assertEqual(self.req("POST", "/post", body="a=1", headers=dict(form, Origin="http://evil.example"))[0].status, 403)
        self.assertEqual(self.req("POST", "/post", body="a=1", headers=dict(form, **{"Sec-Fetch-Site": "cross-site"}))[0].status, 403)
        self.assertEqual(self.req("POST", "/post", body="a=1", headers=dict(form, **{"Sec-Fetch-Site": "same-origin"}))[0].status, 200)
        self.assertEqual(self.req("POST", "/post", body="a=1", headers=form)[0].status, 200)     # curl, scripts

    def test_redirect_cookie_header(self):
        r, _ = self.req("GET", "/old")
        self.assertEqual((r.status, r.getheader("Location")), (301, "/hello?n=moved"))
        r, _ = self.req("GET", "/cookie")
        self.assertIn("c=v%20w", r.getheader("Set-Cookie"))
        self.assertIn("HttpOnly", r.getheader("Set-Cookie"))
        self.assertEqual(r.getheader("X-Test"), "1")

    def test_session_cookie_roundtrip_and_tamper(self):
        r, _ = self.req("GET", "/counter")
        sc = r.getheader("Set-Cookie").split(";")[0]
        self.assertTrue(sc.startswith("nyx_session="))
        _, d = self.req("GET", "/counter", headers={"Cookie": sc})
        self.assertIn(b"<strong>2</strong>", d)
        bad = sc[:-3] + ("AAA" if not sc.endswith("AAA") else "BBB")
        _, d = self.req("GET", "/counter", headers={"Cookie": bad})
        self.assertIn(b"<strong>1</strong>", d)                      # a forged cookie starts a fresh session

    def test_guestbook(self):
        form = {"Content-Type": "application/x-www-form-urlencoded"}
        r, _ = self.req("POST", "/guestbook", body="name=&message=b", headers=form)
        self.assertIn(b"Please fill in both fields", self.req("POST", "/guestbook", body="name=&message=b", headers=form)[1])
        body = urllib.parse.urlencode({"name": "Ann", "message": "<script>x</script>"})
        r, _ = self.req("POST", "/guestbook", body=body, headers=form)
        self.assertEqual((r.status, r.getheader("Location")), (302, "/guestbook"))
        _, d = self.req("GET", "/guestbook")
        self.assertIn(b"&lt;script&gt;x&lt;/script&gt;", d)
        self.assertNotIn(b"<script>x", d)

    def test_error_in_page_shows_template_line_in_debug(self):
        r, d = self.req("GET", "/boom")
        self.assertEqual(r.status, 500)
        self.assertIn(b"ZeroDivisionError", d)
        self.assertIn(b"boom.pyp", d)
        self.assertIn(b"line 2", d)

    def test_keep_alive_and_head(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        for i in range(5):
            r, d = self.req("GET", "/hello?n=%d" % i, conn=c)
            self.assertEqual(d, b"Hello %d" % i)
        r, d = self.req("HEAD", "/hello?n=1", conn=c)
        self.assertEqual((r.status, d), (200, b""))
        self.assertEqual(r.getheader("Content-Length"), "7")
        c.close()

    def test_pipelining_and_chunked_body(self):
        s = socket.create_connection(("127.0.0.1", self.port), 5)
        s.sendall(b"GET /hello?n=1 HTTP/1.1\r\nHost: x\r\n\r\nGET /hello?n=2 HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        buf = b""
        while True:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
        s.close()
        self.assertEqual((buf.count(b"HTTP/1.1 200"), b"Hello 1" in buf, b"Hello 2" in buf), (2, True, True))
        s = socket.create_connection(("127.0.0.1", self.port), 5)
        s.sendall(b"POST /post HTTP/1.1\r\nHost: x\r\nConnection: close\r\nContent-Type: application/x-www-form-urlencoded\r\n"
                  b"Transfer-Encoding: chunked\r\n\r\n3\r\na=7\r\n0\r\n\r\n")
        buf = b""
        while True:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
        s.close()
        self.assertIn(b"POST:7:0", buf)

    def test_bad_requests(self):
        s = socket.create_connection(("127.0.0.1", self.port), 5)
        s.sendall(b"NONSENSE\r\n\r\n")
        self.assertIn(b"400", s.recv(200))
        s.close()
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", "/post", body=b"x", headers={"Content-Length": str(50 * 1024 * 1024)})
        self.assertEqual(c.getresponse().status, 413)
        c.close()


if __name__ == "__main__":
    unittest.main(verbosity=1)
