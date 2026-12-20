# nyx

A web framework in **one Python file** (`nyx.py`, standard library only). A site is a folder: every `.pyp` file is a
page, every other file is served as it is. A page is a little Python on top and HTML below, with `{{ }}` for values.
It runs with normal Python or with [nython](https://github.com/baeumann/fancy_nython), so a server needs one binary and
one folder, no Docker, no `pip`.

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
| `files` | uploads from `multipart/form-data`: `files["f"].filename .type .data .size .save(path)` |
| `cookies` | dict |
| `session` | a dict in a **signed cookie** (`session["user"] = 5`); keep it small (~4 KB) |
| `redirect(url, 302)` | go elsewhere |
| `abort(404, "message")` | stop with an error page |
| `send(body, content_type)`, `send_json(obj)` | replace the page with this body and stop |
| `header(name, value)`, `status(code)`, `cookie(name, value, max_age=…)` | `cookie(name, None)` deletes. HttpOnly + SameSite=Lax by default, `Secure` on HTTPS |
| `db` | sqlite: `db.query(sql, *args)` → list of dicts, `db.one(...)`, `db.value(...)`, `db.execute(...)` → last id, `db.script(sql)`, `with db.transaction():` |
| `e(x)`, `Raw(x)` | escape / mark as HTML |
| `title`, `layout`, `content` | see Layout |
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
                [--threads N]  [--workers N]
                [--debug | --no-debug] [--log] [--trust-proxy] [--allow-cross-origin] [--max-body MB]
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
recompiled when the file changes); static files are cached in memory (≤ 1 MB each).

Measured on a 2-core sandbox with the load generator running on the same cores (`tests/bench.py`, 32 connections,
Python 3.13, `--threads 0`), requests per second:

| | demo home page (layout + loop + if) | JSON endpoint | static css |
|---|---|---|---|
| nyx 2.0 | 9,900 | 14,400 | 16,200 |

With the default thread pool (`min(32, cpus + 4)` threads) a page costs about two thirds of that speed, but a slow page
(a long query, `time.sleep`) no longer blocks everybody. For quick pages (templates, small sqlite queries) use
**`--threads 0`**: pages then run on the event loop. Then put `--workers N` (one process per core, Linux/macOS) in front
of the blocking risk: other workers keep answering. These numbers are from a tiny machine with an equally slow client,
treat them as a rough guide and measure your own pages.

## Limits (read this)

* One Python process serves with one core per worker; this is for small and medium sites, not for a CDN.
* In `{{ }}` the `|` is the filter operator, so write `{{ (a | b) }}` for a bitwise or. A `}}` inside a string in a
  tag ends the tag; write `{{ "}" + "}" }}` or build the string in the Python block.
* The session lives in the cookie, which means it can be read (not changed) by the user. Don't put secrets in it.
* No streaming responses and no websockets; request bodies are read fully (`--max-body`, default 10 MB).
* HTTP/1.1 only. No gzip: let Caddy/nginx compress.
* Page code is trusted code: anybody who can write into the site folder can run Python as your server user.
* Not tested: Windows (the code avoids POSIX-only parts except `--workers`), very large uploads, thousands of
  simultaneous connections.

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
$ NYX_RUN="nython" python tests/test_nyx.py    # the same, through nython
$ python tests/bench.py http://127.0.0.1:8000/ 5 32
```

## Coming from nyx 1.x

2.0 is a breaking change. `<?py ?>` / `<?= ?>` became `{% %}` / `{{ }}`, the Python part moved to the `---` block,
`GET`/`POST`/`FILES`/`COOKIES` became `query`/`form`/`files`/`cookies`, `json_out` became `send_json`, `echo`,
`csrf_field` and `csrf_check` are gone (CSRF is automatic), `users.pyp` with `path_info` became `users/[id].pyp`,
and `_header.pyp` / `_footer.pyp` became one `_layout.pyp`.

MIT licensed.
