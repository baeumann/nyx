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
import argparse, asyncio, ast, atexit, builtins, contextlib, base64, collections, concurrent.futures, zlib, gzip, hashlib, hmac, http, io, json, mimetypes, os, re, secrets
import bisect, shutil, signal, socket, sqlite3, ssl, struct, sys, tempfile, textwrap, threading, time, traceback
from email.utils import formatdate
from html import escape as _escape, unescape as _unescape
from urllib.parse import parse_qs, quote, unquote, urlsplit

__version__ = "3.3.0"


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


def generate_template(src, path="<template>", offset=0, logic=None, logic_line=1):
    """-> (Python source, line map).  The part between the --- lines is copied as it is, the rest becomes _w('text')
    and _w(_e(value)) calls; {% if %} {% for %} ... {% end %} become Python blocks.
    offset: add this to every line number (the text sits further down in a bigger file).  logic: Python code that runs
    first (instead of a --- section), its first line is line `logic_line` of the file."""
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
        return src.count("\n", 0, pos) + 1 + offset

    pos = 0
    front = _FRONT.match(src)
    if front:                                           # Python section: its lines keep their numbers
        out = [""] + front.group(1).split("\n")
        lmap = list(range(1, len(out) + 1))
        pos = front.end()
    elif logic is not None:
        if isinstance(logic, str):
            logic = [(t, logic_line + i) for i, t in enumerate(logic.split("\n"))]
        out, lmap = [t for t, _ in logic], [n for _, n in logic]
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
        fail("missing {% end %}: a block is still open at the end of the file", src.count("\n") + 1 + offset)
    if not out:
        out, lmap = ["pass"], [1]
    return "\n".join(out) + "\n", lmap


def compile_template(src, path="<template>", offset=0, logic=None, logic_line=1):
    """-> (code object, line map): generate_template() and compile the result."""
    python, lmap = generate_template(src, path, offset, logic, logic_line)
    return _compile_generated(python, lmap, path), lmap


def _compile_generated(python, lmap, path):
    try:
        return compile(python, path, "exec")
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
                 "host", "query", "cookies", "_q", "_f", "_files", "_parsed", "_json", "_temps", "route")

    def __init__(self, method, target, headers, body, ip, https, bodyfile=None):
        self.method, self.target, self.headers, self.body, self.ip, self.https = method, target, headers, body, ip, https
        self.bodyfile, self._temps = bodyfile, [bodyfile] if bodyfile else []
        path, _, self.query_string = target.partition("?")
        self.path, self.params, self._json, self.route = unquote(path), {}, None, None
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


class Row(dict):
    """A database row: row["title"] or, more readable, row.title"""
    __slots__ = ()

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None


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
        self.queries, self.query_seconds, self.slow_queries, self.errors = 0, 0.0, 0, 0     # for the runtime metrics
        self.fallback_reason = None                     # set when PostgreSQL was wanted but SQLite is used
        self.declared = {}                              # tables declared in the app file: name -> {column: type}
        self._tables = {}

    @property
    def description(self):
        """Where the data lives, without any password."""
        if self.kind == "pg":
            u = urlsplit(self.url)
            return "PostgreSQL %s%s%s" % (u.hostname or "localhost", ":%d" % u.port if u.port else "", u.path)
        return "SQLite file " + self.path

    @contextlib.contextmanager
    def schema_lock(self):
        """One process at a time creates tables (PostgreSQL cannot create the same table twice at the same moment)."""
        if self.kind != "pg":
            yield
            return
        self.value("SELECT pg_advisory_lock(7357001)")          # session lock: kept by this thread's connection
        try:
            yield
        finally:
            self.value("SELECT pg_advisory_unlock(7357001)")

    def close_connection(self):
        """Close this thread's connection (before a fork, so children never share a socket)."""
        c = getattr(self._local, "c", None)
        self._local.c = None
        if c is not None:
            try:
                c.close()
            except Exception:
                pass

    def table(self, name):
        """database.table("notes") or database["notes"] -> a Table with find / get / add / update / remove / count."""
        t = self._tables.get(name)
        if t is None:
            t = self._tables[name] = Table(self, name)
        return t

    __getitem__ = table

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
            return psycopg.connect(self.url, autocommit=True, row_factory=dict_row, connect_timeout=8)
        except ImportError:
            pass
        try:
            import psycopg2, psycopg2.extras
            self._mod = psycopg2
            c = psycopg2.connect(self.url, cursor_factory=psycopg2.extras.RealDictCursor, connect_timeout=8)
            c.autocommit = True
            return c
        except ImportError:
            raise RuntimeError('PostgreSQL needs a driver:  pip install "psycopg[binary]"  (nython can install it on demand)') from None

    def _exec(self, sql, args):
        """-> a cursor with the results.  Counts queries and their time for the runtime metrics."""
        t0 = time.perf_counter()
        try:
            return self._exec_now(sql, args)
        except Exception:
            self.errors += 1
            raise
        finally:
            took = time.perf_counter() - t0
            self.queries += 1
            self.query_seconds += took
            if took > 0.25:
                self.slow_queries += 1

    def _exec_now(self, sql, args):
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
        return [Row(r) for r in self._exec(sql, args).fetchall()]

    def one(self, sql, *args):
        r = self._exec(sql, args).fetchone()
        return Row(r) if r else None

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


_COLUMN_TYPES = {                                   # the words used in the app file -> SQL that works on both databases
    "text": "TEXT", "short_text": "VARCHAR(%(length)s)", "whole_number": "INTEGER", "big_number": "BIGINT",
    "decimal": "DOUBLE PRECISION", "yes_no": "BOOLEAN", "timestamp": "DOUBLE PRECISION"}   # timestamp = seconds since 1970
_NAME = re.compile(r"[A-Za-z_]\w*$")


def _sql_default(kind, text):
    if kind == "yes_no":
        if text.lower() not in ("yes", "no", "true", "false"):
            raise ValueError('default for a yes_no column is "yes" or "no", not %r' % text)
        return "TRUE" if text.lower() in ("yes", "true") else "FALSE"
    if kind in ("whole_number", "big_number", "decimal", "timestamp"):
        float(text)
        return text
    return "'%s'" % text.replace("'", "''")


def _declare(db, tables, say=None):
    """Create the declared tables and add columns that are new.  Never deletes or changes anything that exists."""
    for t in tables:
        name = t["name"]
        lines, known = ["id %s" % db.pk], {"id": "id"}
        for c in t["columns"]:
            lines.append(_column_sql(db, name, c, new_table=True))
            known[c["name"]] = c["type"]
        db.script("CREATE TABLE IF NOT EXISTS %s (\n    %s\n)" % (name, ",\n    ".join(lines)))
        if db.kind == "sqlite":
            have = {r["name"] for r in db.query("PRAGMA table_info(%s)" % name)}
        else:
            have = {r["column_name"] for r in db.query(
                "SELECT column_name FROM information_schema.columns WHERE table_name = ? AND table_schema = current_schema()", name)}
        for c in t["columns"]:
            if c["name"] not in have:
                db.script("ALTER TABLE %s ADD COLUMN %s" % (name, _column_sql(db, name, c, new_table=False)))
                if say:
                    say("nyx: added the new column %s.%s to the existing table" % (name, c["name"]))
        for ix in t["indexes"]:
            cols = [x.strip() for x in ix["columns"].split(",") if x.strip()]
            bad = [x for x in cols if x not in known]
            if not cols or bad:
                raise ValueError("table %s: the index uses unknown columns %s" % (name, ", ".join(bad) or "(none)"))
            db.script("CREATE %sINDEX IF NOT EXISTS %s_%s ON %s (%s)" % (
                "UNIQUE " if ix.get("unique") == "yes" else "", name, "_".join(cols), name, ", ".join(cols)))
        db.declared[name] = known


def _column_sql(db, table, c, new_table):
    if not _NAME.match(c["name"]) or c["name"] == "id":
        raise ValueError('table %s: bad column name %r (letters, digits, _ ; "id" is added for you)' % (table, c["name"]))
    if c["type"] not in _COLUMN_TYPES:
        raise ValueError("table %s, column %s: type %r is not one of: %s" % (table, c["name"], c["type"], ", ".join(_COLUMN_TYPES)))
    sql = "%s %s" % (c["name"], _COLUMN_TYPES[c["type"]] % {"length": c.get("length") or "255"})
    if c.get("default") is not None:
        sql += " DEFAULT " + _sql_default(c["type"], c["default"])
    if c.get("required") == "yes" and (new_table or c.get("default") is not None):   # a new column can't be NOT NULL without a default
        sql += " NOT NULL"
    if c.get("unique") == "yes" and new_table:
        sql += " UNIQUE"
    return sql


_ORDER = re.compile(r"[A-Za-z_]\w*(?:\s+(?:asc|desc))?(?:\s*,\s*[A-Za-z_]\w*(?:\s+(?:asc|desc))?)*$", re.I)


class Table:
    """One table, without writing SQL:
        notes = database["notes"]                       (or database.table("notes"))
        notes.add(text="Hello")                          -> the new id
        notes.find(author="ann", order_by="id DESC", limit=20)   -> list of rows
        notes.find_one(author="ann")   notes.get(7)   notes.count(author="ann")   notes.exists(author="ann")
        notes.update(7, text="Changed")   notes.remove(7)
    Column names are checked, values are always passed safely."""
    def __init__(self, db, name):
        if not _NAME.match(name):
            raise ValueError("bad table name %r" % name)
        self.db, self.name = db, name

    def _columns(self, names):
        known = self.db.declared.get(self.name)
        for n in names:
            if not _NAME.match(n):
                raise ValueError("bad column name %r" % n)
            if known is not None and n not in known:
                raise ValueError("table %s has no column %r (it has: %s)" % (self.name, n, ", ".join(known)))

    def _where(self, where):
        self._columns(where)
        parts, args = [], []
        for k, v in where.items():
            if v is None:
                parts.append("%s IS NULL" % k)
            else:
                parts.append("%s = ?" % k)
                args.append(v)
        return (" WHERE " + " AND ".join(parts)) if parts else "", args

    def find(self, order_by=None, limit=None, offset=None, **where):
        sql, args = self._where(where)
        if order_by:
            if not _ORDER.match(order_by):
                raise ValueError('order_by looks like "created DESC" or "name, id DESC"')
            self._columns([part.split()[0] for part in order_by.split(",")])
            sql += " ORDER BY " + order_by
        if limit is not None:
            sql += " LIMIT %d" % int(limit)
        if offset:
            sql += " OFFSET %d" % int(offset)
        return self.db.query("SELECT * FROM %s%s" % (self.name, sql), *args)

    def find_one(self, order_by=None, **where):
        rows = self.find(order_by=order_by, limit=1, **where)
        return rows[0] if rows else None

    def get(self, id):
        return self.find_one(id=id)

    def count(self, **where):
        sql, args = self._where(where)
        return self.db.value("SELECT COUNT(*) FROM %s%s" % (self.name, sql), *args)

    def exists(self, **where):
        return self.find_one(**where) is not None

    def add(self, **columns):
        self._columns(columns)
        return self.db.insert(self.name, **columns)

    def update(self, id, **columns):
        self._columns(columns)
        if not columns:
            raise ValueError("update() needs at least one column to change")
        return self.db.run("UPDATE %s SET %s WHERE id = ?" % (self.name, ", ".join("%s = ?" % k for k in columns)), *columns.values(), id) > 0

    def remove(self, id):
        return self.db.run("DELETE FROM %s WHERE id = ?" % self.name, id) > 0


def open_database(url=None, sqlite_file="app.db", require_postgres=False, say=None):
    """Use PostgreSQL when it is wanted and reachable, otherwise a SQLite file.  `url` may also be a SQLite file name."""
    say = say or (lambda text: print(text, file=sys.stderr, flush=True))
    reason = None
    if url and url.startswith(("postgres://", "postgresql://")):
        pg = DB(url)
        try:
            pg.value("SELECT 1")
            pg.close_connection()                       # no connection may cross a fork
            return pg
        except Exception as ex:
            if require_postgres:
                raise
            reason = "%s: %s" % (pg.description, str(ex).strip().splitlines()[0] if str(ex).strip() else type(ex).__name__)
            say("nyx: PostgreSQL is not available (%s)\nnyx: using the SQLite file %s instead" % (reason, sqlite_file))
    elif url:
        return DB(url)
    db = DB(sqlite_file)
    db.fallback_reason = reason
    return db


# the same methods with longer names, for people who like to read code aloud
DB.find_all, DB.find_one, DB.find_value = DB.query, DB.one, DB.value
DB.insert_row, DB.change_rows, DB.run_script, DB.in_transaction = DB.insert, DB.run, DB.script, DB.transaction


class Cache:
    """cache.get(key), cache.set(key, value, ttl=60), cache.delete(key), cache.remember(key, ttl, fn).
    Values are JSON.  Lives in the database, so all workers (and servers, with PostgreSQL) share it."""
    def __init__(self, site):
        self.site = site

    def get(self, key, default=None):
        self.site.tables()
        row = self.site.db.one("SELECT v FROM nyx_cache WHERE k = ? AND exp > ?", key[:190], time.time())
        if row:
            self.site.metrics.cache_hits += 1
        else:
            self.site.metrics.cache_misses += 1
        return json.loads(row["v"], object_hook=Row) if row else default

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
        if hit is _MISSING:
            hit = json.loads(json.dumps(self.set(key, fn(), ttl), default=str), object_hook=Row)   # same shape as a cache hit
        return hit


_MISSING = object()


