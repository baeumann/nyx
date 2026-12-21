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
import argparse, asyncio, base64, concurrent.futures, gzip, hashlib, hmac, http, io, json, mimetypes, os, re, secrets
import shutil, signal, socket, sqlite3, ssl, struct, sys, tempfile, threading, time, traceback
from email.utils import formatdate
from html import escape as _escape
from urllib.parse import parse_qs, quote, unquote, urlsplit

__version__ = "3.0.0"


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
    def __init__(self, status=404, message=None, headers=None):
        super().__init__(message or "HTTP %d" % status)
        self.status, self.message, self.headers = status, message, headers or {}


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
    """A file from a multipart form: .filename .safe_name .type .size .data .save(path) .open().
    Big uploads wait in a temp file, not in memory: use .save(path) (a move, instant) or .open() to read them."""
    def __init__(self, filename, ctype, data=None, path=None, size=None):
        self.filename, self.type, self._data, self.path = filename, ctype, data, path
        self.size = len(data) if data is not None else size

    @property
    def data(self):
        if self._data is None:
            with open(self.path, "rb") as f:
                return f.read()
        return self._data

    @property
    def safe_name(self):
        """The client's file name reduced to letters, digits and . _ - (never trust .filename)."""
        n = re.sub(r"[^\w.\-]+", "_", os.path.basename(self.filename.replace("\\", "/"))).strip("._")
        return n[-100:] or "file"

    def open(self):
        return io.BytesIO(self._data) if self._data is not None else open(self.path, "rb")

    def save(self, dest):
        if self._data is not None:
            with open(dest, "wb") as f:
                f.write(self._data)
        else:
            shutil.move(self.path, dest)
            self.path = dest


_SPOOL = 1024 * 1024                                    # multipart bodies above this wait in a temp file


def _find_delim(buf, delim, eof):
    """-> (index, False) of a real boundary (followed by CRLF or --), (index, True) if it may be one but the bytes that
    decide are not here yet, (-1, False) if there is none."""
    pos = 0
    while True:
        j = buf.find(delim, pos)
        if j < 0:
            return -1, False
        after = buf[j + len(delim):j + len(delim) + 2]
        if after in (b"\r\n", b"--"):
            return j, False
        if len(after) < 2 and not eof:
            return j, True
        pos = j + 1


def _multipart(f, ctype, to_disk, temps):
    """Parse multipart/form-data from a file object in constant memory -> (form {name: [values]}, files {name: Upload})."""
    m = re.search(r'boundary="?([^";]+)"?', ctype)
    form, files = {}, {}
    if not m:
        return form, files
    delim = b"\r\n--" + m.group(1).encode()
    keep = len(delim) + 4
    buf, state, name, fname, fctype, sink, size = b"\r\n", 0, None, None, None, None, 0

    def finish():
        nonlocal sink
        if sink is None:
            return
        if fname is not None:
            if isinstance(sink, io.BytesIO):
                files[name] = Upload(fname, fctype, data=sink.getvalue())
            else:
                sink.close()
                files[name] = Upload(fname, fctype, path=sink.name, size=size)
        else:
            form.setdefault(name, []).append(sink.getvalue().decode("utf-8", "replace"))
        sink = None

    eof = False
    while not eof:
        chunk = f.read(262144)
        eof = not chunk
        buf += chunk
        while True:
            if state == 0:                                          # looking for the next boundary
                i, more = _find_delim(buf, delim, eof)
                if i < 0 or more:
                    buf = buf[max(i, 0) if more else -keep:]
                    break
                buf, state = buf[i + len(delim):], 1
            if state == 1:                                          # "--" ends the form, CRLF starts a part
                if len(buf) < 2:
                    break
                if buf[:2] == b"--":
                    finish()
                    return form, files
                j = buf.find(b"\r\n")
                if j < 0:
                    break
                buf, state = buf[j + 2:], 2
            if state == 2:                                          # part headers
                j = buf.find(b"\r\n\r\n")
                if j < 0:
                    if len(buf) > 65536:
                        raise ValueError("multipart header too large")
                    break
                head, buf = buf[:j].decode("utf-8", "replace"), buf[j + 4:]
                nm = re.search(r'name="([^"]*)"', head)
                fn = re.search(r'filename="([^"]*)"', head)
                ct = re.search(r"(?i)content-type:\s*([^\r\n]+)", head)
                name, fname, fctype, size = nm.group(1) if nm else None, fn.group(1) if fn else None, ct.group(1).strip() if ct else "", 0
                if name is None:
                    sink = io.BytesIO()
                elif fname is not None and to_disk:
                    sink = tempfile.NamedTemporaryFile(delete=False, prefix="nyx-up-")
                    temps.append(sink.name)
                else:
                    sink = io.BytesIO()
                state = 3
            if state == 3:                                          # part body, up to the next boundary
                i, more = _find_delim(buf, delim, eof)
                if more:                                            # can't tell yet: keep it, read on
                    sink.write(buf[:i])
                    size += i
                    buf = buf[i:]
                    break
                if i >= 0:
                    sink.write(buf[:i])
                    size += i
                    buf, state = buf[i:], 0
                    if name is not None:
                        finish()
                    else:
                        sink = None
                    continue
                if len(buf) > keep:
                    sink.write(buf[:-keep])
                    size += len(buf) - keep
                    buf = buf[-keep:]
                    if fname is None and size > _SPOOL:
                        raise ValueError("form field too large")
                break
    finish()
    return form, files


class Request:
    """.method .path .query .form .files .params .cookies .headers .body .json .ip .https .host  (+ .getlist(name))"""
    __slots__ = ("method", "target", "path", "query_string", "headers", "body", "bodyfile", "ip", "https", "params",
                 "host", "query", "cookies", "_q", "_f", "_files", "_parsed", "_json", "_temps")

    def __init__(self, method, target, headers, body, ip, https, bodyfile=None):
        self.method, self.target, self.headers, self.body, self.ip, self.https = method, target, headers, body, ip, https
        self.bodyfile, self._temps = bodyfile, [bodyfile] if bodyfile else []
        path, _, self.query_string = target.partition("?")
        self.path, self.params, self._json = unquote(path), {}, None
        self.host = headers.get("host", "")
        self._q = parse_qs(self.query_string, keep_blank_values=True)
        self._f, self._files, self._parsed = {}, {}, False
        self.query = {k: v[0] for k, v in self._q.items()}          # first value of each field
        self.cookies = {}
        for item in headers.get("cookie", "").split(";"):
            k, _, v = item.strip().partition("=")
            if k:
                self.cookies[k] = unquote(v)

    def _parse(self):
        """Form fields and uploads are parsed on first use (so big uploads never block the event loop)."""
        self._parsed = True
        ctype = self.headers.get("content-type", "")
        if self.method not in ("POST", "PUT", "PATCH", "DELETE") or not (self.body or self.bodyfile):
            return
        try:
            if ctype.startswith("application/x-www-form-urlencoded"):
                self._f = parse_qs(self.body.decode("utf-8", "replace"), keep_blank_values=True)
            elif ctype.startswith("multipart/form-data"):
                if self.bodyfile:
                    with open(self.bodyfile, "rb") as f:
                        self._f, self._files = _multipart(f, ctype, True, self._temps)
                else:
                    self._f, self._files = _multipart(io.BytesIO(self.body), ctype, False, self._temps)
        except ValueError as ex:
            raise HTTPError(400, str(ex)) from None

    @property
    def form(self):
        if not self._parsed:
            self._parse()
        return {k: v[0] for k, v in self._f.items()}

    @property
    def files(self):
        if not self._parsed:
            self._parse()
        return self._files

    def getlist(self, name):
        """All values of a field that appears several times (checkboxes, <select multiple>)."""
        if not self._parsed:
            self._parse()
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

    def cleanup(self):
        for p in self._temps:
            try:
                os.unlink(p)
            except OSError:
                pass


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


