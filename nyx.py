#!/usr/bin/env python3
"""nyx - a one-file, PHP-style web framework.  Standard library only: runs with python or with nython.

    nython nyx.py                      # serves ./www on http://127.0.0.1:8000
    nython nyx.py mysite --port 80     # another folder / port
    nython nyx.py --init mysite        # write a small starter site

A site is a folder.  Every file in it is a URL:

    www/index.pyp       ->  /
    www/about.pyp       ->  /about          (also /about.pyp)
    www/users.pyp       ->  /users and /users/42   (request.path_info == "/42")
    www/css/site.css    ->  /css/site.css   (static files are served as they are)
    www/_header.pyp     ->  not reachable; use include("_header.pyp")   (names starting with _ or . are private)

A .pyp page is HTML with Python in it:

    <?py name = GET.get("name", "world") ?>
    <h1>Hello <?= name ?></h1>              <!-- <?= x ?> prints x, HTML-escaped -->
    <?py for i in range(3): ?>
      <li><?= i ?></li>
    <?py end ?>

Code blocks: <?py ... ?>.  Blocks end with `end` (like PHP's endfor): `if x:` ... `else:` ... `end`.
Inside a page you have: request, GET, POST, FILES, COOKIES, session, response, echo, include, redirect, abort,
send, json_out, header, status, cookie, e, Raw, csrf_field, csrf_check, db.   See the README.
"""
import argparse, asyncio, base64, concurrent.futures, hashlib, hmac, http, json, mimetypes, os, re, secrets
import signal, socket, sqlite3, ssl, sys, textwrap, threading, time, traceback
from email.utils import formatdate
from html import escape as _escape
from urllib.parse import parse_qs, quote, unquote

__version__ = "1.0.0"


# ── output ──────────────────────────────────────────────────────────────────────────────────────────────────────
class Raw(str):
    """Text that already is HTML: <?= Raw(x) ?> prints it without escaping."""
    __slots__ = ()


def e(v):
    """HTML-escape for output (what <?= ?> does).  None prints nothing."""
    c = v.__class__
    if c is str:
        return _escape(v)
    if v is None:
        return ""
    if isinstance(v, Raw):
        return v
    return _escape(str(v))


class Stop(Exception):
    """Ends the page right now (redirect, abort, send, json_out raise it)."""


class TemplateError(Exception):
    pass


# ── template compiler:  .pyp text -> python code ────────────────────────────────────────────────────────────────
_TAG = re.compile(r"<\?(=|py\b)(.*?)\?>", re.S)
_CONT = {"else", "elif", "except", "finally"}
_END = re.compile(r"end\w*")


def _opens(s):
    if "#" in s and "'" not in s and '"' not in s:
        s = s.split("#", 1)[0]
    return s.rstrip().endswith(":")


