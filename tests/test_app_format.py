#!/usr/bin/env python3
"""Tests of the single-file .nyx apps: the format and its error messages, routing, layouts, CSS/JS, live connections,
jobs, reload, bundling, the managed database (configuration, SQLite fallback, Table API) and the runtime metrics.
    python tests/test_app_format.py        (NYX_RUN / NYX_TEST_PG work like in test_scale.py)"""
import gzip, http.client, json, os, re, shutil, subprocess, sys, tempfile, textwrap, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, ROOT)
import nyx
from test_scale import free_port, sse_events, sse_open, start, ws_open, ws_recv, ws_send   # noqa: E402

APP = r'''
<application name="Test shop" version="1.0">

    <configuration>
        <setting name="metrics_address" value="/metrics" />
        <setting name="health_address" value="/health" />
        <setting name="login_page" value="/sign-in" />

        <database sqlite_file="shop.db">
            <table name="items">
                <column name="name"   type="short_text" length="50" required="yes" />
                <column name="price"  type="decimal" default="0" />
                <column name="active" type="yes_no" default="yes" />
                <index columns="name" unique="yes" />
            </table>
        </database>
    </configuration>


    <shared_code>
        def shout(text):
            return text.upper() + "!"
    </shared_code>


    <stylesheet>
        body { color: #123456; }
    </stylesheet>

    <stylesheet>
        h1 { margin: 0; }
    </stylesheet>

    <script>
        window.shop = "ready";
    </script>


    <layout>
        <!doctype html>
        <html><head><title><show value="page_title or application_name" /></title></head>
        <body><nav>menu</nav><show raw="page_content" /></body></html>
    </layout>

    <layout name="plain">
        <main><show raw="page_content" /></main>
    </layout>

    <partial name="badge">
        <b class="badge"><show value="label" /></b>
    </partial>


    <page address="/" title="Home">
        <logic>
            names = ["tea", "<coffee>", "milk"]
            total = len(names) * 2
        </logic>
        <content>
            <h1>Home</h1>
            <comment>this never reaches the browser</comment>
            <repeat for="name" in="names">
                <li><show value="name" /> <include partial="badge" label="shout(name)" /></li>
            <when_empty />
                <p>nothing</p>
            </repeat>
            <repeat for="x" in="[]">
                <i>x</i>
            <when_empty />
                <p id="empty">no items</p>
            </repeat>
            <if condition="total == 7">seven
            <otherwise_if condition="total == 6" />six
            <otherwise />other
            </if>
            <show raw="'<em>raw</em>'" />
        </content>
    </page>

    <page address="/plain" layout="plain"><content>plain page</content></page>
    <page address="/bare" layout="none"><content>bare</content></page>

    <page address="/users/me"><content>me page</content></page>
    <page address="/users/{user_id}"><content>user <show value="route_parameters['user_id']" /></content></page>
    <page address="/files/{path...}" layout="none"><content>path=<show value="route_parameters['path']" /></content></page>

    <page address="/form" methods="POST" layout="none"><content>posted <show value="form_fields.get('a', '')" /></content></page>

    <page address="/secret" requires_login="yes" layout="none"><content>secret</content></page>
    <page address="/admin" requires_role="admin" layout="none"><content>admin</content></page>

    <page address="/boom"><logic>
        value = 1
        value = value / 0
    </logic></page>

    <action address="/api/items" methods="GET POST">
        <logic>
            items = database["items"]
            if request_method == "POST":
                new_id = items.add(name=form_fields["name"], price=float(form_fields.get("price", "0")))
                respond_with_json({"id": new_id}, 201)
            respond_with_json({"items": items.find(order_by="name"), "count": items.count()})
        </logic>
    </action>

    <action address="/queue" methods="POST">
        <logic>
            background_jobs.add("write_note", text=form_fields["text"])
            respond_with_text("queued")
        </logic>
    </action>

    <background_job name="write_note">
        <logic>
            with open(os.path.join(os.getcwd(), "note.out"), "a", encoding="utf-8") as handle:
                handle.write(text + "\n")
        </logic>
    </background_job>

    <event_stream address="/events/{room}" channel="'room:' + route_parameters['room']" />

    <action address="/say/{room}" methods="POST">
        <logic>
            publish_message("room:" + route_parameters["room"], {"text": form_fields["text"]})
            respond_with_text("ok")
        </logic>
    </action>

    <live_connection address="/echo">
        <logic>
            greeting = "hello"
        </logic>
        <when_opened>
            connection.send({"greeting": greeting})
        </when_opened>
        <when_message_received>
            connection.send({"echo": message})
        </when_message_received>
    </live_connection>

    <error_page status="404"><content>custom 404 for <show value="request.path" /></content></error_page>

    <asset address="/robots.txt" type="text/plain">
        User-agent: *
        Disallow: /private
    </asset>

</application>
'''


def error_of(text):
    try:
        nyx.parse_app(textwrap.dedent(text), "bad.nyx")
    except nyx.TemplateError as ex:
        return str(ex)
    raise AssertionError("expected a TemplateError")