# ── database: sqlite (default) or PostgreSQL ────────────────────────────────────────────────────────────────────
_QMARK = {}


def _qmark(sql):
    """'a = ? AND b = ?'  ->  'a = %s AND b = %s'  for PostgreSQL drivers (question marks inside quotes stay)."""
    r = _QMARK.get(sql)
    if r is None:
        out, q = [], None
        for ch in sql:
            if q:
                out.append("%%" if ch == "%" else ch)
                if ch == q:
                    q = None
            elif ch in "'\"":
                q = ch
                out.append(ch)
            else:
                out.append("%s" if ch == "?" else "%%" if ch == "%" else ch)
        r = _QMARK[sql] = "".join(out)
    return r


class DB:
    """db.query(sql, *args) -> [dict]   db.one(...) -> dict|None   db.value(...)   db.insert(table, **cols) -> new id
    db.execute(...) -> new id (sqlite) / row count   db.run(...) -> rows changed   db.script(sql)   with db.transaction():
    One connection per thread, autocommit.  Always use ? placeholders.  `url` is a file name (sqlite) or
    postgres://user:pass@host/dbname (needs the psycopg driver: pip install "psycopg[binary]")."""
    def __init__(self, url):
        self.url, self._local = url, threading.local()
        self.kind = "pg" if url.startswith(("postgres://", "postgresql://")) else "sqlite"
        self.path = url[7:] if url.startswith("sqlite:") and not url.startswith("sqlite:///") else url[10:] if url.startswith("sqlite:///") else url
        self.pk = "BIGSERIAL PRIMARY KEY" if self.kind == "pg" else "INTEGER PRIMARY KEY"   # for CREATE TABLE
        self._mod = None

    def conn(self):
        c = getattr(self._local, "c", None)
        if c is None:
            c = self._local.c = self._connect()
            self._local.tx = False
        return c

    def _connect(self):
        if self.kind == "sqlite":
            c = sqlite3.connect(self.path, timeout=15, isolation_level=None, check_same_thread=False)
            c.row_factory = sqlite3.Row
            try:
                c.execute("PRAGMA journal_mode=WAL")
                c.execute("PRAGMA synchronous=NORMAL")
                c.execute("PRAGMA busy_timeout=15000")
            except sqlite3.DatabaseError:
                pass
            return c
        try:
            import psycopg
            from psycopg.rows import dict_row
            self._mod = psycopg
            return psycopg.connect(self.url, autocommit=True, row_factory=dict_row)
        except ImportError:
            pass
        try:
            import psycopg2, psycopg2.extras
            self._mod = psycopg2
            c = psycopg2.connect(self.url, cursor_factory=psycopg2.extras.RealDictCursor)
            c.autocommit = True
            return c
        except ImportError:
            raise RuntimeError('PostgreSQL needs a driver:  pip install "psycopg[binary]"  (nython can install it on demand)') from None

    def _exec(self, sql, args):
        """-> a cursor with the results."""
        for attempt in (0, 1):
            c = self.conn()
            try:
                if self.kind == "sqlite":
                    return c.execute(sql, args)
                cur = c.cursor()
                cur.execute(_qmark(sql), args)
                return cur
            except Exception as ex:
                dead = self._mod is not None and isinstance(ex, (self._mod.OperationalError, self._mod.InterfaceError))
                if attempt or not dead or self._local.tx:
                    raise
                try:                                    # the server restarted or closed the connection: reconnect once
                    c.close()
                except Exception:
                    pass
                self._local.c = None

    def query(self, sql, *args):
        return [dict(r) for r in self._exec(sql, args).fetchall()]

    def one(self, sql, *args):
        r = self._exec(sql, args).fetchone()
        return dict(r) if r else None

    def value(self, sql, *args):
        r = self._exec(sql, args).fetchone()
        return (r[0] if self.kind == "sqlite" else next(iter(r.values()))) if r else None

    def execute(self, sql, *args):
        cur = self._exec(sql, args)
        if self.kind == "sqlite":
            return cur.lastrowid
        if cur.description:                             # INSERT ... RETURNING id
            r = cur.fetchone()
            return next(iter(r.values())) if r else None
        return cur.rowcount

    def run(self, sql, *args):
        """Execute and return how many rows changed."""
        return self._exec(sql, args).rowcount

    def insert(self, table, **cols):
        """db.insert("posts", title="Hi", body="...") -> the new id (the table needs an `id` column)."""
        if not re.fullmatch(r"\w+", table) or not all(re.fullmatch(r"\w+", k) for k in cols):
            raise ValueError("bad table or column name")
        return self.value("INSERT INTO %s (%s) VALUES (%s) RETURNING id" % (
            table, ", ".join(cols), ", ".join("?" * len(cols))), *cols.values())

    def script(self, sql):
        c = self.conn()
        if self.kind == "sqlite":
            c.executescript(sql)
        else:
            c.cursor().execute(sql)

    def transaction(self):
        db = self

        class _T:
            def __enter__(self):
                db._exec("BEGIN", ())
                db._local.tx = True

            def __exit__(self, et, ev, tb):
                db._local.tx = False
                db._exec("ROLLBACK" if et else "COMMIT", ())
        return _T()


class Cache:
    """cache.get(key), cache.set(key, value, ttl=60), cache.delete(key), cache.remember(key, ttl, fn).
    Values are JSON.  Lives in the database, so all workers (and servers, with PostgreSQL) share it."""
    def __init__(self, site):
        self.site = site

    def get(self, key, default=None):
        self.site.tables()
        row = self.site.db.one("SELECT v FROM nyx_cache WHERE k = ? AND exp > ?", key[:190], time.time())
        return json.loads(row["v"]) if row else default

    def set(self, key, value, ttl=60):
        self.site.tables()
        now = time.time()
        self.site.db.run("INSERT INTO nyx_cache (k, v, exp) VALUES (?, ?, ?) ON CONFLICT (k) DO UPDATE SET v = excluded.v, exp = excluded.exp",
                         key[:190], json.dumps(value, default=str), now + ttl)
        if secrets.randbelow(200) == 0:
            self.site.db.run("DELETE FROM nyx_cache WHERE exp < ?", now)
        return value

    def delete(self, key):
        self.site.tables()
        self.site.db.run("DELETE FROM nyx_cache WHERE k = ?", key[:190])

    def remember(self, key, ttl, fn):
        """The cached value, or fn() stored for ttl seconds."""
        hit = self.get(key, _MISSING)
        return self.set(key, fn(), ttl) if hit is _MISSING else hit