def compile_template(src, path="<template>"):
    """-> (code object, line map).  Text becomes _w('...'), <?= x ?> becomes _w(_e(x)), <?py ?> is copied.
    A line that ends with ':' as the last line of a block opens a block that a later <?py end ?> closes."""
    src = src.replace("\r\n", "\n")
    out, lmap = [], []
    state = {"cur": 0, "opened": False}
    stack = []                                          # indents of the blocks that are open across tags

    def put(text, line, indent):
        for i, t in enumerate(text.split("\n")):
            out.append(" " * indent + t)
            lmap.append(line + i)
        state["opened"] = False

    def fail(msg, line):
        raise TemplateError("%s:%d: %s" % (path, line, msg))

    def line_of(pos):
        return src.count("\n", 0, pos) + 1

    pos = 0
    for m in _TAG.finditer(src):
        if m.start() > pos:
            put("_w(%r)" % src[pos:m.start()], line_of(pos), state["cur"])
        pos = m.end()
        kind, body, line = m.group(1), m.group(2), line_of(m.start())
        if kind == "=":
            expr = body.strip()
            if not expr:
                fail("empty <?= ?>", line)
            put("_w(_e((%s)))" % expr, line, state["cur"])
            continue
        if src[pos:pos + 1] == "\n":                    # like PHP: the newline right after ?> is not output
            pos += 1
        raw = body.split("\n")
        first = raw[0].strip()
        rest = textwrap.dedent("\n".join(raw[1:]).expandtabs(4)).split("\n") if len(raw) > 1 else []
        if first and any(r.strip() for r in rest):
            fail("start a multi-line <?py block on the line after <?py", line)
        items = [(first, line)] if first else [(r, line + 1 + i) for i, r in enumerate(rest)]
        lstack, base, real, last_opens = [], None, False, False
        for ln, no in items:
            s = ln.strip()
            if not s or s.startswith("#"):
                continue
            ind = len(ln) - len(ln.lstrip())
            word = re.match(r"\w+", s)
            word = word.group() if word else ""
            if not real and ind == 0 and _END.fullmatch(s):
                if not stack:
                    fail("'%s' without an open block" % s, no)
                if state["opened"]:
                    put("pass", no, state["cur"])
                state["cur"] = stack.pop()
                continue
            if not real and ind == 0 and word in _CONT and stack:
                if state["opened"]:
                    put("pass", no, state["cur"])
                put(s, no, stack[-1])
                state["cur"] = stack[-1] + 1
                state["opened"] = _opens(s)
                continue
            if base is None:
                base = state["cur"]
            real = True
            while lstack and ind <= lstack[-1]:
                lstack.pop()
            put(ln, no, base)
            last_opens = _opens(s)
            if last_opens:
                lstack.append(ind)
        if real and last_opens:                         # the block ended on an opener: it stays open until `end`
            for ind in lstack:
                stack.append(base + ind)
            state["cur"] = stack[-1] + 1
            state["opened"] = True
    if pos < len(src):
        put("_w(%r)" % src[pos:], line_of(pos), state["cur"])
    if stack:
        fail("missing <?py end ?> (a block is still open at the end of the file)", src.count("\n") + 1)
    if not out:
        out, lmap = ["pass"], [1]
    try:
        return compile("\n".join(out) + "\n", path, "exec"), lmap
    except SyntaxError as ex:
        line = lmap[ex.lineno - 1] if ex.lineno and ex.lineno <= len(lmap) else 0
        raise TemplateError("%s:%d: %s" % (path, line, ex.msg)) from None


# ── request / response ──────────────────────────────────────────────────────────────────────────────────────────
class Upload:
    """A file from a multipart form: .filename .type .data .size .save(path)"""
    def __init__(self, filename, ctype, data):
        self.filename, self.type, self.data, self.size = filename, ctype, data, len(data)

    def save(self, path):
        with open(path, "wb") as f:
            f.write(self.data)


def _multipart(body, ctype):
    m = re.search(r'boundary="?([^";]+)"?', ctype)
    form, files = {}, {}
    if not m:
        return form, files
    for part in body.split(b"--" + m.group(1).encode())[1:-1]:
        head, _, data = part.lstrip(b"\r\n").partition(b"\r\n\r\n")
        data = data[:-2] if data.endswith(b"\r\n") else data
        head = head.decode("utf-8", "replace")
        name = re.search(r'name="([^"]*)"', head)
        if not name:
            continue
        fn = re.search(r'filename="([^"]*)"', head)
        if fn:
            ct = re.search(r"(?i)content-type:\s*([^\r\n]+)", head)
            files[name.group(1)] = Upload(fn.group(1), ct.group(1).strip() if ct else "", data)
        else:
            form.setdefault(name.group(1), []).append(data.decode("utf-8", "replace"))
    return form, files


