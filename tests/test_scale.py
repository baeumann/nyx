#!/usr/bin/env python3
"""Tests for the nyx 3 features: streaming/Range/gzip/uploads, SSE and WebSockets, accounts, cache, rate limits,
background jobs, several workers, PostgreSQL (when NYX_TEST_PG is set).   python tests/test_scale.py
Set NYX_RUN to test through another launcher, e.g.  NYX_RUN="nython" python tests/test_scale.py"""
import base64, gzip, hashlib, http.client, json, os, shutil, socket, struct, subprocess, sys, tempfile, threading, time
import unittest, urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
import nyx


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def write(base, name, text, mode="w"):
    p = os.path.join(base, name)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, mode, **({} if "b" in mode else {"encoding": "utf-8"})) as f:
        f.write(text)


BIG = os.urandom(3 * 1024 * 1024 + 17)
SITE = {
    "_layout.pyp": "<html>{{ content }}</html>",
    "dl.pyp": '---\nlayout = None\nsend_file(os.path.join(site.root, "big.bin"))\n---\n',
    "named.pyp": '---\nsend_file(os.path.join(site.root, "note.txt"), download_name="my note.txt")\n---\n',
    "gen.pyp": '---\nlayout = None\nimport time as _t\ndef lines():\n    for i in range(5):\n        yield "line %d\\n" % i\nstream(lines())\n---\n',
    "up.pyp": '---\nlayout = None\nimport hashlib\nf = files["f"]\nsend_json({"name": f.safe_name, "size": f.size, "sha": hashlib.sha256(f.data).hexdigest(), "a": form.get("a"), "fields": sorted(form)})\n---\n',
    "upsave.pyp": '---\nlayout = None\nfiles["f"].save(os.path.join(site.root, "saved.bin"))\nsend("saved")\n---\n',
    "events.pyp": '---\nsse("room")\n---\n',
    "pub.pyp": '---\npublish("room", {"x": form.get("x")})\nsend("ok")\n---\n',
    "ws.pyp": '---\ndef on_open(ws):\n    ws.subscribe("chat")\n    ws.send({"hello": 1})\ndef on_message(ws, msg):\n    if msg == "bye":\n        ws.close()\n    elif isinstance(msg, bytes):\n        ws.send(msg[::-1])\n    else:\n        publish("chat", {"msg": msg})\nwebsocket(on_open=on_open, on_message=on_message)\n---\n',
    "text.pyp": '---\nlayout = None\n---\n' + "hello world " * 200,
    "slow.pyp": '---\nlayout = None\ntime.sleep(0.3)\nsend("slow")\n---\n',
    "ping.pyp": '---\nlayout = None\nsend("pong")\n---\n',
    "register.pyp": '---\nlayout = None\ntry:\n    u = auth.register(form.get("u"), form.get("p"), form.get("e") or None)\n    send_json(u)\nexcept ValueError as ex:\n    send_json({"error": str(ex)}, 400)\n---\n',
    "login.pyp": '---\nlayout = None\nu = auth.login(form.get("u"), form.get("p"))\nsend_json(u or {"error": "bad login"}, 200 if u else 401)\n---\n',
    "logout.pyp": '---\nlayout = None\nauth.logout()\nsend("bye")\n---\n',
    "me.pyp": '---\nlayout = None\nsend_json(user)\n---\n',
    "secret.pyp": '---\nlayout = None\nlogin_required()\nsend("secret for " + user["username"])\n---\n',
    "admin.pyp": '---\nlayout = None\nrequire_role("admin")\nsend("admin area")\n---\n',
    "makeadmin.pyp": '---\nlayout = None\nauth.set_role(int(form["id"]), "admin")\nsend("ok")\n---\n',
    "rl.pyp": '---\nlayout = None\nrate_limit("t:" + query.get("k", "a"), 3, 60)\nsend("ok")\n---\n',
    "cache.pyp": '---\nlayout = None\nn = cache.remember("k", 60, lambda: {"t": time.time()})\nsend_json(n)\n---\n',
    "enq.pyp": '---\nlayout = None\njobs.enqueue("mark", path=os.path.join(site.root, "job.out"), text=form.get("t", "x"))\njobs.enqueue("broken")\nsend("queued")\n---\n',
    "dbinsert.pyp": '---\nlayout = None\ndb.script("CREATE TABLE IF NOT EXISTS items (id %s, name VARCHAR(50))" % db.pk)\nname = query.get("n", "x")\ni = db.insert("items", name=name)\nsend_json({"id": i, "rows": db.query("SELECT * FROM items WHERE name = ?", name)[:1]})\n---\n',
    "_jobs/mark.py": "def run(path, text):\n    with open(path, 'a') as f:\n        f.write(text + '\\n')\n",
    "_jobs/broken.py": "def run():\n    raise RuntimeError('nope')\n",
    "note.txt": "a note",
}


