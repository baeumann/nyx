#!/usr/bin/env python3
"""nyx - a one-file web framework.  Standard library only: runs with python or with nython.

    nython nyx.py                      # serves ./www on http://127.0.0.1:8000
    nython nyx.py mysite --port 80     # another folder / port
    nython nyx.py --init mysite        # write a small starter site

A site is a folder.  Every .pyp file in it is a page, every other file is served as it is:

    www/index.pyp           ->  /
    www/about.pyp           ->  /about
    www/users/[id].pyp      ->  /users/42        (params["id"] == "42")
    www/docs/[...path].pyp  ->  /docs/a/b/c      (params["path"] == "a/b/c")
    www/css/site.css        ->  /css/site.css
    www/_layout.pyp         ->  wraps every page (files starting with _ or . are never served)

A page is Python on top (between --- lines) and HTML below:

    ---
    name = query.get("name", "world")
    ---
    <h1>Hello {{ name }}</h1>
    {% for i in range(3) %}
      <li>{{ i }}</li>
    {% end %}

`{{ x }}` prints x HTML-escaped; `{{ x | safe }}` prints it as it is.  See the README for everything a page can use.
"""
import argparse, asyncio, base64, concurrent.futures, hashlib, hmac, http, json, mimetypes, os, re, secrets
import signal, socket, sqlite3, ssl, sys, threading, time, traceback
from email.utils import formatdate
from html import escape as _escape
from urllib.parse import parse_qs, quote, unquote, urlsplit

__version__ = "2.0.0"


# ── output ──────────────────────────────────────────────────────────────────────────────────────────────────────
class Raw(str):
    """Text that already is HTML: {{ Raw(x) }} or {{ x | safe }} prints it without escaping."""
    __slots__ = ()


def e(v):
    """HTML-escape for output (what {{ }} does).  None prints nothing."""
    c = v.__class__
    if c is str:
        return _escape(v)
    if v is None:
        return ""
    if isinstance(v, Raw):
        return v
    return _escape(str(v))


class Stop(Exception):
    """Ends the page right now (redirect and send raise it)."""


class HTTPError(Exception):
    """abort(404, "message") raises this; the site answers with the matching error page."""
    def __init__(self, status=404, message=None):
        super().__init__(message or "HTTP %d" % status)
        self.status, self.message = status, message


class TemplateError(Exception):
    pass


def _tojson(v):
    """JSON that is safe inside <script>:  const data = {{ data | tojson }};"""
    s = json.dumps(v, separators=(",", ":"), default=str)
    return Raw(s.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))


class _Filters(dict):
    def __missing__(self, name):
        raise NameError("unknown template filter %r (add one with filters[%r] = function)" % (name, name))


FILTERS = _Filters(
    safe=Raw, upper=lambda v: str(v).upper(), lower=lambda v: str(v).lower(), title=lambda v: str(v).title(),
    trim=lambda v: str(v).strip(), length=len, tojson=_tojson,
    default=lambda v, d="": d if v is None or v == "" else v,
    truncate=lambda v, n=80: v if len(str(v)) <= n else str(v)[:n - 1] + "…",
    join=lambda v, sep=", ": sep.join(map(str, v)))


# ── template compiler:  .pyp text -> python code ────────────────────────────────────────────────────────────────
_TAG = re.compile(r"\{\{(.*?)\}\}|\{%(.*?)%\}|\{#.*?#\}", re.S)
_FRONT = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)", re.S)
_OPEN = ("if", "for", "while", "with", "try")
_CONT = ("elif", "else", "except", "finally")
_END = ("end", "endif", "endfor", "endwhile", "endwith", "endtry")


def _split_filters(expr):
    """'a.b | upper | truncate(5)' -> ['a.b', 'upper', 'truncate(5)']  (only a lone | outside brackets and strings)."""
    parts, cur, depth, quote_, i = [], [], 0, None, 0
    while i < len(expr):
        c = expr[i]
        if quote_:
            cur.append(c)
            if c == "\\" and i + 1 < len(expr):
                cur.append(expr[i + 1])
                i += 1
            elif c == quote_:
                quote_ = None
        elif c in "'\"":
            quote_ = c
            cur.append(c)
        elif c in "([{":
            depth += 1
            cur.append(c)
        elif c in ")]}":
            depth -= 1
            cur.append(c)
        elif c == "|" and depth == 0 and expr[i + 1:i + 2] not in ("|", "=") and expr[i - 1:i] != "|":
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(c)
        i += 1
    parts.append("".join(cur))
    return [p.strip() for p in parts]