_MISSING = object()


# ── accounts ────────────────────────────────────────────────────────────────────────────────────────────────────
def hash_password(password):
    """scrypt with a random salt -> 'scrypt$16384$8$1$salt$hash' (store this string)."""
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
    return "scrypt$16384$8$1$%s$%s" % (base64.b64encode(salt).decode(), base64.b64encode(h).decode())


def check_password(password, stored):
    try:
        _, n, r, p, salt, h = stored.split("$")
        got = hashlib.scrypt(password.encode("utf-8"), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=32)
        return hmac.compare_digest(got, base64.b64decode(h))
    except Exception:
        return False


_DUMMY_HASH = None


class Auth:
    """auth.register(username, password, email=None, role="user") -> user dict (ValueError with a message if invalid)
    auth.login(username, password) -> user or None     auth.logout()     auth.set_password(user_id, password)
    auth.set_role(user_id, role)     auth.get(user_id)
    The logged-in user of a page is `user` (a dict with id, username, email, role, created) or None."""
    def __init__(self, ctx):
        self.ctx, self.site = ctx, ctx.site

    def get(self, uid):
        row = self.site.db.one("SELECT id, username, email, role, created FROM nyx_users WHERE id = ?", uid)
        return row

    def register(self, username, password, email=None, role="user"):
        site = self.site
        site.tables()
        username = (username or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]{3,32}", username):
            raise ValueError("Username: 3-32 letters, digits, _ . -")
        if not isinstance(password, str) or not 8 <= len(password) <= 1000:
            raise ValueError("Password: at least 8 characters")
        email = (email or "").strip() or None
        if email is not None and (len(email) > 190 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email)):
            raise ValueError("That email address looks wrong")
        site.rate_limit("register:" + self.ctx.req.ip, 20, 3600)
        if site.db.value("SELECT id FROM nyx_users WHERE lower(username) = ?", username.lower()):
            raise ValueError("That username is taken")
        try:
            uid = site.db.insert("nyx_users", username=username, email=email or None, pw=hash_password(password),
                                 role=role, created=time.time())
        except Exception as ex:
            if "unique" in str(ex).lower() or "duplicate" in str(ex).lower():
                raise ValueError("That username is taken") from None
            raise
        return self.get(uid)

    def login(self, username, password):
        global _DUMMY_HASH
        site = self.site
        site.tables()
        site.rate_limit("login:%s:%s" % (self.ctx.req.ip, (username or "").lower()[:60]), 10, 300)
        row = site.db.one("SELECT id, pw FROM nyx_users WHERE lower(username) = ?", (username or "").strip().lower())
        if row is None:
            if _DUMMY_HASH is None:
                _DUMMY_HASH = hash_password("nyx")
            check_password(password or "", _DUMMY_HASH)         # same work for unknown users: no timing hint
            return None
        if not check_password(password or "", row["pw"]):
            return None
        self.ctx.session["uid"] = row["id"]
        self.ctx.session["t"] = int(time.time())
        user = self.ctx.user = self.get(row["id"])
        return user

    def logout(self):
        self.ctx.session.pop("uid", None)
        self.ctx.session.pop("t", None)
        self.ctx.user = None
        self.ctx.ns["user"] = None

    def set_password(self, uid, password):
        if not isinstance(password, str) or not 8 <= len(password) <= 1000:
            raise ValueError("Password: at least 8 characters")
        self.site.db.run("UPDATE nyx_users SET pw = ? WHERE id = ?", hash_password(password), uid)

    def set_role(self, uid, role):
        self.site.db.run("UPDATE nyx_users SET role = ? WHERE id = ?", role, uid)
        self.site.users.pop(uid, None)


class Jobs:
    """jobs.enqueue("send_mail", to="a@b.c", delay=0)   runs  def run(**payload)  from <site>/_jobs/send_mail.py in a
    background thread of the server (retried with growing delay, 5 tries).  jobs.pending() counts the waiting ones."""
    def __init__(self, site):
        self.site, self.mods, self.thread = site, {}, None

    def enqueue(self, name, delay=0, **payload):
        self.site.tables()
        return self.site.db.insert("nyx_jobs", name=name, payload=json.dumps(payload, default=str), status="new",
                                   run_at=time.time() + delay, tries=0)

    def pending(self):
        self.site.tables()
        return self.site.db.value("SELECT COUNT(*) FROM nyx_jobs WHERE status IN ('new', 'running')")

    def _module(self, name):
        import importlib.util
        if not re.fullmatch(r"\w+", name):
            raise ValueError("bad job name")
        path = os.path.join(self.site.root, "_jobs", name + ".py")
        stamp = os.stat(path).st_mtime_ns
        hit = self.mods.get(name)
        if not hit or hit[0] != stamp:
            spec = importlib.util.spec_from_file_location("nyx_job_" + name, path)
            mod = importlib.util.module_from_spec(spec)
            mod.db, mod.site, mod.cache, mod.publish, mod.jobs = self.site.db, self.site, self.site.kv, self.site.hub.publish, self
            spec.loader.exec_module(mod)
            hit = self.mods[name] = (stamp, mod)
        return hit[1]

    def run_one(self):
        """Claim and run one waiting job -> True if there was one."""
        db, now = self.site.db, time.time()
        db.run("UPDATE nyx_jobs SET status = 'new' WHERE status = 'running' AND started < ?", now - 600)
        row = db.one("SELECT id, name, payload, tries FROM nyx_jobs WHERE status = 'new' AND run_at <= ? ORDER BY id LIMIT 1", now)
        if not row or db.run("UPDATE nyx_jobs SET status = 'running', started = ? WHERE id = ? AND status = 'new'", now, row["id"]) != 1:
            return bool(row)
        try:
            self._module(row["name"]).run(**json.loads(row["payload"] or "{}"))
            db.run("DELETE FROM nyx_jobs WHERE id = ?", row["id"])
        except Exception as ex:
            if self.site.log or self.site.debug:
                traceback.print_exc()
            tries = row["tries"] + 1
            if tries >= 5:
                db.run("UPDATE nyx_jobs SET status = 'failed', tries = ?, error = ? WHERE id = ?", tries, repr(ex)[:500], row["id"])
            else:
                db.run("UPDATE nyx_jobs SET status = 'new', tries = ?, run_at = ?, error = ? WHERE id = ?",
                       tries, time.time() + 10 * 2 ** tries, repr(ex)[:500], row["id"])
        return True

    def start(self, stop):
        """Poll for jobs in a daemon thread until `stop` (a threading.Event) is set."""
        def loop():
            while not stop.is_set():
                try:
                    busy = self.run_one()
                except Exception:
                    traceback.print_exc()
                    busy = False
                if not busy:
                    stop.wait(1.0)
        self.thread = threading.Thread(target=loop, name="nyx-jobs", daemon=True)
        self.thread.start()