class Request:
    __slots__ = ("method", "target", "path", "query_string", "headers", "body", "ip", "https", "path_info",
                 "query", "form", "GET", "POST", "FILES", "COOKIES", "host", "_json")

    def __init__(self, method, target, headers, body, ip, https):
        self.method, self.target, self.headers, self.body, self.ip, self.https = method, target, headers, body, ip, https
        path, _, self.query_string = target.partition("?")
        self.path, self.path_info, self._json = unquote(path), "", None
        self.host = headers.get("host", "")
        self.query = parse_qs(self.query_string, keep_blank_values=True)
        self.form, self.FILES = {}, {}
        ctype = headers.get("content-type", "")
        if body and method in ("POST", "PUT", "PATCH", "DELETE"):
            if ctype.startswith("application/x-www-form-urlencoded"):
                self.form = parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)
            elif ctype.startswith("multipart/form-data"):
                self.form, self.FILES = _multipart(body, ctype)
        self.GET = {k: v[0] for k, v in self.query.items()}         # first value of each name
        self.POST = {k: v[0] for k, v in self.form.items()}
        self.COOKIES = {}
        for item in headers.get("cookie", "").split(";"):
            k, _, v = item.strip().partition("=")
            if k:
                self.COOKIES[k] = unquote(v)

    def json(self):
        """The body parsed as JSON (None if empty)."""
        if self._json is None and self.body:
            self._json = json.loads(self.body.decode("utf-8"))
        return self._json


class Response:
    def __init__(self, status=200):
        self.status, self.headers, self.cookies, self.body = status, {"content-type": "text/html; charset=utf-8"}, [], None


class Session(dict):
    """A dict kept in a signed cookie (no server-side storage).  Keep it small: browsers allow ~4 KB."""
    def __init__(self, site, cookie):
        super().__init__()
        self._site, self._had = site, bool(cookie)
        self._orig = "{}"
        if cookie:
            data = site.unsign(cookie)
            if data:
                try:
                    self.update(json.loads(data))
                except ValueError:
                    pass
                self._orig = self._dump()

    def _dump(self):
        return json.dumps(self, separators=(",", ":"), sort_keys=True)


# ── sqlite helper ───────────────────────────────────────────────────────────────────────────────────────────────
class DB:
    """db.query(sql, *args) -> [dict]   db.one(...) -> dict|None   db.value(...)   db.execute(...) -> last id
    One connection per thread, autocommit, WAL.  Use `with db.transaction():` to group writes."""
    def __init__(self, path):
        self.path, self._local = path, threading.local()

    def conn(self):
        c = getattr(self._local, "c", None)
        if c is None:
            c = self._local.c = sqlite3.connect(self.path, timeout=15, isolation_level=None)
            c.row_factory = sqlite3.Row
            try:
                c.execute("PRAGMA journal_mode=WAL")
                c.execute("PRAGMA synchronous=NORMAL")
            except sqlite3.DatabaseError:
                pass
        return c

    def query(self, sql, *args):
        return [dict(r) for r in self.conn().execute(sql, args)]

    def one(self, sql, *args):
        r = self.conn().execute(sql, args).fetchone()
        return dict(r) if r else None

    def value(self, sql, *args):
        r = self.conn().execute(sql, args).fetchone()
        return r[0] if r else None

    def execute(self, sql, *args):
        return self.conn().execute(sql, args).lastrowid

    def script(self, sql):
        self.conn().executescript(sql)

    def transaction(self):
        db = self

        class _T:
            def __enter__(self):
                db.conn().execute("BEGIN")

            def __exit__(self, et, ev, tb):
                db.conn().execute("ROLLBACK" if et else "COMMIT")
        return _T()


