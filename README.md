# nyx

A web framework in **one Python file** (`nyx.py`, standard library only), written like PHP: you put `.pyp` files in a
folder and every file is a URL. A page is HTML with Python in it. It runs with normal Python or with
[nython](https://github.com/baeumann/fancy_nython), so a server needs one binary and one folder, no Docker, no `pip`.

```console
$ nython nyx.py --init mysite        # or: python nyx.py --init mysite
$ nython nyx.py mysite               # http://127.0.0.1:8000
```

## A page

`www/index.pyp`:

```html
<?py name = GET.get("name", "world") ?>
<h1>Hello <?= name ?></h1>

<ul>
<?py for i in range(3): ?>
  <li>item <?= i ?></li>
<?py end ?>
</ul>
```

* `<?= expr ?>` prints the value, **HTML-escaped** (so `?name=<script>` is harmless). `None` prints nothing.
  Use `<?= Raw(html) ?>` for text that already is HTML.
* `<?py code ?>` runs Python. A block that **ends with a line ending in `:`** stays open until a `<?py end ?>`;
  `else:`, `elif x:`, `except E:`, `finally:` continue it. A block that is complete in itself needs no `end`:

  ```html
  <?py
  rows = db.query("SELECT * FROM posts")
  for r in rows:
      echo("<li>", e(r["title"]), "</li>")
  ?>
  ```
* The newline right after `?>` is not printed (like PHP), so loops don't leave blank lines.
* `<?xml ...?>` is plain text, only `<?py` and `<?=` are code. Don't write `?>` inside a Python string.
* Start a multi-line block on the line after `<?py`.
* Errors name the template line (in the browser while developing, see `--debug`).

## URLs

| file | URL |
|---|---|
| `www/index.pyp` | `/` |
| `www/about.pyp` | `/about` (and `/about.pyp`) |
| `www/blog/index.pyp` | `/blog` |
| `www/users.pyp` | `/users` and `/users/42` (`request.path_info == "/42"`) |
| `www/css/site.css`, any other file | served as it is, with `ETag`/`304` |
| `www/_header.pyp`, anything starting with `_` or `.` | **private**, only for `include()` |
| `www/_404.pyp`, `_500.pyp`, `_error.pyp` | your error pages (`error_status`, `error_message` are set) |

`.py`, `.db`, `.sqlite`, `.pem`, `.key`, `.env`, `.log` files are never served. Keep your database outside `www/`.
A `_404.pyp` that calls `status(200)` works as a front controller for your own routing.

## What a page can use

| name | |
|---|---|
| `request` | `.method .path .path_info .query_string .headers .body .ip .https .host .json()`; `.query`/`.form` hold lists |
| `GET`, `POST` | dicts: first value of each query/form field |
| `FILES` | uploaded files from `multipart/form-data`: `FILES["f"].filename .type .data .size .save(path)` |
| `COOKIES` | dict |
| `session` | a dict in a **signed cookie** (`session["user"] = 5`); keep it small (~4 KB) |
| `echo(*parts)` | print text unescaped |
| `include("_header.pyp")` | run another file **in the same scope** (variables are shared, like PHP) |
| `redirect(url, 302)` | |
| `abort(404, "message")` | stop with an error page |
| `send(body, content_type)` / `json_out(obj)` | replace the page with this body and stop |
| `header(name, value)`, `status(code)`, `cookie(name, value, max_age=...)` | `cookie(name, None)` deletes. HttpOnly + SameSite=Lax by default, `Secure` on HTTPS |
| `csrf_field()` / `csrf_check()` | put `<?= csrf_field() ?>` in a form, call `csrf_check()` on POST (403 otherwise) |
| `db` | sqlite: `db.query(sql, *args)` → list of dicts, `db.one(...)`, `db.value(...)`, `db.execute(...)` → last id, `db.script(sql)`, `with db.transaction():` |
| `e(x)`, `Raw(x)` | escape / mark as HTML |

The database file is `nyx.db` in the working directory (`NYX_DB=/path/x.db` to change). Always pass values as `?`
parameters, never format them into the SQL string.

A guestbook page, complete (see `www/guestbook.pyp`):

```html
<?py
db.script("CREATE TABLE IF NOT EXISTS gb (id INTEGER PRIMARY KEY, name TEXT, msg TEXT)")
if request.method == "POST":
    csrf_check()
    db.execute("INSERT INTO gb (name, msg) VALUES (?, ?)", POST["name"], POST["msg"])
    redirect("/guestbook")
?>
<form method="post"><?= csrf_field() ?> <input name="name"> <input name="msg"> <button>Sign</button></form>
<?py for r in db.query("SELECT * FROM gb ORDER BY id DESC"): ?>
  <p><b><?= r["name"] ?></b> <?= r["msg"] ?></p>
<?py end ?>
```

## Running it

```console
$ nython nyx.py [SITE] [--host 0.0.0.0] [--port 8000]
                [--cert cert.pem --key key.pem]      # HTTPS
                [--threads N]  [--workers N]
                [--debug | --no-debug] [--log] [--trust-proxy] [--max-body MB]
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
Python 3.13), requests per second:

| | page with a 10-item loop | static css | 404 |
|---|---|---|---|
| `--threads 0` | 14,100 | 16,800 | 9,400 |
| `--threads 8` (default is `min(32, cpus + 4)`) | 4,700 | 6,500 | 2,700 |

Pages run in a thread pool by default so that a slow page (a long query, `time.sleep`) doesn't block everybody.
Handing each request to a thread costs about two thirds of the speed, so for pages that are quick (templates, small
sqlite queries) use **`--threads 0`**: pages then run on the event loop. Then put `--workers N` (one process per core,
Linux/macOS) in front of the blocking risk: other workers keep answering. These numbers are from a tiny machine
with an equally slow client, treat them as a rough guide and measure your own pages.

## Limits (read this)

* One Python process serves with one core per worker; this is for small and medium sites, not for a CDN.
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
$ python tests/test_nyx.py                 # template compiler + a real server over HTTP (26 tests)
$ NYX_RUN="nython" python tests/test_nyx.py    # the same, through nython
$ python tests/bench.py http://127.0.0.1:8000/ 5 32
```

MIT licensed.