# ── runtime metrics ─────────────────────────────────────────────────────────────────────────────────────────────
class Metrics:
    """Counters about this process: requests, errors, latency, database, event loop, memory...

    It costs almost nothing per request: record() runs on the event loop (so no locks are needed) and only adds to a
    few numbers: about 2 microseconds.  Everything that takes real work (memory, CPU, percentiles) is worked out only
    when somebody asks.  In the web app:   runtime_metrics.current()   .history(60)   .routes()   .health()   .cluster()"""
    LATENCY_BUCKETS_MS = (1, 2, 5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000)
    SECONDS_KEPT = 300

    def __init__(self, site):
        self.site = site
        self.started, self.pid, self.host = time.time(), os.getpid(), socket.gethostname()
        n = len(self.LATENCY_BUCKETS_MS) + 1
        self.requests = 0
        self.by_status = [0] * 6                            # index = first digit of the status code
        self.by_method = {}
        self.in_flight = self.connections = self.connections_total = 0
        self.streams = {"sse": 0, "websocket": 0, "file": 0, "stream": 0}
        self.bytes_in = self.bytes_out = 0
        self.latency_total = self.latency_max = 0.0
        self.histogram = [0] * n                            # since start
        self.window, self.window_old, self.window_started = [0] * n, [0] * n, time.time()   # the last 30-60 seconds
        self.routes = {}                                    # route -> [requests, seconds, errors, slowest seconds]
        self.second = int(time.time())
        size = self.SECONDS_KEPT
        self.ring_requests, self.ring_errors, self.ring_milliseconds = [0] * size, [0] * size, [0.0] * size
        self.lag_samples = collections.deque(maxlen=60)     # event loop delay in ms, one per second
        self.cpu_samples = collections.deque(maxlen=30)     # (wall time, cpu time)
        self.cache_hits = self.cache_misses = 0
        self._published = 0.0

    # -- the hot path -------------------------------------------------------------------------------------------
    def record(self, method, status, seconds, route, bytes_in, bytes_out):
        self.requests += 1
        self.by_status[status // 100 if 100 <= status < 600 else 0] += 1
        self.by_method[method] = self.by_method.get(method, 0) + 1
        self.bytes_in += bytes_in
        self.bytes_out += bytes_out
        self.latency_total += seconds
        if seconds > self.latency_max:
            self.latency_max = seconds
        ms = seconds * 1000.0
        bucket = bisect.bisect_left(self.LATENCY_BUCKETS_MS, ms)
        self.histogram[bucket] += 1
        now = time.time()
        if now - self.window_started >= 30:
            self.window_old, self.window, self.window_started = self.window, [0] * len(self.window), now
        self.window[bucket] += 1
        second = int(now)
        if second != self.second:
            self._next_second(second)
        i = second % self.SECONDS_KEPT
        self.ring_requests[i] += 1
        self.ring_milliseconds[i] += ms
        if status >= 500:
            self.ring_errors[i] += 1
        r = self.routes.get(route)
        if r is None:
            r = self.routes.get("(other)") if len(self.routes) >= 300 else self.routes.setdefault(route or "(none)", [0, 0.0, 0, 0.0])
            if r is None:
                r = self.routes["(other)"] = [0, 0.0, 0, 0.0]
        r[0] += 1
        r[1] += seconds
        if status >= 500:
            r[2] += 1
        if seconds > r[3]:
            r[3] = seconds

    def _next_second(self, second):
        gap = min(second - self.second, self.SECONDS_KEPT)          # seconds without any request are zeros
        for s in range(second - gap + 1, second + 1):
            i = s % self.SECONDS_KEPT
            self.ring_requests[i] = self.ring_errors[i] = 0
            self.ring_milliseconds[i] = 0.0
        self.second = second

    # -- the loop task: event loop delay and CPU, once per second ---------------------------------------------------
    async def watch(self, interval=1.0):
        loop = asyncio.get_running_loop()
        while True:
            due = loop.time() + interval
            await asyncio.sleep(interval)
            self.lag_samples.append(max(0.0, (loop.time() - due) * 1000.0))
            self.cpu_samples.append((time.time(), time.process_time()))

    # -- asked for: the numbers -----------------------------------------------------------------------------------
    def _percentile(self, histogram, share):
        total = sum(histogram)
        if not total:
            return 0.0
        need, seen = total * share, 0
        for i, count in enumerate(histogram):
            seen += count
            if seen >= need:
                top = self.LATENCY_BUCKETS_MS[i] if i < len(self.LATENCY_BUCKETS_MS) else self.LATENCY_BUCKETS_MS[-1] * 2
                return float(top)                                   # the upper edge of the bucket: "at most this many ms"
        return float(self.LATENCY_BUCKETS_MS[-1])

    def _last_seconds(self, seconds):
        """Per-second requests, errors, average ms for the last full `seconds` seconds, oldest first."""
        now = int(time.time())
        if now != self.second:
            self._next_second(now)
        seconds = max(1, min(seconds, self.SECONDS_KEPT - 1))
        out_req, out_err, out_ms = [], [], []
        for s in range(now - seconds, now):                         # the running second is left out
            i = s % self.SECONDS_KEPT
            out_req.append(self.ring_requests[i])
            out_err.append(self.ring_errors[i])
            out_ms.append(round(self.ring_milliseconds[i] / self.ring_requests[i], 2) if self.ring_requests[i] else 0.0)
        return out_req, out_err, out_ms

    def history(self, seconds=60):
        """-> {"requests": [...], "errors": [...], "average_ms": [...]}  one entry per second, oldest first."""
        req, err, ms = self._last_seconds(seconds)
        return {"seconds": len(req), "requests": req, "errors": err, "average_ms": ms}

    def requests_per_second(self, window=10):
        req, _, _ = self._last_seconds(max(1, min(window, int(time.time() - self.started))))
        return round(sum(req) / len(req), 2)

    def routes_table(self, top=20):
        rows = [{"route": k, "requests": v[0], "average_ms": round(v[1] / v[0] * 1000, 2) if v[0] else 0.0,
                 "slowest_ms": round(v[3] * 1000, 2), "errors": v[2]} for k, v in self.routes.items()]
        return sorted(rows, key=lambda r: -r["requests"])[:top]

    def system(self):
        """Memory, CPU, descriptors, load, disk: what the operating system says about this process."""
        info = {"pid": self.pid, "host": self.host, "python": sys.version.split()[0], "threads": threading.active_count(),
                "cpu_seconds": round(time.process_time(), 2), "memory_bytes": _memory_bytes()}
        if len(self.cpu_samples) >= 2:
            (w0, c0), (w1, c1) = self.cpu_samples[0], self.cpu_samples[-1]
            info["cpu_percent"] = round(100.0 * (c1 - c0) / (w1 - w0), 1) if w1 > w0 else 0.0
        else:
            info["cpu_percent"] = None
        try:
            info["open_files"] = len(os.listdir("/proc/self/fd"))
        except OSError:
            info["open_files"] = None
        try:
            info["load_average"] = [round(x, 2) for x in os.getloadavg()]
        except (AttributeError, OSError):
            info["load_average"] = None
        try:
            disk = shutil.disk_usage(os.getcwd())
            info["disk_free_bytes"], info["disk_free_percent"] = disk.free, round(100.0 * disk.free / disk.total, 1)
        except OSError:
            info["disk_free_bytes"] = info["disk_free_percent"] = None
        return info

    def current(self):
        """Everything, as plain numbers (a dict you can send as JSON)."""
        site, db = self.site, self.site.db
        up = time.time() - self.started
        n = max(1, self.requests)
        recent = [a + b for a, b in zip(self.window, self.window_old)]
        req60, err60, _ = self._last_seconds(60)
        pool = getattr(getattr(site, "server", None), "pool", None)
        lags = list(self.lag_samples)
        ping = None
        try:
            t0 = time.perf_counter()
            db.value("SELECT 1")
            ping = round((time.perf_counter() - t0) * 1000, 2)
            ping_ok = True
        except Exception:
            ping_ok = False
        jobs = {"pending": None, "failed": None}
        try:
            if site.has_jobs():
                site.tables()
                jobs = {"pending": db.value("SELECT COUNT(*) FROM nyx_jobs WHERE status IN ('new', 'running')"),
                        "failed": db.value("SELECT COUNT(*) FROM nyx_jobs WHERE status = 'failed'")}
        except Exception:
            pass
        lookups = self.cache_hits + self.cache_misses
        data = {
            "time": time.time(), "uptime_seconds": round(up, 1),
            "http": {
                "requests_total": self.requests, "requests_per_second": self.requests_per_second(10),
                "requests_per_second_average": round(self.requests / up, 2) if up > 0 else 0.0,
                "in_flight": self.in_flight, "connections": self.connections, "connections_total": self.connections_total,
                "status": {"1xx": self.by_status[1], "2xx": self.by_status[2], "3xx": self.by_status[3],
                           "4xx": self.by_status[4], "5xx": self.by_status[5]},
                "errors_last_minute": sum(err60), "requests_last_minute": sum(req60),
                "methods": dict(self.by_method),
                "latency_ms": {"average": round(self.latency_total / n * 1000, 2) if self.requests else 0.0,
                               "p50": self._percentile(recent, 0.50), "p95": self._percentile(recent, 0.95),
                               "p99": self._percentile(recent, 0.99), "slowest": round(self.latency_max * 1000, 2)},
                "request_body_bytes": self.bytes_in, "response_body_bytes": self.bytes_out},
            "streams": dict(self.streams),
            "event_loop": {"delay_ms": round(lags[-1], 2) if lags else 0.0, "slowest_delay_ms_last_minute": round(max(lags), 2) if lags else 0.0},
            "threads": {"page_threads": getattr(pool, "_max_workers", 0),
                        "waiting_requests": pool._work_queue.qsize() if pool is not None else 0},
            "database": {"kind": "postgresql" if db.kind == "pg" else "sqlite", "where": db.description,
                         "fallback_reason": db.fallback_reason, "reachable": ping_ok, "ping_ms": ping,
                         "queries_total": db.queries, "average_query_ms": round(db.query_seconds / db.queries * 1000, 3) if db.queries else 0.0,
                         "slow_queries": db.slow_queries, "query_errors": db.errors},
            "cache": {"hits": self.cache_hits, "misses": self.cache_misses,
                      "hit_rate": round(self.cache_hits / lookups, 3) if lookups else None},
            "jobs": jobs,
            "system": self.system(),
            "routes": self.routes_table(),
        }
        data["health"] = self._health(data)
        return data

    def _health(self, d):
        reasons, failing = [], False
        db = d["database"]
        if not db["reachable"]:
            reasons.append("the database does not answer")
            failing = True
        if db["fallback_reason"]:
            reasons.append("PostgreSQL was wanted but is not available: running on SQLite (%s)" % db["fallback_reason"])
        if db["ping_ms"] and db["ping_ms"] > 250:
            reasons.append("the database is slow (%.0f ms for SELECT 1)" % db["ping_ms"])
        if d["event_loop"]["slowest_delay_ms_last_minute"] > 250:
            reasons.append("the event loop was blocked for %.0f ms (a page does slow work on the loop: use more --threads)" % d["event_loop"]["slowest_delay_ms_last_minute"])
        http = d["http"]
        if http["requests_last_minute"] >= 20 and http["errors_last_minute"] / http["requests_last_minute"] > 0.05:
            reasons.append("more than 5%% of the requests in the last minute failed with 5xx (%d of %d)" % (http["errors_last_minute"], http["requests_last_minute"]))
        pages = d["threads"]
        if pages["page_threads"] and pages["waiting_requests"] > 2 * pages["page_threads"]:
            reasons.append("%d requests are waiting for a free page thread" % pages["waiting_requests"])
        if http["latency_ms"]["p95"] > 2500:
            reasons.append("slow pages: p95 latency is above 2.5 seconds")
        free = d["system"]["disk_free_percent"]
        if free is not None and free < 5:
            reasons.append("the disk is almost full (%.1f%% free)" % free)
        if d["jobs"]["failed"]:
            reasons.append("%d background jobs failed for good" % d["jobs"]["failed"])
        return {"status": "failing" if failing else "degraded" if reasons else "ok", "reasons": reasons}

    # -- several workers / servers ---------------------------------------------------------------------------------
    def publish(self):
        """Store this process's numbers in the database (every few seconds, only when workers share a bus)."""
        db = self.site.db
        data = self.current()
        data["_histogram"] = [a + b for a, b in zip(self.window, self.window_old)]
        key = "%s:%d" % (self.host, self.pid)
        db.run("DELETE FROM nyx_metrics WHERE ts < ?", time.time() - 60)
        text = json.dumps(data, default=str)
        if not db.run("UPDATE nyx_metrics SET ts = ?, data = ? WHERE id = ?", time.time(), text, key):
            try:
                db.run("INSERT INTO nyx_metrics (id, ts, data) VALUES (?, ?, ?)", key, time.time(), text)
            except Exception:
                db.run("UPDATE nyx_metrics SET ts = ?, data = ? WHERE id = ?", time.time(), text, key)

    def cluster(self):
        """All live workers (and servers, with PostgreSQL) added together.  Without a bus: just this process."""
        me = self.current()
        rows = []
        try:
            rows = [json.loads(r["data"]) for r in self.site.db.query("SELECT data FROM nyx_metrics WHERE ts > ? ORDER BY id", time.time() - 20)]
        except Exception:
            pass
        mine = "%s:%d" % (self.host, self.pid)
        rows = [r for r in rows if "%s:%d" % (r["system"]["host"], r["system"]["pid"]) != mine] + [me]
        merged = [0] * (len(self.LATENCY_BUCKETS_MS) + 1)
        for r in rows:
            for i, v in enumerate(r.get("_histogram") or ([a + b for a, b in zip(self.window, self.window_old)] if r is me else [])):
                merged[i] += v
        add = lambda path: sum(_dig(r, path) or 0 for r in rows)
        status = {k: sum(r["http"]["status"][k] for r in rows) for k in ("1xx", "2xx", "3xx", "4xx", "5xx")}
        health = ["ok", "degraded", "failing"]
        worst = max(health.index(r["health"]["status"]) for r in rows)
        return {"processes": len(rows),
                "requests_total": add("http.requests_total"), "requests_per_second": round(add("http.requests_per_second"), 2),
                "in_flight": add("http.in_flight"), "connections": add("http.connections"), "status": status,
                "streams": {k: sum(r["streams"][k] for r in rows) for k in self.streams},
                "latency_ms": {"p50": self._percentile(merged, 0.5), "p95": self._percentile(merged, 0.95), "p99": self._percentile(merged, 0.99)},
                "memory_bytes": sum(r["system"]["memory_bytes"] or 0 for r in rows),
                "health": {"status": health[worst], "reasons": [x for r in rows for x in r["health"]["reasons"]]},
                "per_process": [{"host": r["system"]["host"], "pid": r["system"]["pid"], "uptime_seconds": r["uptime_seconds"],
                                 "requests_per_second": r["http"]["requests_per_second"], "memory_bytes": r["system"]["memory_bytes"],
                                 "cpu_percent": r["system"]["cpu_percent"], "health": r["health"]["status"]} for r in rows]}

    def prometheus(self):
        """The numbers in the text format of Prometheus / Grafana Agent / VictoriaMetrics."""
        d = self.current()
        out, seen = [], set()

        def put(name, value, help_text, kind="gauge", labels=""):
            if value is None:
                return
            if name not in seen:
                seen.add(name)
                out.append("# HELP nyx_%s %s\n# TYPE nyx_%s %s" % (name, help_text, name, kind))
            out.append("nyx_%s%s %s" % (name, labels, value))
        h, s, db = d["http"], d["system"], d["database"]
        put("http_requests_total", h["requests_total"], "Requests answered", "counter")
        for k, v in h["status"].items():
            put("http_responses_total", v, "Responses by status class", "counter", '{class="%s"}' % k)
        put("http_requests_per_second", h["requests_per_second"], "Requests per second, last 10 seconds")
        put("http_requests_in_flight", h["in_flight"], "Requests being handled right now")
        put("http_connections", h["connections"], "Open connections")
        for k in ("average", "p50", "p95", "p99", "slowest"):
            put("http_latency_milliseconds", h["latency_ms"][k], "Request latency", "gauge", '{measure="%s"}' % k)
        for k, v in d["streams"].items():
            put("open_streams", v, "Open long-lived responses", "gauge", '{kind="%s"}' % k)
        put("event_loop_delay_milliseconds", d["event_loop"]["delay_ms"], "How late the event loop woke up")
        put("page_threads_waiting", d["threads"]["waiting_requests"], "Requests waiting for a page thread")
        put("database_queries_total", db["queries_total"], "Database queries", "counter")
        put("database_slow_queries_total", db["slow_queries"], "Queries slower than 250 ms", "counter")
        put("database_query_errors_total", db["query_errors"], "Failed queries", "counter")
        put("database_ping_milliseconds", db["ping_ms"], "Time for SELECT 1")
        put("database_reachable", 1 if db["reachable"] else 0, "1 when the database answers")
        put("process_memory_bytes", s["memory_bytes"], "Resident memory")
        put("process_cpu_percent", s["cpu_percent"], "CPU use, last 30 seconds")
        put("process_open_files", s["open_files"], "Open file descriptors")
        put("process_threads", s["threads"], "Threads")
        put("process_uptime_seconds", d["uptime_seconds"], "Seconds since start", "counter")
        put("health", {"ok": 0, "degraded": 1, "failing": 2}[d["health"]["status"]], "0 ok, 1 degraded, 2 failing")
        return "\n".join(x for x in out if x) + "\n"


def _dig(d, path):
    for part in path.split("."):
        d = d[part]
    return d


def _memory_bytes():
    """Resident memory of this process, or None."""
    try:
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, AttributeError, IndexError):
        pass
    try:
        import resource                                     # macOS / BSD: the peak, which is the best the standard library knows
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return peak if sys.platform == "darwin" else peak * 1024
    except (ImportError, OSError):
        pass
    try:                                                    # Windows
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t),
                        ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                        ("PeakPagefileUsage", ctypes.c_size_t)]
        c = Counters()
        c.cb = ctypes.sizeof(c)
        handle = ctypes.windll.kernel32.GetCurrentProcess()
        if ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(c), c.cb):
            return int(c.WorkingSetSize)
    except Exception:
        pass
    return None