def compile_template(src, path="<template>"):
    """-> (code object, line map).  The part between the --- lines is copied as it is, the rest becomes _w('text')
    and _w(_e(value)) calls; {% if %} {% for %} ... {% end %} become Python blocks."""
    src = src.replace("\r\n", "\n")
    out, lmap, cur, opened = [], [], 0, False

    def put(text, line):
        nonlocal opened
        for i, t in enumerate(text.split("\n")):
            out.append(" " * cur + t)
            lmap.append(line + i)
        opened = False

    def fail(msg, line):
        raise TemplateError("%s:%d: %s" % (path, line, msg))

    def line_of(pos):
        return src.count("\n", 0, pos) + 1

    pos = 0
    front = _FRONT.match(src)
    if front:                                           # Python section: its lines keep their numbers
        out = [""] + front.group(1).split("\n")
        lmap = list(range(1, len(out) + 1))
        pos = front.end()
    for m in _TAG.finditer(src, pos):
        start, end, line = m.start(), m.end(), line_of(m.start())
        block = m.group(2) is not None or m.group(0).startswith("{#")
        line_start = src.rfind("\n", 0, start) + 1
        if block and line_start >= pos and not src[line_start:start].strip() and src[end:end + 1] in ("\n", ""):
            text, nxt = src[pos:line_start], end + 1       # a tag alone on its line leaves no blank line
        else:
            text, nxt = src[pos:start], end
        if text:
            put("_w(%r)" % text, line_of(pos))
        pos = nxt
        if m.group(1) is not None:                      # {{ value | filter }}
            parts = _split_filters(m.group(1))
            if not parts[0]:
                fail("empty {{ }}", line)
            code = "(%s)" % parts[0]
            for f in parts[1:]:
                fm = re.fullmatch(r"(\w+)\s*(?:\((.*)\))?", f, re.S)
                if not fm:
                    fail("can't read filter %r" % f, line)
                code = "_f[%r](%s%s)" % (fm.group(1), code, ", " + fm.group(2) if fm.group(2) and fm.group(2).strip() else "")
            put("_w(_e(%s))" % code, line)
        elif m.group(2) is not None:                    # {% statement %}
            s = m.group(2).strip()
            word = s.split(None, 1)[0] if s else ""
            rest = s[len(word):].strip()
            if word in _OPEN:
                put(s.rstrip(":").rstrip() + ":", line)
                cur, opened = cur + 1, True
            elif word in _CONT:
                if cur == 0:
                    fail("{%% %s %%} without an open block" % word, line)
                if opened:
                    put("pass", line)
                cur -= 1
                put(s.rstrip(":").rstrip() + ":", line)
                cur, opened = cur + 1, True
            elif word in _END:
                if cur == 0:
                    fail("{%% %s %%} without an open block" % word, line)
                if opened:
                    put("pass", line)
                cur, opened = cur - 1, False
            elif word == "set" or word == "py":
                put(rest, line)
            elif word == "include":
                put("include(%s)" % rest, line)
            else:
                fail("unknown tag {%% %s %%}" % (word or s), line)
    if pos < len(src):
        put("_w(%r)" % src[pos:], line_of(pos))
    if cur:
        fail("missing {% end %}: a block is still open at the end of the file", src.count("\n") + 1)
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
    """.method .path .query .form .files .params .cookies .headers .body .json .ip .https .host  (+ .getlist(name))"""
    __slots__ = ("method", "target", "path", "query_string", "headers", "body", "ip", "https", "params", "host",
                 "query", "form", "files", "cookies", "_q", "_f", "_json")

    def __init__(self, method, target, headers, body, ip, https):
        self.method, self.target, self.headers, self.body, self.ip, self.https = method, target, headers, body, ip, https
        path, _, self.query_string = target.partition("?")
        self.path, self.params, self._json = unquote(path), {}, None
        self.host = headers.get("host", "")
        self._q = parse_qs(self.query_string, keep_blank_values=True)
        self._f, self.files = {}, {}
        ctype = headers.get("content-type", "")
        if body and method in ("POST", "PUT", "PATCH", "DELETE"):
            if ctype.startswith("application/x-www-form-urlencoded"):
                self._f = parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)
            elif ctype.startswith("multipart/form-data"):
                self._f, self.files = _multipart(body, ctype)
        self.query = {k: v[0] for k, v in self._q.items()}          # first value of each field
        self.form = {k: v[0] for k, v in self._f.items()}
        self.cookies = {}
        for item in headers.get("cookie", "").split(";"):
            k, _, v = item.strip().partition("=")
            if k:
                self.cookies[k] = unquote(v)

    def getlist(self, name):
        """All values of a field that appears several times (checkboxes, <select multiple>)."""
        return self._f.get(name) or self._q.get(name) or []

    @property
    def json(self):
        """The body parsed as JSON (None if there is none).  Bad JSON answers 400."""
        if self._json is None and self.body:
            try:
                self._json = json.loads(self.body.decode("utf-8"))
            except ValueError:
                raise HTTPError(400, "Invalid JSON") from None
        return self._json