# ── what a page sees ────────────────────────────────────────────────────────────────────────────────────────────
class Ctx:
    """One per request: the functions and variables a page can use."""
    def __init__(self, site, req):
        self.site, self.req, self.res = site, req, Response()
        self.out = []
        self.session = Session(site, req.COOKIES.get(site.cookie_name))
        self.ns = None

    def namespace(self):
        r = self.req
        ns = self.ns = dict(self.site.base_ns)
        ns.update(request=r, GET=r.GET, POST=r.POST, FILES=r.FILES, COOKIES=r.COOKIES, session=self.session,
                  response=self.res, _w=self.out.append, echo=self.echo, include=self.include, redirect=self.redirect,
                  abort=self.abort, send=self.send, json_out=self.json_out, header=self.header, status=self.status,
                  cookie=self.cookie, csrf_field=self.csrf_field, csrf_check=self.csrf_check)
        return ns

    def echo(self, *parts):
        """Print text as it is (not escaped).  Use e(x) for untrusted values."""
        for p in parts:
            self.out.append(p if p.__class__ is str else str(p))

    def include(self, name, **variables):
        """Run another file in this page's scope (like PHP include)."""
        self.ns.update(variables)
        exec(self.site.load(self.site.inside(name)), self.ns)

    def header(self, name, value):
        self.res.headers[name.lower()] = str(value).replace("\r", "").replace("\n", "")

    def status(self, code):
        self.res.status = int(code)

    def cookie(self, name, value, max_age=None, path="/", httponly=True, samesite="Lax", secure=None):
        """Set a cookie.  value=None deletes it."""
        if value is None:
            value, max_age = "", 0
        parts = ["%s=%s" % (name, quote(str(value), safe="")), "Path=" + path]
        if max_age is not None:
            parts.append("Max-Age=%d" % max_age)
        if httponly:
            parts.append("HttpOnly")
        if samesite:
            parts.append("SameSite=" + samesite)
        if secure if secure is not None else self.req.https:
            parts.append("Secure")
        self.res.cookies.append("; ".join(parts))

    def redirect(self, url, code=302):
        self.status(code)
        self.header("location", url)
        raise Stop

    def abort(self, code=404, message=None):
        self.status(code)
        self.res.body = None
        self.ns["error_message"] = message
        self.out.clear()
        raise Stop

    def send(self, body, content_type=None, code=None):
        """Replace the page with exactly this body (str or bytes) and stop."""
        self.res.body = body.encode("utf-8") if isinstance(body, str) else bytes(body)
        if content_type:
            self.header("content-type", content_type)
        if code:
            self.status(code)
        raise Stop

    def json_out(self, data, code=None):
        self.send(json.dumps(data, separators=(",", ":"), default=str), "application/json", code)

    def csrf_token(self):
        t = self.session.get("_csrf")
        if not t:
            t = self.session["_csrf"] = secrets.token_urlsafe(16)
        return t

    def csrf_field(self):
        """<input type=hidden> with the session's CSRF token: put it in every POST form."""
        return Raw('<input type="hidden" name="_csrf" value="%s">' % self.csrf_token())

    def csrf_check(self):
        """Stop with 403 unless the form carried the right token."""
        sent = self.req.POST.get("_csrf") or self.req.headers.get("x-csrf-token", "")
        if not hmac.compare_digest(str(sent), str(self.session.get("_csrf", "\0"))):
            self.abort(403, "Invalid or missing CSRF token")


# ── the site: files, routing, running pages ─────────────────────────────────────────────────────────────────────
_DENY = {".py", ".pyc", ".db", ".sqlite", ".sqlite3", ".key", ".pem", ".env", ".log"}
_TEXTY = ("text/", "application/javascript", "application/json", "image/svg+xml", "application/xml")
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("application/javascript", ".mjs")
mimetypes.add_type("font/woff2", ".woff2")
mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("application/wasm", ".wasm")