class MetricsApi:
    """What a web app sees as `runtime_metrics`: the same numbers, with readable names."""
    def __init__(self, metrics):
        self._m = metrics

    def current(self):
        """Everything in one dictionary: http, streams, event_loop, threads, database, cache, jobs, system, routes, health."""
        return self._m.current()

    def history(self, seconds=60):
        """Requests, errors and average ms for each of the last `seconds` seconds (oldest first)."""
        return self._m.history(seconds)

    def routes(self, top=20):
        """The busiest addresses: requests, average and slowest time, errors."""
        return self._m.routes_table(top)

    def health(self):
        """{"status": "ok" | "degraded" | "failing", "reasons": [...]}"""
        return self._m.current()["health"]

    def cluster(self):
        """Totals over all workers (and servers sharing a PostgreSQL database)."""
        return self._m.cluster()

    def prometheus(self):
        return self._m.prometheus()

    @property
    def requests_per_second(self):
        return self._m.requests_per_second(10)

    @property
    def requests_total(self):
        return self._m.requests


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
        if self.ctx.ns is not None:
            self.ctx.ns["current_user"] = user
            if "user" in self.ctx.ns:
                self.ctx.ns["user"] = user
        return user

    def logout(self):
        self.ctx.session.pop("uid", None)
        self.ctx.session.pop("t", None)
        self.ctx.user = None
        if self.ctx.ns is not None:
            self.ctx.ns["current_user"] = None
            if "user" in self.ctx.ns:
                self.ctx.ns["user"] = None

    def set_password(self, uid, password):
        if not isinstance(password, str) or not 8 <= len(password) <= 1000:
            raise ValueError("Password: at least 8 characters")
        self.site.db.run("UPDATE nyx_users SET pw = ? WHERE id = ?", hash_password(password), uid)

    def set_role(self, uid, role):
        self.site.db.run("UPDATE nyx_users SET role = ? WHERE id = ?", role, uid)
        self.site.users.pop(uid, None)


Auth.log_in, Auth.log_out = Auth.login, Auth.logout


class Jobs:
    """jobs.enqueue("send_mail", to="a@b.c", delay=0)   runs  def run(**payload)  from <site>/_jobs/send_mail.py in a
    background thread of the server (retried with growing delay, 5 tries).  jobs.pending() counts the waiting ones."""
    def __init__(self, site):
        self.site, self.mods, self.thread = site, {}, None

    def enqueue(self, name, delay=0, **payload):
        self.site.tables()
        return self.site.db.insert("nyx_jobs", name=name, payload=json.dumps(payload, default=str), status="new",
                                   run_at=time.time() + delay, tries=0)

    add = enqueue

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
        ns = self.ns = site.ns_type(site.base_ns)
        uid = self.session.get("uid")
        if uid is not None and time.time() - self.session.get("t", 0) < 30 * 86400:
            self.user = site.user_by_id(uid)
        ns.update(request=r, session=self.session, response=self.res, cookies=r.cookies, _w=self.out.append, include=self.include,
                  require_role=self.require_role, layout="_layout.pyp" if site.has_layout() else None)
        # the spelled-out names: the only ones a .nyx app knows
        ns.update(route_parameters=r.params, query_parameters=r.query, form_fields=r.form, uploaded_files=r.files,
                  request_method=r.method, current_user=self.user, accounts=Auth(self), redirect_to=self.redirect,
                  stop_with_error=self.abort, respond_with_text=self.send, respond_with_json=self.send_json,
                  respond_with_file=self.send_file, respond_with_stream=self.stream, server_sent_events=self.sse,
                  open_websocket=self.websocket, set_header=self.header, set_status=self.status, set_cookie=self.cookie,
                  require_login=self.login_required, page_title="")
        if site.short_names:                                    # folder sites keep the short names as well
            ns.update(method=r.method, query=r.query, form=r.form, files=r.files, params=r.params,
                      redirect=self.redirect, abort=self.abort, send=self.send, send_json=self.send_json,
                      send_file=self.send_file, stream=self.stream, sse=self.sse, websocket=self.websocket,
                      header=self.header, status=self.status, cookie=self.cookie, user=self.user, auth=ns["accounts"],
                      login_required=self.login_required)
        return ns

    def include(self, name, **variables):
        """Run another file in this page's scope (variables are shared)."""
        self.ns.update(variables)
        _run(self.site.load(self.site.inside(name)), self.ns)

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


# the abbreviations of the folder sites, and the name a .nyx app uses instead (for the message of a NameError)
SHORT_NAMES = {"db": "database", "cache": "shared_cache", "jobs": "background_jobs", "publish": "publish_message",
               "rate_limit": "limit_requests", "e": "escape_html", "abort": "stop_with_error", "send": "respond_with_text",
               "send_json": "respond_with_json", "send_file": "respond_with_file", "stream": "respond_with_stream",
               "sse": "server_sent_events", "websocket": "open_websocket", "header": "set_header", "status": "set_status",
               "cookie": "set_cookie", "user": "current_user", "auth": "accounts", "login_required": "require_login",
               "redirect": "redirect_to", "method": "request_method", "query": "query_parameters", "form": "form_fields",
               "files": "uploaded_files", "params": "route_parameters", "title": "page_title", "content": "page_content"}


def _database_from_environment():
    """NYX_DATABASE (NYX_DB, the older spelling, still works)."""
    return os.environ.get("NYX_DATABASE") or os.environ.get("NYX_DB")


class Site:
    short_names = True                                  # .nyx apps (AppSite) only know the long, spelled-out names

    def __init__(self, root, debug=False, trust_proxy=False, max_body=10 * 1024 * 1024, log=False, cross_origin=False,
                 max_upload=1024 * 1024 * 1024, gzip=True, database=None):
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
        self.db = database if isinstance(database, DB) else open_database(database or _database_from_environment(), "nyx.db")
        self.filters = FILTERS
        self.hub, self.kv, self.jobs = Hub(self), Cache(self), Jobs(self)
        self.metrics, self.server = Metrics(self), None
        self.metrics_address = self.health_address = self.metrics_token = None
        self.ns_type = dict                             # AppSite switches to Namespace when its code was compiled ahead of time
        self.base_ns = {"_e": e, "_f": FILTERS, "filters": FILTERS, "Raw": Raw, "site": self,
                        "json": json, "time": time, "os": os, "re": re,
                        "database": self.db, "escape_html": e, "shared_cache": self.kv,
                        "background_jobs": self.jobs, "publish_message": self.hub.publish,
                        "limit_requests": self.limit_requests, "runtime_metrics": MetricsApi(self.metrics)}
        if self.short_names:                            # folder sites (.pyp pages) keep their short names
            self.base_ns.update({"e": e, "db": self.db, "title": "", "content": "", "cache": self.kv, "jobs": self.jobs,
                                 "publish": self.hub.publish, "rate_limit": self.rate_limit})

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
                    with db.schema_lock():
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
CREATE TABLE IF NOT EXISTS nyx_metrics (id VARCHAR(190) PRIMARY KEY, ts DOUBLE PRECISION, data TEXT);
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

    def limit_requests(self, key, limit, per_seconds=60):
        """rate_limit() with a longer name: limit_requests("post:" + current_user.username, 10, per_seconds=600)"""
        return self.rate_limit(key, limit, per_seconds)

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

    def has_jobs(self):
        return os.path.isdir(os.path.join(self.root, "_jobs"))

    def special_page(self, name):
        """The file of an error page like _404.pyp, or None."""
        path = os.path.join(self.root, name)
        return path if os.path.isfile(path) else None

    def route_label(self, path):
        """A short name for the page file in the metrics (never contains the visitor's input)."""
        try:
            return "/" + os.path.relpath(path, self.root).replace(os.sep, "/")
        except (ValueError, TypeError):
            return "(page)"

    def page_defaults(self, ns, page):
        """Hook: set variables before a page runs (used by single-file apps)."""

    def startup(self):
        """Hook: runs once in every server process before the first request."""

    def source_for(self, filename):
        """-> (line map, source lines, name to show) for crash pages, or None."""
        hit = self.cache.get(filename)
        if not hit:
            return None
        try:
            with open(filename, encoding="utf-8") as f:
                lines = f.read().replace("\r\n", "\n").split("\n")
        except OSError:
            lines = []
        return hit[2], lines, os.path.relpath(filename, self.root)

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
        req.route = "(static files)"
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
        if req.route is None:
            req.route = getattr(path, "address", None) or self.route_label(path)
        if status:
            ctx.res.status = status
        ns = ctx.namespace()
        self.page_defaults(ns, path)
        ns["error_status"], ns["error_message"] = status, message
        try:
            try:
                _run(self.load(path), ns)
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
            ns["page_content"], ns["layout"] = content, None
            if self.short_names:
                ns["content"] = content
                if ns.get("page_title"):
                    ns["title"] = ns["page_title"]
            _run(self.load(self.inside(layout)), ns)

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
        if req.route is None:
            req.route = "(error %d)" % status
        for name in ("_%d.pyp" % status, "_error.pyp"):
            path = self.special_page(name)
            if path:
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
            hit = self.source_for(fr.filename)
            if hit:
                lmap, src, shown = hit
                n = lmap[fr.lineno - 1] if 0 < fr.lineno <= len(lmap) else fr.lineno
                lines.append('  page "%s", line %d, in %s' % (shown, n, fr.name))
                for i in range(max(0, n - 3), min(len(src), n + 2)):
                    lines.append("    %s %4d | %s" % (">" if i + 1 == n else " ", i + 1, src[i]))
        msg = "%s: %s" % (type(ex).__name__, ex)
        if isinstance(ex, NameError) and not self.short_names:
            hit = re.match(r"name '(\w+)' is not defined", str(ex))
            if hit and hit.group(1) in SHORT_NAMES:
                msg += "  (in a .nyx app it is called %s)" % SHORT_NAMES[hit.group(1)]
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

    def metrics_response(self, req):
        """The built-in /metrics (JSON or Prometheus text) and /health addresses, or None for any other address."""
        path = req.path.rstrip("/") or "/"
        if path == self.metrics_address or path == self.health_address:
            if self.metrics_token:
                given = req.headers.get("authorization", "")[7:] if req.headers.get("authorization", "").lower().startswith("bearer ") else req.query.get("token", "")
                if not hmac.compare_digest(given.encode(), self.metrics_token.encode()):
                    return 401, {"content-type": "text/plain", "www-authenticate": "Bearer"}, b"Metrics need a token"
            req.route = path
            hdrs = {"content-type": "application/json", "cache-control": "no-store"}
            if path == self.health_address:
                health = self.metrics.current()["health"]
                return (503 if health["status"] == "failing" else 200), hdrs, json.dumps(health).encode()
            if req.query.get("format") == "prometheus":
                return 200, {"content-type": "text/plain; version=0.0.4; charset=utf-8", "cache-control": "no-store"}, self.metrics.prometheus().encode()
            what = req.query.get("show")
            api = MetricsApi(self.metrics)
            body = api.cluster() if what == "cluster" else api.history(int(req.query.get("seconds", "60") or 60)) if what == "history" else api.current()
            return 200, hdrs, json.dumps(body, default=str).encode()
        return None

    def handle(self, req):
        """Everything for one request, in a worker thread -> (status, headers, body)."""
        r = self._handle(req)
        return self.compress(req, r) if self.gzip else r

    def _handle(self, req):
        if req.method in ("POST", "PUT", "PATCH", "DELETE") and not self.cross_origin and self.cross_site(req):
            return self.error_page(req, 403, "Cross-site request blocked")
        if self.metrics_address or self.health_address:
            hit = self.metrics_response(req)
            if hit:
                return hit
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


