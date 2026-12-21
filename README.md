# nyx

A web framework in **one Python file** (`nyx.py`, standard library only). A site is a folder: every `.pyp` file is a
page, every other file is served as it is. A page is a little Python on top and HTML below, with `{{ }}` for values.
It runs with normal Python or with [nython](https://github.com/baeumann/fancy_nython), so a server needs one binary and
one folder, no Docker, no `pip`.

Version 3 adds what bigger sites need, still in that one file: **accounts and roles, video streaming (Range requests),
big uploads, live updates (server-sent events and WebSockets), PostgreSQL, several workers or servers sharing one state,
a shared cache, rate limits and background jobs.** Two complete example sites show it: a Reddit-style forum and a
video site with live chat (`examples/`).

```console
$ nython nyx.py --init mysite        # or: python nyx.py --init mysite
$ nython nyx.py mysite               # http://127.0.0.1:8000
```

## A page

`www/index.pyp`:

```html
---
name = query.get("name", "world")
fruits = ["apple", "banana", "cherry"]
---
<h1>Hello {{ name }}!</h1>

<ul>
{% for f in fruits %}
  <li>{{ f | upper }}</li>
{% end %}
</ul>
```

* **Between the `---` lines** is plain Python. It runs first, its variables are available below. The block is optional.
* **`{{ expr }}`** prints a value, **HTML-escaped** (so `?name=<script>` is harmless). `None` prints nothing.
  `{{ x | safe }}` prints it unescaped.
* **`{% ... %}`** is Python control flow: `if / elif / else`, `for`, `while`, `with`, `try / except / finally`.
  Every block is closed with `{% end %}` (`endif`, `endfor`, … work too). `{% set x = 1 %}` assigns,
  `{% py any_statement %}` runs a statement.
* **`{# comment #}`**, and **`{% include "_card.pyp", item=row %}`** runs another file in the same scope.
* A tag alone on its line leaves no blank line in the output.
* **Filters**: `safe upper lower title trim length tojson default truncate join`, chained with `|`:
  `{{ text | trim | truncate(80) }}`. Add your own anywhere with `filters["money"] = lambda v: "%.2f €" % v`.
* Errors name the file and line of the page (in the browser while developing, see `--debug`).

## Layout

A file `www/_layout.pyp` wraps every page. `{{ content }}` is the page, `{{ title }}` what the page set:

```html
<!doctype html>
<title>{{ title or "my site" }}</title>
<nav><a href="/">Home</a> <a href="/about">About</a></nav>
{{ content }}
```

A page sets its title with `title = "About"` in its Python block. `layout = "_wide.pyp"` picks another layout,
`layout = None` turns it off (for JSON, feeds, fragments). Layouts can nest. Requests made by
[htmx](https://htmx.org) (`HX-Request`, not boosted) get the page **without** the layout, so partial updates just work.

## URLs

| file | URL |
|---|---|
| `www/index.pyp` | `/` |
| `www/about.pyp` | `/about` |
| `www/blog/index.pyp` | `/blog` |
| `www/users/[id].pyp` | `/users/42` → `params["id"] == "42"` |
| `www/shop/[cat]/[item].pyp` | `/shop/shoes/red` → `params["cat"]`, `params["item"]` |
| `www/docs/[...path].pyp` | `/docs/a/b/c` → `params["path"] == "a/b/c"` |
| `www/css/site.css`, any other file | served as it is, with `ETag` / `304` |
| `www/_layout.pyp`, anything starting with `_` or `.` | **private** |
| `www/_404.pyp`, `_500.pyp`, `_error.pyp` | your error pages (`error_status`, `error_message` are set) |

An exact name beats `[x]`, which beats `[...x]`. Pages have clean URLs only: `/about.pyp` is a 404.
`.py`, `.pyp`, `.db`, `.sqlite`, `.pem`, `.key`, `.env`, `.log` files are never served. Keep your database outside `www/`.

## What a page can use

| name | |
|---|---|
| `request` | `.method .path .headers .body .ip .https .host .json` (parsed JSON body, 400 if invalid), `.getlist("name")` |
| `method` | `"GET"`, `"POST"`, … |
| `query`, `form` | dicts: first value of each query-string / form field |
| `params` | route parameters from `[id]` file names |
| `files` | uploads from `multipart/form-data`, see Files and uploads |
| `cookies` | dict |
| `session` | a dict in a **signed cookie** (`session["user"] = 5`); keep it small (~4 KB) |
| `redirect(url, 302)` | go elsewhere |
| `abort(404, "message")` | stop with an error page |
| `send(body, content_type)`, `send_json(obj)` | replace the page with this body and stop |
| `header(name, value)`, `status(code)`, `cookie(name, value, max_age=…)` | `cookie(name, None)` deletes. HttpOnly + SameSite=Lax by default, `Secure` on HTTPS |
| `db` | sqlite or PostgreSQL: `db.query(sql, *args)` → list of dicts, `db.one(...)`, `db.value(...)`, `db.insert(table, **cols)` → new id, `db.run(...)` → rows changed, `db.execute(...)`, `db.script(sql)`, `with db.transaction():` |
| `e(x)`, `Raw(x)` | escape / mark as HTML |
| `title`, `layout`, `content` | see Layout |
| `user`, `auth`, `login_required()`, `require_role()` | accounts, see above |
| `send_file()`, `stream()`, `sse()`, `websocket()`, `publish()` | files, streaming, live updates |
| `cache`, `rate_limit()`, `jobs` | shared by all workers |
| `json`, `time`, `os`, `re` | already imported |

The database file is `nyx.db` in the working directory (`NYX_DB=/path/x.db` to change). Always pass values as `?`
parameters, never format them into the SQL string.

A complete guestbook page (`www/guestbook.pyp` in the repo):

```html
---
db.script("CREATE TABLE IF NOT EXISTS gb (id INTEGER PRIMARY KEY, name TEXT, msg TEXT)")
if method == "POST":
    db.execute("INSERT INTO gb (name, msg) VALUES (?, ?)", form["name"], form["msg"])
    redirect("/guestbook")
rows = db.query("SELECT * FROM gb ORDER BY id DESC")
---
<form method="post"><input name="name"> <input name="msg"> <button>Sign</button></form>
{% for r in rows %}
  <p><b>{{ r["name"] }}</b> {{ r["msg"] }}</p>
{% end %}
```

A JSON endpoint is just a page (`www/api/time.pyp`):

```html
---
send_json({"time": time.time(), "method": method, "query": query})
---
```

## Accounts

```html
---
if method == "POST":
    try:
        auth.register(form["username"], form["password"], form.get("email"))
        auth.login(form["username"], form["password"])      # sets the session
        redirect("/")
    except ValueError as ex:                                   # "That username is taken", "Password: at least 8 characters"
        error = str(ex)
---
```

| | |
|---|---|
| `user` | the logged-in user: a dict `id username email role created`, or `None` |
| `auth.register(username, password, email=None, role="user")` | creates the user (ValueError with a readable message if invalid) |
| `auth.login(username, password)` | the user, or `None`. Limited to 10 tries per 5 minutes per address and name |
| `auth.logout()`, `auth.set_password(id, pw)`, `auth.set_role(id, role)`, `auth.get(id)` | |
| `login_required()` | browsers go to `/login?next=...`, other clients get 401 |
| `require_role("admin")` | 403 for everybody else |

Passwords are hashed with scrypt (salt per user, constant-time compare). Unknown names cost the same time as wrong
passwords. Users live in the table `nyx_users`; extra profile data goes in your own tables. A login lasts 30 days.
Logging out removes the cookie's login, but a copied cookie stays valid until it expires (sessions are stateless, which is
what lets many servers share them: give all of them the same `NYX_SECRET`). Email verification, password reset mails and
OAuth are not included.

## Files, video and big uploads

* **Static files** support `Range` requests, so `<video>` and `<audio>` can seek. Files up to 1 MB are cached in memory,
  bigger ones are sent straight from disk (`sendfile`), never loaded into memory. Text files (html, css, js, json, svg…)
  are gzip-compressed when the browser accepts it (`--no-gzip` to turn off).
* **`send_file(path, content_type=None, download_name=None)`** does the same for a file your page picks, for example
  after checking a login. The file can live outside the site folder:

```html
---
login_required()
send_file("/data/videos/%d.mp4" % int(params["id"]))
---
```

* **Uploads**: `files["video"]` is an `Upload` with `.filename`, `.safe_name` (safe to use in a path), `.type`, `.size`,
  `.save(path)`, `.open()` and `.data`. A multipart body above 1 MB is received into a temporary file in constant memory
  (limit `--max-upload`, default 1024 MB), `.save()` then moves it. Temporary files are deleted after the request.
* **`stream(generator)`** sends output while it is produced (exports, long reports). It runs outside the page threads.

## Live updates

Two ways to push data to browsers, both through a **publish/subscribe** channel:

```html
---
# comment.pyp (POST): tell everybody who watches this post
publish("post:%s" % params["id"], {"user": user["username"], "text": form["text"]})
---
```

* **Server-sent events** (one way, simplest): a page with `sse("post:42")` becomes an event stream. In the browser:
  `new EventSource("/events/42").onmessage = e => show(JSON.parse(e.data))`. Several channels: `sse("a", "b")`, the
  event name is then the channel.
* **WebSockets** (two way, chat, games):

```html
---
def on_open(ws):
    ws.subscribe("room")                 # receive everything published to "room"
def on_message(ws, text):                # text is str, or bytes for binary messages
    if ws.user:
        publish("room", {"user": ws.user["username"], "text": text[:300]})
websocket(on_open=on_open, on_message=on_message)
---
```

  `ws.send(x)` (str, bytes or any JSON value), `ws.close()`, `ws.subscribe(...)`, `ws.unsubscribe(...)`, `ws.user`,
  `ws.session`, `ws.request`, `ws.data` (a dict for your own per-connection state). Everything before `websocket(...)`
  is a normal page: check the login there. Connections from other websites are refused (`--allow-cross-origin` allows
  them), pings keep idle connections alive, clients that cannot keep up are dropped.
* **No thread is used while a connection waits.** Your callbacks run in the page threads only when a message arrives.
  Measured on this sandbox: 8,000 open event streams used 154 MB and 5 threads, and one `publish()` reached all of them
  in 0.23 s.
* Not included: message history/replay after a reconnect (store messages in your database if you need them),
  `Last-Event-ID`, WebSocket compression.

## Database, cache, rate limits, jobs

`db` works on **sqlite** (default, file `nyx.db`) and on **PostgreSQL**: `--db postgres://user:pass@host/name` (or
`NYX_DB`). The PostgreSQL driver is not part of Python: `pip install "psycopg[binary]"` (nython installs it on demand).
Use the same code for both:

```python
db.script("CREATE TABLE IF NOT EXISTS posts (id %s, title VARCHAR(200))" % db.pk)   # db.pk: the right auto id column
pid = db.insert("posts", title="Hello")                 # -> the new id (needs an `id` column)
rows = db.query("SELECT * FROM posts WHERE title = ?", "Hello")    # ? placeholders on both
db.run("UPDATE posts SET title = ? WHERE id = ?", "Hi", pid)       # -> rows changed
```

`db.execute()` returns the new id on sqlite but the row count on PostgreSQL (unless the SQL has `RETURNING`): use
`db.insert` for ids. Keep SQL plain (`VARCHAR(n)` for indexed text, `ON CONFLICT` for upserts, no sqlite-only functions)
and it runs on both. Connections are per thread and reconnect once if the server went away; with PostgreSQL keep
`--threads` times `--workers` below the server's `max_connections`.

| | |
|---|---|
| `cache.set(key, value, ttl=60)`, `cache.get(key)`, `cache.delete(key)` | JSON values, kept in the database, **shared by all workers and servers** |
| `cache.remember(key, ttl, fn)` | the cached value, or `fn()` stored for `ttl` seconds |
| `rate_limit(key, limit, per=60)` | raises 429 (with `Retry-After`) after `limit` calls per `per` seconds, counted across all workers: `rate_limit("post:%d" % user["id"], 10, 600)` |
| `--flood N` | cheap per-address limit of N requests per minute in each worker, for the whole server |
| `jobs.enqueue("send_mail", to=addr)` | runs `def run(to):` from `_jobs/send_mail.py` in a background thread of the server: kept in the database, retried 5 times with growing delays, survives restarts |

## Several workers and several servers

* `--workers N` (or `auto` = one per core, Linux/macOS) starts N processes that share the port. Sessions (signed
  cookies) work in all of them, `cache`, `rate_limit`, accounts and jobs live in the database, and **`publish()` reaches
  clients on every worker**: with more than one worker the messages go through the table `nyx_events`, every worker
  reads new rows within 0.1 s, and everybody sees them in the same order.
* **Several machines**: point all of them at one PostgreSQL, give them the same `NYX_SECRET`, switch the message bus on
  with `--bus`, and put a load balancer in front. A WebSocket or event stream stays on the machine it connected to, so
  no sticky sessions are needed. Caddy:

```
example.com {
    reverse_proxy 10.0.0.11:8080 10.0.0.12:8080 10.0.0.13:8080
}
```

  (run each with `nython nyx.py /srv/site --port 8080 --trust-proxy --db postgres://...`). Windows has no `--workers`:
  start several instances on different ports behind the proxy.
* Put videos and other large files on disk that all servers can reach (or on object storage and redirect to it).

## Examples

* `examples/reddit`: boards, posts, threaded comments, votes, user pages, hot/new front page (cached for 10 s),
  live new comments through SSE, login and sign-up, rate limits. About 330 lines in total, works on sqlite and PostgreSQL.
* `examples/tube`: upload (streamed to disk), watch page with seeking, view counts, **live chat per video over
  WebSockets** for logged-in users.

```console
$ python nyx.py examples/reddit        # then open http://127.0.0.1:8000
$ python nyx.py examples/tube --max-upload 4096
```

## What this is not

nyx 3 removes the technical blockers for a Reddit- or YouTube-like site, it does not make one run at their size.
One process serves about 10,000 simple pages per second on a small machine and holds thousands of idle live
connections, and with several workers and a PostgreSQL behind a load balancer you can go well past a single box. But:

* **Video**: nyx stores and streams the file you upload as it is. There is no transcoding to several qualities,
  no adaptive streaming (HLS/DASH), no thumbnails, and no CDN. Run ffmpeg as a [job](#database-cache-rate-limits-jobs),
  and put a CDN (or Caddy/nginx with caching) in front of `/v/…` for real audiences: the bandwidth of one server is the
  limit, not the framework.
* **Feeds at very large scale** need search, sharding, queues and caching layers that are outside a framework.
* Message history, notifications, moderation tools, e-mail sending and spam control are yours to build.

## Safe by default

* Everything printed with `{{ }}` is escaped.
* **Cross-site form posts are blocked automatically.** For `POST/PUT/PATCH/DELETE` the server checks the browser's
  `Sec-Fetch-Site` / `Origin` headers against the host and answers 403 otherwise. So there are **no CSRF tokens to
  write**. Requests without those headers (curl, scripts) pass, since they carry no browser cookies of someone else.
  Use `--allow-cross-origin` if another site is meant to post to you (a public API).
* Sessions are signed (HMAC), cookies are HttpOnly + SameSite=Lax.
* Private files (`_*`, `.*`, source and key files) are never served, `..` paths are rejected.

## Running it

```console
$ nython nyx.py [SITE] [--host 0.0.0.0] [--port 8000]
                [--cert cert.pem --key key.pem]      # HTTPS
                [--threads N]  [--workers N|auto]  [--db sqlite-file-or-postgres://...]  [--bus | --no-bus]
                [--debug | --no-debug] [--log] [--trust-proxy] [--allow-cross-origin]
                [--max-body MB] [--max-upload MB] [--no-gzip] [--flood N]
```

* **Debug**: errors with the template line are shown in the browser, but only when listening on localhost (the
  default) unless you say `--debug`. On a public address you get a plain 500 page.
* **HTTPS**: `--cert` and `--key`. Behind Caddy or nginx instead, use `--trust-proxy` so `request.ip` and
  `request.https` come from `X-Forwarded-For/-Proto`.
* **Sessions** are signed with a secret from `NYX_SECRET`, or from `.nyx_secret` in the working directory
  (created on first start, keep it private). Change it to log everybody out.
* **systemd**: see the nython README; run `nython nyx.py /srv/site --port 8080`. SIGTERM stops it cleanly (with the
  folder build of nython).

## How fast, and what to pick

The server is plain `asyncio` with keep-alive and pipelining; templates are compiled once to Python code objects (and
recompiled when the file changes); static files up to 1 MB are cached in memory (with their gzip version), bigger
ones are sent from disk.

Measured on a 2-core sandbox with the load generator running on the same cores (`tests/bench.py`, 32 connections,
Python 3.13, `--threads 0`), requests per second:

| | demo home page (layout + loop + if) | JSON endpoint | static css |
|---|---|---|---|
| nyx 3.0 | 11,700 | 14,500 | 21,100 |

With the default thread pool (`min(32, cpus + 4)` threads) a page costs about two thirds of that speed, but a slow page
(a long query, `time.sleep`) no longer blocks everybody. For quick pages (templates, small sqlite queries) use
**`--threads 0`**: pages then run on the event loop. Then put `--workers N` (one process per core, Linux/macOS) in front
of the blocking risk: other workers keep answering. These numbers are from a tiny machine with an equally slow client,
treat them as a rough guide and measure your own pages.

## Limits (read this)

* One Python process uses one core (`--workers` for more). With `--threads 0`, page code that waits (a slow query)
  also holds up live connections; leave the thread pool on when pages talk to a database over the network.
* In `{{ }}` the `|` is the filter operator, so write `{{ (a | b) }}` for a bitwise or. A `}}` inside a string in a
  tag ends the tag; write `{{ "}" + "}" }}` or build the string in the Python block.
* The session lives in the cookie, which means it can be read (not changed) by the user. Don't put secrets in it.
* Forms and JSON bodies are read fully into memory (`--max-body`, default 10 MB); only multipart uploads go to disk.
* HTTP/1.1 only (no HTTP/2 or HTTP/3: Caddy/nginx in front add them). Dynamic pages are gzip-compressed with a fast
  level; for big sites let the proxy do it.
* A client that sends a body very slowly can hold a connection (and a temp file) open until the 30 s idle timeout
  passes after each chunk; a proxy in front with its own timeouts is the usual protection.
* Page code is trusted code: anybody who can write into the site folder can run Python as your server user.
* Tested here: Linux, with sqlite and PostgreSQL 16, through Python 3.13 and the nython source; 8,000 simultaneous event
  streams; 6 MB uploads and a 5 MB video over HTTP and HTTPS. **Not tested by me**: Windows and macOS (the GitHub
  workflow runs the tests there), uploads of many GB, several physical servers, MySQL (not supported).

## Building

There is nothing to build: `nyx.py` is the program, and nython (one binary, no Python installed) runs it. Put
`nython` and `nyx.py` plus your site folder on the server and start it, for example from systemd:
`ExecStart=/usr/local/bin/nython /srv/nyx.py /srv/site --port 8080`.

I did not make a standalone `nyx` binary on purpose: a compiled binary only contains the Python modules it was built
with, so a page doing `import random` or `import csv` could fail. nython bundles the standard library and installs
other packages on demand, which is what pages need.

`.github/workflows/test.yml` runs the tests on Linux, macOS and Windows with a normal Python, and again through the
latest nython release on all three.

## Tests

```console
$ python tests/test_nyx.py                 # template compiler + a real server over HTTP (25 tests)
$ python tests/test_scale.py               # Range, gzip, uploads, SSE, WebSockets, accounts, jobs, workers (35 tests)
$ python tests/test_examples.py            # the two example sites end to end (8 tests)
$ NYX_TEST_PG=postgresql://user:pw@host/db python tests/test_scale.py    # the same on PostgreSQL
$ NYX_RUN="nython" python tests/test_nyx.py    # any of them through nython
$ python tests/bench.py http://127.0.0.1:8000/ 5 32
```

## Coming from nyx 2.x

Pages keep working unchanged. Differences: `db.execute()` returns the row count (not the new id) on PostgreSQL, so use
`db.insert()` for ids; uploads over 1 MB are on disk (use `.save()` or `.open()`, `.data` still works but reads the
whole file); the headers `X-Frame-Options: SAMEORIGIN` and `Referrer-Policy` are now sent (override them with
`header(...)`); text responses are gzip-compressed.

## Coming from nyx 1.x

2.0 is a breaking change. `<?py ?>` / `<?= ?>` became `{% %}` / `{{ }}`, the Python part moved to the `---` block,
`GET`/`POST`/`FILES`/`COOKIES` became `query`/`form`/`files`/`cookies`, `json_out` became `send_json`, `echo`,
`csrf_field` and `csrf_check` are gone (CSRF is automatic), `users.pyp` with `path_info` became `users/[id].pyp`,
and `_header.pyp` / `_footer.pyp` became one `_layout.pyp`.

MIT licensed.