# ── what a page sees ────────────────────────────────────────────────────────────────────────────────────────────
class Ctx:
    """One per request: the functions and variables a page can use."""
    def __init__(self, site, req):
        self.site, self.req, self.res = site, req, Response()
        self.out = []
        self.session = Session(site, req.cookies.get(site.cookie_name))
        self.ns = None
        self.user = None

    def namespace(self):
        r, site = self.req, self.site
        ns = self.ns = dict(site.base_ns)
        uid = self.session.get("uid")
        if uid is not None and time.time() - self.session.get("t", 0) < 30 * 86400:
            self.user = site.user_by_id(uid)
        ns.update(request=r, method=r.method, query=r.query, form=r.form, files=r.files, params=r.params,
                  cookies=r.cookies, session=self.session, response=self.res, _w=self.out.append,
                  include=self.include, redirect=self.redirect, abort=self.abort, send=self.send,
                  send_json=self.send_json, send_file=self.send_file, stream=self.stream, sse=self.sse,
                  websocket=self.websocket, header=self.header, status=self.status, cookie=self.cookie,
                  user=self.user, auth=Auth(self), login_required=self.login_required, require_role=self.require_role,
                  layout="_layout.pyp" if site.has_layout() else None)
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

    def send_file(self, path, content_type=None, download_name=None, cache="private, max-age=0"):
        """Send a file from disk (any path your code chooses): Range requests (video seeking), ETag, streamed."""
        r = self.site.serve_file(self.req, path, content_type, download_name, cache)
        if r is None:
            raise HTTPError(404)
        self.res.status, hdrs, self.res.body = r
        self.res.headers.update(hdrs)
        raise Stop

    def stream(self, iterable, content_type="text/plain; charset=utf-8"):
        """Send a generator's output while it is produced (chunked).  Runs outside the page threads."""
        self.res.body = IterBody(iterable)
        self.header("content-type", content_type)
        raise Stop

    def sse(self, *channels):
        """Server-sent events: the browser's EventSource gets everything published to these channels.
        In JS:  new EventSource("/events").onmessage = e => ..."""
        if not channels:
            raise ValueError("sse() needs at least one channel")
        self.res.body = SSEBody(channels)
        raise Stop

    def websocket(self, on_message=None, on_open=None, on_close=None, max_size=None):
        """Turn this request into a WebSocket.  Callbacks get the socket: on_open(ws), on_message(ws, message),
        on_close(ws).  ws.send(x), ws.subscribe(channel), ws.close().  Cross-site connections are refused."""
        req = self.req
        origin = req.headers.get("origin")
        if origin and not self.site.cross_origin and urlsplit(origin).netloc.lower() != req.host.lower():
            raise HTTPError(403, "Cross-site WebSocket blocked")
        self.res.body = WSBody(on_open, on_message, on_close, dict(self.session), self.user, max_size or self.site.max_ws_message)
        self.res.status = 101
        raise Stop

    def login_required(self):
        """Send visitors that aren't logged in to the login page (or answer 401 to non-browser requests)."""
        if self.user is None:
            if "text/html" in self.req.headers.get("accept", "text/html"):
                self.redirect("%s?next=%s" % (self.site.login_url, quote(self.req.target, safe="")))
            raise HTTPError(401, "Login required")
        return self.user

    def require_role(self, *roles):
        user = self.login_required()
        if user["role"] not in roles:
            raise HTTPError(403, "Not allowed")
        return user


# ── the site: files, routing, running pages ─────────────────────────────────────────────────────────────────────
_DENY = {".py", ".pyc", ".pyp", ".db", ".sqlite", ".sqlite3", ".key", ".pem", ".env", ".log"}
_TEXTY = ("text/", "application/javascript", "application/json", "image/svg+xml", "application/xml")
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("application/javascript", ".mjs")
mimetypes.add_type("font/woff2", ".woff2")
mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("application/wasm", ".wasm")