class Format(unittest.TestCase):
    """The parser and its messages (no server)."""

    def test_good_app_parses(self):
        app = nyx.parse_app(APP, "shop.nyx")
        self.assertEqual((app.name, app.version), ("Test shop", "1.0"))
        self.assertIn("/assets/app.css", app.assets)
        self.assertIn("body { color: #123456; }", app.css)
        self.assertIn("h1 { margin: 0; }", app.css)                  # several <stylesheet> parts are joined
        self.assertEqual(sorted(app.layouts), ["default", "plain"])
        self.assertEqual([t["name"] for t in app.tables], ["items"])

    def test_errors_say_the_line(self):
        self.assertIn("bad.nyx:1: the file must start with <application", error_of("<page></page>"))
        self.assertIn("never closed", error_of('<application name="x">\n<page address="/">\n<content>hi</content>\n</application>'))
        self.assertIn("bad.nyx:3: <banana> is not allowed inside <application>",
                      error_of('<application name="x">\n\n<banana>\n</banana></application>'))
        self.assertIn('bad.nyx:2: <show> needs exactly one of value=', error_of(
            '<application name="x"><page address="/">\n<content><show /></content></page></application>'))
        self.assertIn("bad.nyx:4: <otherwise /> only works inside <if>", error_of(
            '<application name="x"><page address="/">\n<content>\n\n<otherwise />\n</content></page></application>'))
        self.assertIn("bad.nyx:3: </if> closes nothing", error_of(
            '<application name="x"><page address="/">\n<content>\n</if></content></page></application>'))
        self.assertIn('bad.nyx:3: <if> is opened here but never closed', error_of(
            '<application name="x"><page address="/">\n<content>\n<if condition="1">x</content></page></application>'))
        self.assertIn('needs address="/something"', error_of('<application name="x"><page><content>x</content></page></application>'))
        self.assertIn("bad address part", error_of('<application name="x"><page address="/a/{b"><content>x</content></page></application>'))

    def test_content_only_reads_values(self):
        def content(inner):
            return error_of('<application name="x"><page address="/">\n<content>%s</content></page></application>' % inner)
        self.assertIn("<set> does not exist any more", content('<set name="total" value="1" />'))
        self.assertIn('"total"', content('<set name="total" value="1" />'))
        self.assertIn("a lambda is a small program", content('<show value="(lambda: 1)()" />'))
        self.assertIn("list comprehension", content('<repeat for="n" in="[a for a in b]">x</repeat>'))
        self.assertIn("generator expression", content('<if condition="any(a for a in b)">x</if>'))
        self.assertIn("assignment inside an expression", content('<show value="(n := 3)" />'))
        self.assertIn("'__class__' is internal", content('<show value="x.__class__" />'))
        self.assertIn("'_secret' is internal", content('<show value="_secret" />'))
        self.assertIn("<include value", content('<include partial="p" value="[a for a in b]" />'))
        self.assertIn("in <logic>", content('<show value="(lambda: 1)()" />'))
        self.assertIn("bad.nyx:2:", content('<show value="(lambda: 1)()" />'))
        def parses(inner):
            nyx.parse_app('<application name="x"><page address="/">\n<content>%s</content></page></application>' % inner, "ok.nyx")
        for fine in ('<show value="notes[0].title" />', '<if condition="a and not b or c == 1">x</if>',
                     '<show value="shout(name)" />', '<show value="count + 1" />', '<show value="\'a\' if x else \'b\'" />'):
            parses(fine)

    def test_python_errors_point_into_the_app_file(self):
        message = error_of('<application name="x">\n<page address="/">\n<logic>\n    x = (1 +\n</logic>\n</page></application>')
        self.assertRegex(message, r"bad\.nyx:\d+:")

    def test_configuration_rules(self):
        self.assertIn("belongs at the very start", error_of(
            '<application name="x"><shared_code>x = 1</shared_code><configuration></configuration></application>'))
        self.assertIn("unknown setting", error_of(
            '<application name="x"><configuration><setting name="speed" value="9" /></configuration></application>'))
        self.assertIn("is not one of", error_of(
            '<application name="x"><configuration><database><table name="t"><column name="a" type="banana" /></table></database>'
            '</configuration></application>'))
        self.assertIn("no attribute 'nope'", error_of(
            '<application name="x"><configuration><database nope="1"></database></configuration></application>'))
        self.assertIn('"id" is added for you', error_of(
            '<application name="x"><configuration><database><table name="t"><column name="id" type="text" /></table></database>'
            '</configuration></application>'))


SHORT_NAMES_APP = """<application name="Names" version="1">
    <page address="/long" layout="none"><logic>
        number = database.find_value("SELECT 41 + 1")
        escaped = escape_html("<b>")
        set_header("x-test", "long")
    </logic><content><show value="number" /> <show value="escaped" /> <show value="request_method" /> <show value="page_title" /></content></page>
    <page address="/short" layout="none"><logic>
        rows = db.find_all("SELECT 1")
    </logic><content>never</content></page>
    <page address="/short-user" layout="none"><logic>
        name = user
    </logic><content>never</content></page>
    <page address="/own-names" layout="none"><logic>
        query = "mine"
        status = 7
        user = "me"
    </logic><content><show value="query" /> <show value="status" /> <show value="user" /></content></page>
</application>
"""


class ShortNames(unittest.TestCase):
    """A .nyx app knows only the spelled-out names; the folder sites keep the short ones."""
    def test_short_names_are_not_there_and_the_message_says_the_new_name(self):
        site = nyx.AppSite("names.nyx", text=SHORT_NAMES_APP, database=os.path.join(tempfile.mkdtemp(prefix="nyx-names-"), "n.db"))
        for short in nyx.SHORT_NAMES:
            if short in ("title", "content"):
                continue
            self.assertNotIn(short, site.base_ns, short)

    def test_every_short_name_has_a_long_one_that_exists(self):
        site = nyx.AppSite("names.nyx", text=SHORT_NAMES_APP, database=os.path.join(tempfile.mkdtemp(prefix="nyx-names-"), "n.db"))
        for long_name in nyx.SHORT_NAMES.values():
            self.assertTrue(long_name in site.base_ns or long_name in ("request_method", "query_parameters", "form_fields",
                            "uploaded_files", "route_parameters", "page_title", "page_content", "current_user", "accounts",
                            "stop_with_error", "respond_with_text", "respond_with_json", "respond_with_file",
                            "respond_with_stream", "server_sent_events", "open_websocket", "set_header", "set_status",
                            "set_cookie", "require_login", "redirect_to"), long_name)


