# nyx

A web framework in **one Python file** (`nyx.py`, standard library only), and a web app in **one file** too.

* **While you build**: `python nyx.py app.nyx`. One readable file with the pages, CSS, JavaScript, database layout and
  settings of your app. Save, reload the browser, done. No build step.
* **When you ship**: `python build.py app.nyx` turns framework, app and https certificates into **one native program**
  (compiled with Nuitka). Nobody can edit the app on the server, and it starts without Python.
* **Always on**: [runtime metrics](#runtime-metrics) (requests per second, latency, errors, memory, database...) that
  cost about one microsecond per request, available to your app as `runtime_metrics` and to monitoring tools at `/metrics`.
* **Database handled for you**: PostgreSQL when it is there, a SQLite file when it is not. Tables are declared in the
  app file; you read and write with `database["notes"].add(...)`.

It runs with normal Python or with [nython](https://github.com/baeumann/fancy_nython). Older sites made of a folder of
`.pyp` pages still work and are described [further down](#a-page-folder-sites).

Version 3 added what bigger sites need: **accounts and roles, video streaming (Range requests), big uploads, live updates
(server-sent events and WebSockets), PostgreSQL, several workers or servers sharing one state, a shared cache, rate limits
and background jobs.** Version 3.1 adds the single-file apps, the native build, the metrics and the managed database.

```console
$ python nyx.py --init app.nyx       # a small starter app
$ python nyx.py app.nyx              # http://127.0.0.1:8000
$ python nyx.py                      # the same: a project has one app, so the only .nyx file here is the one
$ python build.py app.nyx            # dist/app, one native program
$ python build.py                    # the same: builds the only .nyx file here, no name needed
```

## One file: `.nyx` apps

An app is XML-like text with long names and blank lines between the parts. Python and HTML are written as they are
(no `&lt;` escaping), CSS and JavaScript sit in the same file. A complete small app (`nyx.py --init app.nyx` writes a slightly longer one):

```xml
<application name="My first nyx app" version="1.0">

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
        body { font: 16px/1.5 system-ui, sans-serif; }
    </stylesheet>


    <layout>
        <!doctype html>
        <html>
            <head><title><show value="page_title or application_name" /></title><include_stylesheet /></head>
            <body><show raw="page_content" /><include_script /></body>
        </html>
    </layout>


    <page address="/" title="Notes">

        <logic>
            if request_method == "POST":
                database["notes"].add(text=form_fields["text"], created_at=time.time())
                redirect_to("/")

            notes = database["notes"].find(order_by="id DESC", limit=50)
        </logic>

        <content>
            <form method="post"><input name="text"> <button>Add</button></form>

            <repeat for="note" in="notes">
                <p><show value="note.text" /></p>
            <when_empty />
                <p>Nothing here yet.</p>
            </repeat>
        </content>

    </page>

</application>
```

### The parts of a file

`<configuration>` must come first. Everything else can be in any order; several `<stylesheet>` / `<script>` parts are
joined (and served as `/assets/app.css` and `/assets/app.js`, linked automatically). The link carries the version of the content (`/assets/app.css?v=821f471843`); such a link is cached by the browser for a year, and a changed stylesheet gets a new address, so a visitor loads the stylesheet once instead of again every minute.

| Part | What it is |
|---|---|
| `<configuration>` | settings and the database (see below) |
| `<database_schema>` | plain SQL run at start, if you prefer SQL to `<table>` (`{auto_id}` is the right id column for the database) |
| `<shared_code>` | Python functions every page can call |
| `<stylesheet>`, `<script>` | CSS and JavaScript of the whole app |
| `<layout name="...">` | the frame around a page (`name` defaults to `default`); `<show raw="page_content" />` marks the place of the page |
| `<partial name="...">` | a piece of HTML you include with `<include partial="name" key="expression" />` |
| `<page address="/users/{user_id}">` | a page: `<logic>` (Python) and `<content>` (HTML). Attributes: `methods="GET POST"` (default), `title`, `layout="name"` or `"none"`, `requires_login="yes"`, `requires_role="admin"` |
| `<action address="...">` | like a page, only `<logic>`; it answers itself (`respond_with_json(...)`, `redirect_to(...)`) |
| `<error_page status="404">` | the page shown for an error (`status="any"` for all others) |
| `<live_connection address="...">` | a WebSocket: `<when_opened>`, `<when_message_received>`, `<when_closed>` with the variables `connection` and `message` |
| `<event_stream address="..." channel="expression" />` | server-sent events for everybody who is subscribed to the channel |
| `<background_job name="...">` | work done in the background, started with `background_jobs.add("name", key=value)`; the values are variables inside |
| `<asset address="/robots.txt">` | a small file served as it is (`encoding="base64"` for binary) |

Addresses: `/users/{user_id}` matches one part (read it with `route_parameters["user_id"]`), `/files/{path...}` matches
the rest. `/users/me` wins over `/users/{user_id}`. A page that exists only for POST answers a GET with 405.

### Tags inside `<content>`, `<layout>` and `<partial>`

Values are written as attributes, and **content only reads**: a name, `note.title`, `items[0]`, a comparison, `a and not b`,
a call of a function from `<shared_code>` (`shout(name)`). Everything that computes, loops or builds something belongs in
`<logic>` or `<shared_code>`; nyx refuses a lambda, a comprehension, an assignment inside an expression or a name that
starts with an underscore here, and says in which line (`app.nyx:41: <show value="..."> only reads values; a list
comprehension is a small program.  Do that in <logic> ...`). There is no `<set>` tag for the same reason: work out the
value in `<logic>` and show it.

| Tag | Does |
|---|---|
| `<show value="expression" />` | prints the value, **escaped** |
| `<show raw="expression" />` | prints it as it is (only for HTML you trust) |
| `<if condition="...">` ... `<otherwise_if condition="..." />` ... `<otherwise />` ... `</if>` | choices |
| `<repeat for="item" in="items">` ... `<when_empty />` ... `</repeat>` | loop, with an optional text for "no items" (`for="a, b"` unpacks pairs) |
| `<include partial="name" key="expression" />` | a partial; the attributes are its variables |
| `<comment>` ... `</comment>` | never sent to the browser |
| `<include_stylesheet />`, `<include_script />` | where the app CSS/JS are linked (left out: nyx adds them before `</head>` / `</body>`) |

Mistakes are reported with the line in the app file: `app.nyx:41: </if> closes nothing`, and a Python error in a page shows
the line of your `.nyx` file in the browser (in debug mode).

### Names you can use in a page

`request`, `request_method`, `route_parameters`, `query_parameters`, `form_fields`, `uploaded_files`, `current_user`,
`database`, `accounts`, `shared_cache`, `background_jobs`, `runtime_metrics`, `publish_message(channel, data)`,
`limit_requests(key, limit, per_seconds)`, `require_login()`, `redirect_to(address)`, `stop_with_error(status, text)`,
`respond_with_text/json/file/stream(...)`, `server_sent_events(channel)`, `open_websocket(...)`, `set_header`,
`set_status`, `set_cookie`, `escape_html`, `page_title`, `page_content`, `application_name`. A `.nyx` app knows **only these
spelled-out names**; the abbreviations of the folder sites (`db`, `cache`, `auth`, `user`, `abort`, `query`, `form`, ...) do
not exist there, so they are free for your own variables, and a mistake says the new name (`name 'db' is not defined (in a
.nyx app it is called database)`). Database rows allow `row.title` as well as `row["title"]`.

### The database, handled for you

nyx opens the database, decides which one to use, creates the tables, adds columns that are new and gives your code one
object, `database`. The configuration is the first thing in the file:

```xml
<configuration>

    <database postgres_url="${DATABASE_URL}" sqlite_file="app.db" require_postgres="no">

        <table name="posts">
            <column name="title"    type="short_text" length="200" required="yes" />
            <column name="body"     type="text" />
            <column name="score"    type="whole_number" default="0" />
            <column name="created"  type="timestamp" />
            <index columns="created" />
        </table>

    </database>

</configuration>
```

* **Which database**: the command line (`--database`) or `NYX_DATABASE` first, then `postgres_url` (`${NAME}` is replaced by the
  environment variable, so passwords stay out of the file), and **if PostgreSQL is not configured or not reachable, the
  SQLite file** is used instead, with a clear message in the log (no password in it) and a *degraded* entry in `/health`.
  Say `require_postgres="yes"` if the app should refuse to start without it. The PostgreSQL driver is optional:
  `pip install "psycopg[binary]"`.
* **Tables** (`<table>`) get an `id` column by itself. Types: `text`, `short_text` (`length`, default 255),
  `whole_number`, `big_number`, `decimal`, `yes_no`, `timestamp` (seconds since 1970, like `time.time()`). Column options:
  `required`, `default`, `unique`. `<index columns="a, b" unique="yes" />`.
* **When the file changes**, new tables and new columns are added at the next start. Nothing is ever deleted or changed:
  removing a column from the file leaves the data alone.
* **In your code**:

```python
notes = database["notes"]                                  # or database.table("notes")
note_id = notes.add(text="Hello")                          # -> the new id
notes.find(order_by="id DESC", limit=20)                   # all rows        notes.find(author="ann")  filters
notes.find_one(author="ann")    notes.get(7)    notes.count(author="ann")    notes.exists(author="ann")
notes.update(7, text="Changed")   notes.remove(7)          # -> True when a row was changed / removed
```

Column and table names are checked (a typo gives `table notes has no column 'tittle'`), values are always passed as
parameters, so nothing you put in is ever part of the SQL. For everything else there is plain SQL with `?` placeholders that
works on both databases: `database.find_all(sql, ...)`, `find_one`, `find_value`, `insert_row`, `change_rows`,
`run_script`, and `with database.in_transaction():`.

## Runtime metrics

nyx counts what happens in every process, always, with almost no cost: the counting for one request is a few additions on
the event loop (no locks, no allocation), about **1 microsecond** (measured: 1.1 µs, a request costs 50-100 µs). The work of
percentiles, memory and CPU is done only when somebody asks.

What is measured: requests (total, per second, in flight, by status class and method), latency (average, p50, p95, p99,
slowest; p-values are the upper edge of a bucket: 1, 2, 5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000 ms), the busiest
addresses (by pattern such as `/users/{user_id}`, never by the visitor's input), bytes, open connections and live streams
(SSE, WebSocket, files), **event loop delay** (how late the server wakes up: the first sign of a page that blocks),
waiting requests, database queries (count, average time, slow queries over 250 ms, errors, ping), cache hits, jobs
waiting or failed, and the system: memory, CPU, threads, open files, load average, free disk.

**In your code**:

```python
runtime_metrics.current()            # everything as one dictionary
runtime_metrics.requests_per_second  # the last 10 seconds
runtime_metrics.history(60)          # per second: {"requests": [...], "errors": [...], "average_ms": [...]}
runtime_metrics.routes(10)           # the busiest addresses
runtime_metrics.health()             # {"status": "ok" | "degraded" | "failing", "reasons": [...]}
runtime_metrics.cluster()            # the sum over all workers (and servers sharing a PostgreSQL)
```

**For monitoring tools**: switch the addresses on in `<configuration>` (or `--metrics-address /metrics --health-address /health`):

```xml
<setting name="metrics_address" value="/metrics" />      <!-- JSON; ?format=prometheus; ?show=history; ?show=cluster -->
<setting name="health_address"  value="/health" />      <!-- 200 for ok and degraded, 503 for failing -->
<setting name="metrics_token"   value="long-secret" />  <!-- optional: Authorization: Bearer ... or ?token=... -->
```

*Health* is **degraded** (the app still serves) when PostgreSQL was wanted but SQLite is used, the database answers slowly,
the event loop was blocked for 250 ms, more than 5% of the last minute's requests failed, requests wait for a free
thread, p95 is above 2.5 s, the disk is nearly full, or background jobs failed for good; it is **failing** when the database
does not answer. With `--workers N` every worker shares its numbers through the database every 5 seconds, `cluster()`
and `/metrics?show=cluster` add them up.

`examples/metrics_dashboard.nyx` is a live dashboard built on it: tiles, a 60 second chart, the busiest addresses, a health
badge and a traffic generator (~120 lines of Python and HTML plus the page design). Start it, press *Start*, watch.

## Using nyx in a project: `get_nyx.py`

A project that is built on nyx does not need a copy of the framework in its repository. Put the one small file
`get_nyx.py` next to your `.nyx` file and let it fetch the rest:

```console
$ python -c "import urllib.request as u; u.urlretrieve('https://raw.githubusercontent.com/baeumann/nyx/main/get_nyx.py', 'get_nyx.py')"
$ python get_nyx.py                   # downloads nyx.py and build.py, and updates get_nyx.py itself
$ python nyx.py                       # run the app      (python build.py builds it)
```

Every run is a **forced download**: all three files are fetched again and replace what is there, and it says what changed
(`nyx.py: updated 3.2.0 -> 3.3.0`). Nothing is replaced unless all downloads and checks worked. `nyx.lock` (created on the
first run) holds `repo`, `ref` (branch, tag or commit) and an optional `min_version`; `python get_nyx.py --pin` pins
the commit and a hash for each file, `--ref v3` switches the branch or tag, and `--check` verifies the files without
network. Commit `get_nyx.py` and `nyx.lock`; put `nyx.py` and `build.py` in `.gitignore`. A private repository needs a
token in `NYX_TOKEN`. CI runs `python get_nyx.py` as its first step.

## One native program

```console
$ pip install nuitka                          # and a C compiler; Linux also: apt install patchelf
$ python build.py                              # a project folder with one .nyx file: that is the app -> dist/<name>
$ python build.py examples/forum.nyx          # -> dist/forum (one file, no Python needed to run it)
$ python build.py examples/forum.nyx --self-signed myshop.example.com
$ python build.py app.nyx --certificate server.pem --private-key server.key --name shop
$ ./dist/shop --port 443
```

A nyx project has one app, so `nyx.py` and `build.py` need no file name: they take the only `.nyx` file in the current folder, or else the only one next to the script; with two they ask you to name one.

`build.py` (readable top to bottom, six numbered steps) checks the tools and your app, collects the certificates, writes
framework + app + certificates into one Python file, compiles it with Nuitka, puts the result into `dist/` and **starts it
once to test it** (over https, comparing the certificate it serves with the one you gave).

* **Altering it**: the program has no `.nyx` file and no Python source next to it, the app is compiled in and is not
  re-read. The pages are compiled too: before Nuitka runs, `build.py` turns every page, layout, partial, job and live
  connection into a Python function (`nyx.compile_app`), so the text of your pages is **not in the program at all**,
  not even compressed, and nothing of the app is translated when the program starts. That stops casual changes. Someone with enough skill can still take strings out of any program or replace the
  whole file, so give the program its own system user and make the folder read-only as well.
* **https is built in**: pass `--certificate` and `--private-key` (or `--self-signed HOST` for tests), or name them in
  the app (`tls_certificate_file`, `tls_private_key_file` in `<configuration>`, relative to the app file). The program then
  serves https by itself; `--no-tls` switches that off behind a proxy that does https. The certificate and key are stored
  compressed in the program and exist as files only for the moment OpenSSL reads them (in a private folder). A key inside a
  program can be dug out by a determined person: for high value keys keep them outside and use a proxy. **A certificate
  runs out** (Let's Encrypt after 90 days, others after one or two years) and the one in the program does not renew itself:
  build a new version before it does. For public sites with short-lived certificates, Caddy in front (`--no-tls`) is the
  easier way; the built-in certificate is for internal servers, appliances and long-lived certificates. **Trusted
  authorities** (for connections your app makes to other servers) are taken from the build computer and built in too
  (`--ca-bundle FILE`, `--no-ca-bundle`).
* **What the program is, and is not, faster at** (measured on the 2-core sandbox, forum example, `--threads 0`,
  3 runs of 4 seconds, the load generator shares the two cores): the program is **not faster than `python nyx.py`**,
  it is about 25% slower (8,200 against 11,000 requests per second for a template page, 6,200 against 7,400 for the cached
  front page). Compiling the pages ahead of time makes no difference to that (+3% for a page, within the noise).
  The reason is not the page code: Nuitka's program runs on a `libpython` that is slower than the `python3` program
  (this machine's Python is built with profile-guided optimisation, BOLT and full link-time optimisation; the shared
  library inside the Nuitka program is probably not, and compiled code cannot be inlined into it). A loop of plain bytecode runs 34% slower inside a Nuitka
  program than in `python3`, with no nyx involved. A static `libpython` (Nuitka's
  `--static-libpython=yes`, which needs a Python that ships `libpython3.x.a`) may do better; this machine has none, so
  that is untested: measure on the machine you build on. So the reasons to build are **delivery** (one file, no Python, no
  source to edit on the server, certificates inside, nothing of the pages readable), not speed. For more speed use
  `--workers`, `--threads 0` and caching (`shared_cache.remember`). Start takes 0.4 s against 0.1 s.
* **Pages that cannot be compiled** stay as text in the program and are translated when it starts (the build says
  which): code that calls `globals()`, `locals()`, `eval()`, `exec()` or `dir()` at the top of a page, `import *`,
  `:=` at the top level, `match`. Everything else is rewritten so that each variable of a page is looked up in the page's
  namespace exactly as before (`tests/test_app_format.py`, class `AheadOfTime`, runs page code both ways and compares).
  `--no-compile-pages` keeps all page text in the program, for finding problems.
* **Measure it on your own computer**: `python benchmark.py examples/forum.nyx --build` builds the native program and
  then runs the app both ways (`python nyx.py` and the program), side by side, each with its own empty database, with
  the same load on every address, several times in turns. It prints requests per second and how long a request took
  (median and 99th percentile) and the difference in percent. With a program you built already:
  `python benchmark.py examples/forum.nyx --native dist/forum`. `--paths`, `--seconds`, `--runs`, `--connections`,
  `--load-processes` (more processes that send requests, on a computer with many cores), `--threads`, `--workers`,
  `--runner nython` (to measure nython instead of Python) and `--json FILE` change what is measured. The forum
  example is filled with posts and comments first, so its pages have something to show. The load generator is Python
  too and runs on the same computer: close other programs and run it twice.
* **Same options as always**: `--port`, `--host`, `--workers`, `--database`, `--log`, `--metrics-address`...
* **A native program runs only on the kind of computer that built it.** `.github/workflows/build.yml` builds Linux, macOS
  and Windows versions on GitHub (tag `v*` or run it by hand) and keeps them as downloads.
* **Options**: `--lto` (a few percent faster, a longer build), `--folder` (a folder instead of one file: starts faster),
  `--jobs N`, `--no-test`, `--keep-build-files`. PostgreSQL works in the program when `psycopg` was installed on the build
  computer (the build includes it then).
* `python nyx.py --bundle app.nyx` makes **one Python file** (nyx + app, compressed) that runs with any Python or nython:
  the middle way when you do not want to compile.

Use `python nyx.py app.nyx` while you develop. A Nuitka build takes minutes, a restart of the Python version takes no time
at all.

## A page (folder sites)

The older way: a folder where every `.pyp` file is a page. Everything below this line is about folder sites; the database,
cache, jobs, accounts, live updates and workers work the same in `.nyx` apps.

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

The database file is `nyx.db` in the working directory (`NYX_DATABASE=/path/x.db` to change). Always pass values as `?`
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

`db` works on **sqlite** (default, file `nyx.db`) and on **PostgreSQL**: `--database postgres://user:pass@host/name` (or
`NYX_DATABASE`). The PostgreSQL driver is not part of Python: `pip install "psycopg[binary]"` (nython installs it on demand).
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
  with `--message-bus`, and put a load balancer in front. A WebSocket or event stream stays on the machine it connected to, so
  no sticky sessions are needed. Caddy:

```
example.com {
    reverse_proxy 10.0.0.11:8080 10.0.0.12:8080 10.0.0.13:8080
}
```

  (run each with `nython nyx.py /srv/site --port 8080 --trust-proxy --database postgres://...`). Windows has no `--workers`:
  start several instances on different ports behind the proxy.
* Put videos and other large files on disk that all servers can reach (or on object storage and redirect to it).

## Examples

All of them are single `.nyx` files in `examples/`.

* `forum.nyx` ("Corkboard"): boards, posts, threaded comments, votes, user pages, hot/new front page (cached for 10 s),
  live new comments through server-sent events, accounts, rate limits. Works on SQLite and on PostgreSQL.
* `video_site.nyx` ("Reelhouse"): upload (streamed to disk), watch page with seeking, view counts, **live chat per video
  over WebSockets** for logged-in users.
* `metrics_dashboard.nyx` ("Pulse"): the [runtime metrics](#runtime-metrics) live, with a traffic generator.

```console
$ python nyx.py examples/forum.nyx             # then open http://127.0.0.1:8000
$ python nyx.py examples/video_site.nyx        # videos are kept in ./video-data (or $VIDEO_DATA)
$ python nyx.py examples/metrics_dashboard.nyx
```

The names (Corkboard, Reelhouse, Pulse) and designs are made up for these examples.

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
$ nython nyx.py [APP.nyx | SITE-FOLDER] [--host 0.0.0.0] [--port 8000]
                [--certificate cert.pem --private-key key.pem] [--no-tls]      # HTTPS
                [--metrics-address /metrics] [--health-address /health] [--metrics-token T]
                [--bundle APP.nyx [-o out.py]]       # one Python file with the app inside
                [--threads N]  [--workers N|auto]  [--database sqlite-file-or-postgres://...]  [--message-bus | --no-message-bus]
                [--debug | --no-debug] [--log] [--trust-proxy] [--allow-cross-origin]
                [--max-body MB] [--max-upload MB] [--no-gzip] [--flood N]
```

Without a name, nyx runs the only `.nyx` file in the folder, or `./www`.

* **Debug**: errors with the template line are shown in the browser, but only when listening on localhost (the
  default) unless you say `--debug`. On a public address you get a plain 500 page.
* **HTTPS**: `--certificate` and `--private-key`. Behind Caddy or nginx instead, use `--trust-proxy` so `request.ip` and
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

See [One native program](#one-native-program). `python build.py app.nyx` is the whole build. For development there is
nothing to build: `nyx.py` is the program, and nython (one binary, no Python installed) can run it.

`.github/workflows/test.yml` runs the tests on Linux, macOS and Windows with a normal Python, once on PostgreSQL and again
through the latest nython release. `build.yml` builds the example apps into native programs on all three systems.

## Tests

```console
$ python tests/test_nyx.py                 # template compiler + a real server over HTTP (25 tests)
$ python tests/test_scale.py               # Range, gzip, uploads, SSE, WebSockets, accounts, jobs, workers (35 tests)
$ python tests/test_examples.py            # the forum and the video site end to end (8 tests)
$ python tests/test_app_format.py          # .nyx format, errors, database, metrics, bundling, ahead-of-time pages (48 tests)
$ NYX_TEST_PG=postgresql://user:pw@host/db python tests/test_scale.py    # the same on PostgreSQL
$ NYX_AOT_SELFTEST=1 python tests/test_app_format.py    # the same, with every page compiled ahead of time (as in a built program)
$ NYX_RUN="nython" python tests/test_nyx.py    # any of them through nython
$ python tests/bench.py http://127.0.0.1:8000/ 5 32
```

## Coming from nyx 3.2

`.nyx` apps got stricter and plainer (folder sites with `.pyp` pages are not affected):

* **Content only reads.** `<set>` is gone, and `<show>`, `<if>`, `<repeat>`, `<include>` refuse lambdas, comprehensions,
  assignments inside expressions and names starting with `_`. Move the computation into `<logic>` or `<shared_code>`.
* **Only the spelled-out names.** `db` -> `database`, `cache` -> `shared_cache`, `jobs` -> `background_jobs`,
  `publish` -> `publish_message`, `rate_limit` -> `limit_requests`, `e` -> `escape_html`, `abort` -> `stop_with_error`,
  `send` / `send_json` / `send_file` / `stream` -> `respond_with_text` / `_json` / `_file` / `_stream`, `sse` ->
  `server_sent_events`, `websocket` -> `open_websocket`, `header` / `status` / `cookie` -> `set_header` / `set_status` /
  `set_cookie`, `user` -> `current_user`, `auth` -> `accounts`, `login_required` -> `require_login`, `redirect` ->
  `redirect_to`, `method` -> `request_method`, `query` -> `query_parameters`, `form` -> `form_fields`, `files` ->
  `uploaded_files`, `params` -> `route_parameters`, `title` / `content` -> `page_title` / `page_content`. An error says
  the new name.
* **Command line**: `--database` (was `--db`), `--message-bus` (`--bus`), `--certificate` (`--cert`), `--private-key`
  (`--key`), environment `NYX_DATABASE` (`NYX_DB`). The old spellings still work. In Python, `Site(..., database=...)`.

## Coming from nyx 3.0

Nothing breaks. New: `.nyx` apps, `build.py`, metrics, `database[...]`, the SQLite fallback for a PostgreSQL that is not
reachable (it used to be an error: see the log and `/health`), `--max-body` / `--max-upload` defaults now come from the app's
settings. Rows are `Row` objects (a dict that also allows `row.title`). The example folders `examples/reddit` and
`examples/tube` became `examples/forum.nyx` and `examples/video_site.nyx`.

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