class Site:
    def __init__(self, root, debug=False, trust_proxy=False, max_body=10 * 1024 * 1024, log=False, cross_origin=False,
                 max_upload=1024 * 1024 * 1024, gzip=True, db=None):
        self.root = os.path.realpath(root)
        self.debug, self.trust_proxy, self.max_body, self.log = debug, trust_proxy, max_body, log
        self.cross_origin, self.max_upload, self.gzip = cross_origin, max_upload, gzip
        self.max_ws_message, self.flood_limit, self._flood = 1024 * 1024, 0, {}
        self.login_url, self.users, self._tables_ready = "/login", {}, False
        self._tables_lock = threading.Lock()
        self.cookie_name = "nyx_session"
        self.cache = {}                                 # path -> (stamp, code, line map)
        self.files = {}                                 # path -> (stamp, headers, body)  small static files
        self.secret = self._secret()
        self.db = DB(db or os.environ.get("NYX_DB", "nyx.db"))
        self.filters = FILTERS
        self.hub, self.kv, self.jobs = Hub(self), Cache(self), Jobs(self)
        self.base_ns = {"e": e, "_e": e, "_f": FILTERS, "filters": FILTERS, "Raw": Raw, "db": self.db, "site": self,
                        "json": json, "time": time, "os": os, "re": re, "title": "", "content": "",
                        "cache": self.kv, "jobs": self.jobs, "publish": self.hub.publish,
                        "rate_limit": self.rate_limit}

    def tables(self):
        """Create nyx's own tables (users, cache, rate limits, jobs) the first time they are needed."""
        if self._tables_ready:
            return
        with self._tables_lock:
            if self._tables_ready:
                return
            db = self.db
            for attempt in (0, 1):
                try:
                    self._create_tables(db)
                    break
                except Exception:
                    if attempt:
                        raise
                    time.sleep(0.3)                     # another worker was creating them at the same moment
            self._tables_ready = True

    @staticmethod
    def _create_tables(db):
        if True:
            db.script("""
CREATE TABLE IF NOT EXISTS nyx_users (id %(pk)s, username VARCHAR(190) NOT NULL UNIQUE, email VARCHAR(190), pw TEXT NOT NULL,
                                      role VARCHAR(40) NOT NULL DEFAULT 'user', created DOUBLE PRECISION);
CREATE TABLE IF NOT EXISTS nyx_cache (k VARCHAR(190) PRIMARY KEY, v TEXT, exp DOUBLE PRECISION);
CREATE TABLE IF NOT EXISTS nyx_rate (k VARCHAR(190) PRIMARY KEY, win BIGINT, n INTEGER);
CREATE TABLE IF NOT EXISTS nyx_jobs (id %(pk)s, name VARCHAR(100), payload TEXT, status VARCHAR(10), run_at DOUBLE PRECISION,
                                     started DOUBLE PRECISION, tries INTEGER, error TEXT);
CREATE INDEX IF NOT EXISTS nyx_jobs_status ON nyx_jobs (status, run_at);
""" % {"pk": db.pk})

    def user_by_id(self, uid):
        """The logged-in user's row, cached for 5 seconds per process."""
        hit = self.users.get(uid)
        now = time.time()
        if hit and hit[0] > now:
            return hit[1]
        self.tables()
        user = self.db.one("SELECT id, username, email, role, created FROM nyx_users WHERE id = ?", uid)
        if len(self.users) > 5000:
            self.users.clear()
        self.users[uid] = (now + 5, user)
        return user

    def rate_limit(self, key, limit, per=60):
        """Allow `limit` calls per `per` seconds for this key (shared by all workers), else answer 429:
        rate_limit("post:" + request.ip, 10, 60)"""
        self.tables()
        now = time.time()
        end = (int(now // per) + 1) * per                # a window is named by the second it ends
        n = self.db.value("INSERT INTO nyx_rate (k, win, n) VALUES (?, ?, 1) ON CONFLICT (k) DO UPDATE SET "
                          "n = CASE WHEN nyx_rate.win = excluded.win THEN nyx_rate.n + 1 ELSE 1 END, win = excluded.win "
                          "RETURNING n", key[:190], int(end))
        if n > limit:
            raise HTTPError(429, "Too many requests, slow down", {"retry-after": str(int(end - now) + 1)})
        if secrets.randbelow(500) == 0:
            self.db.run("DELETE FROM nyx_rate WHERE win < ?", int(now) - 60)

    def flood(self, ip):
        """Cheap per-process limit of requests per minute for one address (--flood N).  True = too many."""
        if not self.flood_limit:
            return False
        now = int(time.time() // 60)
        rec = self._flood.get(ip)
        if rec is None or rec[0] != now:
            if len(self._flood) > 20000:
                self._flood.clear()
            rec = self._flood[ip] = [now, 0]
        rec[1] += 1
        return rec[1] > self.flood_limit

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
        return self.serve_file(req, path)

    @staticmethod
    def _range(header, size):
        """'bytes=a-b' -> (start, end) | "bad" | None (no usable single range: send the whole file)."""
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", header.strip())
        if not m or not (m.group(1) or m.group(2)):
            return None
        a, b = m.groups()
        if not a:
            n = int(b)
            start, end = max(0, size - n), size - 1
            if n == 0:
                return "bad"
        else:
            start, end = int(a), min(int(b) if b else size - 1, size - 1)
        return "bad" if start >= size or start > end else (start, end)

    def serve_file(self, req, path, ctype=None, filename=None, cache="public, max-age=60"):
        """A file as a response: ETag/304, Range (video seeking), gzip for text, sent from disk when it is big.
        -> (status, headers, body)   Used for static files and by send_file()."""
        try:
            st = os.stat(path)
        except OSError:
            return None
        if not os.path.isfile(path):
            return None
        size, stamp = st.st_size, (st.st_mtime_ns, st.st_size)
        cacheable = ctype is None and not filename
        hit = self.files.get(path) if cacheable else None
        if not hit or hit[0] != stamp:
            ctype = ctype or mimetypes.guess_type(path)[0] or "application/octet-stream"
            if ctype.startswith(_TEXTY) and "charset" not in ctype:
                ctype += "; charset=utf-8"
            hdrs = {"content-type": ctype, "etag": 'W/"%x-%x"' % (st.st_mtime_ns // 1000, size), "cache-control": cache,
                    "last-modified": formatdate(st.st_mtime, usegmt=True), "accept-ranges": "bytes"}
            if filename:
                hdrs["content-disposition"] = "attachment; filename*=UTF-8''%s" % quote(filename, safe="")
            body = None
            if size <= 1024 * 1024:                     # small: keep it in memory
                with open(path, "rb") as f:
                    body = f.read()
            hit = (stamp, hdrs, body, [None])
            if body is not None and cacheable:
                self.files[path] = hit
        hdrs, body = hit[1], hit[2]
        if req.headers.get("if-none-match") == hdrs["etag"]:
            return 304, {"etag": hdrs["etag"], "cache-control": hdrs["cache-control"]}, b""
        rng = req.headers.get("range")
        if rng and req.headers.get("if-range", hdrs["etag"]) not in (hdrs["etag"], hdrs["last-modified"]):
            rng = None                                  # the file changed: send all of it
        if rng:
            r = self._range(rng, size)
            if r == "bad":
                return 416, {"content-range": "bytes */%d" % size}, b""
            if r:
                h = dict(hdrs, **{"content-range": "bytes %d-%d/%d" % (r[0], r[1], size)})
                return 206, h, (body[r[0]:r[1] + 1] if body is not None else FileBody(path, r[0], r[1]))
        if body is None:
            return 200, hdrs, FileBody(path, 0, size - 1) if size else b""
        if len(body) >= 512 and self.gzip and "gzip" in req.headers.get("accept-encoding", "") and \
                hdrs["content-type"].startswith(_TEXTY):
            if hit[3][0] is None:
                hit[3][0] = gzip.compress(body, 6, mtime=0)
            return 200, dict(hdrs, **{"content-encoding": "gzip", "vary": "Accept-Encoding"}), hit[3][0]
        return 200, hdrs, body

    def compress(self, req, result):
        """gzip dynamic text pages (the work happens in the page thread, not on the event loop)."""
        status, hdrs, body = result
        if status != 200 or not isinstance(body, bytes) or len(body) < 512 or "content-encoding" in hdrs \
                or "gzip" not in req.headers.get("accept-encoding", "") \
                or not hdrs.get("content-type", "").startswith(_TEXTY):
            return result
        return status, dict(hdrs, **{"content-encoding": "gzip", "vary": "Accept-Encoding"}), gzip.compress(body, 4, mtime=0)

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
            code, hdrs, body = self.error_page(req, ex.status, ex.message, ctx)
            return code, dict(hdrs, **ex.headers) if ex.headers else hdrs, body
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
        r = self._handle(req)
        return self.compress(req, r) if self.gzip else r

    def _handle(self, req):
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


def _head_bytes(status, headers, keep, length=None, chunked=False):
    phrase = _PHRASES.get(status)
    if phrase is None:
        phrase = _PHRASES[status] = http.HTTPStatus(status).phrase if status in http.HTTPStatus._value2member_map_ else "Status"
    lines = ["HTTP/1.1 %d %s" % (status, phrase), "Date: " + _date(), "Server: nyx", "X-Content-Type-Options: nosniff",
             "Connection: " + ("keep-alive" if keep else "close")]
    if "x-frame-options" not in headers:                # defaults a page can replace with header("x-frame-options", ...)
        lines.append("X-Frame-Options: SAMEORIGIN")
    if "referrer-policy" not in headers:
        lines.append("Referrer-Policy: strict-origin-when-cross-origin")
    if chunked:
        lines.append("Transfer-Encoding: chunked")
    elif length is not None and status != 304 and status != 204 and status != 101:
        lines.append("Content-Length: %d" % length)
    for k, v in headers.items():
        if isinstance(v, list):
            lines.extend("%s: %s" % (k.title(), x) for x in v)
        else:
            lines.append("%s: %s" % (k.title(), v))
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1", "replace")


def _response(status, headers, body, head_only, keep):
    data = _head_bytes(status, headers, keep, len(body))
    return data if head_only or status in (304, 204) else data + body


# ── bodies that are not just bytes: big files, streams, server-sent events, websockets ──────────────────────────
class _Body:
    """A response that is written by itself.  write() returns whether the connection may be kept alive."""
    async def write(self, srv, reader, writer, req, status, headers, head_only, keep):
        raise NotImplementedError


class FileBody(_Body):
    """Part of a file, sent straight from disk (sendfile).  Big videos, downloads, Range requests."""
    def __init__(self, path, start, end):
        self.path, self.start, self.end = path, start, end

    async def write(self, srv, reader, writer, req, status, headers, head_only, keep):
        n = self.end - self.start + 1
        writer.write(_head_bytes(status, headers, keep, n))
        if head_only or n <= 0:
            return keep
        await writer.drain()
        with open(self.path, "rb") as f:
            await asyncio.get_running_loop().sendfile(writer.transport, f, self.start, n)
        return keep


class IterBody(_Body):
    """A generator or any iterable: sent with chunked transfer encoding while it produces output.  It runs in the
    stream pool, never in the page pool, so slow streams don't block pages."""
    def __init__(self, iterable):
        self.it = iter(iterable)

    async def write(self, srv, reader, writer, req, status, headers, head_only, keep):
        loop, it = asyncio.get_running_loop(), self.it

        def nxt():
            try:
                return next(it)
            except StopIteration:
                return None
        writer.write(_head_bytes(status, headers, keep, chunked=True))
        try:
            while not head_only:
                chunk = await loop.run_in_executor(srv.stream_pool, nxt)
                if chunk is None:
                    break
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8")
                if chunk:
                    writer.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                    await writer.drain()
            else:
                return keep
            writer.write(b"0\r\n\r\n")
            return keep
        finally:
            close = getattr(it, "close", None)
            if close:
                await loop.run_in_executor(srv.stream_pool, close)


class Hub:
    """Publish/subscribe between pages, SSE streams and WebSockets.  publish(channel, data) reaches everybody that
    subscribed, in this process at once and in other workers/servers through the database (when the bus is on)."""
    def __init__(self, site):
        self.site, self.subs, self.lock = site, {}, threading.Lock()
        self.bus, self.last_id, self.last_prune, self.loop, self.wake = False, 0, 0, None, None

    def subscribe(self, loop, channels, fn):
        """fn(channel, data) is called ON THE EVENT LOOP for every message.  -> a handle for unsubscribe()."""
        handle = (loop, fn, tuple(channels))
        with self.lock:
            for ch in channels:
                self.subs.setdefault(ch, set()).add(handle)
        return handle

    def unsubscribe(self, handle, channels=None):
        with self.lock:
            for ch in channels or handle[2]:
                group = self.subs.get(ch)
                if group:
                    group.discard(handle)
                    if not group:
                        del self.subs[ch]

    def publish(self, channel, data):
        if not self.bus:
            self._deliver(channel, data)
            return
        self.site.db.execute("INSERT INTO nyx_events (channel, data, ts) VALUES (?, ?, ?)",
                             channel, json.dumps(data, default=str), time.time())
        try:                                            # look at the table right away instead of waiting for the next poll
            self.loop.call_soon_threadsafe(self.wake.set)
        except RuntimeError:
            pass

    def _deliver(self, channel, data):
        with self.lock:
            group = list(self.subs.get(channel, ()))
        for loop, fn, _ in group:
            try:
                loop.call_soon_threadsafe(fn, channel, data)
            except RuntimeError:                        # that loop is gone
                pass

    # the bus: with several workers/servers every publish is a row in the database, every process reads the new rows
    # in order, so all of them (and all their clients) see the messages in the same order
    def start_bus(self):
        db = self.site.db
        db.script("CREATE TABLE IF NOT EXISTS nyx_events (id %s, channel VARCHAR(190), data TEXT, ts DOUBLE PRECISION)" % db.pk)
        self.last_id = db.value("SELECT COALESCE(MAX(id), 0) FROM nyx_events") or 0
        self.loop, self.wake = asyncio.get_running_loop(), asyncio.Event()
        self.bus = True

    def poll(self):
        db, now = self.site.db, time.time()
        rows = db.query("SELECT id, channel, data FROM nyx_events WHERE id > ? ORDER BY id LIMIT 500", self.last_id)
        if rows:
            self.last_id = rows[-1]["id"]
        if now - self.last_prune > 60:
            self.last_prune = now
            db.execute("DELETE FROM nyx_events WHERE ts < ?", now - 120)
        return [(r["channel"], json.loads(r["data"])) for r in rows]

    async def bus_loop(self, srv):
        loop = asyncio.get_running_loop()
        while True:
            try:
                await asyncio.wait_for(self.wake.wait(), 0.1)
            except asyncio.TimeoutError:
                pass
            self.wake.clear()
            try:
                for ch, data in await loop.run_in_executor(srv.pool or srv.stream_pool, self.poll):
                    self._deliver(ch, data)
            except Exception:
                traceback.print_exc()
                await asyncio.sleep(2)


class SSEBody(_Body):
    """Server-sent events: the browser's EventSource gets every message published to the channel(s).  No thread is
    used while the connection waits."""
    def __init__(self, channels, first=()):
        self.channels, self.first = channels, first

    @staticmethod
    def fmt(data, event=None):
        text = data if isinstance(data, str) else json.dumps(data, default=str)
        out = ("event: %s\n" % event) if event else ""
        return (out + "".join("data: %s\n" % ln for ln in text.split("\n")) + "\n").encode("utf-8")

    async def write(self, srv, reader, writer, req, status, headers, head_only, keep):
        headers = dict(headers, **{"content-type": "text/event-stream", "cache-control": "no-cache",
                                   "x-accel-buffering": "no"})
        writer.write(_head_bytes(status, headers, False))
        if head_only:
            return False
        loop, q = asyncio.get_running_loop(), asyncio.Queue(maxsize=1000)
        many = len(self.channels) > 1

        def push(ch, data):
            try:
                q.put_nowait((ch, data))
            except asyncio.QueueFull:
                q.put_nowait(None)                      # a client that can't keep up is dropped; EventSource reconnects
        handle = srv.site.hub.subscribe(loop, self.channels, push)
        writer.write(b"retry: 3000\n: connected\n\n")
        for ev in self.first:
            writer.write(self.fmt(ev))
        watcher, getter = asyncio.ensure_future(reader.read(1)), None
        try:
            await writer.drain()
            while True:
                getter = getter or asyncio.ensure_future(q.get())
                done, _ = await asyncio.wait({getter, watcher}, timeout=15, return_when=asyncio.FIRST_COMPLETED)
                if watcher in done:                     # the client went away
                    break
                if getter in done:
                    item, getter = getter.result(), None
                    if item is None:
                        break
                    writer.write(self.fmt(item[1], item[0] if many else None))
                else:
                    writer.write(b": ping\n\n")
                await writer.drain()
        finally:
            srv.site.hub.unsubscribe(handle)
            watcher.cancel()
            if getter:
                getter.cancel()
        return False


_WS_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _ws_frame(op, payload=b""):
    n = len(payload)
    if n < 126:
        head = bytes([0x80 | op, n])
    elif n < 65536:
        head = bytes([0x80 | op, 126]) + struct.pack(">H", n)
    else:
        head = bytes([0x80 | op, 127]) + struct.pack(">Q", n)
    return head + payload


def _unmask(data, mask):
    n = len(data)
    if not n:
        return data
    return (int.from_bytes(data, "big") ^ int.from_bytes((mask * (n // 4 + 1))[:n], "big")).to_bytes(n, "big")


class WebSocket:
    """One browser connection.  Thread-safe: ws.send() works from any page code or thread."""
    def __init__(self, loop, req, session, user, hub, ip):
        self.loop, self.request, self.session, self.user, self.ip = loop, req, session, user, ip
        self.data, self.closed, self._hub, self._subs = {}, False, hub, {}
        self._q = asyncio.Queue()

    def send(self, message):
        """Text (str), binary (bytes) or anything JSON can hold (dict, list, number)."""
        if isinstance(message, bytes):
            frame = _ws_frame(2, message)
        else:
            frame = _ws_frame(1, (message if isinstance(message, str) else json.dumps(message, default=str)).encode("utf-8"))
        self._enqueue(frame)

    def close(self, code=1000, reason=""):
        self._enqueue(_ws_frame(8, struct.pack(">H", code) + reason.encode("utf-8")[:100]))
        self._enqueue(None)

    def subscribe(self, *channels):
        """Receive everything published to these channels (publish(channel, data) from any page, socket or worker)."""
        new = [c for c in channels if c not in self._subs]
        if new:
            h = self._hub.subscribe(self.loop, new, lambda ch, data: self.send(data))
            for c in new:
                self._subs[c] = h

    def unsubscribe(self, *channels):
        for c in channels:
            h = self._subs.pop(c, None)
            if h:
                self._hub.unsubscribe(h, [c])

    def publish(self, channel, data):
        self._hub.publish(channel, data)

    def _enqueue(self, frame):
        if not self.closed:
            try:
                self.loop.call_soon_threadsafe(self._put, frame)
            except RuntimeError:
                pass

    def _put(self, frame):
        if frame is None:
            self.closed = True
        if self._q.qsize() > 1000:                      # a client that can't keep up is dropped
            self.closed = True
            frame = None
        self._q.put_nowait(frame)


class WSBody(_Body):
    def __init__(self, on_open, on_message, on_close, session, user, max_size):
        self.on_open, self.on_message, self.on_close = on_open, on_message, on_close
        self.session, self.user, self.max_size = session, user, max_size

    async def write(self, srv, reader, writer, req, status, headers, head_only, keep):
        h = req.headers
        key = h.get("sec-websocket-key", "")
        if "websocket" not in h.get("upgrade", "").lower() or h.get("sec-websocket-version") != "13" or not key:
            writer.write(_response(400, {}, b"Bad WebSocket handshake", False, False))
            return False
        accept = base64.b64encode(hashlib.sha1(key.encode() + _WS_GUID).digest()).decode()
        writer.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      "Sec-WebSocket-Accept: %s\r\n\r\n" % accept).encode())
        loop = asyncio.get_running_loop()
        ws = WebSocket(loop, req, self.session, self.user, srv.site.hub, req.ip)

        async def sender():
            while True:
                frame = await ws._q.get()
                if frame is None:
                    break
                writer.write(frame)
                await writer.drain()

        async def pinger():
            while True:
                await asyncio.sleep(30)
                ws._enqueue(_ws_frame(9))
        send_task, ping_task = asyncio.ensure_future(sender()), asyncio.ensure_future(pinger())
        code = 1000

        async def call(fn, *args):
            if fn is None:
                return
            try:
                if srv.pool is None:
                    fn(*args)
                else:
                    await loop.run_in_executor(srv.pool, fn, *args)
            except Exception:
                if srv.site.log or srv.site.debug:
                    traceback.print_exc()
        async def read_frame():
            b = await asyncio.wait_for(reader.readexactly(2), 100)
            fin, op, n = b[0] & 0x80, b[0] & 0x0f, b[1] & 0x7f
            if n == 126:
                n = struct.unpack(">H", await reader.readexactly(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", await reader.readexactly(8))[0]
            if n > self.max_size or not b[1] & 0x80:            # clients must mask
                return None, 1009 if n > self.max_size else 1002, None
            mask = await reader.readexactly(4)
            return fin, op, _unmask(await reader.readexactly(n), mask)
        try:
            await call(self.on_open, ws)
            msg, kind = bytearray(), 0
            while not ws.closed:
                rd = asyncio.ensure_future(read_frame())
                await asyncio.wait({rd, send_task}, return_when=asyncio.FIRST_COMPLETED)
                if not rd.done():                               # we closed (or were dropped): stop reading
                    rd.cancel()
                    break
                try:
                    fin, op, data = rd.result()
                except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError):
                    code = 1006
                    break
                if fin is None:
                    code = op
                    break
                if op == 8:
                    ws._enqueue(_ws_frame(8, data[:2]))
                    break
                if op == 9:
                    ws._enqueue(_ws_frame(10, data))
                elif op == 10:
                    pass
                elif op in (0, 1, 2):
                    if op:
                        msg, kind = bytearray(), op
                    msg += data
                    if len(msg) > self.max_size:
                        code = 1009
                        break
                    if fin:
                        payload = bytes(msg)
                        msg = bytearray()
                        if kind == 1:
                            try:
                                payload = payload.decode("utf-8")
                            except UnicodeDecodeError:
                                code = 1007
                                break
                        await call(self.on_message, ws, payload)
                else:
                    code = 1002
                    break
        finally:
            if code != 1000 and code != 1006 and not ws.closed:
                ws._enqueue(_ws_frame(8, struct.pack(">H", code)))
            ws._enqueue(None)
            ws.closed = True
            for ch in list(ws._subs):
                ws.unsubscribe(ch)
            ping_task.cancel()
            try:
                await asyncio.wait_for(send_task, 5)
            except (asyncio.TimeoutError, ConnectionError, asyncio.CancelledError):
                send_task.cancel()
            await call(self.on_close, ws)
        return False


class _TooLarge(Exception):
    pass


class Server:
    def __init__(self, site, threads, idle=30, max_streams=2000):
        self.site, self.idle = site, idle
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=threads, thread_name_prefix="nyx") if threads else None
        self.stream_pool = concurrent.futures.ThreadPoolExecutor(max_workers=max_streams, thread_name_prefix="nyx-stream")

    async def _read_body(self, reader, headers):
        """-> (bytes, None) or (b"", path of a temp file).  Multipart uploads above 1 MB go to disk, in constant memory."""
        site = self.site
        multi = headers.get("content-type", "").lower().startswith("multipart/form-data")
        limit = site.max_upload if multi else site.max_body
        buf, f, size = bytearray(), None, 0

        def add(chunk):
            nonlocal f, size
            size += len(chunk)
            if size > limit:
                raise _TooLarge
            if f is None and multi and size > _SPOOL:
                f = tempfile.NamedTemporaryFile(delete=False, prefix="nyx-body-")
                f.write(buf)
                buf.clear()
            if f is not None:
                f.write(chunk)
            else:
                buf.extend(chunk)
        try:
            if "chunked" in headers.get("transfer-encoding", "").lower():
                while True:
                    n = int((await asyncio.wait_for(reader.readline(), self.idle)).split(b";")[0].strip() or b"0", 16)
                    if n == 0:
                        while (await asyncio.wait_for(reader.readline(), self.idle)).strip():
                            pass
                        break
                    left = n
                    while left:
                        chunk = await asyncio.wait_for(reader.read(min(262144, left)), self.idle)
                        if not chunk:
                            raise asyncio.IncompleteReadError(b"", left)
                        add(chunk)
                        left -= len(chunk)
                    await reader.readexactly(2)
            else:
                n = int(headers.get("content-length") or 0)
                if n > limit:
                    raise _TooLarge
                while n > 0:
                    chunk = await asyncio.wait_for(reader.read(min(262144, n)), self.idle)
                    if not chunk:
                        raise asyncio.IncompleteReadError(b"", n)
                    add(chunk)
                    n -= len(chunk)
        except BaseException:
            if f is not None:
                f.close()
                try:
                    os.unlink(f.name)
                except OSError:
                    pass
            raise
        if f is not None:
            f.close()
            return b"", f.name
        return bytes(buf), None

    async def connection(self, reader, writer):
        loop, site = asyncio.get_running_loop(), self.site
        peer = writer.get_extra_info("peername")
        ip = peer[0] if peer else ""
        https = writer.get_extra_info("sslcontext") is not None
        req = None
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
                if site.trust_proxy:
                    ip = headers.get("x-forwarded-for", ip).split(",")[0].strip()
                    https = https or headers.get("x-forwarded-proto") == "https"
                if site.flood(ip):
                    writer.write(_response(429, {"retry-after": "30"}, b"Too many requests", False, False))
                    break
                bodyfile = None
                try:
                    if headers.get("expect", "").lower() == "100-continue":
                        writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
                    body, bodyfile = await self._read_body(reader, headers)
                except _TooLarge:
                    writer.write(_response(413, {}, b"Payload Too Large", False, False))
                    break
                except (ValueError, asyncio.IncompleteReadError, asyncio.TimeoutError):
                    writer.write(_response(400, {}, b"Bad Request", False, False))
                    break
                req = Request(method, target, headers, body, ip, https, bodyfile)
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
                if isinstance(out, _Body):
                    keep = await out.write(self, reader, writer, req, status, hdrs, method == "HEAD", keep)
                else:
                    writer.write(_response(status, hdrs, out, method == "HEAD", keep))
                await writer.drain()
                req.cleanup()
                req = None
                if not keep:
                    break
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            if req is not None:
                req.cleanup()
            try:
                writer.close()
            except Exception:
                pass


async def _serve(site, sock, threads, ssl_ctx, bus=False, jobs=True):
    server = Server(site, threads)
    srv = await asyncio.start_server(server.connection, sock=sock, ssl=ssl_ctx, limit=65536, backlog=2048)
    stop, stop_jobs = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError, ValueError):
            pass
    bus_task = None
    if bus:
        site.hub.start_bus()
        bus_task = asyncio.ensure_future(site.hub.bus_loop(server))
    if jobs and os.path.isdir(os.path.join(site.root, "_jobs")):
        site.tables()
        site.jobs.start(stop_jobs)
    try:
        await stop.wait()
    finally:
        stop_jobs.set()
        if bus_task:
            bus_task.cancel()
        srv.close()
        if server.pool:
            server.pool.shutdown(wait=False, cancel_futures=True)
        server.stream_pool.shutdown(wait=False, cancel_futures=True)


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
    ap.add_argument("--workers", type=lambda v: (os.cpu_count() or 1) if v == "auto" else int(v), default=1,
                    help="processes (Linux/macOS), or 'auto' = one per core")
    ap.add_argument("--db", help="database: a sqlite file (default nyx.db) or postgres://user:pass@host/name  (or env NYX_DB)")
    ap.add_argument("--bus", action=argparse.BooleanOptionalAction, default=None,
                    help="share publish() between workers/servers through the database (default: on with --workers > 1)")
    ap.add_argument("--cert", help="TLS certificate file (with --key: serve HTTPS)")
    ap.add_argument("--key", help="TLS private key file")
    ap.add_argument("--debug", action=argparse.BooleanOptionalAction, default=None,
                    help="show errors in the browser (default: only when listening on localhost)")
    ap.add_argument("--log", action="store_true", help="print one line per request")
    ap.add_argument("--trust-proxy", action="store_true", help="believe X-Forwarded-For/-Proto (behind nginx/Caddy)")
    ap.add_argument("--allow-cross-origin", action="store_true", help="do not block POSTs that come from other sites")
    ap.add_argument("--max-body", type=int, default=10, help="largest request body in MB (forms, JSON)")
    ap.add_argument("--max-upload", type=int, default=1024, help="largest multipart upload in MB (kept on disk, not in memory)")
    ap.add_argument("--no-gzip", action="store_true", help="don't compress text responses")
    ap.add_argument("--flood", type=int, default=0, metavar="N", help="answer 429 above N requests per minute from one address (per worker)")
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
                cross_origin=a.allow_cross_origin, max_upload=a.max_upload * 1024 * 1024, gzip=not a.no_gzip, db=a.db)
    site.flood_limit = a.flood
    try:                                                # many connections need many file descriptors
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        resource.setrlimit(resource.RLIMIT_NOFILE, (min(hard, 65536) if hard != resource.RLIM_INFINITY else 65536, hard))
    except (ImportError, ValueError, OSError):
        pass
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
        bus = a.bus if a.bus is not None else a.workers > 1
        asyncio.run(_serve(site, sock, a.threads, ctx, bus=bus))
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