def start(www, port, *extra, env=None, cwd=None):
    run = os.environ.get("NYX_RUN", sys.executable).split()
    e = dict(os.environ, **(env or {}))
    p = subprocess.Popen(run + [os.path.join(ROOT, "nyx.py"), www, "--port", str(port)] + list(extra), cwd=cwd or os.path.dirname(www),
                         env=e, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            return p
        except OSError:
            if p.poll() is not None:
                raise RuntimeError("server died: " + p.stdout.read().decode())
            time.sleep(0.1)
    raise RuntimeError("server did not start")


# ── a tiny WebSocket / SSE client ──────────────────────────────────────────────────────────────────────────────
def recv_exact(s, n):
    b = b""
    while len(b) < n:
        c = s.recv(n - len(b))
        if not c:
            raise EOFError
        b += c
    return b


def ws_open(port, path, origin=None, cookie=None):
    s = socket.create_connection(("127.0.0.1", port), 5)
    s.settimeout(5)
    key = base64.b64encode(os.urandom(16)).decode()
    req = "GET %s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: %s\r\n" \
          "Sec-WebSocket-Version: 13\r\n" % (path, port, key)
    if origin:
        req += "Origin: %s\r\n" % origin
    if cookie:
        req += "Cookie: %s\r\n" % cookie
    s.sendall((req + "\r\n").encode())
    head = b""
    while b"\r\n\r\n" not in head:
        head += s.recv(1)
    return s, head.decode(), key


def ws_send(s, payload, op=1):
    data = payload.encode() if isinstance(payload, str) else payload
    mask = os.urandom(4)
    n = len(data)
    head = bytes([0x80 | op]) + (bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack(">H", n)
                                 if n < 65536 else bytes([0x80 | 127]) + struct.pack(">Q", n))
    s.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))


def ws_recv(s):
    b = recv_exact(s, 2)
    op, n = b[0] & 0x0f, b[1] & 0x7f
    if n == 126:
        n = struct.unpack(">H", recv_exact(s, 2))[0]
    elif n == 127:
        n = struct.unpack(">Q", recv_exact(s, 8))[0]
    data = recv_exact(s, n)
    return op, (data.decode() if op == 1 else data)


def sse_open(port, path):
    s = socket.create_connection(("127.0.0.1", port), 5)
    s.settimeout(5)
    s.sendall(("GET %s HTTP/1.1\r\nHost: x\r\nAccept: text/event-stream\r\n\r\n" % path).encode())
    head = b""
    while b"\r\n\r\n" not in head:
        head += s.recv(1)
    return s, head.decode()


def sse_events(s, count, timeout=5):
    buf, out, end = b"", [], time.time() + timeout
    s.settimeout(0.5)
    while len(out) < count and time.time() < end:
        try:
            c = s.recv(4096)
        except socket.timeout:
            continue
        if not c:
            break
        buf += c
        while b"\n\n" in buf:
            ev, _, buf = buf.partition(b"\n\n")
            lines = [l for l in ev.decode().split("\n") if l and not l.startswith(":") and not l.startswith("retry")]
            if lines:
                out.append(lines)
    return out