class ShortNamesServed(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="nyx-names-")
        cls.path = os.path.join(cls.tmp, "names.nyx")
        with open(cls.path, "w", encoding="utf-8") as f:
            f.write(SHORT_NAMES_APP)
        cls.port = free_port()
        cls.proc = start(cls.path, cls.port, "--threads", "2", env={"NYX_SECRET": "x"})

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(5)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def get(self, path):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        c.request("GET", path)
        r = c.getresponse()
        data = r.read().decode("utf-8", "replace")
        c.close()
        return r, data

    def test_the_long_names_work(self):
        r, d = self.get("/long")
        self.assertEqual(r.status, 200, d)
        self.assertIn("42 &amp;lt;b&amp;gt; GET", d)
        self.assertEqual(r.getheader("x-test"), "long")

    def test_a_short_name_is_an_error_that_names_the_new_one(self):
        r, d = self.get("/short")
        self.assertEqual(r.status, 500)
        self.assertIn("name &#x27;db&#x27; is not defined", d)
        self.assertIn("in a .nyx app it is called database", d)
        r, d = self.get("/short-user")
        self.assertIn("in a .nyx app it is called current_user", d)

    def test_an_app_may_use_those_words_for_its_own_variables(self):
        r, d = self.get("/own-names")
        self.assertEqual((r.status, d.strip()), (200, "mine 7 me"))