# ── single-file apps: one readable .nyx file with pages, styles, scripts, database schema, jobs ─────────────────
# An app file looks like XML with long names and blank lines between the parts.  Code and HTML are written as they are
# (no escaping needed).  See the README chapter "One file".
_ATTR = r"""\s+[A-Za-z_][\w-]*\s*=\s*(?:"[^"]*"|'[^']*')"""
_OPEN_TAG = re.compile(r"<([a-z_]+)((?:%s)*)\s*(/?)>" % _ATTR)
_ATTR_PAIR = re.compile(r"""([A-Za-z_][\w-]*)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_SKIP = re.compile(r"\s*(?:<!--.*?-->\s*)*", re.S)

#            kind of element, what it may contain
_ELEMENTS = {
    "configuration":     ("container", {"database", "setting"}),
    "setting":           ("empty", set()),
    "database":          ("container", {"table"}),
    "table":             ("container", {"column", "index"}),
    "column":            ("empty", set()),
    "index":             ("empty", set()),
    "database_schema":   ("text", set()),
    "shared_code":       ("text", set()),
    "stylesheet":        ("text", set()),
    "script":            ("text", set()),
    "layout":            ("text", set()),
    "partial":           ("text", set()),
    "asset":             ("text", set()),
    "page":              ("container", {"logic", "content"}),
    "action":            ("container", {"logic"}),
    "error_page":        ("container", {"logic", "content"}),
    "event_stream":      ("empty", set()),
    "live_connection":   ("container", {"logic", "when_opened", "when_message_received", "when_closed"}),
    "background_job":    ("container", {"logic"}),
    "logic":             ("text", set()),
    "content":           ("text", set()),
    "when_opened":       ("text", set()),
    "when_message_received": ("text", set()),
    "when_closed":       ("text", set()),
}
_TOP = {"configuration", "database_schema", "shared_code", "stylesheet", "script", "layout", "partial", "asset", "page", "action",
        "error_page", "event_stream", "live_connection", "background_job"}
_SETTINGS = {"login_page": "address people are sent to when a page needs a login (default /login)",
             "max_upload_megabytes": "largest file upload (default 1024)",
             "max_body_megabytes": "largest form or JSON body (default 10)",
             "metrics_address": "serve the runtime metrics as JSON at this address, for example /metrics (default: off)",
             "health_address": "serve a health check at this address, for example /health (default: off)",
             "metrics_token": "if set, the metrics address needs this token (Authorization: Bearer ... or ?token=...)",
             "tls_certificate_file": "certificate for https (a path next to the app file; the build embeds it)",
             "tls_private_key_file": "private key for https (a path next to the app file; the build embeds it)"}
_DATABASE_ATTRS = {"postgres_url", "sqlite_file", "require_postgres"}
_COLUMN_ATTRS = {"name", "type", "required", "default", "unique", "length"}


class Element:
    def __init__(self, name, attrs, body, line, body_line, children, span=None):
        self.name, self.attrs, self.body, self.line, self.body_line, self.children = name, attrs, body, line, body_line, children
        self.span = span                                    # where the body sits in the file (start, end)

    def child(self, name):
        return next((c for c in self.children if c.name == name), None)


class _Lines:
    """Line numbers for positions in the file."""
    def __init__(self, text):
        self.starts = [i for i, ch in enumerate(text) if ch == "\n"]

    def __call__(self, pos):
        return bisect.bisect_left(self.starts, pos) + 1


def _parse_block(text, line_of, filename, pos, end, allowed, parent):
    items = []
    while True:
        pos = _SKIP.match(text, pos, end).end()
        if pos >= end:
            return items
        m = _OPEN_TAG.match(text, pos, end)
        line = line_of(pos)
        if not m:
            raise TemplateError("%s:%d: expected a tag like <%s>, found: %s" % (
                filename, line, sorted(allowed)[0] if allowed else "page", text[pos:pos + 30].split("\n")[0]))
        name = m.group(1)
        if name not in allowed:
            raise TemplateError("%s:%d: <%s> is not allowed inside <%s>. Allowed here: %s" % (
                filename, line, name, parent, ", ".join("<%s>" % n for n in sorted(allowed)) or "nothing"))
        kind, kids = _ELEMENTS[name]
        attrs = {k: _unescape(a if a is not None else b) for k, a, b in _ATTR_PAIR.findall(m.group(2))}
        if m.group(3):
            if kind == "container":
                items.append(Element(name, attrs, "", line, line, []))
                pos = m.end()
                continue
            if kind != "empty":
                raise TemplateError("%s:%d: <%s> needs a closing </%s> (it is not a single tag)" % (filename, line, name, name))
            items.append(Element(name, attrs, "", line, line, []))
            pos = m.end()
            continue
        if kind == "empty":
            raise TemplateError("%s:%d: <%s> is a single tag: end it with  />" % (filename, line, name))
        close = text.find("</%s>" % name, m.end(), end)
        if close < 0:
            raise TemplateError("%s:%d: <%s> is opened here but never closed with </%s>" % (filename, line, name, name))
        children = _parse_block(text, line_of, filename, m.end(), close, kids, name) if kind == "container" else []
        items.append(Element(name, attrs, text[m.end():close], line, line_of(m.end()), children, (m.end(), close)))
        pos = close + len(name) + 3


def _dedent(body, body_line):
    """The text between a tag pair without the common indentation -> (text, line number of its first line)."""
    lines = body.split("\n")
    if lines[0].strip():                                    # text on the same line as the opening tag
        return "\n".join([lines[0].strip()] + textwrap.dedent("\n".join(lines[1:])).split("\n")).rstrip(), body_line
    lines, line = lines[1:], body_line + 1
    while lines and not lines[0].strip():
        lines.pop(0)
        line += 1
    while lines and not lines[-1].strip():
        lines.pop()
    return textwrap.dedent("\n".join(lines)), line


# ── the readable tags inside <content>, <layout> and <partial> ──────────────────────────────────────────────────
_CONTENT_NAMES = "show|if|otherwise_if|otherwise|repeat|when_empty|set|include|include_stylesheet|include_script"
_CONTENT_TAG = re.compile(r"<(/?)(%s)((?:%s)*)\s*(/?)>" % (_CONTENT_NAMES, _ATTR))
_COMMENT = re.compile(r"<comment>(.*?)</comment>", re.S)
_ALLOWED_ATTRS = {"show": {"value", "raw"}, "if": {"condition"}, "otherwise_if": {"condition"}, "otherwise": set(),
                  "repeat": {"for", "in"}, "when_empty": set(), "set": {"name", "value"}, "include": None,
                  "include_stylesheet": set(), "include_script": set()}
_SINGLE = {"show", "otherwise_if", "otherwise", "when_empty", "set", "include", "include_stylesheet", "include_script"}
_CSS_LINK = '<link rel="stylesheet" href="/assets/app.css%s">'
_JS_LINK = '<script src="/assets/app.js%s" defer></script>'


_NOT_IN_CONTENT = ((ast.Lambda, "a lambda"), (ast.ListComp, "a list comprehension"), (ast.SetComp, "a set comprehension"),
                   (ast.DictComp, "a dictionary comprehension"), (ast.GeneratorExp, "a generator expression"),
                   (ast.NamedExpr, "an assignment inside an expression"), (ast.Await, "await"), (ast.Yield, "yield"),
                   (ast.YieldFrom, "yield"))


def _content_problem(expression):
    """What is wrong with an expression in <content>, <layout> or <partial>, or "" when it only reads values: a name, an
    attribute, an item, a comparison, a call of a function from <shared_code>.  Programs (lambdas, comprehensions) and the
    inside of objects (names that start with an underscore) belong in <logic>."""
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError:
        return ""                                       # the template compiler reports the syntax error with its line
    for node in ast.walk(tree):
        for kind, label in _NOT_IN_CONTENT:
            if isinstance(node, kind):
                return "%s is a small program" % label
        name = node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else ""
        if name.startswith("_"):
            return "%r is internal (a name that starts with an underscore)" % name
    return ""


def _version(data):
    """The version a link to a bundled asset carries: ?v=<hash of the bytes>.  A link that names its version can be cached
    for a year (the address changes with the content), so the stylesheet is fetched once, not again every minute."""
    return hashlib.sha1(data).hexdigest()[:10]


def _link_version(flag):
    """has_css / has_js are True, or the version string of the bundled asset (then the link names it)."""
    return "?v=" + flag if isinstance(flag, str) else ""


def translate_content(text, filename, first_line, has_css=False, has_js=False, is_layout=False):
    """Readable tags -> the {{ }} / {% %} syntax the template compiler knows.  Line numbers stay the same."""
    def fail(msg, pos):
        raise TemplateError("%s:%d: %s" % (filename, first_line + text.count("\n", 0, pos), msg))

    def comment(m):
        return "{#" + m.group(1).replace("#}", "# }") + "#}"
    text = _COMMENT.sub(comment, text)
    toks = []
    for m in _CONTENT_TAG.finditer(text):
        closing, name, raw_attrs, selfclose = bool(m.group(1)), m.group(2), m.group(3), bool(m.group(4))
        attrs = {k: _unescape(a if a is not None else b) for k, a, b in _ATTR_PAIR.findall(raw_attrs)}
        toks.append({"m": m, "close": closing, "name": name, "attrs": attrs, "self": selfclose, "empty": False})
    stack = []
    for t in toks:                                                  # check nesting, find repeats that have <when_empty />
        name, pos = t["name"], t["m"].start()
        if name == "set":
            fail('<set> does not exist any more: <content> only shows values.  Compute "%s" in <logic> and show it' % (
                t["attrs"].get("name", "").strip() or "the value"), pos)
        if name in _SINGLE:
            if t["close"] or not t["self"]:
                fail("<%s> is a single tag: write it as <%s ... />" % (name, name), pos)
            if name in ("otherwise_if", "otherwise"):
                if not stack or stack[-1]["name"] != "if":
                    fail("<%s /> only works inside <if> ... </if>" % name, pos)
            elif name == "when_empty":
                if not stack or stack[-1]["name"] != "repeat":
                    fail("<when_empty /> only works inside <repeat> ... </repeat>", pos)
                stack[-1]["empty"] = True
        elif t["close"]:
            if not stack or stack[-1]["name"] != name:
                fail("</%s> closes nothing%s" % (name, (" (the open tag is <%s>)" % stack[-1]["name"]) if stack else ""), pos)
            stack.pop()
        else:
            if t["self"]:
                fail("<%s> needs a closing </%s>" % (name, name), pos)
            t["pos"] = pos
            stack.append(t)
    if stack:
        fail("<%s> is opened here but never closed" % stack[-1]["name"], stack[-1]["pos"])

    def need(t, *names):
        allowed = _ALLOWED_ATTRS[t["name"]]
        for k in t["attrs"]:
            if allowed is not None and k not in allowed:
                fail("<%s> has no attribute %r (it has: %s)" % (t["name"], k, ", ".join(sorted(allowed)) or "none"), t["m"].start())
        for n in names:
            if not t["attrs"].get(n, "").strip():
                fail("<%s> needs %s=\"...\"" % (t["name"], n), t["m"].start())

    def code(t, key):
        v = " ".join(t["attrs"][key].split())
        if "}}" in v or "%}" in v or "#}" in v:
            fail("the value of %s contains a character combination the template cannot handle: %s" % (key, v), t["m"].start())
        problem = _content_problem(v)
        if problem:
            fail("<%s %s=\"...\"> only reads values; %s.  Do that in <logic> (or in <shared_code>) and show the result" % (
                t["name"], key, problem), t["m"].start())
        return v

    out, pos, counter, opens, seen = [], 0, 0, [], {"css": False, "js": False}
    for t in toks:
        m, name = t["m"], t["name"]
        out.append(text[pos:m.start()])
        pos = m.end()
        extra = "\n" * m.group(0).count("\n")                       # a tag over several lines keeps the line count
        if name == "show":
            need(t)
            if ("value" in t["attrs"]) == ("raw" in t["attrs"]):
                fail('<show> needs exactly one of value="..." (escaped) or raw="..." (not escaped)', m.start())
            rep = "{{ %s }}" % code(t, "value") if "value" in t["attrs"] else "{{ %s | safe }}" % code(t, "raw")
        elif name == "set":
            need(t, "name", "value")
            rep = "{%% set %s = %s %%}" % (t["attrs"]["name"].strip(), code(t, "value"))
        elif name == "include":
            if not t["attrs"].get("partial", "").strip():
                fail('<include> needs partial="name of the partial"', m.start())
            args = ["%r" % t["attrs"]["partial"].strip()]
            for k, v in t["attrs"].items():
                if k != "partial":
                    value = " ".join(v.split())
                    problem = _content_problem(value)
                    if problem:
                        fail("<include %s=\"...\"> only reads values; %s.  Do that in <logic> and pass the result" % (k, problem), m.start())
                    args.append("%s=%s" % (k.replace("-", "_"), value))
            rep = "{%% include %s %%}" % ", ".join(args)
        elif name == "include_stylesheet":
            rep, seen["css"] = (_CSS_LINK % _link_version(has_css) if has_css else ""), True
        elif name == "include_script":
            rep, seen["js"] = (_JS_LINK % _link_version(has_js) if has_js else ""), True
        elif name in ("otherwise_if", "otherwise", "when_empty"):
            if name == "otherwise_if":
                need(t, "condition")
                rep = "{%% elif %s %%}" % code(t, "condition")
            elif name == "otherwise":
                need(t)
                rep = "{% else %}"
            else:
                need(t)
                rep = "{% end %}{% else %}"                         # ends the loop, the else belongs to the if before it
        elif t["close"]:
            opens.pop()
            rep = "{% end %}"
        elif name == "if":
            need(t, "condition")
            opens.append(t)
            rep = "{%% if %s %%}" % code(t, "condition")
        else:                                                       # <repeat for="x" in="xs">
            need(t, "for", "in")
            opens.append(t)
            target, seq = " ".join(t["attrs"]["for"].split()), code(t, "in")
            if t["empty"]:
                counter += 1
                rep = "{%% py _nyx_seq_%d = list(%s) %%}{%% if _nyx_seq_%d %%}{%% for %s in _nyx_seq_%d %%}" % (counter, seq, counter, target, counter)
                t["seq"] = counter
            else:
                rep = "{%% for %s in %s %%}" % (target, seq)
        out.append(rep + extra)
    out.append(text[pos:])
    result = "".join(out)
    if is_layout:                                                   # a layout without the include tags gets them automatically
        if has_css and not seen["css"]:
            result = re.sub(r"(?i)</head>", lambda _m: _CSS_LINK % _link_version(has_css) + "</head>", result, count=1)
        if has_js and not seen["js"]:
            result = re.sub(r"(?i)</body>", lambda _m: _JS_LINK % _link_version(has_js) + "</body>", result, count=1)
    return result


# ── the parsed app ──────────────────────────────────────────────────────────────────────────────────────────────
class Namespace(dict):
    """The variables of one page when its code was compiled ahead of time: a name that is not in here is looked up
    among the built-in names (len, str, range ...) and is a NameError otherwise, like Python does for a module."""
    __slots__ = ()

    def __missing__(self, name):
        try:
            return _BUILTINS[name]
        except KeyError:
            raise NameError("name %r is not defined" % name) from None


_BUILTINS = vars(builtins)
_PLAIN_BUILTINS = {k: v for k, v in _BUILTINS.items() if not k.startswith("__")}


class AheadOfTime:
    """Code that was turned into Python functions at build time (see compile_app).  Two modes: collecting (while
    compiling an app: parse_app hands every piece of generated code to add()) and using (blocks = the functions in
    the order parse_app asks for them; None = this one was not compiled, compile it from the text as usual)."""
    PAGES_FILE = "nyx_pages.py"

    def __init__(self, blocks=None, lines=None):
        self.blocks, self.lines, self.index, self.collected = blocks, lines, 0, []

    def begin(self):
        """Called once per piece of code, in file order -> the compiled function or None."""
        i = self.index
        self.index += 1
        return self.blocks[i] if self.blocks is not None and i < len(self.blocks) else None

    def add(self, display, python, lmap, els):
        self.collected.append((display, python, lmap, els))


class AOTCode:
    """What stands in for a code object when the page is a function that takes the namespace."""
    __slots__ = ("fn",)

    def __init__(self, fn):
        self.fn = fn


def _run(code, ns):
    """Run page code in a namespace: a code object with exec, a compiled function by calling it."""
    if type(code) is AOTCode:
        code.fn(ns)
    else:
        exec(code, ns)


class Route:
    def __init__(self, kind, address, methods, code, layout, title, segments, line):
        self.kind, self.address, self.methods, self.code, self.layout, self.title = kind, address, methods, code, layout, title
        self.segments, self.line = segments, line
        self.rank = tuple({"static": 0, "param": 1, "rest": 2}[k] for k, _ in segments)

    def match(self, parts):
        params = {}
        for i, (kind, value) in enumerate(self.segments):
            if kind == "rest":
                if len(parts) <= i:
                    return None
                params[value] = "/".join(parts[i:])
                return params
            if i >= len(parts) or (kind == "static" and parts[i] != value):
                return None
            if kind == "param":
                params[value] = parts[i]
        return params if len(parts) == len(self.segments) else None


class Compiled:
    def __init__(self, code):
        self.code = code


class App:
    def __init__(self, filename):
        self.filename, self.name, self.settings, self.schema = filename, "", {}, ""
        self.css, self.js, self.layouts, self.partials, self.routes, self.error_pages = "", "", {}, {}, [], {}
        self.assets, self.jobs, self.sources, self.version, self.shared = {}, {}, {}, "", []
        self.database, self.tables, self.aot_lines = None, [], None


def _address(el, filename):
    addr = el.attrs.get("address", "").strip()
    if not addr.startswith("/"):
        raise TemplateError('%s:%d: <%s> needs address="/something"' % (filename, el.line, el.name))
    segs = []
    parts = [p for p in addr.split("/") if p]
    for i, part in enumerate(parts):
        m = re.fullmatch(r"\{([A-Za-z_]\w*)(\.\.\.)?\}", part)
        if m:
            if m.group(2) and i != len(parts) - 1:
                raise TemplateError("%s:%d: {%s...} must be the last part of the address" % (filename, el.line, m.group(1)))
            segs.append(("rest" if m.group(2) else "param", m.group(1)))
        elif "{" in part or "}" in part:
            raise TemplateError('%s:%d: bad address part %r: write {name} for a variable part, {name...} for "the rest"' % (filename, el.line, part))
        else:
            segs.append(("static", part))
    return addr, segs


def _check_attributes(el, allowed, shown):
    for k in el.attrs:
        if k not in allowed:
            raise TemplateError("%s:%d: <%s> has no attribute %r (it has: %s)" % (shown, el.line, el.name, k, ", ".join(sorted(allowed))))


def _read_configuration(app, el, shown):
    for item in el.children:
        if item.name == "setting":
            key = item.attrs.get("name", "")
            if key not in _SETTINGS:
                raise TemplateError("%s:%d: unknown setting %r. Settings: %s" % (shown, item.line, key, ", ".join(sorted(_SETTINGS))))
            app.settings[key] = item.attrs.get("value", "")
            continue
        if app.database is not None:
            raise TemplateError("%s:%d: there is more than one <database>" % (shown, item.line))
        _check_attributes(item, _DATABASE_ATTRS, shown)
        postgres = re.sub(r"\$\{(\w+)\}", lambda mm: os.environ.get(mm.group(1), ""), item.attrs.get("postgres_url", "")).strip()
        app.database = {"postgres_url": postgres or None, "sqlite_file": item.attrs.get("sqlite_file", "app.db"),
                        "require_postgres": item.attrs.get("require_postgres", "no").lower() in ("yes", "true")}
        for table in item.children:
            _check_attributes(table, {"name"}, shown)
            name = table.attrs.get("name", "")
            if not _NAME.match(name) or name.startswith("nyx_"):
                raise TemplateError('%s:%d: <table> needs a name made of letters, digits and _ (not starting with nyx_)' % (shown, table.line))
            columns, indexes = [], []
            for part in table.children:
                if part.name == "column":
                    _check_attributes(part, _COLUMN_ATTRS, shown)
                    column = dict(part.attrs, type=part.attrs.get("type", "text"))
                    try:
                        _column_sql(None, name, column, True)
                    except ValueError as ex:
                        raise TemplateError("%s:%d: %s" % (shown, part.line, ex)) from None
                    columns.append(column)
                else:
                    _check_attributes(part, {"columns", "unique"}, shown)
                    indexes.append(dict(part.attrs))
            if any(t["name"] == name for t in app.tables):
                raise TemplateError("%s:%d: the table %r is declared twice" % (shown, table.line, name))
            app.tables.append({"name": name, "columns": columns, "indexes": indexes})


def parse_app(text, filename="app.nyx", aot=None):
    """Parse a .nyx file -> App.  Errors are TemplateError('file:line: what is wrong').
    aot: an AheadOfTime (collects the generated code, or supplies functions that were compiled at build time)."""
    text = text.replace("\r\n", "\n")
    shown = os.path.basename(filename)
    line_of = _Lines(text)
    start = _SKIP.match(text, 0).end()
    m = _OPEN_TAG.match(text, start)
    if not m or m.group(1) != "application" or m.group(3):
        raise TemplateError("%s:%d: the file must start with <application name=\"...\"> and end with </application>" % (shown, line_of(start)))
    close = text.rfind("</application>")
    if close < m.end():
        raise TemplateError("%s:%d: <application> is never closed with </application>" % (shown, line_of(start)))
    if text[close + 14:].strip():
        raise TemplateError("%s:%d: there is text after </application>" % (shown, line_of(close + 14)))
    app = App(shown)
    if aot is not None:
        aot.index = 0
        app.aot_lines = aot.lines if aot.blocks is not None else None
    attrs = {k: _unescape(a if a is not None else b) for k, a, b in _ATTR_PAIR.findall(m.group(2))}
    app.name, app.version = attrs.get("name", "app"), attrs.get("version", "")
    elements = _parse_block(text, line_of, shown, m.end(), close, _TOP, "application")
    lines = text.split("\n")
    css, js = [], []
    for el in elements:
        if el.name == "configuration":
            if el is not elements[0]:
                raise TemplateError("%s:%d: <configuration> belongs at the very start of the file (right after <application>)" % (shown, el.line))
            _read_configuration(app, el, shown)
        elif el.name == "database_schema":
            app.schema += _dedent(el.body, el.body_line)[0] + "\n"
        elif el.name == "stylesheet":
            css.append(_dedent(el.body, el.body_line)[0])
        elif el.name == "script":
            js.append(_dedent(el.body, el.body_line)[0])
    app.css, app.js = "\n\n".join(css), "\n\n".join(js)
    has_css = _version(app.css.encode("utf-8") + b"\n") if app.css.strip() else False
    has_js = _version(app.js.encode("utf-8") + b"\n") if app.js.strip() else False

    def begin():
        """The piece of code that was compiled at build time, or None (then it is compiled from the text now)."""
        hit = aot.begin() if aot is not None else None
        return AOTCode(hit) if hit is not None else None

    def produce(display, translated, offset, logic, els):
        """Generate the Python for one piece of the app and compile it -> code object."""
        try:
            python, lmap = generate_template(translated, display, offset, logic)
            code = _compile_generated(python, lmap, display)
        except TemplateError as ex:
            raise TemplateError(str(ex).replace(display, shown, 1)) from None
        app.sources[display] = (lmap, lines, shown)
        if aot is not None:
            aot.add(display, python, lmap, [el for el in els if el is not None])
        return code

    def compile_into(label, content_el, logic_el, is_layout=False, prefix=()):
        display = "%s [%s]" % (shown, label)
        ready = begin()
        if ready is not None:
            return ready, display
        logic, logic_line, offset, translated = None, 1, 0, ""
        pairs = list(prefix)
        if logic_el is not None:
            body, ln = _dedent(logic_el.body, logic_el.body_line)
            pairs += [(t, ln + i) for i, t in enumerate(body.split("\n"))]
        if pairs:
            logic = pairs
        if content_el is not None:
            body, ln = _dedent(content_el.body, content_el.body_line)
            offset = ln - 1
            translated = translate_content(body, shown, ln, has_css, has_js, is_layout)
        return produce(display, translated, offset, logic, [content_el, logic_el]), display

    def guard(el):
        out = []
        if el.attrs.get("requires_login", "").lower() in ("yes", "true"):
            out.append(("require_login()", el.line))
        if el.attrs.get("requires_role"):
            out.append(("require_role(%s)" % ", ".join(repr(r.strip()) for r in el.attrs["requires_role"].split(",")), el.line))
        return out

    def methods_of(el, default):
        return set(el.attrs.get("methods", default).upper().replace(",", " ").split())

    for el in elements:
        name = el.name
        if name in ("page", "action"):
            addr, segs = _address(el, shown)
            if name == "page" and el.child("content") is None and el.child("logic") is None:
                raise TemplateError("%s:%d: <page> needs a <content> or a <logic> part" % (shown, el.line))
            code, _ = compile_into("page " + addr, el.child("content"), el.child("logic"), prefix=guard(el))
            layout = el.attrs.get("layout", "default" if name == "page" else "none").strip()
            app.routes.append(Route("page", addr, methods_of(el, "GET POST"), code, layout, el.attrs.get("title", ""), segs, el.line))
        elif name == "layout":
            lname = el.attrs.get("name", "default")
            if lname in app.layouts or lname in app.partials:
                raise TemplateError("%s:%d: the name %r is already used by a layout or partial" % (shown, el.line, lname))
            app.layouts[lname] = Compiled(compile_into("layout " + lname, el, None, True)[0])
        elif name == "partial":
            pname = el.attrs.get("name", "").strip()
            if not pname or pname in app.partials or pname in app.layouts:
                raise TemplateError("%s:%d: <partial> needs a name=\"...\" that is not used yet" % (shown, el.line))
            app.partials[pname] = Compiled(compile_into("partial " + pname, el, None)[0])
        elif name == "error_page":
            st = el.attrs.get("status", "any").strip()
            if st != "any" and not st.isdigit():
                raise TemplateError('%s:%d: <error_page status="404"> or status="any"' % (shown, el.line))
            code, _ = compile_into("error page " + st, el.child("content"), el.child("logic"))
            app.error_pages[int(st) if st != "any" else "any"] = Route("error", "", set(), code, el.attrs.get("layout", "default"), el.attrs.get("title", ""), [], el.line)
        elif name == "event_stream":
            addr, segs = _address(el, shown)
            chans = el.attrs.get("channels") or el.attrs.get("channel")
            if not chans:
                raise TemplateError('%s:%d: <event_stream> needs channel="expression", for example channel="\'room:\' + route_parameters[\'id\']"' % (shown, el.line))
            pairs = guard(el) + [("server_sent_events(%s)" % " ".join(chans.split()), el.line)]
            display = "%s [event stream %s]" % (shown, addr)
            code = begin() or produce(display, "", 0, pairs, [])
            app.routes.append(Route("page", addr, {"GET"}, code, "none", "", segs, el.line))
        elif name == "live_connection":
            addr, segs = _address(el, shown)
            ready = begin()
            pairs = guard(el)
            logic = el.child("logic")
            if ready is None and logic is not None:
                body, ln = _dedent(logic.body, logic.body_line)
                pairs += [(t, ln + i) for i, t in enumerate(body.split("\n"))]
            handlers = []
            for tag, func, params in (("when_opened", "_nyx_when_opened", "connection"),
                                      ("when_message_received", "_nyx_when_message_received", "connection, message"),
                                      ("when_closed", "_nyx_when_closed", "connection")):
                child = el.child(tag)
                if child is None or ready is not None:
                    continue
                body, ln = _dedent(child.body, child.body_line)
                pairs.append(("def %s(%s):" % (func, params), child.line))
                pairs += [("    " + t, ln + i) for i, t in enumerate(body.split("\n"))] or [("    pass", child.line)]
                pairs.append(("    pass", child.line))
                handlers.append("on_%s=%s" % ({"when_opened": "open", "when_message_received": "message", "when_closed": "close"}[tag], func))
            pairs.append(("open_websocket(%s)" % ", ".join(handlers), el.line))
            display = "%s [live connection %s]" % (shown, addr)
            code = ready or produce(display, "", 0, pairs, [logic] + [el.child(t) for t in ("when_opened", "when_message_received", "when_closed")])
            app.routes.append(Route("page", addr, {"GET"}, code, "none", "", segs, el.line))
        elif name == "shared_code":
            display = "%s [shared code]" % shown
            code = begin()
            if code is None:
                body, ln = _dedent(el.body, el.body_line)
                code = produce(display, "", 0, [(t, ln + i) for i, t in enumerate(body.split("\n"))], [el])
            app.shared.append(code)
        elif name == "background_job":
            jname = el.attrs.get("name", "").strip()
            if not re.fullmatch(r"\w+", jname):
                raise TemplateError('%s:%d: <background_job name="..."> needs a name made of letters, digits and _' % (shown, el.line))
            app.jobs[jname] = compile_into("job " + jname, None, el.child("logic"))[0]
        elif name == "asset":
            addr = el.attrs.get("address", "").strip()
            if not addr.startswith("/"):
                raise TemplateError('%s:%d: <asset> needs address="/file.txt"' % (shown, el.line))
            body = _dedent(el.body, el.body_line)[0]
            data = base64.b64decode("".join(body.split())) if el.attrs.get("encoding", "").lower() == "base64" else (body + "\n").encode("utf-8")
            ctype = el.attrs.get("type") or mimetypes.guess_type(addr)[0] or "text/plain"
            app.assets[addr] = (data, ctype)
    if has_css:
        app.assets["/assets/app.css"] = (app.css.encode("utf-8") + b"\n", "text/css")
    if has_js:
        app.assets["/assets/app.js"] = (app.js.encode("utf-8") + b"\n", "application/javascript")
    return app


# ── ahead-of-time compiling: the pages of an app become ordinary Python functions ─────────────────────────────────
# A page is Python code that runs with a dictionary of variables (the "namespace") as its globals.  A function cannot
# do that, so at build time every name that would be looked up in the namespace is rewritten to _ns["name"] and the
# page becomes `def nyx_block_N(_ns):`.  Nuitka then compiles those functions into the program, and the text of the
# pages is not in the program any more.  Anything this rewriting cannot do exactly (globals(), walrus at the top
# level ...) is left alone: that one piece is compiled from the text at start-up, as in the Python version.
class _NotCompilable(Exception):
    pass


_UNSUPPORTED_NODES = tuple(getattr(ast, n) for n in ("NamedExpr", "Match", "TypeAlias", "TryStar") if hasattr(ast, n))
_DYNAMIC_NAMES = {"globals", "locals", "vars", "eval", "exec", "dir"}


class _Scope:
    def __init__(self, kind, names=(), declared_global=(), declared_nonlocal=()):
        self.kind, self.names = kind, set(names)
        self.declared_global, self.declared_nonlocal = set(declared_global), set(declared_nonlocal)


class _Bindings(ast.NodeVisitor):
    """The names a piece of code binds in its own scope (not in the functions, classes and comprehensions inside it)."""
    def __init__(self):
        self.names, self.globals, self.nonlocals = set(), set(), set()

    def visit_Name(self, node):
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.names.add(node.id)

    def visit_FunctionDef(self, node):
        self.names.add(node.name)           # the body belongs to the function, the name to us

    visit_AsyncFunctionDef = visit_ClassDef = visit_FunctionDef

    def visit_Lambda(self, node):
        pass

    def visit_ListComp(self, node):
        pass

    visit_SetComp = visit_DictComp = visit_GeneratorExp = visit_ListComp

    def visit_Import(self, node):
        for alias in node.names:
            self.names.add(alias.asname or alias.name.split(".")[0])

    def visit_ImportFrom(self, node):
        for alias in node.names:
            self.names.add(alias.asname or alias.name)

    def visit_ExceptHandler(self, node):
        if node.name:
            self.names.add(node.name)
        self.generic_visit(node)

    def visit_Global(self, node):
        self.globals.update(node.names)

    def visit_Nonlocal(self, node):
        self.nonlocals.update(node.names)


def _bindings(nodes):
    found = _Bindings()
    for node in nodes:
        found.visit(node)
    return found


def _parameters(args):
    names = [a.arg for a in args.posonlyargs + args.args + args.kwonlyargs]
    names += [a.arg for a in (args.vararg, args.kwarg) if a]
    return names


class _Namespacer(ast.NodeTransformer):
    """Rewrites page code (module level code) into the body of `def block(_ns)`."""
    def __init__(self):
        self.scopes = [_Scope("module")]

    # -- which names live in the namespace ---------------------------------------------------------------------------
    def in_namespace(self, name):
        inner = self.scopes[-1]
        if len(self.scopes) == 1 or name in inner.declared_global:
            return True
        if name in inner.names or name in inner.declared_nonlocal:
            return False
        for scope in reversed(self.scopes[1:-1]):
            if scope.kind == "class":
                continue                                    # a class body is not visible from the functions in it
            if name in scope.declared_global:
                return True
            if name in scope.names or name in scope.declared_nonlocal:
                return False
        return True

    def at_top(self):
        return len(self.scopes) == 1

    def enter(self, kind, nodes, parameters=()):
        found = _bindings(nodes)
        self.scopes.append(_Scope(kind, (found.names | set(parameters)) - found.globals, found.globals, found.nonlocals))

    def leave(self):
        self.scopes.pop()

    # -- names -------------------------------------------------------------------------------------------------------
    def visit_Name(self, node):
        if not self.in_namespace(node.id):
            return node
        if node.id in _DYNAMIC_NAMES:
            raise _NotCompilable("uses %s(), which needs the real namespace" % node.id)
        new = ast.Subscript(value=ast.Name(id="_ns", ctx=ast.Load()), slice=ast.Constant(node.id), ctx=node.ctx)
        return ast.copy_location(new, node)

    # -- scopes ------------------------------------------------------------------------------------------------------
    def visit_FunctionDef(self, node):
        node.decorator_list = [self.visit(d) for d in node.decorator_list]
        args = node.args
        args.defaults = [self.visit(d) for d in args.defaults]
        args.kw_defaults = [self.visit(d) if d is not None else None for d in args.kw_defaults]
        for a in args.posonlyargs + args.args + args.kwonlyargs + [x for x in (args.vararg, args.kwarg) if x]:
            if a.annotation is not None:
                a.annotation = self.visit(a.annotation)
        if node.returns is not None:
            node.returns = self.visit(node.returns)
        if getattr(node, "type_params", None):
            raise _NotCompilable("generic functions")
        top = self.at_top()
        self.enter("function", node.body, _parameters(args))
        node.body = self.statements(node.body)
        self.leave()
        return [node, self.bind(node.name, node)] if top else node

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        if getattr(node, "type_params", None):
            raise _NotCompilable("generic classes")
        node.decorator_list = [self.visit(d) for d in node.decorator_list]
        node.bases = [self.visit(b) for b in node.bases]
        node.keywords = [self.visit(k) for k in node.keywords]
        top = self.at_top()
        self.enter("class", node.body)
        node.body = self.statements(node.body)
        self.leave()
        return [node, self.bind(node.name, node)] if top else node

    def visit_Lambda(self, node):
        args = node.args
        args.defaults = [self.visit(d) for d in args.defaults]
        args.kw_defaults = [self.visit(d) if d is not None else None for d in args.kw_defaults]
        self.enter("function", [], _parameters(args))
        node.body = self.visit(node.body)
        self.leave()
        return node

    def comprehension(self, node, parts):
        first = node.generators[0]
        first.iter = self.visit(first.iter)                 # this part is evaluated outside of the comprehension
        names = set()
        for g in node.generators:
            names |= _bindings([ast.Expr(g.target)]).names
        self.scopes.append(_Scope("comprehension", names))
        for i, g in enumerate(node.generators):
            g.target = self.visit(g.target)
            if i:
                g.iter = self.visit(g.iter)
            g.ifs = [self.visit(c) for c in g.ifs]
        for part in parts:
            setattr(node, part, self.visit(getattr(node, part)))
        self.leave()
        return node

    def visit_ListComp(self, node):
        return self.comprehension(node, ["elt"])

    visit_SetComp = visit_GeneratorExp = visit_ListComp

    def visit_DictComp(self, node):
        return self.comprehension(node, ["key", "value"])

    # -- statements that bind names without a Name node ----------------------------------------------------------------
    @staticmethod
    def bind(name, node):
        target = ast.Subscript(value=ast.Name(id="_ns", ctx=ast.Load()), slice=ast.Constant(name), ctx=ast.Store())
        return ast.copy_location(ast.Assign(targets=[target], value=ast.Name(id=name, ctx=ast.Load())), node)

    def visit_Global(self, node):
        return ast.copy_location(ast.Pass(), node)          # the names are in the namespace anyway

    def visit_Import(self, node):
        if not self.at_top():
            return node
        out = []
        for alias in node.names:
            if alias.asname:
                value = ast.Call(ast.Name("__import__", ast.Load()), [ast.Constant(alias.name)],
                                 [ast.keyword("fromlist", ast.List([ast.Constant("_")], ast.Load()))])
                name = alias.asname
            else:
                value = ast.Call(ast.Name("__import__", ast.Load()), [ast.Constant(alias.name)], [])
                name = alias.name.split(".")[0]
            target = ast.Subscript(ast.Name("_ns", ast.Load()), ast.Constant(name), ast.Store())
            out.append(ast.copy_location(ast.Assign([target], value), node))
        return out

    def visit_ImportFrom(self, node):
        if not self.at_top():
            return node
        if node.level or any(a.name == "*" for a in node.names):
            raise _NotCompilable("a relative import or import *")
        out = []
        for alias in node.names:
            module = ast.Call(ast.Name("__import__", ast.Load()), [ast.Constant(node.module)],
                              [ast.keyword("fromlist", ast.List([ast.Constant(alias.name)], ast.Load()))])
            target = ast.Subscript(ast.Name("_ns", ast.Load()), ast.Constant(alias.asname or alias.name), ast.Store())
            out.append(ast.copy_location(ast.Assign([target], ast.Attribute(module, alias.name, ast.Load())), node))
        return out

    def visit_ExceptHandler(self, node):
        if not (node.name and self.at_top()):
            return self.generic_visit(node)
        # `except Error as problem:` outside of a function: the name goes into the namespace and is removed again at the end
        name = node.name
        if node.type is not None:
            node.type = self.visit(node.type)
        body = self.statements(node.body)
        node.name = "_nyx_error"
        store = self.bind(name, node)
        store.value = ast.Name(id="_nyx_error", ctx=ast.Load())
        forget = ast.Expr(ast.Call(ast.Attribute(ast.Name("_ns", ast.Load()), "pop", ast.Load()), [ast.Constant(name), ast.Constant(None)], []))
        node.body = [store, ast.copy_location(ast.Try(body=body, handlers=[], orelse=[], finalbody=[ast.copy_location(forget, node)]), node)]
        return node

    def visit_AnnAssign(self, node):
        if self.at_top():
            raise _NotCompilable("a variable annotation outside of a function")
        return self.generic_visit(node)

    def generic_visit(self, node):
        if isinstance(node, _UNSUPPORTED_NODES):
            raise _NotCompilable("%s" % type(node).__name__)
        return super().generic_visit(node)

    def statements(self, body):
        out = []
        for node in body:
            new = self.visit(node)
            out.extend(new if isinstance(new, list) else [new])
        return out or [ast.Pass()]


def _to_function(index, python, lmap):
    """One piece of generated page code -> (source of `def nyx_block_N(_ns):`, [file line for each of its lines])."""
    if not hasattr(ast, "unparse"):
        raise _NotCompilable("compiling pages ahead of time needs Python 3.9 or newer")
    tree = ast.parse(python)
    walker = _Namespacer()
    body = walker.statements(tree.body)
    extra = {"type_params": []} if "type_params" in ast.FunctionDef._fields else {}       # (Python 3.12 and newer)
    function = ast.FunctionDef(name="nyx_block_%d" % index,
                               args=ast.arguments(posonlyargs=[], args=[ast.arg("_ns")], kwonlyargs=[], kw_defaults=[], defaults=[]),
                               body=body, decorator_list=[], returns=None, **extra)
    module = ast.Module(body=[function], type_ignores=[])
    ast.fix_missing_locations(module)
    text = ast.unparse(module)
    again = ast.parse(text)
    before, after = list(ast.walk(module)), list(ast.walk(again))
    if len(before) != len(after) or any(type(a) is not type(b) for a, b in zip(before, after)):
        raise _NotCompilable("the rewritten code does not read back the same")
    by_line = {}
    for old, new in zip(before, after):
        if isinstance(new, ast.stmt) and new is not again.body[0]:      # (the first one is the wrapper we made)
            origin = getattr(old, "lineno", None)
            if origin and 0 < origin <= len(lmap):
                by_line.setdefault(new.lineno, lmap[origin - 1])
    count = len(text.split("\n"))
    table, last = [], lmap[0] if lmap else 0
    for n in range(1, count + 1):
        last = by_line.get(n, last)
        table.append(last)
    return text, table


def compile_app(app_file=None, text=None):
    """Compile the pages of an app ahead of time -> (stripped app text, source of the nyx_pages module, report lines).
    The stripped text is the app without the code of the pieces that were compiled (everything else stays: addresses,
    layouts' names, styles, scripts, database setup).  Pieces that cannot be compiled stay in the text and are
    compiled when the program starts."""
    if text is None:
        with open(app_file, encoding="utf-8") as f:
            text = f.read()
    text = text.replace("\r\n", "\n")
    name = app_file or "app.nyx"
    aot = AheadOfTime()
    parse_app(text, name, aot)                                  # also refuses an app with errors
    functions, tables, report, blank = [], [], [], []
    for index, (display, python, lmap, els) in enumerate(aot.collected):
        try:
            source, table = _to_function(index, python, lmap)
        except _NotCompilable as why:
            functions.append(None)
            report.append("kept as text:  %s  (%s)" % (display, why))
            continue
        functions.append(source)
        tables.append((index, source, table))
        blank += [el.span for el in els if el.span]
        report.append("compiled:      %s" % display)
    out = ["# Generated by nyx.py (compile_app) from the app file; the pages of the app as Python functions.",
           "# Do not edit: it is made again at every build.", ""]
    line_table = [0] * len(out)                                 # for each line of this module: the line of the app file
    for index, source, table in tables:
        out += [source, "", ""]
        line_table += table + [0, 0]
    names = ", ".join("nyx_block_%d" % i if functions[i] else "None" for i in range(len(functions)))
    out += ["BLOCKS = (%s%s)" % (names, "," if len(functions) == 1 else ""), ""]
    out.append("LINES = (")
    wrapped, row = [], []
    for n in line_table:
        row.append(str(n))
        if len(row) == 24:
            wrapped.append("    " + ", ".join(row) + ",")
            row = []
    if row:
        wrapped.append("    " + ", ".join(row) + ",")
    out += wrapped + [")", ""]
    stripped = text
    for start, end in sorted(set(blank), reverse=True):
        stripped = stripped[:start] + "\n" * stripped.count("\n", start, end) + stripped[end:]
    # the stripped text must parse to exactly the same pieces, in the same order
    check = AheadOfTime(blocks=[None] * len(functions))
    parse_app(stripped, name, check)
    if check.index != len(functions):
        raise TemplateError("%s: internal error: the stripped app has %d pieces of code, expected %d" % (name, check.index, len(functions)))
    return stripped, "\n".join(out), report


def load_pages(source, origin=AheadOfTime.PAGES_FILE):
    """The source of a nyx_pages module -> (BLOCKS, LINES), for running a compiled app without Nuitka (tests)."""
    space = {"__name__": "nyx_pages"}
    exec(compile(source, origin, "exec"), space)
    return space["BLOCKS"], space["LINES"]


class _JobCode:
    """What the job runner expects from a job: run(**data)."""
    def __init__(self, site, code):
        self.site, self.code = site, code

    def run(self, **data):
        ns = self.site.ns_type(self.site.base_ns, _w=lambda text: None, job_data=data, **data)
        _run(self.code, ns)


class AppSite(Site):
    """A site that lives in one .nyx file (read from disk and reloaded when it changes, or embedded in a bundle)."""
    short_names = False
    def __init__(self, app_path, text=None, pages=None, **options):
        self.pages = pages                                      # a nyx_pages module made at build time (see compile_app), or None
        self.app_path = app_path if text is None else None
        self.display = os.path.basename(app_path)
        root = os.path.dirname(os.path.abspath(app_path)) if text is None else os.getcwd()
        if text is None:
            with open(app_path, encoding="utf-8") as f:
                text = f.read()
            st = os.stat(app_path)
            self.app_stamp = (st.st_mtime_ns, st.st_size)
        self.app = self._parse(text, app_path)
        cfg = self.app.settings
        if not isinstance(options.get("database"), DB):         # which database: --database / NYX_DATABASE, else the <database> of the file
            wanted = options.get("database") or _database_from_environment()
            config = self.app.database or {}
            options["database"] = open_database(wanted or config.get("postgres_url"), config.get("sqlite_file", "app.db"),
                                          config.get("require_postgres", False))
        for key, setting in (("max_upload", "max_upload_megabytes"), ("max_body", "max_body_megabytes")):
            if options.get(key) is None:
                if cfg.get(setting):
                    options[key] = int(float(cfg[setting]) * 1024 * 1024)
                else:
                    options.pop(key, None)
        super().__init__(root, **options)
        self.load_error, self._checked, self._schema_done = None, 0.0, None
        self.jobs._module = self._job_module
        self._apply_settings()

    def _parse(self, text, path):
        if self.pages is not None:                              # the code was compiled when the program was built
            return parse_app(text, path, AheadOfTime(self.pages.BLOCKS, self.pages.LINES))
        if os.environ.get("NYX_AOT_SELFTEST"):                  # tests: do the build step now, in this process
            stripped, module, _ = compile_app(path, text)
            blocks, lines = load_pages(module)
            return parse_app(stripped, path, AheadOfTime(blocks, lines))
        return parse_app(text, path)

    def _apply_settings(self):
        cfg = self.app.settings
        if self.app.aot_lines is not None:                      # pages are functions that index their namespace
            self.ns_type = Namespace
            for key, value in _PLAIN_BUILTINS.items():
                self.base_ns.setdefault(key, value)
        else:
            self.ns_type = dict
        self.login_url = cfg.get("login_page", "/login")
        self.metrics_address, self.health_address = cfg.get("metrics_address") or None, cfg.get("health_address") or None
        self.metrics_token = cfg.get("metrics_token") or None
        self.base_ns["application_name"] = self.app.name

    # -- keeping up with the file ---------------------------------------------------------------------------------
    def _fresh(self):
        if not self.app_path:
            return
        now = time.monotonic()
        if now - self._checked < 1:
            return
        self._checked = now
        try:
            st = os.stat(self.app_path)
        except OSError:
            return
        stamp = (st.st_mtime_ns, st.st_size)
        if stamp == self.app_stamp:
            return
        self.app_stamp = stamp
        try:
            with open(self.app_path, encoding="utf-8") as f:
                self.app = self._parse(f.read(), self.app_path)
            self.load_error = None
            self.files.clear()
            self._apply_settings()
            self.startup()
        except (TemplateError, OSError) as ex:                      # keep serving the old version
            self.load_error = str(ex)
            print("nyx: %s (still serving the previous version)" % ex, file=sys.stderr, flush=True)

    def startup(self):
        self.tables()
        schema = self.app.schema.replace("{auto_id}", self.db.pk)
        say = lambda text: print(text, file=sys.stderr, flush=True)
        for attempt in (0, 1):
            try:
                with self.db.schema_lock():
                    _declare(self.db, self.app.tables, say)         # <table> elements of the configuration
                    if schema.strip() and schema != self._schema_done:
                        self.db.script(schema)                      # plain SQL, if the app has any
                        self._schema_done = schema
                break
            except Exception:
                if attempt:
                    raise
                time.sleep(0.3)                                     # another worker is creating the same tables
        if self.app.shared:                                         # <shared_code>: functions every page can call
            scope = self.ns_type(self.base_ns, _w=lambda text: None)
            before = dict(scope)
            for code in self.app.shared:
                _run(code, scope)
            for key in scope:
                if key not in before or scope[key] is not before[key]:
                    self.base_ns[key] = scope[key]

    # -- the hooks of Site -----------------------------------------------------------------------------------------
    def has_layout(self):
        return "default" in self.app.layouts

    def has_jobs(self):
        return bool(self.app.jobs)

    def inside(self, name):
        app = self.app
        hit = app.partials.get(name) or app.layouts.get(name)
        if hit is None:
            raise TemplateError("%s: there is no partial or layout named %r (known: %s)" % (
                self.display, name, ", ".join(sorted(list(app.partials) + list(app.layouts))) or "none"))
        return hit

    def load(self, page):
        return page.code

    def special_page(self, name):
        if name == "_error.pyp":
            return self.app.error_pages.get("any")
        m = re.fullmatch(r"_(\d+)\.pyp", name)
        return self.app.error_pages.get(int(m.group(1))) if m else None

    def page_defaults(self, ns, page):
        app = self.app
        layout = getattr(page, "layout", "default")
        if layout in ("none", "", None) or layout not in app.layouts:
            layout = None
        ns["layout"] = layout
        ns["page_title"] = getattr(page, "title", "") or ""
        if self.short_names:
            ns["title"] = ns["page_title"]

    def source_for(self, filename):
        if self.app.aot_lines is not None and os.path.basename(filename) == AheadOfTime.PAGES_FILE:
            return (self.app.aot_lines, [], self.display)       # a page that was compiled at build time
        hit = self.app.sources.get(filename)
        return (hit[0], hit[1], hit[2]) if hit else None

    def _job_module(self, name):
        code = self.app.jobs.get(name)
        if code is None:
            raise ValueError("no background job named %r" % name)
        return _JobCode(self, code)

    # -- requests ----------------------------------------------------------------------------------------------------
    def serve_asset(self, req, address, data, ctype):
        etag = '"%s"' % hashlib.sha1(data).hexdigest()[:16]
        # a link with ?v=<hash of these bytes> can never show different content: cache it for a year
        named = req.query.get("v") == _version(data)
        headers = {"content-type": ctype + ("; charset=utf-8" if ctype.startswith(_TEXTY) else ""), "etag": etag,
                   "cache-control": "public, max-age=31536000, immutable" if named else "public, max-age=60"}
        if req.headers.get("if-none-match") == etag:
            return 304, {"etag": etag}, b""
        if len(data) >= 512 and self.gzip and "gzip" in req.headers.get("accept-encoding", "") and ctype.startswith(_TEXTY):
            return 200, dict(headers, **{"content-encoding": "gzip", "vary": "Accept-Encoding"}), gzip.compress(data, 6, mtime=0)
        return 200, headers, data

    def _handle(self, req):
        self._fresh()
        if self.load_error and self.debug:
            body = "<!doctype html><title>Error</title><body style='font:14px monospace;padding:1em'><h2 style='color:#b00'>" \
                   "The app file has an error</h2><pre>%s</pre><p>Fix it and reload: nyx picks up the change by itself. " \
                   "Until then the previous version keeps running.</p>" % _escape(self.load_error)
            return 500, {"content-type": "text/html; charset=utf-8"}, body.encode()
        if req.method in ("POST", "PUT", "PATCH", "DELETE") and not self.cross_origin and self.cross_site(req):
            return self.error_page(req, 403, "Cross-site request blocked")
        if self.metrics_address or self.health_address:
            hit = self.metrics_response(req)
            if hit:
                return hit
        app = self.app
        parts = [p for p in req.path.split("/") if p]
        method = "GET" if req.method == "HEAD" else req.method
        best, allowed = None, set()
        for route in app.routes:
            params = route.match(parts)
            if params is None:
                continue
            if method not in route.methods:
                allowed |= route.methods
                continue
            if best is None or route.rank < best[0].rank:
                best = (route, params)
        if best:
            return self.run_page(req, best[0], best[1])
        asset = app.assets.get("/" + "/".join(parts))
        if asset and req.method in ("GET", "HEAD"):
            req.route = "(assets)"
            return self.serve_asset(req, "/" + "/".join(parts), asset[0], asset[1])
        if allowed:
            return 405, {"allow": ", ".join(sorted(allowed | {"HEAD"} if "GET" in allowed else allowed)), "content-type": "text/plain"}, b"Method Not Allowed"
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
    kind, length = "stream", None                       # for the metrics: what it is, and how many bytes (if known)

    async def write(self, srv, reader, writer, req, status, headers, head_only, keep):
        raise NotImplementedError


class FileBody(_Body):
    """Part of a file, sent straight from disk (sendfile).  Big videos, downloads, Range requests."""
    kind = "file"

    def __init__(self, path, start, end):
        self.path, self.start, self.end = path, start, end
        self.length = end - start + 1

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
        with db.schema_lock():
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
    kind = "sse"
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
    kind = "websocket"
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
        req, metrics = None, site.metrics
        metrics.connections += 1
        metrics.connections_total += 1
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
                metrics.in_flight += 1
                started = time.perf_counter()
                try:
                    if self.pool is None:                       # --threads 0: run pages right here (fastest, may block)
                        status, hdrs, out = site.handle(req)
                    else:
                        status, hdrs, out = await loop.run_in_executor(self.pool, site.handle, req)
                except Exception:
                    traceback.print_exc()
                    status, hdrs, out = 500, {"content-type": "text/plain"}, b"Internal Server Error"
                metrics.in_flight -= 1
                metrics.record(method, status, time.perf_counter() - started, req.route, len(body),
                               len(out) if isinstance(out, (bytes, bytearray)) else (out.length or 0))
                req.cleanup()                                   # uploads the page did not .save() are deleted now
                if site.log:
                    print("%s %s %s %d" % (ip, method, target, status), flush=True)
                if isinstance(out, _Body):
                    metrics.streams[out.kind] += 1
                    try:
                        keep = await out.write(self, reader, writer, req, status, hdrs, method == "HEAD", keep)
                    finally:
                        metrics.streams[out.kind] -= 1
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
            metrics.connections -= 1
            if req is not None:
                req.cleanup()
            try:
                writer.close()
            except Exception:
                pass


async def _serve(site, sock, threads, ssl_ctx, bus=False, jobs=True):
    site.metrics.pid = os.getpid()                                      # (workers were forked: each has its own)
    for attempt in range(4):                                            # several processes may create the same tables at once
        try:
            site.startup()
            break
        except Exception:
            if attempt == 3:
                raise
            time.sleep(0.3 + 0.5 * (os.getpid() % 7) / 7)
    server = site.server = Server(site, threads)
    srv = await asyncio.start_server(server.connection, sock=sock, ssl=ssl_ctx, limit=65536, backlog=2048)
    stop, stop_jobs = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError, ValueError):
            pass
    bus_task = None
    watch_task = asyncio.ensure_future(site.metrics.watch())            # event loop delay + CPU, once per second
    publish_task = None
    if bus:
        site.hub.start_bus()
        bus_task = asyncio.ensure_future(site.hub.bus_loop(server))

        async def share_metrics():                                      # workers/servers show their numbers to each other
            while True:
                try:
                    await loop.run_in_executor(None, site.metrics.publish)
                except Exception:
                    pass
                await asyncio.sleep(5)
        publish_task = asyncio.ensure_future(share_metrics())
    if jobs and site.has_jobs():
        site.tables()
        site.jobs.start(stop_jobs)
    try:
        await stop.wait()
    finally:
        stop_jobs.set()
        watch_task.cancel()
        if publish_task:
            publish_task.cancel()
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


_STARTER_APP = """<application name="My first nyx app" version="1.0">

    <configuration>

        <!-- Uses PostgreSQL when DATABASE_URL is set and reachable, otherwise the SQLite file. -->
        <database postgres_url="${DATABASE_URL}" sqlite_file="app.db">

            <table name="notes">
                <column name="text"        type="text"      required="yes" />
                <column name="created_at"  type="timestamp" />
            </table>

        </database>

    </configuration>


    <stylesheet>
        body     { font: 16px/1.5 system-ui, sans-serif; margin: 0; }
        nav      { background: #222; padding: 0.6em 1em; }
        nav a    { color: white; margin-right: 1em; text-decoration: none; }
        main     { max-width: 40em; margin: 1.5em auto; padding: 0 1em; }
        .note    { border-bottom: 1px solid #ddd; padding: 0.4em 0; }
    </stylesheet>


    <script>
        document.addEventListener("submit", function (event) {
            var box = event.target.querySelector("[name=text]");
            if (box && !box.value.trim()) { event.preventDefault(); box.focus(); }
        });
    </script>


    <layout>
        <!doctype html>
        <html>
            <head>
                <meta charset="utf-8">
                <meta name="viewport" content="width=device-width, initial-scale=1">
                <title><show value="page_title or application_name" /></title>
                <include_stylesheet />
            </head>
            <body>
                <nav>
                    <a href="/">Notes</a>
                    <a href="/about">About</a>
                </nav>
                <main>
                    <show raw="page_content" />
                </main>
                <include_script />
            </body>
        </html>
    </layout>


    <page address="/" title="Notes">

        <logic>
            if request_method == "POST":
                text = form_fields.get("text", "").strip()
                if text:
                    database["notes"].add(text=text, created_at=time.time())
                redirect_to("/")

            notes = database["notes"].find(order_by="id DESC", limit=50)
        </logic>

        <content>
            <h1>Notes</h1>

            <form method="post">
                <input name="text" placeholder="Write something" autofocus>
                <button>Add</button>
            </form>

            <repeat for="note" in="notes">
                <div class="note"><show value="note.text" /></div>
            <when_empty />
                <p>Nothing here yet.</p>
            </repeat>
        </content>

    </page>


    <page address="/about" title="About">

        <content>
            <h1>About</h1>
            <p>This whole app is the single file you are looking at. Edit it and reload the page.</p>
        </content>

    </page>

</application>
"""


def _tls_context(a, site, embedded):
    """https from --certificate/--private-key, else from the app's tls_*_file settings, else from the certificate built into a binary."""
    embedded = embedded or {}
    if embedded.get("ca_bundle"):                                   # for connections the app makes to other servers
        folder = tempfile.mkdtemp(prefix="nyx-ca-")
        path = os.path.join(folder, "ca.pem")
        with open(path, "wb") as f:
            f.write(embedded["ca_bundle"])
        os.environ["SSL_CERT_FILE"] = path
        atexit.register(shutil.rmtree, folder, True)
    cert, key = a.certificate, a.private_key
    if not cert and isinstance(site, AppSite) and site.app.settings.get("tls_certificate_file") and not embedded.get("certificate"):
        base = os.path.dirname(os.path.abspath(site.app_path or "."))
        cert = os.path.join(base, site.app.settings["tls_certificate_file"])
        key = os.path.join(base, site.app.settings.get("tls_private_key_file", "")) if site.app.settings.get("tls_private_key_file") else None
    if cert:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(cert, key)
        return ctx
    if embedded.get("certificate"):                                 # the files only exist for the moment OpenSSL reads them
        folder = tempfile.mkdtemp(prefix="nyx-tls-")                # (a private folder: mode 700)
        try:
            paths = []
            for name in ("certificate", "private_key"):
                p = os.path.join(folder, name + ".pem")
                with open(p, "wb") as f:
                    f.write(embedded.get(name) or b"")
                os.chmod(p, 0o600)
                paths.append(p)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(paths[0], paths[1] if embedded.get("private_key") else None)
            return ctx
        finally:
            shutil.rmtree(folder, ignore_errors=True)
    return None


def _literal(data):
    """bytes -> Python source that gives the bytes back (compressed, base64, wrapped)."""
    text = base64.b64encode(zlib.compress(data, 9)).decode()
    rows = "\n".join('    "%s"' % text[i:i + 96] for i in range(0, len(text), 96))
    return "_unpack(\n%s\n)" % rows


def make_bundle(app_file, certificate=None, private_key=None, ca_bundle=None, app_text=None, with_pages=False):
    """-> the text of ONE python file: this nyx.py with the app (and optional TLS files) inside.  Used by --bundle and build.py.
    build.py passes app_text (the app without the code that compile_app turned into functions) and with_pages=True:
    the file then imports the module nyx_pages that sits next to it, which Nuitka compiles into the program."""
    if app_text is None:
        with open(app_file, encoding="utf-8") as f:
            text = f.read().replace("\r\n", "\n")
        parse_app(text, app_file)                                   # refuse to bundle an app with errors
    else:
        text = app_text
    with open(os.path.abspath(__file__), encoding="utf-8") as f:
        code = f.read()
    tail = 'if __name__ == "__main__":\n    sys.exit(main())'
    if tail not in code:
        raise ValueError("this copy of nyx.py has no standard ending, it cannot be bundled")
    parts = {"app": text.encode("utf-8")}
    for key, path in (("certificate", certificate), ("private_key", private_key), ("ca_bundle", ca_bundle)):
        if path:
            with open(path, "rb") as f:
                parts[key] = f.read()
    items = "".join('    "%s": %s,\n' % (k, _literal(v)) for k, v in parts.items())
    pages = '    import nyx_pages\n    EMBEDDED["pages"] = nyx_pages\n' if with_pages else ""
    embedded = ("_unpack = lambda text: zlib.decompress(base64.b64decode(text))\n\n"
                "EMBEDDED = {\n%s}\n\n\nif __name__ == \"__main__\":\n%s    sys.exit(main(embedded=EMBEDDED))" % (items, pages))
    return code.replace(tail, embedded)


def _bundle(app_file, output=None):
    try:
        out = make_bundle(app_file)
    except (ValueError, OSError, TemplateError) as ex:
        sys.stderr.write("%s\n" % ex)
        return 2
    target = output or os.path.splitext(app_file)[0] + ".py"
    with open(target, "w", encoding="utf-8") as f:
        f.write(out)
    print("wrote %s (%d KB)  -  run: python %s" % (target, len(out) // 1024, target))
    return 0


def find_app(folders=None):
    """The app to run or build when none is named: the only .nyx file in the current folder, else the only one next to
    this script.  Returns its path, or None when there is none; raises LookupError when a folder has more than one."""
    here = os.path.dirname(os.path.abspath(__file__))
    for folder in folders or [os.getcwd(), here]:
        found = sorted(n for n in os.listdir(folder) if n.endswith(".nyx") and os.path.isfile(os.path.join(folder, n)))
        if len(found) > 1:
            raise LookupError("more than one .nyx file in %s (%s): say which one" % (folder, ", ".join(found)))
        if found:
            path = os.path.join(folder, found[0])
            return os.path.relpath(path) if os.path.splitdrive(path)[0] == os.path.splitdrive(os.getcwd())[0] else path
    return None


def main(argv=None, embedded=None):
    ap = argparse.ArgumentParser(prog="nyx", description="One-file web framework (stdlib only).")
    ap.add_argument("site", nargs="?", default=None, help="an app file (app.nyx) or a folder with pages (default: the only .nyx file in this folder or next to nyx.py, else ./www)")
    ap.add_argument("--host", default="127.0.0.1", help="address to listen on (0.0.0.0 = all)")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--threads", type=int, default=min(32, (os.cpu_count() or 1) + 4), help="threads running pages (0 = on the event loop: fastest, but a slow page blocks all)")
    ap.add_argument("--workers", type=lambda v: (os.cpu_count() or 1) if v == "auto" else int(v), default=1,
                    help="processes (Linux/macOS), or 'auto' = one per core")
    ap.add_argument("--database", help="database: a sqlite file (default nyx.db) or postgres://user:pass@host/name  (or env NYX_DATABASE)")
    ap.add_argument("--message-bus", action=argparse.BooleanOptionalAction, default=None,
                    help="share published messages between workers/servers through the database (default: on with --workers > 1)")
    ap.add_argument("--certificate", help="TLS certificate file (with --private-key: serve HTTPS)")
    ap.add_argument("--private-key", help="TLS private key file")
    ap.add_argument("--db", dest="database", help=argparse.SUPPRESS)                  # the older spellings still work
    ap.add_argument("--bus", dest="message_bus", action=argparse.BooleanOptionalAction, default=None, help=argparse.SUPPRESS)
    ap.add_argument("--cert", dest="certificate", help=argparse.SUPPRESS)
    ap.add_argument("--key", dest="private_key", help=argparse.SUPPRESS)
    ap.add_argument("--no-tls", action="store_true", help="serve plain http even if the app has a certificate (behind a proxy)")
    ap.add_argument("--metrics-address", metavar="PATH", help="serve the runtime metrics as JSON here, e.g. /metrics")
    ap.add_argument("--health-address", metavar="PATH", help="serve a health check here, e.g. /health")
    ap.add_argument("--metrics-token", help="require this token for the metrics address")
    ap.add_argument("--debug", action=argparse.BooleanOptionalAction, default=None,
                    help="show errors in the browser (default: only when listening on localhost)")
    ap.add_argument("--log", action="store_true", help="print one line per request")
    ap.add_argument("--trust-proxy", action="store_true", help="believe X-Forwarded-For/-Proto (behind nginx/Caddy)")
    ap.add_argument("--allow-cross-origin", action="store_true", help="do not block POSTs that come from other sites")
    ap.add_argument("--max-body", type=int, default=None, help="largest request body in MB (forms, JSON; default 10)")
    ap.add_argument("--max-upload", type=int, default=None, help="largest multipart upload in MB (kept on disk, not in memory; default 1024)")
    ap.add_argument("--no-gzip", action="store_true", help="don't compress text responses")
    ap.add_argument("--flood", type=int, default=0, metavar="N", help="answer 429 above N requests per minute from one address (per worker)")
    ap.add_argument("--init", action="store_true", help="create SITE (name.nyx = one file, otherwise a folder) with a starter and exit")
    ap.add_argument("--bundle", metavar="APP.nyx", help="write one self-contained .py file (nyx + your app) and exit")
    ap.add_argument("-o", "--output", help="with --bundle: the file to write (default: APP.py)")
    ap.add_argument("--version", action="version", version="nyx " + __version__)
    a = ap.parse_args(argv)
    if a.bundle:
        return _bundle(a.bundle, a.output)
    if a.init:
        target = a.site or "www"
        if target.endswith(".nyx"):
            if os.path.exists(target):
                sys.stderr.write("%s already exists\n" % target)
                return 2
            with open(target, "w", encoding="utf-8") as f:
                f.write(_STARTER_APP)
            print("created %s  -  run: nyx.py %s" % (target, target))
            return 0
        os.makedirs(target, exist_ok=True)
        for name, text in _STARTER.items():
            p = os.path.join(target, name)
            if not os.path.exists(p):
                with open(p, "w", encoding="utf-8") as f:
                    f.write(text)
        print("created %s/  -  run: nyx.py %s" % (target, target))
        return 0
    target = a.site
    if embedded is None and target is None:
        try:
            target = find_app() or "www"
        except LookupError as ex:
            sys.stderr.write("%s\n" % ex)
            return 2
    if embedded is None and not os.path.exists(target):
        sys.stderr.write("nothing to serve at %r (create a starter with: nyx.py --init app.nyx)\n" % target)
        return 2
    debug = a.debug if a.debug is not None else a.host in ("127.0.0.1", "localhost", "::1")
    options = dict(debug=debug, trust_proxy=a.trust_proxy, log=a.log, cross_origin=a.allow_cross_origin,
                   max_body=a.max_body * 1024 * 1024 if a.max_body else None,
                   max_upload=a.max_upload * 1024 * 1024 if a.max_upload else None, gzip=not a.no_gzip, database=a.database)
    try:
        if embedded is not None:
            site = AppSite("app.nyx", text=embedded["app"].decode("utf-8") if isinstance(embedded["app"], bytes) else embedded["app"],
                           pages=embedded.get("pages"), **options)
        elif os.path.isfile(target):
            site = AppSite(target, **options)
        else:
            for k in ("max_body", "max_upload"):
                if options[k] is None:
                    del options[k]
            site = Site(target, **options)
    except TemplateError as ex:
        sys.stderr.write("%s\n" % ex)
        return 2
    site.flood_limit = a.flood
    site.metrics_address = a.metrics_address or site.metrics_address
    site.health_address = a.health_address or site.health_address
    site.metrics_token = a.metrics_token or site.metrics_token
    try:                                                # many connections need many file descriptors
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        resource.setrlimit(resource.RLIMIT_NOFILE, (min(hard, 65536) if hard != resource.RLIM_INFINITY else 65536, hard))
    except (ImportError, ValueError, OSError):
        pass
    ctx = None
    try:
        ctx = None if a.no_tls else _tls_context(a, site, embedded)
    except (OSError, ssl.SSLError, ValueError) as ex:
        sys.stderr.write("cannot set up https: %s\n" % ex)
        return 2
    sock = _listen(a.host, a.port)
    children = []
    if a.workers > 1 and hasattr(os, "fork"):
        try:                                                            # create the tables once, before the workers exist
            site.startup()
        except Exception as ex:
            sys.stderr.write("nyx: could not prepare the database: %s\n" % ex)
            return 2
        site.db.close_connection()                                      # no connection may be shared by the forked workers
        for _ in range(a.workers - 1):
            pid = os.fork()
            if pid == 0:
                children = None
                break
            children.append(pid)
    if children is not None:
        print("nyx %s serving %s on %s://%s:%d%s" % (__version__, site.display if isinstance(site, AppSite) else site.root, "https" if ctx else "http", a.host, a.port,
              "  (debug)" if debug else ""), flush=True)
    try:
        bus = a.message_bus if a.message_bus is not None else a.workers > 1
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