def leftovers(before, wait=3.0):
    """New nyx temp files in the temp folder since `before` (waits a moment: other tests' servers share the folder)."""
    end = time.time() + wait
    while True:
        new = [f for f in set(os.listdir(tempfile.gettempdir())) - before if f.startswith(("nyx-body-", "nyx-up-"))]
        if not new or time.time() > end:
            return new
        time.sleep(0.1)


class Base(unittest.TestCase):
    extra = ()
    env = None

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="nyx-scale-")
        cls.www = os.path.join(cls.tmp, "www")
        os.makedirs(cls.www)
        for k, v in SITE.items():
            write(cls.www, k, v)
        write(cls.www, "big.bin", BIG, "wb")
        cls.port = free_port()
        cls.proc = start(cls.www, cls.port, "--threads", "4", *cls.extra, env=dict(cls.env or {}, NYX_SECRET="test-secret"))

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(5)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def req(self, method, path, body=None, headers=None, cookie=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        h = dict(headers or {})
        if cookie:
            h["Cookie"] = cookie
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r, data

    def post(self, path, fields, cookie=None):
        return self.req("POST", path, urllib.parse.urlencode(fields), {"Content-Type": "application/x-www-form-urlencoded"}, cookie)


class Streaming(Base):
    def test_big_file_is_streamed_whole(self):
        r, d = self.req("GET", "/big.bin")
        self.assertEqual((r.status, len(d), d == BIG), (200, len(BIG), True))
        self.assertEqual(r.getheader("Accept-Ranges"), "bytes")

    def test_range_requests(self):
        r, d = self.req("GET", "/big.bin", headers={"Range": "bytes=100-199"})
        self.assertEqual((r.status, d), (206, BIG[100:200]))
        self.assertEqual(r.getheader("Content-Range"), "bytes 100-199/%d" % len(BIG))
        r, d = self.req("GET", "/big.bin", headers={"Range": "bytes=%d-" % (len(BIG) - 10)})
        self.assertEqual((r.status, d), (206, BIG[-10:]))
        r, d = self.req("GET", "/big.bin", headers={"Range": "bytes=-5"})
        self.assertEqual((r.status, d), (206, BIG[-5:]))
        r, d = self.req("GET", "/big.bin", headers={"Range": "bytes=%d-" % (len(BIG) + 5)})
        self.assertEqual((r.status, r.getheader("Content-Range")), (416, "bytes */%d" % len(BIG)))
        r, d = self.req("GET", "/big.bin", headers={"Range": "bytes=0-1,5-6"})        # several ranges: whole file
        self.assertEqual((r.status, len(d)), (200, len(BIG)))
        r, d = self.req("GET", "/big.bin", headers={"Range": "bytes=0-9", "If-Range": '"stale"'})
        self.assertEqual((r.status, len(d)), (200, len(BIG)))

    def test_range_on_small_cached_file_and_head(self):
        r, d = self.req("GET", "/note.txt", headers={"Range": "bytes=2-5"})
        self.assertEqual((r.status, d), (206, b"note"))
        r, d = self.req("HEAD", "/big.bin")
        self.assertEqual((r.status, d, r.getheader("Content-Length")), (200, b"", str(len(BIG))))

    def test_send_file_from_a_page(self):
        r, d = self.req("GET", "/dl", headers={"Range": "bytes=0-3"})
        self.assertEqual((r.status, d), (206, BIG[:4]))
        r, d = self.req("GET", "/named")
        self.assertEqual(d, b"a note")
        self.assertIn("my%20note.txt", r.getheader("Content-Disposition"))

    def test_generator_streams_chunked(self):
        r, d = self.req("GET", "/gen")
        self.assertEqual(r.getheader("Transfer-Encoding"), "chunked")
        self.assertEqual(d, b"".join(b"line %d\n" % i for i in range(5)))

    def test_gzip_for_pages_and_static(self):
        r, d = self.req("GET", "/text", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(r.getheader("Content-Encoding"), "gzip")
        self.assertEqual(gzip.decompress(d), ("hello world " * 200).encode())
        r, d = self.req("GET", "/text")
        self.assertIsNone(r.getheader("Content-Encoding"))
        r, d = self.req("GET", "/big.bin", headers={"Accept-Encoding": "gzip"})            # binary: left alone
        self.assertIsNone(r.getheader("Content-Encoding"))

    def multipart(self, fields, files):
        b = "XXbound"
        out = b""
        for k, v in fields.items():
            out += ('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n' % (b, k, v)).encode()
        for k, (fn, data) in files.items():
            out += ('--%s\r\nContent-Disposition: form-data; name="%s"; filename="%s"\r\nContent-Type: application/octet-stream\r\n\r\n' % (b, k, fn)).encode()
            out += data + b"\r\n"
        return out + ("--%s--\r\n" % b).encode(), {"Content-Type": "multipart/form-data; boundary=" + b}

    def test_big_upload_goes_through_disk(self):
        before = set(os.listdir(tempfile.gettempdir()))
        data = os.urandom(6 * 1024 * 1024)
        body, h = self.multipart({"a": "hello"}, {"f": ("../../evil name.bin", data)})
        r, d = self.req("POST", "/up", body, h)
        j = json.loads(d)
        self.assertEqual((r.status, j["size"], j["sha"], j["a"]), (200, len(data), hashlib.sha256(data).hexdigest(), "hello"))
        self.assertEqual(j["name"], "evil_name.bin")                              # safe_name has no path parts
        self.assertEqual(leftovers(before), [])                                    # temp files are cleaned up

    def test_upload_save_moves_the_file(self):
        data = os.urandom(2 * 1024 * 1024 + 5)
        body, h = self.multipart({}, {"f": ("x.bin", data)})
        self.assertEqual(self.req("POST", "/upsave", body, h)[1], b"saved")
        with open(os.path.join(self.www, "saved.bin"), "rb") as f:
            self.assertEqual(f.read(), data)

    def test_upload_with_binary_that_looks_like_a_boundary(self):
        data = (b"\r\n--XXbound\r\n" * 3 + os.urandom(100)) * 20000                 # > 1 MB, boundary-like content inside
        body, h = self.multipart({"a": "1"}, {"f": ("t.bin", data)})
        h = {"Content-Type": "multipart/form-data; boundary=ZZ9"}
        body = b'--ZZ9\r\nContent-Disposition: form-data; name="f"; filename="t.bin"\r\n\r\n' + data + b"\r\n--ZZ9--\r\n"
        j = json.loads(self.req("POST", "/up", body, h)[1])
        self.assertEqual((j["size"], j["sha"]), (len(data), hashlib.sha256(data).hexdigest()))

    def test_upload_limits(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", "/up", body=b"x", headers={"Content-Type": "application/json", "Content-Length": str(50 * 1024 * 1024)})
        self.assertEqual(c.getresponse().status, 413)


class Realtime(Base):
    def test_sse_receives_published_messages(self):
        s, head = sse_open(self.port, "/events")
        self.assertIn("text/event-stream", head)
        time.sleep(0.2)
        self.post("/pub", {"x": "1"})
        self.post("/pub", {"x": "2"})
        evs = sse_events(s, 2)
        s.close()
        self.assertEqual([json.loads(e[0][6:]) for e in evs], [{"x": "1"}, {"x": "2"}])

    def test_many_sse_connections_do_not_block_pages(self):
        socks = [sse_open(self.port, "/events")[0] for _ in range(40)]            # the page pool has only 4 threads
        try:
            t0 = time.time()
            r, d = self.req("GET", "/ping")
            self.assertEqual(d, b"pong")
            self.assertLess(time.time() - t0, 2)
            time.sleep(0.2)
            self.post("/pub", {"x": "all"})
            got = sum(1 for s in socks if sse_events(s, 1, 3))
            self.assertEqual(got, 40)
        finally:
            for s in socks:
                s.close()

    def test_websocket_chat_and_pubsub(self):
        a, head, key = ws_open(self.port, "/ws")
        self.assertIn("101", head)
        accept = base64.b64encode(hashlib.sha1(key.encode() + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest()).decode()
        self.assertIn(accept, head)
        b, _, _ = ws_open(self.port, "/ws")
        self.assertEqual(ws_recv(a), (1, '{"hello": 1}'))
        self.assertEqual(ws_recv(b), (1, '{"hello": 1}'))
        time.sleep(0.2)
        ws_send(a, "hi there")
        for s in (a, b):                                                          # everybody subscribed gets it
            self.assertEqual(json.loads(ws_recv(s)[1]), {"msg": "hi there"})
        ws_send(a, b"\x01\x02\x03", op=2)                                         # binary echo (reversed)
        self.assertEqual(ws_recv(a), (2, b"\x03\x02\x01"))
        ws_send(a, "é" * 70000)                                                   # big frame (64-bit length)
        self.assertEqual(json.loads(ws_recv(b)[1])["msg"], "é" * 70000)
        self.assertEqual(json.loads(ws_recv(a)[1])["msg"], "é" * 70000)           # a hears its own message too
        ws_send(a, "", op=9)                                                      # ping -> pong
        self.assertEqual(ws_recv(a)[0], 10)
        ws_send(a, "bye")                                                         # server closes
        self.assertEqual(ws_recv(a)[0], 8)
        a.close()
        b.close()

    def test_websocket_cross_site_is_refused(self):
        s, head, _ = ws_open(self.port, "/ws", origin="http://evil.example")
        self.assertIn("403", head.split("\r\n")[0])
        s.close()
        s, head, _ = ws_open(self.port, "/ws", origin="http://127.0.0.1:%d" % self.port)
        self.assertIn("101", head)
        s.close()

    def test_websocket_rejects_unmasked_and_bad_handshake(self):
        s, head, _ = ws_open(self.port, "/ws")
        ws_recv(s)
        s.sendall(b"\x81\x02hi")                                                  # clients must mask
        op, data = ws_recv(s)
        self.assertEqual(op, 8)
        self.assertEqual(struct.unpack(">H", data[:2])[0], 1002)
        s.close()
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("GET", "/ws")
        self.assertEqual(c.getresponse().status, 400)


class Accounts(Base):
    def test_register_login_session_logout(self):
        r, d = self.post("/register", {"u": "alice", "p": "correct horse", "e": "a@example.com"})
        self.assertEqual((r.status, json.loads(d)["username"], json.loads(d)["role"]), (200, "alice", "user"))
        self.assertNotIn("pw", json.loads(d))
        r, d = self.post("/register", {"u": "Alice", "p": "another pass"})
        self.assertEqual((r.status, json.loads(d)["error"]), (400, "That username is taken"))
        self.assertIn("8 characters", json.loads(self.post("/register", {"u": "bob", "p": "short"})[1])["error"])
        self.assertIn("Username", json.loads(self.post("/register", {"u": "a b", "p": "longenough"})[1])["error"])
        r, d = self.post("/login", {"u": "alice", "p": "wrong"})
        self.assertEqual(r.status, 401)
        r, d = self.post("/login", {"u": "nobody", "p": "wrong"})
        self.assertEqual(r.status, 401)
        r, d = self.post("/login", {"u": "ALICE", "p": "correct horse"})
        self.assertEqual(r.status, 200)
        cookie = r.getheader("Set-Cookie").split(";")[0]
        self.assertIn("HttpOnly", r.getheader("Set-Cookie"))
        self.assertEqual(json.loads(self.req("GET", "/me", cookie=cookie)[1])["username"], "alice")
        self.assertEqual(self.req("GET", "/me")[1], b"null")
        self.assertEqual(self.req("GET", "/secret", cookie=cookie)[1], b"secret for alice")
        r, d = self.req("POST", "/logout", cookie=cookie)
        cookie2 = r.getheader("Set-Cookie").split(";")[0]
        self.assertEqual(self.req("GET", "/me", cookie=cookie2)[1], b"null")

    def test_login_required_and_roles(self):
        r, _ = self.req("GET", "/secret", headers={"Accept": "text/html"})
        self.assertEqual((r.status, r.getheader("Location")), (302, "/login?next=%2Fsecret"))
        self.assertEqual(self.req("GET", "/secret", headers={"Accept": "application/json"})[0].status, 401)
        self.post("/register", {"u": "carol", "p": "password123"})
        r, d = self.post("/login", {"u": "carol", "p": "password123"})
        cookie, uid = r.getheader("Set-Cookie").split(";")[0], json.loads(d)["id"]
        self.assertEqual(self.req("GET", "/admin", cookie=cookie)[0].status, 403)
        self.post("/makeadmin", {"id": uid})
        time.sleep(5.2)                                                           # the user row is cached for 5 seconds
        self.assertEqual(self.req("GET", "/admin", cookie=cookie)[1], b"admin area")

    def test_tampered_session_is_not_logged_in(self):
        self.post("/register", {"u": "dave", "p": "password123"})
        r, _ = self.post("/login", {"u": "dave", "p": "password123"})
        cookie = r.getheader("Set-Cookie").split(";")[0]
        bad = cookie[:-4] + ("AAAA" if not cookie.endswith("AAAA") else "BBBB")
        self.assertEqual(self.req("GET", "/me", cookie=bad)[1], b"null")

    def test_passwords_are_hashed_with_scrypt(self):
        h = nyx.hash_password("secret pass")
        self.assertTrue(h.startswith("scrypt$"))
        self.assertTrue(nyx.check_password("secret pass", h))
        self.assertFalse(nyx.check_password("secret pasS", h))
        self.assertNotEqual(h, nyx.hash_password("secret pass"))
        self.assertFalse(nyx.check_password("x", "garbage"))

    def test_login_is_rate_limited(self):
        self.post("/register", {"u": "erin", "p": "password123"})
        codes = [self.post("/login", {"u": "erin", "p": "bad%d" % i})[0].status for i in range(12)]
        self.assertEqual(codes[:10], [401] * 10)
        self.assertEqual(codes[10:], [429, 429])
        self.assertEqual(self.post("/login", {"u": "erin", "p": "password123"})[0].status, 429)   # even the right one


class Shared(Base):
    def test_rate_limit_function(self):
        codes = [self.req("GET", "/rl?k=one")[0].status for _ in range(5)]
        self.assertEqual(codes, [200, 200, 200, 429, 429])
        r, _ = self.req("GET", "/rl?k=one")
        self.assertTrue(int(r.getheader("Retry-After")) > 0)
        self.assertEqual(self.req("GET", "/rl?k=two")[0].status, 200)            # other keys are independent

    def test_cache_remember(self):
        a = json.loads(self.req("GET", "/cache")[1])
        time.sleep(0.05)
        b = json.loads(self.req("GET", "/cache")[1])
        self.assertEqual(a, b)

    def test_db_insert_returns_ids(self):
        a = json.loads(self.req("GET", "/dbinsert?n=x1")[1])
        b = json.loads(self.req("GET", "/dbinsert?n=x1")[1])
        self.assertEqual(b["id"], a["id"] + 1)
        self.assertEqual(b["rows"][0]["name"], "x1")

    def test_background_jobs_run_retry_and_fail(self):
        self.post("/enq", {"t": "hello job"})
        out = os.path.join(self.www, "job.out")
        for _ in range(60):
            if os.path.exists(out):
                break
            time.sleep(0.1)
        with open(out, encoding="utf-8") as f:
            self.assertEqual(f.read(), "hello job\n")
        con = nyx.DB(os.path.join(self.tmp, "nyx.db"))
        for _ in range(20):                                                       # the broken job stays in the table, retried later
            rows = con.query("SELECT name, tries, error FROM nyx_jobs")
            if rows and rows[0]["tries"] >= 1:
                break
            time.sleep(0.2)
        self.assertEqual([r["name"] for r in rows], ["broken"])
        self.assertIn("nope", rows[0]["error"])
        self.assertEqual(con.value("SELECT COUNT(*) FROM nyx_jobs WHERE name = 'mark'"), 0)    # finished jobs are removed


@unittest.skipIf(not hasattr(os, "fork"), "workers need fork")
class Workers(Base):
    extra = ("--workers", "3")

    def test_events_reach_other_workers_through_the_bus(self):
        socks = [sse_open(self.port, "/events")[0] for _ in range(12)]            # spread over the 3 processes
        try:
            time.sleep(0.5)
            for i in range(4):
                self.post("/pub", {"x": str(i)})
            for s in socks:
                evs = sse_events(s, 4, 6)
                self.assertEqual([json.loads(e[0][6:])["x"] for e in evs], ["0", "1", "2", "3"])
        finally:
            for s in socks:
                s.close()

    def test_sessions_work_across_workers(self):
        self.post("/register", {"u": "frank", "p": "password123"})
        r, _ = self.post("/login", {"u": "frank", "p": "password123"})
        cookie = r.getheader("Set-Cookie").split(";")[0]
        for _ in range(12):
            self.assertEqual(json.loads(self.req("GET", "/me", cookie=cookie)[1])["username"], "frank")


class Misc(unittest.TestCase):
    def test_qmark_translation(self):
        self.assertEqual(nyx._qmark("SELECT * FROM t WHERE a = ? AND b LIKE '50%?' AND c = ?"),
                         "SELECT * FROM t WHERE a = %s AND b LIKE '50%%?' AND c = %s")
        self.assertEqual(nyx._qmark("SELECT 'it''s ?' , ?"), "SELECT 'it''s ?' , %s")

    def test_multipart_parser_in_chunks(self):
        import io
        body = b'--B\r\nContent-Disposition: form-data; name="a"\r\n\r\n1\r\n--B\r\nContent-Disposition: form-data; name="f"; filename="x"\r\n\r\n' \
               + b"data\r\n--B not-a-delimiter " * 50 + b"\r\n--B--\r\n"

        class Slow(io.BytesIO):                                                   # returns 1 byte at a time: boundaries split everywhere
            def read(self, n=-1):
                return super().read(1)
        form, files = nyx._multipart(Slow(body), "multipart/form-data; boundary=B", False, [])
        self.assertEqual(form, {"a": ["1"]})
        self.assertEqual(files["f"].data, b"data\r\n--B not-a-delimiter " * 50)

    def test_frames(self):
        for n in (0, 5, 125, 126, 65535, 65536, 70000):
            f = nyx._ws_frame(1, b"x" * n)
            self.assertEqual(f[0], 0x81)
            self.assertEqual(f[-n:] if n else b"", b"x" * n)
        self.assertEqual(nyx._unmask(bytes(b ^ m for b, m in zip(b"hello", b"\x01\x02\x03\x04\x01")), b"\x01\x02\x03\x04"), b"hello")


PG = os.environ.get("NYX_TEST_PG")


@unittest.skipIf(not PG, "set NYX_TEST_PG=postgres://... to test PostgreSQL")
class Postgres(Base):
    env = {"NYX_DATABASE": PG or ""}

    @classmethod
    def setUpClass(cls):
        con = nyx.DB(PG)
        for t in ("nyx_users", "nyx_cache", "nyx_rate", "nyx_jobs", "nyx_events", "nyx_metrics", "items"):
            con.script("DROP TABLE IF EXISTS %s" % t)
        super().setUpClass()

    test_register_login_session_logout = Accounts.test_register_login_session_logout
    test_rate_limit_function = Shared.test_rate_limit_function
    test_cache_remember = Shared.test_cache_remember
    test_db_insert_returns_ids = Shared.test_db_insert_returns_ids

    def post(self, *a, **k):
        return Accounts.post(self, *a, **k)


@unittest.skipIf(not PG or not hasattr(os, "fork"), "set NYX_TEST_PG=postgres://... (and fork) to test workers on PostgreSQL")
class PostgresWorkers(Workers):
    """Three worker processes sharing one PostgreSQL: the bus, sessions and accounts go through it."""
    env = {"NYX_DATABASE": PG or ""}

    @classmethod
    def setUpClass(cls):
        con = nyx.DB(PG)
        for tb in ("nyx_users", "nyx_cache", "nyx_rate", "nyx_jobs", "nyx_events", "nyx_metrics", "items"):
            con.script("DROP TABLE IF EXISTS %s" % tb)
        super().setUpClass()


if __name__ == "__main__":
    unittest.main(verbosity=1)