class Response:
    def __init__(self, status=200):
        self.status, self.headers, self.cookies, self.body = status, {"content-type": "text/html; charset=utf-8"}, [], None


class Session(dict):
    """A dict kept in a signed cookie (no server-side storage).  Keep it small: browsers allow ~4 KB."""
    def __init__(self, site, cookie):
        super().__init__()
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
        self.session = Session(site, req.cookies.get(site.cookie_name))
        self.ns = None

    def namespace(self):
        r = self.req
        ns = self.ns = dict(self.site.base_ns)
        ns.update(request=r, method=r.method, query=r.query, form=r.form, files=r.files, params=r.params,
                  cookies=r.cookies, session=self.session, response=self.res, _w=self.out.append,
                  include=self.include, redirect=self.redirect, abort=self.abort, send=self.send,
                  send_json=self.send_json, header=self.header, status=self.status, cookie=self.cookie,
                  layout="_layout.pyp" if self.site.has_layout() else None)
        return ns

    def include(self, name, **variables):
        """Run another file in this page's scope (variables are shared)."""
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
        """Stop with an error page (your _404.pyp / _error.pyp)."""
        raise HTTPError(code, message)

    def send(self, body, content_type=None, code=None):
        """Replace the page with exactly this body (str or bytes) and stop."""
        self.res.body = body.encode("utf-8") if isinstance(body, str) else bytes(body)
        if content_type:
            self.header("content-type", content_type)
        if code:
            self.status(code)
        raise Stop

    def send_json(self, data, code=None):
        self.send(json.dumps(data, separators=(",", ":"), default=str), "application/json", code)


# ── the site: files, routing, running pages ─────────────────────────────────────────────────────────────────────
_DENY = {".py", ".pyc", ".pyp", ".db", ".sqlite", ".sqlite3", ".key", ".pem", ".env", ".log"}
_TEXTY = ("text/", "application/javascript", "application/json", "image/svg+xml", "application/xml")
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("application/javascript", ".mjs")
mimetypes.add_type("font/woff2", ".woff2")
mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("application/wasm", ".wasm")