class Site:
    def __init__(self, root, debug=False, trust_proxy=False, max_body=10 * 1024 * 1024, log=False):
        self.root = os.path.realpath(root)
        self.debug, self.trust_proxy, self.max_body, self.log = debug, trust_proxy, max_body, log
        self.cookie_name = "nyx_session"
        self.cache = {}                                 # path -> (stamp, code, line map)
        self.files = {}                                 # path -> (stamp, headers, body)  small static files
        self.secret = self._secret()
        self.db = DB(os.environ.get("NYX_DB", "nyx.db"))
        self.base_ns = {"e": e, "_e": e, "Raw": Raw, "db": self.db, "site": self, "Stop": Stop, "json": json,
                        "time": time, "os": os, "re": re}

    @staticmethod
    def _secret():
        s = os.environ.get("NYX_SECRET")
        if s:
            return s.encode()
        try:                                            # a file keeps sessions valid across restarts and workers
            with open(".nyx_secret", "rb") as f:
                return f.read().strip()
        except OSError:
            s = secrets.token_hex(32).encode()
            try:
                fd = os.open(".nyx_secret", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as f:
                    f.write(s)
            except OSError:
                pass
            return s

    def sign(self, data):
        sig = hmac.new(self.secret, data.encode(), hashlib.sha256).digest()[:18]
        return base64.urlsafe_b64encode(data.encode()).decode().rstrip("=") + "." + base64.urlsafe_b64encode(sig).decode()

    def unsign(self, value):
        try:
            body, _, sig = value.partition(".")
            raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
            good = hmac.new(self.secret, raw, hashlib.sha256).digest()[:18]
            if hmac.compare_digest(base64.urlsafe_b64decode(sig), good):
                return raw.decode()
        except Exception:
            pass
        return None

    # files -------------------------------------------------------------------------------------------------------
    def inside(self, name):
        p = os.path.realpath(os.path.join(self.root, name.lstrip("/")))
        if p != self.root and not p.startswith(self.root + os.sep):
            raise TemplateError("include outside the site folder: " + name)
        return p

    def load(self, path):
        st = os.stat(path)
        stamp = (st.st_mtime_ns, st.st_size)
        hit = self.cache.get(path)
        if hit and hit[0] == stamp:
            return hit[1]
        with open(path, encoding="utf-8") as f:
            code, lmap = compile_template(f.read(), path)
        self.cache[path] = (stamp, code, lmap)
        return code

    def resolve(self, urlpath):
        """-> ("page"|"file", filesystem path, path_info) or None."""
        parts = [p for p in urlpath.split("/") if p]
        for p in parts:
            if p[0] in "._" or "\\" in p or "\0" in p or ":" in p:
                return None
        n, isfile, isdir, join = len(parts), os.path.isfile, os.path.isdir, os.path.join
        for cut in range(n, 0 if n else -1, -1):
            rel = join(self.root, *parts[:cut])
            info = "/" + "/".join(parts[cut:]) if cut < n else ""
            if cut == n and isfile(rel):
                return ("page" if rel.endswith(".pyp") else "file"), rel, ""
            if cut and isfile(rel + ".pyp"):
                return "page", rel + ".pyp", info
            if isdir(rel):
                if isfile(join(rel, "index.pyp")):
                    return "page", join(rel, "index.pyp"), info
                if cut == n and isfile(join(rel, "index.html")):
                    return "file", join(rel, "index.html"), ""
        return None

    # static files ------------------------------------------------------------------------------------------------
    def static(self, req, path):
        if req.method not in ("GET", "HEAD"):
            return 405, {"allow": "GET, HEAD"}, b"Method Not Allowed"
        if os.path.splitext(path)[1].lower() in _DENY:
            return None
        try:
            st = os.stat(path)
        except OSError:
            return None
        stamp = (st.st_mtime_ns, st.st_size)
        hit = self.files.get(path)
        if not hit or hit[0] != stamp:
            ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
            if ctype.startswith(_TEXTY):
                ctype += "; charset=utf-8"
            etag = 'W/"%x-%x"' % (st.st_mtime_ns // 1000, st.st_size)
            with open(path, "rb") as f:
                body = f.read()
            hit = (stamp, {"content-type": ctype, "etag": etag, "cache-control": "public, max-age=60",
                           "last-modified": formatdate(st.st_mtime, usegmt=True)}, body)
            if st.st_size <= 1024 * 1024:
                self.files[path] = hit
        if req.headers.get("if-none-match") == hit[1]["etag"]:
            return 304, {"etag": hit[1]["etag"]}, b""
        return 200, hit[1], hit[2]

    # pages -------------------------------------------------------------------------------------------------------
    def run_page(self, req, path, info="", status=None, message=None, _depth=0):
        """Run one .pyp file for a request -> (status, headers, body bytes)."""
        ctx = Ctx(self, req)
        req.path_info = info
        if status:
            ctx.res.status = status
        ns = ctx.namespace()
        ns["error_status"], ns["error_message"] = status, message
        try:
            try:
                exec(self.load(path), ns)
            except Stop:
                pass
            if ctx.res.status >= 400 and ctx.res.body is None and not "".join(ctx.out).strip() and _depth == 0:
                return self.error_page(req, ctx.res.status, ns.get("error_message"), ctx)
        except Exception as ex:
            return self._crash(req, ctx, ex, _depth)
        return self._finish(ctx)

    def _finish(self, ctx):
        s = ctx.session
        data = s._dump()
        if data != s._orig:
            if data == "{}":
                ctx.cookie(self.cookie_name, None)
            else:
                signed = self.sign(data)
                if len(signed) > 3900:
                    raise RuntimeError("session is too big for a cookie (%d bytes)" % len(signed))
                ctx.cookie(self.cookie_name, signed, max_age=30 * 86400)
        body = ctx.res.body if ctx.res.body is not None else "".join(ctx.out).encode("utf-8")
        headers = ctx.res.headers
        if ctx.res.cookies:
            headers = dict(headers)
            headers["set-cookie"] = ctx.res.cookies
        return ctx.res.status, headers, body

    def error_page(self, req, status, message=None, ctx=None):
        for name in ("_%d.pyp" % status, "_error.pyp"):
            path = os.path.join(self.root, name)
            if os.path.isfile(path):
                try:
                    return self.run_page(req, path, "", status, message, _depth=1)
                except Exception:
                    break
        phrase = http.HTTPStatus(status).phrase if status in http.HTTPStatus._value2member_map_ else "Error"
        text = "<h1>%d %s</h1>%s" % (status, phrase, "<p>%s</p>" % _escape(message) if message else "")
        headers = {"content-type": "text/html; charset=utf-8"}
        if ctx is not None and ctx.res.cookies:
            headers["set-cookie"] = ctx.res.cookies
        return status, headers, text.encode()

    def _crash(self, req, ctx, ex, depth):
        if self.log or self.debug:
            traceback.print_exc()
        if not self.debug:
            return self.error_page(req, 500) if depth == 0 else (500, {"content-type": "text/plain"}, b"Internal Server Error")
        lines = []
        for fr in traceback.extract_tb(ex.__traceback__):
            hit = self.cache.get(fr.filename)
            if hit:
                n = hit[2][fr.lineno - 1] if 0 < fr.lineno <= len(hit[2]) else fr.lineno
                lines.append('  page "%s", line %d, in %s' % (os.path.relpath(fr.filename, self.root), n, fr.name))
                try:
                    src = open(fr.filename, encoding="utf-8").read().replace("\r\n", "\n").split("\n")
                    for i in range(max(0, n - 3), min(len(src), n + 2)):
                        lines.append("    %s %4d | %s" % (">" if i + 1 == n else " ", i + 1, src[i]))
                except OSError:
                    pass
        msg = "%s: %s" % (type(ex).__name__, ex)
        body = "<!doctype html><title>Error</title><body style='font:14px monospace;padding:1em'>" \
               "<h2 style='color:#b00'>%s</h2><pre>%s</pre><p>(debug mode: pass --no-debug to hide this)</p>" % (
                   _escape(msg), _escape("\n".join(lines)))
        return 500, {"content-type": "text/html; charset=utf-8"}, body.encode()

    def handle(self, req):
        """Everything for one request, in a worker thread -> (status, headers, body)."""
        found = self.resolve(req.path)
        if found:
            kind, path, info = found
            if kind == "file":
                r = self.static(req, path)
                if r:
                    return r
            else:
                return self.run_page(req, path, info)
        return self.error_page(req, 404)


# ── HTTP server (asyncio) ───────────────────────────────────────────────────────────────────────────────────────
_PHRASES = {}
_DATE = [0, ""]


def _date():
    now = int(time.time())
    if _DATE[0] != now:
        _DATE[0], _DATE[1] = now, formatdate(now, usegmt=True)
    return _DATE[1]


def _response(status, headers, body, head_only, keep):
    phrase = _PHRASES.get(status)
    if phrase is None:
        phrase = _PHRASES[status] = http.HTTPStatus(status).phrase if status in http.HTTPStatus._value2member_map_ else "Status"
    lines = ["HTTP/1.1 %d %s" % (status, phrase), "Date: " + _date(), "Server: nyx", "X-Content-Type-Options: nosniff",
             "Connection: " + ("keep-alive" if keep else "close")]
    if status != 304 and status != 204:
        lines.append("Content-Length: %d" % len(body))
    for k, v in headers.items():
        if isinstance(v, list):
            lines.extend("%s: %s" % (k.title(), x) for x in v)
        else:
            lines.append("%s: %s" % (k.title(), v))
    data = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1", "replace")
    return data if head_only or status in (304, 204) else data + body


class Server:
    def __init__(self, site, threads, idle=30):
        self.site, self.idle = site, idle
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=threads, thread_name_prefix="nyx") if threads else None

    async def _chunked(self, reader):
        body = b""
        while True:
            size = int((await reader.readline()).split(b";")[0].strip() or b"0", 16)
            if size == 0:
                while (await reader.readline()).strip():
                    pass
                return body
            body += await reader.readexactly(size)
            await reader.readexactly(2)
            if len(body) > self.site.max_body:
                raise ValueError("body too large")

    async def connection(self, reader, writer):
        loop, site = asyncio.get_running_loop(), self.site
        peer = writer.get_extra_info("peername")
        ip = peer[0] if peer else ""
        https = writer.get_extra_info("sslcontext") is not None
        try:
            while True:
                try:
                    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), self.idle)
                except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError):
                    break
                except asyncio.LimitOverrunError:
                    writer.write(_response(431, {}, b"Header too large", False, False))
                    break
                lines = head[:-4].decode("latin-1").split("\r\n")
                try:
                    method, target, version = lines[0].split(" ")
                    headers = {}
                    for ln in lines[1:]:
                        k, _, v = ln.partition(":")
                        k = k.strip().lower()
                        headers[k] = headers[k] + ", " + v.strip() if k in headers else v.strip()
                except ValueError:
                    writer.write(_response(400, {}, b"Bad Request", False, False))
                    break
                keep = headers.get("connection", "").lower() != "close" if version == "HTTP/1.1" else \
                    headers.get("connection", "").lower() == "keep-alive"
                try:
                    if headers.get("expect", "").lower() == "100-continue":
                        writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
                    if "chunked" in headers.get("transfer-encoding", "").lower():
                        body = await self._chunked(reader)
                    else:
                        n = int(headers.get("content-length") or 0)
                        if n > site.max_body:
                            writer.write(_response(413, {}, b"Payload Too Large", False, False))
                            break
                        body = await reader.readexactly(n) if n else b""
                except (ValueError, asyncio.IncompleteReadError):
                    writer.write(_response(400, {}, b"Bad Request", False, False))
                    break
                if site.trust_proxy:
                    ip = headers.get("x-forwarded-for", ip).split(",")[0].strip()
                    https = https or headers.get("x-forwarded-proto") == "https"
                req = Request(method, target, headers, body, ip, https)
                try:
                    if self.pool is None:                       # --threads 0: run pages right here (fastest, may block)
                        status, hdrs, out = site.handle(req)
                    else:
                        status, hdrs, out = await loop.run_in_executor(self.pool, site.handle, req)
                except Exception:
                    traceback.print_exc()
                    status, hdrs, out = 500, {"content-type": "text/plain"}, b"Internal Server Error"
                if site.log:
                    print("%s %s %s %d" % (ip, method, target, status), flush=True)
                writer.write(_response(status, hdrs, out, method == "HEAD", keep))
                await writer.drain()
                if not keep:
                    break
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass


