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
    g = {"_w": out.append, "_e": nyx.e}
    g.update(ns)
    exec(code, g)
    return "".join(out)


class Compiler(unittest.TestCase):
    def test_text_and_expressions(self):
        self.assertEqual(render("a<?= 1 + 1 ?>b"), "a2b")

    def test_escaping(self):
        self.assertEqual(render("<?= x ?>", x="<b>&\"'"), "&lt;b&gt;&amp;&quot;&#x27;")
        self.assertEqual(render("<?= nyx.Raw(x) ?>", x="<b>", nyx=nyx), "<b>")
        self.assertEqual(render("[<?= None ?>]"), "[]")

    def test_if_else(self):
        src = "<?py if x: ?>YES<?py else: ?>NO<?py end ?>!"
        self.assertEqual(render(src, x=1), "YES!")
        self.assertEqual(render(src, x=0), "NO!")

    def test_elif(self):
        src = "<?py if x == 1: ?>one<?py elif x == 2: ?>two<?py else: ?>many<?py end ?>"
        self.assertEqual([render(src, x=i) for i in (1, 2, 3)], ["one", "two", "many"])

    def test_loops_and_nesting(self):
        src = "<?py for i in range(2): ?>\n<?py for j in range(2): ?>\n<?= i ?><?= j ?> \n<?py end ?>\n<?py end ?>\n"
        self.assertEqual(render(src), "00 \n01 \n10 \n11 \n")

    def test_self_contained_block(self):
        self.assertEqual(render("<?py\nfor i in range(3):\n    _w(str(i))\n?>done"), "012done")

    def test_block_open_inside_block(self):
        src = "<?py\nfor i in range(2):\n    if i:\n?>X<?py end ?>-<?py end ?>"
        self.assertEqual(render(src), "-X-")

    def test_try(self):
        self.assertEqual(render("<?py try: ?>a<?= 1 / 0 ?><?py except ZeroDivisionError: ?>zero<?py end ?>"), "azero")

    def test_newline_after_code_tag_is_swallowed(self):
        self.assertEqual(render("<?py x = 1 ?>\nA\n"), "A\n")

    def test_errors_name_the_line(self):
        for src, word in (("a\n<?py if 1: ?>x", "end"), ("<?py end ?>", "without"), ("x\n\n<?py x = ?>", "invalid")):
            with self.assertRaises(nyx.TemplateError) as cm:
                render(src)
            self.assertIn(word, str(cm.exception))
        with self.assertRaises(nyx.TemplateError) as cm:
            render("x\n\n<?py x = ?>")
        self.assertIn(":3:", str(cm.exception))

    def test_xml_declaration_is_text(self):
        self.assertEqual(render('<?xml version="1.0"?><a/>'), '<?xml version="1.0"?><a/>')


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
            with open(os.path.join(cls.www, name), "w") as f:
                f.write(text)
        w("hello.pyp", '<?py name = GET.get("n", "x") ?>Hello <?= name ?>')
        w("post.pyp", "<?= request.method ?>:<?= POST.get('a') ?>:<?= len(FILES) ?>")
        w("boom.pyp", "<?py 1 / 0 ?>")
        w("old.pyp", '<?py redirect("/hello?n=moved", 301) ?>')
        w("cookie.pyp", '<?py cookie("c", "v w"); header("X-Test", "1") ?>ok')
        w("echo.pyp", "<?py echo('<b>raw</b>', 5) ?>")
        w("_private.pyp", "secret")
        w("notes.db", "secret")
        w("stat.txt", "static text")
        w("dir/index.pyp", "dir index")
        w("pi/index.pyp", "pi:<?= request.path_info ?>")
        w("data.pyp", "<?py data = request.json(); json_out({'got': data}) ?>")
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
        self.assertEqual((r.status, d), (200, b"Hello &lt;b&gt;"))
        self.assertTrue(r.getheader("Content-Type").startswith("text/html"))

    def test_index_and_clean_urls(self):
        self.assertEqual(self.req("GET", "/")[0].status, 200)
        self.assertEqual(self.req("GET", "/hello.pyp?n=a")[1], b"Hello a")
        self.assertEqual(self.req("GET", "/dir")[1], b"dir index")
        self.assertEqual(self.req("GET", "/dir/")[1], b"dir index")

    def test_path_info(self):
        self.assertEqual(self.req("GET", "/pi/a/b")[1], b"pi:/a/b")
        self.assertIn(b"/users/", self.req("GET", "/users/42")[1])

    def test_404_uses_error_page(self):
        r, d = self.req("GET", "/nope")
        self.assertEqual(r.status, 404)
        self.assertIn(b"not found", d)
        self.assertEqual(self.req("GET", "/users/abc")[0].status, 404)

    def test_private_and_blocked_files(self):
        for p in ("/_private.pyp", "/_header.pyp", "/notes.db", "/.nyx_secret", "/%2e%2e/nyx.py", "/../nyx.py",
                  "/..%2f..%2fetc/passwd", "/%00", "/css/..%5c..%5cnyx.py"):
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
        self.assertEqual(d, b"POST:1 2:0")
        b = "--XX\r\nContent-Disposition: form-data; name=\"a\"\r\n\r\nhi\r\n--XX\r\nContent-Disposition: form-data; " \
            "name=\"f\"; filename=\"x.txt\"\r\nContent-Type: text/plain\r\n\r\nDATA\r\n--XX--\r\n"
        r, d = self.req("POST", "/post", body=b, headers={"Content-Type": "multipart/form-data; boundary=XX"})
        self.assertEqual(d, b"POST:hi:1")

    def test_json_in_and_out(self):
        r, d = self.req("POST", "/data", body=json.dumps({"x": [1, 2]}), headers={"Content-Type": "application/json"})
        self.assertEqual(json.loads(d), {"got": {"x": [1, 2]}})
        self.assertEqual(r.getheader("Content-Type"), "application/json")

    def test_redirect_cookie_header_echo(self):
        r, _ = self.req("GET", "/old")
        self.assertEqual((r.status, r.getheader("Location")), (301, "/hello?n=moved"))
        r, _ = self.req("GET", "/cookie")
        self.assertIn("c=v%20w", r.getheader("Set-Cookie"))
        self.assertIn("HttpOnly", r.getheader("Set-Cookie"))
        self.assertEqual(r.getheader("X-Test"), "1")
        self.assertEqual(self.req("GET", "/echo")[1], b"<b>raw</b>5")

    def test_session_cookie_roundtrip_and_tamper(self):
        r, _ = self.req("GET", "/counter")
        sc = r.getheader("Set-Cookie").split(";")[0]
        self.assertTrue(sc.startswith("nyx_session="))
        _, d = self.req("GET", "/counter", headers={"Cookie": sc})
        self.assertIn(b"<strong>2</strong>", d)
        bad = sc[:-3] + ("AAA" if not sc.endswith("AAA") else "BBB")
        _, d = self.req("GET", "/counter", headers={"Cookie": bad})
        self.assertIn(b"<strong>1</strong>", d)                      # a forged cookie starts a fresh session

    def test_csrf_and_guestbook(self):
        r, d = self.req("GET", "/guestbook")
        sc = r.getheader("Set-Cookie").split(";")[0]
        token = d.decode().split('name="_csrf" value="')[1].split('"')[0]
        form = {"Content-Type": "application/x-www-form-urlencoded", "Cookie": sc}
        r, _ = self.req("POST", "/guestbook", body="name=a&message=b", headers=form)
        self.assertEqual(r.status, 403)
        body = urllib.parse.urlencode({"name": "Ann", "message": "<script>x</script>", "_csrf": token})
        r, _ = self.req("POST", "/guestbook", body=body, headers=form)
        self.assertEqual((r.status, r.getheader("Location")), (302, "/guestbook"))
        _, d = self.req("GET", "/guestbook", headers={"Cookie": sc})
        self.assertIn(b"&lt;script&gt;x&lt;/script&gt;", d)
        self.assertNotIn(b"<script>x", d)

    def test_error_in_page_shows_template_line_in_debug(self):
        r, d = self.req("GET", "/boom")
        self.assertEqual(r.status, 500)
        self.assertIn(b"ZeroDivisionError", d)
        self.assertIn(b"boom.pyp", d)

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