class Site:
    def __init__(self, root, debug=False, trust_proxy=False, max_body=10 * 1024 * 1024, log=False, cross_origin=False):
        self.root = os.path.realpath(root)
        self.debug, self.trust_proxy, self.max_body, self.log = debug, trust_proxy, max_body, log
        self.cross_origin = cross_origin
        self.cookie_name = "nyx_session"
        self.cache = {}                                 # path -> (stamp, code, line map)
        self.files = {}                                 # path -> (stamp, headers, body)  small static files
        self.secret = self._secret()
        self.db = DB(os.environ.get("NYX_DB", "nyx.db"))
        self.filters = FILTERS
        self.base_ns = {"e": e, "_e": e, "_f": FILTERS, "filters": FILTERS, "Raw": Raw, "db": self.db, "site": self,
                        "json": json, "time": time, "os": os, "re": re, "title": "", "content": ""}

    def has_layout(self):
        return os.path.isfile(os.path.join(self.root, "_layout.pyp"))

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
        """-> ("page"|"file", filesystem path, params) or None."""
        parts = [p for p in urlpath.split("/") if p]
        for p in parts:
            if p[0] in "._" or "\\" in p or "\0" in p or ":" in p:
                return None
        return self._walk(self.root, parts, {})

    def _walk(self, d, parts, params):
        join, isfile, isdir = os.path.join, os.path.isfile, os.path.isdir
        if not parts:
            if isfile(join(d, "index.pyp")):
                return "page", join(d, "index.pyp"), params
            if isfile(join(d, "index.html")):
                return "file", join(d, "index.html"), params
            return None
        seg, rest = parts[0], parts[1:]
        p = join(d, seg)                                # 1. a file or folder with exactly this name
        if rest:
            if isdir(p):
                found = self._walk(p, rest, params)
                if found:
                    return found
        else:
            if isfile(p + ".pyp"):
                return "page", p + ".pyp", params
            if isfile(p) and not p.endswith(".pyp"):
                return "file", p, params
            if isdir(p):
                found = self._walk(p, [], params)
                if found:
                    return found
        try:
            names = sorted(n for n in os.listdir(d) if n.startswith("["))
        except OSError:
            return None
        for n in sorted(names, key=lambda n: n.startswith("[...")):     # 2. [id], then 3. [...rest]
            stem = n[:-4] if n.endswith(".pyp") else n
            if not stem.endswith("]"):
                continue
            key = stem[1:-1]
            if key.startswith("..."):
                if n.endswith(".pyp") and isfile(join(d, n)):
                    return "page", join(d, n), dict(params, **{key[3:]: "/".join(parts)})
            elif n.endswith(".pyp") and not rest and isfile(join(d, n)):
                return "page", join(d, n), dict(params, **{key: seg})
            elif not n.endswith(".pyp") and isdir(join(d, n)):
                found = self._walk(join(d, n), rest, dict(params, **{key: seg}))
                if found:
                    return found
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
    def run_page(self, req, path, params=None, status=None, message=None, _depth=0):
        """Run one .pyp file for a request -> (status, headers, body bytes)."""
        ctx = Ctx(self, req)
        req.params = params or {}
        if status:
            ctx.res.status = status
        ns = ctx.namespace()
        ns["error_status"], ns["error_message"] = status, message
        try:
            try:
                exec(self.load(path), ns)
                self._wrap(ctx, ns)
            except Stop:
                pass
        except HTTPError as ex:
            if _depth:
                return ex.status, {"content-type": "text/plain"}, str(ex).encode()
            return self.error_page(req, ex.status, ex.message, ctx)
        except Exception as ex:
            return self._crash(req, ctx, ex, _depth)
        return self._finish(ctx)

    def _wrap(self, ctx, ns):
        """Put the page into its layout(s): the page sets `layout = "_other.pyp"` or `layout = None`."""
        h = ctx.req.headers
        for _ in range(4):
            layout = ns.get("layout")
            if not layout or (h.get("hx-request") and not h.get("hx-boosted")):    # htmx fragments get no layout
                return
            content = Raw("".join(ctx.out))
            ctx.out.clear()
            ns["content"], ns["layout"] = content, None
            exec(self.load(self.inside(layout)), ns)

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
                    return self.run_page(req, path, None, status, message, _depth=1)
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
                    with open(fr.filename, encoding="utf-8") as f:
                        src = f.read().replace("\r\n", "\n").split("\n")
                    for i in range(max(0, n - 3), min(len(src), n + 2)):
                        lines.append("    %s %4d | %s" % (">" if i + 1 == n else " ", i + 1, src[i]))
                except OSError:
                    pass
        msg = "%s: %s" % (type(ex).__name__, ex)
        body = "<!doctype html><title>Error</title><body style='font:14px monospace;padding:1em'>" \
               "<h2 style='color:#b00'>%s</h2><pre>%s</pre><p>(debug mode: pass --no-debug to hide this)</p>" % (
                   _escape(msg), _escape("\n".join(lines)))
        return 500, {"content-type": "text/html; charset=utf-8"}, body.encode()

    def cross_site(self, req):
        """True for a browser form/fetch from another site (CSRF).  Browsers say so in Sec-Fetch-Site / Origin."""
        h = req.headers
        site_ = h.get("sec-fetch-site")
        if site_:
            return site_ not in ("same-origin", "none")
        origin = h.get("origin")
        return bool(origin) and urlsplit(origin).netloc.lower() != h.get("host", "").lower()

    def handle(self, req):
        """Everything for one request, in a worker thread -> (status, headers, body)."""
        if req.method in ("POST", "PUT", "PATCH", "DELETE") and not self.cross_origin and self.cross_site(req):
            return self.error_page(req, 403, "Cross-site request blocked")
        found = self.resolve(req.path)
        if found:
            kind, path, params = found
            if kind == "file":
                r = self.static(req, path)
                if r:
                    return r
            else:
                return self.run_page(req, path, params)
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
    "_layout.pyp": '<!doctype html>\n<html>\n<head>\n  <meta charset="utf-8">\n  <meta name="viewport" content="width=device-width, initial-scale=1">\n'
                   '  <title>{{ title or "My site" }}</title>\n  <link rel="stylesheet" href="/style.css">\n</head>\n<body>\n'
                   '<nav><a href="/">Home</a> <a href="/about">About</a></nav>\n<main>\n{{ content }}\n</main>\n</body>\n</html>\n',
    "index.pyp": '---\ntitle = "Home"\nname = query.get("name", "world")\n---\n<h1>Hello {{ name }}!</h1>\n'
                 '<ul>\n{% for i in range(1, 4) %}\n  <li>item {{ i }}</li>\n{% end %}\n</ul>\n',
    "about.pyp": '---\ntitle = "About"\n---\n<h1>About</h1>\n<p>Edit www/about.pyp and reload the page.</p>\n',
    "style.css": "body{font:16px/1.5 system-ui,sans-serif;margin:0}nav{background:#222;padding:.6em 1em}nav a{color:#fff;margin-right:1em;"
                 "text-decoration:none}main{max-width:40em;margin:1.5em auto;padding:0 1em}\n",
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
    ap.add_argument("--allow-cross-origin", action="store_true", help="do not block POSTs that come from other sites")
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
    site = Site(a.site, debug=debug, trust_proxy=a.trust_proxy, max_body=a.max_body * 1024 * 1024, log=a.log,
                cross_origin=a.allow_cross_origin)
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