async def _serve(site, sock, threads, ssl_ctx):
    server = Server(site, threads)
    srv = await asyncio.start_server(server.connection, sock=sock, ssl=ssl_ctx, limit=65536, backlog=1024)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError, ValueError):
            pass
    try:
        await stop.wait()
    finally:
        srv.close()
        if server.pool:
            server.pool.shutdown(wait=False, cancel_futures=True)


def _listen(host, port):
    family, _, _, _, addr = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE)[0]
    s = socket.socket(family, socket.SOCK_STREAM)
    if os.name != "nt":
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(addr)
    s.listen(1024)
    s.setblocking(False)
    return s


_STARTER = {
    "_header.pyp": '<!doctype html>\n<html><head><meta charset="utf-8"><title><?= title ?></title>\n'
                   '<link rel="stylesheet" href="/style.css"></head>\n<body>\n<nav><a href="/">Home</a> <a href="/about">About</a></nav>\n',
    "_footer.pyp": "<footer>nyx <?= time.strftime('%H:%M:%S') ?></footer>\n</body></html>\n",
    "index.pyp": '<?py\ntitle = "Hello"\ninclude("_header.pyp")\n?>\n<h1>Hello <?= GET.get("name", "world") ?>!</h1>\n'
                 '<ul>\n<?py for i in range(1, 4): ?>\n  <li>item <?= i ?></li>\n<?py end ?>\n</ul>\n'
                 '<?py include("_footer.pyp") ?>',
    "about.pyp": '<?py title = "About"; include("_header.pyp") ?>\n<p>Edit www/about.pyp and reload.</p>\n<?py include("_footer.pyp") ?>',
    "style.css": "body{font:16px/1.5 system-ui,sans-serif;max-width:40em;margin:2em auto;padding:0 1em}nav a{margin-right:1em}\n",
}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="nyx", description="One-file PHP-style web framework (stdlib only).")
    ap.add_argument("site", nargs="?", default="www", help="folder with the pages (default: ./www)")
    ap.add_argument("--host", default="127.0.0.1", help="address to listen on (0.0.0.0 = all)")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--threads", type=int, default=min(32, (os.cpu_count() or 1) + 4), help="threads running pages (0 = on the event loop: fastest, but a slow page blocks all)")
    ap.add_argument("--workers", type=int, default=1, help="processes (Linux/macOS): one per core for more speed")
    ap.add_argument("--cert", help="TLS certificate file (with --key: serve HTTPS)")
    ap.add_argument("--key", help="TLS private key file")
    ap.add_argument("--debug", action=argparse.BooleanOptionalAction, default=None,
                    help="show errors in the browser (default: only when listening on localhost)")
    ap.add_argument("--log", action="store_true", help="print one line per request")
    ap.add_argument("--trust-proxy", action="store_true", help="believe X-Forwarded-For/-Proto (behind nginx/Caddy)")
    ap.add_argument("--max-body", type=int, default=10, help="largest request body in MB")
    ap.add_argument("--init", action="store_true", help="create SITE with a small starter site and exit")
    ap.add_argument("--version", action="version", version="nyx " + __version__)
    a = ap.parse_args(argv)
    if a.init:
        os.makedirs(a.site, exist_ok=True)
        for name, text in _STARTER.items():
            p = os.path.join(a.site, name)
            if not os.path.exists(p):
                with open(p, "w", encoding="utf-8") as f:
                    f.write(text)
        print("created %s/  -  run: nyx.py %s" % (a.site, a.site))
        return 0
    if not os.path.isdir(a.site):
        sys.stderr.write("no site folder %r (create it with: nyx.py --init %s)\n" % (a.site, a.site))
        return 2
    debug = a.debug if a.debug is not None else a.host in ("127.0.0.1", "localhost", "::1")
    site = Site(a.site, debug=debug, trust_proxy=a.trust_proxy, max_body=a.max_body * 1024 * 1024, log=a.log)
    ctx = None
    if a.cert:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(a.cert, a.key)
    sock = _listen(a.host, a.port)
    children = []
    if a.workers > 1 and hasattr(os, "fork"):
        for _ in range(a.workers - 1):
            pid = os.fork()
            if pid == 0:
                children = None
                break
            children.append(pid)
    if children is not None:
        print("nyx %s serving %s on %s://%s:%d%s" % (__version__, site.root, "https" if ctx else "http", a.host, a.port,
              "  (debug)" if debug else ""), flush=True)
    try:
        asyncio.run(_serve(site, sock, a.threads, ctx))
    except KeyboardInterrupt:
        pass
    finally:
        for pid in children or []:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