class CommandLine(unittest.TestCase):
    def test_options_are_spelled_out_and_the_old_ones_still_work(self):
        help_text = subprocess.run([sys.executable, os.path.join(ROOT, "nyx.py"), "--help"], capture_output=True, text=True).stdout
        for word in ("--database", "--message-bus", "--certificate", "--private-key"):
            self.assertIn(word, help_text)
        for word in ("--db ", "--bus", "--cert ", "--key "):
            self.assertNotIn(word, help_text)
        parser_run = subprocess.run([sys.executable, "-c", "import sys; sys.argv=['nyx']; import nyx; print(nyx.SHORT_NAMES['db'])"],
                                    capture_output=True, text=True, cwd=ROOT)
        self.assertEqual(parser_run.stdout.strip(), "database")
        tmp = tempfile.mkdtemp(prefix="nyx-cli-")
        try:
            for flag in ("--db", "--database"):
                port = free_port()
                proc = start(os.path.join(ROOT, "examples", "forum.nyx"), port, flag, os.path.join(tmp, flag.strip("-") + ".db"))
                try:
                    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    c.request("GET", "/login")
                    self.assertEqual(c.getresponse().status, 200, flag)
                finally:
                    proc.terminate()
                    proc.wait(5)
                self.assertTrue(os.path.exists(os.path.join(tmp, flag.strip("-") + ".db")), flag)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class Served(unittest.TestCase):
    app_text = APP
    extra = ()

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="nyx-app-")
        cls.path = os.path.join(cls.tmp, "shop.nyx")
        with open(cls.path, "w", encoding="utf-8") as f:
            f.write(cls.app_text)
        cls.port = free_port()
        cls.proc = start(cls.path, cls.port, "--threads", "4", *cls.extra, env={"NYX_SECRET": "x"})

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(5)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def get(self, path, method="GET", body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        data = r.read()
        c.close()
        return r, data.decode("utf-8", "replace")

    def post(self, path, fields):
        import urllib.parse
        return self.get(path, "POST", urllib.parse.urlencode(fields), {"Content-Type": "application/x-www-form-urlencoded"})


class Pages(Served):
    def test_home_page_tags(self):
        r, d = self.get("/")
        self.assertEqual(r.status, 200)
        self.assertIn("<title>Home</title>", d)
        self.assertIn("<nav>menu</nav>", d)                          # the default layout
        css = re.search(r'<link rel="stylesheet" href="(/assets/app\.css\?v=[0-9a-f]{10})">', d)   # added automatically
        js = re.search(r'<script src="(/assets/app\.js\?v=[0-9a-f]{10})" defer></script>', d)
        self.assertTrue(css and js, d)
        for link, plain in ((css.group(1), "/assets/app.css"), (js.group(1), "/assets/app.js")):
            r, _ = self.get(link)                                    # a link that names its version is cached for a year
            self.assertIn("immutable", r.getheader("Cache-Control"))
            r, _ = self.get(plain)                                   # the plain address is not
            self.assertEqual(r.getheader("Cache-Control"), "public, max-age=60")
            r, _ = self.get(plain + "?v=0000000000")                 # a wrong version is not trusted
            self.assertEqual(r.getheader("Cache-Control"), "public, max-age=60")
        self.assertIn("<li>tea", d)
        self.assertIn("&lt;coffee&gt;", d)                           # show value="..." is escaped
        self.assertIn('<b class="badge">TEA!</b>', d)                # partial with an argument
        self.assertIn("<em>raw</em>", d)                             # show raw="..." is not
        self.assertNotIn("never reaches", d)
        self.assertIn('<p id="empty">no items</p>', d)               # <when_empty />
        self.assertNotIn("nothing", d)
        self.assertIn("six", d)
        self.assertNotIn("seven", d)

    def test_layouts(self):
        self.assertIn("<main>plain page</main>", self.get("/plain")[1])
        self.assertEqual(self.get("/bare")[1].strip(), "bare")

    def test_routing_specificity_and_methods(self):
        self.assertIn("me page", self.get("/users/me")[1])
        self.assertIn("user 42", self.get("/users/42")[1])
        self.assertIn("path=a/b/c.txt", self.get("/files/a/b/c.txt")[1])
        self.assertEqual(self.get("/files")[0].status, 404)            # the rest needs at least one part
        r, d = self.get("/form")
        self.assertEqual((r.status, r.getheader("Allow")), (405, "POST"))
        self.assertIn("posted 7", self.post("/form", {"a": "7"})[1])
        self.assertEqual(self.get("/users/1/extra")[0].status, 404)

    def test_custom_404_and_assets(self):
        r, d = self.get("/nothing/here")
        self.assertEqual(r.status, 404)
        self.assertIn("custom 404 for /nothing/here", d)
        r, d = self.get("/robots.txt")
        self.assertIn("Disallow: /private", d)
        r, d = self.get("/assets/app.css")
        self.assertEqual(r.getheader("Content-Type"), "text/css; charset=utf-8")
        self.assertIn("#123456", d)
        etag = r.getheader("ETag")
        self.assertEqual(self.get("/assets/app.css", headers={"If-None-Match": etag})[0].status, 304)
        self.assertIn('window.shop = "ready"', self.get("/assets/app.js")[1])

    def test_login_and_role_guards(self):
        r, _ = self.get("/secret", headers={"Accept": "text/html"})
        self.assertEqual((r.status, r.getheader("Location")), (302, "/sign-in?next=%2Fsecret"))
        self.assertEqual(self.get("/secret", headers={"Accept": "application/json"})[0].status, 401)
        self.assertEqual(self.get("/admin", headers={"Accept": "application/json"})[0].status, 401)

    def test_crash_page_names_the_app_file_line(self):
        r, d = self.get("/boom")
        self.assertEqual(r.status, 500)
        self.assertIn("ZeroDivisionError", d)
        line = APP.split("\n").index("        value = value / 0") + 1      # the line in the app file (APP starts with a newline)
        self.assertRegex(d, r"page &quot;shop\.nyx&quot;, line %d\b" % line)
        if not os.environ.get("NYX_AOT_SELFTEST"):                  # compiled pages do not carry their source text
            self.assertIn("value = value / 0", d)

    def test_database_api_and_declared_tables(self):
        r, d = self.post("/api/items", {"name": "pear", "price": "1.5"})
        self.assertEqual((r.status, json.loads(d)["id"] > 0), (201, True))
        self.post("/api/items", {"name": "apple"})
        data = json.loads(self.get("/api/items")[1])
        self.assertEqual([i["name"] for i in data["items"]], ["apple", "pear"])
        self.assertEqual(data["count"], 2)
        self.assertEqual(data["items"][1]["price"], 1.5)
        self.assertEqual(data["items"][0]["price"], 0)               # the declared default
        self.assertEqual(self.post("/api/items", {"name": "pear"})[0].status, 500)   # unique index

    def test_background_job_runs(self):
        self.post("/queue", {"text": "from the job"})
        note = os.path.join(self.tmp, "note.out")
        for _ in range(60):
            if os.path.exists(note):
                break
            time.sleep(0.1)
        with open(note, encoding="utf-8") as f:
            self.assertIn("from the job", f.read())

    def test_event_stream_and_live_connection(self):
        s, _ = sse_open(self.port, "/events/blue")
        time.sleep(0.3)
        self.post("/say/blue", {"text": "hi"})
        self.post("/say/red", {"text": "not for blue"})
        events = sse_events(s, 1)
        s.close()
        self.assertEqual(json.loads(events[0][0][6:])["text"], "hi")
        w, _, _ = ws_open(self.port, "/echo")
        self.assertEqual(json.loads(ws_recv(w)[1]), {"greeting": "hello"})
        ws_send(w, "ping")
        self.assertEqual(json.loads(ws_recv(w)[1]), {"echo": "ping"})
        w.close()

    def test_reload_keeps_the_old_app_on_errors(self):
        original = self.app_text
        try:
            with open(self.path, "w", encoding="utf-8") as f:
                f.write(original.replace("<h1>Home</h1>", "<h1>Changed</h1>"))
            for _ in range(40):
                time.sleep(0.25)
                if "Changed" in self.get("/")[1]:
                    break
            self.assertIn("Changed", self.get("/")[1])
            with open(self.path, "w", encoding="utf-8") as f:
                f.write(original.replace("<h1>Home</h1>", "<h1>Home</h1><if condition='1'>"))
            time.sleep(1.6)
            r, d = self.get("/")
            self.assertEqual(r.status, 500)
            self.assertIn("never closed", d)                          # debug mode explains
            with open(self.path, "w", encoding="utf-8") as f:
                f.write(original)
            for _ in range(40):
                time.sleep(0.25)
                if self.get("/")[0].status == 200:
                    break
            self.assertIn("<h1>Home</h1>", self.get("/")[1])
        finally:
            with open(self.path, "w", encoding="utf-8") as f:
                f.write(original)


class Bundle(unittest.TestCase):
    def test_bundle_runs_alone_and_does_not_reload(self):
        tmp = tempfile.mkdtemp(prefix="nyx-bundle-")
        try:
            app = os.path.join(tmp, "shop.nyx")
            with open(app, "w", encoding="utf-8") as f:
                f.write(APP)
            out = os.path.join(tmp, "shop_bundle.py")
            run = os.environ.get("NYX_RUN", sys.executable).split()
            self.assertEqual(subprocess.run(run + [os.path.join(ROOT, "nyx.py"), "--bundle", app, "-o", out], capture_output=True).returncode, 0)
            os.remove(app)                                           # the bundle needs nothing else
            work = os.path.join(tmp, "run")
            os.makedirs(work)
            port = free_port()
            p = subprocess.Popen(run + [out, "--port", str(port)], cwd=work, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            try:
                for _ in range(80):
                    try:
                        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                        c.request("GET", "/")
                        r = c.getresponse()
                        body = r.read().decode()
                        break
                    except OSError:
                        time.sleep(0.1)
                self.assertEqual(r.status, 200)
                self.assertIn("<h1>Home</h1>", body)
                self.assertTrue(os.path.exists(os.path.join(work, "shop.db")))   # the database lives next to where it runs
            finally:
                p.terminate()
                p.wait(5)
            with open(out, encoding="utf-8") as f:
                text = f.read()
            self.assertNotIn("Home</h1>", text)                      # not readable in the bundle: it is compressed
            self.assertIn("EMBEDDED", text)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_bundle_with_pages_compiled_ahead_of_time(self):
        """What build.py does before Nuitka: stripped app text + nyx_pages.py + a bundle that imports it."""
        tmp = tempfile.mkdtemp(prefix="nyx-bundle-")
        try:
            app = os.path.join(tmp, "shop.nyx")
            with open(app, "w", encoding="utf-8") as f:
                f.write(APP)
            stripped, pages, report = nyx.compile_app(app)
            self.assertTrue(all(line.startswith("compiled") for line in report), report)
            work = os.path.join(tmp, "run")
            os.makedirs(work)
            with open(os.path.join(work, "nyx_pages.py"), "w", encoding="utf-8") as f:
                f.write(pages)
            with open(os.path.join(work, "shop_bundle.py"), "w", encoding="utf-8") as f:
                f.write(nyx.make_bundle(app, app_text=stripped, with_pages=True))
            run = os.environ.get("NYX_RUN", sys.executable).split()
            port = free_port()
            p = subprocess.Popen(run + ["shop_bundle.py", "--port", str(port)], cwd=work, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            try:
                def get(path):
                    for _ in range(80):
                        try:
                            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                            c.request("GET", path)
                            r = c.getresponse()
                            return r.status, r.read().decode()
                        except OSError:
                            time.sleep(0.1)
                    self.fail("the program did not answer")
                status, body = get("/")
                self.assertEqual(status, 200)
                self.assertIn("<h1>Home</h1>", body)
                status, body = get("/boom")                          # a crash names the line of the app file
                line = APP.split("\n").index("        value = value / 0") + 1
                self.assertEqual(status, 500)
                self.assertRegex(body, r"line %d\b" % line)
                self.assertEqual(get("/nothing-here")[0], 404)
            finally:
                p.terminate()
                p.wait(5)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_bundle_refuses_a_broken_app(self):
        tmp = tempfile.mkdtemp(prefix="nyx-bundle-")
        try:
            app = os.path.join(tmp, "bad.nyx")
            with open(app, "w", encoding="utf-8") as f:
                f.write('<application name="x"><page address="/"><content><if condition="1"></content></page></application>')
            run = os.environ.get("NYX_RUN", sys.executable).split()
            r = subprocess.run(run + [os.path.join(ROOT, "nyx.py"), "--bundle", app], capture_output=True)
            self.assertEqual(r.returncode, 2)
            self.assertIn(b"never closed", r.stderr)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class Database(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nyx-db-")
        self.db = nyx.open_database(None, os.path.join(self.tmp, "t.db"))
        nyx._declare(self.db, [{"name": "notes", "columns": [
            {"name": "title", "type": "short_text", "length": "20", "required": "yes"},
            {"name": "stars", "type": "whole_number", "default": "0"}], "indexes": [{"columns": "stars"}]}])

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_table_api(self):
        notes = self.db["notes"]
        a = notes.add(title="alpha", stars=3)
        b = notes.add(title="beta")
        self.assertEqual((notes.get(a).title, notes.get(b).stars, notes.count(), notes.exists(title="beta")), ("alpha", 0, 2, True))
        self.assertEqual([r.title for r in notes.find(order_by="stars DESC")], ["alpha", "beta"])
        self.assertEqual([r.title for r in notes.find(order_by="title DESC, id", limit=1)], ["beta"])
        self.assertEqual(notes.find_one(title="nope"), None)
        self.assertTrue(notes.update(a, stars=5))
        self.assertEqual(notes.get(a).stars, 5)
        self.assertTrue(notes.remove(b))
        self.assertFalse(notes.remove(b))
        self.assertEqual(notes.count(stars=None), 0)

    def test_names_are_checked(self):
        notes = self.db["notes"]
        with self.assertRaisesRegex(ValueError, "has no column 'tittle'"):
            notes.add(tittle="x")
        with self.assertRaisesRegex(ValueError, "order_by"):
            notes.find(order_by="title; DROP TABLE notes")
        with self.assertRaises(ValueError):
            self.db.table("notes; DROP TABLE x")
        self.assertEqual(notes.add(title="a'b\"c; --"), 1)             # values are never part of the SQL
        self.assertEqual(notes.get(1).title, "a'b\"c; --")

    def test_new_columns_are_added_to_existing_tables(self):
        self.db["notes"].add(title="old row")
        said = []
        nyx._declare(self.db, [{"name": "notes", "columns": [
            {"name": "title", "type": "short_text", "length": "20", "required": "yes"},
            {"name": "stars", "type": "whole_number", "default": "0"},
            {"name": "done", "type": "yes_no", "default": "no"},
            {"name": "due", "type": "timestamp", "required": "yes"}], "indexes": []}], said.append)
        self.assertEqual(len(said), 2)
        row = self.db["notes"].get(1)
        self.assertEqual((row.title, bool(row.done), row.due), ("old row", False, None))
        nyx._declare(self.db, [{"name": "notes", "columns": [], "indexes": []}])   # running it again changes nothing, deletes nothing
        self.assertEqual(self.db["notes"].count(), 1)

    def test_postgres_unreachable_falls_back_to_sqlite(self):
        said = []
        db = nyx.open_database("postgresql://nobody:secret@127.0.0.1:1/none", os.path.join(self.tmp, "fallback.db"), say=said.append)
        self.assertEqual(db.kind, "sqlite")
        self.assertTrue(db.fallback_reason)
        self.assertNotIn("secret", said[0] + db.fallback_reason)       # passwords never reach the log
        self.assertIn("using the SQLite file", said[0])
        self.assertEqual(db.value("SELECT 1"), 1)
        with self.assertRaises(Exception):
            nyx.open_database("postgresql://nobody@127.0.0.1:1/none", "x.db", require_postgres=True, say=said.append)

    def test_env_variable_in_postgres_url(self):
        os.environ["NYX_TEST_URL_PART"] = "db.example.com"
        try:
            app = nyx.parse_app('<application name="x"><configuration><database postgres_url="postgresql://u@${NYX_TEST_URL_PART}/d" />'
                                '</configuration></application>')
            self.assertEqual(app.database["postgres_url"], "postgresql://u@db.example.com/d")
            app = nyx.parse_app('<application name="x"><configuration><database postgres_url="${NYX_SURELY_UNSET}" sqlite_file="z.db" />'
                                '</configuration></application>')
            self.assertEqual((app.database["postgres_url"], app.database["sqlite_file"]), (None, "z.db"))
        finally:
            del os.environ["NYX_TEST_URL_PART"]


class FallbackServer(Served):
    """A whole app with an unreachable PostgreSQL in its configuration: it runs on SQLite and /health says so."""
    app_text = APP.replace('<database sqlite_file="shop.db">', '<database postgres_url="postgresql://nobody@127.0.0.1:1/none" sqlite_file="shop.db">')

    def test_runs_and_reports(self):
        self.assertEqual(self.get("/")[0].status, 200)
        r, d = self.get("/health")
        self.assertEqual(r.status, 200)                                # degraded is still serving
        health = json.loads(d)
        self.assertEqual(health["status"], "degraded")
        self.assertIn("running on SQLite", health["reasons"][0])
        db = json.loads(self.get("/metrics")[1])["database"]
        self.assertEqual((db["kind"], db["reachable"]), ("sqlite", True))
        self.assertTrue(db["fallback_reason"])


class MetricsUnit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nyx-metrics-")
        self.site = nyx.Site(os.path.join(self.tmp), database=os.path.join(self.tmp, "m.db"))
        self.m = self.site.metrics

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_counts_and_percentiles(self):
        for ms in [1] * 90 + [400] * 9 + [3000]:
            self.m.record("GET", 200, ms / 1000, "/a", 0, 100)
        self.m.record("POST", 500, 0.01, "/b", 10, 5)
        self.m.record("GET", 404, 0.001, "/c", 0, 5)
        d = self.m.current()
        self.assertEqual(d["http"]["requests_total"], 102)
        self.assertEqual(d["http"]["status"]["2xx"], 100)
        self.assertEqual((d["http"]["status"]["5xx"], d["http"]["status"]["4xx"]), (1, 1))
        self.assertEqual(d["http"]["methods"], {"GET": 101, "POST": 1})
        lat = d["http"]["latency_ms"]
        self.assertEqual((lat["p50"], lat["p95"], lat["slowest"]), (1.0, 500.0, 3000.0))
        self.assertEqual(d["routes"][0]["route"], "/a")
        self.assertEqual(d["routes"][0]["requests"], 100)
        self.assertEqual(d["http"]["request_body_bytes"], 10)

    def test_per_second_history(self):
        now = int(time.time())
        self.m.second = now - 3
        for sec, n in ((now - 3, 4), (now - 1, 2)):
            self.m._next_second(sec) if sec != self.m.second else None
            for _ in range(n):
                self.m.ring_requests[sec % self.m.SECONDS_KEPT] += 1
        self.m.second = now
        h = self.m.history(3)
        self.assertEqual(h["requests"], [4, 0, 2])

    def test_route_labels_are_bounded(self):
        for i in range(400):
            self.m.record("GET", 200, 0.001, "/r%d" % i, 0, 0)
        self.assertLessEqual(len(self.m.routes), 301)
        self.assertEqual(self.m.requests, 400)

    def test_health_rules(self):
        d = self.m.current()
        self.assertEqual(d["health"]["status"], "ok")
        for _ in range(30):
            self.m.record("GET", 500, 0.001, "/x", 0, 0)
        self.m.ring_errors[self.m.second % self.m.SECONDS_KEPT - 1] += 30
        self.m.ring_requests[self.m.second % self.m.SECONDS_KEPT - 1] += 30
        self.assertEqual(self.m.current()["health"]["status"], "degraded")

    def test_prometheus_text(self):
        self.m.record("GET", 200, 0.002, "/", 0, 10)
        text = self.m.prometheus()
        self.assertIn("nyx_http_requests_total 1", text)
        self.assertIn("# TYPE nyx_http_requests_total counter", text)
        self.assertIn('nyx_http_responses_total{class="2xx"} 1', text)

    def test_cost_of_record_is_tiny(self):
        t = time.perf_counter()
        for _ in range(50000):
            self.m.record("GET", 200, 0.0007, "/", 0, 600)
        per_call = (time.perf_counter() - t) / 50000
        self.assertLess(per_call, 20e-6)                              # measured: about 1 microsecond


class MetricsServer(Served):
    app_text = APP.replace('<setting name="metrics_address" value="/metrics" />',
                           '<setting name="metrics_address" value="/metrics" />\n<setting name="metrics_token" value="s3cret" />')

    def test_token_json_prometheus_and_routes(self):
        self.assertEqual(self.get("/metrics")[0].status, 401)
        self.assertEqual(self.get("/metrics?token=wrong")[0].status, 401)
        for _ in range(5):
            self.get("/")
        self.get("/boom")
        self.get("/users/7")
        self.get("/nope")
        r, d = self.get("/metrics", headers={"Authorization": "Bearer s3cret"})
        self.assertEqual(r.status, 200)
        data = json.loads(d)
        self.assertGreaterEqual(data["http"]["requests_total"], 8)
        self.assertGreaterEqual(data["http"]["status"]["5xx"], 1)
        self.assertGreaterEqual(data["http"]["status"]["4xx"], 1)
        routes = {x["route"]: x for x in data["routes"]}
        self.assertEqual(routes["/"]["requests"], 5)
        self.assertIn("/users/{user_id}", routes)                       # the pattern, not /users/7: the labels stay few
        self.assertIn("(error 404)", routes)
        self.assertIsNotNone(data["system"]["memory_bytes"] if sys.platform != "win32" else 1)
        self.assertGreater(data["database"]["queries_total"], 0)
        self.assertEqual(data["health"]["status"], "ok")
        prom = self.get("/metrics?format=prometheus&token=s3cret")
        self.assertIn("text/plain", prom[0].getheader("Content-Type"))
        self.assertIn("nyx_http_requests_total", prom[1])
        history = json.loads(self.get("/metrics?show=history&seconds=10&token=s3cret")[1])
        self.assertEqual(history["seconds"], 10)
        self.assertEqual(len(history["requests"]), 10)

    def test_live_numbers(self):
        s, _ = sse_open(self.port, "/events/m")
        time.sleep(0.3)
        data = json.loads(self.get("/metrics?token=s3cret")[1])
        self.assertEqual(data["streams"]["sse"], 1)
        self.assertGreaterEqual(data["http"]["connections"], 1)
        s.close()
        time.sleep(0.5)
        self.assertEqual(json.loads(self.get("/metrics?token=s3cret")[1])["streams"]["sse"], 0)


@unittest.skipIf(not hasattr(os, "fork"), "workers need fork")
class MetricsWorkers(Served):
    extra = ("--workers", "2")

    def test_cluster_adds_the_workers_together(self):
        for _ in range(30):
            self.get("/")
        seen = 0
        for _ in range(40):                                            # the workers share their numbers every 5 seconds
            time.sleep(0.5)
            data = json.loads(self.get("/metrics?show=cluster")[1])
            seen = data["processes"]
            if seen == 2 and data["requests_total"] >= 30:
                break
        self.assertEqual(seen, 2)
        self.assertGreaterEqual(data["requests_total"], 30)
        self.assertEqual(len(data["per_process"]), 2)
        self.assertEqual(len({p["pid"] for p in data["per_process"]}), 2)


class Dashboard(Served):
    """The example app that shows the metrics (examples/metrics_dashboard.nyx)."""
    with open(os.path.join(ROOT, "examples", "metrics_dashboard.nyx"), encoding="utf-8") as _f:
        app_text = _f.read()

    def test_dashboard_shows_the_numbers_it_causes(self):
        r, page = self.get("/")
        self.assertEqual(r.status, 200)
        self.assertIn('id="health"', page)
        self.assertIn("/assets/app.js", page)
        for kind in ["fast"] * 6 + ["slow"] * 2 + ["database"] * 3 + ["error", "missing"]:
            self.get("/work/" + kind)
        data = json.loads(self.get("/api/metrics")[1])
        routes = {x["route"]: x for x in data["routes"]}
        self.assertEqual(routes["/work/{kind}"]["requests"], 13)
        self.assertEqual(routes["/work/{kind}"]["errors"], 1)
        self.assertEqual(data["http"]["status"]["5xx"], 1)
        self.assertEqual(data["http"]["status"]["4xx"], 1)
        self.assertGreater(routes["/work/{kind}"]["slowest_ms"], 40)    # the slow pages sleep 50-250 ms
        self.assertGreaterEqual(data["database"]["queries_total"], 6)
        self.assertEqual(json.loads(self.get("/work/database")[1])["visits"], 4)
        history = json.loads(self.get("/api/history")[1])
        self.assertEqual(len(history["requests"]), 60)
        self.assertEqual(json.loads(self.get("/api/cluster")[1])["processes"], 1)
        self.assertEqual(self.get("/health")[0].status, 200)
        self.assertIn("nyx_http_requests_total", self.get("/metrics?format=prometheus")[1])


class AheadOfTime(unittest.TestCase):
    """Page code compiled ahead of time must do exactly what the same code does when it is run with exec()."""

    def both(self, code, **variables):
        python = textwrap.dedent(code).lstrip("\n")
        lmap = list(range(1, python.count("\n") + 2))
        written, scope = [], dict(variables, _w=lambda text: written.append(text))
        failure = None
        try:
            exec(compile(python, "page", "exec"), scope)
        except Exception as ex:
            failure = type(ex)
        text, _ = nyx._to_function(0, python, lmap)
        space = {}
        exec(compile(text, "nyx_pages.py", "exec"), space)
        written2 = []
        scope2 = nyx.Namespace(nyx._PLAIN_BUILTINS, **dict(variables, _w=lambda text: written2.append(text)))
        failure2 = None
        try:
            space["nyx_block_0"](scope2)
        except Exception as ex:
            failure2 = type(ex)
        self.assertEqual(failure, failure2, code)
        self.assertEqual(written, written2, code)
        mine = {k: v for k, v in scope.items() if not k.startswith("__") and k != "_w" and k not in variables}
        theirs = {k: v for k, v in scope2.items() if k not in nyx._PLAIN_BUILTINS and k != "_w" and k not in variables}
        shadowed = {k: v for k, v in scope2.items() if k in nyx._PLAIN_BUILTINS and v is not nyx._PLAIN_BUILTINS[k]}
        theirs.update(shadowed)
        self.assertEqual(sorted(mine), sorted(theirs), code)
        for key, value in mine.items():
            if callable(value):
                self.assertEqual(getattr(value, "__name__", None), getattr(theirs[key], "__name__", None), code)
            elif type(value).__eq__ is not object.__eq__:
                self.assertEqual(value, theirs[key], code)
            else:
                self.assertEqual(type(value).__name__, type(theirs[key]).__name__, code)
        return scope2

    def test_plain_statements(self):
        self.both("""
            total = 0
            for n in range(5):
                total += n
            if total > 5:
                label = "big"
            else:
                label = "small"
            _w(label + str(total))
            del n
        """)

    def test_template_like_code(self):
        self.both("""
            _w("<ul>")
            for post in posts:
                _w("<li>")
                _w(str(post["id"]) + html(post["title"]))
                if post["id"] > 1:
                    _w("!")
                _w("</li>")
            _w("</ul>")
        """, posts=[{"id": 1, "title": "a"}, {"id": 2, "title": "b"}], html=lambda s: s.upper())

    def test_functions_closures_and_globals(self):
        self.both("""
            base = 10
            def add(x, y=base):
                return x + y + base
            def counter():
                count = 0
                def step():
                    nonlocal count
                    count += 1
                    return count
                return step
            c = counter()
            c(); c()
            result = add(1) + c()
            def later():
                return fresh * 2
            fresh = 21
            _w(str(later()) + str(result))
            def setter():
                global changed
                changed = "yes"
            setter()
            _w(changed)
        """)

    def test_recursion_decorators_lambdas(self):
        self.both("""
            def factorial(n):
                return 1 if n < 2 else n * factorial(n - 1)
            def loud(f):
                def inner(*a, **k):
                    return str(f(*a, **k)).upper()
                return inner
            @loud
            def name(x):
                return "n" + x
            square = lambda v, k=3: v * v * k
            _w(str(factorial(6)) + name("x") + str(square(4)))
        """)

    def test_comprehensions_and_scopes(self):
        self.both("""
            items = [3, 1, 2]
            factor = 10
            scaled = [i * factor for i in items if i > factor // 10 - 1]
            lookup = {i: i * factor for i in items}
            unique = {i % 2 for i in items}
            gen = sum(i * factor for i in items)
            nested = [[a * b for a in items] for b in items]
            pick = [x for x in items if any(x == y for y in lookup)]
            names = ", ".join(str(i) for i in sorted(items))
            _w(names)
        """)

    def test_classes(self):
        self.both("""
            unit = "kg"
            class Box:
                size = 3
                label = "box" + unit
                def show(self):
                    return self.label + str(self.size) + unit
                @property
                def double(self):
                    return self.size * 2
            b = Box()
            _w(b.show() + str(b.double))
        """)

    def test_exceptions_and_with(self):
        self.both("""
            try:
                value = 1 / zero
            except ZeroDivisionError as problem:
                value = "caught " + type(problem).__name__
            else:
                value = "no"
            finally:
                done = True
            try:
                missing_name
            except NameError as again:
                _w("name error")
            class Quiet:
                def __enter__(self): return self
                def __exit__(self, *a): return False
            with Quiet() as handle:
                got = handle is not None
            _w(value)
        """, zero=0)

    def test_imports_at_top_level(self):
        scope = self.both("""
            import json
            import os.path
            import xml.dom.minidom as dom
            from collections import OrderedDict as OD, deque
            from os import path
            _w(json.dumps({"a": 1}) + os.path.sep + str(type(OD())) + str(deque([1])) + path.sep)
        """)
        self.assertIn("dom", scope)

    def test_shadowing_a_builtin_and_unpacking(self):
        self.both("""
            len = 3
            first, *rest = [1, 2, 3]
            (a, b), c = (1, 2), 3
            for index, (k, v) in enumerate({"x": 1}.items()):
                last = (index, k, v)
            data = {"a": 1}
            data["b"] = 2
            data.update(c=3)
            text = "%s-%s" % (first, len)
            _w(text)
        """)

    def test_undefined_names_fail_the_same_way(self):
        self.both("""
            _w("before")
            unknown_name + 1
        """)

    def test_names_set_by_the_caller_are_found_and_changed(self):
        scope = self.both("""
            layout = None
            page_title = "T" + suffix
            counter += 1
        """, layout="default", page_title="", suffix="!", counter=1)
        self.assertEqual((scope["layout"], scope["page_title"], scope["counter"]), (None, "T!", 2))

    def test_what_cannot_be_compiled_is_refused_not_miscompiled(self):
        for code in ("print(globals())", "x = eval('1')", "(y := 5)", "from os import *",
                     "match v:\n    case 1:\n        pass"):
            with self.assertRaises(nyx._NotCompilable, msg=code):
                nyx._to_function(0, code + "\n", [1, 2, 3, 4])

    def test_line_numbers_point_into_the_app_file(self):
        python = "a = 1\n\nb = 2\nc = 1 / 0\n"
        lmap = [10, 11, 12, 20]
        text, table = nyx._to_function(0, python, lmap)
        lines = text.split("\n")
        n = next(i for i, t in enumerate(lines) if "1 / 0" in t)
        self.assertEqual(table[n], 20)
        self.assertEqual(table[next(i for i, t in enumerate(lines) if "b" in t and "2" in t)], 12)

    def test_a_whole_app_runs_as_functions_and_the_text_is_gone(self):
        stripped, module, report = nyx.compile_app("shop.nyx", APP)
        self.assertTrue(all(r.startswith("compiled") for r in report), report)
        self.assertNotIn("value / 0", stripped)
        self.assertNotIn("<h1>", stripped)                     # the pages' HTML is not in the app text any more
        self.assertIn("<application", stripped)
        self.assertEqual(stripped.count("\n"), APP.replace("\r\n", "\n").count("\n"))     # same line numbers
        blocks, lines = nyx.load_pages(module)
        app = nyx.parse_app(stripped, "shop.nyx", nyx.AheadOfTime(blocks, lines))
        self.assertEqual([r.address for r in app.routes], [r.address for r in nyx.parse_app(APP, "shop.nyx").routes])
        self.assertTrue(all(isinstance(r.code, nyx.AOTCode) for r in app.routes))


class Benchmark(unittest.TestCase):
    def test_benchmark_script_measures_the_python_run(self):
        run = os.environ.get("NYX_RUN", sys.executable).split()
        r = subprocess.run([sys.executable, os.path.join(ROOT, "benchmark.py"), os.path.join(ROOT, "examples", "forum.nyx"),
                            "--python-only", "--seconds", "0.5", "--warmup", "0.3", "--runs", "1", "--paths", "/login", "/b/general",
                            "--runner", " ".join(run)], capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertIn("/b/general", r.stdout)
        self.assertNotIn("errors!", r.stdout)


class Examples(unittest.TestCase):
    def test_every_example_app_parses(self):
        folder = os.path.join(ROOT, "examples")
        names = [n for n in os.listdir(folder) if n.endswith(".nyx")]
        self.assertGreaterEqual(len(names), 3)
        for name in names:
            with open(os.path.join(folder, name), encoding="utf-8") as f:
                nyx.parse_app(f.read(), name)
        nyx.parse_app(nyx._STARTER_APP, "starter.nyx")


if __name__ == "__main__":
    unittest.main(verbosity=1)
